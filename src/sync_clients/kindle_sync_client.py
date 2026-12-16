"""Reading-position sync with the stock Kindle reader, for linked Send-to-Kindle documents.

Positions are byte offsets into the document's decoded MOBI markup (the Kindle's
``most_recent_read``). Reads map the offset onto the markup's plain text; the
reported percentage is measured on that plain text, so it lines up with the EPUB.
Writes find the leader's text in the same plain text, snap to the start of the
enclosing block and write that offset. Amazon has no position record (and no guid) for
a document until it is first opened on the Kindle. A document BookBridge sent can still
get its first position before that: its guid is derived from the converted file (a seed).

Every observation carries ``kindle_doc`` (device serial and document id): the first
reading of a document on a device is recorded as its starting point, never as movement.
"""

import json
import logging
import os
import re
import threading
import time
from functools import lru_cache
from pathlib import Path
from typing import Optional

import rapidfuzz

from src.api.kindle_client import (
    KindleAuthError,
    KindleClient,
    KindleDocumentNotFound,
    KindleError,
    KindleRateLimited,
)
from src.db.models import Book, State
from src.services import kindle_discovery
from src.sync_clients.sync_client_interface import ServiceState, SyncClient, SyncResult, UpdateProgressRequest
from src.utils.logging_utils import get_persistent_condition_logger
from src.utils.mobi_text import char_index_at, mobi_guid, mobi_html, plain_text_map
from src.utils.progress_metadata import state_metadata_kwargs

logger = logging.getLogger(__name__)

# Characters of plain text handed to the sync cycle from the Kindle's position onwards.
TEXT_WINDOW = 800
_ANCHOR_WORDS = 10
# The Kindle saves its own page position a little past the block it was sent to; within this
# many characters past the target it is already there and is not written again.
_ALREADY_THERE_CHARS = 300
# Snapping a write to its block start may move it back at most this far (or the sync threshold, if larger).
_SNAP_LIMIT_CHARS = 2000
_BLOCK_TAGS = frozenset(b"p div h1 h2 h3 h4 h5 h6 blockquote li dd dt pre table tr td".split())
# Real markup only: comments, then tags whose quoted attribute values may hold '<' or '>'.
_MARKUP_TAG = re.compile(rb"""<!--.*?-->|<(?:[^>"']|"[^"]*"|'[^']*')*>""", re.DOTALL)
_TAG_NAME = re.compile(rb"<\s*(/?)\s*([A-Za-z][A-Za-z0-9]*)")

# Amazon's throttling, per reader: no Kindle call before this monotonic time.
_throttled_until: dict = {}
# Sent documents Amazon is still converting, per reader and document: (no download before this
# monotonic time, the last wait). The wait doubles from the first to the longest.
_conversion_wait: dict = {}
_CONVERSION_WAIT_FIRST = 120
_CONVERSION_WAIT_LONGEST = 1800
# Metadata of a sent document BookBridge placed before its first open: the offset it placed.
# Kept until the Kindle shows reading of its own, so a first open that ignored it never leads.
SEED_KEY = "kindle_seed"
# The offset of a first open that ignored BookBridge's place (a second one is not reader movement).
STALE_KEY = "kindle_ignored_at"


@lru_cache(maxsize=4)
def _document_map(path: str, _size: int, _mtime_ns: int) -> tuple:
    """``(markup, plain text, char -> markup byte offsets)`` of a downloaded document."""
    markup = mobi_html(Path(path).read_bytes())
    text, offsets = plain_text_map(markup)
    return markup, text, offsets


def _revision(path: Path) -> tuple:
    stat = path.stat()
    return stat.st_size, stat.st_mtime_ns


def _map_file(path: Path) -> tuple:
    return _document_map(str(path), *_revision(path))


