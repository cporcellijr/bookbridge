"""
Audio bookmark -> ebook highlight (annotation hub), BookOrbit audio, one way.

A BookOrbit audiobook bookmark becomes one highlight of the sentence being
spoken at that moment, stored in the annotation hub so devices and the other
annotation spokes deliver it with no further work. Each copy is tracked in
``audio_bookmark_links`` so edits update it, a deleted bookmark retires it, and
a highlight the reader removed is never recreated.
"""

import logging
import math
import time
from datetime import datetime, timezone
from typing import Any, Optional

from src.api.bookorbit_client import BookOrbitClient
from src.services.readalong_segments import _map_fits_epub
from src.utils.logging_utils import get_persistent_condition_logger
from src.utils.sentence_range import sentence_range
from src.utils.user_config import resolve_setting

logger = logging.getLogger(__name__)

SETTING_KEY = "BOOKORBIT_AUDIO_BOOKMARK_TO_EBOOK"
PROVIDER = "bookorbit"
DIRECTION = "audio_to_ebook"
SOURCE_DEVICE = "bookorbit-audio"
_RECENT_SECONDS = 14 * 24 * 3600
_MAX_BOOKS_PER_CYCLE = 30
_DT_FORMAT = "%Y-%m-%d %H:%M:%S"


def format_hms(position_ms: int) -> str:
    """``H:MM:SS`` for a millisecond position, rounded to the nearest second like BookOrbit's titles."""
    total = (max(0, int(position_ms)) + 500) // 1000
    return f"{total // 3600}:{total % 3600 // 60:02d}:{total % 60:02d}"


def build_note(title: str, note: Optional[str], position_ms: int) -> str:
    """Hub note: the title with its time (unless the title already shows it), plus the bookmark's own note."""
    stamp = format_hms(position_ms)
    head = f"🎧 {title}" if stamp in title else f"🎧 {title} @ {stamp}"
    return f"{head}\n{note}" if note else head


def _hub_datetime(created_at) -> str:
    try:
        parsed = datetime.fromisoformat(str(created_at).replace("Z", "+00:00"))
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone(timezone.utc)
        return parsed.strftime(_DT_FORMAT)
    except (TypeError, ValueError):
        return datetime.now(timezone.utc).strftime(_DT_FORMAT)


