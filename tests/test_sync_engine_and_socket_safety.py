import time
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import pytest

from src.services.abs_socket_listener import ABSSocketListener
from src.services.abs_socket_manager import ABSSocketManager
from src.services import write_tracker
from src.web import sync_daemon as sync_daemon_mod


def _make_listener(server_url="https://abs.example.com", token="secret"):
    db = Mock()
    sync_manager = Mock()
    listener = ABSSocketListener(
        abs_server_url=server_url,
        abs_api_token=token,
        database_service=db,
        sync_manager=sync_manager,
        user_id=1,
    )
    return listener, db, sync_manager


def test_socket_listener_normalizes_bearer_token():
    listener, _, _ = _make_listener(token="  Bearer my-real-token  ")
    assert listener._api_token == "my-real-token"


def test_socket_listener_allows_user_movement_within_self_write_window():
    listener, db, sync_manager = _make_listener()
    book = SimpleNamespace(abs_id="abs-1", abs_title="Test", status="active")
    db.get_book.return_value = book

    # Record our own write at 20%
    write_tracker.record_write("ABS", "abs-1", pct=0.20, user_id=1)

    # User advances to 35% within self-write window -> should NOT be suppressed
    with listener._lock:
        listener._pending["abs-1"] = time.time() - 999
        listener._last_progress["abs-1"] = 0.35

    with patch("threading.Thread") as mock_thread:
        listener._check_and_fire()
        assert mock_thread.called

    # Echo at 20.5% (within 1% of 20%) -> SHOULD be suppressed
    with listener._lock:
        listener._fired.discard("abs-1")
        listener._pending["abs-1"] = time.time() - 999
        listener._last_progress["abs-1"] = 0.205

    with patch("threading.Thread") as mock_thread:
        listener._check_and_fire()
        assert not mock_thread.called


def test_socket_listener_stop_calls_shutdown():
    listener, _, _ = _make_listener()
    listener._sio = Mock()
    listener._sio.connected = False
    listener.stop()
    listener._sio.shutdown.assert_called_once()


def test_socket_listener_preserves_reverse_proxy_subpath():
    listener, _, _ = _make_listener(server_url="https://media.example.com/audiobookshelf/")
    listener._build_token_strategies = Mock(return_value=["tok-1"])
    listener._sio = Mock()
    listener._sio.start_background_task = Mock()
    listener._sio.wait = Mock()
    listener._auth_ok_event.set()

    listener.start()

    listener._sio.connect.assert_called_once()
    args, kwargs = listener._sio.connect.call_args
    assert args[0] == "wss://media.example.com"
    assert kwargs["socketio_path"] == "audiobookshelf/socket.io"


def test_socket_listener_debounces_unknown_item_suggestions():
    listener, db, _ = _make_listener()
    db.get_book.return_value = None
    db.find_book_by_companion_audio.return_value = None

    with patch("threading.Thread") as mock_thread:
        listener._handle_progress_event({"data": {"libraryItemId": "unknown-123"}})
        listener._handle_progress_event({"data": {"libraryItemId": "unknown-123"}})
        listener._handle_progress_event({"data": {"libraryItemId": "unknown-123"}})
        assert mock_thread.call_count == 1


def test_socket_manager_does_not_reset_backoff_on_unauthenticated_long_failure():
    db = Mock()
    sync_mgr = Mock()
    mgr = ABSSocketManager(db, sync_mgr)
    mgr._restart_base_secs = 5.0
    mgr._restart_max_secs = 60.0
    mgr._healthy_session_secs = 1.0

    waits = []

    def fake_wait(secs):
        waits.append(secs)
        if len(waits) >= 2:
            mgr._stop_event.set()
        return mgr._stop_event.is_set()

    mgr._stop_event.wait = fake_wait
    mgr._is_scope_enabled = Mock(return_value=True)
    mgr._refreshed_credentials = Mock(return_value=("http://abs.local", "tok"))

    fake_times = iter([0.0, 10.0, 10.0, 20.0])

    def fake_listener_cls(*args, **kwargs):
        inst = Mock()
        inst._auth_ok_event = Mock()
        inst._auth_ok_event.is_set.return_value = False  # never authenticated
        inst.start = Mock()
        inst.stop = Mock()
        return inst

    with patch("src.services.abs_socket_manager.ABSSocketListener", side_effect=fake_listener_cls), \
         patch("src.services.abs_socket_manager.time.monotonic", side_effect=lambda: next(fake_times)):
        mgr._supervise(None, "http://abs.local", "tok", "global")

    assert waits == [5.0, 10.0]