def locate_text(text: str, phrase: str, hint: Optional[float], fuzzy_cutoff: int = 80) -> Optional[int]:
    """Character index in ``text`` where ``phrase`` starts; None when it cannot be placed with confidence.

    The whole phrase first (repeats resolve to the occurrence nearest ``hint``, 0-1);
    then its first 10-word run found exactly once, moved back by the words before it;
    then, for phrases of at least 10 words, a fuzzy match within 10% of ``hint``.
    """
    words = (phrase or "").split()
    if not words or not text:
        return None
    clean = " ".join(words)
    hits, at = [], text.find(clean)
    while at != -1:
        hits.append(at)
        at = text.find(clean, at + 1)
    if hits:
        target = (hint if hint is not None else 0.0) * len(text)
        return min(hits, key=lambda h: abs(h - target))
    for i in range(len(words) - _ANCHOR_WORDS + 1):
        anchor = " ".join(words[i:i + _ANCHOR_WORDS])
        if text.count(anchor) == 1:
            return max(0, text.find(anchor) - len(" ".join(words[:i])) - (1 if i else 0))
    if hint is None or len(words) < _ANCHOR_WORDS:
        return None
    start = int(max(0.0, hint - 0.10) * len(text))
    window = text[start:int(min(1.0, hint + 0.10) * len(text))]
    found = rapidfuzz.fuzz.partial_ratio_alignment(clean, window, score_cutoff=fuzzy_cutoff)
    return start + found.dest_start if found else None


def block_start(markup: bytes, offset: int) -> int:
    """Byte offset of the opening tag of the innermost block still open at ``offset`` (``offset`` if none).

    Comments and quoted attribute values are not tags; a self-closing tag opens nothing.
    """
    stack: list = []
    for m in _MARKUP_TAG.finditer(markup, 0, offset):
        tag = _TAG_NAME.match(m.group())
        if not tag or tag.group(2).lower() not in _BLOCK_TAGS:
            continue
        name = tag.group(2).lower()
        if tag.group(1):
            for i in range(len(stack) - 1, -1, -1):
                if stack[i][0] == name:
                    del stack[i:]
                    break
        elif not m.group().endswith(b"/>"):
            stack.append((name, m.start()))
    return stack[-1][1] if stack else offset


def _pct_at(document: tuple, offset) -> Optional[float]:
    """Plain-text fraction at a sidecar byte offset; None when the offset is not inside the document.

    An offset in the markup after the last character is the end of the book (1.0).
    """
    markup, text, offsets = document
    if not text or not isinstance(offset, int) or isinstance(offset, bool) or not 0 <= offset < len(markup):
        return None
    return min(char_index_at(offsets, offset), len(text)) / len(text)


def _metadata_of(state: Optional[State]) -> dict:
    try:
        metadata = json.loads(getattr(state, "locator_json", None) or "{}")
    except (TypeError, ValueError):
        return {}
    return metadata if isinstance(metadata, dict) else {}


def _binding_of(state: Optional[State]) -> Optional[str]:
    return _metadata_of(state).get("kindle_doc")


def _sent_unopened(state: Optional[State], binding: str) -> bool:
    """A document BookBridge sent that has never answered with a position.

    Amazon answers "not found" for a sent document until it is first opened on the
    Kindle, however long that takes, so this has no time limit.
    """
    metadata = _metadata_of(state)
    return (metadata.get("kindle_doc") == binding and bool(metadata.get(kindle_discovery.SENT_MARKER))
            and metadata.get("kindle_offset") is None)


