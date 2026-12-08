"""
Highlights export: each reader's highlights written as one Markdown file per book.

A reader turns it on in My Integrations (``HIGHLIGHTS_EXPORT_ENABLED``) and may
name a subfolder (``HIGHLIGHTS_EXPORT_FOLDER``) within their own folder. The
server's export root is ``HIGHLIGHTS_EXPORT_DIR`` or ``$DATA_DIR/highlights``.

BookBridge only rewrites the region between its markers in each file, preserving
all text outside it. Files are checked against the current rendered highlights.

Every highlight the reader has is exported, including books not in the
BookBridge library (named from their KOReader file name).
"""

import hashlib
import logging
import os
import stat
import tempfile
from pathlib import Path, PureWindowsPath
from typing import Callable, Optional

from src.services.highlights_markdown import (
    book_document_md5s,
    ordered_highlights,
    render_managed_file,
    safe_filename,
)
from src.utils.user_config import resolve_setting

logger = logging.getLogger(__name__)


def export_root() -> Path:
    """Return the server's configured export root or the data-directory default."""
    configured = str(os.environ.get("HIGHLIGHTS_EXPORT_DIR", "") or "").strip()
    if configured:
        return Path(configured)
    return Path(os.environ.get("DATA_DIR", "/data")) / "highlights"


def reader_export_dir(creds: dict, user_id: int) -> Optional[Path]:
    """Resolve an optional subfolder within the reader's export directory."""
    root = export_root().resolve()
    reader = root / f"user-{user_id}"
    folder = str(resolve_setting(creds, "HIGHLIGHTS_EXPORT_FOLDER", "") or "").strip()
    relative = Path(folder.replace("\\", "/"))
    if relative.anchor or PureWindowsPath(folder).anchor or ".." in relative.parts:
        return None
    target = reader / relative
    return target if target.resolve() == target else None


def _write_atomic(path: Path, content: str, mode: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".bookbridge-", suffix=".md.tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
        os.chmod(tmp, mode)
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
        # (book) -> {"display_title", "display_author"}.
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
    def _assign_filenames(groups: list[dict], folder: Path) -> None:
        """Use a stable identity suffix and retain an existing name after a rename."""
        for group in groups:
            identity = group["key"]
            suffix = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:16]
            existing = next((p for p in folder.glob(f"* ({suffix}).md") if p.is_file() and not p.is_symlink()), None)
            base = existing.stem if existing else f"{safe_filename(group['title'], max_length=160)} ({suffix})"
            group["filename"] = f"{base}.md"

    # ------------------------------------------------------------------
    # Sync
    # ------------------------------------------------------------------

    def _export_book(self, user_id, folder: Path, group: dict) -> bool:
        path = folder / group["filename"]
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise OSError(f"refusing non-regular export destination: {path}")
        exists = path.exists()

        rows = ordered_highlights(self._db.get_user_annotations_for_md5s(user_id, group["md5s"]))
        if not rows and not exists:
            return False

        mode = 0o644
        if exists:
            with path.open("r", encoding="utf-8", newline="") as handle:
                existing = handle.read()
                mode = stat.S_IMODE(os.fstat(handle.fileno()).st_mode)
        else:
            existing = None
        content = render_managed_file(existing, group["title"], group["author"], rows)
        if content == existing:
            return False
        _write_atomic(path, content, mode)
        return True

    def sync_user(self, user_id, creds: dict) -> bool:
        folder = reader_export_dir(creds, user_id)
        if folder is None:
            logger.warning(
                "Highlights export skipped for user %s: invalid subfolder %r under %s",
                user_id, resolve_setting(creds, "HIGHLIGHTS_EXPORT_FOLDER", ""), export_root(),
            )
            return False

        groups = self._book_groups(user_id)
        self._assign_filenames(groups, folder)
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
