"""Tests for the new BookloreClient shelf helpers used by the Up Next watcher."""

import os
import sys
from unittest.mock import MagicMock, patch

import pytest

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from src.api.booklore_client import BookloreClient


class _Resp:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code

    def json(self):
        return self._payload


@pytest.fixture
def client():
    db = MagicMock()
    db.get_all_booklore_books.return_value = []
    with patch.dict(os.environ, {
        "BOOKLORE_SERVER": "http://mock",
        "BOOKLORE_USER": "u",
        "BOOKLORE_PASSWORD": "p",
        "DATA_DIR": "/tmp/data",
    }):
        return BookloreClient(database_service=db)


# --------------------------------------------------------------------------
# list_books_on_shelf
# --------------------------------------------------------------------------

def test_list_books_on_shelf_returns_books(client):
    with patch.object(client, '_make_request') as mock_req:
        mock_req.side_effect = [
            _Resp([{"id": "shelf-1", "name": "Up Next"}]),  # GET /shelves
            _Resp([{"id": "b1", "title": "Book One"}, {"id": "b2", "title": "Book Two"}]),
        ]
        with patch.object(client, '_parse_json_response', side_effect=lambda r, _label: r.json()):
            books = client.list_books_on_shelf('Up Next')
    assert len(books) == 2
    assert books[0]['id'] == 'b1'


def test_list_books_on_shelf_enriches_minimal_records_from_cache(client):
    """Grimmory's shelf-books endpoint can return minimal {id} dicts; we
    enrich them with fileName/title/authors from the local _book_id_cache."""
    client._book_id_cache = {
        'b1': {'id': 'b1', 'fileName': 'one.epub', 'title': 'Book One', 'authors': 'A'},
        'b2': {'id': 'b2', 'fileName': 'two.epub', 'title': 'Book Two', 'authors': 'B'},
    }
    with patch.object(client, '_make_request') as mock_req:
        mock_req.side_effect = [
            _Resp([{"id": "shelf-1", "name": "Up Next"}]),
            _Resp([{"id": "b1"}, {"id": "b2"}]),  # minimal records (no title/fileName)
        ]
        with patch.object(client, '_parse_json_response', side_effect=lambda r, _label: r.json()):
            books = client.list_books_on_shelf('Up Next')
    assert len(books) == 2
    assert books[0]['fileName'] == 'one.epub'
    assert books[0]['title'] == 'Book One'
    assert books[1]['fileName'] == 'two.epub'


def test_list_books_on_shelf_passthrough_when_not_in_cache(client):
    """Books not in cache are returned as-is so callers can still see the id."""
    client._book_id_cache = {}
    with patch.object(client, '_make_request') as mock_req:
        mock_req.side_effect = [
            _Resp([{"id": "shelf-1", "name": "Up Next"}]),
            _Resp([{"id": "unknown"}]),
        ]
        with patch.object(client, '_parse_json_response', side_effect=lambda r, _label: r.json()):
            books = client.list_books_on_shelf('Up Next')
    assert len(books) == 1
    assert books[0]['id'] == 'unknown'


def test_list_books_on_shelf_unknown_shelf_returns_empty(client):
    with patch.object(client, '_make_request') as mock_req:
        mock_req.return_value = _Resp([{"id": "shelf-1", "name": "Other"}])
        with patch.object(client, '_parse_json_response', side_effect=lambda r, _label: r.json()):
            books = client.list_books_on_shelf('Up Next')
    assert books == []


def test_list_books_on_shelf_empty_name(client):
    assert client.list_books_on_shelf('') == []


def test_list_books_on_shelf_request_failure_returns_empty(client):
    with patch.object(client, '_make_request') as mock_req:
        mock_req.side_effect = [
            _Resp([{"id": "shelf-1", "name": "Up Next"}]),
            _Resp(None, status_code=500),
        ]
        with patch.object(client, '_parse_json_response', side_effect=lambda r, _label: r.json() if r else None):
            books = client.list_books_on_shelf('Up Next')
    assert books == []


