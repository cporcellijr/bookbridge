"""Kavita annotation spoke.

Relays hub highlights to Kavita's own annotation store and pulls a reader's Kavita
highlights back into the hub. Kavita anchors a highlight by the elements its selection
starts and ends in (``//body/div[1]/p[7]``, relative to the spine item's body, with
``pageNumber`` = 0-based spine index) plus the selected text, and its server finds the
span the way ``kavita_span`` reproduces. A book takes part only when Kavita's KOReader
hash for its file equals the book's document hash, so both sides read the same file.

Each linked row remembers which Kavita copy it belongs to (reader, chapter and the
chapter's creation time). A row linked to another copy (a different account, server or
a reinstalled Kavita) is relinked instead of being read as deleted there.
"""

import hashlib
import html
import json
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional

from src.api.kavita_client import KavitaClient
from src.services.bookfusion_annotation_sync import BookFusionAnnotationSync
from src.utils.audio_bookmark_sources import AUDIO_BOOKMARK_SOURCES
from src.utils.bookfusion_offsets import BookFusionOffsetMapper, BookFusionOffsetResolver, utf16_len
from src.utils.logging_utils import get_persistent_condition_logger
from src.utils.user_config import resolve_setting

logger = logging.getLogger(__name__)

SPOKE_KEY = "@kavita"
SETTING_KEY = "KAVITA_ANNOTATION_SYNC"
_SERVER_ID_FIELD = "kavita_annotation_id"
_VERSION_FIELD = "kavita_version"
_SYNCED_AT_FIELD = "kavita_synced_at"
_BINDING_FIELD = "kavita_binding"
_PENDING_FIELD = "kavita_pending"
_LINK_COLUMNS = (_SERVER_ID_FIELD, _VERSION_FIELD, _SYNCED_AT_FIELD, _BINDING_FIELD, _PENDING_FIELD)
_MAX_PUSH_PER_BOOK = 50
_STEP = re.compile(r"[A-Za-z][\w-]*(?:\[\d+\])?")
# Kavita climbs out of these when a highlight spans elements (AnnotationHelper.InlineTags).
_INLINE_TAGS = {"em", "strong", "i", "b", "span", "a", "cite"}


def kavita_path(xpointer: str) -> Optional[tuple[int, str]]:
    """A KOReader xpointer as Kavita's ``(pageNumber, element path)``; None if it has no element.

    Mirrors Kavita's own KOReader mapping (DocFragment N = page N-1, path below the body)
    in the form its web reader writes: lowercase tags, every step indexed.
    """
    match = re.match(r"^/body/DocFragment\[(\d+)\]/body/(.+)$", str(xpointer or ""))
    if not match:
        return None
    path = re.sub(r"/text\(\)(?:\[\d+\])?(?:\.\d+)?$", "", match.group(2))
    path = re.sub(r"\.\d+$", "", path)
    steps = path.split("/")
    if not all(_STEP.fullmatch(step) for step in steps):
        return None
    indexed = "/".join((step if "[" in step else f"{step}[1]").lower() for step in steps)
    return int(match.group(1)) - 1, f"//body/{indexed}"


def _block_path(path: str) -> str:
    """``path`` without trailing inline steps (``.../p[3]/em[1]`` -> ``.../p[3]``)."""
    steps = path.split("/")
    while len(steps) > 3 and steps[-1].split("[")[0] in _INLINE_TAGS:
        steps.pop()
    return "/".join(steps)


def _tag(element) -> str:
    tag = getattr(element, "tag", None)
    return tag.rsplit("}", 1)[-1].lower() if isinstance(tag, str) else ""


