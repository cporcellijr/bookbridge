"""Give a reader their own BookOrbit link to a shared book they can open (#725)."""

import logging
from typing import Any, Iterable

from src.db.models import Book
from src.utils.logging_utils import sanitize_log_data

logger = logging.getLogger(__name__)


def adopt_shared_bookorbit_links(database_service: Any, client: Any, user_id: int,
                                 books: Iterable[Book]) -> int:
    """Link the reader to the shared BookOrbit ids their own account lists. Returns books linked.

    A book with several readers never lends its shared id to a reader without a link,
    so a book they got by sharing or joining would skip BookOrbit for good. An id
    missing from the reader's own catalog stays unlinked, a saved id is never replaced,
    and an audiobook the reader removed is not brought back.
    """
    books = [book for book in books if "BookOrbit" in (book.ebook_source, book.audio_source)]
    links = database_service.get_user_bookorbit_links_for_books(user_id, [book.abs_id for book in books])
    linked = 0
    # An empty catalog is fetched again on every lookup, so only the first one may refresh it.
    refresh = True
    for book in books:
        link = links.get(book.abs_id) or {}
        found = {}
        if book.ebook_source == "BookOrbit" and not link.get("ebook_id"):
            found["ebook_id"] = book.ebook_source_id
        if book.audio_source == "BookOrbit" and not link.get("audio_id"):
            audio_id = book.audio_provider_book_id or book.audio_source_id
            if audio_id and not database_service.get_audio_autolink_removal(user_id, "BookOrbit", str(audio_id)):
                found["audio_id"] = audio_id
        for field, value in list(found.items()):
            if not value or not client.get_book_by_id(value, allow_refresh=refresh):
                del found[field]
            refresh = refresh and not value
        if not found:
            continue
        database_service.fill_user_bookorbit_link(user_id, book.abs_id, title=book.abs_title, **found)
        linked += 1
        logger.info("🔗 BookOrbit link added for '%s' (reader %s): their account has the shared copy %s",
                    sanitize_log_data(book.abs_title or book.abs_id), user_id, found)
    return linked
