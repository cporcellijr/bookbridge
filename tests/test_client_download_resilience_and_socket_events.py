"""Tests for BookOrbit _read_book_file 401 retry/path sanitization, atomic EPUB writes, and ABS user_updated."""

from types import SimpleNamespace

import os
import stat
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from src.api.bookorbit_client import BookOrbitClient
from src.services.abs_socket_listener import ABSSocketListener
from src.sync_manager import SyncManager
from src.utils.logging_utils import get_persistent_condition_logger

class _ImmediateThread:
    def __init__(self, target=None, kwargs=None, daemon=None):
        self._target = target
        self._kwargs = kwargs or {}

    def start(self):
        if self._target:
            self._target(**self._kwargs)

class _RespCtx:
    def __init__(self, status_code: int, payload: bytes = b"ok", on_exit=None):
        self.status_code = status_code
        self.payload = payload
        self.closed = False
        self._on_exit = on_exit

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.closed = True
        if self._on_exit:
            self._on_exit()
        return False

class TestBookOrbitReadBookFile(unittest.TestCase):
    def setUp(self):
        get_persistent_condition_logger().reset()
        self.addCleanup(get_persistent_condition_logger().reset)

    def _make_client(self, *, api_key: str = ""):
        client = BookOrbitClient.__new__(BookOrbitClient)
        client.session = MagicMock()
        client._token_lock = threading.Lock()
        client._token = "expired-jwt"
        client._token_timestamp = 12345
        client._get_base_url = lambda: "https://bo.example"
        client._get_username = lambda: "alice"
        client._get_api_key = lambda: api_key
        return client

    def test_rejects_unsafe_file_id(self):
        client = self._make_client()
        client._get_fresh_token = MagicMock(return_value="tok")
        self.assertFalse(client._read_book_file("../secret", lambda r: True))
        client.session.get.assert_not_called()

    def test_retries_once_on_401_for_jwt_login_after_closing_response(self):
        client = self._make_client(api_key="")
        events = []
        first_resp = _RespCtx(401, on_exit=lambda: events.append("resp1_closed"))
        second_resp = _RespCtx(200, b"data", on_exit=lambda: events.append("resp2_closed"))

        def _get_fresh_token():
            events.append(("get_token", client._token))
            if len([e for e in events if isinstance(e, tuple)]) == 1:
                return "expired-jwt"
            client._token = "fresh-jwt"
            return "fresh-jwt"

        client._get_fresh_token = MagicMock(side_effect=_get_fresh_token)
        seen_headers = []

        def _fake_get(url, headers=None, **kwargs):
            seen_headers.append(dict(headers or {}))
            return first_resp if len(seen_headers) == 1 else second_resp

        client.session.get.side_effect = _fake_get
        result = client._read_book_file("42", lambda r: r.payload)

        self.assertEqual(result, b"data")
        self.assertEqual(len(seen_headers), 2)
        self.assertEqual(seen_headers[0]["Authorization"], "Bearer expired-jwt")
        self.assertEqual(seen_headers[1]["Authorization"], "Bearer fresh-jwt")
        # Response 1 must close BEFORE the second token fetch (avoiding pool/_token_lock deadlock)
        self.assertLess(events.index("resp1_closed"), events.index(("get_token", None)))

    def test_stops_after_second_401_and_handles_missing_refresh_token(self):
        client = self._make_client(api_key="")
        tokens = iter(["jwt-1", "jwt-2"])
        client._get_fresh_token = MagicMock(side_effect=lambda: next(tokens))
        client.session.get.side_effect = [_RespCtx(401), _RespCtx(401)]

        self.assertFalse(client._read_book_file("42", lambda r: True))
        self.assertEqual(client.session.get.call_count, 2)

        client2 = self._make_client(api_key="")
        tokens2 = iter(["jwt-1", None])
        client2._get_fresh_token = MagicMock(side_effect=lambda: next(tokens2))
        client2.session.get.return_value = _RespCtx(401)
        self.assertFalse(client2._read_book_file("42", lambda r: True))
        self.assertEqual(client2.session.get.call_count, 1)

    def test_5xx_retry_closes_response_before_sleeping(self):
        client = self._make_client(api_key="")
        events = []
        client._get_fresh_token = MagicMock(return_value="jwt-1")
        r1 = _RespCtx(503, on_exit=lambda: events.append("r1_closed"))
        r2 = _RespCtx(200, b"ok")
        client.session.get.side_effect = [r1, r2]

        with patch("src.api.bookorbit_client.time.sleep", side_effect=lambda s: events.append(("sleep", s))):
            res = client._read_book_file("42", lambda r: r.payload)

        self.assertEqual(res, b"ok")
        self.assertLess(events.index("r1_closed"), events.index(("sleep", 5)))

    def test_does_not_retry_on_401_for_api_key_and_resolves_condition_on_recovery(self):
        client = self._make_client(api_key="bo_live_key")
        client._get_fresh_token = MagicMock(return_value="bo_live_key")
        client.session.get.return_value = _RespCtx(401)

        with self.assertLogs("src.api.bookorbit_client", level="WARNING") as warn_logs:
            self.assertFalse(client._read_book_file("42", lambda r: True))
        self.assertEqual(client.session.get.call_count, 1)
        self.assertTrue(any("BookOrbit API key refused (401)" in msg for msg in warn_logs.output))

        client.session.get.return_value = _RespCtx(200, b"ok")
        with self.assertLogs("src.api.bookorbit_client", level="INFO") as recover_logs:
            self.assertEqual(client._read_book_file("42", lambda r: r.payload), b"ok")
        self.assertTrue(any("BookOrbit API key accepted again" in msg for msg in recover_logs.output))

