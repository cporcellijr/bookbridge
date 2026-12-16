"""Catalog-level automatch miss policy and scoped lookup failure tracking."""

import hashlib
import json
import logging
import time
from contextvars import ContextVar
from datetime import datetime, timezone
from functools import wraps
from typing import TYPE_CHECKING, Callable, ParamSpec, TypeVar

from src.db.models import Book, TrackerMatchMiss

if TYPE_CHECKING:
    from src.db.database_service import DatabaseService

P = ParamSpec("P")
T = TypeVar("T")

logger = logging.getLogger(__name__)

RETRY_SECONDS = 7 * 24 * 3600
_lookup_failed: ContextVar[bool | None] = ContextVar("tracker_lookup_failed", default=None)


def track_lookup_failures(func: Callable[P, T]) -> Callable[P, T]:
    """Isolate lookup outcomes to one automatch, including concurrent callers."""
    @wraps(func)
    def wrapped(*args: P.args, **kwargs: P.kwargs) -> T:
        token = _lookup_failed.set(False)
        try:
            return func(*args, **kwargs)
        finally:
            _lookup_failed.reset(token)
    return wrapped


def mark_lookup_failed() -> None:
    """Distinguish a failed request from an empty successful search."""
    if _lookup_failed.get() is not None:
        _lookup_failed.set(True)


def lookup_failed() -> bool:
    """Whether any lookup in this automatch failed."""
    return bool(_lookup_failed.get())


def fingerprint(book: Book) -> str:
    """Hash only local identity fields, including the linked ebook file."""
    fields = ("abs_title", "ebook_filename", "original_ebook_filename", "ebook_source",
              "ebook_source_id", "ebook_source_file_id", "audio_source", "audio_source_id")
    payload = json.dumps([getattr(book, field, None) for field in fields], default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def miss_active(db: "DatabaseService", tracker: str, book: Book) -> bool:
    """Return whether an unchanged book has a recent persisted miss."""
    miss = db.get_tracker_match_miss(tracker, book.abs_id)
    if (isinstance(miss, TrackerMatchMiss) and miss.fingerprint == fingerprint(book)
            and time.time() < miss.missed_at + RETRY_SECONDS):
        logger.debug("%s: automatch for '%s' skipped after a persisted miss", tracker, book.abs_title)
        return True
    return False


def record_miss(db: "DatabaseService", tracker: str, book: Book) -> None:
    """Persist a genuine miss, never a failed lookup."""
    if lookup_failed():
        return
    now = time.time()
    db.record_tracker_match_miss(tracker, book.abs_id, fingerprint(book), now)
    retry_date = datetime.fromtimestamp(now + RETRY_SECONDS, timezone.utc).isoformat()
    logger.info("%s: no confident match for '%s'; next automatch after %s",
                tracker, book.abs_title or book.abs_id, retry_date)
