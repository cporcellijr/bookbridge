"""Word map export for device clients.

A reader app that plays the audiobook and shows the ebook needs to know, for any
moment of audio, which word in the EPUB is being spoken. BookBridge already has
that answer: the stored alignment map pairs audio timestamps with character
offsets in ``EbookParser.extract_text_and_map``'s plain text. That character
space is internal to BookBridge, though, so this module translates each map
point into an EPUB CFI that points *inside* a text node (``.../1:15``), the
form Grimmory's web reader and foliate-js resolve.

The existing ``EbookParser._generate_cfi`` is not reused because it always
returns the start of the containing element (``:0``), which is fine for
reading positions but places every word of a paragraph on the paragraph's
first word. The offset-to-node step reuses :mod:`src.utils.ebook_dom_map`, the
same provenance the read-along EPUB builder relies on, so both features agree
on where a character offset lives in the XHTML.
"""
import hashlib
import json
import logging
import re
import threading
from bisect import bisect_right
from collections import OrderedDict
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Dict, List, Optional, Tuple

from bs4 import BeautifulSoup, CData, NavigableString, Tag

from src.services.readalong_segments import split_sentences
from src.utils.ebook_dom_map import block_break_offsets, build_dom_anchor_map, content_string_nodes

if TYPE_CHECKING:
    from src.db.database_service import DatabaseService
    from src.db.models import Book
    from src.services.alignment_service import AlignmentService
    from src.utils.ebook_utils import EbookParser

logger = logging.getLogger(__name__)

WORD_MAP_FORMAT_VERSION = 1

# What a point's third field holds. "cfi" is the default; "xpath" is for readers
# built on crengine (KOReader), which address text by XPath and cannot resolve a CFI.
WORD_MAP_LOCATORS = ("cfi", "xpath")
WORD_MAP_BUILD_RETRY_SECONDS = 5

_TEXT_TYPES = (NavigableString, CData)


def _element_steps(element: Tag) -> Optional[List[int]]:
    """CFI element steps from the document's root element down to ``element``.

    Each step is ``2 * (position among element siblings, 1-based)``, per the
    EPUB CFI spec. Returns None when ``element`` is not inside an ``<html>``
    root, since a CFI path has nothing to start from.
    """
    chain = []
    current = element
    while isinstance(current, Tag) and current.name != "[document]":
        if current.name == "html":
            break
        chain.append(current)
        current = current.parent
    if not isinstance(current, Tag) or current.name != "html":
        return None

    steps = []
    for node in reversed(chain):
        position = 1
        sibling = node.previous_sibling
        while sibling is not None:
            if isinstance(sibling, Tag):
                position += 1
            sibling = sibling.previous_sibling
        steps.append(position * 2)
    return steps


def _utf16_len(text: str) -> int:
    """Length in UTF-16 code units, the unit browser DOM text offsets count in."""
    return len(text.encode("utf-16-le")) // 2


def _text_chunk_base(node: NavigableString) -> Optional[Tuple[str, int]]:
    """``(path, chunk_offset)``: the CFI path to the text chunk holding ``node``,
    and where ``node`` starts inside that chunk, in UTF-16 units.

    A chunk is all the text between two element siblings, so when a parser
    splits it into several string nodes the earlier ones' lengths count.
    Comments are not text in a browser DOM and are skipped.
    """
    parent = node.parent
    if not isinstance(parent, Tag):
        return None
    steps = _element_steps(parent)
    if steps is None:
        return None

    elements_before = 0
    chunk_offset = 0
    counting_chunk = True
    sibling = node.previous_sibling
    while sibling is not None:
        if isinstance(sibling, Tag):
            elements_before += 1
            counting_chunk = False
        elif counting_chunk and type(sibling) in _TEXT_TYPES:
            chunk_offset += _utf16_len(str(sibling))
        sibling = sibling.previous_sibling

    path = "".join(f"/{step}" for step in steps)
    return f"{path}/{2 * elements_before + 1}", chunk_offset


def text_node_cfi_path(node: NavigableString, offset: int) -> Optional[str]:
    """The in-document part of a CFI for ``offset`` characters into ``node``.

    Returns e.g. ``"/4/2/6/1:15"``: element steps to the text's parent, then the
    odd step for the text chunk that holds ``node``, then the offset within that
    chunk. Offsets count UTF-16 units, as browser DOM offsets do, so a character
    outside the Basic Multilingual Plane (most emoji) counts as two.
    """
    base = _text_chunk_base(node)
    if base is None:
        return None
    path, chunk_offset = base
    return f"{path}:{chunk_offset + _utf16_len(str(node)[:max(0, int(offset))])}"


