"""Conservative, local proof of position compatibility for BookOrbit siblings."""

import hashlib
import logging
import zipfile
from pathlib import Path
from typing import Optional

_MAX_EPUB_BYTES = 256 * 1024 * 1024
logger = logging.getLogger(__name__)


def _epub_signature(path: Path) -> Optional[tuple]:
    """Fingerprint every uncompressed member, including the OPF and spine.

    ZIP compression and timestamps may change the KOReader partial MD5 without
    changing any reading content. Metadata or markup changes are NOT assumed
    safe, even if a file ID or a text-only digest is unchanged.
    """
    try:
        if path.suffix.lower() != ".epub" or path.stat().st_size > _MAX_EPUB_BYTES:
            return None
        with zipfile.ZipFile(path) as archive:
            files = [info for info in archive.infolist() if not info.is_dir()]
            names = {info.filename for info in files}
            if (len(names) != len(files) or "META-INF/container.xml" not in names
                    or "mimetype" not in names
                    or sum(info.file_size for info in files) > _MAX_EPUB_BYTES):
                return None
            if archive.read("mimetype") != b"application/epub+zip":
                return None
            result = []
            for info in sorted(files, key=lambda f: f.filename):
                digest = hashlib.sha256()
                with archive.open(info) as source:
                    for chunk in iter(lambda: source.read(65536), b""):
                        digest.update(chunk)
                result.append((info.filename, digest.hexdigest()))
            return tuple(result)
    except (OSError, ValueError, RuntimeError, NotImplementedError, zipfile.BadZipFile):
        return None


def compatible_epub_copies(parser, canonical_filename: str, filenames: set[str],
                           doc_hash: str, *,
                           candidate: Optional[tuple[Path, str]] = None) -> bool:
    """Prove ``doc_hash`` names bytes position-equivalent to the canonical file.

    The canonical file (``book.ebook_filename``) is what the bridge reads
    positions against, so it is the only reference. Older hashes of the same
    book are not required to have surviving bytes: BookOrbit rewrites files in
    place on the shared mount, and its own KOReader resolver treats only the
    current hash as progress-compatible. Only background workers call this.
    Missing files, non-EPUBs, changed archive members and hash methods other
    than content are unproven. When publishing a managed download, also check
    the exact artifact being served.
    """
    if not canonical_filename or not doc_hash or parser.hash_method != "content":
        return False
    try:
        canonical = Path(parser.resolve_book_path(canonical_filename))
    except (OSError, TypeError, ValueError):
        return False
    paths = set()
    for name in filenames:
        if not name:
            continue
        for resolve in (parser.cached_book_path, parser.resolve_book_path):
            try:
                found = resolve(name)
                if found:
                    paths.add(Path(found))
            except (OSError, TypeError, ValueError):
                continue

    def inspect(path):
        try:
            before = path.stat()
            content_hash = parser.get_kosync_content_id(path)
            signature = _epub_signature(path)
            after = path.stat()
            if (before.st_size, before.st_mtime_ns, before.st_ino) != (
                    after.st_size, after.st_mtime_ns, after.st_ino):
                return None, None
            return content_hash, signature
        except (OSError, TypeError, ValueError):
            return None, None

    canonical_hash, canonical_signature = inspect(canonical)
    if not canonical_hash or canonical_signature is None:
        return False
    if candidate:
        candidate_path, candidate_hash = candidate
        return (candidate_hash == doc_hash
                and inspect(candidate_path) == (doc_hash, canonical_signature))
    if canonical_hash == doc_hash:
        return True
    return any(inspect(path) == (doc_hash, canonical_signature) for path in paths - {canonical})


def reader_bookorbit_ebook_id(database, book, user_id: int) -> Optional[str]:
    """Resolve BookOrbit identity without borrowing another reader's link."""
    link = database.get_user_bookorbit_link(user_id, book.abs_id)
    if isinstance(link, dict) and link.get("ebook_id"):
        return str(link["ebook_id"])
    if (str(book.ebook_source or "").lower() == "bookorbit"
            and not database.has_user_bookorbit_link(book.abs_id)):
        return str(book.ebook_source_id) if book.ebook_source_id else None
    return None


def adopt_compatible_bookorbit_sibling(database, parser, client, book, user_id: int,
                                      ebook_id: str, doc_hash: str, file_id: Optional[str],
                                      filename: str, *, artifact: Optional[Path] = None) -> bool:
    """Check a reader's exact current file and EPUB bytes before guarded adoption."""
    if not book.kosync_doc_id or not filename:
        return False
    if (str(book.ebook_source_file_id) != file_id if book.ebook_source_file_id
            else book.original_ebook_filename != filename):
        logger.info("BookOrbit sibling %s not linked: mapping does not identify the same file", doc_hash)
        return False

    doc = database.get_kosync_document(doc_hash)
    if (doc and (doc.linked_abs_id or doc.user_id not in (None, user_id))
            or database.get_book_by_kosync_id(doc_hash)
            or database.kosync_document_has_other_user_progress(doc_hash, user_id)):
        logger.info("BookOrbit sibling %s not linked: hash already owned", doc_hash)
        return False
    siblings = database.get_kosync_documents_for_book(book.abs_id)
    hashes = {book.kosync_doc_id, *(row.document_hash for row in siblings)}
    names = {filename, book.original_ebook_filename, book.ebook_filename,
             *(row.filename for row in siblings)}
    if doc:
        names.add(doc.filename)
    try:
        candidate = (artifact, doc_hash) if artifact is not None else None
        if not compatible_epub_copies(parser, book.ebook_filename, names, doc_hash,
                                      candidate=candidate):
            logger.info("BookOrbit sibling %s not linked: position compatibility unproven", doc_hash)
            return False
        if file_id is None:
            # Legacy mapping: use its exact original filename only when the
            # current detail identifies one such file.
            detail = client.get_book_detail(ebook_id, force=True, strict=True)
            if not detail or (detail.get("id") is not None and str(detail["id"]) != ebook_id):
                return False
            files = [row for row in client.ebook_hash_files(detail) if row["filename"] == filename]
            if len(files) != 1:
                return False
            file_id = str(files[0]["fileId"])
        entries = client.cached_manifest_hash_entries(doc_hash)
        if len({str(entry[0]) for entry in entries} | {ebook_id}) > 1:
            return False
        match = client.confirm_ebook_hash_match({"id": ebook_id, "fileId": file_id}, doc_hash)
        if (not isinstance(match, dict) or str(match.get("id")) != ebook_id
                or str(match.get("fileId")) != file_id or match.get("fileHash") != doc_hash.lower()
                or match.get("filename") != filename):
            logger.info("BookOrbit sibling %s not linked: current file/hash not confirmed", doc_hash)
            return False
        if database.adopt_bookorbit_sibling_hash(doc_hash, book, user_id, ebook_id, file_id,
                                                filename, hashes):
            logger.info("KOSync: %s linked as BookOrbit sibling of %s (book %s file %s)",
                        doc_hash, book.abs_id, ebook_id, file_id)
            return True
        logger.info("BookOrbit sibling %s not linked: mapping or hash ownership changed", doc_hash)
    except Exception:
        logger.info("BookOrbit sibling %s not linked: compatibility or confirmation failed",
                    doc_hash, exc_info=True)
    return False
