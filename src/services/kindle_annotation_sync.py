"""Sync linked Send-to-Kindle annotations with the hub (Phase 9.2).

The sidecar is an authoritative snapshot only after a successful, validated read.
MOBI offsets are inclusive byte ranges, while hub ranges use EPUB xpointers.
Unresolved passages are never approximated.
"""
from bisect import bisect_left, bisect_right
from collections import defaultdict
from datetime import datetime, timedelta, timezone
import html
import logging
from pathlib import Path
import re
from typing import Optional

from src.api.kindle_client import AnnotationWrite, KindleAuthError, KindleClient, KindleError, annotation_write_body
from src.db.models import Book, KoreaderAnnotation
from src.utils.audio_bookmark_sources import AUDIO_BOOKMARK_SOURCES
from src.services import kindle_discovery
from src.services.highlights_markdown import book_document_md5s
from src.sync_clients.kindle_sync_client import KindleSyncClient, _map_file
from src.utils.bookfusion_offsets import BookFusionOffsetMapper, codeunit_to_py_index, utf16_len
from src.utils.logging_utils import get_persistent_condition_logger
from src.utils.user_config import _ALLOW_GLOBAL_FALLBACK_KEY, resolve_setting

logger = logging.getLogger(__name__)
SPOKE_KEY = "@kindle"
SETTING_KEY = "KINDLE_ANNOTATION_SYNC"
_SERVER_ID_FIELD = "kindle_annotation_id"
_VERSION_FIELD = "kindle_version"
_SYNCED_AT_FIELD = "kindle_synced_at"
_LINK_COLUMNS = (_SERVER_ID_FIELD, "kindle_note_id", _VERSION_FIELD, _SYNCED_AT_FIELD,
                 "kindle_binding", "kindle_pending")
_EXTRA_FIELDS = ("kindle_note_id", "kindle_binding")
_CONTEXT = 40
_PUNCTUATION = str.maketrans("‘’“”–—−", "''\"\"---")
_COLORS = {"yellow", "pink", "blue", "orange", "green", "red", "purple", "cyan", "gray", "white"}
_NOTE_PREFIX = "note:"
_MAX_PUSH_PER_BOOK = 50
_BLOCKS = frozenset({"p", "div", "blockquote", "li", "dt", "dd", "pre", "h1", "h2", "h3",
                     "h4", "h5", "h6", "td", "th", "section", "article", "body"})


def _utc(value: object) -> Optional[datetime]:
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return moment.replace(tzinfo=timezone.utc) if moment.tzinfo is None else moment.astimezone(timezone.utc)


def _version(record: dict, note: Optional[dict]) -> Optional[int]:
    moments = [_utc(r.get("lastModificationTime")) for r in (record, note) if r is not None]
    if not moments or any(moment is None for moment in moments):
        return None
    latest = max(moments)
    return int(latest.timestamp()) * 1_000_000 + latest.microsecond


def _range(record: dict) -> Optional[tuple[int, int]]:
    values = [record.get("startPosition"), record.get("endPosition")]
    if not all(re.fullmatch(r"[0-9]+", str(value)) for value in values):
        return None
    start, end = map(int, values)
    return (start, end) if start <= end else None


def _normalized(value: str) -> tuple[str, list[tuple[int, int]]]:
    """Normalize punctuation and whitespace, retaining original character ranges."""
    chars, indexes = [], []
    for i, char in enumerate(value.translate(_PUNCTUATION)):
        if char.isspace():
            if chars and chars[-1] == " ":
                indexes[-1] = (indexes[-1][0], i + 1)
                continue
            char = " "
        chars.append(char)
        indexes.append((i, i + 1))
    return "".join(chars), indexes


def mobi_span(document: tuple, begin: int, end: int) -> Optional[tuple[int, int]]:
    """Convert an inclusive MOBI byte range to a validated half-open text range."""
    markup, text, offsets = document
    if not (0 <= begin <= end < len(markup)):
        return None
    start, stop = bisect_left(offsets, begin), bisect_right(offsets, end)
    if start >= stop or stop > len(text) or offsets[start] != begin:
        return None
    last = offsets[stop - 1]
    if markup[begin:begin + 1] == b"<" or markup[last:last + 1] == b"<":
        return None
    if _character_end(markup, last, text[stop - 1]) != end:
        return None
    return start, stop


def _character_end(markup: bytes, offset: int, char: str) -> int:
    if markup[offset:offset + 1] == b"&":
        entity = re.match(rb"&#?[0-9A-Za-z]+;", markup[offset:])
        if entity and html.unescape(entity.group().decode("ascii")) != entity.group().decode("ascii"):
            return offset + len(entity.group()) - 1
    return offset + len(char.encode("utf-8")) - 1