def test_sync_daemon_isolates_startup_and_reschedules_failing_jobs():
    import datetime
    import schedule

    sched = schedule.Scheduler()
    ok_ran = []

    fake_web = SimpleNamespace(
        SYNC_PERIOD_MINS=5,
        schedule=sched,
        manager=SimpleNamespace(
            run_sync_for_all_users=Mock(side_effect=RuntimeError("init boom")),
            check_pending_jobs=Mock(side_effect=lambda: ok_ran.append("pending")),
            flush_reading_sessions_for_all_users=Mock(),
        ),
        _mirror_kosync_logins_from_grimmory=Mock(side_effect=RuntimeError("mirror boom")),
        _suggestions_auto_scan_tick=Mock(),
        _reconcile_aligned_shelf=Mock(side_effect=RuntimeError("shelf boom")),
        _run_diagnostics_send=Mock(side_effect=RuntimeError("diag boom")),
        _run_storyteller_library_hourly=Mock(),
        logger=Mock(),
        time=SimpleNamespace(sleep=Mock(side_effect=KeyboardInterrupt)),
    )

    # Make all registered jobs due immediately when run_pending() fires
    orig_run_pending = sched.run_pending
    def _force_due_and_run():
        past = datetime.datetime.now() - datetime.timedelta(seconds=5)
        for j in sched.jobs:
            j.next_run = past
        orig_run_pending()
    sched.run_pending = _force_due_and_run

    with patch.object(sync_daemon_mod, "_WEB_MODULE", fake_web), \
         patch.object(sync_daemon_mod, "_reconcile_abs_collection", side_effect=RuntimeError("col boom")):
        with pytest.raises(KeyboardInterrupt):
            sync_daemon_mod.sync_daemon()

    logged = [c.args[0] for c in fake_web.logger.error.call_args_list]
    assert "❌ Initial sync cycle failed: init boom" in logged
    assert "❌ Startup step 'Aligned shelf reconcile' failed: shelf boom" in logged
    assert "pending" in ok_ran
    # Crucial: failing jobs must have their next_run advanced into the future (no 30s retry storm)
    now = datetime.datetime.now()
    for j in sched.jobs:
        assert j.next_run > now


def test_abs_update_progress_records_pct_for_socket_listener_movement():
    from src.sync_clients.abs_sync_client import ABSSyncClient
    from src.sync_clients.sync_client_interface import LocatorResult, UpdateProgressRequest

    write_tracker._recent_writes.clear()
    abs_client = MagicMock()
    abs_client.get_progress.return_value = {"currentTime": 100.0, "duration": 1000.0}
    abs_client.update_progress.return_value = {"success": True}
    transcriber = MagicMock()
    transcriber.find_time_for_text.return_value = 200.0

    client = ABSSyncClient(abs_client=abs_client, transcriber=transcriber, ebook_parser=MagicMock())
    book = SimpleNamespace(
        abs_id="abs-e2e-1",
        abs_title="Test Book",
        audio_source="ABS",
        duration=1000.0,
        transcript_file="t.json",
    )
    req = UpdateProgressRequest(
        locator_result=LocatorResult(percentage=0.20),
        txt="some text",
        previous_location=0.10,
    )
    with patch.object(client, "_abs_to_percentage", return_value=0.20):
        res = client.update_progress(book, req)

    assert res.success is True
    # Verify write_tracker received pct=0.20 directly from update_progress
    recent = write_tracker.get_recent_write("ABS", "abs-e2e-1")
    assert recent is not None and recent["pct"] == pytest.approx(0.20)

    # Now listener sees user moved to 0.35 in ABS right after BookBridge wrote 0.20 -> must NOT be suppressed!
    listener, db, _ = _make_listener()
    listener._user_id = None
    db.get_book.return_value = SimpleNamespace(abs_id="abs-e2e-1", status="active", abs_title="Test Book")
    with listener._lock:
        listener._pending["abs-e2e-1"] = time.time() - 999
        listener._last_progress["abs-e2e-1"] = 0.35
    with patch("threading.Thread") as mock_thread:
        listener._check_and_fire()
        assert mock_thread.called


