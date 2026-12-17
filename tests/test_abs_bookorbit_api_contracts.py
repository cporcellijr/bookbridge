import threading
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import pytest

from src.api.api_clients import ABSClient
from src.api.bookorbit_client import BookOrbitClient
from src.db.models import State
from src.sync_clients.abs_sync_client import ABSSyncClient
from src.sync_clients.bookorbit_sync_client import BookOrbitSyncClient
from src.sync_clients.sync_client_interface import LocatorResult, ServiceState, UpdateProgressRequest


class _Resp:
    def __init__(self, json_data=None, status_code=200, content=b"", bad_json=False):
        self._json_data = json_data
        self.status_code = status_code
        self.content = content
        self._bad_json = bad_json
        self.text = "" if bad_json else str(json_data)

    def json(self):
        if self._bad_json:
            raise ValueError("not json")
        return self._json_data


def _make_abs_client():
    client = ABSClient({"ABS_SERVER": "http://abs.local", "ABS_KEY": "secret"})
    client.session = Mock()
    return client


def _make_bookorbit_client(api_key=""):
    creds = {"BOOKORBIT_SERVER": "http://bo.local"}
    if api_key:
        creds["BOOKORBIT_API_KEY"] = api_key
    else:
        creds["BOOKORBIT_USER"] = "user"
        creds["BOOKORBIT_PASSWORD"] = "pass"
    client = BookOrbitClient(credentials=creds)
    client.session = Mock()
    return client


def test_abs_get_service_state_distinguishes_500_from_404():
    abs_api = _make_abs_client()
    abs_api.session.get.return_value = _Resp(status_code=500)
    sync_client = ABSSyncClient(abs_api, Mock(), Mock())
    book = SimpleNamespace(abs_id="item-1", abs_title="Test", duration=1000.0, transcript_file=None)

    assert sync_client.get_service_state(book, prev_state=None) is None

    abs_api.session.get.return_value = _Resp(status_code=404)
    state = sync_client.get_service_state(book, prev_state=None)
    assert state is not None
    assert state.current["pct"] == 0.0
    assert state.current["ts"] == 0.0


def test_abs_get_service_state_delta_on_rewind_to_zero_and_none_prev_ts():
    abs_api = _make_abs_client()
    abs_api.session.get.return_value = _Resp({"currentTime": 0.0, "duration": 1000.0, "isFinished": False})
    sync_client = ABSSyncClient(abs_api, Mock(), Mock())
    book = SimpleNamespace(abs_id="item-1", abs_title="Test", duration=1000.0, transcript_file=None)

    prev = State(abs_id="item-1", client_name="abs", percentage=0.5, timestamp=500.0)
    state = sync_client.get_service_state(book, prev_state=prev)
    assert state is not None
    assert state.delta == pytest.approx(500.0)

    prev_none_ts = State(abs_id="item-1", client_name="abs", percentage=0.0, timestamp=None)
    state2 = sync_client.get_service_state(book, prev_state=prev_none_ts)
    assert state2 is not None
    assert state2.delta == pytest.approx(0.0)


def test_abs_get_fallback_text_uses_dataclass_replace():
    alignment = Mock()
    alignment.get_char_for_time.return_value = 100
    ebook_parser = Mock()
    ebook_parser.resolve_book_path.return_value = Mock(exists=Mock(return_value=True))
    ebook_parser.extract_text_and_map.return_value = ("a" * 500, [])
    sync_client = ABSSyncClient(Mock(), Mock(), ebook_parser, alignment_service=alignment)
    book = SimpleNamespace(
        abs_id="item-1",
        abs_title="Test",
        duration=1000.0,
        transcript_file="DB_MANAGED",
        ebook_filename="book.epub",
    )
    state = ServiceState(
        current={"pct": 0.5, "ts": 50.0},
        previous_pct=0.4,
        delta=10.0,
        threshold=1.0,
        is_configured=True,
        display=('ABS', '🎧'),
        value_formatter=lambda v: str(v),
    )
    text = sync_client.get_fallback_text(book, state)
    assert alignment.get_char_for_time.called
    assert alignment.get_char_for_time.call_args[0][1] == pytest.approx(40.0)
    assert isinstance(text, str) and len(text) > 0


