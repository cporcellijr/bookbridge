"""Tests for the BookOrbitClient — progress conversion, collections, sessions."""

import logging
import os
import sys
import time
from unittest.mock import MagicMock, patch

import pytest

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from src.api.bookorbit_client import BookOrbitClient
from src.sync_clients.sync_client_interface import LocatorResult


class _Resp:
    def __init__(self, payload=None, status_code=200, content=b""):
        self._payload = payload
        self.status_code = status_code
        self.content = content

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


@pytest.fixture
def client():
    with patch.dict(os.environ, {
        "BOOKORBIT_SERVER": "http://mock",
        "BOOKORBIT_USER": "u",
        "BOOKORBIT_PASSWORD": "p",
    }):
        yield BookOrbitClient()


def test_session_pool_holds_a_page_of_concurrent_cover_requests(client):
    """A page of covers fetched at once must not overflow the pool, which logged
    "Connection pool is full, discarding connection" for every extra request."""
    for prefix in ("http://", "https://"):
        adapter = client.session.get_adapter(prefix)
        assert adapter._pool_maxsize > 10
        assert adapter._pool_connections > 10
        assert adapter._pool_block is True


def test_a_cover_burst_larger_than_the_pool_logs_no_pool_warning(client, caplog):
    """65 covers requested at once still overflowed a 32-connection pool."""
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = b"cover"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}/cover"
    try:
        with caplog.at_level("WARNING", logger="urllib3.connectionpool"):
            threads = [threading.Thread(target=client.session.get, args=(url,), kwargs={"timeout": 10})
                       for _ in range(65)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
    finally:
        server.shutdown()
        server.server_close()
    assert not [r for r in caplog.records if "Connection pool is full" in r.getMessage()]


def test_is_configured_requires_all_fields(client):
    assert client.is_configured() is True
    with patch.dict(os.environ, {"BOOKORBIT_ENABLED": "false"}):
        assert client.is_configured() is False


def test_a_track_download_without_a_token_says_why(client, caplog, tmp_path):
    """Fleet finding 10986: 'BookOrbit track download failed for book_id=...' carried no
    cause when the login was cooling down, the one path in _read_book_file that logged nothing."""
    from src.utils.logging_utils import get_persistent_condition_logger

    get_persistent_condition_logger().reset()
    with patch.object(client.session, "post", return_value=_Resp(status_code=400)), \
            caplog.at_level(logging.WARNING, logger="src.api.bookorbit_client"):
        assert client.download_file_to_path(4158, tmp_path / "track.mp3") is False
        assert client.download_file_to_path(4159, tmp_path / "track.mp3") is False
    get_persistent_condition_logger().reset()

    skipped = [r.getMessage() for r in caplog.records if "file download skipped" in r.getMessage()]
    assert skipped == ["BookOrbit file download skipped: not signed in (no API key or login, or login retry "
                       "cooling down after a failed login): file_id=4158"]


def test_another_accounts_download_does_not_resolve_a_missing_sign_in(caplog, tmp_path):
    from src.utils.logging_utils import get_persistent_condition_logger

    get_persistent_condition_logger().reset()
    clients = {}
    for user in ("alice", "bob"):
        with patch.dict(os.environ, {"BOOKORBIT_SERVER": "http://mock", "BOOKORBIT_USER": user,
                                     "BOOKORBIT_PASSWORD": "p"}):
            clients[user] = BookOrbitClient()
    with patch.dict(os.environ, {"BOOKORBIT_SERVER": "http://mock", "BOOKORBIT_USER": "alice",
                                 "BOOKORBIT_PASSWORD": "p"}),             patch.object(clients["alice"], "_get_fresh_token", return_value=None),             patch.object(clients["bob"], "_get_fresh_token", return_value="tok"),             patch.object(clients["bob"], "_get_username", return_value="bob"),             patch.object(clients["bob"].session, "get", side_effect=OSError("offline")),             patch("src.api.bookorbit_client.time.sleep"),             caplog.at_level(logging.INFO, logger="src.api.bookorbit_client"):
        for _ in range(2):
            clients["alice"].download_file_to_path(4158, tmp_path / "a.mp3")
            clients["bob"].download_file_to_path(4159, tmp_path / "b.mp3")
    get_persistent_condition_logger().reset()

    messages = [r.getMessage() for r in caplog.records]
    assert sum("file download skipped" in m for m in messages if "4158" in m) == 1
    assert not any("signed in again" in m for m in messages)


def test_login_failure_cooldown_prevents_per_request_retries(client):
    failed = _Resp(status_code=400)
    with patch.object(client.session, "post", return_value=failed) as login:
        assert client._get_fresh_token() is None
        assert client._get_fresh_token() is None

    login.assert_called_once()


def test_login_throttle_reuses_existing_stale_token(client):
    client._token = "still-accepted"
    client._token_timestamp = 0
    throttled = _Resp(status_code=429)

    with patch.object(client.session, "post", return_value=throttled):
        with patch("src.api.bookorbit_client.logger.warning") as warning:
            assert client._get_fresh_token() == "still-accepted"

    warning.assert_called_once_with(
        "BookOrbit login throttled (429); reusing stale cached token"
    )


def test_login_http_error_reuses_existing_stale_token(client):
    client._token = "still-accepted"
    client._token_timestamp = 0

    with patch.object(client.session, "post", return_value=_Resp(status_code=503)):
        assert client._get_fresh_token() == "still-accepted"


def test_login_exception_reuses_existing_stale_token(client):
    client._token = "still-accepted"
    client._token_timestamp = 0

    with patch.object(client.session, "post", side_effect=RuntimeError("offline")):
        assert client._get_fresh_token() == "still-accepted"


def test_classify_format():
    assert BookOrbitClient._classify_format("epub") == "ebook"
    assert BookOrbitClient._classify_format("M4B") == "audiobook"
    assert BookOrbitClient._classify_format("txt") is None


def test_refresh_book_cache_uses_nested_max_page_size(client):
    calls = []

    def fake_request(method, endpoint, payload=None):
        calls.append((method, endpoint, payload))
        return _Resp({
            "items": [{
                "id": 1,
                "title": "A Book",
                "authors": [{"name": "Author"}],
                "language": "de",
                "files": [{"id": 11, "format": "epub", "role": "primary"}],
            }],
            "total": 1,
        }, status_code=201)

    with patch.object(client, '_make_request', side_effect=fake_request):
        assert client._refresh_book_cache() is True

    assert calls == [
        ("POST", "/api/v1/books/query", {"pagination": {"page": 0, "size": 200}})
    ]
    assert client.get_book_by_id(1, allow_refresh=False)["primaryFileId"] == 11
    assert client.get_all_ebooks()[0]["language"] == "de"


def test_get_ebook_progress_parses_list_response(client):
    # The real API returns a LIST of per-file entries.
    payload = [{"fileId": 2459, "cfi": "epubcfi(/6/4)", "pageNumber": None, "percentage": 42.5}]
    with patch.object(client, '_make_request', return_value=_Resp(payload)):
        pct, cfi = client.get_ebook_progress(7)
    assert pct == pytest.approx(0.425)
    assert cfi == "epubcfi(/6/4)"


def test_get_ebook_progress_unstarted_is_zero_not_none(client):
    # Unstarted book -> single entry at 0; must read as 0.0 so BookOrbit stays a
    # writable follower (None would drop it from sync and deadlock first write).
    payload = [{"fileId": 2459, "cfi": None, "percentage": 0}]
    with patch.object(client, '_make_request', return_value=_Resp(payload)):
        pct, cfi = client.get_ebook_progress(7)
    assert pct == 0.0
    assert cfi is None


def test_get_ebook_progress_error_returns_none(client):
    with patch.object(client, '_make_request', return_value=_Resp(None, status_code=500)):
        assert client.get_ebook_progress(7) == (None, None)


def test_get_audiobook_progress_shape(client):
    payload = {
        "percentage": 25,
        "assetId": "aud_aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
        "positionMs": 3600000,
        "capturedAt": "2026-09-14T17:00:00.000Z",
        "revision": 9,
        "manifestRevision": "b" * 64,
    }
    with patch.object(client, '_make_request', return_value=_Resp(payload)) as request:
        prog = client.get_audiobook_progress(5)
    assert prog["pct"] == pytest.approx(0.25)
    assert prog["position_seconds"] == 3600.0
    assert prog["current_file_id"] == payload["assetId"]
    assert prog["updated_at"] == payload["capturedAt"]
    assert request.call_args.args[:2] == (
        "GET", "/api/v1/audiobooks/5/playback-state"
    )


def test_get_audiobook_progress_falls_back_to_legacy_api(client):
    responses = [
        _Resp(status_code=404),
        _Resp({"percentage": 25, "currentFileId": 11, "positionSeconds": 3600.0}),
    ]
    with patch.object(client, '_make_request', side_effect=responses) as request:
        prog = client.get_audiobook_progress(5)

    assert prog["pct"] == pytest.approx(0.25)
    assert prog["current_file_id"] == 11
    assert request.call_args_list[1].args[:2] == (
        "GET", "/api/v1/books/5/audio-progress"
    )


def test_playback_api_404_does_not_call_removed_legacy_route(client):
    client._audiobook_api = "playback"
    with patch.object(client, '_make_request', return_value=_Resp(status_code=404)) as request:
        assert client.get_audiobook_progress(5) is None

    request.assert_called_once_with("GET", "/api/v1/audiobooks/5/playback-state")


def test_unanswered_audio_api_probe_does_not_fall_back_to_legacy_write(client, caplog):
    """Diagnostics finding 9333: with BookOrbit not answering, the write fell through
    to the pre-3.2 route and logged 'cannot update book 272 — no currentFileId'."""
    assert client._audiobook_api is None
    with patch.object(client, '_make_request', return_value=None) as request,             caplog.at_level("ERROR"):
        assert client.update_audiobook_progress(272, 120.0, 0.5) is False

    assert all(call.args[0] == "GET" for call in request.call_args_list)
    assert "did not answer" in caplog.text
    assert "no currentFileId" not in caplog.text


def test_get_audiobook_progress_unstarted_204_is_zero_not_none(client):
    client._audiobook_api = "legacy"
    with patch.object(client, '_make_request', return_value=_Resp(status_code=204)):
        prog = client.get_audiobook_progress(5)
    assert prog == {"pct": 0.0, "position_seconds": 0.0, "current_file_id": None, "updated_at": None}


def test_get_audiobook_progress_unstarted_200_null_is_zero_not_none(client):
    # v1.9.0: an unstarted audiobook returns HTTP 200 with a JSON `null` body.
    # That must read as the 0.0 baseline, not None (None drops BookOrbit from sync).
    client._audiobook_api = "legacy"
    null_body = MagicMock(status_code=200, content=b"null")
    null_body.json.return_value = None
    with patch.object(client, '_make_request', return_value=null_body):
        prog = client.get_audiobook_progress(5)
    assert prog == {"pct": 0.0, "position_seconds": 0.0, "current_file_id": None, "updated_at": None}


def test_get_audiobook_progress_non_json_200_is_a_failed_read(client):
    # A proxy error page with status 200 is not an unstarted book: reading it as 0% would rewind.
    client._audiobook_api = "legacy"
    with patch.object(client, '_make_request', return_value=_Resp(None, status_code=200, content=b"<html>")):
        assert client.get_audiobook_progress(5) is None


def test_update_audiobook_progress_includes_current_file_id(client):
    client._audiobook_api = "legacy"
    captured = {}

    def fake_request(method, endpoint, payload=None):
        captured["method"] = method
        captured["endpoint"] = endpoint
        captured["payload"] = payload
        return _Resp(status_code=204)

    with patch.object(client, '_make_request', side_effect=fake_request):
        ok = client.update_audiobook_progress(5, position_seconds=1800.0, percentage=0.10, current_file_id=11)
    assert ok is True
    assert captured["method"] == "PATCH"
    assert captured["payload"]["currentFileId"] == 11
    assert captured["payload"]["positionSeconds"] == 1800.0
    assert captured["payload"]["percentage"] == pytest.approx(10.0)


def test_update_audiobook_progress_resolves_file_id_when_missing(client):
    client._audiobook_api = "legacy"
    with patch.object(client, '_resolve_primary_file_id', return_value=99) as res, \
         patch.object(client, '_make_request', return_value=_Resp(status_code=204)) as req:
        ok = client.update_audiobook_progress(5, position_seconds=10.0, percentage=0.5)
    assert ok is True
    res.assert_called_once_with(5, "audiobook")
    assert req.call_args[0][2]["currentFileId"] == 99


def test_update_audiobook_progress_uses_revisioned_playback_api(client):
    asset_id = "aud_aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    manifest = {
        "revision": "b" * 64,
        "assets": [{"assetId": asset_id, "sequence": 0, "durationMs": 200000}],
    }
    state = {
        "assetId": asset_id,
        "positionMs": 1000,
        "percentage": 0.5,
        "capturedAt": "2026-09-14T17:00:00.000Z",
        "revision": 9,
        "manifestRevision": manifest["revision"],
    }
    client._audiobook_api = "playback"
    client._audiobook_playback_states[5] = state
    client._audiobook_manifests[5] = manifest
    client.get_audiobook_info = MagicMock(return_value={
        "primary_playback_id": asset_id,
        "tracks": [{"id": 11}],
        "playback_tracks": [{"id": asset_id, "duration_seconds": 200}],
    })

    with patch.object(client, '_make_request', return_value=_Resp({**state, "revision": 10})) as request:
        ok = client.update_audiobook_progress(
            5, position_seconds=18.25, percentage=0.10, current_file_id=11
        )

    assert ok is True
    method, endpoint, payload = request.call_args.args
    assert (method, endpoint) == ("PUT", "/api/v1/audiobooks/5/playback-state")
    assert payload["assetId"] == asset_id
    assert payload["positionMs"] == 18250
    assert payload["baseRevision"] == 9
    assert payload["manifestRevision"] == "b" * 64
    assert payload["capturedAt"].endswith("Z")
    assert len(payload["operationId"]) == 36


