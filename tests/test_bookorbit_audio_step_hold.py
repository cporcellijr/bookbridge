"""Small steps of a playing BookOrbit audiobook add up to one sync instead of one each.

The real poller, BookOrbit clients, sync engine and database run against an in-memory BookOrbit
that counts requests, on a fake clock. Text and audio percentages differ by ``OFFSET`` at the same
place, as they do in real books; the engine compares them on the audio timeline.
"""

import collections
import time as real_time
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from src.api.bookorbit_client import BookOrbitClient
from src.db.database_service import DatabaseService
from src.db.models import Book, State
from src.services import client_poller, write_tracker
from src.services.client_poller import ClientPoller
from src.sync_clients.bookorbit_audio_sync_client import BookOrbitAudioSyncClient
from src.sync_clients.bookorbit_sync_client import BookOrbitSyncClient
from src.sync_clients.sync_client_interface import LocatorResult, ServiceState, SyncClient, SyncResult
from src.utils.logging_utils import PersistentConditionLogger
from tests.test_leader_normalized_ts_write import _base_manager

DURATION = 36000.0
START = 1_800_000_000.0
SAME_SCALE, OTHER_SCALE = 0.001, 0.008  # within and beyond the 0.5% apps may differ by


def _iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class _Thread:
    """Runs its target at once."""

    def __init__(self, target=None, args=(), kwargs=None, **_):
        self._run = lambda: target(*args, **(kwargs or {}))

    def start(self):
        self._run()


class BookOrbitServer:
    """One reader's BookOrbit account: books with an ebook and an audiobook, and the last-read list."""

    def __init__(self, clock):
        self.clock, self.requests, self.on_change = clock, collections.Counter(), lambda: None
        self.audio, self.ebook, self.recent = {}, {}, []

    def add(self, bid, audio_s, text_pct):
        at = _iso(self.clock[0] - 3600)
        self.audio[bid] = {"assetId": f"aud_{bid}", "positionMs": int(audio_s * 1000), "capturedAt": at,
                           "percentage": audio_s / DURATION * 100, "revision": 1}
        self.ebook[bid] = {"fileId": bid * 10, "percentage": text_pct * 100, "cfi": "epubcfi(/6/2!/4/2)",
                           "updatedAt": at}
        self.recent.append([bid, audio_s / DURATION * 100])

    def _read_now(self, bid, pct):
        self.recent = [[bid, pct]] + [row for row in self.recent if row[0] != bid]

    def listen_to(self, bid, seconds):
        """The listener's own app saves a position."""
        old = self.audio[bid]
        pct = seconds / DURATION * 100
        self.audio[bid] = {**old, "positionMs": round(seconds * 1000), "percentage": pct,
                           "capturedAt": _iso(self.clock[0]), "revision": old["revision"] + 1}
        self._read_now(bid, pct)
        if round(pct) != round(old["percentage"]):
            self.on_change()

    def request(self, method, endpoint, body=None, **_):
        parts = endpoint.split("?")[0].split("/")[3:]
        bid = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else None
        name = f"{method} " + "/".join("N" if p.isdigit() else p for p in parts)
        self.requests[name] += 1
        data, status = None, 200
        if name == "POST books/query":
            status, data = 201, {"total": len(self.recent), "items": [
                {"id": b, "readingProgress": pct, "readStatus": None} for b, pct in self.recent]}
        elif name == "GET books/N":
            data = {"id": bid, "files": [{"id": bid * 10, "format": "epub", "filename": f"{bid}.epub", "role": "primary"},
                                         {"id": bid * 10 + 1, "format": "m4b", "filename": f"{bid}.m4b",
                                          "durationSeconds": DURATION}],
                    "audioMetadata": {"durationSeconds": DURATION}}
        elif name == "GET books/N/progress":
            data = [self.ebook[bid]]
        elif name == "GET audiobooks/N/playback-state":
            data = self.audio[bid]
        elif name == "GET audiobooks/N/manifest":
            data = {"revision": 1, "assets": [{"assetId": f"aud_{bid}", "durationMs": DURATION * 1000, "sequence": 0}]}
        elif name == "PUT audiobooks/N/playback-state":
            if body["baseRevision"] != self.audio[bid]["revision"]:
                status = 409
            else:
                pct = body["positionMs"] / 10 / DURATION
                data = self.audio[bid] = {"assetId": body["assetId"], "positionMs": body["positionMs"], "percentage": pct,
                                          "capturedAt": body["capturedAt"], "revision": body["baseRevision"] + 1}
                self._read_now(bid, pct)
        elif name == "PUT reading-progress":
            write = body["writes"][0]
            bid = write["fileId"] // 10
            self.ebook[bid] = {**self.ebook[bid], "percentage": write["percentage"], "updatedAt": _iso(self.clock[0])}
            self._read_now(bid, write["percentage"])
            data = {"results": [{"status": "applied", "progress": self.ebook[bid]}]}
        else:
            raise AssertionError(name)
        return SimpleNamespace(status_code=status, json=lambda: data, text="")