class _ItemIndex:
    """Run lookup for one spine item, built once per export."""

    def __init__(self, item, nodes: List[NavigableString]):
        self.item = item
        self.nodes = nodes
        self.run_starts = [run.start for run in item.runs]


def _locate(items: List[_ItemIndex], item_starts: List[int], offset: int) -> Optional[Tuple[_ItemIndex, int, int]]:
    """Like ``ebook_dom_map.locate_offset``, with precomputed indexes and gap snapping.

    An offset that lands on the space BookBridge inserts between two runs (or
    two spine items) has no XHTML position. Map anchors sit on word starts, so
    such an offset is moved forward to the start of the next run in the same
    spine item; past the item's last run it is dropped.
    """
    i = bisect_right(item_starts, offset) - 1
    if i < 0:
        return None
    index = items[i]
    item = index.item
    if offset >= item.end or not item.runs:
        return None
    j = bisect_right(index.run_starts, offset) - 1
    if j < 0:
        j, offset = 0, item.runs[0].start
    run = item.runs[j]
    if offset >= run.end:
        if j + 1 >= len(item.runs):
            return None
        run = item.runs[j + 1]
        offset = run.start
    return index, run.node_index, run.node_offset_start + (offset - run.start)


def _file_sha256(path: Path) -> Optional[str]:
    try:
        digest = hashlib.sha256()
        with open(path, "rb") as handle:
            for block in iter(lambda: handle.read(1 << 20), b""):
                digest.update(block)
        return digest.hexdigest()
    except OSError:
        return None


_XPATH_POSITION_RE = re.compile(r"^(?P<block>.*?)(?:/text\(\)(?:\[(?P<node>\d+)\])?)?\.(?P<offset>\d+)$")


def _xpath_position(xpath: str) -> Tuple[str, int, int]:
    """``(element path, text node, character offset)`` of a KOReader XPath.

    ``.../p[3]/text().0`` and ``.../p[3].0`` are both ``(".../p[3]", 1, 0)``: the
    start of that block. ``.../p[3]/text()[2].4`` is ``(".../p[3]", 2, 4)``: the
    text after the block's first child element, which comes later on the page
    whatever its offset. A path into an inline child (``.../p[3]/em/text().0``)
    keeps the child in the element path, so it is not mistaken for the block start.
    """
    match = _XPATH_POSITION_RE.match(xpath)
    if not match:
        return xpath, 1, -1
    return match.group("block"), int(match.group("node") or 1), int(match.group("offset"))


def build_xpath_word_map(parser: "EbookParser", epub_filename: str, map_points: List[Dict]) -> Dict:
    """Like :func:`build_word_map`, with KOReader XPaths in place of CFI paths.

    Each point is ``[ts, chapter, xpath]`` where ``xpath`` is the word-level
    position the KoSync writer produces (``/body/DocFragment[n]/body/.../text().off``),
    so a KOReader plugin can use it directly. The XPaths come from
    ``EbookParser.get_ko_xpaths``; nothing about how they are
    formed is repeated here.
    """
    book_path = parser.resolve_book_path(epub_filename)
    full_text, spine_map = parser.extract_text_and_map(book_path)
    starts = [entry["start"] for entry in spine_map]

    chapters: List[Dict] = []
    chapter_number: Dict[int, int] = {}
    points: List[list] = []
    skipped = 0
    previous: Optional[Tuple[int, str]] = None
    last_in_block: Optional[Tuple[Tuple[int, str], str]] = None

    ordered = []
    for point in sorted(map_points, key=lambda p: float(p.get("ts", 0.0))):
        char = point.get("global_char", point.get("char"))
        if char is None or not spine_map or not 0 <= int(char) < len(full_text):
            skipped += 1
            continue
        ordered.append((point, int(char)))
    xpaths = parser.get_ko_xpaths(epub_filename, [char for _point, char in ordered],
                                  word_level=True, inline_words=True)
    for (point, char), xpath in zip(ordered, xpaths):
        entry = spine_map[max(0, bisect_right(starts, char) - 1)]
        if not xpath:
            skipped += 1
            continue
        spine_index = entry["spine_index"]
        # A word that could only be placed at the start of its block (ruby text,
        # say) while an earlier word was placed further into the same block
        # would send a follower back up the page. Leave it out.
        block, text_node, offset = _xpath_position(xpath)
        if last_in_block is not None and last_in_block[0] == (spine_index, block) \
                and text_node == 1 and offset == 0 \
                and last_in_block[1] != xpath:
            skipped += 1
            continue
        last_in_block = ((spine_index, block), xpath)
        if spine_index not in chapter_number:
            chapter_number[spine_index] = len(chapters)
            chapters.append({
                "href": entry.get("href"),
                "spine_index": spine_index,
                "spine_step": spine_index * 2,
            })
        number = chapter_number[spine_index]
        if previous == (number, xpath):
            continue
        previous = (number, xpath)
        points.append([round(float(point.get("ts", 0.0)), 3), number, xpath])

    return {"chapters": chapters, "points": points, "skipped": skipped}