def mobi_byte_range(document: tuple, start: int, stop: int) -> Optional[tuple[int, int, int]]:
    """Return (begin, inclusive end, last-character begin), or None if not exact."""
    markup, text, offsets = document
    if not 0 <= start < stop <= len(text):
        return None
    begin, last = int(offsets[start]), int(offsets[stop - 1])
    end = _character_end(markup, last, text[stop - 1])
    if mobi_span(document, begin, end) != (start, stop):
        return None
    return begin, end, last


def _pending_range(value: Optional[str]) -> Optional[tuple[int, int]]:
    match = re.fullmatch(r"create:(\d+):(\d+)", value or "")
    return (int(match[1]), int(match[2])) if match else None


def _note_text(note: Optional[dict]) -> Optional[str]:
    return (note["text"].rstrip() or None) if note is not None else None


def _context_score(left: str, right: str, candidate_left: str, candidate_right: str) -> int:
    score = 0
    for a, b in zip(reversed(left), reversed(candidate_left)):
        if a != b:
            break
        score += 1
    for a, b in zip(right, candidate_right):
        if a != b:
            break
        score += 1
    return score


def _chapter_normalized(mapper: BookFusionOffsetMapper) -> tuple[str, str, list[tuple[int, int]]]:
    """Present block-separated EPUB text while retaining its raw text coordinates."""
    parts, indexes = [], []
    cursor = 0
    previous = None
    for span in mapper.spans:
        block = span.text_parent
        while block is not None and str(block.tag).rsplit("}", 1)[-1].lower() not in _BLOCKS:
            block = block.getparent()
        if (span.text.strip() and previous is not None and block is not previous
                and parts and not parts[-1][-1].isspace() and not span.text[0].isspace()):
            parts.append(" ")
            indexes.append((cursor, cursor))
        parts.append(span.text)
        indexes.extend((i, i + 1) for i in range(cursor, cursor + len(span.text)))
        cursor += len(span.text)
        if span.text.strip():
            previous = block
    text, mapped = _normalized("".join(parts))
    original = "".join(span.text for span in mapper.spans)
    return original, text, [(indexes[a][0], indexes[b - 1][1]) for a, b in mapped]


