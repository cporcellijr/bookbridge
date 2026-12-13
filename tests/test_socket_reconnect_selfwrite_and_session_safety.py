"""Tests for Socket.IO reconnect catch-up, long-book self-write window, ABS session cleanup, and BookOrbit delivery serialization."""

import gc
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from src.api import api_clients as api_clients_mod
from src.services import abs_socket_listener as listener_mod
from src.services import bookorbit_session_service as session_mod
from src.services import observation_trail
from src.services.abs_socket_listener import ABSSocketListener
from src.services.bookorbit_session_service import BookOrbitSessionService


class _FakeSocketIOClient:
    def __init__(self, *args, **kwargs):
        self.handlers = {}

    def event(self, fn):
        self.handlers[fn.__name__] = fn
        return fn

    def on(self, name):
        def _decorator(fn):
            self.handlers[name] = fn
            return fn
        return _decorator

    def emit(self, *args, **kwargs):
        pass


class _ImmediateThread:
    def __init__(self, group=None, target=None, name=None, args=(), kwargs=None, **_extra):
        self._target = target
        self._args = args
        self._kwargs = kwargs or {}

    def start(self):
        if self._target:
            self._target(*self._args, **self._kwargs)


_SCOPED_THREADING = SimpleNamespace(
    Thread=_ImmediateThread,
    Lock=threading.Lock,
    Event=threading.Event,
    Semaphore=threading.Semaphore,
)


class TestABSSocketReconnectCatchUp(unittest.TestCase):
    def _make_listener(self, sync_manager, user_id=7, catch_up_on_init=False):
        with patch.object(listener_mod.socketio, "Client", _FakeSocketIOClient):
            listener = ABSSocketListener(
                abs_server_url="http://abs.local",
                abs_api_token="token-123",
                sync_manager=sync_manager,
                database_service=Mock(),
                user_id=user_id,
                catch_up_on_init=catch_up_on_init,
            )
        return listener

    def test_class_docstring_preserved_and_user_scoped_reconnect_enforces_cooldown(self):
        self.assertIsNotNone(ABSSocketListener.__doc__)
        sync_manager = SimpleNamespace(sync_cycle=Mock())
        listener = self._make_listener(sync_manager, user_id=7)
        handlers = listener._sio.handlers

        with patch.object(listener_mod, "threading", _SCOPED_THREADING):
            # Initial auth does NOT trigger catch-up
            handlers["init"]({"user": {"username": "alice"}})
            sync_manager.sync_cycle.assert_not_called()

            # First reconnect triggers catch-up with user_id=7 and wait_for_lock=True
            handlers["disconnect"]()
            handlers["init"]({"user": {"username": "alice"}})
            sync_manager.sync_cycle.assert_called_once_with(user_id=7, wait_for_lock=True)

            # Immediate second reconnect within cooldown is suppressed
            handlers["disconnect"]()
            handlers["init"]({"user": {"username": "alice"}})
            sync_manager.sync_cycle.assert_called_once_with(user_id=7, wait_for_lock=True)

            # After cooldown elapses, reconnect triggers again
            listener._last_catch_up_ts -= ABSSocketListener._CATCH_UP_COOLDOWN_SECONDS + 1.0
            handlers["disconnect"]()
            handlers["init"]({"user": {"username": "alice"}})
            self.assertEqual(sync_manager.sync_cycle.call_count, 2)

    def test_catch_up_on_init_for_supervisor_restart_and_thread_start_failure_recovery(self):
        sync_manager = SimpleNamespace(sync_cycle=Mock())
        listener = self._make_listener(sync_manager, user_id=5, catch_up_on_init=True)
        handlers = listener._sio.handlers

        class _FailingThread:
            def __init__(self, *args, **kwargs):
                pass

            def start(self):
                raise RuntimeError("cannot start thread")

        failing_threading = SimpleNamespace(
            Thread=_FailingThread,
            Lock=threading.Lock,
            Event=threading.Event,
            Semaphore=threading.Semaphore,
        )
        with patch.object(listener_mod, "threading", failing_threading):
            handlers["init"]({"user": {"username": "bob"}})
        self.assertFalse(listener._catch_up_in_flight)

        # After cooldown elapses, a subsequent reconnect still works cleanly
        listener._last_catch_up_ts -= ABSSocketListener._CATCH_UP_COOLDOWN_SECONDS + 1.0
        with patch.object(listener_mod, "threading", _SCOPED_THREADING):
            handlers["disconnect"]()
            handlers["init"]({"user": {"username": "bob"}})
        sync_manager.sync_cycle.assert_called_once_with(user_id=5, wait_for_lock=True)

    def test_global_listener_calls_run_sync_for_all_users_and_handles_exception(self):
        sync_manager = SimpleNamespace(
            run_sync_for_all_users=Mock(side_effect=RuntimeError("boom")),
            sync_cycle=Mock(),
        )
        listener = self._make_listener(sync_manager, user_id=None)
        handlers = listener._sio.handlers

        with patch.object(listener_mod, "threading", _SCOPED_THREADING):
            handlers["init"]({"user": {"username": "admin"}})
            handlers["disconnect"]()
            handlers["init"]({"user": {"username": "admin"}})

        sync_manager.run_sync_for_all_users.assert_called_once_with(wait_for_lock=True)
        sync_manager.sync_cycle.assert_not_called()
        self.assertFalse(listener._catch_up_in_flight)