def build_word_map(parser: "EbookParser", epub_filename: str, map_points: List[Dict]) -> Dict:
    """Translate alignment ``map_points`` into chapters and in-text CFI paths.

    Returns ``{"chapters": [...], "points": [[ts, chapter, path], ...]}`` with
    points in audio order. ``chapter`` indexes ``chapters``; the full CFI is
    ``epubcfi(/6/{spine_step}!{path})`` using that chapter's ``spine_step``.
    Points that can't be placed in the XHTML (a separator gap at the end of a
    chapter, or a chapter without an ``<html>`` root) are left out and counted
    in ``skipped``.
    """
    dom_map = build_dom_anchor_map(parser, epub_filename)
    _combined, spine_map = parser.extract_text_and_map(epub_filename)
    content_by_index = {entry["spine_index"]: entry["content"] for entry in spine_map}

    items: List[_ItemIndex] = []
    for item in dom_map:
        soup = BeautifulSoup(content_by_index[item.spine_index], "html.parser")
        items.append(_ItemIndex(item, content_string_nodes(soup)))
    item_starts = [index.item.start for index in items]

    chapters: List[Dict] = []
    chapter_number: Dict[int, int] = {}
    points: List[list] = []
    skipped = 0
    previous: Optional[Tuple[int, str]] = None
    # Points in one text node share its chunk path, and finding that path walks
    # the node's earlier siblings: per point, that is quadratic in a long file.
    # Values are (chunk_path, chunk_offset, text when it has non-BMP characters).
    node_bases: Dict[Tuple[int, int], Optional[Tuple[str, int, Optional[str]]]] = {}

    ordered = sorted(map_points, key=lambda p: float(p.get("ts", 0.0)))
    for point in ordered:
        char = point.get("global_char", point.get("char"))
        if char is None:
            skipped += 1
            continue
        located = _locate(items, item_starts, int(char))
        if located is None:
            skipped += 1
            continue
        index, node_index, node_offset = located
        if node_index >= len(index.nodes):
            skipped += 1
            continue
        spine_index = index.item.spine_index
        key = (spine_index, node_index)
        if key not in node_bases:
            text = str(index.nodes[node_index])
            base = _text_chunk_base(index.nodes[node_index])
            astral = text if _utf16_len(text) != len(text) else None
            node_bases[key] = (base[0], base[1], astral) if base else None
        base = node_bases[key]
        if base is None:
            skipped += 1
            continue
        chunk_path, chunk_offset, astral = base
        units = _utf16_len(astral[:node_offset]) if astral else node_offset
        path = f"{chunk_path}:{chunk_offset + units}"
        if spine_index not in chapter_number:
            chapter_number[spine_index] = len(chapters)
            chapters.append({
                "href": index.item.href,
                "spine_index": spine_index,
                "spine_step": spine_index * 2,
            })
        number = chapter_number[spine_index]
        # Interpolated maps can repeat a position; one point per spot is enough.
        if previous == (number, path):
            continue
        previous = (number, path)
        points.append([round(float(point.get("ts", 0.0)), 3), number, path])

    return {"chapters": chapters, "points": points, "skipped": skipped}


# ---------------------------------------------------------------------------- sentences
#
# A reader that follows the narration on e-ink marks a sentence at a time, not a
# word, and only needs the next few minutes. So sentence starts are found for the
# whole book (cheap: one pass over the text) and their XPaths worked out only
# for the stretch that is asked for.