class _EpubPassages:
    """One parsed spine; search only within individual chapters, retaining UTF-16 anchors."""

    def __init__(self, spine: list[dict]) -> None:
        self.chapters = []
        self.total = 0
        for item in spine:
            if not item.get("content") or not item.get("spine_index"):
                continue
            mapper = BookFusionOffsetMapper(int(item["spine_index"]) - 1, item["content"])
            original, normalized, indexes = _chapter_normalized(mapper)
            self.chapters.append((mapper, original, normalized, indexes, self.total))
            self.total += len(normalized) + 1
        self.full = " ".join(chapter[2] for chapter in self.chapters)

    def locate(self, source: str, start: int, stop: int) -> Optional[dict]:
        """Find a whole selection by text, context and finally relative book position."""
        needle = _normalized(source[start:stop])[0].strip()
        if not needle or not self.total:
            return None
        left = _normalized(source[max(0, start - _CONTEXT):start])[0]
        right = _normalized(source[stop:stop + _CONTEXT])[0]
        pct = start / max(1, len(source))
        candidates = []
        for mapper, original, normalized, indexes, base in self.chapters:
            found = normalized.find(needle)
            while found >= 0:
                end = found + len(needle)
                offset = base + found
                score = _context_score(left, right, self.full[max(0, offset - _CONTEXT):offset],
                                       self.full[base + end:base + end + _CONTEXT])
                # Very short selections (notably a standalone note's one-character
                # anchor) must be corroborated by surrounding text.
                if len(needle) >= 8 or score >= 12:
                    distance = abs(offset / self.total - pct)
                    candidates.append((score, distance, mapper, original, indexes[found][0], indexes[end - 1][1]))
                found = normalized.find(needle, found + 1)
        if not candidates:
            return None
        candidates.sort(key=lambda candidate: (-candidate[0], candidate[1]))
        best = candidates[0]
        if len(candidates) > 1 and best[0] == candidates[1][0]:
            # A percentage hint is a tie-breaker, not permission to guess a
            # distant passage or an effectively equidistant repeat.
            if best[1] > 0.05 or candidates[1][1] - best[1] < 0.001:
                return None
        _, _, mapper, original, begin, end = best
        lo, hi = utf16_len(original[:begin]), utf16_len(original[:end])
        pos0 = mapper.offset_to_xpointer(lo)
        # Keep the end inside the last selected text node, not in the next node.
        last = mapper.offset_to_xpointer(hi - utf16_len(original[end - 1]))
        match = re.fullmatch(r"(.*\.)(\d+)", last or "")
        if not pos0 or not match:
            return None
        pos1 = f"{match.group(1)}{int(match.group(2)) + 1}"
        if mapper.xpointer_to_offset(pos0) != lo or mapper.xpointer_to_offset(pos1) != hi:
            return None
        return {"pos0": pos0, "pos1": pos1, "text": mapper.text_between(lo, hi)}

    def to_mobi(self, entry: dict, document: tuple,
                target: tuple[str, list[tuple[int, int]]]) -> Optional[tuple[int, int, int]]:
        """Project a hub selection onto an exact MOBI range using EPUB context."""
        pos0, pos1 = entry.get("pos0"), entry.get("pos1")
        if not pos0 or not pos1 or entry.get("posFormat", "xpointer") != "xpointer":
            return None
        first = re.search(r"DocFragment\[(\d+)\]", pos0)
        last = re.search(r"DocFragment\[(\d+)\]", pos1)
        if not first or not last or first[1] != last[1]:
            return None
        for mapper, original, normalized, indexes, base in self.chapters:
            if mapper.docfragment_index != int(first[1]):
                continue
            start, end = mapper.xpointer_to_offset(pos0), mapper.xpointer_to_offset(pos1)
            if start is None or end is None or not 0 <= start < end <= mapper.total_units:
                return None
            lo, hi = codeunit_to_py_index(original, start), codeunit_to_py_index(original, end)
            if utf16_len(original[:lo]) != start or utf16_len(original[:hi]) != end:
                return None
            inside = [i for i, (a, b) in enumerate(indexes)
                      if (a < hi and b > lo) or (a == b and lo < a < hi)]
            if not inside:
                return None
            a, b = inside[0], inside[-1] + 1
            while a < b and normalized[a].isspace():
                a += 1
            while a < b and normalized[b - 1].isspace():
                b -= 1
            needle = normalized[a:b]
            if not needle:
                return None
            # The recorded quote corroborates the pointers, including clamped
            # or fallback offsets from the shared mapper.
            quote = _normalized(str(entry.get("text") or ""))[0].strip()
            raw = _normalized(original[lo:hi])[0].strip()
            if quote not in {needle, raw}:
                return None
            source_start, source_end = base + a, base + b
            left = self.full[max(0, source_start - _CONTEXT):source_start]
            right = self.full[source_end:source_end + _CONTEXT]
            pct = source_start / max(1, len(self.full))
            text, mapped = target
            candidates = []
            found = text.find(needle)
            while found >= 0:
                stop = found + len(needle)
                score = _context_score(left, right, text[max(0, found - _CONTEXT):found],
                                       text[stop:stop + _CONTEXT])
                if len(needle) >= 8 or score >= 12:
                    candidates.append((score, abs(found / max(1, len(text)) - pct), found, stop))
                found = text.find(needle, found + 1)
            if not candidates:
                return None
            candidates.sort(key=lambda item: (-item[0], item[1]))
            best = candidates[0]
            if len(candidates) > 1 and best[0] == candidates[1][0]:
                if best[1] > 0.05 or candidates[1][1] - best[1] < 0.001:
                    return None
            return mobi_byte_range(document, mapped[best[2]][0], mapped[best[3] - 1][1])
        return None


def pair_records(records: list[dict]) -> dict[str, tuple[dict, Optional[dict]]]:
    """Pair unique end anchors; keep unpaired notes as independent annotations.

    Standalone notes use a namespaced primary ID so the shared hub can identify
    them without confusing a note ID with a highlight ID.
    """
    highlights, notes = defaultdict(list), defaultdict(list)
    seen = set()
    for record in records:
        kind = record.get("type")
        if kind not in {"kindle.highlight", "kindle.note"}:
            continue
        remote_id = record.get("annotationId")
        span = _range(record)
        if not isinstance(remote_id, str) or not remote_id or remote_id in seen or span is None:
            raise KindleError("Kindle annotation snapshot contains an invalid annotation")
        if kind == "kindle.note" and not isinstance(record.get("text"), str):
            raise KindleError("Kindle annotation snapshot contains an invalid note")
        seen.add(remote_id)
        (highlights if kind == "kindle.highlight" else notes)[span[1]].append(record)
    pairs = {}
    for end, group in highlights.items():
        attached = notes.pop(end) if len(group) == 1 and len(notes.get(end, [])) == 1 else []
        for record in group:
            pairs[record["annotationId"]] = (record, attached[0] if attached else None)
    for group in notes.values():
        for record in group:
            pairs[_NOTE_PREFIX + record["annotationId"]] = (record, record)
    return pairs