def test_socket_manager_deduplicates_bearer_prefixed_user_token(monkeypatch):
    from src.services.abs_socket_manager import ABSSocketManager

    monkeypatch.setenv("ABS_SERVER", "http://abs.local")
    monkeypatch.setenv("ABS_KEY", "Bearer shared-secret")

    abs_client = MagicMock()
    abs_client.is_configured.return_value = True
    # Asymmetric pair: global has "Bearer shared-secret", user 2 has raw "shared-secret"
    bundle = SimpleNamespace(
        sync_clients={"ABS": SimpleNamespace(abs_client=abs_client)},
        credentials={"ABS_KEY": "shared-secret", "ABS_SERVER": "http://abs.local"},
    )
    registry = MagicMock()
    registry.get_clients.return_value = bundle
    db = MagicMock()
    db.list_users.return_value = [SimpleNamespace(id=2, active=1)]

    mgr = ABSSocketManager(database_service=db, sync_manager=Mock(), user_client_registry=registry)
    monkeypatch.setattr(mgr, "_is_scope_enabled", lambda uid: True)
    targets = mgr._listener_targets()
    registry.get_clients.assert_called_once_with(2)
    assert len(targets) == 1
    assert targets[0] == (None, "http://abs.local", "shared-secret")



def test_socket_listener_clears_stale_last_progress_on_none_event():
    listener, db, _ = _make_listener()
    book = SimpleNamespace(abs_id="abs-stale", abs_title="Test", status="active")
    db.get_book.return_value = book
    with listener._lock:
        listener._last_progress["abs-stale"] = 0.50

    listener._handle_progress_event({"libraryItemId": "abs-stale", "progress": None})
    assert "abs-stale" not in listener._last_progress


def test_fetch_states_parallel_tracks_failed_reads_vs_unstarted_none():
    from src.db.models import Book, State
    from src.sync_manager import SyncManager

    sm = SyncManager.__new__(SyncManager)
    sm._global_sync_clients = {}
    book = Book(abs_id="b1", abs_title="Test", duration=1000.0)
    prev_by_client = {
        "abs": State(abs_id="b1", client_name="abs", percentage=0.5, timestamp=500.0),
        "kosync": State(abs_id="b1", client_name="kosync", percentage=0.0),
    }

    abs_client = MagicMock()
    abs_client.get_service_state.return_value = None  # had prior 50% -> genuine read failure
    ko_client = MagicMock()
    ko_client.get_service_state.return_value = None  # prior 0.0 -> unstarted, NOT failed
    err_client = MagicMock()
    err_client.get_service_state.side_effect = RuntimeError("timeout")

    failed_reads = set()
    states = sm._fetch_states_parallel(
        book,
        prev_by_client,
        "Test",
        clients_to_use={"ABS": abs_client, "KoSync": ko_client, "BookOrbit": err_client},
        failed_reads=failed_reads,
    )
    assert states == {}
    assert "ABS" in failed_reads
    assert "BookOrbit" in failed_reads
    assert "KoSync" not in failed_reads


def test_propagate_completion_persists_abs_100_and_reports_mark_finished_failure():
    from src.db.models import Book
    from src.sync_manager import SyncManager

    sm = SyncManager.__new__(SyncManager)
    sm.database_service = MagicMock()
    book = Book(abs_id="b1", abs_title="Test", duration=1000.0)

    abs_client = MagicMock()
    abs_client.abs_client.mark_finished.return_value = True
    failed = sm._propagate_completion(book, {"ABS": abs_client}, "KoSync", "b1", "Test", {})
    assert failed == {}
    sm.database_service.save_state.assert_called_once()
    saved = sm.database_service.save_state.call_args.args[0]
    assert saved.client_name == "abs" and saved.percentage == 1.0

    sm.database_service.save_state.reset_mock()
    abs_client.abs_client.mark_finished.return_value = False
    failed2 = sm._propagate_completion(book, {"ABS": abs_client}, "KoSync", "b1", "Test", {})
    assert "ABS" in failed2 and failed2["ABS"].success is False
    sm.database_service.save_state.assert_not_called()


def test_socket_listener_stop_aborts_start_before_connect():
    listener = ABSSocketListener(
        abs_server_url="http://abs.local",
        abs_api_token="tok",
        sync_manager=MagicMock(),
        database_service=MagicMock(),
    )
    listener._sio = MagicMock()
    listener._build_token_strategies = MagicMock(return_value=["tok"])
    listener.stop()
    listener.start()
    listener._sio.connect.assert_not_called()
