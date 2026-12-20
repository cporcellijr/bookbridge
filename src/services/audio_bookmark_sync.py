"""
Audio bookmark -> ebook highlight (annotation hub), BookOrbit, Audiobookshelf and Grimmory audio.

An audiobook bookmark becomes one highlight of the sentence being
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

from src.api.api_clients import ABSClient, is_synthetic_book_key
from src.api.booklore_client import BookloreClient
from src.api.bookorbit_client import BookOrbitClient
from src.services.readalong_segments import _map_fits_epub
from src.utils.audio_bookmark_sources import (
    ABS_AUDIO_SOURCE, AUDIO_NOTE_MARKER, BOOKORBIT_AUDIO_SOURCE, GRIMMORY_AUDIO_SOURCE,
    HIGHLIGHT_BOOKMARK_MARKER,
)
from src.utils.config_loader import env_truthy
from src.utils.logging_utils import get_persistent_condition_logger
from src.utils.sentence_range import sentence_range
from src.utils.user_config import resolve_setting

logger = logging.getLogger(__name__)

SETTING_KEY = "BOOKORBIT_AUDIO_BOOKMARK_TO_EBOOK"
ABS_SETTING_KEY = "ABS_AUDIO_BOOKMARK_TO_EBOOK"
GRIMMORY_SETTING_KEY = "BOOKLORE_AUDIO_BOOKMARK_TO_EBOOK"
PROVIDER = "bookorbit"
ABS_PROVIDER = "abs"
GRIMMORY_PROVIDER = "booklore"
DIRECTION = "audio_to_ebook"
SOURCE_DEVICE = BOOKORBIT_AUDIO_SOURCE
_SOURCE_BY_PROVIDER = {PROVIDER: BOOKORBIT_AUDIO_SOURCE, ABS_PROVIDER: ABS_AUDIO_SOURCE,
                       GRIMMORY_PROVIDER: GRIMMORY_AUDIO_SOURCE}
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
    head = f"{AUDIO_NOTE_MARKER}{title}" if stamp in title else f"{AUDIO_NOTE_MARKER}{title} @ {stamp}"
    return f"{head}\n{note}" if note else head


def _hub_datetime(created_at) -> str:
    try:
        parsed = datetime.fromisoformat(str(created_at).replace("Z", "+00:00"))
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone(timezone.utc)
        return parsed.strftime(_DT_FORMAT)
    except (TypeError, ValueError):
        return datetime.now(timezone.utc).strftime(_DT_FORMAT)


def abs_bookmark_id(item_id: str, time_s) -> str:
    """Identity of an ABS bookmark: ABS keys them by (library item, time)."""
    return f"{item_id}@{int(time_s) if float(time_s).is_integer() else time_s}"


def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def grimmory_tracks(info: Optional[dict]) -> Optional[list]:
    """``[(start_ms, duration_ms)]`` per track for a folder book, ``[]`` for one file, None when unverified."""
    if not isinstance(info, dict):
        return None
    if info.get("folderBased") is False:
        return []
    tracks = info.get("tracks")
    if info.get("folderBased") is not True or not isinstance(tracks, list) or not tracks:
        return None
    layout, start = [], 0
    for track in tracks:
        duration = track.get("durationMs") if isinstance(track, dict) else None
        # Grimmory leaves an unreadable track out of every later start, so one gap voids the layout.
        if not _is_int(duration) or duration <= 0:
            return None
        layout.append((start, duration))
        start += duration
    return layout


def grimmory_absolute_ms(bookmark: dict, tracks: Optional[list]) -> Optional[int]:
    """Whole-book ms of a Grimmory audio bookmark (track-local ``positionMs`` on folder books); None when unknown."""
    position, track = bookmark.get("positionMs"), bookmark.get("trackIndex")
    if not _is_int(position) or position < 0:
        return None
    if track is None:
        return position
    if not tracks or not _is_int(track) or not 0 <= track < len(tracks):
        return None
    start, duration = tracks[track]
    return start + position if position < duration else None


def grimmory_track_position(absolute_ms: int, info: Optional[dict]) -> Optional[tuple]:
    """``(positionMs, trackIndex)`` Grimmory stores for a whole-book position; None when the layout is unknown."""
    tracks = grimmory_tracks(info)
    if tracks is None:
        return None
    if not tracks:
        return absolute_ms, None
    for index, (start, duration) in enumerate(tracks):
        if start <= absolute_ms < start + duration:
            return absolute_ms - start, index
    return None


def candidate_audio_books(db: Any, user_id: int, providers: tuple) -> list:
    """Recently active, claimed books whose audio source is one of ``providers``.

    Returns ``(book, provider, remote_book_id)`` newest activity first, capped.
    Books idle for more than 14 days are intentionally not rescanned.
    """
    candidates, placeholders = [], []
    for book in db.get_books_by_status("active", user_id=user_id) or []:
        if not getattr(book, "kosync_doc_id", None) or not (
            getattr(book, "original_ebook_filename", None) or getattr(book, "ebook_filename", None)
        ):
            continue
        # Without a real map nothing can be converted; skip before any EPUB parse.
        method = db.get_alignment_method(book.abs_id)
        if method is None:
            continue
        entry = None
        source = getattr(book, "audio_source", None) or "ABS"
        if source == "BookOrbit" and PROVIDER in providers:
            remote_id = db.resolve_bookorbit_audio_id(user_id, book)
            # A per-user link may point at another edition. Audio bookmark
            # snapshots are only meaningful for the book's BookOrbit source.
            configured_id = (getattr(book, "audio_provider_book_id", None)
                             or getattr(book, "audio_source_id", None))
            if remote_id and str(remote_id) == str(configured_id):
                entry = (book, PROVIDER, str(remote_id))
        elif source == "ABS" and ABS_PROVIDER in providers and not is_synthetic_book_key(book.abs_id):
            entry = (book, ABS_PROVIDER, str(book.abs_id))
        elif source == "BookLore" and GRIMMORY_PROVIDER in providers:
            remote_id = (getattr(book, "audio_provider_book_id", None)
                         or getattr(book, "audio_source_id", None))
            if remote_id:
                entry = (book, GRIMMORY_PROVIDER, str(remote_id))
        if entry is not None:
            (placeholders if method in ("linear", "storyteller_linear") else candidates).append((entry, method))
    # The cap is over the most recently active claimed books, independent
    # of database iteration order.
    activity = db.get_latest_state_activity_epochs(
        user_id, [entry[0].abs_id for entry, _ in candidates + placeholders], time.time() - _RECENT_SECONDS)
    for (book, _, _), method in placeholders:
        if book.abs_id in activity:
            get_persistent_condition_logger().warn(
                logger, f"audio-bookmark-placeholder-map:{user_id}:{book.abs_id}",
                "🧭 Audio bookmarks skipped: user=%s book=%s reason=placeholder alignment map (%s)",
                user_id, book.abs_id, method, level=logging.INFO,
            )
    eligible = [entry for entry, _ in candidates if entry[0].abs_id in activity]
    eligible.sort(key=lambda item: activity[item[0].abs_id], reverse=True)
    return eligible[:_MAX_BOOKS_PER_CYCLE]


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
        if not env_truthy("BOOKORBIT_AUDIO_ENABLED", "true"):
            return False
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
        return [(book, remote_id) for book, _, remote_id in
                candidate_audio_books(self._db, user_id, (PROVIDER,))]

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
        echoes = self._db.list_reverse_link_ids(user_id, PROVIDER)
        items = []
        for bm in bookmarks:
            if str(bm["id"]) in echoes:
                continue
            raw_position = bm.get("positionMs")
            try:
                numeric_position = float(raw_position)
                if (not math.isfinite(numeric_position) or numeric_position < 0
                        or not numeric_position.is_integer()):
                    raise ValueError("positionMs must be a non-negative integer")
                position_ms = int(numeric_position)
            except (TypeError, ValueError, OverflowError):
                position_ms = None
            items.append({"id": str(bm["id"]), "title": str(bm.get("title") or "Bookmark"),
                          "note": bm.get("note") or None, "position_ms": position_ms,
                          "created_at": bm.get("createdAt")})
        self._reconcile(user_id, PROVIDER, book, remote_book_id, items, counts)

    def sync_abs_user(self, user_id: int, creds: dict) -> bool:
        """Copy this user's Audiobookshelf bookmarks on recent books; True when any highlight changed."""
        if not self._truthy(resolve_setting(creds, ABS_SETTING_KEY, "false")):
            return False
        client = ABSClient(credentials=creds)
        if not client.is_configured():
            return False
        books = candidate_audio_books(self._db, user_id, (ABS_PROVIDER,))
        if not books:
            return False
        bookmarks = client.get_bookmarks()
        if bookmarks is None:
            return False
        by_item: dict = {}
        for bm in bookmarks:
            item_id, raw_time = bm.get("libraryItemId"), bm.get("time")
            if (not item_id or isinstance(raw_time, bool) or not isinstance(raw_time, (int, float))
                    or not math.isfinite(raw_time) or raw_time < 0):
                continue
            bm_id = abs_bookmark_id(item_id, raw_time)
            created = bm.get("createdAt")
            if isinstance(created, (int, float)) and not isinstance(created, bool):
                created = datetime.fromtimestamp(created / 1000.0, timezone.utc).isoformat()
            by_item.setdefault(str(item_id), []).append({
                "id": bm_id, "title": str(bm.get("title") or "Bookmark"), "note": None,
                "position_ms": int(round(raw_time * 1000)), "created_at": created})
        counts = {"new": 0, "updated": 0, "retired": 0, "skipped": 0}
        for book, _, item_id in books:
            try:
                self._reconcile(user_id, ABS_PROVIDER, book, item_id, by_item.get(item_id, []), counts)
            except Exception as e:
                logger.error("🎧 Audio bookmark sync failed for user %s book %s: %s",
                             user_id, book.abs_id, e, exc_info=True)
        changed = counts["new"] + counts["updated"] + counts["retired"] > 0
        logger.log(
            logging.INFO if changed else logging.DEBUG,
            "🎧 ABS audio bookmarks scanned: user=%s books=%d new=%d updated=%d retired=%d skipped=%d",
            user_id, len(books), counts["new"], counts["updated"], counts["retired"], counts["skipped"],
        )
        return changed

    def sync_grimmory_user(self, user_id: int, creds: dict) -> bool:
        """Copy this user's Grimmory audiobook bookmarks on recent books; True when any highlight changed."""
        if not self._truthy(resolve_setting(creds, GRIMMORY_SETTING_KEY, "false")):
            return False
        client = BookloreClient(credentials=creds)
        if not client.is_configured():
            return False
        books = candidate_audio_books(self._db, user_id, (GRIMMORY_PROVIDER,))
        if not books:
            return False
        echoes = self._db.list_reverse_link_ids(user_id, GRIMMORY_PROVIDER)
        counts = {"new": 0, "updated": 0, "retired": 0, "skipped": 0}
        for book, _, remote_id in books:
            try:
                bookmarks = client.get_audiobook_bookmarks(remote_id)
                if bookmarks is None:
                    continue
                tracks, tracks_read = None, False
                items = []
                for bm in bookmarks:
                    if str(bm["id"]) in echoes:
                        continue
                    if bm.get("trackIndex") is not None and not tracks_read:
                        tracks, tracks_read = grimmory_tracks(client.get_audiobook_info(remote_id)), True
                    items.append({"id": str(bm["id"]), "title": str(bm.get("title") or "Bookmark"),
                                  "note": bm.get("notes") or None,
                                  "position_ms": grimmory_absolute_ms(bm, tracks),
                                  "created_at": bm.get("createdAt")})
                self._reconcile(user_id, GRIMMORY_PROVIDER, book, remote_id, items, counts)
            except Exception as e:
                logger.error("🎧 Audio bookmark sync failed for user %s book %s: %s",
                             user_id, book.abs_id, e, exc_info=True)
        changed = counts["new"] + counts["updated"] + counts["retired"] > 0
        logger.log(
            logging.INFO if changed else logging.DEBUG,
            "🎧 Grimmory audio bookmarks scanned: user=%s books=%d new=%d updated=%d retired=%d skipped=%d",
            user_id, len(books), counts["new"], counts["updated"], counts["retired"], counts["skipped"],
        )
        return changed

    def _reconcile(self, user_id: int, provider: str, book, remote_book_id: str, items: list,
                   counts: dict) -> None:
        """Bring one book's hub copies in line with a successfully read bookmark list.

        ``items``: ``{id, title, note, position_ms (None = invalid), created_at}``.
        """
        links = {lk["remote_bookmark_id"]: lk for lk in
                 self._db.list_audio_bookmark_links(user_id, provider, remote_book_id, DIRECTION)}
        seen = set()
        for item in items:
            bm_id, title, note, position_ms = item["id"], item["title"], item["note"], item["position_ms"]
            seen.add(bm_id)
            link = links.get(bm_id)
            fresh = link is None or link["state"] == "retired"
            # Our ebook-highlight copies carry the marker (and ABS ids are reusable positions), so an
            # unlinked marked bookmark is ours; one already copied keeps syncing if the reader renames it so.
            if fresh and title.startswith(HIGHLIGHT_BOOKMARK_MARKER):
                continue
            if position_ms is None:
                self._skip(user_id, book, bm_id, "invalid audio position", counts)
                continue
            if fresh:
                # A retired remote id can reappear after deletion. Recreate a
                # fresh canonical hub row while leaving its old tombstone intact.
                if self._create(user_id, provider, book, remote_book_id, item, counts):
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

    def _create(self, user_id, provider, book, remote_book_id, item, counts) -> bool:
        bm_id, title, note, position_ms = item["id"], item["title"], item["note"], item["position_ms"]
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
        doc_md5 = str(book.kosync_doc_id).strip().lower()
        if self._db.has_reader_highlight_at(user_id, doc_md5, rng["pos0"], rng["text"]):
            self._skip(user_id, book, bm_id, "reader already highlighted this sentence", counts)
            return False
        link = self._db.create_audio_bookmark_highlight(
            user_id,
            {
                "provider": provider, "direction": DIRECTION, "remote_book_id": remote_book_id,
                "remote_bookmark_id": bm_id, "abs_id": book.abs_id, "position_ms": position_ms,
                "title": title, "note": note,
            },
            {
                "md5": str(book.kosync_doc_id).strip().lower(),
                "datetime": _hub_datetime(item["created_at"]),
                "pos0": rng["pos0"], "pos1": rng["pos1"], "text": rng["text"],
                "drawer": "lighten", "color": "yellow", "chapter": None,
                "note": build_note(title, note, position_ms), "source_device": _SOURCE_BY_PROVIDER[provider],
            },
        )
        if link is None:
            self._skip(user_id, book, bm_id, "no free annotation key", counts)
            return False
        logger.info("🔖 Audio bookmark highlight linked: user=%s book=%s at=%s provider=%s",
                    user_id, book.abs_id, format_hms(position_ms), provider)
        return True
