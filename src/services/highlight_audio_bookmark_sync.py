"""
Ebook highlight -> audiobook bookmark, the reverse of ``audio_bookmark_sync``.

A reader's recent hub highlight (or KOReader page bookmark) becomes a bookmark at the matching moment of
the book's audio (BookOrbit, Audiobookshelf or Grimmory). Each bookmark is tracked in
``audio_bookmark_links`` (direction ``ebook_to_audio``) so note edits update it,
a deleted highlight deletes it, and a bookmark the reader removed in the player
is never recreated. Generated hub rows (copies of audio bookmarks) are never
exported, and the forward scans ignore the bookmarks created here.
"""

import logging
import re
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from src.api.api_clients import ABSClient
from src.api.booklore_client import BookloreClient
from src.api.bookorbit_client import BookOrbitClient
from src.services.audio_bookmark_sync import (
    ABS_PROVIDER, GRIMMORY_PROVIDER, PROVIDER, abs_bookmark_id, candidate_audio_books, format_hms,
    grimmory_track_position,
)
from src.services.highlights_markdown import book_document_md5s
from src.services.readalong_segments import _map_fits_epub
from src.utils.audio_bookmark_sources import AUDIO_NOTE_MARKER, HIGHLIGHT_BOOKMARK_MARKER
from src.utils.config_loader import env_truthy
from src.utils.logging_utils import get_persistent_condition_logger
from src.utils.user_config import resolve_setting

logger = logging.getLogger(__name__)

SETTING_KEY = "EBOOK_HIGHLIGHT_TO_AUDIO_BOOKMARK"
POINTS_SETTING_KEY = "KOREADER_NATIVE_BOOKMARK_SYNC"
DIRECTION = "ebook_to_audio"
# shortcut: older highlights are not back-filled, only the last 14 days are exported; links are only
# reconciled while their book is a candidate (recent, mapped), so a deletion made after the book goes
# quiet reaches the audio bookmark the next time the book is active.
_EXPORT_WINDOW = timedelta(days=14)
_TITLE_CHARS = 60
_BOOKORBIT_NOTE_CHARS = 4000
# Grimmory validates notes as Java strings: 2000 UTF-16 code units.
_GRIMMORY_NOTE_UTF16_BYTES = 4000
_VERIFY_CHARS = 40
# KOReader text-node ordinals can resolve to the start of the element, so look ahead for the quote.
_SEARCH_CHARS = 2000
# Whole-book fallback for anchors this EPUB cannot resolve (a read-along's spans).
_UNIQUE_MIN_CHARS = 20
_UNIQUE_MAX_CHARS = 400


def bookmark_title(text: str) -> str:
    """``📖`` plus the start of the highlight, cut at a word boundary."""
    flat = " ".join((text or "").split())
    if len(flat) <= _TITLE_CHARS:
        return f"{HIGHLIGHT_BOOKMARK_MARKER}{flat}"
    cut = flat[:_TITLE_CHARS]
    if flat[_TITLE_CHARS] != " " and " " in cut:
        cut = cut[:cut.rindex(" ")]
    return f"{HIGHLIGHT_BOOKMARK_MARKER}{cut.rstrip()}…"


def remote_note(provider: str, note: Optional[str]) -> Optional[str]:
    """The highlight note cut to what ``provider`` stores; None when empty or unsupported (ABS)."""
    note = note or ""
    if provider == PROVIDER:
        note = note[:_BOOKORBIT_NOTE_CHARS]
    elif provider == GRIMMORY_PROVIDER:
        # A cut through a surrogate pair leaves half a pair, which "ignore" drops.
        note = note.encode("utf-16-le")[:_GRIMMORY_NOTE_UTF16_BYTES].decode("utf-16-le", "ignore")
    else:
        note = ""
    return note or None


