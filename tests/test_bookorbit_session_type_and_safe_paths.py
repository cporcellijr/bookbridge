import json
import os
import time
import uuid
from pathlib import Path
from unittest.mock import patch

import pytest

from src.api.bookorbit_client import BookOrbitClient, BookOrbitUploadError


class _Resp:
    def __init__(self, data=None, status_code=200, content=b"", headers=None):
        self._data = data
        self.status_code = status_code
        self.content = content
        self.headers = headers or {}

    def json(self):
        return self._data


@pytest.fixture
def client():
    with patch.dict(
        os.environ,
        {
            "BOOKORBIT_SERVER": "http://mock-bookorbit",
            "BOOKORBIT_USER": "alice",
            "BOOKORBIT_PASSWORD": "secret",
            "BOOKORBIT_API_KEY": "",
        },
        clear=False,
    ):
        yield BookOrbitClient()


def test_create_reading_session_audiobook_falls_back_to_ebook_sends_read(client):
    """Audio-leader session falling back to an ebook file must send sessionType='read' and ebook sessionId."""
    captured = {}

    def fake_resolve(book_id, kind):
        return None if kind == "audiobook" else 101

    def fake_request(method, endpoint, data=None, **kwargs):
        captured["method"] = method
        captured["endpoint"] = endpoint
        captured["payload"] = data
        return _Resp({}, 201)

    with patch.object(client, "_resolve_primary_file_id", side_effect=fake_resolve), \
         patch.object(client, "_make_request", side_effect=fake_request):
        ok = client.create_reading_session(
            book_id=7,
            start_time=1000.0,
            end_time=1300.0,
            start_progress=0.1,
            end_progress=0.2,
            book_type="AUDIOBOOK",
        )

    assert ok is True
    assert captured["method"] == "POST"
    assert captured["endpoint"] == "/api/v1/books/files/101/sessions"
    assert captured["payload"]["sessionType"] == "read"
    expected_ebook_sid = str(uuid.uuid5(uuid.NAMESPACE_URL, json.dumps(
        ["http://mock-bookorbit", 7, 101, 1000.0, 1300.0, 300, 0.1, 0.2, "ebook"],
        separators=(",", ":"),
    )))
    expected_audio_sid = str(uuid.uuid5(uuid.NAMESPACE_URL, json.dumps(
        ["http://mock-bookorbit", 7, 101, 1000.0, 1300.0, 300, 0.1, 0.2, "audiobook"],
        separators=(",", ":"),
    )))
    assert captured["payload"]["sessionId"] == expected_ebook_sid
    assert captured["payload"]["sessionId"] != expected_audio_sid


def test_create_reading_session_audiobook_on_audio_file_sends_listen(client):
    """Audio-leader session attached to a real audiobook file keeps sessionType='listen'."""
    captured = {}

    def fake_request(method, endpoint, data=None, **kwargs):
        captured["method"] = method
        captured["endpoint"] = endpoint
        captured["payload"] = data
        return _Resp({}, 201)

    with patch.object(client, "_resolve_primary_file_id", return_value=202) as resolve_mock, \
         patch.object(client, "_make_request", side_effect=fake_request):
        ok = client.create_reading_session(
            book_id=7,
            start_time=1000.0,
            end_time=1300.0,
            start_progress=0.1,
            end_progress=0.2,
            book_type="AUDIOBOOK",
        )

    assert ok is True
    resolve_mock.assert_called_once_with(7, "audiobook")
    assert captured["method"] == "POST"
    assert captured["endpoint"] == "/api/v1/books/files/202/sessions"
    assert captured["payload"]["sessionType"] == "listen"


def test_create_reading_session_pinned_ebook_file_id_overrides_audiobook_type(client):
    """Pinned ebook book_file_id must send sessionType='read' even when book_type='AUDIOBOOK'."""
    captured = {}
    detail = {"id": 7, "files": [{"id": 101, "format": ". epub"}]}

    def fake_request(method, endpoint, data=None, **kwargs):
        captured["endpoint"] = endpoint
        captured["payload"] = data
        return _Resp({}, 201)

    with patch.object(client, "get_book_detail", return_value=detail), \
         patch.object(client, "_make_request", side_effect=fake_request):
        ok = client.create_reading_session(
            book_id=7,
            start_time=1000.0,
            end_time=1300.0,
            start_progress=0.1,
            end_progress=0.2,
            book_type="AUDIOBOOK",
            book_file_id=" 101 ",
        )

    assert ok is True
    assert captured["endpoint"] == "/api/v1/books/files/101/sessions"
    assert captured["payload"]["sessionType"] == "read"