class Reader(SyncClient):
    """KOReader's place, as a follower that takes every write."""

    def __init__(self, pct, clock):
        super().__init__(None)
        self.pct, self.clock, self.fails, self.device_saved_at = pct, clock, False, None
        self.xpath = None

    def is_configured(self):
        return True

    def get_service_state(self, book, prev_state, title_snip="", bulk_context=None):
        prev = prev_state.percentage if prev_state else 0.0
        current = {"pct": self.pct, "xpath": self.xpath}
        if self.device_saved_at is not None:  # as the built-in server tells a device's save from BookBridge's
            current.update(_kosync_recent_external_put=True,
                           _kosync_last_put_age_seconds=self.clock[0] - self.device_saved_at)
        return ServiceState(current, prev, abs(self.pct - prev), 0.005, True, ("KoSync", "{prev} {curr}"),
                            value_formatter=lambda v: f"{v:.4%}")

    def get_text_from_current_state(self, book, state):
        return "text"

    def update_progress(self, book, request):
        if self.fails:
            return SyncResult(None, False)
        self.pct, self.device_saved_at = request.locator_result.percentage, None
        self.xpath = request.locator_result.xpath
        return SyncResult(self.pct, True, {"pct": self.pct, "xpath": self.xpath})


class World:
    """One reader, one or more books, and the clock."""

    def __init__(self, tmp_path, monkeypatch, *, offset=SAME_SCALE, books=1, at=7200.0, duration=DURATION, hold=True):
        monkeypatch.setenv("INSTANT_SYNC_ENABLED", "true")
        monkeypatch.setenv("SYNC_DELTA_ABS_SECONDS", "60")
        monkeypatch.setenv("BOOKORBIT_AUDIO_POLL_WAIT_FOR_SETTLE", "false")
        monkeypatch.setenv("BOOKORBIT_POLL_WAIT_FOR_SETTLE", "false")
        self.clock = [START]
        fake_time = SimpleNamespace(time=lambda: self.clock[0], monotonic=lambda: self.clock[0],
                                    sleep=lambda s: None, perf_counter=real_time.perf_counter)
        for module in ("src.services.client_poller", "src.services.write_tracker", "src.sync_manager"):
            monkeypatch.setattr(f"{module}.time", fake_time)
        monkeypatch.setattr(client_poller, "threading",
                            SimpleNamespace(Thread=_Thread, Lock=client_poller.threading.Lock))
        monkeypatch.setattr(client_poller, "get_persistent_condition_logger", lambda c=PersistentConditionLogger(): c)
        write_tracker._recent_writes.clear()

        self.offset, self.duration = offset, duration
        self.server = BookOrbitServer(self.clock)
        client = BookOrbitClient()
        client.is_configured = lambda: True
        client._make_request = self.server.request
        self.db = DatabaseService(str(tmp_path / f"world-{len(list(tmp_path.iterdir()))}.db"))
        self.user = self.db.create_user("reader", "test-password", role="user").id
        self.reader = Reader(at / duration + offset, self.clock)
        for i in range(1, books + 1):
            self.db.save_book(Book(
                abs_id=f"bookorbit:{i}", abs_title=f"Book {i}", status="active", duration=duration,
                ebook_filename=f"{i}.epub", ebook_source="BookOrbit", ebook_source_id=str(i), audio_source="BookOrbit",
                audio_source_id=str(i), audio_provider_book_id=str(i), kosync_doc_id=f"{i:032d}",
                transcript_file="DB_MANAGED"))
            self.db.link_user_book(self.user, f"bookorbit:{i}")
            self.db.fill_user_bookorbit_link(self.user, f"bookorbit:{i}", ebook_id=str(i), audio_id=str(i))
            self.server.add(i, at, at / duration + offset)
        self.clients = {
            "BookOrbitAudio": BookOrbitAudioSyncClient(client, None, database_service=self.db, user_id=self.user),
            "BookOrbit": BookOrbitSyncClient(client, None, database_service=self.db, user_id=self.user),
            "KoSync": self.reader,
        }
        bundle = SimpleNamespace(sync_clients=self.clients, credentials={}, library_service=None)
        registry = SimpleNamespace(get_clients=lambda user_id: bundle)
        self.manager = manager = _base_manager()
        manager.database_service, manager.sync_clients, manager.user_client_registry = self.db, self.clients, registry
        manager._flush_reading_sessions = manager._mark_koreader_complete = manager._mark_koreader_reading = MagicMock()
        manager._maybe_mark_koreader_reading_from_config = MagicMock()
        manager._completion_propagation_enabled = lambda: False
        manager._normalize_for_cross_format_comparison = self._on_audio_timeline
        manager._resolve_alignment_locator_from_abs_timestamp = lambda book, ts: (
            LocatorResult(percentage=min(1.0, ts / duration + offset), cfi="epubcfi(/6/2!/4/2)",
                          xpath=f"/body/p[{ts:.0f}]", match_index=1), "text")
        if not hold:
            manager.hold_audio_step = lambda *args: False
            manager._held_audio_step = lambda *args: (0.0, set())
        self.cycles, self.saved = [], []
        cycle = manager._run_sync_cycle

        def counted(target, pool):
            before = self.db.progress_write_seq()
            cycle(target, pool)
            if target:
                self.cycles.append(self.clock[0] - START)
                if self.db.progress_write_seq() != before:
                    self.saved.append(self.clock[0] - START)

        manager._run_sync_cycle = counted
        self.poller = ClientPoller(self.db, manager, {}, user_client_registry=registry)
        self.server.on_change = lambda: self.poller.bookorbit_changed(self.user)
        # Everyone starts at the same saved place.
        self.listener(at, bid=1)
        manager.sync_cycle(user_id=self.user)
        self.poller._watch_bookorbit_recent()
        self.poller._poll_client_for_user("BookOrbitAudio", self.clients["BookOrbitAudio"], self.user,
                                          self.db.get_books_by_status("active"), False)
        self.poller._poll_client_for_user("BookOrbit", self.clients["BookOrbit"], self.user,
                                          self.db.get_books_by_status("active"), False)
        self.server.requests.clear()
        self.cycles.clear()
        self.saved.clear()
        self.next_tick, self.next_global = self.clock[0] + 10, self.clock[0] + 300

    def _on_audio_timeline(self, book, config):
        placed = {}
        for name, state in config.items():
            ts, xpath = state.current.get("ts"), state.current.get("xpath")
            if ts is None and xpath:
                ts = float(xpath[len("/body/p["):-1])
            placed[name] = ts if ts is not None else (state.current["pct"] - self.offset) * self.duration
            state.current.update(_normalized_ts=placed[name], _normalization_source="cfi", _normalization_confidence="high")
        return placed

    def listener(self, seconds, bid=1):
        self.server.listen_to(bid, seconds)

    def second(self):
        """One second of the poller's own loop, and of the five-minute sync."""
        self.clock[0] += 1
        if self.clock[0] >= self.next_global:
            self.next_global += 300
            self.manager.sync_cycle(user_id=self.user)
        if self.clock[0] >= self.next_tick:
            self.next_tick += 10
            self.poller._watch_bookorbit_recent()
        else:
            self.poller._check_announced()

    def run(self, seconds):
        for _ in range(int(seconds)):
            self.second()

    def play(self, seconds, *, start=7200.0, speed=1.0, every=7):
        """Play for ``seconds`` with a report ``every`` so many; returns (place, worst seconds KOReader was behind)."""
        worst, reported = 0.0, start
        for i in range(1, int(seconds) + 1):
            if i % every == 0:
                reported = start + i * speed
                self.listener(reported)
            self.second()
            worst = max(worst, reported - self.reader_at())
        return reported, worst

    def open_koreader(self):
        """The sync BookBridge runs before it answers a device that opens the book."""
        self.manager.sync_cycle(target_abs_id="bookorbit:1", user_id=self.user)

    def read_on_koreader(self, seconds, user=None, percent_off=0.0):
        """A device saves its place, as the KoSync server stores it; its percentage may be its own."""
        pct = seconds / self.duration + self.offset + percent_off
        if user is None:
            self.reader.pct, self.reader.device_saved_at = pct, self.clock[0]
            self.reader.xpath = f"/body/p[{seconds:.0f}]"
        self.db.save_state(State(abs_id="bookorbit:1", client_name="kosync", percentage=pct,
                                 last_updated=int(self.clock[0]), user_id=user or self.user))

    def read_in_bookorbit(self, seconds):
        """The web reader saves a page."""
        pct = (seconds / self.duration + self.offset) * 100
        self.server.ebook[1] = {**self.server.ebook[1], "percentage": pct, "updatedAt": _iso(self.clock[0])}
        self.server._read_now(1, pct)
        return pct

    def reader_at(self):
        """KOReader's place in audio seconds."""
        return (self.reader.pct - self.offset) * self.duration

    def web_at(self):
        """The web reader's place in audio seconds."""
        return (self.server.ebook[1]["percentage"] / 100 - self.offset) * self.duration

    def audio_at(self):
        return self.server.audio[1]["positionMs"] / 1000

    def audio_state(self, seconds):
        """The audiobook as the poller reads it at ``seconds``."""
        return SimpleNamespace(current={"ts": seconds, "pct": seconds / self.duration, "_audio_id": 1}, threshold=60.0)