class TestLongBookSelfWriteWindow(unittest.TestCase):
    def test_long_book_audio_duration_and_duration_scale_threshold_below_one_percent(self):
        for book_attrs in ({"audio_duration": 36000.0, "duration": None}, {"duration": 36000.0}):
            with patch.dict(observation_trail._trails, {}, clear=True), \
                 patch.object(listener_mod.socketio, "Client", _FakeSocketIOClient), \
                 patch.object(listener_mod, "threading", _SCOPED_THREADING), \
                 patch.object(listener_mod, "_get_debounce_window", return_value=0), \
                 patch.object(listener_mod, "get_recent_write", return_value={"pct": 0.50}):
                db = Mock()
                book = SimpleNamespace(
                    abs_id="abs-long-1",
                    abs_title="Long Audiobook",
                    status="active",
                    **book_attrs,
                )
                db.get_book.return_value = book
                sync_manager = SimpleNamespace(sync_cycle=Mock())
                listener = ABSSocketListener(
                    abs_server_url="http://abs.local",
                    abs_api_token="token-123",
                    sync_manager=sync_manager,
                    database_service=db,
                    user_id=3,
                )

                # 0.505 - 0.50 = 0.005 (3 min of a 10h book) > 60/36000 (~0.00167), so allowed
                listener._pending["abs-long-1"] = time.time() - 5.0
                listener._last_progress["abs-long-1"] = 0.505
                listener._check_and_fire()
                sync_manager.sync_cycle.assert_called_once_with(target_abs_id="abs-long-1", user_id=3)

                # 0.501 - 0.50 = 0.001 (36s of a 10h book) <= 60/36000, so suppressed as self-write echo
                sync_manager.sync_cycle.reset_mock()
                listener._fired.clear()
                listener._pending["abs-long-1"] = time.time() - 5.0
                listener._last_progress["abs-long-1"] = 0.501
                listener._check_and_fire()
                sync_manager.sync_cycle.assert_not_called()


class TestABSSessionCleanup(unittest.TestCase):
    def _make_client(self):
        client = api_clients_mod.ABSClient.__new__(api_clients_mod.ABSClient)
        client._cfg = lambda key, default="": {"ABS_SERVER": "http://abs.local", "ABS_KEY": "tok"}.get(key, default)
        client.timeout = 5
        client.create_session = Mock(return_value="sess-1")
        client.close_session = Mock()
        return client

    def test_update_progress_closes_session_on_failure_and_skips_close_on_404(self):
        client = self._make_client()
        client._post_session_sync = Mock(return_value={"success": False, "code": 500, "reason": "err"})
        res = client.update_progress_using_payload("abs-1", {"currentTime": 10.0})
        self.assertFalse(res["success"])
        client.close_session.assert_called_once_with("sess-1")

        client.close_session.reset_mock()
        client._post_session_sync = Mock(return_value={"success": False, "code": 404, "reason": "gone"})
        res404 = client.update_progress_using_payload("abs-1", {"currentTime": 10.0})
        self.assertEqual(res404["code"], 404)
        client.close_session.assert_not_called()

        client.close_session.reset_mock()
        client._post_session_sync = Mock(side_effect=RuntimeError("network"))
        with self.assertRaises(RuntimeError):
            client.update_progress_using_payload("abs-1", {"currentTime": 10.0})
        client.close_session.assert_called_once_with("sess-1")

    def test_sync_listening_session_closes_on_initial_failure_and_exception(self):
        with patch.dict(api_clients_mod._listening_sessions, {}, clear=True):
            client = self._make_client()
            client._post_session_sync = Mock(return_value={"success": False, "code": 500, "reason": "err"})
            res = client._sync_listening_session("abs-1", {"currentTime": 10.0, "timeListened": 5.0}, 300.0)
            self.assertFalse(res["success"])
            client.close_session.assert_called_once_with("sess-1")
            self.assertEqual(api_clients_mod._listening_sessions, {})

            client.close_session.reset_mock()
            client._post_session_sync = Mock(side_effect=RuntimeError("boom"))
            with self.assertRaises(RuntimeError):
                client._sync_listening_session("abs-1", {"currentTime": 10.0, "timeListened": 5.0}, 300.0)
            client.close_session.assert_called_once_with("sess-1")
            self.assertEqual(api_clients_mod._listening_sessions, {})