def test_create_reading_session_pinned_audio_file_id_overrides_epub_type(client):
    """Pinned audio book_file_id must send sessionType='listen' even when book_type='EPUB'."""
    captured = {}
    detail = {"id": 7, "files": [{"id": 202, "format": "M4B"}]}

    def fake_request(method, endpoint, data=None, **kwargs):
        captured["endpoint"] = endpoint
        captured["payload"] = data
        return _Resp({}, 201)

    with patch.object(client, "get_book_detail", return_value=detail), \
         patch.object(client, "_make_request", side_effect=fake_request):
        ok = client.create_reading_session(
            book_id=7,
            start_time=1000.0,
            end_time=1300.0,
            start_progress=0.1,
            end_progress=0.2,
            book_type="EPUB",
            book_file_id=202,
        )

    assert ok is True
    assert captured["endpoint"] == "/api/v1/books/files/202/sessions"
    assert captured["payload"]["sessionType"] == "listen"


def test_create_reading_session_pinned_file_infers_format_from_filename(client):
    """Pinned file omitting 'format' falls back to 'filename' extension so EPUB gets 'read'."""
    captured = {}
    detail = {"id": 7, "files": [{"id": 101, "filename": "Book.epub"}]}

    def fake_request(method, endpoint, data=None, **kwargs):
        captured["endpoint"] = endpoint
        captured["payload"] = data
        return _Resp({}, 201)

    with patch.object(client, "get_book_detail", return_value=detail), \
         patch.object(client, "_make_request", side_effect=fake_request):
        ok = client.create_reading_session(
            book_id=7,
            start_time=1000.0,
            end_time=1300.0,
            start_progress=0.1,
            end_progress=0.2,
            book_type="AUDIOBOOK",
            book_file_id=101,
        )

    assert ok is True
    assert captured["endpoint"] == "/api/v1/books/files/101/sessions"
    assert captured["payload"]["sessionType"] == "read"


def test_create_reading_session_pinned_edge_cases_do_not_crash_or_post(client):
    """Missing pinned file, files=None, missing id with 'None', and unsafe book_file_id return False cleanly."""
    with patch.object(client, "get_book_detail", return_value={"id": 7, "files": None}), \
         patch.object(client, "_make_request") as make_req:
        assert client.create_reading_session(
            7, 1000.0, 1300.0, 0.1, 0.2, book_type="AUDIOBOOK", book_file_id=101
        ) is False
        make_req.assert_not_called()

    with patch.object(client, "get_book_detail", return_value={"id": 7, "files": [{"format": "epub"}]}), \
         patch.object(client, "_make_request") as make_req:
        assert client.create_reading_session(
            7, 1000.0, 1300.0, 0.1, 0.2, book_type="AUDIOBOOK", book_file_id="None"
        ) is False
        make_req.assert_not_called()

    with patch.object(client, "get_book_detail", return_value={"id": 7, "files": [{"id": 999, "format": "epub"}]}), \
         patch.object(client, "_resolve_primary_file_id") as resolve_mock, \
         patch.object(client, "_make_request") as make_req:
        assert client.create_reading_session(
            7, 1000.0, 1300.0, 0.1, 0.2, book_type="AUDIOBOOK", book_file_id=101
        ) is False
        resolve_mock.assert_not_called()
        make_req.assert_not_called()

    with patch.object(client, "get_book_detail") as detail_mock, \
         patch.object(client, "_make_request") as make_req:
        assert client.create_reading_session(
            7, 1000.0, 1300.0, 0.1, 0.2, book_type="EPUB", book_file_id="../evil"
        ) is False
        detail_mock.assert_not_called()
        make_req.assert_not_called()


def test_create_reading_session_fallback_exhaustion_fetches_detail_once(client):
    """When get_book_detail fails, audiobook->ebook fallback issues at most one GET /api/v1/books/{id}."""
    with patch.object(client, "_make_request", return_value=None) as make_req:
        assert client.create_reading_session(
            7, 1000.0, 1300.0, 0.1, 0.2, book_type="AUDIOBOOK"
        ) is False
    assert make_req.call_count == 1
    assert make_req.call_args[0] == ("GET", "/api/v1/books/7")

    with patch.object(client, "_make_request", return_value=_Resp({"id": 7, "files": []}, 200)) as make_req:
        assert client.create_reading_session(
            7, 1000.0, 1300.0, 0.1, 0.2, book_type="EPUB"
        ) is False
    assert make_req.call_count == 1


@pytest.mark.parametrize("bad", [
    None, True, False, "", "   ", ".", "..", "1/../2", "a/b", "a\\b", "1?x=2", "1#frag",
    "1 2", 1.5, float("nan"), {}, [], b"123", "\x00", "1\x002", "1\x0b2", "1\x7f2",
    "1\u30002", "123\r\n", "%2e%2e", "1%2f2", "1%5c2", "1%002",
])
def test_safe_path_segment_rejects_invalid_and_traversal_values(bad):
    assert BookOrbitClient._safe_path_segment(bad) is None


@pytest.mark.parametrize("raw,expected", [
    (42, "42"),
    (" 42 ", "42"),
    ("cid:1", "cid%3A1"),
])
def test_safe_path_segment_accepts_and_encodes_valid_values(raw, expected):
    assert BookOrbitClient._safe_path_segment(raw) == expected