class TestSyncManagerAtomicEpubWrite(unittest.TestCase):
    def test_write_bytes_atomic_creates_dir_sets_mode_replaces_and_cleans_up_on_error(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            nested_dir = Path(tmpdir) / "sub"
            target = nested_dir / "book.epub"

            SyncManager._write_bytes_atomic(target, b"initial")
            self.assertEqual(target.read_bytes(), b"initial")
            if os.name != "nt":  # Windows has no POSIX permission bits
                self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o644)

            SyncManager._write_bytes_atomic(target, b"updated")
            self.assertEqual(target.read_bytes(), b"updated")
            self.assertEqual([p.name for p in nested_dir.iterdir()], ["book.epub"])

            with patch("src.sync_manager.os.replace", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    SyncManager._write_bytes_atomic(target, b"corrupt")

            self.assertEqual(target.read_bytes(), b"updated")
            self.assertEqual([p.name for p in nested_dir.iterdir()], ["book.epub"])

            # Non-bytes write error also cleans up temp file without touching target
            with self.assertRaises(TypeError):
                SyncManager._write_bytes_atomic(target, "not-bytes")
            self.assertEqual(target.read_bytes(), b"updated")
            self.assertEqual([p.name for p in nested_dir.iterdir()], ["book.epub"])

class TestABSSocketListenerUserUpdated(unittest.TestCase):
    def setUp(self):
        writes_patch = patch.dict("src.services.write_tracker._recent_writes", clear=True)
        writes_patch.start()
        self.addCleanup(writes_patch.stop)
        thread_patch = patch("src.services.abs_socket_listener.threading.Thread", _ImmediateThread)
        thread_patch.start()
        self.addCleanup(thread_patch.stop)

    def _make_listener(self):
        mock_db = MagicMock()
        mock_sync = MagicMock()
        with patch("src.services.abs_socket_listener.socketio.Client") as mock_sio_cls:
            mock_sio = MagicMock()
            handlers = {}

            def _on(event_name):
                def _decorator(fn):
                    handlers[event_name] = fn
                    return fn
                return _decorator

            mock_sio.on.side_effect = _on
            mock_sio_cls.return_value = mock_sio
            listener = ABSSocketListener(
                abs_server_url="http://abs.local:13378",
                abs_api_token="tok",
                database_service=mock_db,
                sync_manager=mock_sync,
            )
        return listener, mock_db, mock_sync, handlers

    def test_user_updated_wired_and_fires_only_for_changed_active_books_of_same_user(self):
        listener, mock_db, mock_sync, handlers = self._make_listener()
        self.assertIn("user_updated", handlers)
        active_book = MagicMock(abs_id="book-1", abs_title="Active", status="active", user_id=None)
        mock_db.get_book.side_effect = lambda item_id: active_book if item_id == "book-1" else None

        # Seed initial snapshot via init handler
        handlers["init"]({
            "user": {
                "id": "user-1",
                "username": "alice",
                "mediaProgress": [
                    {"libraryItemId": "book-1", "progress": 0.2, "currentTime": 200.0, "isFinished": False, "lastUpdate": 1000},
                    {"libraryItemId": "unknown-1", "progress": 0.5, "currentTime": 500.0, "isFinished": False, "lastUpdate": 1000},
                ],
            }
        })

        # Unchanged audio progress (even with bumped lastUpdate from ebook PATCH) does nothing
        handlers["user_updated"]({
            "id": "user-1",
            "mediaProgress": [
                {"libraryItemId": "book-1", "progress": 0.2, "currentTime": 200.0, "isFinished": False, "lastUpdate": 9999},
            ],
        })
        self.assertEqual(len(listener._pending), 0)

        # Broadcast for a DIFFERENT user on an admin socket is completely ignored
        handlers["user_updated"]({
            "id": "user-2",
            "mediaProgress": [
                {"libraryItemId": "book-1", "progress": 0.9, "currentTime": 900.0, "isFinished": True, "lastUpdate": 2000},
            ],
        })
        self.assertEqual(len(listener._pending), 0)

        # Changed active book triggers pending debounce; unknown book & podcast episode do not
        handlers["user_updated"]({
            "id": "user-1",
            "mediaProgress": [
                {"libraryItemId": "book-1", "progress": 0.3, "currentTime": 300.0, "isFinished": False, "lastUpdate": 2000},
                {"libraryItemId": "unknown-1", "progress": 0.6, "currentTime": 600.0, "isFinished": False, "lastUpdate": 2000},
                {"libraryItemId": "pod-1", "episodeId": "ep-1", "progress": 0.5, "currentTime": 50.0, "isFinished": False},
            ],
        })
        self.assertIn("book-1", listener._pending)
        mock_sync.queue_suggestion.assert_not_called()

    def test_abs_2x_init_payload_still_isolates_other_users_updates(self):
        """ABS 2.39 sends init as {userId, username, usersOnline}: no `user`, no mediaProgress."""
        listener, mock_db, _, handlers = self._make_listener()
        active_book = MagicMock(abs_id="book-1", abs_title="Active", status="active", user_id=None)
        mock_db.get_book.side_effect = lambda item_id: active_book if item_id == "book-1" else None
        handlers["init"]({"userId": "user-1", "username": "alice", "usersOnline": []})
        progress = {"libraryItemId": "book-1", "progress": 0.2, "currentTime": 200.0, "isFinished": False}
        handlers["user_updated"]({"id": "user-1", "mediaProgress": [progress]})  # seeds the baseline
        handlers["user_updated"]({"id": "user-2", "mediaProgress": [dict(progress, progress=0.9, currentTime=900.0)]})
        self.assertEqual(len(listener._pending), 0)
        handlers["user_updated"]({"id": "user-1", "mediaProgress": [dict(progress, progress=0.3, currentTime=300.0)]})
        self.assertIn("book-1", listener._pending)

    def test_abs_2x_first_change_after_connect_fires_from_api_me_baseline(self):
        """#703: the first audio change after an ABS 2.39 connect must sync instantly."""
        listener, mock_db, _, handlers = self._make_listener()
        active_book = MagicMock(abs_id="book-1", abs_title="Active", status="active", user_id=None)
        mock_db.get_book.side_effect = lambda item_id: active_book if item_id == "book-1" else None
        progress = {"libraryItemId": "book-1", "progress": 0.2, "currentTime": 200.0, "isFinished": False}
        me = MagicMock(status_code=200)
        me.json.return_value = {"id": "user-1", "username": "alice", "token": "tok", "mediaProgress": [progress]}
        with patch("src.services.abs_socket_listener.requests.get", return_value=me):
            listener._acquire_socket_token()
        with self.assertLogs("src.services.abs_socket_listener", level="INFO") as logs:
            handlers["init"]({"userId": "user-1", "username": "alice", "usersOnline": []})
        self.assertIn("Authenticated as 'alice'", "\n".join(logs.output))
        self.assertEqual(len(listener._pending), 0)
        handlers["user_updated"]({"id": "user-1", "mediaProgress": [dict(progress, progress=0.3, currentTime=300.0)]})
        self.assertIn("book-1", listener._pending)

    def test_progress_event_updates_snapshot_preventing_duplicate_user_updated_fire(self):
        listener, mock_db, _, handlers = self._make_listener()
        active_book = MagicMock(abs_id="book-1", abs_title="Active", status="active", user_id=None)
        mock_db.get_book.return_value = active_book

        handlers["init"]({
            "user": {
                "id": "user-1",
                "username": "alice",
                "mediaProgress": [
                    {"libraryItemId": "book-1", "progress": 0.1, "currentTime": 100.0, "isFinished": False},
                ],
            }
        })

        # Normal playback arrives via user_item_progress_updated
        handlers["user_item_progress_updated"]({
            "data": {"libraryItemId": "book-1", "progress": 0.4, "currentTime": 400.0, "isFinished": False}
        })
        self.assertIn("book-1", listener._pending)
        listener._pending.clear()

        # Later unrelated user_updated carrying the same 0.4 position must NOT re-fire book-1
        handlers["user_updated"]({
            "id": "user-1",
            "mediaProgress": [
                {"libraryItemId": "book-1", "progress": 0.4, "currentTime": 400.0, "isFinished": False},
            ],
        })
        self.assertNotIn("book-1", listener._pending)

    def test_user_updated_before_init_seeds_without_spam_and_fires_new_book_after_init(self):
        listener, mock_db, _, handlers = self._make_listener()
        active_book = MagicMock(abs_id="book-new", abs_title="New", status="active", user_id=None)
        mock_db.get_book.return_value = active_book

        # Before init: only seeds baseline, does not fire
        handlers["user_updated"]({
            "id": "user-1",
            "mediaProgress": [
                {"libraryItemId": "book-old", "progress": 1.0, "currentTime": 900.0, "isFinished": True},
            ],
        })
        self.assertEqual(len(listener._pending), 0)

        # Newly started book appearing after baseline is seeded fires immediately
        handlers["user_updated"]({
            "id": "user-1",
            "mediaProgress": [
                {"libraryItemId": "book-old", "progress": 1.0, "currentTime": 900.0, "isFinished": True},
                {"libraryItemId": "book-new", "progress": 0.15, "currentTime": 150.0, "isFinished": False},
            ],
        })
        self.assertIn("book-new", listener._pending)


    def test_handle_progress_event_works_on_bare_new_instance_without_snapshot_attr(self):
        listener = ABSSocketListener.__new__(ABSSocketListener)
        listener._pending = {}
        listener._last_progress = {}
        listener._fired = set()
        listener._lock = threading.Lock()
        book = SimpleNamespace(abs_id="socket-book", abs_title="Socket Book", status="active")
        listener._db = MagicMock()
        listener._db.get_book.return_value = book

        listener._handle_progress_event({"data": {"libraryItemId": "socket-book", "progress": 0.42}})
        self.assertIn("socket-book", listener._pending)
        self.assertAlmostEqual(listener._last_progress["socket-book"], 0.42)

    def test_user_updated_caps_snapshot_overflow_without_refiring_excess_entries(self):
        listener, mock_db, _mock_sync, _handlers = self._make_listener()
        book_a = SimpleNamespace(abs_id="book-a", abs_title="A", status="active")
        book_b = SimpleNamespace(abs_id="book-b", abs_title="B", status="active")
        mock_db.get_book.side_effect = lambda bid: {"book-a": book_a, "book-b": book_b}.get(bid)
        listener._MAX_PROGRESS_SNAPSHOTS = 1

        payload = {
            "id": "u-1",
            "mediaProgress": [
                {"libraryItemId": "book-a", "progress": 0.1, "currentTime": 10.0, "isFinished": False},
                {"libraryItemId": "book-b", "progress": 0.2, "currentTime": 20.0, "isFinished": False},
            ],
        }
        listener._seed_user_progress_snapshots(payload)
        listener._handle_user_updated_event(payload)
        # book-b is beyond _MAX_PROGRESS_SNAPSHOTS=1 and must not continuously re-fire
        self.assertNotIn("book-b", listener._pending)

    def test_reconnect_init_diffs_offline_progress_deltas(self):
        listener, mock_db, _mock_sync, _handlers = self._make_listener()
        book = SimpleNamespace(abs_id="book-offline", abs_title="Offline Book", status="active")
        mock_db.get_book.return_value = book

        listener._seed_user_progress_snapshots({
            "id": "u-1",
            "mediaProgress": [
                {"libraryItemId": "book-offline", "progress": 0.2, "currentTime": 200.0, "isFinished": False},
            ],
        })
        self.assertEqual(listener._pending, {})

        # Simulate Socket.IO auto-reconnect init with progress advanced while offline
        listener._seed_user_progress_snapshots({
            "id": "u-1",
            "mediaProgress": [
                {"libraryItemId": "book-offline", "progress": 0.55, "currentTime": 550.0, "isFinished": False},
            ],
        })
        self.assertIn("book-offline", listener._pending)
        self.assertAlmostEqual(listener._last_progress["book-offline"], 0.55)

if __name__ == "__main__":
    unittest.main()