class TestBookOrbitSessionDeliverySerialization(unittest.TestCase):
    def _make_service(self, rows, create_fn):
        db = Mock()
        db._resolve_uid.return_value = 1
        db.get_bookorbit_session_event.side_effect = lambda eid, scope, uid: rows[eid]
        db.mark_bookorbit_session_event_status.side_effect = lambda eid, scope, uid, status: rows[eid].update({"status": status})
        db.get_pending_bookorbit_session_event_ids.side_effect = lambda scope, uid: [
            k for k, v in rows.items() if v.get("status") != "delivered"
        ]
        client = Mock()
        client._get_base_url.return_value = "https://bookorbit.example"
        client._get_username.return_value = "alice"
        client._get_api_key.return_value = "key-1"
        client.create_reading_session.side_effect = create_fn

        with patch.object(session_mod, "get_current_user_id", return_value=1):
            svc = BookOrbitSessionService(db, client)
        return svc, client

    def test_concurrent_deliver_same_event_posts_once_and_reclaims_lock(self):
        rows = {
            "ev-1": {
                "event_id": "ev-1",
                "status": "pending",
                "origin": "abs",
                "bookorbit_book_id": 42,
                "payload_json": '{"book_file_id": 9, "book_type": "audiobook"}',
            }
        }
        entered = threading.Event()
        release = threading.Event()
        released_in_time = []
        calls = []

        def _create(**kwargs):
            calls.append(kwargs)
            entered.set()
            released_in_time.append(release.wait(timeout=5.0))
            return True

        with patch.object(session_mod, "_DELIVERY_LOCKS", session_mod.weakref.WeakValueDictionary()):
            svc, _ = self._make_service(rows, _create)
            results = []
            t1 = threading.Thread(target=lambda: results.append(svc.deliver("ev-1")), daemon=True)
            t2 = threading.Thread(target=lambda: results.append(svc.deliver("ev-1")), daemon=True)
            t1.start()
            try:
                self.assertTrue(entered.wait(timeout=5.0))
                t2.start()
            finally:
                release.set()
                t1.join(timeout=5.0)
                if t2.ident is not None:
                    t2.join(timeout=5.0)
            self.assertFalse(t1.is_alive())
            self.assertFalse(t2.is_alive())
            self.assertEqual(released_in_time, [True])
            self.assertEqual(len(calls), 1)
            self.assertEqual(results, [True, True])
            gc.collect()
            self.assertEqual(len(session_mod._DELIVERY_LOCKS), 0)

    def test_deliver_new_event_does_not_block_behind_flush_of_different_event(self):
        rows = {
            "ev-old": {
                "event_id": "ev-old",
                "status": "pending",
                "origin": "abs",
                "bookorbit_book_id": 10,
                "payload_json": '{"book_file_id": 1, "book_type": "audiobook"}',
            },
            "ev-new": {
                "event_id": "ev-new",
                "status": "pending",
                "origin": "abs",
                "bookorbit_book_id": 11,
                "payload_json": '{"book_file_id": 2, "book_type": "audiobook"}',
            },
        }
        old_in_flight = threading.Event()
        release_old = threading.Event()
        released_in_time = []

        def _create(**kwargs):
            if kwargs.get("session_id") == "ev-old":
                old_in_flight.set()
                released_in_time.append(release_old.wait(timeout=5.0))
            return True

        with patch.object(session_mod, "_DELIVERY_LOCKS", session_mod.weakref.WeakValueDictionary()):
            svc, _ = self._make_service(rows, _create)
            flush_thread = threading.Thread(target=svc.flush, daemon=True)
            flush_thread.start()
            try:
                self.assertTrue(old_in_flight.wait(timeout=5.0))
                # Must complete immediately without waiting for ev-old
                self.assertTrue(svc.deliver("ev-new"))
                self.assertTrue(flush_thread.is_alive(), "ev-old should still be blocked until released")
            finally:
                release_old.set()
                flush_thread.join(timeout=5.0)
            self.assertFalse(flush_thread.is_alive())
            self.assertEqual(released_in_time, [True])


if __name__ == "__main__":
    unittest.main()