def kavita_element(mapper: BookFusionOffsetMapper, path: str):
    """The element Kavita resolves for a stored path (``//body/...`` or ``id("x")[/...]``), or None.

    Kavita lowercases the path, and HtmlAgilityPack matches ids case-insensitively.
    """
    path = str(path or "").strip().lower()
    by_id = re.fullmatch(r'id\("([^"]+)"\)((?:/[^/]+)*)', path)
    if by_id:
        base = next((e for e in mapper.body.iter()
                     if isinstance(e.tag, str) and str(e.get("id") or "").lower() == by_id.group(1)), None)
        rest = by_id.group(2).strip("/")
    elif path.startswith("//body"):
        base, rest = mapper.body, path[len("//body"):].strip("/")
    else:
        return None
    if base is None or not rest:
        return base
    if not all(_STEP.fullmatch(step) for step in rest.split("/")):
        return None
    hits = base.xpath("./" + rest)
    return hits[0] if hits else None


def _normalize(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "").strip())


def _to_original(original: str, normalized_pos: int) -> int:
    """Kavita's MapNormalizedPositionToOriginal."""
    if normalized_pos >= len(_normalize(original)):
        return len(original)
    pos, seen = 0, 0
    while pos < len(original) and original[pos].isspace():
        pos += 1
    while pos < len(original) and seen < normalized_pos:
        if original[pos].isspace():
            while pos < len(original) and original[pos].isspace():
                pos += 1
        else:
            pos += 1
        seen += 1
    return pos


def _kavita_text(mapper: BookFusionOffsetMapper, xpath: str, ending_xpath: str):
    """The text Kavita searches for an annotation, and each character's chapter UTF-16 range.

    One element when both paths are equal; otherwise the block elements from start to end,
    joined by blank lines (AnnotationHelper.GetElementsInRange). None if a path is unresolved.
    """
    start = kavita_element(mapper, xpath)
    if xpath == ending_xpath:
        elements = [start] if start is not None else []
    else:
        end = kavita_element(mapper, ending_xpath)
        while start is not None and _tag(start) in _INLINE_TAGS:
            start = start.getparent()
        while end is not None and _tag(end) in _INLINE_TAGS:
            end = end.getparent()
        if start is None or end is None:
            return None
        elements, current = [], start
        while current is not None and current is not end:
            if isinstance(current.tag, str):
                elements.append(current)
            current = current.getnext()
        if current is end:
            elements.append(end)
    if not elements:
        return None
    text, chars = [], []
    for n, element in enumerate(elements):
        if n:
            text.append("\n\n")
            chars.extend([None, None])
        inside = {id(e) for e in element.iter()}
        for span in mapper.spans:
            # A comment's own text is not part of Kavita's InnerText.
            if id(span.text_parent) in inside and isinstance(span.text_parent.tag, str):
                unit = span.start_units
                for char in span.text:
                    width = utf16_len(char)
                    chars.append((unit, unit + width))
                    unit += width
                text.append(span.text)
    return "".join(text), chars


def kavita_span(mapper: BookFusionOffsetMapper, xpath: str, ending_xpath: str,
                selected: str) -> Optional[tuple[int, int]]:
    """The chapter UTF-16 ``(start, end)`` Kavita highlights for an annotation, or None.

    A port of Kavita's AnnotationHelper: whitespace-normalised first match inside the
    annotation's elements.
    shortcut: Python indexes code points where Kavita indexes UTF-16 units, so a selection
    holding astral characters (emoji) can end a character off; port in UTF-16 if that shows up.
    """
    model = _kavita_text(mapper, xpath, ending_xpath)
    needle = _normalize(selected)
    if model is None or not needle:
        return None
    full, chars = model
    found = _normalize(full).find(needle)
    if found < 0:
        return None
    # Kavita ends a single-element highlight by the raw selection length, a multi-element one by the normalised.
    end = found + (len(selected) if xpath == ending_xpath else len(needle))
    window = chars[_to_original(full, found):_to_original(full, end)]
    real = [c for c in window if c is not None]
    return (real[0][0], real[-1][1]) if real else None