def test_bookmark_endpoint_interpolates_percent_encoded_segment(client):
    with patch.object(client, "_make_request", return_value=_Resp({}, 200)) as make_req:
        assert client.update_audiobook_bookmark(7, "cid:1", "Ch 1", None) is True
    assert make_req.call_args[0][:2] == ("PATCH", "/api/v1/audiobooks/7/bookmarks/cid%3A1")


def test_get_book_detail_rejects_bool_and_unhashable_before_cache_lookup(client):
    client._detail_cache[1] = (time.time(), {"id": 1, "files": [{"id": 101, "format": "epub"}]})
    with patch.object(client, "_make_request") as make_req:
        assert client.get_book_detail(True) is None
        assert client.get_book_detail(["bad"]) is None
        assert client.create_reading_session(True, 1000.0, 1300.0, 0.1, 0.2, book_type="EPUB") is False
        make_req.assert_not_called()


def test_endpoints_reject_traversal_ids_without_making_requests(client):
    bad = "../evil"
    with patch.object(client, "_make_request") as make_req, \
         patch.object(client, "_get_fresh_token") as token_mock, \
         patch.object(client.session, "post") as post_mock:
        assert client.set_read_aloud_sync_mode(bad, "AUTO") is False
        assert client.set_personal_rating(bad, 4.5) is False
        assert client.set_personal_rating(True, 4.5) is False
        assert client.get_request(bad) is None
        assert client.cancel_request(bad) is False
        assert client.list_request_releases(bad)[0] is None
        assert client.grab_request_release(bad, 1, "g1")[0] is None
        assert client.scan_library(bad) is False
        assert client.delete_book_file(bad) is False
        with pytest.raises(BookOrbitUploadError) as exc_info:
            client.upload_book_file(bad, Path("/nonexistent/book.epub"), "book.epub")
        assert exc_info.value.kind == "failed"
        assert exc_info.value.status_code is None
        token_mock.assert_not_called()
        post_mock.assert_not_called()

        assert client.get_audiobook_bookmarks(bad) is None
        assert client.create_audiobook_bookmark(bad, "cid-1", 10.0, "Ch 1") == "failed"
        assert client.update_audiobook_bookmark(bad, "cid-1", "Ch 1", None) is False
        assert client.update_audiobook_bookmark(7, bad, "Ch 1", None) is False
        assert client.delete_audiobook_bookmark(bad, "cid-1") is False
        assert client.delete_audiobook_bookmark(7, bad) is False
        assert client.get_audiobook_progress(bad) is None

        client._audiobook_api = "playback"
        with patch.object(client, "get_audiobook_info") as info_mock, \
             patch.object(client, "_get_audiobook_manifest") as manifest_mock:
            assert client.update_audiobook_progress(bad, 10.0, 0.1, current_file_id=1) is False
            info_mock.assert_not_called()
            manifest_mock.assert_not_called()

        client._audiobook_api = "legacy"
        assert client.update_audiobook_progress(bad, 10.0, 0.1, current_file_id=1) is False
        assert client.update_audiobook_progress(7, 10.0, 0.1, current_file_id="aud_123") is False
        assert client.update_audiobook_progress(7, 10.0, 0.1, current_file_id=True) is False

        assert client.find_covering_sessions(True, 100.0, 0.1, 0.2) == []

        with patch.object(client, "_get_collection_id", return_value=bad):
            assert client.list_books_on_shelf("Kobo") == []
            assert client.remove_book_id_from_shelf(7, "Kobo") is False
            with patch.object(client, "_resolve_book_id_for_filename", return_value=7):
                assert client.remove_from_shelf("book.epub", "Kobo") is False
        with patch.object(client, "ensure_shelf_exists", return_value=bad) as ensure_mock:
            assert client.add_book_id_to_shelf(7, "Kobo") is False
            ensure_mock.assert_called_once()
        with patch.object(client, "ensure_shelf_exists", return_value=10) as ensure_mock:
            assert client.add_book_id_to_shelf(bad, "Kobo") is False
            assert client.add_book_id_to_shelf(True, "Kobo") is False
            ensure_mock.assert_not_called()
        with patch.object(client, "_get_collection_id", return_value=10):
            assert client.remove_book_id_from_shelf(bad, "Kobo") is False
            assert client.remove_book_id_from_shelf(True, "Kobo") is False

        make_req.assert_not_called()


def test_continue_scrollers_coerce_malicious_limit(client):
    calls = []

    def fake_request(method, endpoint, *args, **kwargs):
        calls.append((method, endpoint))
        return _Resp({"books": []}, 200)

    with patch.object(client, "_make_request", side_effect=fake_request):
        client.list_continue_reading_books(limit="10&extra=1")
        client.list_continue_listening_books(limit=True)

    assert calls == [
        ("GET", "/api/v1/dashboard/scrollers/continue-reading?limit=100"),
        ("GET", "/api/v1/dashboard/scrollers/continue-listening?limit=100"),
    ]
