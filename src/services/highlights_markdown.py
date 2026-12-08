"""
Highlights as Markdown: the one formatter behind the book page's highlight list,
its Markdown download, and the per-reader Markdown export.

Rows are canonical ``KoreaderAnnotation`` rows from the annotation hub. A book
can be read from more than one file, and each file has its own KOSync hash, so
book-level views gather the rows of every hash linked to the book
(``book_document_md5s``).

Order follows the book, not the order highlights were made: KOReader xpointers
are compared element by element (``DocFragment[7]/body/p[3]/text().42``), which
is document order whenever two highlights share a path shape and close to it
otherwise. Highlights without an xpointer (PDFs) sort after, by page.
"""

import re
from typing import Iterable, Optional

from src.utils.audio_bookmark_sources import AUDIO_BOOKMARK_SOURCES

# Hardcover's private notes and the Markdown export both keep the user's own
# text around a block BookBridge rewrites; these are the export's markers.
MANAGED_START = "<!-- BookBridge highlights: start -->"
MANAGED_END = "<!-- BookBridge highlights: end -->"

DRAWER_LABELS = {
    "lighten": "",  # the ordinary highlight: no label needed
    "underscore": "underline",
    "strikeout": "strikethrough",
    "invert": "inverted",
}

_XPOINTER_SEGMENT = re.compile(r"/[^/\[]+(?:\[(\d+)\])?")
_UNSAFE_FILENAME = re.compile(r'[\\/:*?"<>|\x00-\x1f\x7f]+')
_MARKDOWN_SPECIAL = re.compile(r"([\\`*_{}\[\]()#+=.!|>~-])")


def _escape_inline(text: str) -> str:
    """Keep reader-supplied labels and metadata as literal Markdown text."""
    text = " ".join(text.split()).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return _MARKDOWN_SPECIAL.sub(r"\\\1", text)


def splice_managed_block(existing: Optional[str], block: str, start: str, end: str) -> str:
    """Insert or replace the region between ``start`` and ``end`` in ``existing``.

    An empty ``block`` removes the managed region. With no markers yet, the
    block is appended.
    """
    existing = existing or ""
    managed = f"{start}\n{block}\n{end}" if block.strip() else ""
    start_at = existing.find(start)
    end_at = existing.find(end)
    if start_at != -1 and end_at != -1 and end_at > start_at:
        pre = existing[:start_at].rstrip()
        post = existing[end_at + len(end):].lstrip()
        return "\n\n".join(p for p in (pre, managed, post) if p)
    if not managed:
        return existing
    if existing.strip():
        return existing.rstrip() + "\n\n" + managed
    return managed


def book_document_md5s(database_service, book) -> list[str]:
    """Every KOSync document hash a book is read from."""
    md5s = set()
    primary = str(getattr(book, "kosync_doc_id", "") or "").strip().lower()
    if primary:
        md5s.add(primary)
    try:
        for doc in database_service.get_kosync_documents_for_book(book.abs_id) or []:
            doc_hash = str(getattr(doc, "document_hash", "") or "").strip().lower()
            if doc_hash:
                md5s.add(doc_hash)
    except Exception:
        pass
    return sorted(md5s)


def position_sort_key(row) -> tuple:
    """Sort key placing highlights in reading order (see module docstring)."""
    when = str(getattr(row, "datetime", "") or "")
    pos = str(getattr(row, "pos0", "") or "")
    if pos.startswith("/"):
        path, dot, offset = pos.rpartition(".")
        if not dot or not offset.isdigit():
            path, offset = pos, "0"
        indices = tuple(int(index) if index else 1 for index in _XPOINTER_SEGMENT.findall(path))
        return (0, indices, int(offset), when)
    pageno = getattr(row, "pageno", None)
    return (1, (int(pageno) if isinstance(pageno, int) else 0,), 0, when)


def _is_exportable(row) -> bool:
    """A highlight or note the reader made: not a page bookmark (dog-ear: a position
    with no range or style) and not a highlight generated from an audiobook bookmark
    (the same rule Hardcover follows: a listening bookmark is not a quote the reader chose)."""
    if not getattr(row, "pos1", None) and not getattr(row, "drawer", None):
        return False
    if getattr(row, "source_device", None) in AUDIO_BOOKMARK_SOURCES:
        return False
    return bool(str(getattr(row, "text", "") or "").strip() or str(getattr(row, "note", "") or "").strip())


def ordered_highlights(rows: Iterable) -> list:
    """The reader's live highlights and notes, in reading order."""
    live = [r for r in rows or [] if not getattr(r, "deleted", False) and _is_exportable(r)]
    return sorted(live, key=position_sort_key)