@pytest.fixture
def world(tmp_path, monkeypatch):
    def build(**kwargs):
        return World(tmp_path, monkeypatch, **kwargs)
    yield build
    write_tracker._recent_writes.clear()


@pytest.mark.parametrize("offset", [SAME_SCALE, OTHER_SCALE])
def test_ten_minutes_of_listening_sync_about_once_a_minute(world, offset):
    w = world(offset=offset)
    _, behind = w.play(600)
    assert 8 <= len(w.saved) <= 12
    assert len(w.cycles) <= len(w.saved) + 1, "no sync that finds nothing to do"
    assert behind < 60 + 10 + 7, "KOReader never trails by more than the threshold, one check and one report"


@pytest.mark.parametrize("every", [5, 10, 30, 60, 120])
@pytest.mark.parametrize("speed", [0.75, 1.0, 1.5, 3.0])
@pytest.mark.parametrize("offset", [SAME_SCALE, OTHER_SCALE])
def test_small_steps_always_add_up(world, offset, speed, every):
    w = world(offset=offset)
    _, behind = w.play(900, speed=speed, every=every)
    assert w.saved, "steady listening must reach the other apps"
    assert behind < 60 + (10 + every) * speed + 1


@pytest.mark.parametrize("pause_after", [50, 100, 130])
@pytest.mark.parametrize("offset", [-0.008, -0.0055, -0.0045, -0.001, 0.0045, 0.0052, 0.0055, 0.006, 0.008])
def test_switching_to_reading_is_exact_wherever_playback_stops(world, offset, pause_after):
    """Just above 0.5% the audiobook catches up with the text's percentage, which hid a held step for good."""
    opened = world(offset=offset)
    place, _ = opened.play(pause_after)
    opened.open_koreader()
    assert opened.reader_at() == pytest.approx(place, abs=0.1)

    waited = world(offset=offset)
    place, _ = waited.play(pause_after)
    waited.run(21)
    assert waited.reader_at() == pytest.approx(place, abs=0.1)
    done = len(waited.cycles)
    waited.open_koreader()
    waited.run(300)
    assert waited.reader_at() == pytest.approx(place, abs=0.1)
    assert waited.server.audio[1]["positionMs"] == place * 1000, "the audiobook itself never moves"
    assert len(waited.saved) <= done


