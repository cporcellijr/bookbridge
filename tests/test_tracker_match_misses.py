"""Durable negative tracker matching, using a migrated SQLite catalog."""
from unittest.mock import Mock, patch

import pytest
import sqlalchemy as sa

from src.db.database_service import DatabaseService
from src.db.models import Book
from src.sync_clients.fable_sync_client import FableSyncClient
from src.sync_clients.goodreads_sync_client import GoodreadsSyncClient
from src.sync_clients.hardcover_sync_client import HardcoverSyncClient
from src.sync_clients.storygraph_sync_client import StorygraphSyncClient
from src.sync_clients.sync_client_interface import LocatorResult, UpdateProgressRequest
from src.utils.tracker_match_misses import RETRY_SECONDS, fingerprint

TRACKERS = [
    ("hardcover", HardcoverSyncClient, "_automatch_hardcover", "list_candidates_by_title_author"),
    ("fable", FableSyncClient, "_automatch", "search_books"),
    ("goodreads", GoodreadsSyncClient, "_automatch", "search_books"),
    ("storygraph", StorygraphSyncClient, "_automatch_storygraph", "search_books"),
]


@pytest.fixture
def catalog(tmp_path):
    db = DatabaseService(str(tmp_path / "tracker.db"))
    book = Book(abs_id="a1", abs_title="Unknown Work", ebook_filename="a.epub",
                ebook_source="bookorbit", ebook_source_id="12", ebook_source_file_id="34")
    db.save_book(book)
    try:
        yield db, book
    finally:
        db.db_manager.close()


@pytest.mark.parametrize("tracker,client_class,method,search", TRACKERS)
def test_persisted_miss_restart_identity_expiry_and_success(catalog, tracker, client_class, method, search):
    db, book = catalog
    api = Mock()
    api.is_configured.return_value = True
    api.library.return_value = []
    getattr(api, search).return_value = [{"book_id": "other", "title": "Other Work", "author": "Other"}]
    api.get_book.return_value = {"book_id": "matched", "title": "Unknown Work", "pages": 320}
    api.book_url.return_value = "https://example.invalid/books/matched"
    api.resolve_match_for_book.return_value = {"book_id": 123, "title": "Unknown Work", "pages": 320}
    api.get_book_editions.return_value = []
    api.get_book_rating.return_value = {}
    api.get_or_add_user_book.return_value = None
    metadata = Mock(return_value=("Unknown Work", "Writer", "", ""))
    module = client_class.__module__
    llm = Mock()
    llm.is_configured.return_value = True

    def client():
        instance = client_class(api, Mock(), database_service=db, ollama_client=llm)
        setattr(instance, "_gather_match_metadata" if tracker in ("hardcover", "storygraph")
                else "_match_metadata", metadata)
        return instance

    def match(instance):
        kwargs = {"add_to_shelf": False} if tracker == "hardcover" else (
            {"set_initial_status": False} if tracker == "storygraph" else {})
        getattr(instance, method)(book, **kwargs)

    with patch(module + ".tracker_match_enabled", return_value=True), \
            patch(module + ".craft_search_terms", return_value=("Unknown Work", "Writer")) as craft, \
            patch(module + ".judge_best_candidate", return_value=None) as judge, \
            patch("src.utils.tracker_match_misses.time.time", return_value=1_000_000) as clock:
        first = client()
        match(first)
        miss = db.get_tracker_match_miss(tracker, book.abs_id)
        assert miss is not None and miss.attempts == 1
        assert miss.fingerprint == fingerprint(book)
        match(first)
        match(client())
        assert metadata.call_count == craft.call_count == judge.call_count == 1
        assert getattr(api, search).call_count == 1

        book.ebook_source_file_id = "35"
        match(first)
        assert metadata.call_count == 2
        assert db.get_tracker_match_miss(tracker, book.abs_id).attempts == 2

        clock.return_value += RETRY_SECONDS + 1
        # A restart also resets the legacy monotonic retry.
        match(client())
        assert metadata.call_count == 3
        assert db.get_tracker_match_miss(tracker, book.abs_id).attempts == 3

        book.ebook_source_file_id = "36"
        judge.return_value = 0
        getattr(api, search).return_value = [{"book_id": "matched", "title": "Unknown Work", "author": "Writer"}]
        match(client())
        assert getattr(db, "get_" + tracker + "_details")(book.abs_id) is not None
        assert db.get_tracker_match_miss(tracker, book.abs_id) is None


@pytest.mark.parametrize("tracker,client_class,method,search", TRACKERS)
def test_lookup_failure_not_persisted(catalog, tracker, client_class, method, search):
    db, book = catalog
    api = Mock()
    api.is_configured.return_value = True
    api.library.return_value = []
    getattr(api, search).return_value = None
    instance = client_class(api, Mock(), database_service=db, ollama_client=Mock())
    metadata = Mock(return_value=("Unknown Work", "Writer", "", ""))
    setattr(instance, "_gather_match_metadata" if tracker in ("hardcover", "storygraph") else "_match_metadata", metadata)
    with patch(client_class.__module__ + ".tracker_match_enabled", return_value=True), \
            patch(client_class.__module__ + ".craft_search_terms", return_value=("Unknown Work", "Writer")), \
            patch(client_class.__module__ + ".judge_best_candidate", return_value=None):
        getattr(instance, method)(book)
    assert getattr(api, search).called
    assert db.get_tracker_match_miss(tracker, book.abs_id) is None


def test_storygraph_progress_does_not_retry_through_legacy_fallback(catalog):
    db, book = catalog
    db.record_tracker_match_miss("storygraph", book.abs_id, fingerprint(book), 1_000_000)
    api, abs_api = Mock(), Mock()
    instance = StorygraphSyncClient(api, Mock(), abs_api, db)
    with patch("src.utils.tracker_match_misses.time.time", return_value=1_000_001):
        result = instance.update_progress(book, UpdateProgressRequest(locator_result=LocatorResult(percentage=0.5)))
    assert not result.success
    abs_api.get_item_details.assert_not_called()
    api.resolve_book.assert_not_called()


@pytest.mark.real_database_migrations
def test_tracker_miss_migration_base_to_head_and_delete(catalog):
    db, book = catalog
    inspector = sa.inspect(db.db_manager.engine)
    assert set(inspector.get_pk_constraint("tracker_match_misses")["constrained_columns"]) == {"tracker", "abs_id"}
    assert inspector.get_foreign_keys("tracker_match_misses")[0]["options"]["ondelete"] == "CASCADE"
    db.record_tracker_match_miss("fable", book.abs_id, fingerprint(book), 1)
    db.delete_book(book.abs_id)
    assert db.get_tracker_match_miss("fable", book.abs_id) is None