@pytest.mark.parametrize("method,args", [
    ("add_to_shelf", ("book.epub",)),
    ("remove_from_shelf", ("book.epub",)),
    ("add_book_id_to_shelf", (628,)),
    ("remove_book_id_from_shelf", (628,)),
])
@pytest.mark.parametrize("shelf", [None, "", "   "])
def test_blank_shelf_does_not_contact_grimmory(client, method, args, shelf):
    with patch.dict(os.environ, {"BOOKLORE_SHELF_NAME": ""}),          patch.object(client, "_make_request") as request,          patch.object(client, "find_book_by_filename") as find:
        assert getattr(client, method)(*args, shelf) is False
    request.assert_not_called()
    find.assert_not_called()


def test_secondary_admin_blank_never_removes_from_kobo(client, caplog):
    client._creds = {"__allow_global_fallback__": False, "BOOKLORE_SHELF_NAME": ""}
    with patch.dict(os.environ, {"BOOKLORE_SHELF_NAME": "Kobo"}),          patch.object(client, "_make_request") as request:
        assert client.remove_book_id_from_shelf(628) is False
    request.assert_not_called()
    assert "Removed Grimmory book 628 from shelf: Kobo" not in caplog.text


def test_explicit_kobo_removal_remains_available(client, caplog):
    import logging
    with patch.object(client, "_get_shelf_id", return_value=1),          patch.object(client, "_make_request", return_value=_Resp({}, 204)) as request,          caplog.at_level(logging.INFO):
        assert client.remove_book_id_from_shelf(628, "Kobo")
    request.assert_called_once_with("POST", "/api/v1/books/shelves", {
        "bookIds": [628], "shelvesToAssign": [], "shelvesToUnassign": [1],
    })
    assert "Removed Grimmory book 628 from shelf: Kobo" in caplog.text


@pytest.mark.parametrize("payload,expected", [
    ([], True), ([{"id": 628}], False), ({"content": []}, False),
    ([{"name": "unknown"}], False),
])
def test_assignment_evidence_requires_complete_absence(client, payload, expected):
    with patch.object(client, "shelf_account_key", return_value="account"),             patch.object(client, "_make_request", side_effect=[
                _Resp([{"id": 17, "name": "Reading"}]), _Resp(payload)
            ]):
        evidence = client.shelf_assignment_evidence(628, "Reading")
    assert bool(evidence) == expected


# --------------------------------------------------------------------------
# move_between_shelves
# --------------------------------------------------------------------------

def test_move_between_shelves_adds_then_removes(client):
    calls = []
    with patch.object(client, 'add_to_shelf', side_effect=lambda *a: calls.append(('add',) + a) or True), \
         patch.object(client, 'remove_from_shelf', side_effect=lambda *a: calls.append(('remove',) + a) or True):
        ok = client.move_between_shelves('book.epub', 'Up Next', 'Kobo')
    assert ok is True
    assert calls == [('add', 'book.epub', 'Kobo'), ('remove', 'book.epub', 'Up Next')]


def test_move_between_shelves_keeps_source_when_destination_add_fails(client):
    # The source shelf is the book's only remaining home if the add fails, so the
    # remove leg must not run — otherwise the book lands on neither shelf.
    with patch.object(client, 'add_to_shelf', return_value=False) as mock_add, \
         patch.object(client, 'remove_from_shelf') as mock_rm:
        ok = client.move_between_shelves('book.epub', 'Up Next', 'Kobo')
    assert ok is False
    mock_add.assert_called_once_with('book.epub', 'Kobo')
    mock_rm.assert_not_called()


def test_move_between_shelves_reports_source_remove_failure(client):
    with patch.object(client, 'add_to_shelf', return_value=True), \
         patch.object(client, 'remove_from_shelf', return_value=False) as mock_rm:
        ok = client.move_between_shelves('book.epub', 'Up Next', 'Kobo')
    assert ok is False
    mock_rm.assert_called_once_with('book.epub', 'Up Next')