def test_a_held_step_never_pulls_back_a_reader_who_read_on(world):
    w = world()
    place, _ = w.play(100)
    w.read_on_koreader(place + 40)
    w.open_koreader()
    w.run(25)
    assert w.reader_at() == pytest.approx(place + 40, abs=0.1)


def test_a_held_step_never_overrules_a_page_turned_in_bookorbit(world):
    w = world()
    place, _ = w.play(100)
    page = w.read_in_bookorbit(place - 60)
    w.run(25)
    assert w.server.ebook[1]["percentage"] == page


def test_another_readers_progress_does_not_lose_a_held_step(world):
    w = world(offset=0.0055)
    place, _ = w.play(100)
    w.read_on_koreader(20000, user=w.db.create_user("other", "test-password", role="user").id)
    w.run(21)
    assert w.reader_at() == pytest.approx(place, abs=0.1)


def test_a_step_read_while_a_sync_was_running_is_finished_too(world):
    w = world(offset=0.0055)
    place, _ = w.play(100)
    w.manager._audio_caught_up[(w.user, "bookorbit:1")]["held"] = False  # that sync began before the step
    w.run(21)
    assert w.reader_at() == pytest.approx(place, abs=0.1)


@pytest.mark.parametrize("offset", [SAME_SCALE, 0.0055, OTHER_SCALE])
def test_the_five_minute_sync_finishes_a_step_whose_own_sync_failed(world, offset):
    w = world(offset=offset)
    place, _ = w.play(80)
    synced = w.manager._audio_caught_up[(w.user, "bookorbit:1")]["ts"]
    assert 0 < place - synced < 18, "too small a move to count for the scheduled sync by itself"
    sync = w.manager.sync_cycle
    w.manager.sync_cycle = MagicMock(side_effect=RuntimeError("down"))
    w.run(30)
    assert w.manager.sync_cycle.called and w.reader_at() == pytest.approx(synced, abs=0.1)
    w.manager.sync_cycle = sync
    w.run(300)
    assert w.reader_at() == pytest.approx(place, abs=0.1)