def bookmark_client_id(user_id: int, doc_md5: str, ann_key: str) -> str:
    """Deterministic BookOrbit bookmark id for one highlight."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"bookbridge:audio-bookmark:{user_id}:{doc_md5}:{ann_key}"))


def _squash(value: str) -> str:
    return re.sub(r"\s+", "", value or "")


def locate_quote(full_text: str, char: int, text: str) -> Optional[int]:
    """Offset where the highlight's quote starts at or just after ``char``, whitespace-insensitive."""
    head = _squash(text)[:_VERIFY_CHARS]
    if not head:
        return None
    pattern = re.compile(r"\s*".join(re.escape(c) for c in head))
    match = pattern.search(full_text, max(0, char - 5), char + _SEARCH_CHARS)
    return match.start() if match else None


def locate_unique_quote(full_text: str, text: str) -> Optional[int]:
    """Offset of the whole quote when it occurs exactly once in the book as whole words, else None.

    Quotes under ``_UNIQUE_MIN_CHARS`` non-space characters are refused: too little to identify a passage.
    """
    quote = _squash(text)
    if len(quote) < _UNIQUE_MIN_CHARS:
        return None
    body = r"\s*".join(re.escape(c) for c in quote[:_UNIQUE_MAX_CHARS])
    start = r"(?<!\w)" if re.match(r"\w", quote) else ""
    end = r"(?!\w)" if len(quote) <= _UNIQUE_MAX_CHARS and re.search(r"\w$", quote) else ""
    pattern = re.compile(start + body + end)
    first = pattern.search(full_text)
    if first is None or pattern.search(full_text, first.start() + 1):
        return None
    return first.start()