def _meta_parts(row) -> list[str]:
    parts = []
    if getattr(row, "pageno", None):
        parts.append(f"p. {row.pageno}")
    color = str(getattr(row, "color", "") or "").strip().lower()
    if color:
        parts.append(color)
    style = DRAWER_LABELS.get(str(getattr(row, "drawer", "") or "").strip().lower(), "")
    if style:
        parts.append(style)
    when = str(getattr(row, "datetime", "") or "")[:10]
    if when:
        parts.append(when)
    return parts


def highlight_groups(rows: Iterable) -> list[dict]:
    """Highlights in reading order, grouped by consecutive chapter, for templates."""
    groups: list[dict] = []
    for row in ordered_highlights(rows):
        chapter = str(getattr(row, "chapter", "") or "").strip()
        if not groups or groups[-1]["chapter"] != chapter:
            groups.append({"chapter": chapter, "entries": []})
        groups[-1]["entries"].append({
            "text": str(row.text or "").strip(),
            "note": str(row.note or "").strip(),
            "meta": " · ".join(_meta_parts(row)),
        })
    return groups


def _quote(text: str) -> str:
    lines = [line.rstrip() for line in text.splitlines()]
    return "\n".join(f"> {_escape_inline(line)}" if line else ">" for line in lines)


def _note(text: str) -> str:
    lines = [_escape_inline(line.rstrip()) for line in text.splitlines() if line.strip()]
    return "**Note:** " + "  \n".join(lines)


def render_highlights(rows: Iterable) -> str:
    """The highlights of one book as Markdown, chapter headings included."""
    sections = []
    for group in highlight_groups(rows):
        parts = []
        if group["chapter"]:
            parts.append(f"## {_escape_inline(group['chapter'])}")
        for item in group["entries"]:
            entry = []
            if item["text"]:
                entry.append(_quote(item["text"]))
            if item["note"]:
                entry.append(_note(item["note"]))
            if item["meta"]:
                entry.append(f"*{_escape_inline(item['meta'])}*")
            parts.append("\n\n".join(entry))
        sections.append("\n\n".join(parts))
    return "\n\n".join(sections)


def document_header(title: str, author: str = "") -> str:
    header = f"# {_escape_inline(title or 'Untitled')}"
    if author:
        header += f"\n\n*{_escape_inline(author)}*"
    return header


def render_document(title: str, author: str, rows: Iterable) -> str:
    """A standalone Markdown document of one book's highlights (the download)."""
    body = render_highlights(rows)
    parts = [document_header(title, author), body or "*No highlights yet.*"]
    return "\n\n".join(parts) + "\n"


def render_managed_file(existing: Optional[str], title: str, author: str, rows: Iterable) -> str:
    """The export file: a new file gets a header, an existing one keeps everything
    outside BookBridge's markers."""
    block = render_highlights(rows)
    managed = f"{MANAGED_START}\n{block}\n{MANAGED_END}" if block else ""
    if existing is None:
        header = document_header(title, author)
        return f"{header}\n\n{managed}\n" if managed else f"{header}\n"

    starts = list(re.finditer(rf"^{re.escape(MANAGED_START)}(?=\r?$)", existing, re.MULTILINE))
    ends = list(re.finditer(rf"^{re.escape(MANAGED_END)}(?=\r?$)", existing, re.MULTILINE))
    if starts or ends:
        if len(starts) != 1 or len(ends) != 1 or starts[0].end() >= ends[0].start():
            raise ValueError("Highlights export markers are incomplete or ambiguous")
        newline = "\r\n" if existing.startswith("\r\n", starts[0].end()) else "\n"
        return existing[:starts[0].start()] + managed.replace("\n", newline) + existing[ends[0].end():]
    if not managed:
        return existing
    newline = "\r\n" if "\r\n" in existing else "\n"
    separator = newline if existing.endswith("\n") else newline * 2
    return existing + separator + managed.replace("\n", newline) + newline


def safe_filename(name: str, fallback: str = "Untitled", max_length: int = 180) -> str:
    """A file name safe on Linux, macOS and Windows shares (no extension)."""
    cleaned = _UNSAFE_FILENAME.sub(" ", str(name or ""))
    cleaned = re.sub(r"\s+", " ", cleaned).strip().strip(".").strip()
    cleaned = cleaned.encode("utf-8", errors="ignore")[:max_length].decode("utf-8", errors="ignore").rstrip(" .")
    if re.match(r"^(?:CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])(?:\.|$)", cleaned, re.IGNORECASE):
        cleaned = f"_{cleaned}"
    return cleaned or fallback