def test_other_apps_are_exact_soon_after_playback_stops(world):
    w = world(offset=OTHER_SCALE)
    place, _ = w.play(630)
    w.run(21)
    assert w.reader_at() == pytest.approx(place, abs=0.1)
    done = len(w.cycles)
    w.run(280)
    assert len(w.cycles) == done, "a finished step is not synced twice"


@pytest.mark.parametrize("move", [-70, -900, 400])
def test_a_step_back_or_a_jump_syncs_at_the_next_check(world, move):
    w = world(offset=OTHER_SCALE)
    place, _ = w.play(200)
    w.cycles.clear()
    w.listener(place + move)
    w.run(10)
    assert len(w.cycles) == 1
    assert w.reader_at() == pytest.approx(place + move, abs=0.1)
    w.run(40)
    assert len(w.cycles) == 1, "nothing of the held step is left to sync"


def test_a_paused_player_that_keeps_saving_its_place_is_synced(world):
    w = world(offset=OTHER_SCALE)
    place, _ = w.play(200)
    for _ in range(5):
        w.listener(place)
        w.run(5)
    assert w.reader_at() == pytest.approx(place, abs=0.1)
    done = len(w.saved)
    for _ in range(10):
        w.listener(place)
        w.run(5)
    assert len(w.saved) == done


def test_a_small_step_back_after_a_held_step_is_measured_from_the_last_sync(world):
    w = world()
    w.play(70)
    synced = w.manager._audio_caught_up[(w.user, "bookorbit:1")]["ts"]
    w.cycles.clear()
    w.listener(synced + 30)
    w.run(10)
    assert w.cycles == []
    w.listener(synced - 1)
    w.run(10)
    assert len(w.cycles) == 1


def test_the_end_of_the_book_is_never_held(world):
    w = world(offset=OTHER_SCALE, at=35590.0)
    w.play(40, start=35590.0)
    assert len(w.cycles) == 1, "only the first step"
    w.cycles.clear()
    w.listener(35643)  # 99.01%
    w.run(10)
    w.listener(35650)
    w.run(10)
    assert len(w.cycles) == 2


def test_a_player_that_saves_every_half_minute_syncs_each_save_as_before(world):
    """BookOrbit's phone app: its saves are too far apart for one hold to cover two of them."""
    w = world(offset=OTHER_SCALE)
    _, behind = w.play(600, every=30)
    assert len(w.cycles) == 20
    assert behind < 1


def test_a_place_saved_by_another_app_ends_the_hold(world):
    """Any progress saved for the book since the last sync: the next step must be looked at."""
    w = world()
    w.play(70)
    book = w.db.get_book("bookorbit:1")
    synced = w.manager._audio_caught_up[(w.user, book.abs_id)]["ts"]
    state = w.audio_state(synced + 5)
    assert w.manager.hold_audio_step(w.user, book, state) is True
    w.db.save_state(w.db.get_states_for_book(book.abs_id)[0])
    assert w.manager.hold_audio_step(w.user, book, state) is False


