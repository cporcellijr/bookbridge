"""
Highlights export: each reader's highlights written as one Markdown file per book.

A reader turns it on in My Integrations (``HIGHLIGHTS_EXPORT_ENABLED``) and may
name a folder (``HIGHLIGHTS_EXPORT_FOLDER``, blank = their username). Folders are
always inside the server's export root (``HIGHLIGHTS_EXPORT_DIR``, blank =
``$DATA_DIR/highlights``): a reader cannot point BookBridge at any other path on
the server. To export into an Obsidian vault, mount the vault (or a folder in
it) as the export root.

BookBridge only rewrites the region between its markers in each file, so
anything the reader adds above or below survives. Change detection is the same
per-row version ack the other one-way spokes use (``@markdown``): a book's file
is rewritten when one of its highlights changed or was deleted since the last
export, or when the file is missing. A book renamed in BookBridge gets a new file;
the old one is left alone.

Every highlight the reader has is exported, including books not in the
BookBridge library (named from their KOReader file name).
"""

import logging
import os
import tempfile
from pathlib import Path
from typing import Callable, Optional

from src.services.highlights_markdown import (
    book_document_md5s,
    ordered_highlights,
    render_managed_file,
    safe_filename,
)
from src.utils.user_config import resolve_setting

logger = logging.getLogger(__name__)

SPOKE_DEVICE_KEY = "@markdown"


def export_root() -> Path:
    configured = str(os.environ.get("HIGHLIGHTS_EXPORT_DIR", "") or "").strip()
    if configured:
        return Path(configured)
    return Path(os.environ.get("DATA_DIR", "/data")) / "highlights"


def reader_export_dir(creds: dict, username: str, user_id) -> Optional[Path]:
    """The reader's export folder, or None when the configured folder would
    leave the export root."""
    root = export_root().resolve()
    folder = str(resolve_setting(creds, "HIGHLIGHTS_EXPORT_FOLDER", "") or "").strip()
    if not folder:
        folder = safe_filename(username or "", fallback=f"user-{user_id}")
    target = (root / folder).resolve()
    if target != root and root not in target.parents:
        return None
    return target


