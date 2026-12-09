"""Pull linked Send-to-Kindle annotations into the annotation hub (Phase 9.1).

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

from src.api.kindle_client import KindleClient, KindleError
from src.services import kindle_discovery
from src.sync_clients.kindle_sync_client import KindleSyncClient, _map_file
from src.utils.bookfusion_offsets import BookFusionOffsetMapper, utf16_len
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
    if markup[last:last + 1] == b"&":
        entity = re.match(rb"&#?[0-9A-Za-z]+;", markup[last:])
        if entity and html.unescape(entity.group().decode("ascii")) != entity.group().decode("ascii"):
            last_end = last + len(entity.group()) - 1
        else:
            last_end = last
    else:
        last_end = last + len(text[stop - 1].encode("utf-8")) - 1
    if last_end != end:
        return None
    return start, stop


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
    """Reader-scoped, pull-only Kindle spoke."""

    def __init__(self, database_service, ebook_parser=None) -> None:
        self._db = database_service
        self._parser = ebook_parser

    @staticmethod
    def _enabled(creds: dict) -> bool:
        scoped = {**creds, _ALLOW_GLOBAL_FALLBACK_KEY: False}
        return str(resolve_setting(scoped, SETTING_KEY, "false") or "").strip().lower() in {"true", "1", "yes", "on"}

    def sync_user(self, user_id: int, creds: dict) -> bool:
        """Pull this reader's linked PDOC annotations; return whether the hub changed."""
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

    def _pull_book(self, user_id: int, progress: KindleSyncClient, device: dict, book, link: dict,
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
        rows = self._db.get_user_annotations_for_book(user_id, doc_md5, include_deleted=True)
        stale = [row.id for row in rows if row.kindle_binding is not None and row.kindle_binding != binding]
        bound = {row.kindle_annotation_id: row for row in rows
                 if row.kindle_binding == binding and row.kindle_annotation_id is not None}
        taken = {row.ann_key for row in rows} | {row.datetime for row in rows}
        unacked = self._db.get_unacked_annotation_versions(user_id, doc_md5, SPOKE_KEY) if bound else {}
        adds, edits = [], []
        passages = document = None
        for remote_id, (record, note) in pairs.items():
            version = _version(record, note)
            created = _utc(record.get("creationTime"))
            note_id = note["annotationId"] if note is not None else None
            row = bound.get(remote_id)
            if version is None or created is None or (row and row.deleted):
                continue
            note_text = (note["text"].rstrip() or None) if note is not None else None
            metadata = record.get("metadata")
            color = str(metadata.get("mchl_color", "yellow")).lower() if isinstance(metadata, dict) else "yellow"
            color = color if color in _COLORS else "yellow"
            if row and row.kindle_version == version and row.kindle_note_id == note_id:
                # The two records have independent clocks. If one changed below
                # the maximum timestamp, compare content only while no local
                # edit is awaiting this spoke; don't undo an unsent hub note.
                if row.id in unacked or (row.note == note_text and row.color == color):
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
            (edits if row else adds).append(entry)
        gone = [{"serverId": remote_id} for remote_id, row in bound.items()
                if not row.deleted and remote_id not in pairs]
        if not self._current(progress, device, book, link, user_id):
            return False
        if stale:
            self._db.reset_annotation_spoke_rows(user_id, stale, SPOKE_KEY, _LINK_COLUMNS)
        if adds or edits or gone:
            self._db.apply_spoke_annotations(
                user_id, doc_md5, SPOKE_KEY, adds, edits, gone,
                server_id_field=_SERVER_ID_FIELD, version_field=_VERSION_FIELD,
                synced_at_field=_SYNCED_AT_FIELD, trust_positions=False,
                content_fallback=False, scope_to_book=True, extra_spoke_fields=_EXTRA_FIELDS)
            logger.info("Kindle annotation sync: %d added, %d edited, %d removed (user=%s book=%s)",
                        len(adds), len(edits), len(gone), user_id, book.abs_id)
        return bool(adds or edits or gone or stale)