def _two_asset_manifest(revision, duration_ms):
    return {
        "revision": revision,
        "assets": [
            {"assetId": "aud_1", "sequence": 0, "durationMs": duration_ms},
            {"assetId": "aud_2", "sequence": 1, "durationMs": duration_ms},
        ],
    }


def test_update_after_durations_measured_uses_new_manifest_revision(client, caplog):
    """#602: a library scan measured the files, which bumped the manifest revision.
    The cached manifest and the cached playback state both still carried the old
    revision, so every write failed with
    "BookOrbit audiobook update failed: book_id=12 status=412" until a restart."""
    old = _two_asset_manifest("a" * 64, None)
    new = _two_asset_manifest("c" * 64, 3_600_000)
    client._audiobook_api = "playback"
    client._audiobook_manifests[12] = old
    client._audiobook_playback_states[12] = {
        "assetId": "aud_1", "positionMs": 0, "revision": 3, "manifestRevision": old["revision"],
    }
    client.get_audiobook_info = MagicMock(return_value={"primary_playback_id": "aud_1"})
    sent = []

    def server(method, endpoint, payload=None):
        if method == "GET" and endpoint == "/api/v1/audiobooks/12/manifest":
            return _Resp(new)
        sent.append(payload)
        if payload["manifestRevision"] != new["revision"]:
            return _Resp({"message": "Audiobook manifest has changed"}, status_code=412)
        return _Resp({**payload, "revision": 4})

    with patch.object(client, "_make_request", side_effect=server):
        ok = client.update_audiobook_progress(12, position_seconds=10.0, percentage=0.1,
                                              current_file_id="aud_2")

    assert ok is True
    assert sent[0]["manifestRevision"] == "c" * 64
    assert "status=412" not in caplog.text


