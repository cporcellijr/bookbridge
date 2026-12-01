"""Write KOReader end-of-book star ratings into BookOrbit.

BridgeSync reports each sidecar's ``summary.rating`` beside its reading status.
A rating is pushed when it changes on a device, and only to the BookOrbit entry
the bridge already maps the book to. One way: a rating changed in BookOrbit is
not copied back to the device.
"""

import logging
import threading
import time
from datetime import datetime
from typing import Any

logger = logging.getLogger(__name__)
_RETRY_SECONDS = 300.0
_retry_lock = threading.Lock()
_retry_after: dict[tuple[int | None, str, int, str, datetime | None], float] = {}


def push_koreader_ratings(database_service: Any, bookorbit_client: Any, user_id: int | None) -> int:
    """Push this user's pending KOReader ratings to BookOrbit; returns books written."""
    pending = database_service.get_pending_koreader_ratings(user_id)
    if not pending or bookorbit_client is None or not bookorbit_client.is_configured():
        return 0
    written = 0
    uid = database_service._resolve_uid(user_id)
    now = time.monotonic()
    with _retry_lock:
        for key, deadline in list(_retry_after.items()):
            if deadline <= now:
                del _retry_after[key]
    for item in pending:
        md5, rating, observed_at = item["md5"], item["rating"], item["observed_at"]
        doc = database_service.get_kosync_document(md5)
        book = (database_service.get_book(doc.linked_abs_id) if doc is not None and doc.linked_abs_id
                else database_service.get_book_by_kosync_id(md5))
        if book is None:
            continue
        bookorbit_id = (database_service.resolve_bookorbit_ebook_id(uid, book)
                        or database_service.resolve_bookorbit_audio_id(uid, book))
        if not bookorbit_id:
            continue
        retry_key = (uid, md5, rating, str(bookorbit_id), observed_at)
        with _retry_lock:
            if _retry_after.get(retry_key, 0.0) > time.monotonic():
                continue
        if bookorbit_client.set_personal_rating(bookorbit_id, rating):
            with _retry_lock:
                _retry_after.pop(retry_key, None)
            database_service.mark_koreader_rating_synced(md5, rating, user_id)
            written += 1
            logger.info("⭐ KOReader rating: '%s' set to %s stars in BookOrbit",
                        getattr(book, "abs_title", None) or book.abs_id, rating)
        else:
            with _retry_lock:
                _retry_after[retry_key] = time.monotonic() + _RETRY_SECONDS
    return written
