"""Conservative provider checks and administrator catalog visibility."""
from unittest.mock import MagicMock

import pytest

from src.db.models import Book
from src.web.mapping_maintenance import _probe, check_sources, catalog_rows, mapping_revision, remember_check


@pytest.mark.parametrize("code,expected", [(404, "missing"), (401, "permission"), (403, "permission"),
                                           (429, "unavailable"), (503, "unavailable"),
                                           (200, "available"), (302, "unknown")])
@pytest.mark.parametrize("provider", ["abs", "booklore", "bookorbit", "kavita", "storyteller"])
def test_source_probe_preserves_status(provider, code, expected):
    client = MagicMock()
    response = MagicMock(status_code=code)
    response.json.return_value = {"id": "42"}
    client.session.get.return_value = response
    client._make_request.return_value = response
    client._request.return_value = response
    assert _probe(client, provider, "42") == expected


def test_source_probe_does_not_guess_missing_or_present():
    client = MagicMock()
    client._make_request.return_value = None
    assert _probe(client, "booklore", "42") == "unavailable"
    client._make_request.return_value = MagicMock(status_code=200)
    client._make_request.return_value.json.return_value = {"id": "43"}
    assert _probe(client, "booklore", "42") == "unknown"
    client.is_configured.return_value = False
    assert _probe(client, "booklore", "42") == "unknown"


def test_check_uses_mapping_owner_and_reader_specific_bookorbit_id():
    db, registry = MagicMock(), MagicMock()
    db.get_user.return_value.id = 7
    db.get_user.return_value.active = True
    db.resolve_bookorbit_ebook_id.return_value = "42"
    client = registry.get_clients.return_value.bookorbit_client
    client._make_request.return_value = MagicMock(status_code=404)
    book = Book(abs_id="reader-book", ebook_source="BookOrbit", ebook_source_id="99",
                sync_mode="ebook_only", user_id=7)
    assert check_sources(db, registry, book) == {"audio": "not_applicable", "ebook": "missing"}
    registry.get_clients.assert_called_once_with(7)
    client._make_request.assert_called_once_with("GET", "/api/v1/books/42", timeout=10)


@pytest.mark.parametrize("status,orphan", [("permission", False), ("unavailable", False),
                                         ("unknown", False), ("missing", True)])
def test_orphan_filter_does_not_treat_access_failures_as_missing(status, orphan):
    db = MagicMock()
    book = Book(abs_id=f"catalog-{status}", ebook_source="Grimmory", ebook_source_id="42",
                sync_mode="ebook_only", user_id=7)
    db.get_all_books.return_value = [book]
    db.get_catalog_claimants.return_value = {book.abs_id: [{"id": 7, "username": "reader", "active": True}]}
    revision = mapping_revision(book, [7])
    remember_check(10, revision, {"ebook": status})
    assert catalog_rows(db, 10)[0]["orphan"] is orphan
    assert catalog_rows(db, 11)[0]["orphan"] is False
    book.ebook_source_id = "43"
    assert catalog_rows(db, 10)[0]["orphan"] is False