def test_update_412_drops_cached_manifest_and_detail(client, caplog):
    """A 412 means the track layout changed; the stale layout must not be reused
    on the next cycle, so the cached manifest and book detail are dropped."""
    manifest = _two_asset_manifest("b" * 64, 3_600_000)
    client._audiobook_api = "playback"
    client._audiobook_manifests[12] = manifest
    client._detail_cache[12] = (time.time(), {"id": 12})
    client._audiobook_playback_states[12] = {"revision": 3, "manifestRevision": manifest["revision"]}
    client.get_audiobook_info = MagicMock(return_value={"primary_playback_id": "aud_1"})

    with patch.object(client, "_make_request", return_value=_Resp({}, status_code=412)):
        ok = client.update_audiobook_progress(12, position_seconds=10.0, percentage=0.1,
                                              current_file_id="aud_1")

    assert ok is False
    assert "BookOrbit audiobook update failed: book_id=12 status=412" in caplog.text
    assert 12 not in client._audiobook_manifests
    assert 12 not in client._detail_cache


def test_malformed_progress_response_warning_carries_the_traceback(client, caplog):
    with patch.object(client, '_make_request', return_value=_Resp(payload=None, status_code=200)):
        with caplog.at_level("WARNING"):
            assert client.get_ebook_progress_rich(5) is None
    record = next(r for r in caplog.records if "malformed/non-JSON progress response for book 5" in r.getMessage())
    assert record.exc_info


def test_update_ebook_progress_uses_primary_file(client):
    client._reading_progress_api = False
    captured = {}
    with patch.object(client, '_make_request', side_effect=lambda m, e, p=None: captured.update(endpoint=e, payload=p) or _Resp(status_code=204)):
        ok = client.update_ebook_progress({"id": 3, "ebookFileId": 12, "title": "X"}, 0.5)
    assert ok is True
    assert captured["endpoint"] == "/api/v1/books/files/12/progress"
    assert captured["payload"]["percentage"] == pytest.approx(50.0)


def test_update_ebook_progress_includes_koreader_progress_when_perfect_ko_xpath_present(client):
    client._reading_progress_api = False
    captured = {}
    locator = LocatorResult(percentage=0.5, cfi="epubcfi(/6/4)", perfect_ko_xpath="/body/DocFragment[12]/body/p[7]/text().0")
    with patch.object(client, '_make_request', side_effect=lambda m, e, p=None: captured.update(endpoint=e, payload=p) or _Resp(status_code=204)):
        ok = client.update_ebook_progress({"id": 3, "ebookFileId": 12, "title": "X"}, 0.5, locator)
    assert ok is True
    assert "koreaderProgress" in captured["payload"]
    assert captured["payload"]["koreaderProgress"] == "/body/DocFragment[12]/body/p[7]/text().0"
    assert captured["payload"]["koreaderProgress"].startswith("/body/DocFragment[")


def test_update_ebook_progress_omits_koreader_progress_when_perfect_ko_xpath_none(client):
    client._reading_progress_api = False
    captured = {}
    locator = LocatorResult(percentage=0.5, cfi="epubcfi(/6/4)", perfect_ko_xpath=None)
    with patch.object(client, '_make_request', side_effect=lambda m, e, p=None: captured.update(endpoint=e, payload=p) or _Resp(status_code=204)):
        ok = client.update_ebook_progress({"id": 3, "ebookFileId": 12, "title": "X"}, 0.5, locator)
    assert ok is True
    assert "koreaderProgress" not in captured["payload"]


def test_update_ebook_progress_reports_http_error_status(client, caplog):
    failed = MagicMock(status_code=503)
    failed.__bool__.return_value = False

    with patch.object(client, '_make_request', return_value=failed):
        ok = client.update_ebook_progress(
            {"id": 3, "ebookFileId": 12, "title": "X"}, 0.5
        )

    assert ok is False
    assert "BookOrbit ebook update failed: 503" in caplog.text
    assert "no response" not in caplog.text


# ---- collections (shelves) ----

def test_get_collection_id_case_insensitive(client):
    with patch.object(client, 'get_all_shelves', return_value=[{"id": 1, "name": "Up Next"}, {"id": 2, "name": "Kobo"}]):
        assert client._get_collection_id("up next") == 1
        assert client._get_collection_id("Kobo") == 2
        assert client._get_collection_id("Missing") is None


def test_ensure_shelf_exists_reuses_existing_collection(client):
    with patch.object(client, '_get_collection_id', return_value=5), \
         patch.object(client, '_make_request') as req:
        assert client.ensure_shelf_exists("Kobo") == 5
    req.assert_not_called()


def test_ensure_shelf_exists_creates_with_icon_field(client):
    # Verified live: BookOrbit REJECTS a name-only body with 400 and requires
    # `icon`, the mirror image of Grimmory (which rejects `iconType`). Neither
    # client's payload may be "harmonised" with the other.
    captured = {}
    with patch.object(client, '_get_collection_id', return_value=None), \
         patch.object(client, '_make_request',
                      side_effect=lambda m, e, p=None: captured.update(endpoint=e, payload=p)
                      or _Resp({"id": 7}, status_code=201)):
        assert client.ensure_shelf_exists("Kobo") == 7
    assert captured["endpoint"] == "/api/v1/collections"
    assert captured["payload"] == {"name": "Kobo", "icon": "bookmark"}


def test_ensure_shelf_exists_logs_status_and_body_on_failure(client, caplog):
    resp = _Resp(status_code=400)
    resp.text = '{"message":"Request body is missing or malformed."}'
    with patch.object(client, '_get_collection_id', return_value=None), \
         patch.object(client, '_make_request', return_value=resp), \
         caplog.at_level("ERROR"):
        assert client.ensure_shelf_exists("Kobo") is None
    # A bare "failed to create collection" is undiagnosable; the rejection detail
    # is what makes a future payload-contract change visible.
    assert "status=400" in caplog.text
    assert "missing or malformed" in caplog.text


def test_move_between_shelves_treats_case_variant_names_as_one_shelf(client):
    # `_get_collection_id` resolves names case-insensitively, so "Kobo" and "kobo"
    # are the SAME collection. A case-sensitive equality guard fell through to
    # add-then-remove against that single collection, which left the book on
    # NEITHER shelf while still returning True.
    calls = []

    def _req(method, endpoint, payload=None):
        calls.append((method, endpoint))
        return _Resp({"id": 2}, status_code=200)

    with patch.object(client, 'get_all_shelves', return_value=[{"id": 2, "name": "Kobo"}]), \
         patch.object(client, '_resolve_book_id_for_filename', return_value=42), \
         patch.object(client, '_make_request', side_effect=_req):
        assert client.move_between_shelves("B.epub", "Kobo", "kobo") is True
        assert client.move_between_shelves("B.epub", " Kobo ", "Kobo") is True
    # The DELETE is the damaging call; neither leg may run for a same-shelf move.
    assert calls == []