def _write_atomic(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".bookbridge-", suffix=".md.tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
        # mkstemp creates 0600; exported notes are meant to be read by other tools.
        # (Reading the umask means setting it, which is unsafe with other threads.)
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


class HighlightsExportSync:
    """Spoke class — one instance per sync service, shared across users."""

    def __init__(self, database_service, display_metadata: Optional[Callable] = None):
        self._db = database_service
        # (book) -> {"display_title", "display_author"}; the web layer passes its
        # dashboard resolver so files are named as the Library names the book.
        self._display_metadata = display_metadata

    # ------------------------------------------------------------------
    # Book grouping and naming
    # ------------------------------------------------------------------

    def _book_for_md5(self, md5: str):
        try:
            doc = self._db.get_kosync_document(md5)
            abs_id = getattr(doc, "linked_abs_id", None) if doc is not None else None
            if abs_id:
                book = self._db.get_book(abs_id)
                if book is not None:
                    return book
            return self._db.get_book_by_kosync_id(md5)
        except Exception:
            return None

    def _title_author(self, book) -> tuple[str, str]:
        title = str(getattr(book, "audio_title", None) or getattr(book, "abs_title", None) or "").strip()
        author = ""
        if self._display_metadata is not None:
            try:
                meta = self._display_metadata(book) or {}
                title = str(meta.get("display_title") or title).strip()
                author = str(meta.get("display_author") or "").strip()
            except Exception as e:
                logger.debug("Highlights export: display metadata failed for %s: %s", getattr(book, "abs_id", "?"), e)
        return title, author

    def _unlinked_title(self, md5: str) -> str:
        try:
            doc = self._db.get_kosync_document(md5)
            filename = str(getattr(doc, "filename", "") or "") if doc is not None else ""
        except Exception:
            filename = ""
        if filename:
            return Path(filename).stem
        return f"Unknown book {md5[:8]}"

    def _book_groups(self, user_id) -> list[dict]:
        """The reader's highlighted documents, gathered per book, in a stable order."""
        groups: dict[str, dict] = {}
        for md5 in sorted(self._db.get_annotation_md5s_for_user(user_id) or []):
            md5 = str(md5 or "").strip().lower()
            if not md5:
                continue
            book = self._book_for_md5(md5)
            if book is not None:
                key = f"book:{book.abs_id}"
                if key not in groups:
                    title, author = self._title_author(book)
                    groups[key] = {
                        "key": key,
                        "title": title,
                        "author": author,
                        "md5s": set(book_document_md5s(self._db, book)),
                    }
                groups[key]["md5s"].add(md5)
            else:
                key = f"doc:{md5}"
                groups[key] = {"key": key, "title": self._unlinked_title(md5), "author": "", "md5s": {md5}}
        return [groups[k] for k in sorted(groups)]

    @staticmethod
    def _assign_filenames(groups: list[dict]) -> None:
        """One file per book; two books with the same title get a short id suffix."""
        seen: dict[str, int] = {}
        for group in groups:
            base = safe_filename(group["title"])
            seen[base.lower()] = seen.get(base.lower(), 0) + 1
        for group in groups:
            base = safe_filename(group["title"])
            if seen[base.lower()] > 1:
                suffix = group["key"].split(":", 1)[1][:8]
                base = f"{base} ({suffix})"
            group["filename"] = f"{base}.md"

    # ------------------------------------------------------------------
    # Sync
    # ------------------------------------------------------------------

    def _export_book(self, user_id, folder: Path, group: dict) -> bool:
        path = folder / group["filename"]
        unacked: dict = {}
        tombstones: list = []
        for md5 in sorted(group["md5s"]):
            unacked.update(self._db.get_unacked_annotation_versions(user_id, md5, SPOKE_DEVICE_KEY) or {})
            tombstones.extend(self._db.get_unacked_annotation_tombstones(user_id, md5, SPOKE_DEVICE_KEY) or [])

        exists = path.exists()
        if exists and not unacked and not tombstones:
            return False

        rows = ordered_highlights(self._db.get_user_annotations_for_md5s(user_id, group["md5s"]))
        if not rows and not exists:
            # Nothing to show and nothing to clean up; remember the deletions.
            if tombstones:
                self._db.ack_annotation_versions(user_id, SPOKE_DEVICE_KEY, deleted_ids=tombstones)
            return False

        existing = path.read_text(encoding="utf-8") if exists else None
        content = render_managed_file(existing, group["title"], group["author"], rows)
        if content != existing:
            _write_atomic(path, content)

        self._db.ack_annotation_versions(
            user_id,
            SPOKE_DEVICE_KEY,
            versions_by_id={row.id: int(row.version or 1) for row in rows},
            deleted_ids=tombstones,
        )
        return True

    def sync_user(self, user_id, creds: dict) -> bool:
        user = None
        try:
            user = self._db.get_user(user_id)
        except Exception:
            pass
        folder = reader_export_dir(creds, getattr(user, "username", "") or "", user_id)
        if folder is None:
            logger.warning(
                "Highlights export skipped for user %s: the folder %r is outside the export folder %s",
                user_id, resolve_setting(creds, "HIGHLIGHTS_EXPORT_FOLDER", ""), export_root(),
            )
            return False

        groups = self._book_groups(user_id)
        self._assign_filenames(groups)
        written = 0
        for group in groups:
            try:
                if self._export_book(user_id, folder, group):
                    written += 1
            except Exception as e:
                logger.error(
                    "Highlights export failed for user %s, %s: %s",
                    user_id, group.get("filename"), e, exc_info=True,
                )
        if written:
            logger.info("Highlights export: wrote %d book file(s) for user %s to %s", written, user_id, folder)
        return written > 0
