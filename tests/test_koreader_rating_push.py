"""KOReader end-of-book star ratings reach BookOrbit.

BridgeSync reports a sidecar's ``summary.rating`` beside its reading status. The
bridge keeps it per device and writes the newest one to the BookOrbit entry the
book is mapped to, once per change.
"""

import hashlib
import math
from unittest.mock import MagicMock, patch

import pytest

from src.db.database_service import DatabaseService
from src.db.models import Book, KosyncDocument
from src.services.koreader_rating_push import push_koreader_ratings


def _hex(seed: str) -> str:
    return hashlib.md5(seed.encode("utf-8")).hexdigest()


@pytest.fixture
def database(tmp_path):
    service = DatabaseService(str(tmp_path / "rating.db"))
    yield service
    service.db_manager.close()


def _upload(database, device, books, received_at=1000.0):
    return database.upsert_koreader_book_status(
        device=device, device_id=device, books=books, user_id=0, received_at=received_at
    )


def _map_to_bookorbit(database, md5, abs_id="b1", bookorbit_id="6519"):
    database.save_book(Book(abs_id=abs_id, abs_title="Rated Book", status="active",
                            ebook_source="BookOrbit", ebook_source_id=bookorbit_id))
    database.save_kosync_document(KosyncDocument(document_hash=md5, linked_abs_id=abs_id, user_id=0))


def _client(ok=True):
    client = MagicMock()
    client.is_configured.return_value = True
    client.set_personal_rating.return_value = ok
    return client


def test_rating_is_pending_until_written(database):
    md5 = _hex("rated")
    _upload(database, "kindle", [{"md5": md5, "status": "complete", "modified": "2026-11-30", "rating": 4}])
    assert database.get_pending_koreader_ratings(user_id=0) == [{"md5": md5, "rating": 4}]

    database.mark_koreader_rating_synced(md5, 4, user_id=0)
    assert database.get_pending_koreader_ratings(user_id=0) == []

    # The device re-reports the same rating on every upload: nothing to do.
    _upload(database, "kindle", [{"md5": md5, "status": "complete", "modified": "2026-11-30", "rating": 4}])
    assert database.get_pending_koreader_ratings(user_id=0) == []

    # Changing it on the device makes it pending again.
    _upload(database, "kindle", [{"md5": md5, "status": "complete", "modified": "2026-12-01", "rating": 5}])
    assert database.get_pending_koreader_ratings(user_id=0) == [{"md5": md5, "rating": 5}]


def test_newest_device_rating_wins(database):
    md5 = _hex("two-devices")
    _upload(database, "kobo", [{"md5": md5, "status": "complete", "modified": "2026-11-01", "rating": 3}])
    _upload(database, "kindle", [{"md5": md5, "status": "complete", "modified": "2026-11-20", "rating": 5}])
    assert database.get_pending_koreader_ratings(user_id=0) == [{"md5": md5, "rating": 5}]


def test_status_without_rating_is_never_pending(database):
    _upload(database, "kindle", [{"md5": _hex("unrated"), "status": "complete", "modified": "2026-11-30"}])
    assert database.get_pending_koreader_ratings(user_id=0) == []


def test_device_json_ratings_are_coerced_and_junk_dropped(database):
    cases = {"float": (4.0, 4), "zero": (0, None), "six": (6, None), "half": (3.5, None),
             "string": ("4", None), "bool": (True, None), "inf": (math.inf, None)}
    for seed, (sent, _expected) in cases.items():
        _upload(database, "kindle", [{"md5": _hex(seed), "status": "complete", "rating": sent}])
    pending = {row["md5"]: row["rating"] for row in database.get_pending_koreader_ratings(user_id=0)}
    assert pending == {_hex(seed): expected for seed, (_sent, expected) in cases.items() if expected}


def test_push_writes_rating_to_mapped_bookorbit_entry_once(database):
    md5 = _hex("pushed")
    _map_to_bookorbit(database, md5)
    _upload(database, "kindle", [{"md5": md5, "status": "complete", "modified": "2026-11-30", "rating": 4}])
    client = _client()

    assert push_koreader_ratings(database, client, 0) == 1
    client.set_personal_rating.assert_called_once_with("6519", 4)

    client.set_personal_rating.reset_mock()
    assert push_koreader_ratings(database, client, 0) == 0
    client.set_personal_rating.assert_not_called()


def test_failed_write_is_retried_next_time(database):
    md5 = _hex("retry")
    _map_to_bookorbit(database, md5)
    _upload(database, "kindle", [{"md5": md5, "status": "complete", "rating": 2}])

    assert push_koreader_ratings(database, _client(ok=False), 0) == 0
    assert database.get_pending_koreader_ratings(user_id=0) == [{"md5": md5, "rating": 2}]
    assert push_koreader_ratings(database, _client(), 0) == 1


def test_book_not_in_bookorbit_is_skipped(database):
    md5 = _hex("cwa-only")
    database.save_book(Book(abs_id="b2", abs_title="CWA Book", status="active", ebook_source="CWA"))
    database.save_kosync_document(KosyncDocument(document_hash=md5, linked_abs_id="b2", user_id=0))
    _upload(database, "kindle", [{"md5": md5, "status": "complete", "rating": 5}])
    client = _client()

    assert push_koreader_ratings(database, client, 0) == 0
    client.set_personal_rating.assert_not_called()


def test_unconfigured_bookorbit_writes_nothing(database):
    md5 = _hex("no-bookorbit")
    _map_to_bookorbit(database, md5)
    _upload(database, "kindle", [{"md5": md5, "status": "complete", "rating": 5}])
    client = _client()
    client.is_configured.return_value = False

    assert push_koreader_ratings(database, client, 0) == 0
    client.set_personal_rating.assert_not_called()


def test_set_personal_rating_patches_the_book():
    from src.api.bookorbit_client import BookOrbitClient

    client = BookOrbitClient.__new__(BookOrbitClient)
    response = MagicMock(status_code=200)
    with patch.object(BookOrbitClient, "_make_request", return_value=response) as request:
        assert client.set_personal_rating("6519", 4) is True
    request.assert_called_once_with("PATCH", "/api/v1/books/6519/personal-rating", {"rating": 4})

    with patch.object(BookOrbitClient, "_make_request", return_value=MagicMock(status_code=403)):
        assert client.set_personal_rating(6519, 4) is False