def _selection(mapper: BookFusionOffsetMapper, xpath: str, ending_xpath: str,
               start: int, end: int) -> Optional[str]:
    """Kavita's own text for the chapter range ``[start, end)`` within an annotation's elements."""
    model = _kavita_text(mapper, xpath, ending_xpath)
    if model is None:
        return None
    full, chars = model
    inside = [i for i, c in enumerate(chars) if c is not None and start <= c[0] and c[1] <= end]
    return _normalize(full[inside[0]:inside[-1] + 1]) if inside else None


def quill_note(note: str) -> tuple[str, str]:
    """A plain note as Kavita's comment pair: a Quill delta (its editor's format) and HTML."""
    delta = json.dumps({"ops": [{"insert": f"{note}\n"}]}, ensure_ascii=False)
    paragraphs = "".join(f"<p>{html.escape(line) or '<br>'}</p>" for line in note.split("\n"))
    return delta, paragraphs


def _pending_update(note: Optional[str]) -> str:
    """The pending marker for an update that sends ``note``: recovery checks Kavita holds exactly it."""
    return "update:" + hashlib.sha1((note or "").encode("utf-8")).hexdigest()


def plain_note(item: dict) -> Optional[str]:
    """A Kavita annotation's note as plain text (from the Quill delta, else Kavita's own strip)."""
    try:
        ops = json.loads(item.get("comment") or "").get("ops")
        text = "".join(op["insert"] for op in ops if isinstance(op.get("insert"), str))
    except (AttributeError, TypeError, ValueError, KeyError):
        text = item.get("commentPlainText") or ""
    return text.strip() or None