def test_add_to_shelf_posts_book_id(client):
    captured = {}
    with patch.object(client, 'ensure_shelf_exists', return_value=5), \
         patch.object(client, '_resolve_book_id_for_filename', return_value=42), \
         patch.object(client, '_make_request', side_effect=lambda m, e, p=None: captured.update(method=m, endpoint=e, payload=p) or _Resp(status_code=201)):
        ok = client.add_to_shelf("Book.epub", "Up Next")
    assert ok is True
    assert captured["endpoint"] == "/api/v1/collections/5/books"
    assert captured["payload"] == {"bookIds": [42]}


def test_move_between_shelves_adds_then_removes(client):
    calls = []
    with patch.object(client, '_resolve_book_id_for_filename', return_value=42), \
         patch.object(client, 'add_book_id_to_shelf', side_effect=lambda *args: calls.append(args) or True), \
         patch.object(client, 'remove_book_id_from_shelf', side_effect=lambda *args: calls.append(args) or True):
        ok = client.move_between_shelves("Book.epub", "Up Next", "Kobo")
    assert ok is True
    assert calls == [(42, "Kobo"), (42, "Up Next")]


def test_move_between_shelves_same_shelf_is_a_noop(client):
    with patch.object(client, '_resolve_book_id_for_filename') as resolve:
        assert client.move_between_shelves("Book.epub", "Kobo", "Kobo") is True
    resolve.assert_not_called()


def test_move_between_shelves_stops_when_destination_add_fails(client):
    with patch.object(client, '_resolve_book_id_for_filename', return_value=42), \
         patch.object(client, 'add_book_id_to_shelf', return_value=False) as add, \
         patch.object(client, 'remove_book_id_from_shelf') as remove:
        assert client.move_between_shelves("Book.epub", "Up Next", "Kobo") is False
    add.assert_called_once_with(42, "Kobo")
    remove.assert_not_called()


def test_move_between_shelves_reports_source_remove_failure(client):
    with patch.object(client, '_resolve_book_id_for_filename', return_value=42), \
         patch.object(client, 'add_book_id_to_shelf', return_value=True), \
         patch.object(client, 'remove_book_id_from_shelf', return_value=False) as remove:
        assert client.move_between_shelves("Book.epub", "Up Next", "Kobo") is False
    remove.assert_called_once_with(42, "Up Next")


# ---- reading sessions ----

def test_create_reading_session_payload_scale(client):
    captured = {}
    with patch.object(client, '_resolve_primary_file_id', return_value=12), \
         patch.object(client, '_make_request', side_effect=lambda m, e, p=None: captured.update(endpoint=e, payload=p) or _Resp(status_code=204)):
        ok = client.create_reading_session(
            book_id=3, start_time=1000.0, end_time=1600.0,
            start_progress=0.20, end_progress=0.35, book_type="EBOOK",
        )
    assert ok is True
    assert captured["endpoint"] == "/api/v1/books/files/12/sessions"
    assert captured["payload"]["durationSeconds"] == 600
    assert captured["payload"]["endProgress"] == pytest.approx(35.0)
    assert captured["payload"]["progressDelta"] == pytest.approx(15.0)
    assert isinstance(captured["payload"]["sessionId"], str) and captured["payload"]["sessionId"]


def test_create_reading_session_rejects_nonpositive_duration(client):
    with patch.object(client, '_resolve_primary_file_id', return_value=12):
        assert client.create_reading_session(3, 1000.0, 1000.0, 0.1, 0.2) is False


def test_search_ebooks_uses_search_endpoint_and_filters_by_format(client):
    # GET /books/search returns hits with `formats` (no files/filename).
    hits = [
        {"id": 1, "title": "Guests", "authors": ["A"], "libraryName": "Ebooks", "formats": ["epub"]},
        {"id": 2, "title": "An Audiobook", "authors": ["B"], "libraryName": "Audiobooks", "formats": ["m4b"]},
    ]

    def fake_request(method, endpoint, payload=None):
        assert method == "GET" and endpoint.startswith("/api/v1/books/search?q=")
        return _Resp(hits)

    details = {
        1: {"id": 1, "title": "Guests", "authors": [{"name": "A"}], "language": "fr",
            "files": [{"id": 11, "format": "epub", "role": "primary", "filename": "Guests.epub"}]},
    }
    with patch.object(client, '_make_request', side_effect=fake_request), \
         patch.object(client, 'get_book_detail', side_effect=lambda bid, force=False: details.get(bid)):
        out = client.search_ebooks("guests")
    assert len(out) == 1  # m4b audiobook excluded by format
    assert out[0]["fileName"] == "Guests.epub"
    assert out[0]["id"] == 1
    assert out[0]["language"] == "fr"


def test_search_ebooks_empty_term_returns_empty(client):
    assert client.search_ebooks("") == []


def test_search_ebooks_carries_edition_metadata_subtitle_series_index(client):
    hits = [
        {"id": 1, "title": "Sorcerer", "authors": ["D. Kensington"],
         "libraryName": "Ebooks", "formats": ["epub"], "seriesName": "Sorcerer"},
    ]

    def fake_request(method, endpoint, payload=None):
        assert method == "GET" and endpoint.startswith("/api/v1/books/search?q=")
        return _Resp(hits)

    details = {
        1: {"id": 1, "title": "Sorcerer", "subtitle": "Book 2",
            "authors": [{"name": "D. Kensington"}], "seriesName": "Sorcerer",
            "seriesIndex": 2,
            "files": [{"id": 11, "format": "epub", "role": "primary",
                       "filename": "Sorcerer_Book2.epub"}]},
    }
    with patch.object(client, '_make_request', side_effect=fake_request), \
         patch.object(client, 'get_book_detail', side_effect=lambda bid, force=False: details.get(bid)):
        out = client.search_ebooks("sorcerer")

    assert len(out) == 1
    row = out[0]
    assert row["id"] == 1
    assert row["fileName"] == "Sorcerer_Book2.epub"
    assert row["subtitle"] == "Book 2"
    assert row["seriesName"] == "Sorcerer"
    assert row["seriesIndex"] == 2


def test_search_ebooks_standalone_book_no_subtitle_no_series(client):
    hits = [
        {"id": 2, "title": "Standalone", "authors": ["A. Author"],
         "libraryName": "Ebooks", "formats": ["epub"]},
    ]

    def fake_request(method, endpoint, payload=None):
        assert method == "GET" and endpoint.startswith("/api/v1/books/search?q=")
        return _Resp(hits)

    details = {
        2: {"id": 2, "title": "Standalone", "authors": [{"name": "A. Author"}],
            "files": [{"id": 22, "format": "epub", "role": "primary",
                       "filename": "Standalone.epub"}]},
    }
    with patch.object(client, '_make_request', side_effect=fake_request), \
         patch.object(client, 'get_book_detail', side_effect=lambda bid, force=False: details.get(bid)):
        out = client.search_ebooks("standalone")

    assert len(out) == 1
    row = out[0]
    assert row["id"] == 2
    assert row["fileName"] == "Standalone.epub"
    assert row["subtitle"] == ""
    assert row["seriesName"] == ""
    assert row["seriesIndex"] is None


def test_search_ebooks_prefers_hit_seriesname_over_detail(client):
    hits = [
        {"id": 3, "title": "Sorcerer", "authors": ["D. Kensington"],
         "libraryName": "Ebooks", "formats": ["epub"], "seriesName": "Sorcerer"},
    ]

    def fake_request(method, endpoint, payload=None):
        assert method == "GET" and endpoint.startswith("/api/v1/books/search?q=")
        return _Resp(hits)

    details = {
        3: {"id": 3, "title": "Sorcerer", "authors": [{"name": "D. Kensington"}],
            "files": [{"id": 33, "format": "epub", "role": "primary",
                       "filename": "Sorcerer.epub"}]},
    }
    with patch.object(client, '_make_request', side_effect=fake_request), \
         patch.object(client, 'get_book_detail', side_effect=lambda bid, force=False: details.get(bid)):
        out = client.search_ebooks("sorcerer")

    assert len(out) == 1
    row = out[0]
    assert row["seriesName"] == "Sorcerer"
    assert row["subtitle"] == ""
    assert row["seriesIndex"] is None