def test_a_failed_follower_is_not_left_behind(world):
    """After a write that failed, every step syncs as before until the follower took one."""
    w = world(offset=OTHER_SCALE)
    w.play(70)
    w.reader.fails = True
    place, _ = w.play(70, start=7270)
    w.cycles.clear()
    place, _ = w.play(40, start=place)
    assert len(w.cycles) >= 3
    w.reader.fails = False
    place, _ = w.play(14, start=place)
    w.run(10)
    assert w.reader_at() == pytest.approx(place, abs=8)


def test_a_short_book_keeps_its_smaller_step(world):
    """0.5% of a one-hour book is 18 s: the apps may not drift further apart than that."""
    w = world(duration=3600.0, at=1200.0)
    book, sm = w.db.get_book("bookorbit:1"), w.manager
    synced = sm._audio_caught_up[(w.user, book.abs_id)]

    def waits(step):
        return sm.hold_audio_step(w.user, book, w.audio_state(synced["ts"] + step))

    assert [waits(17), waits(19), waits(-1)] == [True, False, False]
    assert waits(0) is True and synced["held"] is False, "at the synced place itself nothing is left to finish"


def test_one_readers_sync_never_holds_anothers_steps(world):
    w = world()
    w.play(70)
    book = w.db.get_book("bookorbit:1")
    synced = w.manager._audio_caught_up[(w.user, book.abs_id)]["ts"]
    state = w.audio_state(synced + 5)
    assert w.manager.hold_audio_step(w.user, book, state) is True
    assert w.manager.hold_audio_step(w.user + 1, book, state) is False


def test_settle_wait_still_waits_its_full_time(world, monkeypatch, caplog):
    caplog.set_level("INFO")
    w = world(offset=OTHER_SCALE)
    place, _ = w.play(70)
    monkeypatch.setenv("BOOKORBIT_AUDIO_POLL_WAIT_FOR_SETTLE", "true")
    w.cycles.clear()
    caplog.clear()
    w.play(130, start=place)
    assert w.cycles == []
    w.run(80)
    assert w.cycles == []
    w.run(20)
    assert len(w.cycles) == 1
    assert "waiting for position to settle" in caplog.text
    assert "too little for a sync yet" not in caplog.text


def test_custom_polling_syncs_every_step_as_before(world):
    """Its next look can be minutes away, so nothing is held there."""
    w = world(offset=OTHER_SCALE)
    place, _ = w.play(70)
    w.run(25)
    w.cycles.clear()
    w.listener(place + 5)
    w.poller._poll_client_for_user("BookOrbitAudio", w.clients["BookOrbitAudio"], w.user,
                                   w.db.get_books_by_status("active"), False)
    assert len(w.cycles) == 1


def test_listening_right_after_our_own_write_is_kept(world):
    """KOReader moves the audiobook, then the listener plays on: their place is not mistaken for ours."""
    w = world(offset=OTHER_SCALE)
    w.reader.pct, w.reader.xpath = 9000 / DURATION + OTHER_SCALE, "/body/p[9000]"
    w.manager.sync_cycle(target_abs_id="bookorbit:1", user_id=w.user)
    assert w.server.audio[1]["positionMs"] == pytest.approx(9000_000, abs=1000)
    w.run(20)
    w.cycles.clear()
    w.listener(9010)
    w.run(10)
    assert len(w.cycles) == 1
    assert w.reader_at() == pytest.approx(9010, abs=0.1)


OFFSETS = [-0.008, -0.0055, SAME_SCALE, 0.0055, OTHER_SCALE]


@pytest.mark.parametrize("wait", [0, 25])
@pytest.mark.parametrize("play, page", [(80, 16), (80, -10), (120, 10), (120, 25), (120, -25)])
@pytest.mark.parametrize("offset", OFFSETS)
def test_a_page_turned_in_the_web_reader_after_listening_stays(world, offset, play, page, wait):
    """7277 heard, 7270 synced, web reader read on to 7286: opening KOReader put it back to 7277."""
    w = world(offset=offset)
    place, _ = w.play(play)
    want = w.web_at() + page
    w.read_in_bookorbit(want)
    w.run(wait)
    w.open_koreader()
    w.run(330)
    done = len(w.saved)
    w.open_koreader()
    assert len(w.saved) == done, "nothing is written again once the others are there"
    assert w.web_at() == pytest.approx(want, abs=0.1)
    assert w.audio_at() == place
    assert w.reader_at() == pytest.approx(place, abs=0.1), "the held listening still reaches the app that was not used"