def _utc(value) -> Optional[datetime]:
    try:
        parsed = datetime.fromisoformat(str(value or "").strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return (parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)


def _version(item: dict) -> Optional[int]:
    """Kavita's ``lastModifiedUtc`` in microseconds (moves on every save), or None if unreadable."""
    moment = _utc(item.get("lastModifiedUtc"))
    return int(moment.timestamp()) * 1_000_000 + moment.microsecond if moment else None


class KavitaAnnotationSync:
    """Two-way sync between a reader's Kavita highlights and the hub."""

    def __init__(self, database_service, ebook_parser=None) -> None:
        self._db = database_service
        self._offsets = BookFusionOffsetResolver(ebook_parser) if ebook_parser is not None else None

    @staticmethod
    def _truthy(value) -> bool:
        return str(value or "").strip().lower() in {"true", "1", "yes", "on"}

    def sync_user(self, user_id: int, creds: dict) -> bool:
        """Sync every active Kavita-identical book of one reader; True when anything changed."""
        if self._offsets is None or not self._truthy(resolve_setting(creds, SETTING_KEY, "false")):
            return False
        client = KavitaClient(credentials=creds)
        if not client.is_configured():
            return False
        owner = client.get_own_user_id()
        if owner is None:
            logger.warning("⚠️ Kavita annotation sync: could not identify the Kavita user for user=%s", user_id)
            return False
        changed = False
        for book, chapter in self._candidate_books(user_id, client):
            doc_md5 = str(book.kosync_doc_id).strip().lower()
            filename = book.original_ebook_filename or book.ebook_filename
            try:
                if self._sync_book(user_id, client, owner, chapter, doc_md5, filename, book.abs_id):
                    changed = True
            except Exception as e:
                logger.error("Kavita annotation sync failed for user %s book %s: %s",
                             user_id, book.abs_id, e, exc_info=True)
        return changed

    def _candidate_books(self, user_id: int, client: KavitaClient) -> list:
        linked = self._db.get_linked_abs_ids(user_id)
        linked = set(linked) if linked is not None else None
        out = []
        for book in self._db.get_books_by_status("active") or []:
            if linked is not None and book.abs_id not in linked:
                continue
            doc_md5 = str(getattr(book, "kosync_doc_id", "") or "").strip().lower()
            if not doc_md5 or not (book.original_ebook_filename or book.ebook_filename):
                continue
            chapter = client.find_book_by_koreader_hash(doc_md5)
            if chapter:
                out.append((book, chapter))
        return out

    def _rows(self, user_id: int, doc_md5: str) -> list:
        """The book's highlights, tombstones included; page bookmarks never reach Kavita."""
        return [r for r in self._db.get_user_annotations_for_book(user_id, doc_md5, include_deleted=True)
                if r.pos1 or r.drawer]

    def _sync_book(self, user_id: int, client: KavitaClient, owner: int, chapter: dict,
                   doc_md5: str, filename: str, abs_id: str) -> bool:
        info = client.get_chapter(chapter["id"])
        created = _utc((info or {}).get("createdUtc") or (info or {}).get("created"))
        if info is None or created is None:
            get_persistent_condition_logger().warn(
                logger, f"kavita-chapter:{user_id}:{chapter['id']}",
                "⚠️ Kavita annotation sync: chapter %s details unavailable; skipped (user=%s)",
                chapter["id"], user_id)
            return False
        # Which Kavita copy a link belongs to. The server URL is left out, so a new address keeps the links.
        binding = f"{owner}|{int(chapter['id'])}|{created.isoformat(timespec='microseconds')}"
        stale = [r.id for r in self._rows(user_id, doc_md5)
                 if r.kavita_binding is not None and r.kavita_binding != binding]
        if stale:
            logger.info("🔖 Kavita annotation sync: %d highlight(s) were linked to another Kavita account "
                        "or copy of this book; linking again (user=%s doc=%s)", len(stale), user_id, doc_md5)
            self._db.reset_annotation_spoke_rows(user_id, stale, SPOKE_KEY, _LINK_COLUMNS)
        remote = client.list_annotations(chapter["id"])
        if remote is None:
            return False
        # Other readers' shared annotations are visible too; they are never this reader's.
        own = {int(item["id"]): item for item in remote if int(item["ownerUserId"]) == int(owner)}
        mappers: dict[int, Optional[BookFusionOffsetMapper]] = {}

        def mapper_for(page) -> Optional[BookFusionOffsetMapper]:
            if page not in mappers:
                mappers[page] = self._offsets.mapper_for_chapter(filename, int(page))
            return mappers[page]

        pulled = self._pull(user_id, doc_md5, own, mapper_for, binding)
        target = {"chapterId": int(chapter["id"]), "volumeId": int(info["volumeId"]),
                  "seriesId": int(chapter.get("series_id") or 0), "libraryId": int(chapter.get("library_id") or 0)}
        pushed = self._push(user_id, client, doc_md5, own, target, mapper_for, binding)
        unstamped = {r.id: {_BINDING_FIELD: binding} for r in self._rows(user_id, doc_md5)
                     if r.kavita_annotation_id is not None and r.kavita_binding is None}
        if unstamped:
            self._db.set_annotation_spoke_fields(user_id, unstamped)
        if pulled or pushed:
            logger.info("🔖 Kavita annotation sync user=%s book=%s: pulled=%d pushed=%d",
                        user_id, abs_id, pulled, pushed)
        return bool(pulled or pushed)

    def _pull(self, user_id: int, doc_md5: str, own: dict, mapper_for: Callable, binding: str) -> int:
        """Bring this reader's Kavita changes into the hub; returns how many applied."""
        rows = self._rows(user_id, doc_md5)
        bound = {r.kavita_annotation_id: r for r in rows if r.kavita_annotation_id is not None}
        state = self._db.get_annotation_spoke_state(
            user_id, doc_md5, SPOKE_KEY, server_id_field=_SERVER_ID_FIELD, version_field=_VERSION_FIELD)
        pending = {int(c["_id"]) for c in state.get("changes") or []}
        # Only a create we sent to this copy may be matched by place: its reply may have been lost.
        attempted = [r for r in rows if r.kavita_annotation_id is None
                     and r.kavita_pending == "create" and r.kavita_binding == binding]
        adds, edits, links, unlinked = [], [], {}, []
        for remote_id, item in own.items():
            version = _version(item)
            if version is None:
                continue
            row = bound.get(remote_id)
            if row is not None:
                if str(row.kavita_pending or "").startswith("update:"):
                    if row.kavita_pending == _pending_update(plain_note(item)):
                        # Kavita holds the note we sent: our update landed though its reply did not.
                        links[row.id] = {_VERSION_FIELD: version, _PENDING_FIELD: None}
                        continue
                    # Our update did not land; any newer Kavita revision is a reader edit.
                    links[row.id] = {_PENDING_FIELD: None}
                if row.kavita_version == version or (row.deleted and row.source_device in AUDIO_BOOKMARK_SOURCES):
                    continue  # unchanged, or a dismissed audiobook-bookmark copy the push removes
                entry = self._remote_entry(item, mapper_for, None if row.deleted else row)
                if entry is None:
                    logger.debug("Kavita annotation %s: anchor not found in the book, skipped", remote_id)
                    continue
                if row.deleted:
                    # Devices dropped the old row; a new one reaches them as an ordinary add.
                    logger.info("🔖 Kavita highlight edited after it was deleted here; restoring it as a new "
                                "highlight (user=%s doc=%s kavita_id=%s)", user_id, doc_md5, remote_id)
                    unlinked.append(row.id)
                    adds.append(entry)
                    continue
                if row.id in pending:
                    logger.info("🔖 Kavita highlight changed on both sides; keeping Kavita's version "
                                "(user=%s doc=%s kavita_id=%s)", user_id, doc_md5, remote_id)
                edits.append(entry)
                continue
            entry = self._remote_entry(item, mapper_for, None)
            if entry is None:
                logger.debug("Kavita annotation %s: anchor not found in the book, skipped", remote_id)
                continue
            match = self._same_place(entry, attempted, mapper_for)
            if match is not None:
                links[match.id] = {_SERVER_ID_FIELD: remote_id, _VERSION_FIELD: version, _PENDING_FIELD: None}
                attempted.remove(match)
                continue
            adds.append(entry)
        gone = sorted(rid for rid, r in bound.items() if not r.deleted and rid not in own)
        if unlinked:
            self._db.reset_annotation_spoke_rows(user_id, unlinked, SPOKE_KEY, _LINK_COLUMNS)
        if links:
            self._db.set_annotation_spoke_fields(user_id, links)
        existing = self._db.get_user_annotations_for_book(user_id, doc_md5, include_deleted=True)
        taken = {r.ann_key for r in existing} | {r.datetime for r in existing}
        for entry in adds:
            entry["datetime"] = self._free_datetime(entry["datetime"], entry["pos0"], taken)
        # Kavita's anchor is element + text, so a pulled xpointer is a projection: never let it
        # rewrite a row's identity (see BookFusion's spoke for the tombstone loop that causes).
        self._db.apply_spoke_annotations(
            user_id, doc_md5, SPOKE_KEY, adds, edits, [{"serverId": rid} for rid in gone],
            server_id_field=_SERVER_ID_FIELD, version_field=_VERSION_FIELD, synced_at_field=_SYNCED_AT_FIELD,
            trust_positions=False, content_fallback=False, scope_to_book=True)
        return len(adds) + len(edits) + len(gone)

    def _free_datetime(self, datetime_str: str, pos0: str, taken: set) -> str:
        """``datetime_str``, moved on a second at a time until neither it nor its identity key is in ``taken``.

        Devices match an incoming highlight by a timestamp unique in the book, so a shared second
        could replace another highlight there; two at one place would also share a key.
        """
        moment = datetime.strptime(datetime_str, "%Y-%m-%d %H:%M:%S")
        while True:
            text = moment.strftime("%Y-%m-%d %H:%M:%S")
            key = self._db.compute_annotation_key(text, pos0)
            if key not in taken and text not in taken:
                taken.update((key, text))
                return text
            moment += timedelta(seconds=1)

    @staticmethod
    def _same_place(entry: dict, rows: list, mapper_for: Callable):
        """The one candidate hub highlight covering exactly the same text, or None."""
        page, start, end = entry["_span"]
        mapper = mapper_for(page)
        hits = [r for r in rows
                if r.pos1 and f"/DocFragment[{page + 1}]/" in str(r.pos0 or "")
                and mapper.xpointer_to_offset(r.pos0) == start and mapper.xpointer_to_offset(r.pos1) == end]
        return hits[0] if len(hits) == 1 else None

    def _remote_entry(self, item: dict, mapper_for: Callable, row) -> Optional[dict]:
        try:
            remote_id, page = int(item["id"]), int(item.get("pageNumber"))
        except (KeyError, TypeError, ValueError):
            return None
        mapper = mapper_for(page)
        if mapper is None:
            return None
        span = kavita_span(mapper, item.get("xPath"), item.get("endingXPath") or item.get("xPath"),
                           item.get("selectedText"))
        if span is None:
            return None
        start, end = span
        pos0 = mapper.offset_to_xpointer(start)
        # KOReader's end pointer sits just past the last character, in that character's own node.
        last = re.match(r"^(.*\.)(\d+)$", mapper.offset_to_xpointer(end - 1) or "")
        if not pos0 or not last:
            return None
        created = BookFusionAnnotationSync._ko_datetime_from_iso(item.get("createdUtc"))
        updated = BookFusionAnnotationSync._ko_datetime_from_iso(item.get("lastModifiedUtc"))
        return {
            "serverId": remote_id,
            "version": _version(item),
            "datetime": created,
            "datetime_updated": updated if updated != created else None,
            "pos0": pos0,
            "pos1": f"{last.group(1)}{int(last.group(2)) + 1}",
            # Kavita's colour slots are per-reader palettes; keep the hub's own style.
            "drawer": getattr(row, "drawer", None) or "lighten",
            "color": getattr(row, "color", None),
            "text": mapper.text_between(start, end),
            "note": plain_note(item),
            "chapter": str(item.get("chapterTitle") or "").strip() or None,
            "_span": (page, start, end),
        }

    def _push(self, user_id: int, client: KavitaClient, doc_md5: str, own: dict, target: dict,
              mapper_for: Callable, binding: str) -> int:
        """Send hub changes Kavita hasn't seen; a Kavita copy changed since our last sync is left alone.

        shortcut: Kavita has no revision precondition, so a note saved in Kavita between our
        list read and our write can still be overwritten; needs a Kavita API change to close.
        """
        state = self._db.get_annotation_spoke_state(
            user_id, doc_md5, SPOKE_KEY, server_id_field=_SERVER_ID_FIELD, version_field=_VERSION_FIELD)
        rows = {r.id: r for r in self._rows(user_id, doc_md5)}
        done, acks, tombstones, server_ids, versions = [], {}, [], {}, {}
        sent = 0
        for tombstone in state.get("pending_deletes") or []:
            if sent >= _MAX_PUSH_PER_BOOK:
                break
            local_id, remote_id = int(tombstone["_id"]), int(tombstone["serverId"])
            row, remote = rows.get(local_id), own.get(remote_id)
            if remote is None:
                tombstones.append(local_id)
                continue
            # A dismissed audiobook-bookmark copy always goes; anything else only if Kavita's copy is unchanged.
            generated = row is not None and row.source_device in AUDIO_BOOKMARK_SOURCES
            unchanged = row is not None and row.kavita_version is not None and _version(remote) == row.kavita_version
            if (generated or unchanged) and client.delete_annotation(remote_id):
                tombstones.append(local_id)
                sent += 1
        for entry in state.get("changes") or []:
            if sent >= _MAX_PUSH_PER_BOOK:
                break
            local_id, remote_id = int(entry["_id"]), entry.get("_spoke_server_id")
            note = str(entry.get("note") or "")
            comment, comment_html = quill_note(note) if note else ("", "")
            if remote_id:
                stored = own.get(int(remote_id))
                if stored is None or entry.get("_spoke_version") is None or _version(stored) != entry["_spoke_version"]:
                    continue
                if plain_note(stored) != (note or None):
                    self._db.set_annotation_spoke_fields(user_id, {local_id: {_PENDING_FIELD: _pending_update(note or None)}})
                    updated = client.update_annotation({**stored, "comment": comment, "commentHtml": comment_html})
                    if updated is None or _version(updated) is None:
                        continue
                    versions[local_id] = _version(updated)
                    sent += 1
                done.append(local_id)
                acks[local_id] = entry["version"]
                continue
            dto = self._create_dto(entry, mapper_for)
            if dto is None:
                get_persistent_condition_logger().warn(
                    logger, f"kavita-anchor:{user_id}:{doc_md5}:{local_id}",
                    "🧭 Kavita highlight skipped: anchor unavailable (user=%s doc=%s key=%s)",
                    user_id, doc_md5, local_id, level=logging.INFO)
                continue
            # Recorded first, so a create whose reply is lost is recognised by place next cycle.
            self._db.set_annotation_spoke_fields(user_id, {local_id: {_PENDING_FIELD: "create", _BINDING_FIELD: binding}})
            created = client.create_annotation({**dto, **target, "comment": comment, "commentHtml": comment_html})
            if created is None or _version(created) is None:
                continue
            done.append(local_id)
            acks[local_id] = entry["version"]
            server_ids[local_id] = int(created["id"])
            versions[local_id] = _version(created)
            sent += 1
        if done or tombstones:
            self._db.mark_spoke_annotations_uploaded(
                user_id, SPOKE_KEY, done, tombstone_ids=tombstones,
                server_id_field=_SERVER_ID_FIELD, version_field=_VERSION_FIELD,
                synced_at_field=_SYNCED_AT_FIELD, server_ids_by_annotation_id=server_ids,
                versions_by_annotation_id=versions, acked_versions_by_annotation_id=acks)
        if done:
            self._db.set_annotation_spoke_fields(user_id, {local_id: {_PENDING_FIELD: None} for local_id in done})
        return sent

    @staticmethod
    def _create_dto(entry: dict, mapper_for: Callable) -> Optional[dict]:
        """Kavita's create payload for a hub highlight, or None unless Kavita would show exactly this text."""
        start_path, end_path = kavita_path(entry.get("pos0")), kavita_path(entry.get("pos1"))
        if start_path is None or end_path is None or start_path[0] != end_path[0]:
            return None
        mapper = mapper_for(start_path[0])
        if mapper is None:
            return None
        start, end = mapper.xpointer_to_offset(entry["pos0"]), mapper.xpointer_to_offset(entry["pos1"])
        if start is None or end is None or end <= start:
            return None
        text = mapper.text_between(start, end)
        start += utf16_len(text[:len(text) - len(text.lstrip())])
        end -= utf16_len(text[len(text.rstrip()):])
        candidates = [(start_path[1], end_path[1]), (_block_path(start_path[1]), _block_path(end_path[1]))]
        for xpath, ending_xpath in dict.fromkeys(candidates):
            selected = _selection(mapper, xpath, ending_xpath, start, end)
            if selected and kavita_span(mapper, xpath, ending_xpath, selected) == (start, end):
                return {
                    "id": 0, "xPath": xpath, "endingXPath": ending_xpath, "selectedText": selected,
                    "highlightCount": len(selected), "pageNumber": start_path[0], "selectedSlotIndex": 0,
                    "containsSpoiler": False, "chapterTitle": "", "context": "", "likes": [],
                    "seriesName": "", "libraryName": "", "ownerUserId": 0, "ownerUsername": "",
                }
        return None
