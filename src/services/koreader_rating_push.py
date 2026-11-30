"""Write KOReader end-of-book star ratings into BookOrbit.

BridgeSync reports each sidecar's ``summary.rating`` beside its reading status.
A rating is pushed when it changes on a device, and only to the BookOrbit entry
the bridge already maps the book to. One way: a rating changed in BookOrbit is
not copied back to the device.
"""

import logging
from typing import Any

logger = logging.getLogger(__name__)


def push_koreader_ratings(database_service: Any, bookorbit_client: Any, user_id: int | None) -> int:
    """Push this user's pending KOReader ratings to BookOrbit; returns books written."""
    pending = database_service.get_pending_koreader_ratings(user_id)
    if not pending or bookorbit_client is None or not bookorbit_client.is_configured():
        return 0
    written = 0
    for item in pending:
        md5, rating = item["md5"], item["rating"]
        doc = database_service.get_kosync_document(md5)
        book = (database_service.get_book(doc.linked_abs_id) if doc is not None and doc.linked_abs_id
                else database_service.get_book_by_kosync_id(md5))
        if book is None:
            continue
        uid = database_service._resolve_uid(user_id)
        bookorbit_id = (database_service.resolve_bookorbit_ebook_id(uid, book)
                        or database_service.resolve_bookorbit_audio_id(uid, book))
        if not bookorbit_id:
            continue
        if bookorbit_client.set_personal_rating(bookorbit_id, rating):
            database_service.mark_koreader_rating_synced(md5, rating, user_id)
            written += 1
            logger.info("⭐ KOReader rating: '%s' set to %s stars in BookOrbit",
                        getattr(book, "abs_title", None) or book.abs_id, rating)
    return written
