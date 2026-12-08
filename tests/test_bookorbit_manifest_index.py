"""Read-only manifest hash discovery and its snapshot boundaries."""

from unittest.mock import MagicMock, patch

import pytest

from src.api.bookorbit_client import BookOrbitClient

HASH = "4530b926a88305ed52f8b44b8f0cd52b"
OTHER = "a" * 32


def page(*books, version="v1", cursor=None, restart=False):
    return {
        "items": [{"id": bid, "files": [
            {"id": fid, "format": "epub", "downloadVariant": "original", "fileHash": h}
        ]} for bid, fid, h in books],
        "manifestVersion": version, "hasNext": cursor is not None,
        "nextCursor": cursor, "restartRequired": restart,
    }


def response(payload=None, status=200):
    result = MagicMock(status_code=status)
    result.json.return_value = payload
    return result


@pytest.fixture
def orbit():
    return BookOrbitClient(credentials={"BOOKORBIT_SERVER": "http://orbit"})


def index(orbit, user=1):
    return orbit.koreader_hash_index("reader", "key", user_id=user)


def test_manifest_index_requests_original_variant_and_follows_cursor(orbit):
    with patch.object(orbit.session, "get", side_effect=[
        response(page((1, 11, HASH), cursor="next")),
        response(page((2, 22, OTHER))),
    ]) as get:
        assert index(orbit) == {HASH: {(1, 11)}, OTHER: {(2, 22)}}
        assert index(orbit) == {HASH: {(1, 11)}, OTHER: {(2, 22)}}
        assert get.call_count == 2
        for call in get.call_args_list:
            assert call.args[0].endswith("/api/v1/koreader/plugin/catalog/manifest")
            assert call.kwargs["params"]["variant"] == "original"
            assert call.kwargs["params"]["size"] == 200
            assert call.kwargs["headers"] == {"x-auth-user": "reader", "x-auth-key": "key"}
        assert get.call_args_list[1].kwargs["params"]["cursor"] == "next"


def test_manifest_restart_required_rebuilds_once(orbit):
    with patch.object(orbit.session, "get", side_effect=[
        response(page((1, 11, HASH), cursor="next")),
        response(page(restart=True)),
        response(page((2, 22, OTHER))),
    ]) as get:
        assert index(orbit) == {OTHER: {(2, 22)}}
        assert "cursor" not in get.call_args_list[2].kwargs["params"]


def test_manifest_version_change_mid_run_discards_partial(orbit):
    with patch.object(orbit.session, "get", side_effect=[
        response(page((1, 11, HASH), cursor="next")),
        response(page((2, 22, OTHER), version="v2")),
        response(page((2, 22, OTHER), version="v2")),
    ]):
        assert index(orbit) == {OTHER: {(2, 22)}}


def test_manifest_version_change_rebuilds_index(orbit):
    with patch("src.api.bookorbit_client.time.monotonic", side_effect=lambda: clock[0]):
        clock = [100.0]
        with patch.object(orbit.session, "get", side_effect=[
            response(page((1, 11, HASH))),
            response(page((2, 22, OTHER), version="v2")),
            response(page((2, 22, OTHER), version="v2")),
        ]) as get:
            assert index(orbit) == {HASH: {(1, 11)}}
            clock[0] += 601
            assert index(orbit) == {OTHER: {(2, 22)}}
            assert get.call_args_list[1].kwargs["params"]["size"] == 1
            assert get.call_count == 3


def test_manifest_hash_on_two_books_is_ambiguous(orbit):
    with patch.object(orbit.session, "get", return_value=response(page((1, 11, HASH), (2, 22, HASH)))):
        assert index(orbit) == {HASH: {(1, 11), (2, 22)}}
        assert orbit.is_ebook_hash_ambiguous(HASH)


def test_manifest_failure_never_publishes_partial_index(orbit):
    with patch.object(orbit.session, "get", side_effect=[
        response(page((1, 11, HASH), cursor="next")),
        response(None, 503),
    ]):
        assert index(orbit) is None
        assert not orbit.is_ebook_hash_ambiguous(HASH)


def test_manifest_401_is_not_retried(orbit):
    with patch.object(orbit.session, "get", return_value=response(None, 401)) as get:
        assert index(orbit, user=81) is None
        assert index(orbit, user=81) is None
        assert get.call_count == 1


@pytest.fixture
def discovery(orbit, monkeypatch):
    from src.api import kosync_server as server
    db, container = MagicMock(), MagicMock()
    db.get_user_credentials.return_value = {
        "BOOKORBIT_USER": "reader", "BOOKORBIT_KOSYNC_USER": "reader",
        "BOOKORBIT_KOSYNC_KEY": "key",
    }
    db.get_books_by_status.return_value = []
    db.get_all_books.return_value = []
    parser = container.ebook_parser.return_value
    parser.hash_method = "content"
    monkeypatch.setattr(server, "_database_service", db)
    monkeypatch.setattr(server, "_container", container)
    monkeypatch.setattr(server, "get_current_user_id", lambda: 1)
    monkeypatch.setattr(server, "_discovery_client", lambda _: orbit)
    orbit.is_configured = MagicMock(return_value=True)
    orbit.get_all_books = MagicMock(return_value=[])
    orbit.find_book_by_filename = MagicMock(return_value=None)
    orbit.download_book = MagicMock()
    return server, db, parser


