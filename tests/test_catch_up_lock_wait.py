"""A reconnect catch-up has no queue entry, so it must outwait a long cycle (Codex P2-5)."""

from unittest.mock import MagicMock

from src.sync_manager import SyncManager


def _manager() -> SyncManager:
    manager = SyncManager.__new__(SyncManager)
    manager._sync_lock = MagicMock()
    manager._sync_lock.acquire.return_value = False
    manager._queue_pending_sync = MagicMock()
    return manager


def test_untargeted_catch_up_waits_out_a_long_cycle():
    manager = _manager()
    manager.sync_cycle(wait_for_lock=True)
    manager._sync_lock.acquire.assert_called_once_with(timeout=900)


def test_targeted_instant_sync_still_waits_ten_seconds_then_queues():
    manager = _manager()
    manager.sync_cycle(target_abs_id="book-1", wait_for_lock=True)
    manager._sync_lock.acquire.assert_called_once_with(timeout=10)
    manager._queue_pending_sync.assert_called_once_with("book-1", user_id=None)
