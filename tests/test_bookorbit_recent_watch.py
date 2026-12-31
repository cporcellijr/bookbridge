"""BookOrbit recently-read watch: one list request per tick, per-book reads only for changed rows."""

import os
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from src.api.bookorbit_client import BookOrbitClient
from src.services import write_tracker
from src.services.client_poller import ClientPoller
from src.utils.logging_utils import PersistentConditionLogger


class _ImmediateThread:
    def __init__(self, target=None, kwargs=None, daemon=None):
        self._target = target
        self._kwargs = kwargs or {}

    def start(self):
        self._target(**self._kwargs)


class _Bundle:
    def __init__(self, sync_clients):
        self.sync_clients = sync_clients


class _Registry:
    def __init__(self, bundle):
        self._bundle = bundle

    def get_clients(self, user_id):
        return self._bundle


def _row(bid, pct, status_at=None):
    return {"id": bid, "readingProgress": pct, "readStatus": {"updatedAt": status_at} if status_at else None}


class BookOrbitRecentWatchTests(unittest.TestCase):
    ENV = {
        "INSTANT_SYNC_ENABLED": "true",
        "BOOKORBIT_POLL_WAIT_FOR_SETTLE": "false",
        "BOOKORBIT_POLL_MODE": "global",
    }

    def setUp(self):
        self._saved_env = {k: os.environ.get(k) for k in self.ENV}
        os.environ.update(self.ENV)
        write_tracker._recent_writes.clear()

        self.books = [SimpleNamespace(abs_id=f"abs-{i}", abs_title=f"Book {i}") for i in (1, 2, 3)]
        self.bo_ids = {"101": "abs-1", "102": "abs-2", "103": "abs-3"}
        self.positions = {"abs-1": 0.10, "abs-2": 0.20, "abs-3": 0.30}

        self.db = MagicMock()
        self.db.list_users.return_value = [SimpleNamespace(id=1, active=1)]
        self.db.get_books_by_status.return_value = self.books
        self.db.get_linked_abs_ids.return_value = {b.abs_id for b in self.books}
        self.db.find_books_by_bookorbit_id.side_effect = lambda uid, bid: [
            b for b in self.books if b.abs_id == self.bo_ids.get(bid)
        ]
        # Each mapping confirms its own BookOrbit id (ebook side here); no audio or companion links.
        self.db.resolve_bookorbit_ebook_id.side_effect = lambda uid, book: next(
            (bid for bid, abs_id in self.bo_ids.items() if abs_id == book.abs_id), None
        )
        self.db.resolve_bookorbit_audio_id.return_value = None
        self.companions = {}
        self.db.find_book_by_companion_audio.side_effect = lambda uid, provider, bid: self.companions.get(bid)

        self.sync_client = MagicMock()
        self.sync_client.is_configured.return_value = True
        self.sync_client.supports_book.return_value = True
        self.sync_client.get_service_state.side_effect = (
            lambda book, prev_state=None: SimpleNamespace(current={"pct": self.positions[book.abs_id]})
        )
        self.lists = []
        self.sync_client.client.get_recently_read.side_effect = lambda limit: self.lists.pop(0)

        self.manager = MagicMock()
        self.poller = ClientPoller(
            self.db, self.manager, {},
            user_client_registry=_Registry(_Bundle({"BookOrbit": self.sync_client})),
        )
        self._thread_patch = patch("src.services.client_poller.threading.Thread", _ImmediateThread)
        self._thread_patch.start()
        self._conditions_patch = patch(
            "src.services.client_poller.get_persistent_condition_logger", return_value=PersistentConditionLogger()
        )
        self._conditions_patch.start()
        self.clock = [1_000_000.0]
        self._time_patch = patch(
            "src.services.client_poller.time", SimpleNamespace(time=lambda: self.clock[0], sleep=lambda s: None)
        )
        self._time_patch.start()

    def tearDown(self):
        self._thread_patch.stop()
        self._conditions_patch.stop()
        self._time_patch.stop()
        write_tracker._recent_writes.clear()
        for k, v in self._saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def _tick(self, rows):
        self.lists.append(rows)
        self.poller._watch_bookorbit_recent()

    def _seed(self, abs_id):
        self.poller._last_known[(1, "BookOrbit", abs_id)] = ClientPoller._state_fingerprint(
            {"pct": self.positions[abs_id]}
        )

    def _synced(self):
        return [c.kwargs["target_abs_id"] for c in self.manager.sync_cycle.call_args_list]

    def test_first_look_only_records_the_list(self):
        self._tick([_row(101, 10.0), _row(102, 20.0)])
        self.sync_client.get_service_state.assert_not_called()
        self.manager.sync_cycle.assert_not_called()

    def test_moved_book_syncs_and_only_that_book_is_read(self):
        self._seed("abs-1")
        self._tick([_row(101, 10.0), _row(102, 20.0)])
        self.positions["abs-1"] = 0.15
        self._tick([_row(101, 15.0), _row(102, 20.0)])

        read = [c.args[0].abs_id for c in self.sync_client.get_service_state.call_args_list]
        self.assertEqual(read, ["abs-1"])
        self.assertEqual(self._synced(), ["abs-1"])

    def test_unchanged_list_reads_nothing(self):
        self._tick([_row(101, 10.0)])
        self._tick([_row(101, 10.0)])
        self.sync_client.get_service_state.assert_not_called()

    def test_book_new_to_the_list_with_no_cached_position_syncs(self):
        self._tick([_row(101, 10.0)])
        self._tick([_row(103, 30.0), _row(101, 10.0)])
        self.assertEqual(self._synced(), ["abs-3"])

    def test_own_write_echo_is_ignored(self):
        self._seed("abs-1")
        self._tick([_row(101, 10.0)])
        self.positions["abs-1"] = 0.40
        write_tracker.record_write("BookOrbit", "abs-1", pct=0.40, user_id=1)
        self._tick([_row(101, 40.0)])
        self.manager.sync_cycle.assert_not_called()

    def test_settle_wait_syncs_once_the_book_stops_moving(self):
        os.environ["BOOKORBIT_POLL_WAIT_FOR_SETTLE"] = "true"
        self._seed("abs-1")
        self._tick([_row(101, 10.0)])
        self.positions["abs-1"] = 0.15
        self._tick([_row(101, 15.0)])
        self.manager.sync_cycle.assert_not_called()
        # The row no longer changes; once it has been still for the settle window the held book is released.
        self.clock[0] += ClientPoller._RECENT_SETTLE_SECONDS
        self._tick([_row(101, 15.0)])
        self.assertEqual(self._synced(), ["abs-1"])

    def test_held_book_whose_row_changes_without_moving_stays_held(self):
        # Live 2026-12-01 18:26: another sync wrote the ebook side, the row changed, and the
        # held audio side (unmoved) was released 10 s after it was first held.
        os.environ["BOOKORBIT_POLL_WAIT_FOR_SETTLE"] = "true"
        self._seed("abs-1")
        self._tick([_row(101, 10.0)])
        self.positions["abs-1"] = 0.15
        self._tick([_row(101, 15.0)])
        self.clock[0] += 10
        self._tick([_row(101, 15.0, status_at="2026-12-01T23:26:13Z")])
        self.manager.sync_cycle.assert_not_called()
        self.clock[0] += ClientPoller._RECENT_SETTLE_SECONDS
        self._tick([_row(101, 15.0, status_at="2026-12-01T23:26:13Z")])
        self.assertEqual(self._synced(), ["abs-1"])

    def test_playing_book_saved_every_30s_is_not_released_between_saves(self):
        # Reported live 2026-12-01: BookOrbit saves a playing audiobook every 30-60 s, and a
        # one-tick settle synced after every save instead of waiting for the pause.
        os.environ["BOOKORBIT_POLL_WAIT_FOR_SETTLE"] = "true"
        self._seed("abs-1")
        self._tick([_row(101, 10.0)])
        pct = 10.0
        for _ in range(4):  # four saves, 30 s apart, with quiet 10 s ticks between them
            pct += 0.2
            self.positions["abs-1"] = pct / 100
            self._tick([_row(101, pct)])
            for _ in range(2):
                self.clock[0] += 10
                self._tick([_row(101, pct)])
            self.clock[0] += 10
        self.manager.sync_cycle.assert_not_called()
        self.clock[0] += ClientPoller._RECENT_SETTLE_SECONDS
        self._tick([_row(101, pct)])
        self.assertEqual(self._synced(), ["abs-1"])

    def test_repeated_named_announcements_do_not_restart_settle_wait(self):
        os.environ["BOOKORBIT_POLL_WAIT_FOR_SETTLE"] = "true"
        self._seed("abs-1")
        details = {"abs-1": "position-a"}
        self.sync_client.get_service_state.side_effect = lambda book, prev_state=None: SimpleNamespace(
            current={"pct": self.positions[book.abs_id], "position": details[book.abs_id]}
        )
        rows = [_row(101, 10.0)]
        self._tick(rows)
        self.positions["abs-1"] = 0.15
        self.poller.bookorbit_changed(1, 101)
        self._announced(5, rows)
        self.manager.sync_cycle.assert_not_called()

        # Repeat the hint at 30 and 60 seconds after the first detail read.
        for _ in range(2):
            self.clock[0] += 29
            self.poller.bookorbit_changed(1, 101)
            self._announced(1, rows)
            self.manager.sync_cycle.assert_not_called()

        self.clock[0] += ClientPoller._RECENT_SETTLE_SECONDS - 60
        self._tick(rows)
        self.assertEqual(self._synced(), ["abs-1"])

    def test_cold_detail_change_gets_settle_window_and_later_move_extends_it(self):
        os.environ["BOOKORBIT_POLL_WAIT_FOR_SETTLE"] = "true"
        details = {"abs-1": "first"}
        self.sync_client.get_service_state.side_effect = lambda book, prev_state=None: SimpleNamespace(
            current={"pct": self.positions[book.abs_id], "position": details[book.abs_id]}
        )
        rows = [_row(101, 10.0)]
        self._tick(rows)
        self.poller.bookorbit_changed(1, 101)
        self._announced(5, rows)
        self.manager.sync_cycle.assert_not_called()

        self.clock[0] += 59
        details["abs-1"] = "second"
        self.poller.bookorbit_changed(1, 101)
        self._announced(1, rows)
        self.clock[0] += ClientPoller._RECENT_SETTLE_SECONDS - 1
        self._tick(rows)
        self.manager.sync_cycle.assert_not_called()
        self.clock[0] += 1
        self._tick(rows)
        self.assertEqual(self._synced(), ["abs-1"])

    def test_list_turned_over_checks_every_book(self):
        with patch.object(ClientPoller, "_RECENT_WATCH_SIZE", 2):
            self._tick([_row(101, 10.0), _row(102, 20.0)])
            self._tick([_row(103, 30.0), _row(104, 1.0)])
        read = {c.args[0].abs_id for c in self.sync_client.get_service_state.call_args_list}
        self.assertEqual(read, {"abs-1", "abs-2", "abs-3"})

    def _read_ids(self):
        return [c.args[0].abs_id for c in self.sync_client.get_service_state.call_args_list]

    def test_book_moved_above_another_is_read_even_with_the_same_row(self):
        self._seed("abs-2")
        self._tick([_row(101, 10.0), _row(102, 20.0)])
        self.positions["abs-2"] = 0.21
        # Same percentage on the card (say, the other format caught up), but it jumped above 101.
        self._tick([_row(102, 20.0), _row(101, 10.0)])
        self.assertEqual(self._read_ids(), ["abs-2"])
        self.assertEqual(self._synced(), ["abs-2"])

    def test_change_scrolled_off_a_full_list_is_found_by_a_sweep(self):
        self.bo_ids.update({"104": "abs-4", "105": "abs-5", "106": "abs-6"})
        self.books += [SimpleNamespace(abs_id=f"abs-{i}", abs_title=f"Book {i}") for i in (4, 5, 6)]
        self.db.get_linked_abs_ids.return_value = {b.abs_id for b in self.books}
        self.positions.update({"abs-4": 0.4, "abs-5": 0.5, "abs-6": 0.6})
        for abs_id in list(self.positions):
            self._seed(abs_id)
        with patch.object(ClientPoller, "_RECENT_WATCH_SIZE", 3):
            self._tick([_row(101, 10.0), _row(102, 20.0), _row(103, 30.0)])
            # 104 was read first, then 101, 105, 106: 104 scrolled off a 3-row list.
            self.positions.update({"abs-4": 0.41, "abs-1": 0.11, "abs-5": 0.51, "abs-6": 0.61})
            self._tick([_row(106, 61.0), _row(105, 51.0), _row(101, 11.0)])
        self.assertIn("abs-4", self._synced())

    def test_sweep_after_overflow_still_syncs_a_changed_cold_book(self):
        with patch.object(ClientPoller, "_RECENT_WATCH_SIZE", 2):
            self._tick([_row(101, 10.0), _row(102, 20.0)])
            self._tick([_row(103, 30.0), _row(101, 11.0)])
        self.assertIn("abs-3", self._synced())

    def test_failed_read_is_retried_on_the_next_ticks_then_dropped(self):
        self._seed("abs-1")
        self._tick([_row(101, 10.0)])
        self.positions["abs-1"] = 0.15
        real = self.sync_client.get_service_state.side_effect
        self.sync_client.get_service_state.side_effect = TimeoutError("detail read timed out")
        self._tick([_row(101, 15.0)])
        self.manager.sync_cycle.assert_not_called()
        self.sync_client.get_service_state.side_effect = real
        self._tick([_row(101, 15.0)])  # row unchanged, but the failed book is read again
        self.assertEqual(self._synced(), ["abs-1"])

        self.sync_client.get_service_state.reset_mock()
        self.sync_client.get_service_state.side_effect = TimeoutError("still down")
        for _ in range(5):
            self._tick([_row(101, 20.0)])
        self.assertEqual(len(self._read_ids()), 3)  # first read + two retries, then left to the cycle

    def test_announced_checks_do_not_use_up_the_retries(self):
        self._seed("abs-1")
        self._tick([_row(101, 10.0)])
        self.positions["abs-1"] = 0.15
        real = self.sync_client.get_service_state.side_effect
        self.sync_client.get_service_state.side_effect = TimeoutError("detail read timed out")
        self._tick([_row(101, 15.0)])
        for _ in range(5):
            self.poller.bookorbit_changed(1)
            self._announced(6, [_row(101, 15.0)])
        self.sync_client.get_service_state.side_effect = real
        self._tick([_row(101, 15.0)])
        self.assertEqual(self._synced(), ["abs-1"])

    def test_lookup_error_keeps_the_change_for_next_tick(self):
        self._seed("abs-1")
        self._tick([_row(101, 10.0)])
        self.positions["abs-1"] = 0.15
        lookup = self.db.find_books_by_bookorbit_id.side_effect
        self.db.find_books_by_bookorbit_id.side_effect = RuntimeError("db busy")
        with self.assertLogs("src.services.client_poller", level="WARNING"):
            self._tick([_row(101, 15.0)])
        self.db.find_books_by_bookorbit_id.side_effect = lookup
        self._tick([_row(101, 15.0)])
        self.assertEqual(self._synced(), ["abs-1"])

    def test_one_failing_reader_does_not_stop_the_next(self):
        self.db.list_users.return_value = [SimpleNamespace(id=1, active=1), SimpleNamespace(id=2, active=1)]
        calls = []

        def list_for(limit):
            calls.append(limit)
            if len(calls) == 1:
                raise RuntimeError("reader 1 broke")
            return [_row(101, 10.0)]
        self.sync_client.client.get_recently_read.side_effect = list_for
        with self.assertLogs("src.services.client_poller", level="WARNING"):
            self.poller._watch_bookorbit_recent()
        self.assertEqual(len(calls), 2)
        self.assertIn(2, self.poller._recent_snapshot)
        self.assertNotIn(1, self.poller._recent_snapshot)

    def test_cold_book_just_written_by_the_bridge_only_caches(self):
        self._tick([_row(101, 10.0)])
        write_tracker.record_write("BookOrbitAudio", "abs-3", pct=0.30, user_id=1)
        self._tick([_row(103, 30.0), _row(101, 10.0)])
        self.assertEqual(self._read_ids(), ["abs-3"])
        self.manager.sync_cycle.assert_not_called()
        self.assertIn((1, "BookOrbit", "abs-3"), self.poller._last_known)

    def test_companion_audio_row_finds_its_book(self):
        self.companions["900"] = self.books[2]
        self._tick([_row(101, 10.0)])
        self._tick([_row(900, 5.0), _row(101, 10.0)])
        self.assertEqual(self._synced(), ["abs-3"])

    def test_candidate_whose_own_link_points_elsewhere_is_not_read(self):
        # A legacy shared id still says 101, but this reader's link resolves the book to 555.
        self.db.resolve_bookorbit_ebook_id.side_effect = lambda uid, book: "555"
        self._tick([_row(101, 10.0)])
        self._tick([_row(101, 15.0)])
        self.sync_client.get_service_state.assert_not_called()

    def test_instant_sync_off_makes_no_request(self):
        os.environ["INSTANT_SYNC_ENABLED"] = "false"
        self.poller._watch_bookorbit_recent()
        self.sync_client.client.get_recently_read.assert_not_called()

    # ---- changes BookOrbit announces over its socket ----

    def _announced(self, seconds, *lists):
        """Let ``seconds`` pass the way the poller's loop does between two ticks."""
        self.lists.extend(lists)
        for _ in range(seconds):
            self.clock[0] += 1
            self.poller._check_announced()

    def _lists_read(self):
        return self.sync_client.client.get_recently_read.call_count

    def test_announced_change_is_checked_between_ticks(self):
        self._seed("abs-1")
        self._tick([_row(101, 10.0)])
        self.clock[0] += 20
        self.positions["abs-1"] = 0.15
        self.poller.bookorbit_changed(1)
        self.assertEqual(self._lists_read(), 1, "read on the socket's thread")
        self.poller._check_announced()
        self.assertEqual(self._lists_read(), 1, "our own write may not be on record yet")
        self._announced(1, [_row(101, 15.0)])
        self.assertEqual(self._synced(), ["abs-1"])
        self._announced(9)
        self.assertEqual(self._lists_read(), 2)

    def test_a_burst_of_announcements_is_bounded(self):
        self.lists = [[_row(101, 10.0)]] * 100
        for _ in range(60):
            self.poller.bookorbit_changed(1)
            self.poller.bookorbit_changed(1)
            self._announced(1)
        self.assertLessEqual(self._lists_read(), 12)
        self.assertGreaterEqual(self._lists_read(), 10)
        self.sync_client.get_service_state.assert_not_called()
        self.manager.sync_cycle.assert_not_called()

    def test_a_named_book_is_read_though_its_row_did_not_change(self):
        """The row shows the main file's progress; this position may belong to another file."""
        self._seed("abs-1")
        self._seed("abs-2")
        rows = [_row(101, 10.0), _row(102, 20.0)]
        self._tick(rows)
        self.positions["abs-1"] = 0.15
        self.poller.bookorbit_changed(1, 101)
        self._announced(6, rows)
        self.assertEqual(self._read_ids(), ["abs-1"])
        self.assertEqual(self._synced(), ["abs-1"])
        self._tick(rows)
        self.assertEqual(self._read_ids(), ["abs-1"])

    def test_a_named_book_without_a_link_or_without_a_move_syncs_nothing(self):
        self._seed("abs-1")
        self._tick([_row(101, 10.0)])
        self.poller.bookorbit_changed(1, 999)
        self.poller.bookorbit_changed(1, 101)
        self._announced(6, [_row(101, 10.0)])
        self.assertEqual(self._read_ids(), ["abs-1"])
        self.manager.sync_cycle.assert_not_called()

    def test_a_change_announced_during_a_check_gets_a_check_of_its_own(self):
        self._seed("abs-1")
        rows = [_row(101, 10.0)]
        self._tick(rows)

        def read(book, prev_state=None):
            state = SimpleNamespace(current={"pct": self.positions[book.abs_id]})
            if self.positions[book.abs_id] == 0.10:  # moves right after this read
                self.positions[book.abs_id] = 0.15
                self.poller.bookorbit_changed(1, 101)
            return state

        self.sync_client.get_service_state.side_effect = read
        self.poller.bookorbit_changed(1, 101)
        self._announced(6, rows)
        self.assertEqual(self._synced(), [])
        self._announced(6, rows)
        self.assertEqual(self._synced(), ["abs-1"])

    def test_a_failed_check_keeps_the_named_book_for_the_next_tick(self):
        self._seed("abs-1")
        rows = [_row(101, 10.0)]
        self._tick(rows)
        self.positions["abs-1"] = 0.15
        self.poller.bookorbit_changed(1, 101)
        with self.assertLogs("src.services.client_poller", level="WARNING"):
            self._announced(9, None)
        self.assertEqual(self._lists_read(), 2, "asked a failing server again before the next tick")
        self._tick(rows)
        self.assertEqual(self._synced(), ["abs-1"])

    def test_the_regular_tick_takes_what_was_announced(self):
        self._tick([_row(101, 10.0)])
        self.poller.bookorbit_changed(1, 101)
        self._tick([_row(101, 10.0)])
        self._announced(9)
        self.assertEqual(self._lists_read(), 2)

    def test_announcement_due_at_scheduled_tick_is_consumed_by_that_tick(self):
        self.lists.extend([[_row(101, 10.0)], [_row(101, 10.0)]])
        sleeps = [0]

        def sleep(seconds):
            self.clock[0] += seconds
            sleeps[0] += 1
            if sleeps[0] == 9:
                self.poller.bookorbit_changed(1, 101)

        ticks = [0]

        def poll_cycle():
            ticks[0] += 1
            if ticks[0] == 2:
                self.poller.stop()

        with patch("src.services.client_poller.time", SimpleNamespace(
                time=lambda: self.clock[0], monotonic=lambda: self.clock[0], sleep=sleep)), \
                patch.object(self.poller, "_poll_cycle", side_effect=poll_cycle), \
                patch.object(self.poller, "_watch_kindle_account"):
            self.poller.start()
        self.assertEqual(self._lists_read(), 2)

    def test_our_own_announced_write_is_ignored_and_a_move_right_after_it_is_not(self):
        self._seed("abs-1")
        self._tick([_row(101, 10.0)])
        self.poller.bookorbit_changed(1, 101)  # may arrive before the write is on record
        write_tracker.record_write("BookOrbit", "abs-1", pct=0.40, user_id=1)
        self.positions["abs-1"] = 0.40
        self._announced(6, [_row(101, 40.0)])
        self.manager.sync_cycle.assert_not_called()

        self.positions["abs-1"] = 0.43
        self.poller.bookorbit_changed(1, 101)
        self._announced(6, [_row(101, 43.0)])
        self.assertEqual(self._synced(), ["abs-1"])

    def test_a_book_going_back_to_the_start_is_synced(self):
        self._seed("abs-1")
        self._tick([_row(101, 10.0)])
        self.positions["abs-1"] = 0.0
        self.poller.bookorbit_changed(1, 101)
        self._announced(6, [_row(101, 0.0)])
        self.assertEqual(self._synced(), ["abs-1"])

    def test_an_announced_change_waits_for_settling_like_any_other(self):
        os.environ["BOOKORBIT_POLL_WAIT_FOR_SETTLE"] = "true"
        self._seed("abs-1")
        self._tick([_row(101, 10.0)])
        self.positions["abs-1"] = 0.15
        self.poller.bookorbit_changed(1, 101)
        self._announced(6, [_row(101, 15.0)])
        self.manager.sync_cycle.assert_not_called()
        self.clock[0] += ClientPoller._RECENT_SETTLE_SECONDS
        self._tick([_row(101, 15.0)])
        self.assertEqual(self._synced(), ["abs-1"])

    def test_an_announcement_just_before_the_readers_turn_is_not_a_second_check(self):
        """Reader 1's slow answer keeps reader 2 waiting; what reader 2 announces meanwhile is covered."""
        self.db.list_users.return_value = [SimpleNamespace(id=1, active=1), SimpleNamespace(id=2, active=1)]
        slow, other = MagicMock(), MagicMock()

        def slow_list(_limit):
            self.clock[0] += 8
            self.poller.bookorbit_changed(2, 101)
            return []

        slow.client.get_recently_read.side_effect = slow_list
        other.client.get_recently_read.return_value = []
        bundles = {1: _Bundle({"BookOrbit": slow}), 2: _Bundle({"BookOrbit": other})}
        self.poller._registry = SimpleNamespace(get_clients=bundles.__getitem__)
        self.poller._watch_bookorbit_recent()
        self._announced(6)
        self.assertEqual(other.client.get_recently_read.call_count, 1)

    def test_only_the_announced_reader_is_checked_and_synced(self):
        """Two readers, two BookOrbit servers, the same book id on both."""
        self.db.list_users.return_value = [SimpleNamespace(id=1, active=1), SimpleNamespace(id=2, active=1)]
        other = MagicMock()
        other.is_configured.return_value = True
        other.client.get_recently_read.return_value = [_row(101, 60.0)]
        bundles = {1: _Bundle({"BookOrbit": self.sync_client}), 2: _Bundle({"BookOrbit": other})}
        self.poller._registry = SimpleNamespace(get_clients=bundles.__getitem__)
        self._seed("abs-1")
        self._tick([_row(101, 10.0)])
        self.positions["abs-1"] = 0.15
        self.poller.bookorbit_changed(1, 101)
        self._announced(6, [_row(101, 15.0)])
        self.assertEqual(other.client.get_recently_read.call_count, 1)
        other.get_service_state.assert_not_called()
        self.assertEqual([c.kwargs for c in self.manager.sync_cycle.call_args_list],
                         [{"target_abs_id": "abs-1", "user_id": 1}])

    def test_a_reader_without_bookorbit_is_forgotten_not_looked_up_elsewhere(self):
        self._tick([_row(101, 10.0)])
        for gone in ("switched off", "disabled"):
            self.sync_client.is_configured.return_value = gone != "switched off"
            self.db.list_users.return_value = [SimpleNamespace(id=1, active=int(gone != "disabled"))] + (
                [SimpleNamespace(id=2, active=0)])
            self.poller.bookorbit_changed(1, 101)
            self._announced(6)
        self.assertEqual(self._lists_read(), 1)
        self.sync_client.get_service_state.assert_not_called()
        self.assertEqual((self.poller._announced_due, self.poller._announced_books), ({}, {}))

    def test_instant_sync_off_ignores_announcements(self):
        os.environ["INSTANT_SYNC_ENABLED"] = "false"
        self.poller.bookorbit_changed(1, 101)
        self._announced(6)
        self.sync_client.client.get_recently_read.assert_not_called()
        self.assertEqual((self.poller._announced_due, self.poller._announced_books), ({}, {}))

    def test_the_loop_ticks_every_ten_seconds_and_hears_announcements_every_second(self):
        events, now = [], [0.0]

        def sleep(seconds):
            now[0] += seconds
            events.append(seconds)
            if len(events) == 20 + 2:
                self.poller.stop()

        with patch("src.services.client_poller.time", SimpleNamespace(monotonic=lambda: now[0], sleep=sleep)), \
                patch.object(self.poller, "_poll_cycle", side_effect=lambda: events.append("tick")), \
                patch.object(self.poller, "_watch_bookorbit_recent"), \
                patch.object(self.poller, "_check_announced", side_effect=RuntimeError("busy")) as check:
            self.poller.start()
        self.assertEqual(events, (["tick"] + [1] * 10) * 2)
        self.assertEqual(check.call_count, 18)

    def test_slow_announced_checks_do_not_push_the_tick_back(self):
        now, ticks = [0.0], []

        def sleep(seconds):
            now[0] += seconds

        def tick():
            ticks.append(now[0])
            if len(ticks) == 3:
                self.poller.stop()

        with patch("src.services.client_poller.time", SimpleNamespace(monotonic=lambda: now[0], sleep=sleep)), \
                patch.object(self.poller, "_poll_cycle", side_effect=tick), \
                patch.object(self.poller, "_watch_bookorbit_recent"), \
                patch.object(self.poller, "_check_announced", side_effect=lambda: sleep(4)):
            self.poller.start()
        self.assertEqual(ticks, [0.0, 10.0, 20.0])

    def test_failed_list_reads_nothing_and_warns(self):
        with self.assertLogs("src.services.client_poller", level="WARNING") as logs:
            self._tick(None)
        self.sync_client.get_service_state.assert_not_called()
        self.assertIn("BookOrbit recently-read check failed", logs.output[0])


class BookOrbitClientRecentlyReadTests(unittest.TestCase):
    def _client(self, resp):
        client = BookOrbitClient.__new__(BookOrbitClient)
        client._make_request = MagicMock(return_value=resp)
        return client

    def test_sends_last_read_sort_and_returns_rows(self):
        resp = SimpleNamespace(status_code=201, json=lambda: {"items": [{"id": 1}]})
        client = self._client(resp)
        self.assertEqual(client.get_recently_read(5), [{"id": 1}])
        method, endpoint, body = client._make_request.call_args.args
        self.assertEqual((method, endpoint), ("POST", "/api/v1/books/query"))
        self.assertEqual(body["sort"], [{"field": "lastReadAt", "dir": "desc"}])
        self.assertEqual(body["pagination"], {"page": 0, "size": 5})

    def test_refused_request_returns_none(self):
        self.assertIsNone(self._client(SimpleNamespace(status_code=400, json=lambda: {})).get_recently_read())
        self.assertIsNone(self._client(None).get_recently_read())


if __name__ == "__main__":
    unittest.main()