@pytest.mark.parametrize("wait", [0, 7, 15])
@pytest.mark.parametrize("offset", OFFSETS)
def test_a_page_turned_as_the_held_listening_passes_a_minute_stays(world, offset, wait):
    """7333 heard, 7270 synced: the audiobook would sync by itself at the next check."""
    w = world(offset=offset)
    place, _ = w.play(133)
    assert place - w.web_at() > 60
    want = w.web_at() + 16
    w.read_in_bookorbit(want)
    w.run(wait)
    w.open_koreader()
    w.run(330)
    assert w.web_at() == pytest.approx(want, abs=0.1)
    assert w.reader_at() == pytest.approx(place, abs=0.1)


@pytest.mark.parametrize("finished_before", [0, 25])
@pytest.mark.parametrize("more", [30, 120])
@pytest.mark.parametrize("offset", OFFSETS)
def test_playing_on_after_a_page_brings_the_web_reader_along_again(world, offset, more, finished_before):
    w = world(offset=offset)
    place, _ = w.play(80)
    w.run(finished_before)
    w.read_in_bookorbit(place + 16)
    w.run(25)
    place, _ = w.play(more, start=place)
    w.run(21)
    assert [w.web_at(), w.reader_at()] == pytest.approx([place, place], abs=0.1)


@pytest.mark.parametrize("offset", OFFSETS)
def test_every_page_of_the_web_reader_stays(world, offset):
    w = world(offset=offset)
    place, _ = w.play(80)
    for page in range(1, 6):
        w.read_in_bookorbit(place + 12 * page)
        w.open_koreader()
        w.run(20)
        assert w.web_at() == pytest.approx(place + 12 * page, abs=0.1)
    assert w.audio_at() == place


@pytest.mark.parametrize("offset", OFFSETS)
def test_a_page_saved_by_koreader_over_a_held_step_stays(world, offset):
    w = world(offset=offset)
    place, _ = w.play(120)
    w.read_on_koreader(place + 25)
    w.open_koreader()
    w.run(330)
    assert w.reader_at() == pytest.approx(place + 25, abs=0.1)
    follows = abs(offset) >= 0.0055  # as usual, a move this small is passed on only where the percentages differ
    assert w.audio_at() == pytest.approx(place + 25 if follows else place, abs=0.1)


@pytest.mark.parametrize("offset", [o for o in OFFSETS if o != SAME_SCALE])
def test_a_device_saving_the_place_it_was_given_is_not_a_page(world, offset):
    """KOReader opened at 72.7230% and saved the very same location as 72.8600%, its own count of the book.

    'BookOrbitAudio' leaves ['KoSync'] alone: when playback stopped there, KOReader stayed behind.
    Where the percentages agree, one small step by itself moves nobody, as without a hold.
    """
    w = world(offset=offset)
    place, _ = w.play(80)
    w.open_koreader()
    w.read_on_koreader(place, percent_off=0.0014)
    end, _ = w.play(7, start=place)
    w.run(25)
    assert end > place
    assert w.reader_at() == pytest.approx(end, abs=0.1)
    assert w.web_at() == pytest.approx(end, abs=0.1)
    assert w.audio_at() == end


@pytest.mark.parametrize("offset", OFFSETS)
def test_an_old_page_replayed_by_a_device_is_corrected_as_without_a_hold(world, offset):
    """More than half a minute back: the rewind rules decide, not the order of the last saves."""
    ends = []
    for hold in (False, True):
        w = world(offset=offset, hold=hold)
        place, _ = w.play(120)
        w.read_on_koreader(place - 600)
        w.open_koreader()
        w.run(330)
        ends.append([w.audio_at(), round(w.web_at()), round(w.reader_at())])
    assert ends[0] == ends[1] == [place] * 3


def test_a_finished_hold_does_not_come_back(world):
    """KOReader's sync finished the step; the next check found the same place and held it again."""
    w = world()
    place, _ = w.play(80)
    w.open_koreader()
    assert w.reader_at() == pytest.approx(place, abs=0.1)
    w.run(130)
    assert w.manager._audio_caught_up[(w.user, "bookorbit:1")]["held"] is False
    done = len(w.saved)
    w.listener(place + 8)
    w.run(40)
    assert len(w.saved) == done, "one small step by itself moves nobody, as without a hold"


def test_a_small_step_back_ends_the_hold(world):
    """The held seconds are gone then; a later small step must not be finished in their name."""
    w = world()
    w.play(80)
    synced = w.manager._audio_caught_up[(w.user, "bookorbit:1")]["ts"]
    w.listener(synced - 2)
    w.run(130)
    done = len(w.saved)
    w.listener(synced + 8)
    w.run(40)
    assert len(w.saved) == done