def test_abs_update_progress_respects_allow_rewind_for_zero_finished_and_offset():
    abs_api = _make_abs_client()
    abs_api.update_progress = Mock(return_value={"success": True})
    sync_client = ABSSyncClient(abs_api, Mock(), Mock())
    book = SimpleNamespace(abs_id="item-1", abs_title="Test", duration=1000.0, transcript_file=None)

    # 1. percentage == 0.0 must NOT bypass allow_rewind=False when ABS is already at 200s
    abs_api.get_progress = Mock(return_value={"currentTime": 200.0, "duration": 1000.0, "isFinished": False})
    req_zero = UpdateProgressRequest(
        locator_result=LocatorResult(percentage=0.0),
        txt="",
        allow_rewind=False,
    )
    res_zero = sync_client.update_progress(book, req_zero)
    assert res_zero.skipped is True
    abs_api.update_progress.assert_not_called()

    # 2. isFinished=True with stale currentTime must block non-rewind overwrite
    abs_api.get_progress = Mock(return_value={"currentTime": 100.0, "duration": 1000.0, "isFinished": True})
    req_mid = UpdateProgressRequest(
        locator_result=LocatorResult(percentage=0.5),
        txt="",
        target_audio_ts=500.0,
        allow_rewind=False,
    )
    res_fin = sync_client.update_progress(book, req_mid)
    assert res_fin.skipped is True
    abs_api.update_progress.assert_not_called()

    # 3. target_audio_ts above duration is clamped to book.duration
    abs_api.get_progress = Mock(return_value={"currentTime": 100.0, "duration": 1000.0, "isFinished": False})
    req_over = UpdateProgressRequest(
        locator_result=LocatorResult(percentage=0.99),
        txt="",
        target_audio_ts=1500.0,
        allow_rewind=False,
    )
    res_over = sync_client.update_progress(book, req_over)
    assert res_over.success is True
    assert res_over.location == pytest.approx(1000.0)


def test_abs_remove_from_collection_passes_timeout():
    abs_api = _make_abs_client()
    abs_api.session.get.return_value = _Resp(
        {"collections": [{"id": "col-1", "name": "Sync", "books": [{"id": "item-1"}]}]},
        status_code=200,
    )
    abs_api.session.delete.return_value = _Resp(status_code=200)
    assert abs_api.remove_from_collection("item-1", "Sync") is True
    assert abs_api.session.get.call_args.kwargs.get("timeout") == abs_api.timeout
    assert abs_api.session.delete.call_args.kwargs.get("timeout") == abs_api.timeout


def test_bookorbit_sync_client_handles_none_prev_percentage():
    bo_client = Mock()
    bo_client.is_configured.return_value = True
    bo_client.find_book_by_filename.return_value = {"id": 42}
    bo_client.get_ebook_progress_rich.return_value = {"pct": 0.25, "cfi": None, "updated_at": None}
    sync_client = BookOrbitSyncClient(bo_client, Mock())
    book = SimpleNamespace(abs_id="a1", abs_title="Book", ebook_filename="b.epub")
    prev = State(abs_id="a1", client_name="bookorbit", percentage=None)

    state = sync_client.get_service_state(book, prev_state=prev)
    assert state is not None
    assert state.previous_pct == 0.0
    assert state.delta == pytest.approx(0.25)


def test_bookorbit_cache_key_normalization_and_nfkc():
    bo = _make_bookorbit_client(api_key="test-key")
    bo._book_cache[42] = {"id": 42, "title": "Test"}
    assert bo.get_book_by_id("42", allow_refresh=False) == {"id": 42, "title": "Test"}
    assert bo.get_book_by_id(42, allow_refresh=False) == {"id": 42, "title": "Test"}
    assert bo._normalize_string("Ｎｏ．１　第１巻") == bo._normalize_string("No.1 第1巻")


def test_bookorbit_check_connection_probes_with_api_key():
    bo = _make_bookorbit_client(api_key="test-key")
    with patch.object(bo, "_make_request", return_value=_Resp({"items": []}, status_code=200)) as mock_req:
        assert bo.check_connection() is True
        mock_req.assert_called_once_with("GET", "/api/v1/auth/me")

    with patch.object(bo, "_make_request", return_value=_Resp(status_code=401)):
        assert bo.check_connection() is False


def test_bookorbit_get_ebook_progress_rejects_non_json_and_ambiguous_multi_rows():
    bo = _make_bookorbit_client(api_key="test-key")
    with patch.object(bo, "_make_request", return_value=_Resp(status_code=200, bad_json=True)):
        assert bo.get_ebook_progress_rich(7) is None

    rows = [
        {"fileId": 10, "percentage": 80.0},
        {"fileId": 11, "percentage": 20.0},
    ]
    with patch.object(bo, "_resolve_primary_file_id", return_value=None), \
         patch.object(bo, "_make_request", return_value=_Resp(rows, status_code=200)):
        assert bo.get_ebook_progress_rich(7) is None


