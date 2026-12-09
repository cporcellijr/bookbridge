"""Fast Kindle hot-book reads through the real per-reader poll path."""

import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

from src.services import write_tracker
from src.services.annotation_sync_service import AnnotationSyncService
from src.services.client_poller import ClientPoller
from src.utils.logging_utils import PersistentConditionLogger


class KindleAccountWatchRealPollTests(unittest.TestCase):
    def setUp(self):
        self.db = MagicMock()
        self.books = {name: SimpleNamespace(abs_id=name, abs_title=name, ebook_filename=f"{name}.epub")
                      for name in ("a", "b", "c", "d", "unlinked", "inactive")}
        self.db.get_books_by_status.return_value = [self.books[n] for n in ("a", "b", "c", "d", "unlinked")]
        self.claims = {1: {"a", "b", "c", "unlinked", "inactive"}, 2: {"a", "b", "d"}}
        self.links = {1: [("a", "linked"), ("b", "linked"), ("c", "linked"),
                          ("unlinked", "suggested"), ("inactive", "linked")],
                      2: [("a", "linked"), ("b", "linked"), ("d", "linked")]}
        self.db.get_linked_abs_ids.side_effect = lambda uid: self.claims[uid]
        self.db.get_kindle_links.side_effect = lambda uid, serial: [
            {"abs_id": name, "status": status, "doc_id": f"{serial}:{name}"}
            for name, status in self.links[uid]]
        self.states = {
            1: [("a", "kindle", 10), ("a", "bookorbitaudio", 90), ("b", "kosync", 80),
                ("c", "kindle", 70), ("unlinked", "kindle", 999), ("inactive", "kindle", 998)],
            2: [("a", "kindle", 20), ("b", "kindle", 30), ("d", "abs", 40)],
        }
        self.db.get_all_states.side_effect = lambda uid, abs_ids: [
            SimpleNamespace(abs_id=name, client_name=client, last_updated=stamp, user_id=uid)
            for name, client, stamp in self.states[uid] if name in abs_ids]
        self.poller = ClientPoller(self.db, Mock(), {})
        self.clients = {uid: MagicMock() for uid in (1, 2)}
        self.positions = {(uid, name): 0.5 for uid in self.clients for name in self.books}
        for uid, client in self.clients.items():
            client._device.return_value = {"device_serial": f"serial-{uid}"}
            client._throttled.return_value = False
            client.is_configured.return_value = True
            client.supports_book.side_effect = lambda book, uid=uid: (book.abs_id, "linked") in self.links[uid]
            client.get_service_state.side_effect = lambda book, prev_state=None, uid=uid: self.read(uid, book)
        self.poller._poll_targets = Mock(return_value=list(self.clients.items()))
        self.poller.kindle_annotation_trigger = Mock()
        self.now = 100
        for p in (
            patch.dict("os.environ", {"INSTANT_SYNC_ENABLED": "on", "KINDLE_POLL_MODE": "global",
                                      "KINDLE_POLL_WAIT_FOR_SETTLE": "false"}),
            patch("src.services.client_poller.time.monotonic", side_effect=lambda: self.now),
            patch("src.services.client_poller.threading.Thread"),
            patch("src.services.client_poller.get_persistent_condition_logger",
                  return_value=PersistentConditionLogger()),
            patch.object(write_tracker, "_recent_writes", {}),
        ):
            obj = p.start()
            self.addCleanup(p.stop)
            if getattr(p, "attribute", None) == "Thread":
                obj.side_effect = lambda target, kwargs, daemon: SimpleNamespace(start=lambda: target(**kwargs))

    def read(self, uid, book):
        pct = self.positions[uid, book.abs_id]
        if pct is None:
            return None
        binding = f"serial-{uid}:{book.abs_id}"
        offset = int(pct * 10000)
        return SimpleNamespace(current={"pct": pct, "kindle_doc": binding, "kindle_offset": offset,
                                        "_position_marker": f"{binding}:{offset}"}, follower_only=False)

    def reads(self, uid):
        return [call.args[0].abs_id for call in self.clients[uid].get_service_state.call_args_list]

    def tick(self, seconds=30):
        self.poller._watch_kindle_account()
        self.now += seconds

    def only_reader_one(self):
        self.poller._poll_targets.return_value = [(1, self.clients[1])]

    def test_two_newest_per_reader_across_clients(self):
        self.tick()
        self.assertEqual(self.reads(1), ["a", "b"])
        self.assertEqual(self.reads(2), ["d", "b"])
        self.db.get_all_states.assert_any_call(1, abs_ids={"a", "b", "c"})
        self.db.get_all_states.assert_any_call(2, abs_ids={"a", "b", "d"})
        self.states[1].append(("c", "abs", 100))
        self.tick()
        self.assertEqual(self.reads(1), ["a", "b", "c", "a"])
        self.assertEqual(self.reads(2), ["d", "b", "d", "b"])
        self.assertEqual(self.poller._last_poll, {})

    def test_unlinked_inactive_and_other_readers_books_not_selected(self):
        self.only_reader_one()
        self.links[1] = [("c", "linked"), ("unlinked", "suggested"), ("inactive", "linked")]
        self.tick()
        self.assertEqual(self.reads(1), ["c"])
        self.db.get_all_states.assert_called_once_with(1, abs_ids={"c"})
        self.db.get_books_by_status.assert_called_once_with('active')

    def test_spacing_per_reader(self):
        self.only_reader_one()
        self.tick(10)
        self.poller._poll_targets.return_value = list(self.clients.items())
        self.tick(19)
        self.tick(1)
        self.assertEqual(self.reads(1), ["a", "b"])
        self.assertEqual(self.reads(2), ["d", "b"])
        self.tick(10)
        self.assertEqual(self.reads(1), ["a", "b", "a", "b"])
        self.assertEqual(self.reads(2), ["d", "b"])
        self.tick()
        self.assertEqual(self.reads(2), ["d", "b", "d", "b"])

    def test_throttled_reader_skipped(self):
        self.clients[1]._throttled.return_value = True
        self.tick()
        self.assertEqual(self.reads(1), [])
        self.assertEqual(self.reads(2), ["d", "b"])

    def test_instant_sync_off(self):
        with patch.dict("os.environ", {"INSTANT_SYNC_ENABLED": "false"}):
            self.tick()
        self.poller._poll_targets.assert_not_called()
        self.assertEqual(self.reads(1), [])
        self.assertEqual(self.reads(2), [])

    def test_disconnected_reader_skipped(self):
        self.clients[1]._device.return_value = None
        self.tick()
        self.assertEqual(self.reads(1), [])
        self.assertEqual(self.reads(2), ["d", "b"])
        self.db.get_kindle_links.assert_called_once_with(2, "serial-2")
        self.assertNotIn(1, self.poller._kindle_last_check)

    def test_custom_mode_also_reads(self):
        with patch.dict("os.environ", {"KINDLE_POLL_MODE": "custom"}):
            self.tick()
        self.assertEqual(self.reads(1), ["a", "b"])

    def test_reader_failure_does_not_skip_next(self):
        self.db.get_kindle_links.side_effect = [RuntimeError("selection failed"),
                                               [{"abs_id": "d", "status": "linked"}]]
        self.tick()
        self.assertEqual(self.reads(1), [])
        self.assertEqual(self.reads(2), ["d"])

    def test_move_on_either_book_triggers_sync_and_one_highlight_pass(self):
        self.only_reader_one()
        self.tick()
        self.poller.kindle_annotation_trigger.assert_not_called()
        self.positions[1, "b"] = 0.6
        with self.assertLogs("src.services.client_poller", level="INFO") as logs:
            self.tick()
        self.assertTrue(any("Kindle poll: 'b' moved" in line for line in logs.output))
        self.poller._sync_manager.sync_cycle.assert_called_once_with(target_abs_id="b", user_id=1)
        self.poller.kindle_annotation_trigger.assert_called_once_with(user_id=1)
        self.poller._sync_manager.sync_cycle.reset_mock()
        self.poller.kindle_annotation_trigger.reset_mock()
        self.positions[1, "a"] = 0.7
        self.positions[1, "b"] = 0.8
        self.tick()
        self.assertEqual(self.poller._sync_manager.sync_cycle.call_count, 2)
        self.poller.kindle_annotation_trigger.assert_called_once_with(user_id=1)

    def test_no_move_or_first_sighting_does_nothing(self):
        self.only_reader_one()
        self.tick()
        self.tick()
        self.assertEqual(self.reads(1), ["a", "b", "a", "b"])
        self.poller._sync_manager.sync_cycle.assert_not_called()
        self.poller.kindle_annotation_trigger.assert_not_called()

    def test_own_write_echo_ignored(self):
        self.only_reader_one()
        self.tick()
        write_tracker.record_write("Kindle", "a", 0.6, user_id=1, marker="serial-1:a:6000")
        self.positions[1, "a"] = 0.6
        self.tick()
        self.poller._sync_manager.sync_cycle.assert_not_called()
        self.poller.kindle_annotation_trigger.assert_not_called()

    def test_held_book_settles_on_next_read(self):
        self.only_reader_one()
        with patch.dict("os.environ", {"KINDLE_POLL_WAIT_FOR_SETTLE": "true"}):
            self.tick()
            self.positions[1, "a"] = 0.6
            self.tick()
            self.poller._sync_manager.sync_cycle.assert_not_called()
            self.poller.kindle_annotation_trigger.assert_called_once_with(user_id=1)
            self.tick()
        self.poller._sync_manager.sync_cycle.assert_called_once_with(target_abs_id="a", user_id=1)
        self.poller.kindle_annotation_trigger.assert_called_once_with(user_id=1)

    def test_failed_read_retried_on_next_tick(self):
        self.only_reader_one()
        self.tick()
        self.positions[1, "a"] = None
        self.tick()
        self.poller._sync_manager.sync_cycle.assert_not_called()
        self.positions[1, "a"] = 0.6
        self.tick()
        self.poller._sync_manager.sync_cycle.assert_called_once_with(target_abs_id="a", user_id=1)


