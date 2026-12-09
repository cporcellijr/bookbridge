"""Account-wide Kindle trigger: isolated reader, bounded GETs, existing poll path."""

import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

from src.api.kindle_client import KindleDocumentNotFound, KindleRateLimited
from src.services.annotation_sync_service import AnnotationSyncService
from src.services.client_poller import ClientPoller
from src.utils.logging_utils import PersistentConditionLogger


class _WatchBase(unittest.TestCase):
    def setUp(self):
        self.db = MagicMock()
        self.db.get_kindle_links.return_value = [
            {"status": "suggested", "doc_id": "suggested"},
            {"status": "linked", "doc_id": "first"},
            {"status": "linked", "doc_id": "second"},
        ]
        self.books = [SimpleNamespace(abs_id="book")]
        self.db.get_books_by_status.return_value = self.books
        self.poller = ClientPoller(self.db, Mock(), {})
        self.clients = {uid: MagicMock() for uid in (1, 2)}
        for uid, client in self.clients.items():
            client._device.return_value = {"device_serial": f"serial-{uid}"}
            client._throttled.return_value = False
        self.poller._poll_targets = Mock(return_value=list(self.clients.items()))
        self.poller._poll_client_for_user = Mock()
        for uid in self.clients:
            self.poller._last_known[(uid, "Kindle", "book")] = ("state", 0.5, ())
        self.poller.kindle_annotation_trigger = Mock()
        self.now = 100
        self.readers = {uid: Mock() for uid in self.clients}
        for p in (
            patch.dict("os.environ", {"INSTANT_SYNC_ENABLED": "on", "KINDLE_POLL_MODE": "global",
                                      "KINDLE_POLL_WAIT_FOR_SETTLE": "false"}),
            patch("src.services.client_poller.time.monotonic", side_effect=lambda: self.now),
            patch("src.api.kindle_client.KindleClient", side_effect=lambda d: self.readers[int(d["device_serial"][-1])]),
            patch("src.services.client_poller.threading.Thread"),
            patch("src.services.client_poller.get_persistent_condition_logger",
                  return_value=PersistentConditionLogger()),
        ):
            obj = p.start()
            self.addCleanup(p.stop)
            if getattr(p, "attribute", None) == "Thread":
                self.thread = obj
                obj.side_effect = lambda target, kwargs, daemon: SimpleNamespace(start=lambda: target(**kwargs))
        for reader in self.readers.values():
            reader.get_account_change_counter.return_value = 100

    def polls(self):
        return [(c.args[2], [b.abs_id for b in c.args[3]]) for c in self.poller._poll_client_for_user.call_args_list]

    def tick(self, seconds=30):
        self.poller._watch_kindle_account()
        self.now += seconds