class KindleAnnotationSync:
    """Reader-scoped Kindle pull and highlight create/delete spoke."""

    def __init__(self, database_service, ebook_parser=None) -> None:
        self._db = database_service
        self._parser = ebook_parser

    @staticmethod
    def _enabled(creds: dict) -> bool:
        scoped = {**creds, _ALLOW_GLOBAL_FALLBACK_KEY: False}
        return str(resolve_setting(scoped, SETTING_KEY, "false") or "").strip().lower() in {"true", "1", "yes", "on"}

    def sync_user(self, user_id: int, creds: dict) -> bool:
        """Sync this reader's linked PDOC annotations; return whether either side changed."""
        if self._parser is None or not self._enabled(creds):
            return False
        progress = KindleSyncClient(self._parser, self._db, user_id)
        device = progress._device()
        if device is None or progress._throttled():
            return False
        changed = False
        for link in self._db.get_kindle_links(user_id, device["device_serial"]):
            if (progress._throttled() or progress._device() != device
                    or not self._enabled(self._db.get_user_credentials(user_id) or {})):
                break
            if link["status"] != "linked":
                continue
            book = self._db.get_book(link["abs_id"])
            if book is None or not book.kosync_doc_id or not (book.original_ebook_filename or book.ebook_filename):
                continue
            try:
                if not self._current(progress, device, book, link, user_id):
                    continue
                client = KindleClient(device)
                if self._pull_book(user_id, progress, device, book, link, client):
                    changed = True
            except KindleError as exc:
                progress._amazon_error(exc, link["doc_id"], "annotation read")
            except Exception as exc:
                logger.error("Kindle annotation sync failed for user %s book %s: %s",
                             user_id, book.abs_id, exc, exc_info=True)
        return changed

    def _document(self, user_id: int, device: dict, doc_id: str, client: KindleClient) -> tuple:
        path = kindle_discovery.cached_document(user_id, device["device_serial"], doc_id)
        if path is not None:
            try:
                return _map_file(path)
            except ValueError:
                logger.warning("Kindle annotation sync: cached document unreadable; downloading again (%s)",
                               doc_id, exc_info=True)
        folder = kindle_discovery.kindle_cache_dir(user_id, device["device_serial"])
        folder.mkdir(parents=True, exist_ok=True)
        return _map_file(Path(client.download(doc_id, str(folder / f"{doc_id}-unknown.mobi"))))

    def _current(self, progress: KindleSyncClient, device: dict, book, link: dict, user_id: int) -> bool:
        current_book = self._db.get_book(book.abs_id)
        return (progress._device() == device and progress._link(book, device) == link
                and self._enabled(self._db.get_user_credentials(user_id) or {})
                and current_book is not None and current_book.kosync_doc_id == book.kosync_doc_id
                and (current_book.original_ebook_filename or current_book.ebook_filename)
                == (book.original_ebook_filename or book.ebook_filename))

    def _pull_book(self, user_id: int, progress: KindleSyncClient, device: dict, book: Book, link: dict,
                   client: KindleClient) -> bool:
        doc_id = link["doc_id"]
        snapshot = client.get_annotation_records(doc_id)
        if snapshot is None or not snapshot["guid"]:
            return False
        pairs = pair_records(snapshot["records"])
        if not self._current(progress, device, book, link, user_id):
            return False
        binding = f"{device['device_serial']}:{doc_id}"
        doc_md5 = str(book.kosync_doc_id).strip().lower()
        md5s = book_document_md5s(self._db, book)
        rows = self._db.get_user_annotations_for_md5s(user_id, md5s, include_deleted=True)
        stale = [row.id for row in rows if row.kindle_binding is not None and row.kindle_binding != binding]
        if stale:
            self._db.reset_annotation_spoke_rows(user_id, stale, SPOKE_KEY, _LINK_COLUMNS)
            rows = self._db.get_user_annotations_for_md5s(user_id, md5s, include_deleted=True)
        recovered, held = self._bind_pending(user_id, doc_id, binding, rows, pairs)
        if recovered:
            logger.info("Kindle annotation push: %d pending creates confirmed (user=%s doc=%s)",
                        recovered, user_id, doc_id)
            rows = self._db.get_user_annotations_for_md5s(user_id, md5s, include_deleted=True)
        # A half-completed delete can leave the note behind as a standalone
        # record. Do not import it as a new row while its tombstone owns it.
        deleting_notes = {row.kindle_note_id for row in rows if row.deleted
                          and row.kindle_binding == binding and row.kindle_note_id}
        bound = {row.kindle_annotation_id: row for row in rows
                 if row.kindle_binding == binding and row.kindle_annotation_id is not None}
        taken = {row.ann_key for row in rows} | {row.datetime for row in rows}
        unacked = {}
        if bound:
            for md5 in md5s:
                unacked.update(self._db.get_unacked_annotation_versions(user_id, md5, SPOKE_KEY))
        adds, edits, gone = [], defaultdict(list), defaultdict(list)
        passages = document = None
        for remote_id, (record, note) in pairs.items():
            if remote_id in held or (remote_id.startswith(_NOTE_PREFIX)
                    and record["annotationId"] in deleting_notes):
                continue
            version = _version(record, note)
            created = _utc(record.get("creationTime"))
            note_id = note["annotationId"] if note is not None else None
            row = bound.get(remote_id)
            if version is None or created is None or (row and row.deleted):
                continue
            note_text = _note_text(note)
            metadata = record.get("metadata")
            color = str(metadata.get("mchl_color", "yellow")).lower() if isinstance(metadata, dict) else "yellow"
            color = color if color in _COLORS else "yellow"
            if row and row.kindle_version == version and row.kindle_note_id == note_id:
                # The two records have independent clocks. If one changed below
                # the maximum timestamp, compare content only while no local
                # edit is awaiting this spoke; don't undo an unsent hub note.
                if row.id in unacked or (row.note == note_text
                        and (row.color == color or row.source_device != SPOKE_KEY)):
                    continue
            if row:
                # A bound annotation's range is immutable in the hub. Note
                # changes and colour changes do not require remapping the EPUB.
                entry = {"pos0": row.pos0, "pos1": row.pos1, "text": row.text}
            else:
                if passages is None:
                    try:
                        document = self._document(user_id, device, doc_id, client)
                        filename = book.original_ebook_filename or book.ebook_filename
                        _, spine = self._parser.extract_text_and_map(self._parser.resolve_book_path(filename))
                        passages = _EpubPassages(spine)
                    except KindleError:
                        raise
                    except (OSError, ValueError, TypeError) as exc:
                        get_persistent_condition_logger().warn(
                            logger, f"kindle-map:{user_id}:{doc_id}",
                            "Kindle annotation sync: document map unavailable (user=%s doc=%s): %s",
                            user_id, doc_id, exc, exc_info=True)
                        return False
                    get_persistent_condition_logger().resolve(
                        logger, f"kindle-map:{user_id}:{doc_id}", "Kindle annotation map available (%s)", doc_id)
                span = mobi_span(document, *_range(record))
                entry = passages.locate(document[1], *span) if span else None
                key = f"kindle-anchor:{user_id}:{doc_id}:{remote_id}"
                if entry is None:
                    get_persistent_condition_logger().warn(
                        logger, key, "Kindle highlight skipped: anchor unavailable (user=%s doc=%s id=%s)",
                        user_id, doc_id, remote_id, level=logging.INFO)
                    continue
                get_persistent_condition_logger().resolve(logger, key, "Kindle highlight anchor resolved (%s)", remote_id)
            if row is None:
                while True:
                    stamp = created.strftime("%Y-%m-%d %H:%M:%S")
                    key = self._db.compute_annotation_key(stamp, entry["pos0"])
                    if stamp not in taken and key not in taken:
                        taken.update((stamp, key))
                        break
                    created += timedelta(seconds=1)
            else:
                stamp = row.datetime
            entry.update(serverId=remote_id, version=version, datetime=stamp,
                         datetime_updated=datetime.fromtimestamp(version / 1_000_000, timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
                         drawer="lighten", color=color, note=note_text,
                         kindle_note_id=note_id, kindle_binding=binding)
            (edits[row.md5] if row else adds).append(entry)
        for remote_id, row in bound.items():
            if not row.deleted and remote_id not in pairs:
                gone[row.md5].append({"serverId": remote_id})
        if not self._current(progress, device, book, link, user_id):
            return False
        if adds or edits or gone:
            for md5 in dict.fromkeys([doc_md5, *edits, *gone]):
                book_adds = adds if md5 == doc_md5 else []
                book_edits, book_gone = edits.get(md5, []), gone.get(md5, [])
                if book_adds or book_edits or book_gone:
                    self._db.apply_spoke_annotations(
                        user_id, md5, SPOKE_KEY, book_adds, book_edits, book_gone,
                        server_id_field=_SERVER_ID_FIELD, version_field=_VERSION_FIELD,
                        synced_at_field=_SYNCED_AT_FIELD, trust_positions=False,
                        content_fallback=False, scope_to_book=True, extra_spoke_fields=_EXTRA_FIELDS)
            logger.info("Kindle annotation sync: %d added, %d edited, %d removed (user=%s book=%s)",
                        len(adds), sum(map(len, edits.values())), sum(map(len, gone.values())),
                        user_id, book.abs_id)
        pushed = self._push(user_id, progress, device, book, link, client, snapshot, pairs,
                            doc_md5, binding, passages, document)
        return bool(adds or edits or gone or stale or recovered or pushed)

    def _bind_pending(self, user_id: int, doc_id: str, binding: str, rows: list,
                      pairs: dict) -> tuple[int, set[str]]:
        """Recover unique pending creates by the exact range, including deleted hub rows."""
        pending = defaultdict(list)
        for row in rows:
            span = _pending_range(row.kindle_pending)
            if (span is not None and row.kindle_binding == binding
                    and row.kindle_annotation_id is None):
                pending[span].append(row)
        if not pending:
            return 0, set()
        candidates = defaultdict(list)
        for remote_id, (record, note) in pairs.items():
            if record["type"] == "kindle.highlight":
                candidates[_range(record)].append((remote_id, record, note))
        bound_ids = {row.kindle_annotation_id for row in rows if row.kindle_binding == binding}
        recovered, held = 0, set()
        for span, local in pending.items():
            matches = candidates.get(span, [])
            if len(local) != 1 or len(matches) != 1 or matches[0][0] in bound_ids:
                held.update(match[0] for match in matches if match[0] not in bound_ids)
                # A note-only partial create is not an independent reader note.
                if not matches:
                    for remote_id, (record, _) in pairs.items():
                        if (remote_id.startswith(_NOTE_PREFIX) and _range(record)[1] == span[1]
                                and any(_note_text(record) == (r.note or "").rstrip() for r in local)):
                            held.add(remote_id)
                continue
            row = local[0]
            remote_id, record, note = matches[0]
            version = _version(record, note)
            if version is None:
                held.add(remote_id)
                continue
            # Store all identities together before acking. A crash between
            # these transactions cannot cause another create: the id is bound.
            self._db.set_annotation_spoke_fields(user_id, {row.id: {
                _SERVER_ID_FIELD: remote_id, _VERSION_FIELD: version,
                "kindle_note_id": note["annotationId"] if note else None,
                "kindle_pending": None,
            }})
            if not row.deleted and (row.note or "").rstrip() == (_note_text(note) or ""):
                self._ack(user_id, row.id, row.version)
            recovered += 1
            bound_ids.add(remote_id)
            held.add(remote_id)
            get_persistent_condition_logger().resolve(
                logger, f"kindle-pending:{user_id}:{doc_id}:{row.id}",
                "Kindle highlight create confirmed (user=%s doc=%s row=%s)", user_id, doc_id, row.id)
        return recovered, held

    def _ack(self, user_id: int, row_id: int, version: int) -> None:
        self._db.mark_spoke_annotations_uploaded(
            user_id, SPOKE_KEY, [row_id], server_id_field=_SERVER_ID_FIELD,
            version_field=_VERSION_FIELD, synced_at_field=_SYNCED_AT_FIELD,
            acked_versions_by_annotation_id={row_id: version})

    @staticmethod
    def _deletion_writes(row, records: dict, pairs: dict) -> Optional[list[AnnotationWrite]]:
        """Build exact, unambiguous deletes from the current snapshot, never cached text.

        None means ambiguous/unusable; [] means every owned record is already absent.
        """
        remote_id = row.kindle_annotation_id
        standalone = remote_id.startswith(_NOTE_PREFIX)
        raw_id = remote_id[len(_NOTE_PREFIX):] if standalone else remote_id
        highlight = None if standalone else records.get(raw_id)
        if highlight is not None and highlight["type"] != "kindle.highlight":
            return None
        note_id = raw_id if standalone else row.kindle_note_id
        note = records.get(note_id)
        paired = pairs.get(remote_id)
        if not standalone and paired and paired[1] is not None:
            # If the reader added a note before the hub saw it, delete the
            # current, uniquely paired note too. Never steal another note.
            if note is not None and note["annotationId"] != paired[1]["annotationId"]:
                return None
            note = paired[1]
        if note is not None and note["type"] != "kindle.note":
            return None
        writes = []
        for record, kind in ((highlight, "highlight"), (note, "note")):
            if record is None:
                continue
            span = _range(record)
            if span is None:
                return None
            if kind == "note":
                # An orphan from a partial delete is safe only if no other
                # highlight now owns its end anchor.
                if any(r["type"] == "kindle.highlight" and _range(r)[1] == span[1]
                       and r["annotationId"] != raw_id for r in records.values()):
                    return None
                text = record["text"]
                if not text:
                    return None
            else:
                text = None
                # An ambiguous same-end note might be ours, but deleting it
                # could remove the reader's unrelated note. Defer everything.
                at_end = [r for r in records.values()
                          if r["type"] == "kindle.note" and _range(r)[1] == span[1]]
                if at_end and (len(at_end) != 1 or note is None
                               or at_end[0]["annotationId"] != note["annotationId"]):
                    return None
            if sum(r["type"] == record["type"] and _range(r) == span
                   for r in records.values()) != 1:
                return None
            writes.append((kind, "delete", span[0], span[1], text))
        return writes

    def _push(self, user_id: int, progress: KindleSyncClient, device: dict, book: Book, link: dict,
              client: KindleClient, snapshot: dict, pairs: dict, doc_md5: str,
              binding: str, passages: Optional[_EpubPassages], document: Optional[tuple]) -> bool:
        """Submit at most one highlight plus note per POST; confirm on the next cycle."""
        doc_id, guid = link["doc_id"], snapshot["guid"]
        md5s = book_document_md5s(self._db, book)
        changes, pending_deletes = [], []
        for md5 in sorted(md5s, key=lambda md5: md5 != doc_md5):
            state = self._db.get_annotation_spoke_state(
                user_id, md5, SPOKE_KEY, server_id_field=_SERVER_ID_FIELD, version_field=_VERSION_FIELD)
            changes.extend(state["changes"])
            pending_deletes.extend(state["pending_deletes"])
        rows = {row.id: row for row in self._db.get_user_annotations_for_md5s(
            user_id, md5s, include_deleted=True)}
        # Keep ownership with an existing binding or reservation, even when
        # the same highlight later appears under the primary hash.
        claimed = {row.ann_key for row in rows.values() if row.kindle_binding == binding
                   and (row.kindle_annotation_id is not None or row.kindle_pending is not None)}
        records = {record["annotationId"]: record for record in snapshot["records"]
                   if record["type"] in {"kindle.highlight", "kindle.note"}}
        occupied = [_range(record) for record in records.values()]
        occupied.extend(span for row in rows.values() if row.kindle_binding == binding
                        and (span := _pending_range(row.kindle_pending)) is not None)
        submitted_creates = submitted_deletes = skipped = confirmed = 0
        target = None
        def current() -> bool:
            return not progress._throttled() and self._current(progress, device, book, link, user_id)

        def defer(row_id: int, reason: str, message: str) -> None:
            nonlocal skipped
            skipped += 1
            get_persistent_condition_logger().warn(
                logger, f"kindle-{reason}:{user_id}:{doc_id}:{row_id}",
                message, user_id, doc_id, row_id, level=logging.INFO)

        def fresh(row: KoreaderAnnotation) -> Optional[KoreaderAnnotation]:
            return next((candidate for candidate in self._db.get_user_annotations_for_md5s(
                user_id, md5s, include_deleted=True) if candidate.id == row.id), None)

        def send(writes: list[AnnotationWrite], pending_row_id: Optional[int] = None) -> bool:
            try:
                client.write_annotations(doc_id, guid, writes)
                return True
            except KindleError as exc:
                # Authentication rejection is definite. Rate-limit errors may
                # include an ambiguous 503, so retain its reservation too.
                if pending_row_id is not None and isinstance(exc, KindleAuthError):
                    self._db.set_annotation_spoke_fields(user_id, {pending_row_id: {"kindle_pending": None}})
                progress._amazon_error(exc, doc_id, "annotation write")
                return False

        for item in pending_deletes:
            if submitted_creates + submitted_deletes >= _MAX_PUSH_PER_BOOK or not current():
                break
            row = rows.get(item["_id"])
            if (row is None or not row.deleted or row.kindle_binding != binding
                    or not row.kindle_annotation_id or row.source_device in AUDIO_BOOKMARK_SOURCES
                    or not (row.pos1 or row.drawer)):
                continue
            writes = self._deletion_writes(row, records, pairs)
            if writes is None:
                defer(row.id, "delete", "Kindle annotation delete deferred: ambiguous remote range (user=%s doc=%s row=%s)")
                continue
            latest = fresh(row)
            if latest is None or not latest.deleted or latest.version != row.version:
                continue
            if not writes:
                self._db.mark_spoke_annotations_uploaded(user_id, SPOKE_KEY, [], tombstone_ids=[row.id])
                confirmed += 1
                continue
            try:
                annotation_write_body(doc_id, guid, writes)
            except ValueError:
                defer(row.id, "delete", "Kindle annotation delete deferred: invalid XML (user=%s doc=%s row=%s)")
                continue
            # Persist a newly observed paired note ID before deleting either
            # element, so a partial delete cannot re-import the orphan.
            paired = pairs.get(row.kindle_annotation_id)
            if paired and paired[1] is not None:
                self._db.set_annotation_spoke_fields(
                    user_id, {row.id: {"kindle_note_id": paired[1]["annotationId"]}})
            if not current():
                break
            latest = fresh(row)
            if latest is None or not latest.deleted or latest.version != row.version:
                continue
            submitted_deletes += 1
            if not send(writes):
                break
        else:
            for entry in changes:
                if submitted_creates + submitted_deletes >= _MAX_PUSH_PER_BOOK or not current():
                    break
                row = rows.get(entry["_id"])
                if (row is None or row.deleted or row.source_device in AUDIO_BOOKMARK_SOURCES
                        or not row.pos1 or entry.get("kind") == "point"
                        or row.version != entry["version"]
                        or row.kindle_binding not in (None, binding)):
                    continue
                if row.kindle_annotation_id is not None:
                    paired = pairs.get(row.kindle_annotation_id)
                    if paired is not None and (row.note or "").rstrip() == (_note_text(paired[1]) or ""):
                        # Style/colour cannot be written in v1. Preserve hub
                        # style and ack only the local version we inspected.
                        self._ack(user_id, row.id, entry["version"])
                        get_persistent_condition_logger().resolve(
                            logger, f"kindle-note-edit:{user_id}:{doc_id}:{row.id}",
                            "Kindle annotation note matches again (user=%s doc=%s row=%s)", user_id, doc_id, row.id)
                    else:
                        defer(row.id, "note-edit", "Kindle annotation note edit deferred until Phase 9.3 (user=%s doc=%s row=%s)")
                    continue
                if row.source_device == SPOKE_KEY:
                    continue
                if row.kindle_pending is not None:
                    # A 200 or a lost reply can arrive late. A missing record
                    # is not proof the create failed; do not resend blindly.
                    defer(row.id, "pending", "Kindle highlight create awaiting read-back; not resent (user=%s doc=%s row=%s)")
                    continue
                if row.ann_key in claimed:
                    continue
                if passages is None or document is None:
                    try:
                        document = self._document(user_id, device, doc_id, client)
                        filename = book.original_ebook_filename or book.ebook_filename
                        _, spine = self._parser.extract_text_and_map(self._parser.resolve_book_path(filename))
                        passages = _EpubPassages(spine)
                    except KindleError as exc:
                        progress._amazon_error(exc, doc_id, "annotation map")
                        break
                    except (OSError, ValueError, TypeError) as exc:
                        get_persistent_condition_logger().warn(
                            logger, f"kindle-map:{user_id}:{doc_id}",
                            "Kindle annotation sync: document map unavailable (user=%s doc=%s): %s",
                            user_id, doc_id, exc, exc_info=True)
                        break
                if target is None:
                    target = _normalized(document[1])
                span = passages.to_mobi(entry, document, target)
                if span is None and row.md5 != doc_md5:
                    # Read-along wrappers can invalidate otherwise exact
                    # pointers. Without source context, only a unique quote
                    # in the primary spine can establish the replacement range.
                    quote = _normalized(row.text or "")[0].strip()
                    if len(quote) >= 8:
                        found = passages.full.find(quote)
                        if found >= 0 and passages.full.find(quote, found + 1) < 0:
                            translated = passages.locate(quote, 0, len(quote))
                            if translated is not None:
                                span = passages.to_mobi(translated, document, target)
                if span is None:
                    defer(row.id, "push-anchor", "Kindle highlight push skipped: anchor unavailable (user=%s doc=%s row=%s)")
                    continue
                claimed.add(row.ann_key)
                begin, end, last = span
                # Amazon's handling of overlapping highlights is unverified.
                # Avoid merging, replacing or stealing another reader annotation.
                if any(a <= end and begin <= b for a, b in occupied):
                    defer(row.id, "overlap", "Kindle highlight push skipped: overlapping remote or pending annotation (user=%s doc=%s row=%s)")
                    continue
                writes = [("highlight", "create", begin, end, None)]
                if (row.note or "").strip():
                    writes.append(("note", "create", last, end, row.note))
                try:
                    annotation_write_body(doc_id, guid, writes)
                except ValueError:
                    defer(row.id, "push-xml", "Kindle highlight push skipped: invalid XML (user=%s doc=%s row=%s)")
                    continue
                if not current():
                    break
                latest = fresh(row)
                if (latest is None or latest.deleted or latest.version != row.version
                        or latest.kindle_annotation_id or latest.kindle_pending):
                    continue
                self._db.set_annotation_spoke_fields(user_id, {row.id: {
                    "kindle_pending": f"create:{begin}:{end}", "kindle_binding": binding}})
                latest = fresh(row)
                if (not current() or latest is None or latest.deleted
                        or latest.version != row.version):
                    # Never sent; safe to clear our marker.
                    self._db.set_annotation_spoke_fields(user_id, {row.id: {"kindle_pending": None}})
                    break
                occupied.append((begin, end))
                submitted_creates += 1
                if not send(writes, row.id):
                    break
        if submitted_creates or submitted_deletes or confirmed:
            logger.info("Kindle annotation push: %d create POSTs, %d delete POSTs, %d confirmed deletes, %d skipped (user=%s doc=%s)",
                        submitted_creates, submitted_deletes, confirmed, skipped, user_id, doc_id)
        return bool(submitted_creates or submitted_deletes or confirmed)