def test_bookorbit_update_ebook_progress_rejects_bad_json_and_unapplied_status():
    bo = _make_bookorbit_client(api_key="test-key")
    bo._reading_progress_api = True
    book_info = {"id": 7, "ebookFileId": 10}

    with patch.object(bo, "_resolve_primary_file_id", return_value=10):
        with patch.object(bo, "_make_request", return_value=_Resp(status_code=200, bad_json=True)):
            assert bo.update_ebook_progress(book_info, 0.5) is False

        with patch.object(bo, "_make_request", return_value=_Resp({"results": []}, status_code=200)):
            assert bo.update_ebook_progress(book_info, 0.5) is False

        with patch.object(bo, "_make_request", return_value=_Resp({"results": [{"status": "conflict"}]}, status_code=200)):
            assert bo.update_ebook_progress(book_info, 0.5) is False

        with patch.object(bo, "_make_request", return_value=_Resp({"results": [{"status": "applied"}]}, status_code=200)):
            assert bo.update_ebook_progress(book_info, 0.5) is True


def test_bookorbit_download_book_uses_long_timeout():
    bo = _make_bookorbit_client(api_key="test-key")
    with patch.object(bo, "_resolve_primary_file_id", return_value=12), \
         patch.object(bo, "_make_request", return_value=_Resp(status_code=200, content=b"EPUB")) as mock_req:
        assert bo.download_book(3) == b"EPUB"
        assert mock_req.call_args.kwargs.get("timeout") == 300


def test_abs_update_progress_skips_finished_even_when_duration_unknown():
    abs_api = MagicMock()
    abs_api.get_progress.return_value = {"isFinished": True, "currentTime": 0.0, "duration": 0}
    client = ABSSyncClient(abs_client=abs_api, transcriber=MagicMock(), ebook_parser=MagicMock())
    book = SimpleNamespace(abs_id="abs-fin", abs_title="Fin", audio_source="ABS", duration=None, transcript_file=None)
    req = UpdateProgressRequest(locator_result=LocatorResult(percentage=0.5), txt="x", target_audio_ts=500.0)
    res = client.update_progress(book, req)
    assert res.skipped is True
    assert res.updated_state["pct"] == 1.0
    abs_api.update_progress.assert_not_called()


def test_bookorbit_update_ebook_progress_rejects_missing_status_and_preserves_flag():
    client = BookOrbitClient()
    client._reading_progress_api = None
    bad_json_resp = MagicMock(status_code=200)
    bad_json_resp.json.side_effect = ValueError("not json")
    with patch.object(client, "_resolve_primary_file_id", return_value=10), \
         patch.object(client, "get_book_by_id", return_value={"id": 1, "title": "T"}), \
         patch.object(client, "_make_request", return_value=bad_json_resp):
        assert client.update_ebook_progress({"id": 1, "title": "T"}, 0.5) is False
        assert client._reading_progress_api is None

    empty_status_resp = MagicMock(status_code=200)
    empty_status_resp.json.return_value = {"results": [{}]}
    with patch.object(client, "_resolve_primary_file_id", return_value=10), \
         patch.object(client, "get_book_by_id", return_value={"id": 1, "title": "T"}), \
         patch.object(client, "_make_request", return_value=empty_status_resp):
        assert client.update_ebook_progress({"id": 1, "title": "T"}, 0.5) is False


def test_bookorbit_find_book_by_filename_ignores_audio_formats():
    client = BookOrbitClient()
    details = {
        1: {"id": 1, "title": "Novel", "files": [{"id": 11, "filename": "Novel.epub", "format": "m4b"}]},
        2: {"id": 2, "title": "Novel", "files": [{"id": 22, "filename": "Novel.epub", "format": "epub"}]},
    }
    search_resp = MagicMock(status_code=200)
    search_resp.json.return_value = [{"id": 1, "title": "Novel"}, {"id": 2, "title": "Novel"}]
    with patch.object(client, "is_configured", return_value=True), \
         patch.object(client, "_make_request", return_value=search_resp), \
         patch.object(client, "get_book_detail", side_effect=lambda bid, **kw: details[bid]):
        found = client.find_book_by_filename("Novel.epub")
    assert found is not None and found["id"] == 2


def test_abs_get_progress_with_status_and_service_state_reject_non_dict_200_json():
    from src.db.models import Book

    abs_client = ABSClient.__new__(ABSClient)
    abs_client._creds = {"ABS_SERVER": "http://abs.local", "ABS_KEY": "tok"}
    abs_client.timeout = 5
    abs_client.is_configured = lambda: True
    abs_client._update_session_headers = lambda: None
    bad_resp = Mock(status_code=200)
    bad_resp.json.return_value = ["unexpected-list"]
    abs_client.session = Mock(get=Mock(return_value=bad_resp))

    data, status = abs_client.get_progress_with_status("item-1")
    assert data is None and status == 200

    mock_abs = Mock()
    mock_abs.get_progress_with_status.return_value = (["not-a-dict"], 200)
    sync_client = ABSSyncClient(mock_abs, Mock(), Mock())
    book = Book(abs_id="item-1", abs_title="Test", duration=1000.0)
    assert sync_client.get_service_state(book, None) is None