def test_manifest_cold_lookup_without_title_hit(orbit, discovery):
    server, db, parser = discovery
    with patch.object(orbit.session, "get", return_value=response(page((6532, 16874, HASH)))) as get:
        with patch.object(orbit, "_make_request", return_value=response({
            "id": 6532, "files": [
                {"id": 16874, "filename": "Exact.epub", "format": "epub", "fileHash": HASH},
            ],
        })) as detail:
            match = server._scan_bookorbit_for_hash(HASH, return_identity=True)
            assert match["id"] == 6532 and match["fileId"] == 16874
            assert get.call_count == 1
            detail.assert_called_once_with("GET", "/api/v1/books/6532")
            orbit.find_book_by_filename.assert_not_called()
            orbit.get_all_books.assert_not_called()
            orbit.download_book.assert_not_called()


@pytest.mark.parametrize("payload,status", [
    (None, 404),
    ({"id": 6532, "files": [{"id": 16874, "format": "epub", "filename": "Exact.epub", "fileHash": OTHER}]}, 200),
])
def test_manifest_hit_confirmed_by_reader_detail(orbit, discovery, payload, status):
    server, db, parser = discovery
    budget = server._BookOrbitDownloadBudget(40)
    with patch.object(orbit.session, "get", return_value=response(page((6532, 16874, HASH)))):
        with patch.object(orbit, "_make_request", return_value=response(payload, status)):
            assert server._scan_bookorbit_for_hash(HASH, download_budget=budget) is None
            assert budget.unresolved
            orbit.find_book_by_filename.assert_not_called()


def test_manifest_index_uses_only_the_readers_kosync_login(orbit, discovery, monkeypatch):
    server, db, parser = discovery
    db.get_user_credentials.return_value = {"BOOKORBIT_USER": "other"}
    monkeypatch.setattr(server, "get_current_user_id", lambda: 2)
    monkeypatch.setenv("BOOKORBIT_KOSYNC_USER", "admin")
    monkeypatch.setenv("BOOKORBIT_KOSYNC_KEY", "admin-key")
    with patch.object(orbit.session, "get") as get:
        assert server._scan_bookorbit_for_hash(HASH) is None
        get.assert_not_called()


def test_manifest_identity_change_cannot_reuse_another_readers_snapshot(orbit):
    with patch.object(orbit.session, "get", side_effect=[
        response(page((1, 11, HASH))),
        response(page((2, 22, OTHER))),
    ]) as get:
        assert index(orbit, user=1) == {HASH: {(1, 11)}}
        assert orbit.koreader_hash_index("another", "other-key", user_id=2) == {OTHER: {(2, 22)}}
        assert orbit.cached_manifest_hash_entries(HASH) == set()
        assert get.call_count == 2


def test_known_manifest_collision_blocks_title_candidate(orbit, discovery):
    from src.api.bookorbit_client import BookOrbitHashUnresolved
    server, db, parser = discovery
    orbit.find_book_by_filename.return_value = {"id": 1, "fileId": 11, "filename": "Exact.epub"}
    with patch.object(orbit.session, "get", return_value=response(page((1, 11, HASH), (2, 22, HASH)))):
        with pytest.raises(BookOrbitHashUnresolved):
            server._resolve_library_ebook_identity("Exact.epub", HASH)
        orbit.find_book_by_filename.assert_not_called()


def test_manifest_not_requested_in_synchronous_request(orbit, discovery):
    from flask import Flask
    server, db, parser = discovery
    with Flask(__name__).test_request_context():
        with patch.object(orbit.session, "get") as get:
            assert server._lookup_bookorbit_manifest_hash(orbit, HASH) is None
            get.assert_not_called()


def test_manifest_unchanged_version_uses_size_one_check(orbit):
    clock = [100.0]
    with patch("src.api.bookorbit_client.time.monotonic", side_effect=lambda: clock[0]):
        with patch.object(orbit.session, "get", side_effect=[
            response(page((1, 11, HASH), cursor="next")),
            response(page((2, 22, OTHER))),
            response(page((1, 11, HASH), cursor="next")),
        ]) as get:
            assert index(orbit) == {HASH: {(1, 11)}, OTHER: {(2, 22)}}
            clock[0] += 601
            assert index(orbit) == {HASH: {(1, 11)}, OTHER: {(2, 22)}}
            assert get.call_count == 3
            assert get.call_args.kwargs["params"]["size"] == 1


def test_two_restart_required_responses_never_publish(orbit):
    with patch.object(orbit.session, "get", return_value=response(page(restart=True))) as get:
        assert index(orbit) is None
        assert get.call_count == 2
        assert orbit.cached_manifest_hash_entries(HASH) == set()


def test_manifest_owner_mismatch_falls_back(orbit, discovery):
    server, db, parser = discovery
    db.get_user_credentials.return_value["BOOKORBIT_KOSYNC_OWNER"] = "different-account"
    with patch.object(orbit.session, "get") as get:
        assert server._scan_bookorbit_for_hash(HASH) is None
        get.assert_not_called()
