"""Non-destructive, explicitly confirmed repair of unresolved Grimmory EPUB mappings."""

import logging
import tempfile
import zipfile
from pathlib import Path
from typing import Any

from lxml import etree

from src.services.bookorbit_hash_compatibility import _epub_signature
from src.utils.ebook_sources import is_grimmory_source, is_storyteller_filename, local_ebook_filename
from src.utils.provider_ebook_files import ebook_files, grimmory_progress_file, provider_book_detail

logger = logging.getLogger(__name__)

_MAX_XML = 2 * 1024 * 1024


def unresolved_grimmory_mapping(book: Any) -> bool:
    """An explicitly Grimmory-sourced ebook still lacks a stable source ID."""
    return bool(book and is_grimmory_source(getattr(book, "ebook_source", None))
                and getattr(book, "ebook_filename", None)
                and not str(getattr(book, "ebook_source_id", None) or "").strip())


def _xml(archive: zipfile.ZipFile, name: str) -> Any:
    if archive.getinfo(name).file_size > _MAX_XML:
        raise ValueError("EPUB XML is too large")
    raw = archive.read(name)
    root = etree.fromstring(raw, parser=etree.XMLParser(resolve_entities=False, no_network=True))
    if root.getroottree().docinfo.doctype:
        raise ValueError("EPUB XML uses a DTD")
    return root


def _position_signature(path: Path) -> tuple | None:
    """Require identical members except OPF metadata and non-version package attributes.

    Manifest, spine, other package children and all other archive members remain
    part of the signature. ZIP compression and timestamps are not positional data.
    """
    members = _epub_signature(path)
    if members is None:
        return None
    try:
        with zipfile.ZipFile(path) as archive:
            container = _xml(archive, "META-INF/container.xml")
            roots = container.xpath("//*[local-name()='rootfile']/@full-path")
            if len(roots) != 1:
                return None
            opf = roots[0]
            package = _xml(archive, opf)
            if (etree.QName(package).localname != "package"
                    or len(package.xpath("./*[local-name()='spine']")) != 1
                    or len(package.xpath("./*[local-name()='manifest']")) != 1):
                return None
            for node in package.xpath("./*[local-name()='metadata']"):
                package.remove(node)
            for attribute in list(package.attrib):
                if attribute != "version":
                    del package.attrib[attribute]
            for node in package.iter():
                if node.text is not None and not node.text.strip():
                    node.text = None
                if node.tail is not None and not node.tail.strip():
                    node.tail = None
            etree.cleanup_namespaces(package)
            signature = etree.tostring(package, method="c14n")
            return tuple((name, signature if name == opf else digest)
                         for name, digest in members)
    except (OSError, KeyError, ValueError, TypeError, RuntimeError, etree.LxmlError, zipfile.BadZipFile):
        return None


def _version(path: Path) -> tuple:
    stat = path.stat()
    return stat.st_size, stat.st_mtime_ns, stat.st_ino


def relink_candidates(client: Any, query: str) -> list[dict]:
    """Return explicit candidate choices, never an automatic fuzzy selection."""
    if not query.strip():
        return []
    rows = []
    seen = set()
    for book in client.search_books(query.strip()) or []:
        if not isinstance(book, dict):
            continue
        key = str(book.get("id") or "")
        if not key.isascii() or not key.isdecimal() or key in seen:
            continue
        primary = book.get("primaryFile")
        filename = book.get("fileName") or (primary.get("fileName") if isinstance(primary, dict) else None)
        if not isinstance(filename, str) or not filename.lower().endswith(".epub"):
            continue
        seen.add(key)
        rows.append({"id": key, "filename": filename, "title": book.get("title") or filename,
                     "authors": book.get("authors") or ""})
        if len(rows) == 50:
            break
    return rows


def repair_grimmory_mapping(database: Any, parser: Any, client: Any, book: Any,
                            source_id: str, filename: str, *, actor_id: int | None = None) -> tuple[bool, str]:
    """Verify the exact selected primary EPUB and atomically repair its mapping."""
    if not unresolved_grimmory_mapping(book):
        return False, "This mapping no longer has an unresolved Grimmory ebook identity."
    if (is_storyteller_filename(book.ebook_filename) or book.ebook_source_file_id
            or book.status in ("processing", "forging")):
        return False, "This mapping has a pinned file, Storyteller artifact or active processing job. Repair requires separate review."
    if (not source_id.isascii() or not source_id.isdecimal() or not filename.lower().endswith(".epub")
            or parser.hash_method != "content" or not book.kosync_doc_id):
        return False, "A verified content-hash EPUB is required to preserve reading positions."
    try:
        detail = provider_book_detail(client, "Booklore", source_id)
        if not isinstance(detail, dict) or str(detail.get("id")) != source_id:
            return False, "The selected Grimmory ebook could not be verified. Check your connection and access."
        selected = grimmory_progress_file(detail, filename)
        if not selected or not selected["primary"] or len([
            row for row in ebook_files(detail, "Booklore") if row["filename"].lower().endswith(".epub")
        ]) != 1:
            return False, "The selected entry does not identify one unambiguous primary EPUB."
        canonical = Path(parser.resolve_book_path(local_ebook_filename(book)))
        before = _version(canonical)
        if parser.get_kosync_content_id(canonical) != book.kosync_doc_id:
            return False, "The existing local EPUB does not match the stored KoSync identity; safe repair cannot be established."
        signature = _position_signature(canonical)
        if signature is None:
            return False, "The original EPUB is unavailable or cannot be verified."
        with tempfile.TemporaryDirectory(prefix="grimmory-relink-") as directory:
            # The provider helper has already validated the selected basename.
            target = Path(directory) / filename
            if not client.download_ebook_to_path(source_id, filename, target, ebook_file_id=selected["id"]):
                return False, "The selected EPUB could not be downloaded. Retry when Grimmory is reachable."
            candidate_before = _version(target)
            remote_hash = parser.get_kosync_content_id(target)
            if not remote_hash or _position_signature(target) != signature:
                return False, "The EPUB content or position structure differs; reprocessing would be required. No mapping was changed."
            if _version(target) != candidate_before or _version(canonical) != before:
                return False, "An ebook changed during verification. Retry the repair."
        if not database.relink_legacy_grimmory_ebook(book, source_id, filename, remote_hash, actor_id=actor_id):
            return False, "The mapping changed or another mapping owns the selected identity. No repair was applied."
        logger.info("Grimmory mapping source id repaired for %s: %s (verified compatible EPUB)", book.abs_id, source_id)
        return True, "Ebook re-linked. Existing alignment, progress, transcript and KoSync links were preserved."
    except (OSError, ValueError, TypeError):
        logger.warning("Grimmory ebook repair could not verify %s", book.abs_id, exc_info=True)
        return False, "The original or selected EPUB could not be verified. No repair was applied."
    except Exception:
        logger.warning("Grimmory ebook repair failed for %s", book.abs_id, exc_info=True)
        return False, "The repair could not finish. Check the logs and retry."