class KindleSyncClient(SyncClient):
    """Progress sync client for a reader's linked Send-to-Kindle documents."""

    def __init__(self, ebook_parser, database_service=None, user_id: Optional[int] = None) -> None:
        super().__init__(ebook_parser)
        self._db = database_service
        self._user_id = user_id
        self._position_wait: dict[tuple[int | None, str | None], tuple[str, float, int]] = {}
        self._position_bindings: dict[str, str] = {}
        self._position_wait_lock = threading.Lock()

    def _position_waiting(self, book: Book, binding: str | None, doc_id: str | None) -> bool:
        """Discard a stale binding and check the document's no-position retry window."""
        with self._position_wait_lock:
            previous = self._position_bindings.get(book.abs_id)
            if previous != binding:
                if previous is not None:
                    self._position_wait.pop((self._user_id, previous.split(":", 1)[1]), None)
                if doc_id is not None:
                    self._position_wait.pop((self._user_id, doc_id), None)
                if binding is None:
                    self._position_bindings.pop(book.abs_id, None)
                else:
                    self._position_bindings[book.abs_id] = binding
            miss = self._position_wait.get((self._user_id, doc_id))
            if miss and miss[0] == binding and time.monotonic() < miss[1]:
                logger.debug("Kindle: no-position backoff for user %s document %s", self._user_id, doc_id)
                return True
            return False

    def _record_no_position(self, book: Book, binding: str, doc_id: str) -> None:
        with self._position_wait_lock:
            if self._position_bindings.get(book.abs_id) != binding:
                return
            key = (self._user_id, doc_id)
            previous = self._position_wait.get(key)
            delay = min(1800, 2 * previous[2]) if previous and previous[0] == binding else 120
            self._position_wait[key] = (binding, time.monotonic() + delay, delay)

    def _clear_no_position(self, binding: str, doc_id: str) -> None:
        with self._position_wait_lock:
            key = (self._user_id, doc_id)
            miss = self._position_wait.get(key)
            if miss and miss[0] == binding:
                self._position_wait.pop(key, None)

    def _device(self) -> Optional[dict]:
        if self._db is None or self._user_id is None:
            return None
        return kindle_discovery.connected_device(self._db, self._user_id)

    def _link(self, book: Book, device: Optional[dict]) -> Optional[dict]:
        if device is None or book is None:
            return None
        return self._db.get_linked_kindle_doc(self._user_id, book.abs_id, device["device_serial"])

    def is_configured(self) -> bool:
        return self._device() is not None

    def supports_book(self, book: Book) -> bool:
        return self._link(book, self._device()) is not None

    @staticmethod
    def _delta_threshold() -> float:
        return float(os.getenv("SYNC_DELTA_KOSYNC_PERCENT", 1)) / 100.0

    def _warn(self, key: str, message: str, *args, **kwargs) -> None:
        get_persistent_condition_logger().warn(logger, f"kindle:{self._user_id}:{key}", message, *args, **kwargs)

    def _resolve(self, key: str, message: str, *args) -> None:
        get_persistent_condition_logger().resolve(logger, f"kindle:{self._user_id}:{key}", message, *args)

    def _throttled(self) -> bool:
        return time.monotonic() < _throttled_until.get(self._user_id, 0.0)

    def _amazon_error(self, e: KindleError, doc_id: str, action: str, preparing: bool = False) -> None:
        """Log a failed Kindle call once per condition; Amazon's throttling pauses this reader's calls.

        ``preparing``: the document was sent by BookBridge and never opened, so "not found"
        means it is waiting to be opened on the Kindle.
        """
        if isinstance(e, KindleRateLimited):
            _throttled_until[self._user_id] = time.monotonic() + e.retry_after
            self._warn("throttled", "📱 Amazon is throttling Kindle calls for user %s; next try in %ds",
                       self._user_id, int(e.retry_after), exc_info=True)
        elif isinstance(e, KindleDocumentNotFound) and preparing:
            self._warn(f"preparing:{doc_id}", "📱 Kindle document %s sent by BookBridge is waiting to be opened "
                       "on user %s's Kindle; open it once there to start syncing", doc_id, self._user_id,
                       level=logging.INFO)
        elif isinstance(e, KindleDocumentNotFound):
            self._warn(f"gone:{doc_id}", "📱 Kindle document %s is no longer in user %s's Kindle library",
                       doc_id, self._user_id, exc_info=True)
        elif isinstance(e, KindleAuthError):
            self._warn("auth", "📱 Kindle sign-in for user %s no longer works; reconnect the Kindle: %s",
                       self._user_id, e, exc_info=True)
        else:
            self._warn(f"{action}:{doc_id}", "📱 Kindle %s of %s failed for user %s: %s",
                       action, doc_id, self._user_id, e, exc_info=True)

    def _document(self, device: dict, doc_id: str, client: Optional[KindleClient] = None) -> Optional[tuple]:
        """The linked document's map, downloading it when it is not cached or unreadable; None when unavailable."""
        try:
            path = kindle_discovery.cached_document(self._user_id, device["device_serial"], doc_id)
            if path is not None:
                try:
                    return _map_file(path)
                except ValueError:
                    logger.warning("📱 Cached Kindle document %s is unreadable; downloading it again", doc_id,
                                   exc_info=True)
                    path.unlink(missing_ok=True)
            folder = kindle_discovery.kindle_cache_dir(self._user_id, device["device_serial"])
            folder.mkdir(parents=True, exist_ok=True)
            client = client or KindleClient(device)
            return _map_file(Path(client.download(doc_id, str(folder / f"{doc_id}-unknown.mobi"))))
        except (KindleError, ValueError, OSError) as e:
            self._warn(f"doc:{doc_id}", "📱 Kindle document %s could not be read for user %s: %s",
                       doc_id, self._user_id, e, exc_info=True)
            return None

    @staticmethod
    def _wait_longer(key: tuple, wait: int) -> None:
        """Doubles the wait before this document is read again, from the first to the longest."""
        wait = min(max(2 * wait, _CONVERSION_WAIT_FIRST), _CONVERSION_WAIT_LONGEST)
        _conversion_wait[key] = (time.monotonic() + wait, wait)

    def _seed_source(self, device: dict, doc_id: str, client: KindleClient) -> Optional[tuple]:
        """``(path, revision, document map, guid)`` of a sent, never-opened document Amazon has converted.

        None while Amazon is still converting it (its download answers "not found"; asked
        again after a growing wait), on any other failure, and when its guid cannot be
        derived: such a document waits for its first open, as before.
        """
        key = (self._user_id, doc_id)
        until, wait = _conversion_wait.get(key, (0.0, 0))
        if time.monotonic() < until:
            return None
        try:
            path = kindle_discovery.cached_document(self._user_id, device["device_serial"], doc_id)
            if path is None:
                folder = kindle_discovery.kindle_cache_dir(self._user_id, device["device_serial"])
                folder.mkdir(parents=True, exist_ok=True)
                path = Path(client.download(doc_id, str(folder / f"{doc_id}-unknown.mobi")))
            revision = _revision(path)
            document = _document_map(str(path), *revision)
            guid = mobi_guid(path.read_bytes())
        except KindleError as e:
            self._wait_longer(key, wait)
            if isinstance(e, KindleDocumentNotFound):
                self._warn(f"converting:{doc_id}", "📱 Kindle document %s sent by BookBridge is still being prepared "
                           "by Amazon for user %s; its place is set once it is ready", doc_id, self._user_id,
                           level=logging.INFO)
            else:
                self._amazon_error(e, doc_id, "download")
            return None
        except (ValueError, OSError):
            self._wait_longer(key, wait)
            self._warn(f"seed:{doc_id}", "📱 Kindle document %s sent by BookBridge is waiting to be opened on user "
                       "%s's Kindle; it cannot be given a position before that, so open it once there to start "
                       "syncing", doc_id, self._user_id, level=logging.INFO, exc_info=True)
            return None
        _conversion_wait.pop(key, None)
        self._resolve(f"converting:{doc_id}", "📱 Kindle document %s sent by BookBridge is ready for user %s",
                      doc_id, self._user_id)
        return path, revision, document, guid

    def _kindle_state(self, current: dict, prev_pct: float, follower_only: bool = False) -> ServiceState:
        return ServiceState(
            current=current,
            previous_pct=prev_pct,
            delta=abs(current["pct"] - prev_pct),
            threshold=self._delta_threshold(),
            is_configured=True,
            display=("Kindle", "{prev:.4%} -> {curr:.4%}"),
            value_formatter=lambda v: f"{v * 100:.4f}%",
            follower_only=follower_only,
        )

    def get_service_state(self, book: Book, prev_state: Optional[State], title_snip: str = "",
                          bulk_context: dict = None) -> Optional[ServiceState]:
        device = self._device()
        link = self._link(book, device)
        if link is None:
            self._position_waiting(book, None, None)
            return None
        if self._throttled():
            return None
        doc_id = link["doc_id"]
        binding = f"{device['device_serial']}:{doc_id}"
        stored = prev_state if prev_state is not None else self._db.get_state(book.abs_id, "kindle", user_id=self._user_id)
        if self._position_waiting(book, binding, doc_id):
            return None
        try:
            client = KindleClient(device)
            position = client.get_position(doc_id)
        except KindleError as e:
            if isinstance(e, KindleDocumentNotFound):
                self._clear_no_position(binding, doc_id)
            unopened = _sent_unopened(stored, binding)
            if not (unopened and isinstance(e, KindleDocumentNotFound)):
                self._amazon_error(e, doc_id, "read", preparing=unopened)
                return None
            # Sent and never opened: once Amazon has converted it, a placeholder that is filled
            # from the reader's place in the other apps before the first open.
            if self._seed_source(device, doc_id, client) is None or self._link(book, self._device()) != link:
                return None
            current = {"pct": 0.0, "kindle_doc": binding, kindle_discovery.SENT_MARKER: True}
            seed = _metadata_of(stored).get(SEED_KEY)
            if seed is not None:
                current[SEED_KEY] = seed
            return self._kindle_state(current, 0.0, follower_only=True)
        self._resolve("auth", "📱 Kindle sign-in for user %s works again", self._user_id)
        offset = (position or {}).get("most_recent")
        if offset is None:
            metadata = _metadata_of(stored)
            if metadata.get("kindle_doc") != binding or metadata.get("kindle_offset") is None:
                self._record_no_position(book, binding, doc_id)
            self._warn(f"unopened:{doc_id}", "📱 '%s' has no Kindle position yet; open document %s once on the Kindle",
                       book.abs_id, doc_id, level=logging.INFO)
            return None
        self._clear_no_position(binding, doc_id)
        document = self._document(device, doc_id, client)
        if document is None:
            return None
        pct = _pct_at(document, offset)
        if pct is None:
            self._warn(f"range:{doc_id}", "📱 Kindle position %s is outside document %s (%d bytes); progress left alone",
                       offset, doc_id, len(document[0]))
            return None
        for key in ("gone", "preparing", "read", "unopened", "range", "doc", "seed", "download", "converting"):
            self._resolve(f"{key}:{doc_id}", "📱 Kindle document %s readable again for user %s", doc_id, self._user_id)
        if self._link(book, self._device()) != link:
            logger.info("📱 '%s' Kindle reading dropped: the Kindle link changed during the read", book.abs_id)
            return None
        current = {"pct": pct, "kindle_offset": offset, "kindle_doc": binding,
                   "_position_marker": f"{binding}:{offset}"}
        metadata = _metadata_of(stored)
        if metadata.get("kindle_doc") == binding and metadata.get(SEED_KEY) is not None:
            seed, stale, last = metadata[SEED_KEY], metadata.get(STALE_KEY), metadata.get("kindle_offset")
            ref = seed if last is None else last
            guard = {SEED_KEY: seed} if stale is None else {SEED_KEY: seed, STALE_KEY: stale}
            if offset == ref:
                current.update(guard)
                if last is None:
                    # A seed accepted unconfirmed has landed: the place BookBridge gave it, not movement.
                    self._db.save_state(State(abs_id=book.abs_id, client_name="kindle", last_updated=time.time(),
                                              percentage=pct, user_id=self._user_id, **state_metadata_kwargs(current)))
                    logger.info("📱 '%s' Kindle document %s shows the %.2f%% BookBridge placed before its first open",
                                book.abs_id, doc_id, pct * 100)
                    return self._kindle_state(current, pct)
            elif stale is not None and (
                offset == stale
                or (_pct_at(document, stale) is not None
                    and abs(pct - _pct_at(document, stale)) <= self._delta_threshold())
            ):
                # The Kindle still reports the first open that ignored BookBridge's place: not reader movement.
                current.update(guard)
                return self._kindle_state(current, pct, follower_only=True)
            else:
                ref_pct = _pct_at(document, ref)
                if ref_pct is not None and stale is None and pct < ref_pct - self._delta_threshold():
                    # The first reading after a seed is behind it: the Kindle opened the book without taking
                    # its place. That is not the reader moving back: fill it again, like any first open.
                    current.update(guard)
                    current[STALE_KEY] = offset
                    current[kindle_discovery.SENT_MARKER] = True
                    self._db.save_state(State(abs_id=book.abs_id, client_name="kindle", last_updated=time.time(),
                                              percentage=pct, user_id=self._user_id, **state_metadata_kwargs(current)))
                    logger.info("📱 '%s' Kindle document %s opened at %.2f%%, behind the %.2f%% BookBridge placed; "
                                "it takes the reader's place from the other apps", book.abs_id, doc_id, pct * 100,
                                ref_pct * 100)
                    return self._kindle_state(current, pct, follower_only=True)
                if last is None:
                    # An unconfirmed seed landed and the reader already read on from it.
                    return self._kindle_state(current, ref_pct if ref_pct is not None else pct)
        if metadata.get("kindle_doc") == binding and metadata.get(kindle_discovery.SENT_MARKER) \
                and metadata.get("kindle_offset") in (None, offset):
            # A document BookBridge sent, still where it opened: a placeholder that never leads.
            # It is filled from the reader's furthest position (follower fill); reading on the
            # Kindle moves it off this offset and makes it an ordinary position.
            current[kindle_discovery.SENT_MARKER] = True
            if metadata.get("kindle_offset") is None:
                self._db.save_state(State(abs_id=book.abs_id, client_name="kindle", last_updated=time.time(),
                                          percentage=pct, user_id=self._user_id, **state_metadata_kwargs(current)))
                logger.info("📱 '%s' Kindle document %s sent by BookBridge was opened at %.2f%%; "
                            "it takes the reader's place from the other apps", book.abs_id, doc_id, pct * 100)
            return ServiceState(
                current=current,
                previous_pct=pct,
                delta=0.0,
                threshold=self._delta_threshold(),
                is_configured=True,
                display=("Kindle", "{prev:.4%} -> {curr:.4%}"),
                value_formatter=lambda v: f"{v * 100:.4f}%",
                follower_only=True,
            )
        if metadata.get("kindle_doc") != binding:
            # A newly linked (or relinked) document: where it stands is its starting point, not movement.
            self._db.save_state(State(abs_id=book.abs_id, client_name="kindle", last_updated=time.time(),
                                      percentage=pct, user_id=self._user_id, **state_metadata_kwargs(current)))
            logger.info("📱 '%s' Kindle document %s starts at %.2f%%; recorded as its starting point",
                        book.abs_id, doc_id, pct * 100)
            prev_pct = pct
        else:
            prev_pct = stored.percentage if stored.percentage is not None else 0.0
        return ServiceState(
            current=current,
            previous_pct=prev_pct,
            delta=abs(pct - prev_pct),
            threshold=self._delta_threshold(),
            is_configured=True,
            display=("Kindle", "{prev:.4%} -> {curr:.4%}"),
            value_formatter=lambda v: f"{v * 100:.4f}%",
        )

    def get_text_from_current_state(self, book: Book, state: ServiceState) -> Optional[str]:
        offset = state.current.get("kindle_offset")
        device = self._device()
        link = self._link(book, device)
        if offset is None or link is None or state.current.get("kindle_doc") != f"{device['device_serial']}:{link['doc_id']}":
            return None
        document = self._document(device, link["doc_id"])
        if document is None or _pct_at(document, offset) is None:
            return None
        _markup, text, offsets = document
        start = char_index_at(offsets, offset)
        if start >= len(text):
            start = max(0, len(text) - TEXT_WINDOW)
        return text[start:start + TEXT_WINDOW]

    def update_progress(self, book: Book, request: UpdateProgressRequest) -> SyncResult:
        device = self._device()
        link = self._link(book, device)
        if link is None:
            self._position_waiting(book, None, None)
            return SyncResult(None, False)
        if self._throttled():
            return SyncResult(None, False)
        doc_id = link["doc_id"]
        binding = f"{device['device_serial']}:{doc_id}"
        source = None
        ignored_here = False
        stored = self._db.get_state(book.abs_id, "kindle", user_id=self._user_id)
        stored_metadata = _metadata_of(stored)
        if self._position_waiting(book, binding, doc_id):
            if _sent_unopened(stored, binding):
                return SyncResult(None, True, skipped=True)
            return SyncResult(None, False)
        guard = {}
        if stored_metadata.get("kindle_doc") == binding and stored_metadata.get(SEED_KEY) is not None:
            guard[SEED_KEY] = stored_metadata[SEED_KEY]
            if stored_metadata.get(STALE_KEY) is not None:
                guard[STALE_KEY] = stored_metadata[STALE_KEY]
        try:
            client = KindleClient(device)
            # Fresh guid (Amazon may replace it) and the current position, before any download: a
            # document Amazon is still preparing or never opened has nothing to download or write.
            current = client.get_position(doc_id) or {}
        except KindleError as e:
            stored = self._db.get_state(book.abs_id, "kindle", user_id=self._user_id)
            if isinstance(e, KindleDocumentNotFound):
                self._clear_no_position(binding, doc_id)
            preparing = _sent_unopened(stored, binding)
            if not (preparing and isinstance(e, KindleDocumentNotFound) and request.fill_if_absent):
                self._amazon_error(e, doc_id, "write", preparing=preparing)
                if preparing and isinstance(e, KindleDocumentNotFound):
                    return SyncResult(None, True, skipped=True)
                return SyncResult(None, False)
            # Sent and never opened: seed it with the guid derived from Amazon's converted file.
            source = self._seed_source(device, doc_id, client)
            if source is None:
                return SyncResult(None, True, skipped=True)
            current = {"guid": source[3]}
        if current.get("most_recent") is not None:
            self._clear_no_position(binding, doc_id)
        if source is not None:
            document = source[2]
        elif not current.get("guid"):
            if (current.get("most_recent") is None
                    and (stored_metadata.get("kindle_doc") != binding or stored_metadata.get("kindle_offset") is None)):
                self._record_no_position(book, binding, doc_id)
            self._warn(f"unopened:{doc_id}", "📱 '%s' has no Kindle position yet; open document %s once on the Kindle",
                       book.abs_id, doc_id, level=logging.INFO)
            stored = self._db.get_state(book.abs_id, "kindle", user_id=self._user_id)
            if _sent_unopened(stored, binding):
                return SyncResult(None, True, skipped=True)
            return SyncResult(None, False)
        else:
            if request.fill_if_absent:
                # Fill only the placeholder that is still where it opened; the reader may have just moved.
                metadata = _metadata_of(self._db.get_state(book.abs_id, "kindle", user_id=self._user_id))
                opened_here = (metadata.get(kindle_discovery.SENT_MARKER) and metadata.get("kindle_offset") is not None
                               and metadata.get("kindle_offset") == current.get("most_recent"))
                # Still reporting the first open that ignored BookBridge's place: it keeps getting the reader's place.
                ignored_here = (metadata.get(SEED_KEY) is not None and metadata.get(STALE_KEY) is not None
                                and metadata.get(STALE_KEY) == current.get("most_recent"))
                if not (metadata.get("kindle_doc") == binding and (opened_here or ignored_here)):
                    logger.info("📱 '%s' Kindle document %s moved since it was opened; not filled from the other apps",
                                book.abs_id, doc_id)
                    return SyncResult(None, True, skipped=True)
            document = self._document(device, doc_id, client)
        if document is None or not document[1]:
            return SyncResult(None, False)
        markup, text, offsets = document
        hint = request.locator_result.percentage if request.locator_result else None
        hint = None if hint is None else max(0.0, min(1.0, float(hint)))
        if (request.txt or "").strip():
            index = locate_text(text, request.txt, hint, getattr(self.ebook_parser, "fuzzy_threshold", 80))
            if index is None:
                seen = _pct_at(document, current.get("most_recent"))
                self._warn(f"notfound:{doc_id}", "📱 '%s' passage not found in Kindle document %s; the Kindle was left where it is",
                           book.abs_id, doc_id, level=logging.INFO)
                if seen is None:
                    return SyncResult(None, False)
                return SyncResult(seen, True, {"pct": seen, "kindle_offset": current["most_recent"], "kindle_doc": binding,
                                                **guard}, skipped=True)
            self._resolve(f"notfound:{doc_id}", "📱 Kindle document %s passages found again", doc_id)
        elif hint is not None:
            # No text (a reset, or an audio-only position): place by percentage.
            index = min(int(hint * len(text)), len(text) - 1)
            logger.info("📱 '%s' Kindle position in document %s placed by percentage (%.2f%%)",
                        book.abs_id, doc_id, hint * 100)
        else:
            return SyncResult(None, False)
        target = block_start(markup, offsets[index])
        pct = char_index_at(offsets, target) / len(text)
        before = current.get("most_recent")
        seen = _pct_at(document, before)
        if index - char_index_at(offsets, target) > max(_SNAP_LIMIT_CHARS, self._delta_threshold() * len(text)):
            # One block holds much of the book (a wrapper <div> with <br>s): its start is not this passage.
            logger.info("📱 '%s' passage in Kindle document %s is inside a block too long to place; "
                        "the Kindle was left where it is", book.abs_id, doc_id)
            if seen is None or request.fill_if_absent:
                return SyncResult(None, True, skipped=True)
            return SyncResult(seen, True, {"pct": seen, "kindle_offset": before, "kindle_doc": binding, **guard},
                                  skipped=True)
        if ignored_here and target == stored_metadata.get("kindle_offset"):
            # The Kindle ignored this very place already; only a new place is worth writing again.
            logger.debug("📱 '%s' Kindle document %s still ignores the place BookBridge wrote; not written again",
                         book.abs_id, doc_id)
            return SyncResult(None, True, skipped=True)
        if seen is not None and 0 <= char_index_at(offsets, before) - char_index_at(offsets, target) <= _ALREADY_THERE_CHARS:
            logger.debug("📱 '%s' Kindle already at the target passage in %s; not written again", book.abs_id, doc_id)
            return SyncResult(seen, True, {"pct": seen, "kindle_offset": before, "kindle_doc": binding, **guard},
                                  skipped=True)
        if source is not None and not self._still_unopened(book, client, doc_id, binding, source):
            return SyncResult(None, True, skipped=True)
        if self._link(book, self._device()) != link:
            logger.info("📱 '%s' Kindle write dropped: the Kindle link changed during the sync", book.abs_id)
            return SyncResult(None, False)
        if source is not None:
            guard = {SEED_KEY: target}
            # Recorded before the write: one that lands unconfirmed is still known as BookBridge's seed.
            self._db.save_state(State(abs_id=book.abs_id, client_name="kindle", last_updated=time.time(),
                                      percentage=0.0, user_id=self._user_id, **state_metadata_kwargs(
                                          {"kindle_doc": binding, kindle_discovery.SENT_MARKER: True,
                                           SEED_KEY: target})))
        try:
            confirmed = client.set_position(doc_id, current["guid"], target)
        except KindleError as e:
            self._amazon_error(e, doc_id, "write")
            return SyncResult(None, False)
        self._resolve(f"write:{doc_id}", "📱 Kindle writes to %s work again", doc_id)
        # Accepted, confirmed or not: a write that lands late must not look like Kindle movement.
        from src.services.write_tracker import record_write
        marker = f"{binding}:{target}"
        record_write("Kindle", book.abs_id, pct, user_id=self._user_id, marker=marker)
        if before is not None and target < before:
            logger.info("📱 '%s' Kindle moved back to %.2f%%; the Kindle does not prompt for a backward move",
                        book.abs_id, pct * 100)
        if not confirmed:
            # Not saved as the Kindle's position: until it shows up, the Kindle still reads as before.
            logger.info("📱 '%s' Kindle write to %s was accepted but not yet visible; retried next cycle",
                        book.abs_id, doc_id)
            return SyncResult(None, False)
        if source is not None:
            logger.info("📱 '%s' Kindle document %s placed at %.2f%% before its first open; "
                        "the Kindle offers that place when the book is opened", book.abs_id, doc_id, pct * 100)
        return SyncResult(pct, True, {"pct": pct, "kindle_offset": target, "kindle_doc": binding,
                                      "_position_marker": marker, **guard})

    def _still_unopened(self, book: Book, client: KindleClient, doc_id: str, binding: str, source: tuple) -> bool:
        """Right before a seed: still sent and never opened, and the file the seed came from is unchanged."""
        try:
            unchanged = _revision(source[0]) == source[1]
        except OSError:
            unchanged = False
        if not unchanged:
            logger.info("📱 '%s' Kindle document %s changed on disk while its first position was prepared; "
                        "tried again later", book.abs_id, doc_id)
            return False
        try:
            client.get_position(doc_id)
        except KindleDocumentNotFound:
            pass
        except KindleError as e:
            self._amazon_error(e, doc_id, "write")
            return False
        else:
            logger.info("📱 '%s' Kindle document %s was opened while its first position was prepared; "
                        "not written", book.abs_id, doc_id)
            return False
        if not _sent_unopened(self._db.get_state(book.abs_id, "kindle", user_id=self._user_id), binding):
            logger.info("📱 '%s' Kindle document %s was read while its first position was prepared; "
                        "not written", book.abs_id, doc_id)
            return False
        return True