def test_search_audiobooks_carries_edition_metadata(client):
    hits = [
        {"id": 10, "title": "Sorcerer", "authors": ["D. Kensington"],
         "libraryName": "Audiobooks", "formats": ["m4b"], "seriesName": "Sorcerer"},
    ]

    def fake_request(method, endpoint, payload=None):
        assert method == "GET" and endpoint.startswith("/api/v1/books/search?q=")
        return _Resp(hits)

    detail = {
        10: {"id": 10, "title": "Sorcerer", "subtitle": "Book 1",
             "authors": [{"name": "D. Kensington"}], "language": "en", "seriesName": "Sorcerer",
             "seriesIndex": 1,
             "files": [{"id": 101, "format": "m4b", "role": "primary",
                        "filename": "Sorcerer_Book1.m4b", "durationSeconds": 3600.0,
                        "sizeBytes": 1000000}]},
    }
    audio_info = {
        "duration_seconds": 3600.0,
        "tracks": [{"id": 101, "duration_seconds": 3600.0, "size_bytes": 1000000}],
    }
    with patch.object(client, '_make_request', side_effect=fake_request), \
         patch.object(client, 'get_book_detail', side_effect=lambda bid, force=False: detail.get(bid)), \
         patch.object(client, 'get_audiobook_info', return_value=audio_info):
        out = client.search_audiobooks("sorcerer")

    assert len(out) == 1
    row = out[0]
    assert row["id"] == 10
    assert row["title"] == "Sorcerer"
    assert row["subtitle"] == "Book 1"
    assert row["seriesName"] == "Sorcerer"
    assert row["seriesIndex"] == 1
    assert row["language"] == "en"
    assert row["duration_seconds"] == 3600.0
    assert row["num_files"] == 1


def test_search_audiobooks_empty_term_does_not_enrich(client):
    # The empty-query branch lists straight from the cached book index and
    # deliberately skips per-book detail calls (a detail call per book would
    # hit BookOrbit's request throttle on a large library).
    cached = [
        {"id": 5, "title": "Some Book", "authors": "A", "language": "it", "kind": "audiobook"},
        {"id": 6, "title": "An Ebook", "authors": "B", "kind": "ebook"},
    ]

    with patch.object(client, 'get_all_books', return_value=cached), \
         patch.object(client, 'get_book_detail') as mock_detail, \
         patch.object(client, 'get_audiobook_info') as mock_audio:
        out = client.search_audiobooks("")

    assert len(out) == 1
    row = out[0]
    assert row["id"] == 5
    assert row["title"] == "Some Book"
    assert row["language"] == "it"
    assert row["duration_seconds"] is None
    assert row["num_files"] is None
    mock_detail.assert_not_called()
    mock_audio.assert_not_called()


def test_download_book_returns_content(client):
    with patch.object(client, '_resolve_primary_file_id', return_value=12), \
         patch.object(client, '_make_request', return_value=_Resp(status_code=200, content=b"PK\x03\x04epub")):
        data = client.download_book(3)
    assert data == b"PK\x03\x04epub"


# --- Phase 5 read-along delivery additions: get_libraries / scan_library /
# delete_book_file / get_read_aloud_sync(force=...) -----------------------

def test_get_libraries_returns_list_on_success(client):
    payload = [{"id": 7, "name": "Audiobooks", "folders": [{"id": 7, "path": "/audiobooks"}]}]
    with patch.object(client, '_make_request', return_value=_Resp(payload)) as req:
        libs = client.get_libraries()
    req.assert_called_once_with("GET", "/api/v1/libraries")
    assert libs == payload


def test_get_libraries_returns_empty_list_on_http_error(client):
    with patch.object(client, '_make_request', return_value=_Resp(status_code=500)):
        assert client.get_libraries() == []


def test_get_libraries_returns_empty_list_on_no_response(client):
    with patch.object(client, '_make_request', return_value=None):
        assert client.get_libraries() == []


def test_scan_library_posts_to_scanner_endpoint(client):
    with patch.object(client, '_make_request', return_value=_Resp(status_code=202)) as req:
        assert client.scan_library(7) is True
    req.assert_called_once_with("POST", "/api/v1/scanner/libraries/7/scan")


def test_scan_library_returns_false_without_a_library_id(client):
    with patch.object(client, '_make_request') as req:
        assert client.scan_library(None) is False
    req.assert_not_called()


def test_scan_library_returns_false_on_http_error(client):
    with patch.object(client, '_make_request', return_value=_Resp(status_code=500)):
        assert client.scan_library(7) is False


def test_delete_book_file_deletes_by_file_id(client):
    with patch.object(client, '_make_request', return_value=_Resp(status_code=204)) as req:
        assert client.delete_book_file(12503) is True
    req.assert_called_once_with("DELETE", "/api/v1/books/files/12503")


def test_delete_book_file_returns_false_without_a_file_id(client):
    with patch.object(client, '_make_request') as req:
        assert client.delete_book_file(None) is False
    req.assert_not_called()


def test_delete_book_file_returns_false_on_http_error(client):
    with patch.object(client, '_make_request', return_value=_Resp(status_code=404)):
        assert client.delete_book_file(12503) is False


def test_get_read_aloud_sync_force_bypasses_cache(client):
    """force=True must reach get_book_detail with force=True, not the cached detail --
    a caller polling right after a scan needs fresh data, not up to an hour stale."""
    with patch.object(client, 'get_book_detail', return_value={"readAloudSync": {"state": "enabled"}}) as mock_detail:
        sync = client.get_read_aloud_sync(5204, force=True)
    mock_detail.assert_called_once_with(5204, force=True)
    assert sync == {"state": "enabled"}


def test_get_read_aloud_sync_default_does_not_force(client):
    with patch.object(client, 'get_book_detail', return_value={"readAloudSync": {"state": "disabled"}}) as mock_detail:
        client.get_read_aloud_sync(5204)
    mock_detail.assert_called_once_with(5204, force=False)


def _upload(client, tmp_path, *responses):
    path = tmp_path / "Book.readalong.epub"
    path.write_bytes(b"PK\x03\x04epub-bytes")
    client._token = "tok"
    client._token_timestamp = 10**12
    with patch.object(client.session, "post", side_effect=list(responses)) as post:
        try:
            return client.upload_book_file(7, path, "Book.readalong.epub"), post
        except Exception as exc:  # noqa: BLE001 - returned for assertions
            return exc, post


def test_upload_streams_the_file_as_multipart_and_returns_the_new_row(client, tmp_path):
    result, post = _upload(client, tmp_path, _Resp({"id": 99, "format": "epub"}, status_code=201))
    assert result == {"id": 99, "format": "epub"}
    args, kwargs = post.call_args
    assert args[0] == "http://mock/api/v1/books/7/files"
    body = kwargs["data"]
    assert kwargs["headers"]["Content-Type"] == f"multipart/form-data; boundary={body.boundary}"