@pytest.mark.parametrize("change", ["audio", "ebook", "document"])
def test_a_hold_ends_when_another_copy_is_linked(world, change):
    """The replacement audiobook's own older place, 11 s further, was taken for new listening."""
    ends = []
    for hold in (False, True):
        w = world(hold=hold)
        w.play(80)
        remembered = w.manager._audio_caught_up[(w.user, "bookorbit:1")]
        assert w.reader_at() == pytest.approx(remembered["ts"], abs=0.1)
        book = w.db.get_book("bookorbit:1")
        w.server.add(2, remembered["ts"] + 11, (remembered["ts"] + 11) / DURATION + SAME_SCALE)
        if change == "document":
            book.kosync_doc_id = "f" * 32
            w.db.save_book(book)
        else:
            w.db.set_user_bookorbit_link(
                w.user, book.abs_id, **{"ebook_id": "1", "audio_id": "1", f"{change}_id": "2"})
        if change == "audio":
            now = w.clients["BookOrbitAudio"].get_service_state(book, None)
            assert w.manager.hold_audio_step(w.user, book, now) is False
        w.open_koreader()
        ends.append((w.reader_at(), w.web_at(), w.server.ebook[2]["percentage"], w.audio_at()))
        if hold:
            assert w.manager._audio_caught_up.get((w.user, book.abs_id)) is not remembered
    assert ends[0] == ends[1], "the usual rules decide, as if nothing had been held"


def test_a_proven_rewind_on_koreader_leads_over_a_held_step(world):
    """Held listening is no movement against it: without a hold the audiobook had been synced before."""
    ends = []
    for hold in (False, True):
        w = world(offset=OTHER_SCALE, hold=hold)
        place, _ = w.play(120)
        w.manager._rewind_trust = lambda abs_id, config, name, *_: (name == "KoSync", "read on from there")
        w.read_on_koreader(place - 600)
        w.open_koreader()
        ends.append([round(at) for at in (w.reader_at(), w.web_at(), w.audio_at())])
    assert ends[0] == ends[1] == [place - 600] * 3


def test_a_jump_in_the_audiobook_after_a_page_takes_the_web_reader_along(world):
    """Both since the last look, so nobody knows which came first; a jump is ordinary movement."""
    w = world(offset=OTHER_SCALE)
    place, _ = w.play(80)
    w.run(25)
    w.read_in_bookorbit(place + 16)
    w.listener(place + 400)
    w.run(40)
    assert [w.web_at(), w.reader_at()] == pytest.approx([place + 400] * 2, abs=0.1)


def test_one_step_of_listening_after_a_page_is_newer_than_the_page(world):
    w = world(offset=OTHER_SCALE)
    place, _ = w.play(80)
    w.run(25)
    w.read_in_bookorbit(place + 16)
    w.open_koreader()
    assert w.web_at() == pytest.approx(place + 16, abs=0.1)
    w.listener(place + 30)
    w.run(40)
    assert [w.web_at(), w.reader_at()] == pytest.approx([place + 30] * 2, abs=0.1)


def test_an_app_that_rounds_its_place_was_not_used(world):
    """Grimmory answers up to 20 s beside what was written; only a clear move counts there."""
    w = world()
    book, change = w.db.get_book("bookorbit:1"), w.manager._place_change

    def moved(name, seconds):
        return bool(change(name, {"pct": 0.2}, {"pct": 0.2 + seconds / DURATION}, book))

    assert [moved("BookLore", s) for s in (17, 40, -40)] == [False, True, True]
    assert [moved(name, s) for name in ("BookOrbit", "KoSync") for s in (0.1, 3, -3)] == [False, True, True] * 2


def test_listening_finished_beside_a_page_is_still_recorded_as_listening(world):
    w = world(offset=OTHER_SCALE)
    place, _ = w.play(120)
    synced = w.manager._audio_caught_up[(w.user, "bookorbit:1")]["ts"]
    w.manager._record_reading_movement = record = MagicMock()
    w.read_in_bookorbit(place + 10)
    w.open_koreader()
    leader, state = record.call_args.args[1:3]
    assert (leader, state.current["ts"]) == ("BookOrbitAudio", place)
    assert state.previous_pct == pytest.approx(synced / DURATION)