SENTENCE_WINDOW_MAX_SECONDS = 900.0


class SentenceIndex:
    """Where each sentence of a book starts: in the text and in the audio.

    The sentences are the read-along's: ``readalong_segments.split_sentences`` over
    each chapter with its block breaks, so a mark on a device covers the same words
    as a read-along clip or an audio bookmark. Times come from
    ``AlignmentService.get_time_for_char``, which knows about maps whose narration
    is out of reading order.
    """

    def __init__(self, parser: "EbookParser", epub_filename: str,
                 time_for_char: Callable[[int], Optional[float]]) -> None:
        self.epub_filename = epub_filename
        self.book_path = parser.resolve_book_path(epub_filename)
        self.full_text, self.spine_map = parser.extract_text_and_map(self.book_path)
        self.sha256 = _file_sha256(Path(self.book_path)) if self.book_path else None

        chars: List[int] = []
        for entry in self.spine_map or []:
            item_text = self.full_text[entry["start"]:entry["end"]]
            if not item_text:
                continue
            breaks = block_break_offsets(entry["content"], item_text)
            chars.extend(entry["start"] + start for start, _end in split_sentences(item_text, breaks))
        # (seconds, sentence start), in the order they are narrated
        timed = [(time_for_char(char), char) for char in chars]
        self._narrated: List[Tuple[float, int]] = sorted((float(ts), char) for ts, char in timed if ts is not None)
        self._times: List[float] = [ts for ts, _char in self._narrated]
        self._xpaths: Dict[int, Optional[str]] = {}
        self._lock = threading.Lock()

    def __len__(self) -> int:
        return len(self._narrated)

    def window(self, parser: "EbookParser", start: float, end: float) -> List[list]:
        """``[seconds, xpath]`` for each sentence narrated between ``start`` and ``end``,
        from the one being narrated at ``start`` to the first one after ``end``."""
        lo = max(0, bisect_right(self._times, start) - 1)
        hi = min(len(self._times), bisect_right(self._times, end) + 1)
        points: List[list] = []
        previous: Optional[Tuple[str, int, int]] = None
        with self._lock:
            missing = [char for _ts, char in self._narrated[lo:hi] if char not in self._xpaths]
            if missing:
                found = parser.get_ko_xpaths(self.epub_filename, missing, word_level=True, inline_words=True)
                self._xpaths.update(zip(missing, found))
            for ts, char in self._narrated[lo:hi]:
                xpath = self._xpaths.get(char)
                if not xpath:
                    continue
                # A sentence that can only be placed at the start of its block, after one
                # placed further into the same block, would send the reader back up the
                # page. Text after an inline child (text()[2]) is further on, whatever its offset.
                block, text_node, offset = _xpath_position(xpath)
                if previous is not None and previous[0] == block and (text_node, offset) < previous[1:]:
                    continue
                previous = (block, text_node, offset)
                points.append([round(ts, 3), xpath])
        return points