def test_nothing_reuses_a_connection_after_an_upload_attempt(client, tmp_path):
    """BookOrbit can refuse before reading the file, and the next request on that connection hangs."""
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    seen = []
    upload_answers = [(401, b"{}"), (403, b'{"message": "Insufficient library access level"}')]

    class Recording(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _answer(self, status, payload):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            seen.append((self.path, self.client_address[1]))
            self.send_response(status)
            self.send_header("Content-Length", str(len(payload)))
            if self.close_connection:  # the client asked for it, and BookOrbit confirms it like this
                self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(payload)

        def do_POST(self):
            self._answer(*(upload_answers.pop(0) if self.path.endswith("/files")
                           else (200, b'{"accessToken": "tok2"}')))

        def do_GET(self):
            self._answer(200, b'[{"id": 3}]')

        def log_message(self, *args):
            pass

    path = tmp_path / "Book.readalong.epub"
    path.write_bytes(b"PK\x03\x04epub-bytes")
    client._token = "tok"
    client._token_timestamp = 10**12
    server = ThreadingHTTPServer(("127.0.0.1", 0), Recording)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with patch.dict(os.environ, {"BOOKORBIT_SERVER": f"http://127.0.0.1:{server.server_port}"}):
            with pytest.raises(Exception, match="Insufficient library access level"):
                client.upload_book_file(7, path, "Book.readalong.epub")
            assert client.get_libraries() == [{"id": 3}]
    finally:
        client.session.close()
        server.shutdown()
        server.server_close()
    assert [p.rsplit("/", 1)[-1] for p, _ in seen] == ["files", "login", "files", "libraries"]
    ports = [port for _, port in seen]
    assert ports[0] not in ports[1:]
    assert ports[2] not in ports[3:]


def test_multipart_body_streams_in_chunks_with_an_exact_length(tmp_path):
    from email.parser import BytesParser
    from email.policy import HTTP
    from src.api.bookorbit_client import _MultipartFileBody

    payload = bytes(range(256)) * 5000
    path = tmp_path / "book.bin"
    path.write_bytes(payload)
    filename = 'Odd "name".readalong.epub'
    with open(path, "rb") as fh:
        body = _MultipartFileBody("file", filename, "application/epub+zip", fh)
        chunks = iter(lambda: body.read(8192), b"")
        raw = b"".join(chunks)
    assert len(raw) == len(body)
    message = BytesParser(policy=HTTP).parsebytes(
        f"Content-Type: multipart/form-data; boundary={body.boundary}\r\n\r\n".encode() + raw
    )
    (part,) = message.iter_parts()
    assert part.get_param("name", header="content-disposition") == "file"
    assert part.get_filename() == filename
    assert part.get_payload(decode=True) == payload


def test_upload_retries_once_after_a_401_with_a_fresh_token(client, tmp_path):
    with patch.object(client, "_get_fresh_token", side_effect=["old", "new"]):
        result, post = _upload(client, tmp_path, _Resp(status_code=401), _Resp({"id": 5}, status_code=201))
    assert result == {"id": 5}
    assert post.call_count == 2
    assert post.call_args.kwargs["headers"]["Authorization"] == "Bearer new"


@pytest.mark.parametrize("status,message,kind", [
    (409, "A file named \"Book.readalong.epub\" already exists in this book's folder", "name_conflict"),
    (409, "This file is already attached to this book", "duplicate"),
    (409, "something else", "conflict"),
    (413, "", "too_large"),
    (500, "", "failed"),
])
def test_upload_refusals_are_classified(client, tmp_path, caplog, status, message, kind):
    from src.api.bookorbit_client import BookOrbitUploadError
    with caplog.at_level(logging.INFO, logger="src.api.bookorbit_client"):
        error, _ = _upload(client, tmp_path, _Resp({"message": message} if message else None, status_code=status))
    assert isinstance(error, BookOrbitUploadError)
    assert (error.kind, error.status_code) == (kind, status)
    # Findings 9993/10353: the uploader resolves these two kinds, so they are not warnings.
    refused = [r for r in caplog.records if "refused: status=" in r.getMessage()]
    expected = logging.INFO if kind in ("name_conflict", "duplicate") else logging.WARNING
    assert [r.levelno for r in refused] == [expected]


def test_upload_transport_error_and_missing_token(client, tmp_path):
    from src.api.bookorbit_client import BookOrbitUploadError
    import requests as _requests
    error, _ = _upload(client, tmp_path, _requests.ConnectionError("down"))
    assert isinstance(error, BookOrbitUploadError) and error.kind == "failed"
    with patch.object(client, "_get_fresh_token", return_value=None):
        error, post = _upload(client, tmp_path)
    assert isinstance(error, BookOrbitUploadError) and error.kind == "auth"
    post.assert_not_called()


class _StreamResp(_Resp):
    headers: dict = {}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _download(client, tmp_path, responses):
    """Run download_file_to_path against a scripted series of responses/exceptions."""
    with patch.object(client, "_get_fresh_token", return_value="tok"), \
            patch.object(client.session, "get", side_effect=responses) as get, \
            patch("src.api.bookorbit_client.stream_response_to_path", return_value=True), \
            patch("src.api.bookorbit_client.time.sleep"):
        ok = client.download_file_to_path(12820, tmp_path / "track_000.mp3")
    return ok, get


def test_a_proxy_502_on_a_track_download_is_retried(client, tmp_path, caplog):
    """Live: "BookOrbit file download failed: file_id=12820 status=502" sent a book
    from CTC to a 78-minute CPU Whisper run; the same file downloaded 14 s later."""
    ok, get = _download(client, tmp_path, [_StreamResp(status_code=502), _StreamResp(status_code=200)])
    assert ok is True
    assert get.call_count == 2
    assert "BookOrbit file download failed" not in caplog.text


def test_a_dropped_connection_on_a_track_download_is_retried(client, tmp_path):
    import requests
    ok, get = _download(client, tmp_path, [requests.ConnectionError("reset"), _StreamResp(status_code=200)])
    assert ok is True
    assert get.call_count == 2


def test_a_track_download_gives_up_after_three_server_errors(client, tmp_path, caplog):
    ok, get = _download(client, tmp_path, [_StreamResp(status_code=502)] * 3)
    assert ok is False
    assert get.call_count == 3
    assert "BookOrbit file download failed: file_id=12820 status=502" in caplog.text


def test_a_client_error_on_a_track_download_is_not_retried(client, tmp_path):
    ok, get = _download(client, tmp_path, [_StreamResp(status_code=404)])
    assert ok is False
    assert get.call_count == 1


def test_update_ebook_progress_uses_compare_and_set_when_edited_at_present(client):
    from src.utils.progress_metadata import parse_service_timestamp
    captured = {}
    edited_ts = parse_service_timestamp("2026-10-28T10:00:00.123Z")
    locator = LocatorResult(percentage=0.5, cfi="epubcfi(/6/4)", perfect_ko_xpath="/body/DocFragment[1]")
    with patch.object(client, '_make_request', side_effect=lambda m, e, p=None: captured.update(method=m, endpoint=e, payload=p) or _Resp({
        "results": [{"status": "saved", "progress": {"percentage": 50.0, "updatedAt": "2026-10-28T10:00:00.123Z"}}]
    }, status_code=200)):
        ok = client.update_ebook_progress({"id": 3, "ebookFileId": 12, "title": "X"}, 0.5, locator, edited_at=edited_ts)
    assert ok is True
    assert captured["method"] == "PUT"
    assert captured["endpoint"] == "/api/v1/reading-progress"
    writes = captured["payload"]["writes"]
    assert len(writes) == 1
    w = writes[0]
    assert w["fileId"] == 12
    assert w["percentage"] == pytest.approx(50.0)
    assert w["editedAt"] == "2026-10-28T10:00:00.123Z"
    assert w["text"] == {"cfi": "epubcfi(/6/4)"}
    assert w["koreader"] == "/body/DocFragment[1]"


def test_update_ebook_progress_compare_and_set_superseded(client, caplog):
    from src.utils.progress_metadata import parse_service_timestamp
    edited_ts = parse_service_timestamp("2026-10-28T10:00:00.123Z")
    locator = LocatorResult(percentage=0.5, cfi="epubcfi(/6/4)")
    with patch.object(client, '_make_request', return_value=_Resp({
        "results": [{"status": "superseded", "progress": {"percentage": 60.0, "updatedAt": "2026-10-28T11:00:00.000Z"}}]
    }, status_code=200)):
        ok = client.update_ebook_progress({"id": 3, "ebookFileId": 12, "title": "Test Book"}, 0.5, locator, edited_at=edited_ts)
    assert ok is False
    assert "BookOrbit: kept the newer position for Test Book" in caplog.text
    assert "BookOrbit saved 60.0%" in caplog.text
    assert "after this cycle read it at 2026-10-28T10:00:00.123Z" in caplog.text


@pytest.mark.parametrize("edited_iso", ["2026-10-28T10:00:00.123Z", None])
def test_update_ebook_progress_compare_and_set_404_falls_back_to_legacy(client, edited_iso):
    from src.utils.progress_metadata import parse_service_timestamp
    edited_ts = parse_service_timestamp(edited_iso) if edited_iso else None
    calls = []

    def fake_request(method, endpoint, payload=None):
        calls.append((method, endpoint, payload))
        if method == "PUT" and endpoint == "/api/v1/reading-progress":
            return _Resp(status_code=404)
        return _Resp(status_code=204)

    with patch.object(client, '_resolve_primary_file_id', return_value=None), \
         patch.object(client, '_make_request', side_effect=fake_request):
        ok = client.update_ebook_progress({"id": 3, "ebookFileId": 12, "title": "X"}, 0.5, None, edited_at=edited_ts)
    assert ok is True
    put_calls = [c for c in calls if c[0] == "PUT"]
    post_calls = [c for c in calls if c[0] == "POST"]
    assert len(put_calls) == 1
    assert put_calls[0][1] == "/api/v1/reading-progress"
    assert len(post_calls) == 1
    assert post_calls[0][1] == "/api/v1/books/files/12/progress"
    # The 404 is remembered: the next write goes straight to the legacy route.
    calls.clear()
    with patch.object(client, '_resolve_primary_file_id', return_value=None), \
         patch.object(client, '_make_request', side_effect=fake_request):
        ok2 = client.update_ebook_progress({"id": 3, "ebookFileId": 12, "title": "X"}, 0.5, None, edited_at=edited_ts)
    assert ok2 is True
    put_calls = [c for c in calls if c[0] == "PUT"]
    post_calls = [c for c in calls if c[0] == "POST"]
    assert len(put_calls) == 0
    assert len(post_calls) == 1


def test_update_ebook_progress_first_write_without_edited_at_uses_reading_progress_api(client):
    """Live: an unstarted ebook (updatedAt: null) had no edited_at, so every write went
    to the legacy POST, which BookOrbit 403s (APP_ATTEST_REQUIRED) — the book never
    got a first position and so never got a timestamp."""
    captured = []
    locator = LocatorResult(percentage=0.0996, cfi="epubcfi(/6/8)", perfect_ko_xpath="/body/DocFragment[4]")

    def fake_request(method, endpoint, payload=None):
        captured.append((method, endpoint, payload))
        if method == "POST":
            return _Resp(status_code=403)
        return _Resp({"results": [{"status": "saved"}]}, status_code=200)

    with patch.object(client, '_resolve_primary_file_id', return_value=16735), \
         patch.object(client, '_make_request', side_effect=fake_request):
        ok = client.update_ebook_progress({"id": 6481, "title": "X"}, 0.0996, locator, edited_at=None)
    assert ok is True
    assert [(m, e) for m, e, _ in captured] == [("PUT", "/api/v1/reading-progress")]
    write = captured[0][2]["writes"][0]
    assert "editedAt" not in write
    assert write["fileId"] == 16735
    assert write["percentage"] == pytest.approx(9.96)
    assert write["text"] == {"cfi": "epubcfi(/6/8)"}
    assert write["koreader"] == "/body/DocFragment[4]"


@pytest.mark.parametrize("status", [403, 500])
def test_update_ebook_progress_reading_progress_failure_does_not_fall_back(client, caplog, status):
    captured = []
    with patch.object(client, '_resolve_primary_file_id', return_value=None), \
         patch.object(client, '_make_request', side_effect=lambda m, e, p=None: captured.append((m, e)) or _Resp(status_code=status)):
        ok = client.update_ebook_progress({"id": 3, "ebookFileId": 12, "title": "X"}, 0.5, None, edited_at=None)
    assert ok is False
    assert captured == [("PUT", "/api/v1/reading-progress")]
    assert f"BookOrbit ebook update failed: {status}" in caplog.text
    assert client._reading_progress_api is None


@pytest.fixture
def key_client():
    """A BookOrbit 3.8+ account configured with an API key only (OIDC-only install, #482)."""
    with patch.dict(os.environ, {
        "BOOKORBIT_SERVER": "http://mock",
        "BOOKORBIT_USER": "",
        "BOOKORBIT_PASSWORD": "",
        "BOOKORBIT_API_KEY": "bok_testkey",
    }):
        yield BookOrbitClient()


def test_api_key_alone_counts_as_configured(key_client):
    assert key_client.is_configured() is True
    with patch.dict(os.environ, {"BOOKORBIT_API_KEY": ""}):
        assert key_client.is_configured() is False


def test_api_key_is_sent_as_bearer_and_never_logs_in(key_client):
    with patch.object(key_client.session, "post") as login, \
            patch.object(key_client.session, "get", return_value=_Resp({"ok": 1})) as get:
        resp = key_client._make_request("GET", "/api/v1/libraries")
    assert resp.status_code == 200
    login.assert_not_called()
    assert get.call_args.kwargs["headers"]["Authorization"] == "Bearer bok_testkey"


def test_api_key_wins_over_username_and_password(key_client):
    with patch.dict(os.environ, {"BOOKORBIT_USER": "u", "BOOKORBIT_PASSWORD": "p"}), \
            patch.object(key_client.session, "post") as login:
        assert key_client._get_fresh_token() == "bok_testkey"
    login.assert_not_called()


def test_refused_api_key_is_not_retried_and_logs_once(key_client, caplog):
    """A retry with the same key only feeds BookOrbit's per-IP failure limiter."""
    from src.utils.logging_utils import get_persistent_condition_logger
    conditions = get_persistent_condition_logger()
    conditions.reset()
    try:
        with patch.object(key_client.session, "get", return_value=_Resp(status_code=401)) as get, \
                caplog.at_level("WARNING", logger="src.api.bookorbit_client"):
            assert key_client._make_request("GET", "/api/v1/libraries").status_code == 401
            key_client._make_request("GET", "/api/v1/libraries")
    finally:
        conditions.reset()
    assert get.call_count == 2
    refused = [r for r in caplog.records if "BookOrbit API key refused (401)" in r.getMessage()]
    assert len(refused) == 1


def test_upload_does_not_retry_a_refused_api_key(key_client, tmp_path):
    from src.api.bookorbit_client import BookOrbitUploadError
    error, post = _upload(key_client, tmp_path, _Resp(status_code=401), _Resp({"id": 5}, status_code=201))
    assert isinstance(error, BookOrbitUploadError)
    assert error.status_code == 401
    assert post.call_count == 1


def test_connection_test_uses_api_key_against_auth_me():
    from src import web_server
    me = _Resp({"username": "reader"}, content=b"{}")
    with patch.object(web_server.requests, "get", return_value=me) as get, \
            patch.object(web_server.requests, "post") as login:
        result = web_server._test_bookorbit(True, "http://mock", "", "", "bok_testkey")
    assert result == {"ok": True, "message": "Authenticated with API key as reader"}
    assert get.call_args.args[0] == "http://mock/api/v1/auth/me"
    assert get.call_args.kwargs["headers"]["Authorization"] == "Bearer bok_testkey"
    login.assert_not_called()


def test_connection_test_reports_a_refused_api_key():
    from src import web_server
    with patch.object(web_server.requests, "get", return_value=_Resp(status_code=401)):
        result = web_server._test_bookorbit(True, "http://mock", "", "", "bok_bad")
    assert result["ok"] is False
    assert "API key refused" in result["message"]


def test_cached_only_read_aloud_sync_never_makes_a_request(client):
    """#626: dashboard polls read BookOrbit's read-along status from the detail cache only."""
    client._detail_cache["12"] = (time.time(), {"id": 12, "readAloudSync": {"state": "enabled"}})
    with patch.object(client, "_make_request", side_effect=AssertionError("HTTP on a dashboard poll")):
        assert client.get_read_aloud_sync(12, cached_only=True)["state"] == "enabled"
        assert client.get_read_aloud_sync(99, cached_only=True) is None


def _hash_detail(book_id, *files):
    return {"id": book_id, "files": [
        {"id": file_id, "filename": filename, "format": "epub", "fileHash": doc_hash}
        for file_id, filename, doc_hash in files
    ]}


def test_hash_shared_by_two_books_is_ambiguous(client):
    doc_hash = "8b964999163e50867c18febd9e2499f6"
    with patch.object(client, "_make_request", side_effect=[
        _Resp(_hash_detail(6560, (100, "a.epub", doc_hash))),
        _Resp(_hash_detail(6562, (101, "b.epub", doc_hash))),
    ]):
        client.get_book_detail(6560)
        client.get_book_detail(6562)
    assert client.is_ebook_hash_ambiguous(doc_hash)
    assert client.find_ebook_by_hash(doc_hash) is None
    assert client.find_book_by_filename("a.epub", content_hash=doc_hash) is None


def test_same_book_duplicate_files_prefer_named_file(client):
    doc_hash = "a" * 32
    with patch.object(client, "_make_request", return_value=_Resp(
        _hash_detail(6532, (20, "b.epub", doc_hash), (10, "a.epub", doc_hash))
    )):
        client.get_book_detail(6532)
    assert client.find_ebook_by_hash(doc_hash) == {"id": 6532, "fileId": 10, "filename": "a.epub"}
    assert client.find_ebook_by_hash(doc_hash, filename="b.epub") == {
        "id": 6532, "fileId": 20, "filename": "b.epub"
    }
    with patch.object(client, "_search_raw", return_value=[]), patch.object(
        client, "_make_request", return_value=_Resp(
            _hash_detail(6532, (20, "b.epub", doc_hash), (10, "a.epub", doc_hash))
        ),
    ):
        assert client.find_book_by_filename("b.epub", content_hash=doc_hash)["fileId"] == 20


@pytest.mark.parametrize("changed", [None, "b" * 32])
def test_stale_index_rechecked_before_mapping(client, changed):
    doc_hash = "a" * 32
    original = _hash_detail(6532, (16874, "a.epub", doc_hash))
    replacement = _hash_detail(6532, (16874, "a.epub", changed))
    with patch.object(client, "_make_request", side_effect=[_Resp(original), _Resp(replacement)]) as request:
        client.get_book_detail("6532")
        candidate = client.find_ebook_by_hash(doc_hash)
        assert candidate == {"id": 6532, "fileId": 16874, "filename": "a.epub"}
        assert client.confirm_ebook_hash_match(candidate, doc_hash) is None
        assert request.call_count == 2
    assert client.find_ebook_by_hash(doc_hash) is None


def test_hash_index_evicts_inaccessible_book(client):
    doc_hash = "a" * 32
    with patch.object(client, "_make_request", side_effect=[
        _Resp(_hash_detail(6532, (16874, "a.epub", doc_hash))), _Resp(status_code=404)
    ]):
        client.get_book_detail(6532)
        match = client.find_ebook_by_hash(doc_hash)
        assert match is not None
        assert client.confirm_ebook_hash_match(match, doc_hash) is None
    assert client.find_ebook_by_hash(doc_hash) is None


def _capped_search_requests(match_hash):
    """20 search hits for a short title (the cap); book 7 holds the device file."""
    def request(method, path, **kwargs):
        if "/books/search" in path:
            return _Resp([{"id": bid, "title": f"Air {bid}"} for bid in range(1, 21)])
        bid = int(path.rsplit("/", 1)[-1])
        file_hash = match_hash if bid == 7 else f"{bid:032x}"
        return _Resp(_hash_detail(bid, (bid * 10, f"Air {bid}.epub", file_hash)))
    return request


def test_capped_search_still_finds_exact_hash_match(client):
    doc_hash = "a" * 32
    with patch.object(client, "_make_request", side_effect=_capped_search_requests(doc_hash)):
        match = client.find_book_by_filename("Air (2025).epub", content_hash=doc_hash)
    assert (match["id"], match["fileId"]) == (7, 70)


def test_capped_search_without_exact_match_is_unresolved(client):
    from src.api.bookorbit_client import BookOrbitHashUnresolved

    with patch.object(client, "_make_request", side_effect=_capped_search_requests("b" * 32)):
        with pytest.raises(BookOrbitHashUnresolved):
            client.find_book_by_filename("Air (2025).epub", content_hash="a" * 32)


def test_missing_current_file_id_keeps_its_original_log_text(client, caplog):
    """Codex P3-1: the frozen 'no currentFileId' line was rewritten to 'invalid currentFileId'."""
    client._audiobook_api = "legacy"
    with patch.object(client, '_resolve_primary_file_id', return_value=None), \
            patch.object(client, '_make_request', return_value=None), caplog.at_level("ERROR"):
        assert client.update_audiobook_progress(272, 120.0, 0.5) is False
    assert "BookOrbit audio: cannot update book 272 — no currentFileId" in caplog.text


def test_reset_reading_state_posts_the_book_reset(client):
    client._detail_cache[5180] = (time.time(), {"id": 5180})
    with patch.object(client, '_make_request', return_value=_Resp({"readStatus": {"status": "unread"}})) as request:
        assert client.reset_reading_state("5180") is True
    request.assert_called_once_with("POST", "/api/v1/books/5180/reset-reading-state", {})
    assert 5180 not in client._detail_cache


def test_reset_reading_state_failure_returns_false(client, caplog):
    with patch.object(client, '_make_request', return_value=_Resp(status_code=404)), caplog.at_level("WARNING"):
        assert client.reset_reading_state(5180) is False
    assert "could not reset reading state for book 5180: status=404" in caplog.text


def test_finished_book_ids_reads_every_page_and_only_books_marked_read(client):
    def row(book_id, status):
        return {"id": book_id, "readStatus": {"status": status} if status else None}
    pages = [
        _Resp({"total": 4, "items": [row(1, "read"), row(2, "reading")]}, status_code=201),
        _Resp({"total": 4, "items": [row(3, None), row(4, "read")]}, status_code=201),
    ]
    with patch.object(client, '_make_request', side_effect=pages) as request:
        assert client.get_finished_book_ids() == [1, 4]
    assert [call.args[2]["pagination"]["page"] for call in request.call_args_list] == [0, 1]


@pytest.mark.parametrize("failure", [None, _Resp({"message": "Bad Request"}, status_code=400), _Resp({}, status_code=201)])
def test_finished_book_ids_is_none_when_a_page_fails(client, failure):
    first = _Resp({"total": 2, "items": [{"id": 1, "readStatus": {"status": "read"}}]}, status_code=201)
    with patch.object(client, '_make_request', side_effect=[first, failure]):
        assert client.get_finished_book_ids() is None