def test_move_between_shelves_same_shelf_noop(client):
    with patch.object(client, 'remove_from_shelf') as mock_rm, \
         patch.object(client, 'add_to_shelf') as mock_add:
        ok = client.move_between_shelves('book.epub', 'Kobo', 'Kobo')
    assert ok is True
    mock_rm.assert_not_called()
    mock_add.assert_not_called()


def test_move_between_shelves_missing_args(client):
    assert client.move_between_shelves('', 'a', 'b') is False
    assert client.move_between_shelves('x', '', 'b') is False
    assert client.move_between_shelves('x', 'a', '') is False


# --------------------------------------------------------------------------
# shelf creation (Grimmory builds disagree about the create payload)
# --------------------------------------------------------------------------

def test_create_shelf_keeps_icon_metadata_when_accepted(client):
    with patch.object(client, '_make_request', return_value=_Resp({'id': 7}, 201)) as req:
        resp = client._create_shelf('Kobo')
    assert resp.status_code == 201
    req.assert_called_once_with(
        'POST', '/api/v1/shelves', {'name': 'Kobo', 'icon': '📚', 'iconType': 'PRIME_NG'}
    )


def test_create_shelf_retries_without_icon_metadata_on_rejection(client):
    # Observed live: this Grimmory build answers 400 "Request body is missing or
    # malformed." whenever `iconType` is present, so shelf auto-creation never
    # worked. The name-only retry is what every build accepts.
    responses = [_Resp({'message': 'Request body is missing or malformed.'}, 400),
                 _Resp({'id': 13, 'name': 'Kobo'}, 201)]
    with patch.object(client, '_make_request', side_effect=responses) as req:
        resp = client._create_shelf('Kobo')
    assert resp.status_code == 201
    assert [c.args[2] for c in req.call_args_list] == [
        {'name': 'Kobo', 'icon': '📚', 'iconType': 'PRIME_NG'},
        {'name': 'Kobo'},
    ]


def test_create_shelf_does_not_retry_ambiguous_server_failure(client):
    with patch.object(client, '_make_request', return_value=_Resp({'message': 'nope'}, 500)) as req:
        assert client._create_shelf('Kobo') is None
    assert req.call_count == 1


def test_get_or_create_shelf_id_resolves_after_icon_retry(client):
    responses = [_Resp({'message': 'malformed'}, 400), _Resp({'id': 13, 'name': 'Kobo'}, 201)]
    with patch.object(client, '_get_shelf_id', return_value=None), \
         patch.object(client, '_make_request', side_effect=responses):
        assert client._get_or_create_shelf_id('Kobo') == 13


@pytest.mark.parametrize("fallback,expected", [(True, "Synced"), (False, "")])
def test_blank_saved_shelf_inherits_only_for_primary_admin(client, fallback, expected):
    from src.utils.user_config import resolve_setting
    client._creds = {"__allow_global_fallback__": fallback, "BOOKLORE_SHELF_NAME": ""}
    with patch.dict(os.environ, {"BOOKLORE_SHELF_NAME": "Synced"}),             patch.object(client, "_get_or_create_shelf_id", return_value=17) as get_shelf,             patch.object(client, "_make_request", return_value=_Resp({}, 204)):
        assert resolve_setting(client._creds, "BOOKLORE_SHELF_NAME", "") == expected
        assert client.add_book_id_to_shelf(628) is fallback
        if fallback:
            get_shelf.assert_called_once_with("Synced")
        else:
            get_shelf.assert_not_called()


@pytest.mark.parametrize("response,known", [
    (_Resp([]), True), (_Resp([{"id": 1, "name": "Other"}]), True),
    (_Resp(None, 500), False), (_Resp(None), False), (_Resp([{"name": "Other"}]), False),
])
def test_new_shelf_evidence_distinguishes_absent_from_unknown(client, response, known):
    with patch.object(client, "shelf_account_key", return_value="account"),             patch.object(client, "_make_request", return_value=response):
        evidence = client.shelf_assignment_evidence(628, "Reading")
    assert evidence == ({"shelf_absent": True, "account_key": "account"} if known else None)