def test_abs_corrected_duration_and_update_progress_reject_bool_nan_inf():
    from src.db.models import Book

    book = Book(abs_id="item-1", abs_title="Test", duration=1000.0)
    assert ABSSyncClient._corrected_duration(book, True) is None
    assert ABSSyncClient._corrected_duration(book, float("nan")) is None
    assert ABSSyncClient._corrected_duration(book, float("inf")) is None

    mock_abs = Mock()
    mock_abs.get_progress.return_value = {"currentTime": 100.0, "duration": True, "isFinished": False}
    mock_abs.update_progress.return_value = {"success": True}
    sync_client = ABSSyncClient(mock_abs, Mock(), Mock())
    req = UpdateProgressRequest(locator_result=LocatorResult(percentage=0.9), target_audio_ts=1500.0)
    res = sync_client.update_progress(book, req)
    assert res.success is True
    assert res.location == pytest.approx(1000.0)


def test_abs_update_progress_respects_nonzero_negative_offset_rewind_guard():
    from src.db.models import Book

    mock_abs = Mock()
    mock_abs.get_progress.return_value = {"currentTime": 200.0, "duration": 1000.0, "isFinished": False}
    mock_abs.update_progress.return_value = {"success": True}
    sync_client = ABSSyncClient(mock_abs, Mock(), Mock())
    sync_client.abs_progress_offset = -30.0
    book = Book(abs_id="item-1", abs_title="Test", duration=1000.0)
    req = UpdateProgressRequest(locator_result=LocatorResult(percentage=0.21), target_audio_ts=210.0, allow_rewind=False)
    res = sync_client.update_progress(book, req)
    assert res.success is True
    mock_abs.update_progress.assert_not_called()


def test_bookorbit_reading_progress_latch_never_downgrades_on_transient_404():
    client = BookOrbitClient.__new__(BookOrbitClient)
    client._cache_lock = threading.RLock()
    client._reading_progress_api = True
    client._book_cache = {42: {"id": 42, "title": "T"}}
    client._resolve_primary_file_id = Mock(return_value=7)
    client._make_request = Mock(return_value=Mock(status_code=404))

    assert client.update_ebook_progress({"id": 42, "title": "T"}, 0.5) is False
    assert client._reading_progress_api is True


def test_bookorbit_rejects_path_traversal_book_id_and_oversized_download():
    client = BookOrbitClient.__new__(BookOrbitClient)
    client._cache_lock = threading.RLock()
    client._detail_cache = {}
    client._make_request = Mock()

    assert client.get_book_detail("../admin/secret", force=True) is None
    assert client.get_book_detail("42?foo=bar", force=True) is None
    client._make_request.assert_not_called()

    client._resolve_primary_file_id = Mock(return_value=7)
    big_resp = Mock(status_code=200, headers={"Content-Length": str(client.MAX_EBOOK_MEMORY_BYTES + 1)})
    client._make_request = Mock(return_value=big_resp)
    assert client.download_book(42) is None
    big_resp.close.assert_called_once()


def test_bookorbit_download_book_handles_mid_stream_error_and_closes_non_200():
    import requests as _requests

    client = BookOrbitClient.__new__(BookOrbitClient)
    client.server_url = "https://bookorbit.local"
    client.session = MagicMock()
    client._cache_lock = threading.RLock()

    # 1. Mid-stream ChunkedEncodingError returns None and closes response
    err_resp = _requests.Response()
    err_resp.status_code = 200
    err_resp.headers["Content-Length"] = "100"
    err_resp.iter_content = MagicMock(side_effect=_requests.exceptions.ChunkedEncodingError("truncated"))
    err_resp.close = MagicMock()
    client._resolve_primary_file_id = MagicMock(return_value=10)
    client._make_request = MagicMock(return_value=err_resp)
    assert client.download_book(1) is None
    err_resp.close.assert_called_once()

    # 2. Non-200 streamed response still closes response to avoid connection pool leak
    non200 = _requests.Response()
    non200.status_code = 500
    non200.close = MagicMock()
    client._make_request = MagicMock(return_value=non200)
    assert client.download_book(1) is None
    non200.close.assert_called_once()


@pytest.mark.parametrize("payload, valid", [
    ({"unexpected": []}, False),
    ({"book": [None]}, False),
    ({"book": None}, False),
    ({"book": [], "podcast": []}, True),
    ({"podcast": [{"id": "podcast"}]}, True),
])
def test_abs_strict_ebook_search_validates_response(payload, valid):
    client = _make_abs_client()
    client.session.get.side_effect = [
        _Resp({"libraries": [{"id": "library", "mediaType": "book"}]}),
        _Resp(payload),
    ]
    if valid:
        assert client.search_ebooks("title", strict=True) == []
    else:
        with pytest.raises(RuntimeError):
            client.search_ebooks("title", strict=True)