class HighlightAudioBookmarkSync:
    """Export recent ebook highlights as audiobook bookmarks."""

    def __init__(self, database_service: Any, alignment_service: Any, ebook_parser: Any) -> None:
        self._db = database_service
        self._alignment = alignment_service
        self._parser = ebook_parser
        self._gr_info: dict = {}
        self._points = False

    @staticmethod
    def _truthy(value) -> bool:
        return str(value or "").strip().lower() in {"true", "1", "yes", "on"}

    def sync_user(self, user_id: int, creds: dict) -> bool:
        """Export one user's recent highlights; True when any bookmark changed."""
        if not self._truthy(resolve_setting(creds, SETTING_KEY, "false")):
            return False
        bo_client = BookOrbitClient(credentials=creds)
        abs_client = ABSClient(credentials=creds)
        gr_client = BookloreClient(credentials=creds)
        # Pick providers before the per-cycle cap so a service this reader has off takes no slots.
        bookorbit_audio_on = env_truthy("BOOKORBIT_AUDIO_ENABLED", "true")
        providers = tuple(
            p for p, c in ((PROVIDER, bo_client), (ABS_PROVIDER, abs_client), (GRIMMORY_PROVIDER, gr_client))
            if c.is_configured() and (p != PROVIDER or bookorbit_audio_on)
        )
        books = candidate_audio_books(self._db, user_id, providers) if providers else []
        if not books:
            return False
        abs_list: Optional[list] = None
        abs_list_read = False
        self._gr_info = {}
        # Page bookmarks only reach the hub when the reader turned dog-ear sync on; a stored one
        # from a reader who has it off stays out of their audiobooks too.
        self._points = self._truthy(resolve_setting(creds, POINTS_SETTING_KEY, "false"))
        changed = False
        for book, provider, remote_id in books:
            try:
                if provider == PROVIDER:
                    remote = bo_client.get_audiobook_bookmarks(remote_id)
                    if not isinstance(remote, list) or any(
                            not isinstance(bm, dict) or not bm.get("id") for bm in remote):
                        continue
                    remote_by_id = {str(bm["id"]): bm for bm in remote}
                    client = bo_client
                elif provider == GRIMMORY_PROVIDER:
                    remote = gr_client.get_audiobook_bookmarks(remote_id)
                    if remote is None:
                        continue
                    remote_by_id = {str(bm["id"]): bm for bm in remote}
                    client = gr_client
                else:
                    if not abs_list_read:
                        abs_list, abs_list_read = abs_client.get_bookmarks(), True
                    if abs_list is None:
                        continue
                    remote_by_id = {abs_bookmark_id(bm["libraryItemId"], bm["time"]): bm for bm in abs_list
                                    if bm.get("libraryItemId") == remote_id
                                    and isinstance(bm.get("time"), (int, float))}
                    client = abs_client
                if self._sync_book(user_id, client, book, provider, remote_id, remote_by_id):
                    changed = True
            except Exception as e:
                logger.error("📖 Ebook highlight export failed for user %s book %s: %s",
                             user_id, book.abs_id, e, exc_info=True)
        return changed

    def _skip(self, user_id: int, book, ann_key: str, reason: str) -> None:
        get_persistent_condition_logger().warn(
            logger, f"highlight-audio-skip:{user_id}:{book.abs_id}:{ann_key}",
            "🧭 Ebook highlight skipped: user=%s book=%s reason=%s", user_id, book.abs_id, reason,
            level=logging.INFO,
        )

    def _sync_book(self, user_id: int, client, book, provider: str, remote_id: str,
                   remote_by_id: dict) -> bool:
        changed = False
        # A reader's highlights sit under the hash of the copy they read: the primary, a
        # rewritten BookOrbit file or a read-along, all linked to this book.
        md5s = book_document_md5s(self._db, book)
        # Two audiobooks can share one EPUB; each keeps its own links.
        links_by_md5 = {md5: [lk for lk in self._db.list_reverse_links(user_id, md5, provider)
                              if lk["remote_book_id"] == remote_id] for md5 in md5s}
        # One highlight carried under two hashes keeps one ann_key: it gets one bookmark, and
        # its link stays with the hash that made it.
        claimed = {lk["ann_key"] for links in links_by_md5.values() for lk in links}
        for doc_md5 in md5s:
            if self._sync_document(user_id, client, book, provider, remote_id, remote_by_id, doc_md5,
                                   links_by_md5[doc_md5], claimed):
                changed = True
        return changed

    def _sync_document(self, user_id: int, client, book, provider: str, remote_id: str,
                       remote_by_id: dict, doc_md5: str, links: list, claimed: set) -> bool:
        changed = False
        for link in links:
            if link["state"] != "active":
                continue
            remote = remote_by_id.get(link["remote_bookmark_id"])
            if provider == ABS_PROVIDER and remote is not None and remote.get("title") != link["title"]:
                # An ABS id is only a position: a different title means the reader replaced or
                # renamed our bookmark, so it is theirs now.
                remote = None
            if link["hub_deleted"]:
                # ABS has no stable id, so only delete a bookmark that still carries our title.
                if remote is not None and (provider != ABS_PROVIDER or remote.get("title") == link["title"]):
                    if not self._delete_remote(client, provider, remote_id, link):
                        continue
                self._db.update_audio_bookmark_link(link["id"], state="retired")
                changed = True
                logger.info("🗑️ Audio bookmark copy retired: user=%s book=%s provider=%s",
                            user_id, book.abs_id, provider)
            elif remote is None:
                self._db.update_audio_bookmark_link(link["id"], state="dismissed")
            else:
                # A page bookmark's title came from the book text at export; only its note can change.
                title = link["title"] if link["hub_point"] else bookmark_title(link["hub_text"])
                note = remote_note(provider, link["hub_note"])
                if (title, note) != (link["title"], link["note"]) and self._update_remote(
                        client, provider, remote_id, link, title, note):
                    self._db.update_audio_bookmark_link(link["id"], title=title, note=note)
                    changed = True

        since = datetime.now(timezone.utc).replace(tzinfo=None) - _EXPORT_WINDOW
        # A spoke can re-create a generated copy under its own source; its note still says so.
        rows = [r for r in self._db.list_exportable_highlights(user_id, doc_md5, since)
                if r["ann_key"] not in claimed and not (r["note"] or "").startswith(AUDIO_NOTE_MARKER)
                and (self._points or not r["point"])]
        claimed.update(r["ann_key"] for r in rows)
        if not rows:
            return changed
        filename = book.original_ebook_filename or book.ebook_filename
        try:
            full_text, _ = self._parser.extract_text_and_map(self._parser.resolve_book_path(filename))
        except Exception as e:
            logger.debug("Highlight export: could not parse %s: %s", filename, e, exc_info=True)
            full_text = ""
        if not full_text or not _map_fits_epub(self._alignment, book.abs_id, len(full_text)):
            for row in rows:
                self._skip(user_id, book, row["ann_key"], "alignment map does not fit this ebook")
            return changed
        for row in rows:
            if self._export(user_id, client, book, provider, remote_id, remote_by_id, doc_md5,
                            filename, full_text, row):
                changed = True
        return changed

    def _export(self, user_id, client, book, provider, remote_id, remote_by_id, doc_md5,
                filename, full_text, row) -> bool:
        ann_key = row["ann_key"]
        if row["point"] and doc_md5 != str(book.kosync_doc_id or "").strip().lower():
            # A page bookmark has no quote to verify, and another copy's xpointer need not
            # resolve to the same paragraph in this EPUB.
            self._skip(user_id, book, ann_key, "page bookmark from another copy of the ebook")
            return False
        char = self._parser.resolve_xpath_to_index(filename, row["pos0"])
        if row["point"]:
            # A page bookmark has no quote to check; it marks the top of a page, so the
            # paragraph its xpointer resolves to is close enough.
            # shortcut: an out-of-node offset (e.g. ".99999") is clamped to its node's end, so the
            # error stays within one paragraph; validate offsets if devices ever send such pointers.
            if char is not None and not 0 <= char < len(full_text):
                char = None
            text = full_text[char:char + _TITLE_CHARS * 2] if char is not None else ""
        else:
            char = None if char is None else locate_quote(full_text, char, row["text"])
            if char is None:
                # A copy built differently (a read-along wraps sentences in spans) has anchors this
                # file cannot resolve; a quote found once in the whole book still places it.
                char = locate_unique_quote(full_text, row["text"])
            text = row["text"]
        if char is None:
            self._skip(user_id, book, ann_key, "highlight position not verified")
            return False
        seconds = self._alignment.get_time_for_char(book.abs_id, char, strict=True)
        if seconds is None:
            self._skip(user_id, book, ann_key, "no alignment map")
            return False
        title = bookmark_title(text)
        if provider == PROVIDER:
            position_ms = int(round(seconds * 1000))
            bm_id = bookmark_client_id(user_id, doc_md5, ann_key)
            note = remote_note(PROVIDER, row["note"])
        elif provider == GRIMMORY_PROVIDER:
            return self._export_grimmory(user_id, client, book, remote_id, remote_by_id, doc_md5, row,
                                         int(round(seconds * 1000)), title)
        else:
            position_ms = int(round(seconds)) * 1000
            bm_id = abs_bookmark_id(remote_id, int(round(seconds)))
            note = None
        existing = remote_by_id.get(bm_id)
        if existing is not None:
            # Ours from a create whose reply was lost (BookOrbit ids are ours alone); otherwise
            # the spot is taken, and ABS would overwrite its title.
            ours = provider == PROVIDER or existing.get("title") == title
            result = "created" if ours else "conflict"
        elif provider == PROVIDER:
            result = client.create_audiobook_bookmark(remote_id, bm_id, position_ms, title, note)
        else:
            # shortcut: ABS has no create-if-absent, so a reader bookmark made at this second between
            # our list and this POST gets our title; upgrade if ABS adds a conditional create.
            result = "created" if client.create_bookmark(remote_id, int(round(seconds)), title) else "failed"
        link = None
        if result == "created":
            remote_by_id[bm_id] = {"title": title}
            link = self._db.create_reverse_audio_link(user_id, {
                "provider": provider, "direction": DIRECTION, "remote_book_id": remote_id,
                "remote_bookmark_id": bm_id, "abs_id": book.abs_id, "doc_md5": doc_md5,
                "ann_key": ann_key, "position_ms": position_ms, "title": title, "note": note,
            })
            if link is None:
                result = "conflict"
        return self._finish_export(user_id, book, provider, ann_key, result, link, format_hms(position_ms))

    def _export_grimmory(self, user_id, client, book, remote_id, remote_by_id, doc_md5, row,
                         position_ms: int, title: str) -> bool:
        ann_key = row["ann_key"]
        if remote_id not in self._gr_info:
            self._gr_info[remote_id] = client.get_audiobook_info(remote_id)
        placed = grimmory_track_position(position_ms, self._gr_info[remote_id])
        if placed is None:
            self._skip(user_id, book, ann_key, "unverified track layout")
            return False
        local_ms, track = placed
        note = remote_note(GRIMMORY_PROVIDER, row["note"])
        # shortcut: Grimmory ids are server-assigned and a title is not proof of ownership, so a
        # create whose reply was lost is never adopted: the retry hits the 5 s rule and is logged as
        # occupied, leaving an unlinked copy for the reader to delete; upgrade if Grimmory takes a client id.
        result, bm_id = client.create_audiobook_bookmark(remote_id, local_ms, track, title)
        if result == "created" and note and not client.update_bookmark(bm_id, title, note):
            note = None  # the next cycle sees the note differ and sets it
        link = None
        if result == "created":
            remote_by_id[bm_id] = {"id": bm_id, "title": title, "positionMs": local_ms, "trackIndex": track}
            link = self._db.create_reverse_audio_link(user_id, {
                "provider": GRIMMORY_PROVIDER, "direction": DIRECTION, "remote_book_id": remote_id,
                "remote_bookmark_id": bm_id, "abs_id": book.abs_id, "doc_md5": doc_md5,
                "ann_key": ann_key, "position_ms": position_ms, "title": title, "note": note,
            })
            if link is None:
                result = "conflict"
        return self._finish_export(user_id, book, GRIMMORY_PROVIDER, ann_key, result, link,
                                   format_hms(position_ms))

    def _finish_export(self, user_id, book, provider, ann_key, result, link, at) -> bool:
        if result == "conflict":
            get_persistent_condition_logger().warn(
                logger, f"highlight-audio-occupied:{user_id}:{book.abs_id}:{ann_key}",
                "⚠️ Audio bookmark location already occupied: user=%s book=%s provider=%s at=%s",
                user_id, book.abs_id, provider, at, level=logging.WARNING,
            )
            return False
        if link is None:
            return False
        logger.info("📖 Ebook highlight linked to audio bookmark: user=%s book=%s provider=%s at=%s",
                    user_id, book.abs_id, provider, at)
        return True

    @staticmethod
    def _abs_time(link: dict) -> int:
        return int(link["position_ms"]) // 1000

    def _delete_remote(self, client, provider: str, remote_id: str, link: dict) -> bool:
        if provider == PROVIDER:
            return client.delete_audiobook_bookmark(remote_id, link["remote_bookmark_id"])
        if provider == GRIMMORY_PROVIDER:
            return client.delete_bookmark(link["remote_bookmark_id"])
        return client.delete_bookmark(remote_id, self._abs_time(link))

    def _update_remote(self, client, provider: str, remote_id: str, link: dict, title: str,
                       note: Optional[str]) -> bool:
        if provider == PROVIDER:
            return client.update_audiobook_bookmark(remote_id, link["remote_bookmark_id"], title, note)
        if provider == GRIMMORY_PROVIDER:
            return client.update_bookmark(link["remote_bookmark_id"], title, note)
        return client.update_bookmark(remote_id, self._abs_time(link), title)