class AudioBookmarkSync:
    """Copy BookOrbit audio bookmarks into the annotation hub as sentence highlights."""

    def __init__(self, database_service: Any, alignment_service: Any, ebook_parser: Any) -> None:
        self._db = database_service
        self._alignment = alignment_service
        self._parser = ebook_parser

    @staticmethod
    def _truthy(value) -> bool:
        return str(value or "").strip().lower() in {"true", "1", "yes", "on"}

    def sync_user(self, user_id: int, creds: dict) -> bool:
        """Scan one user's recently active books; True when any highlight changed."""
        if not self._truthy(resolve_setting(creds, SETTING_KEY, "false")):
            return False
        client = BookOrbitClient(credentials=creds)
        if not client.is_configured():
            return False
        counts = {"new": 0, "updated": 0, "retired": 0, "skipped": 0}
        books = self._candidate_books(user_id)
        for book, remote_book_id in books:
            try:
                self._sync_book(user_id, client, book, remote_book_id, counts)
            except Exception as e:
                logger.error("🎧 Audio bookmark sync failed for user %s book %s: %s",
                             user_id, book.abs_id, e, exc_info=True)
        changed = counts["new"] + counts["updated"] + counts["retired"] > 0
        logger.log(
            logging.INFO if changed else logging.DEBUG,
            "🎧 BookOrbit audio bookmarks scanned: user=%s books=%d new=%d updated=%d retired=%d skipped=%d",
            user_id, len(books), counts["new"], counts["updated"], counts["retired"], counts["skipped"],
        )
        return changed

    def _candidate_books(self, user_id: int) -> list:
        # Books idle for more than 14 days are intentionally not rescanned.
        candidates = []
        for book in self._db.get_books_by_status("active", user_id=user_id) or []:
            if not getattr(book, "kosync_doc_id", None) or not (
                getattr(book, "original_ebook_filename", None) or getattr(book, "ebook_filename", None)
            ):
                continue
            remote_id = self._db.resolve_bookorbit_audio_id(user_id, book)
            # A per-user link may point at another edition. Audio bookmark
            # snapshots are only meaningful for the book's BookOrbit source.
            source = getattr(book, "audio_source", None) or "ABS"
            configured_id = (getattr(book, "audio_provider_book_id", None)
                             or getattr(book, "audio_source_id", None))
            if source != "BookOrbit" or not remote_id or str(remote_id) != str(configured_id):
                continue
            candidates.append((book, str(remote_id)))
        # The cap is over the most recently active claimed books, independent
        # of database iteration order.
        activity = self._db.get_latest_state_activity_epochs(
            user_id, [book.abs_id for book, _ in candidates], time.time() - _RECENT_SECONDS)
        eligible = [(book, remote_id) for book, remote_id in candidates if book.abs_id in activity]
        eligible.sort(key=lambda item: activity[item[0].abs_id], reverse=True)
        return eligible[:_MAX_BOOKS_PER_CYCLE]

    def _skip(self, user_id: int, book, bookmark_id: str, reason: str, counts: dict) -> None:
        counts["skipped"] += 1
        get_persistent_condition_logger().warn(
            logger, f"audio-bookmark-skip:{user_id}:{bookmark_id}",
            "🧭 Audio bookmark skipped: user=%s book=%s reason=%s", user_id, book.abs_id, reason,
            level=logging.INFO,
        )

    def _sync_book(self, user_id: int, client, book, remote_book_id: str, counts: dict) -> None:
        bookmarks = client.get_audiobook_bookmarks(remote_book_id)
        if bookmarks is None or not isinstance(bookmarks, list) or any(
                not isinstance(bm, dict) or not bm.get("id") for bm in bookmarks):
            return
        links = {lk["remote_bookmark_id"]: lk for lk in
                 self._db.list_audio_bookmark_links(user_id, PROVIDER, remote_book_id, DIRECTION)}
        seen = set()
        for bm in bookmarks:
            bm_id = str(bm["id"])
            seen.add(bm_id)
            link = links.get(bm_id)
            title = str(bm.get("title") or "Bookmark")
            note = bm.get("note") or None
            raw_position = bm.get("positionMs")
            try:
                numeric_position = float(raw_position)
                if (not math.isfinite(numeric_position) or numeric_position < 0
                        or not numeric_position.is_integer()):
                    raise ValueError("positionMs must be a non-negative integer")
                position_ms = int(numeric_position)
            except (TypeError, ValueError, OverflowError):
                self._skip(user_id, book, bm_id, "invalid audio position", counts)
                continue
            if link is None:
                if self._create(user_id, book, remote_book_id, bm, bm_id, title, note, position_ms, counts):
                    counts["new"] += 1
            elif link["state"] == "retired":
                # A remote UUID can reappear after deletion. Recreate a fresh
                # canonical hub row while leaving its old tombstone intact.
                if self._create(user_id, book, remote_book_id, bm, bm_id, title, note, position_ms, counts):
                    counts["new"] += 1
            elif link["state"] == "active":
                if link["hub_deleted"]:
                    self._db.dismiss_audio_bookmark_link(link["id"])
                elif (link["title"], link["note"]) != (title, note):
                    self._db.update_audio_bookmark_highlight(
                        link["id"], title, note, build_note(title, note, position_ms))
                    counts["updated"] += 1
        for bm_id, link in links.items():
            if bm_id not in seen and link["state"] == "active":
                if link["hub_deleted"]:
                    self._db.dismiss_audio_bookmark_link(link["id"])
                else:
                    if self._db.retire_audio_bookmark_highlight(link["id"]):
                        counts["retired"] += 1
                        logger.info("🗑️ Audio bookmark highlight retired: user=%s book=%s",
                                    user_id, book.abs_id)

    def _create(self, user_id, book, remote_book_id, bm, bm_id, title, note, position_ms, counts) -> bool:
        filename = book.original_ebook_filename or book.ebook_filename
        char_offset = self._alignment.get_char_for_time(
            book.abs_id, position_ms / 1000.0, strict=True)
        if char_offset is None:
            self._skip(user_id, book, bm_id, "no alignment map", counts)
            return False
        try:
            full_text, _ = self._parser.extract_text_and_map(self._parser.resolve_book_path(filename))
        except Exception as e:
            logger.debug("Audio bookmark: could not parse %s: %s", filename, e, exc_info=True)
            full_text = ""
        if not full_text or not _map_fits_epub(self._alignment, book.abs_id, len(full_text)):
            self._skip(user_id, book, bm_id, "alignment map does not fit this ebook", counts)
            return False
        rng = sentence_range(self._parser, filename, char_offset)
        if rng is None:
            self._skip(user_id, book, bm_id, "no sentence range", counts)
            return False
        link = self._db.create_audio_bookmark_highlight(
            user_id,
            {
                "provider": PROVIDER, "direction": DIRECTION, "remote_book_id": remote_book_id,
                "remote_bookmark_id": bm_id, "abs_id": book.abs_id, "position_ms": position_ms,
                "title": title, "note": note,
            },
            {
                "md5": str(book.kosync_doc_id).strip().lower(),
                "datetime": _hub_datetime(bm.get("createdAt")),
                "pos0": rng["pos0"], "pos1": rng["pos1"], "text": rng["text"],
                "drawer": "lighten", "color": "yellow", "chapter": None,
                "note": build_note(title, note, position_ms), "source_device": SOURCE_DEVICE,
            },
        )
        if link is None:
            self._skip(user_id, book, bm_id, "no free annotation key", counts)
            return False
        logger.info("🔖 Audio bookmark highlight linked: user=%s book=%s at=%s",
                    user_id, book.abs_id, format_hms(position_ms))
        return True