class WordMapService:
    """Builds and caches device word maps, one per book and map version."""

    def __init__(
        self,
        database_service: "DatabaseService",
        alignment_service: "AlignmentService",
        ebook_parser: "EbookParser",
        cache_size: int = 4,
    ) -> None:
        self.database_service = database_service
        self.alignment_service = alignment_service
        self.ebook_parser = ebook_parser
        self._cache: "OrderedDict[tuple, Dict]" = OrderedDict()
        self._cache_size = cache_size
        self._lock = threading.Lock()
        # One build at a time per key; different books build concurrently.
        self._build_locks: Dict[tuple, threading.Lock] = {}
        # Background builds under way, and the answer of ones that did not produce a map.
        self._building: set = set()
        self._failed: "OrderedDict[tuple, Tuple[int, Dict]]" = OrderedDict()
        self._sentences: "OrderedDict[tuple, SentenceIndex]" = OrderedDict()

    def status(self, book: "Book") -> Dict:
        """Where matching stands for ``book`` when no map is stored yet."""
        job = self.database_service.get_latest_job(book.abs_id)
        result = {"status": "not_ready", "book_status": getattr(book, "status", None)}
        if job is not None:
            result["progress"] = round(float(job.progress or 0.0), 3)
            if getattr(job, "stage", None):
                result["stage"] = job.stage
            if getattr(job, "last_error", None):
                result["last_error"] = job.last_error
        return result

    def get_word_map(self, book: "Book", epub_filename: Optional[str], locator: str = "cfi",
                     background: bool = False) -> Tuple[int, Dict]:
        """Return ``(http_status, body)`` for a device's word-map request.

        ``locator`` picks what each point carries: "cfi" (default) or "xpath".
        ``background``: when the map is not in memory, build it on a worker thread
        and answer ``202 building`` now, instead of holding the request open. The
        XPath map of a long book takes about a minute, longer than a reverse proxy
        usually waits.
        """
        if locator not in WORD_MAP_LOCATORS:
            return 400, {"status": "bad_locator", "error": "locator must be one of: " + ", ".join(WORD_MAP_LOCATORS)}
        if getattr(book, "sync_mode", None) == "ebook_only":
            return 409, {"status": "no_audio", "error": "This book has no audiobook in BookBridge"}
        row = self.database_service.get_alignment_meta(book.abs_id)
        if row is None:
            return 202, self.status(book)
        if not epub_filename:
            return 409, {"status": "no_ebook", "error": "This book has no ebook file in BookBridge"}

        map_version = row["last_updated"].isoformat() if row["last_updated"] else None
        key = (book.abs_id, map_version, epub_filename, locator)
        with self._lock:
            cached = self._cache.get(key)
            if cached is not None:
                self._cache.move_to_end(key)
                return 200, cached
            if background:
                if key in self._failed:
                    return self._failed[key]
                if key not in self._building:
                    self._building.add(key)
                    threading.Thread(
                        target=self._build_in_background, args=(key, book, epub_filename),
                        name="word-map-build", daemon=True,
                    ).start()
                return 202, {"status": "building", "retry_after": WORD_MAP_BUILD_RETRY_SECONDS}
            build_lock = self._build_locks.setdefault(key, threading.Lock())
        try:
            with build_lock:
                with self._lock:
                    cached = self._cache.get(key)
                if cached is not None:
                    return 200, cached
                status, body = self._build(book, epub_filename, row, map_version, locator)
                if status == 200:
                    with self._lock:
                        self._cache[key] = body
                        while len(self._cache) > self._cache_size:
                            self._cache.popitem(last=False)
                return status, body
        finally:
            with self._lock:
                if self._build_locks.get(key) is build_lock:
                    del self._build_locks[key]

    def _build_in_background(self, key: tuple, book: "Book", epub_filename: str) -> None:
        """Worker for ``get_word_map(background=True)``: build, then keep the result."""
        try:
            status, body = self.get_word_map(book, epub_filename, locator=key[3])
            if status != 200:
                with self._lock:
                    self._failed[key] = (status, body)
                    while len(self._failed) > 16:
                        self._failed.popitem(last=False)
        except Exception:
            logger.exception("Word map build failed for '%s'", key[0])
        finally:
            with self._lock:
                self._building.discard(key)

    def _build(self, book: "Book", epub_filename: str, row: Dict, map_version: Optional[str],
               locator: str = "cfi") -> Tuple[int, Dict]:
        """Build one word-map response body; slow (EPUB parse, DOM walk, SHA-256)."""
        map_points = self.alignment_service._get_alignment(book.abs_id) or []
        unsupported = {"status": "unsupported", "error": "This book's text could not be mapped to its EPUB"}
        try:
            if locator == "xpath":
                exported = build_xpath_word_map(self.ebook_parser, epub_filename, map_points)
            else:
                exported = build_word_map(self.ebook_parser, epub_filename, map_points)
            book_path = self.ebook_parser.resolve_book_path(epub_filename)
        except (ValueError, OSError) as e:
            # The EPUB is missing, or build_dom_anchor_map refused to guess
            # because its replay of the text extraction disagreed.
            logger.warning("Word map export failed for '%s': %s", book.abs_id, e, exc_info=True)
            return 409, unsupported
        if not exported["points"]:
            # extract_text_and_map answers an unreadable EPUB with empty text.
            logger.warning("Word map export placed no words for '%s'", book.abs_id)
            return 409, unsupported

        # A Grimmory-audio book often has no duration on record (0 or None).
        # The last matched word is then the best lower bound available.
        duration = getattr(book, "audio_duration", None) or getattr(book, "duration", None)
        if not duration and exported["points"]:
            duration = exported["points"][-1][0]
        duration = duration or None
        body = {
            "format": WORD_MAP_FORMAT_VERSION,
            "abs_id": book.abs_id,
            "status": "ready",
            "map_version": map_version,
            "align_method": row["align_method"],
            "quality_score": row["quality_score"],
            "duration": duration,
            "epub": {
                "filename": Path(str(epub_filename)).name,
                "sha256": _file_sha256(Path(book_path)) if book_path else None,
            },
            **exported,
        }
        if locator != "cfi":
            body["locator"] = locator            # absent means CFI, as before
        return 200, body


    def get_sentences(self, book: "Book", epub_filename: Optional[str],
                      start: float, end: float) -> Tuple[int, Dict]:
        """``(http_status, body)`` with the KOReader position of each sentence narrated
        between ``start`` and ``end`` seconds of the audiobook."""
        if not (0.0 <= start <= end):
            return 400, {"status": "bad_range", "error": "from and to must be seconds, with from <= to"}
        end = min(end, start + SENTENCE_WINDOW_MAX_SECONDS)
        if getattr(book, "sync_mode", None) == "ebook_only":
            return 409, {"status": "no_audio", "error": "This book has no audiobook in BookBridge"}
        row = self.database_service.get_alignment_meta(book.abs_id)
        if row is None:
            return 202, self.status(book)
        if not epub_filename:
            return 409, {"status": "no_ebook", "error": "This book has no ebook file in BookBridge"}

        map_version = row["last_updated"].isoformat() if row["last_updated"] else None
        unsupported = {"status": "unsupported", "error": "This book's text could not be mapped to its EPUB"}
        try:
            index = self._sentence_index(book, epub_filename, map_version)
            if index is None or not len(index):
                return 409, unsupported
            points = index.window(self.ebook_parser, start, end)
        except (ValueError, OSError) as e:
            logger.warning("Sentence positions failed for '%s': %s", book.abs_id, e, exc_info=True)
            return 409, unsupported
        return 200, {
            "format": WORD_MAP_FORMAT_VERSION,
            "abs_id": book.abs_id,
            "status": "ready",
            "map_version": map_version,
            "epub": {"filename": Path(str(epub_filename)).name, "sha256": index.sha256},
            "locator": "xpath",
            "from": round(start, 3),
            "to": round(end, 3),
            "sentences": len(index),
            "points": points,
        }

    def _sentence_index(self, book: "Book", epub_filename: str, map_version: Optional[str]) -> Optional[SentenceIndex]:
        """The book's sentence index, built once per map version and EPUB file.

        One build at a time per book; other books are not held up by it. The file's
        size and modification time are part of the key, so an EPUB rewritten in
        place (a metadata edit) is indexed afresh.
        """
        book_path = self.ebook_parser.resolve_book_path(epub_filename)
        if not book_path:
            return None
        try:
            stat = Path(book_path).stat()
            file_version = (stat.st_mtime_ns, stat.st_size)
        except OSError:
            return None
        key = ("sentences", book.abs_id, map_version, epub_filename, file_version)
        with self._lock:
            index = self._sentences.get(key)
            if index is not None:
                self._sentences.move_to_end(key)
                return index
            build_lock = self._build_locks.setdefault(key, threading.Lock())
        try:
            with build_lock:
                with self._lock:
                    index = self._sentences.get(key)
                if index is None:
                    abs_id = book.abs_id
                    index = SentenceIndex(
                        self.ebook_parser, epub_filename,
                        lambda char: self.alignment_service.get_time_for_char(abs_id, char),
                    )
                    with self._lock:
                        self._sentences[key] = index
                        while len(self._sentences) > self._cache_size:
                            self._sentences.popitem(last=False)
                return index
        finally:
            with self._lock:
                if self._build_locks.get(key) is build_lock:
                    del self._build_locks[key]


def word_map_etag(body: Dict) -> str:
    """A stable validator for a word map: its map version plus the EPUB hash."""
    basis = [body.get("abs_id"), body.get("map_version"), (body.get("epub") or {}).get("sha256"),
             WORD_MAP_FORMAT_VERSION]
    if body.get("locator"):
        basis.append(body["locator"])            # CFI maps keep the validator they had
    basis = json.dumps(basis)
    return hashlib.sha256(basis.encode("utf-8")).hexdigest()[:32]