class KindleTriggeredAnnotationTests(unittest.TestCase):
    def setUp(self):
        self.service = AnnotationSyncService(MagicMock())
        self.service._kindle_sync = Mock()
        self.service._kindle_sync.sync_user.return_value = True
        self.service._enumerate_users = Mock(return_value=[
            (1, {"KINDLE_ANNOTATION_SYNC": "false"}), (2, {"KINDLE_ANNOTATION_SYNC": "on"})
        ])

    @patch("src.services.annotation_sync_service._highlight_sync_scheduled", return_value=True)
    def test_lock_held_skips(self, scheduled):
        with self.service._lock:
            self.assertFalse(self.service.sync_kindle_user(2))
        self.service._kindle_sync.sync_user.assert_not_called()

    @patch("src.services.annotation_sync_service._highlight_sync_scheduled", return_value=False)
    def test_disabled_schedule_skips(self, scheduled):
        self.assertFalse(self.service.sync_kindle_user(2))
        self.service._kindle_sync.sync_user.assert_not_called()

    @patch("src.services.annotation_sync_service._highlight_sync_scheduled", return_value=True)
    def test_per_reader_setting_and_both_truthy_spellings(self, scheduled):
        self.assertFalse(self.service.sync_kindle_user(1))
        self.service._kindle_sync.sync_user.assert_not_called()
        for value in ("true", "on"):
            creds = {"KINDLE_ANNOTATION_SYNC": value}
            self.service._enumerate_users.return_value = [(2, creds)]
            self.assertTrue(self.service.sync_kindle_user(2))
            self.service._kindle_sync.sync_user.assert_called_with(2, creds)
        self.assertEqual(self.service._kindle_sync.sync_user.call_count, 2)
        self.assertFalse(self.service._lock.locked())
