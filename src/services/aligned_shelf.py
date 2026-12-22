"""Shelve-now-or-defer decision behind BOOKLORE_SHELF_REQUIRE_ALIGNMENT."""

import logging
import os
from typing import Any, Optional

from src.db.database_service import DatabaseService
from src.db.models import Book
from src.utils.config_loader import env_truthy
from src.utils.ebook_sources import is_grimmory_source
from src.utils.logging_utils import sanitize_log_data

logger = logging.getLogger(__name__)


def shelf_add_waits_for_alignment(book: Optional[Book]) -> bool:
    """Whether a matched book joins its Grimmory shelf through the aligned-shelf reconcile.

    Only books the reconcile can finish wait: it adds by Grimmory id, and
    ebook-only and audio-only mappings never get an alignment map.
    """
    return bool(
        env_truthy('BOOKLORE_SHELF_REQUIRE_ALIGNMENT')
        and book is not None
        and is_grimmory_source(book.ebook_source)
        and book.ebook_source_id
        and book.sync_mode not in ('ebook_only', 'audiobook_only')
    )


def defer_shelf_add(database_service: DatabaseService, book: Optional[Book], user_id: Optional[int],
                    *, watch_client=None, watch_shelf: str | None = None) -> bool:
    """Queue a matched book's Grimmory shelf add until it is aligned.

    ``user_id`` is the reader whose login and shelf the add would have used.
    Returns False when the book should be shelved now.
    """
    if not shelf_add_waits_for_alignment(book):
        return False
    origin = None
    if watch_client is not None and watch_shelf:
        try:
            identity = watch_client.shelf_target_identity(watch_shelf)
            if isinstance(identity, dict) and identity.get("account_key") and identity.get("shelf_id"):
                origin = dict(identity, source_id=str(book.ebook_source_id))
        except Exception:
            logger.warning("Could not verify deferred Grimmory watch shelf; preserving its membership", exc_info=True)
    if origin:
        database_service.add_pending_shelf_add(book.abs_id, user_id, origin=origin)
    else:
        database_service.add_pending_shelf_add(book.abs_id, user_id)
    logger.info(
        "⏳ '%s' joins its Grimmory shelf once it is aligned",
        sanitize_log_data(book.abs_title or book.abs_id),
    )
    return True


def shared_grimmory_shelf_configured() -> bool:
    """Whether an explicit shared destination is configured now."""
    return bool((os.environ.get("BOOKLORE_SHELF_OWNER") or "").strip()
                and (os.environ.get("BOOKLORE_SHELF_NAME") or "").strip())


def add_grimmory_shelf_assignment(
    database_service: DatabaseService, client: Any, book: Optional[Book],
    source_id: str, shelf_name: str, reader_id: Optional[int], target_user_id: Optional[int],
) -> bool:
    """Add an explicit membership and record only defensible ownership evidence."""
    if not shelf_name or not source_id:
        return False
    evidence = client.shelf_assignment_evidence(source_id, shelf_name)
    if not isinstance(evidence, dict):
        evidence = None
    if not client.add_book_id_to_shelf(source_id, shelf_name):
        return False
    if book is not None:
        if evidence and evidence.get("shelf_absent"):
            identity = client.shelf_target_identity(shelf_name)
            evidence = (dict(identity, created_by_bridge=True)
                        if isinstance(identity, dict) and identity.get("account_key") == evidence["account_key"]
                        and identity.get("shelf_id") else None)
        if evidence and client.shelf_assignment_matches(dict(evidence, shelf_name=shelf_name)) is not True:
            evidence = None
        database_service.record_shelf_assignment(
            book.abs_id, reader_id, target_user_id, shelf_name, source_id, evidence=evidence
        )
    return True