class KindleAccountWatchTests(_WatchBase):
    def test_baseline_and_unchanged_are_not_triggers(self):
        self.tick()
        self.tick()
        self.poller._poll_client_for_user.assert_not_called()
        self.poller.kindle_annotation_trigger.assert_not_called()
        for reader in self.readers.values():
            self.assertEqual(reader.get_account_change_counter.call_count, 2)

    def test_baseline_caches_uncached_books_so_first_change_is_a_move(self):
        cold = SimpleNamespace(abs_id="cold")
        self.db.get_books_by_status.return_value = self.books + [cold]
        self.tick()
        self.assertEqual(
            [c.args for c in self.poller._poll_client_for_user.call_args_list],
            [("Kindle", self.clients[1], 1, [cold], False), ("Kindle", self.clients[2], 2, [cold], False)],
        )
        self.poller.kindle_annotation_trigger.assert_not_called()

    def test_change_triggers_only_that_reader_once(self):
        self.tick()
        self.readers[2].get_account_change_counter.return_value = 101
        self.tick()
        self.tick()
        self.assertEqual(self.polls(), [(2, ["book"])])
        self.poller.kindle_annotation_trigger.assert_called_once_with(user_id=2)
        self.thread.assert_called_once_with(target=self.poller.kindle_annotation_trigger, kwargs={"user_id": 2}, daemon=True)
        self.assertEqual(self.poller._last_poll, {})

    def test_spacing_is_per_reader(self):
        self.tick(29)
        self.tick(1)
        for reader in self.readers.values():
            self.assertEqual(reader.get_account_change_counter.call_count, 1)
        self.tick()
        for reader in self.readers.values():
            self.assertEqual(reader.get_account_change_counter.call_count, 2)

    def test_throttled_reader_is_skipped(self):
        self.clients[1]._throttled.return_value = True
        self.tick()
        self.readers[1].get_account_change_counter.assert_not_called()
        self.readers[2].get_account_change_counter.assert_called_once()

    def test_instant_sync_off(self):
        with patch.dict("os.environ", {"INSTANT_SYNC_ENABLED": "false"}):
            self.tick()
        self.poller._poll_targets.assert_not_called()
        for reader in self.readers.values():
            reader.get_account_change_counter.assert_not_called()

    def test_disconnected_reader_and_no_links(self):
        self.clients[1]._device.return_value = None
        self.db.get_kindle_links.return_value = [{"status": "suggested", "doc_id": "not-linked"}]
        self.tick()
        self.db.get_kindle_links.assert_called_once_with(2, "serial-2")
        for reader in self.readers.values():
            reader.get_account_change_counter.assert_not_called()

    def test_probe_fallback_after_404(self):
        self.readers[1].get_account_change_counter.side_effect = [KindleDocumentNotFound("first"), 100, 101]
        self.tick(10)
        self.tick(20)
        self.readers[1].get_account_change_counter.assert_called_once_with("first")
        self.tick()
        self.poller._poll_client_for_user.assert_not_called()
        self.tick()
        self.assertEqual([c.args[0] for c in self.readers[1].get_account_change_counter.call_args_list],
                         ["first", "second", "second"])
        self.assertEqual(self.polls(), [(1, ["book"])])

    def test_empty_probe_does_not_replace_baseline(self):
        self.readers[1].get_account_change_counter.side_effect = [100, None, 101]
        self.tick()
        self.tick()
        self.poller._poll_client_for_user.assert_not_called()
        self.tick()
        self.readers[1].get_account_change_counter.assert_called_with("second")
        self.assertEqual(self.polls(), [(1, ["book"])])

    def test_rate_limit_is_routed_and_next_reader_continues(self):
        error = KindleRateLimited(300)
        self.readers[1].get_account_change_counter.side_effect = error
        self.tick()
        self.clients[1]._amazon_error.assert_called_once_with(error, "first", "change check")
        self.readers[2].get_account_change_counter.assert_called_once()

    def test_unexpected_failure_isolated(self):
        self.clients[1]._device.side_effect = RuntimeError("test")
        self.tick()
        self.readers[2].get_account_change_counter.assert_called_once()

    def test_new_serial_gets_own_baseline(self):
        self.tick()
        self.clients[1]._device.return_value = {"device_serial": "new-serial-1"}
        self.readers[1].get_account_change_counter.return_value = 101
        self.tick()
        self.poller._poll_client_for_user.assert_not_called()
        self.poller.kindle_annotation_trigger.assert_not_called()

    def test_device_changed_during_probe_drops_result(self):
        self.tick()
        self.clients[1]._device.side_effect = [{"device_serial": "serial-1"}, {"device_serial": "new-serial-1"}]
        self.readers[1].get_account_change_counter.return_value = 101
        self.tick()
        self.poller._poll_client_for_user.assert_not_called()


class KindleAccountWatchRealPollTests(_WatchBase):
    """The watch driving the real per-book poll: a detected change is never consumed unsynced."""

    def setUp(self):
        super().setUp()
        del self.poller._poll_client_for_user
        self.poller._last_known.clear()
        self.poller._poll_targets.return_value = [(1, self.clients[1])]
        self.db.get_linked_abs_ids.return_value = {"book"}
        self.books[0].abs_title = "Book"
        self.books[0].ebook_filename = "book.epub"
        self.positions = [0.5]
        self.clients[1].is_configured.return_value = True
        self.clients[1].supports_book.return_value = True
        self.clients[1].get_service_state.side_effect = self.read

    def read(self, book, prev_state=None):
        pct = self.positions.pop(0) if len(self.positions) > 1 else self.positions[0]
        return None if pct is None else SimpleNamespace(current={"pct": pct}, follower_only=False)

    def synced(self):
        return self.poller._sync_manager.sync_cycle.call_count

    def test_failed_read_after_change_is_retried(self):
        self.positions = [0.5, None, 0.6]
        self.tick()
        self.readers[1].get_account_change_counter.return_value = 101
        self.tick()
        self.assertEqual(self.synced(), 0)
        self.tick()
        self.assertEqual(self.synced(), 1)

    def test_failed_priming_still_syncs_the_first_change(self):
        self.positions = [None, 0.6]
        self.tick()
        self.readers[1].get_account_change_counter.return_value = 101
        self.tick()
        self.assertEqual(self.synced(), 1)

    def test_held_book_settles_without_another_counter_change(self):
        self.positions = [0.5, 0.6]
        with patch.dict("os.environ", {"KINDLE_POLL_WAIT_FOR_SETTLE": "true"}):
            self.tick()
            self.readers[1].get_account_change_counter.return_value = 101
            self.tick()
            self.assertEqual(self.synced(), 0)
            self.tick()
        self.assertEqual(self.synced(), 1)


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
