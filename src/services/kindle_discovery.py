"""Find which of a reader's Send-to-Kindle documents are which BookBridge books.

A document is linked only when its title (and author, when both sides name one)
matches exactly one of the reader's books AND its downloaded text and that book's
EPUB contain each other. A title match the text cannot confirm, or that more than
one book confirms, becomes a suggestion for the reader. Documents already linked,
suggested or dismissed are left alone; a document that could not be downloaded is
skipped and tried again on the next run.
"""

import logging
import math
import os
import re
import shutil
import threading
from pathlib import Path
from typing import Optional

from src.api.kindle_client import KindleClient, KindleError, KindleRateLimited
from src.services.map_quality import transcript_text_overlap
from src.utils.mobi_text import mobi_html, plain_text_map
from src.utils.string_utils import author_match_floor, calculate_similarity, clean_book_title, same_volume
from src.utils.user_config import resolve_setting

logger = logging.getLogger(__name__)

TITLE_MATCH_MIN = 0.85
TEXT_OVERLAP_MIN = 0.5
# Fewer words than this on either side is too little text to judge a match by.
TEXT_TOKENS_MIN = 1000
# Amazon downloads per run; the rest are picked up by the next run.
MAX_DOWNLOADS_PER_RUN = 20

_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_EBOOK_EXT_RE = re.compile(r"\.(epub|mobi|azw3?|kfx|pdf|txt|docx?|rtf|html?)\s*$", re.IGNORECASE)
_AUTHOR_SPLIT_RE = re.compile(r"\s*(?:&|;|\band\b)\s*", re.IGNORECASE)
_guard = threading.Lock()
_running: set = set()
_last_result: dict = {}


def _user_cache_root(user_id: int) -> Path:
    if type(user_id) is not int or user_id < 0:
        raise ValueError("invalid Kindle cache owner")
    return Path(os.environ.get("DATA_DIR", "/data")) / "kindle" / str(user_id)


def kindle_cache_dir(user_id: int, device_serial: str) -> Path:
    """Where downloaded documents for one reader's connected Kindle device are kept."""
    if not _ID_RE.match(device_serial or ""):
        raise ValueError("invalid Kindle device serial")
    return _user_cache_root(user_id) / device_serial


def connected_device(database_service, user_id: int) -> Optional[dict]:
    """This reader's Kindle device credentials, or None unless Kindle is on and connected."""
    creds = database_service.get_user_credentials(user_id) or {}
    enabled = str(resolve_setting(creds, "KINDLE_ENABLED", "false") or "").strip().lower()
    device = {
        "adp_token": creds.get("KINDLE_ADP_TOKEN") or "",
        "device_private_key": creds.get("KINDLE_DEVICE_KEY") or "",
        "device_serial": creds.get("KINDLE_DEVICE_SERIAL") or "",
    }
    if enabled not in {"true", "1", "yes", "on"} or not all(device.values()):
        return None
    return device


def forget_device(database_service, user_id: int, device_serial: Optional[str]) -> None:
    """Drop the links and downloaded documents of a reader's former Kindle device."""
    if not device_serial:
        return
    database_service.delete_kindle_links(user_id, device_serial=device_serial)
    if _ID_RE.match(device_serial):
        shutil.rmtree(kindle_cache_dir(user_id, device_serial), ignore_errors=True)


def forget_user(user_id: int) -> None:
    """Remove every downloaded Kindle document of a deleted reader."""
    shutil.rmtree(_user_cache_root(user_id), ignore_errors=True)


def discovery_state(user_id: int) -> dict:
    """``{"running": bool, "result": last result or None}`` for this reader."""
    with _guard:
        return {"running": user_id in _running, "result": _last_result.get(user_id)}


def reserve(user_id: int) -> bool:
    """Mark a run as started for this reader; False when one is already going."""
    with _guard:
        if user_id in _running:
            return False
        _running.add(user_id)
        _last_result.pop(user_id, None)
        return True


def release(user_id: int) -> None:
    """Undo ``reserve`` for a run that never started."""
    with _guard:
        _running.discard(user_id)


def discover(database_service, ebook_parser, user_id: int, reserved: bool = False) -> dict:
    """Run discovery for one reader; a second run while one is going returns ``running``.

    ``reserved`` means the caller already called ``reserve`` for this run.
    """
    if not reserved and not reserve(user_id):
        return {"status": "running"}
    result = {"status": "failed", "message": "Kindle discovery stopped unexpectedly"}
    try:
        result = _discover(database_service, ebook_parser, user_id)
        return result
    finally:
        with _guard:
            _running.discard(user_id)
            _last_result[user_id] = result


def _discover(database_service, ebook_parser, user_id: int) -> dict:
    device = connected_device(database_service, user_id)
    if device is None:
        return {"status": "not_connected"}
    serial = device["device_serial"]
    folder = kindle_cache_dir(user_id, serial)
    dropped = database_service.delete_kindle_links(user_id, keep_device_serial=serial)
    if dropped:
        logger.info("📱 Dropped %d Kindle link(s) from a previously connected device for user %s", dropped, user_id)
    root = _user_cache_root(user_id)
    for other in (root.iterdir() if root.is_dir() else []):
        if other.name != serial:
            shutil.rmtree(other, ignore_errors=True)
    client = KindleClient(device)
    try:
        listing = client.list_documents(allow_recent=True)
    except KindleRateLimited as e:
        logger.info("📱 Kindle discovery deferred for user %s: Amazon allows the next listing in %d s",
                    user_id, math.ceil(e.retry_after))
        return {"status": "deferred", "retry_after": math.ceil(e.retry_after)}
    except KindleError as e:
        logger.warning("📱 Kindle discovery failed for user %s: %s", user_id, e, exc_info=True)
        return {"status": "failed", "message": str(e)}

    known = {link["doc_id"] for link in database_service.get_kindle_links(user_id, serial)}
    books = [b for b in database_service.get_all_books(user_id=user_id) if b.ebook_filename]
    # The EPUB's file name too: ebook-only titles often carry " - Author", and Send to Kindle names the document after the file.
    titles = {book.abs_id: [(t, _title_key(t)) for t in (book.abs_title, book.audio_title,
                                                         os.path.splitext(os.path.basename(book.ebook_filename))[0]) if t]
              for book in books}
    authors: dict = {}
    counts = {"linked": 0, "suggested": 0, "unmatched": 0, "skipped": 0}
    downloads = 0
    for doc in listing["documents"]:
        doc_id = doc.get("doc_id") or ""
        if doc_id in known or not _ID_RE.match(doc_id):
            continue
        candidates = _title_candidates(ebook_parser, doc, books, titles, authors)
        if not candidates:
            counts["unmatched"] += 1
            logger.info("📱 Kindle document %s has no title match among user %s's books", doc_id, user_id)
            continue
        if (connected_device(database_service, user_id) or {}).get("device_serial") != serial:
            logger.info("📱 Kindle discovery for user %s stopped: the Kindle was disconnected", user_id)
            return {"status": "cancelled"}
        text, downloaded = _document_text(client, doc, folder, may_download=downloads < MAX_DOWNLOADS_PER_RUN)
        downloads += downloaded
        if text is None:
            counts["skipped"] += 1
            continue
        confirmed = [book for book in candidates if _text_matches(ebook_parser, book, text)]
        status = "linked" if len(confirmed) == 1 else "suggested"
        chosen = (confirmed or candidates)[0]
        saved = database_service.save_kindle_link(
            user_id, doc_id, chosen.abs_id, serial, status,
            title=doc.get("title") or None, author=", ".join(doc.get("authors") or []) or None,
        )
        if saved is None:
            if (connected_device(database_service, user_id) or {}).get("device_serial") != serial:
                logger.info("📱 Kindle discovery for user %s stopped: the Kindle was disconnected", user_id)
                return {"status": "cancelled"}
            counts["skipped"] += 1
            continue
        counts[saved["status"]] += 1
        logger.info("📱 Kindle document %s %s to '%s' for user %s", doc_id,
                    "linked" if saved["status"] == "linked" else "suggested", chosen.abs_id, user_id)
    _keep_linked_files_only(database_service, user_id, serial, folder)
    return {"status": "done", "complete": listing["complete"], **counts}


def _title_key(title: str) -> str:
    title = _EBOOK_EXT_RE.sub("", title or "").replace("_", " ").replace(".", " ")
    return " ".join(clean_book_title(title).lower().split())


def _last_number(title: str) -> Optional[str]:
    numbers = re.findall(r"\d+", title or "")
    return numbers[-1] if numbers else None


def _same_volume(doc_raw: str, doc_key: str, book_raw: str, book_key: str) -> bool:
    """Same volume after cleaning, and the raw titles' last numbers (which cleaning may drop) agree."""
    a, b = _last_number(_EBOOK_EXT_RE.sub("", doc_raw)), _last_number(book_raw)
    return same_volume(doc_key, book_key) and (a is None or b is None or a == b)


def _name_variants(authors: str) -> list:
    """Each author of an author string, as itself and split at commas ("Last, First" or "A, B")."""
    names = [n for n in _AUTHOR_SPLIT_RE.split(authors or "") if n.strip()]
    return names + [part for n in names if "," in n for part in n.split(",") if part.strip()]


def _authors_agree(doc_authors: list, book_author: str) -> bool:
    book_names = _name_variants(book_author)
    return any(calculate_similarity(doc_name, book_name) >= author_match_floor()
               for doc_name in doc_authors if doc_name for book_name in book_names)


def _title_candidates(ebook_parser, doc: dict, books: list, titles: dict, authors: dict) -> list:
    """The reader's books whose title matches the document, best first; author must not disagree.

    ``titles`` maps abs_id to the book's ``(title, title key)`` pairs; ``authors``
    memoizes EPUB authors for the run.
    """
    doc_raw = doc.get("title") or ""
    doc_key = _title_key(doc_raw)
    if not doc_key:
        return []
    scored = []
    for book in books:
        score = max((calculate_similarity(doc_key, key) for raw, key in titles[book.abs_id]
                     if key and _same_volume(doc_raw, doc_key, raw, key)), default=0.0)
        if score >= TITLE_MATCH_MIN:
            scored.append((score, book))
    scored.sort(key=lambda pair: pair[0], reverse=True)
    doc_authors = [a for a in (doc.get("authors") or []) if a]
    candidates = []
    for _score, book in scored:
        if doc_authors:
            if book.abs_id not in authors:
                authors[book.abs_id] = (ebook_parser.get_book_metadata(book.ebook_filename) or {}).get("author") or ""
            if authors[book.abs_id] and not _authors_agree(doc_authors, authors[book.abs_id]):
                continue
        candidates.append(book)
    return candidates


def cached_document(user_id: int, device_serial: str, doc_id: str) -> Optional[Path]:
    """The newest downloaded copy of a document for this reader's device, if any."""
    files = _cached_file(kindle_cache_dir(user_id, device_serial), doc_id)
    return max(files, key=lambda f: f.stat().st_mtime_ns) if files else None


def _cached_file(folder: Path, doc_id: str) -> list:
    return [f for f in folder.glob("*.mobi") if f.name.rsplit("-", 1)[0] == doc_id] if folder.is_dir() else []


def _document_text(client: KindleClient, doc: dict, folder: Path, may_download: bool) -> tuple:
    """``(text or None, downloaded?)``: the document's plain text, downloaded once per size.

    The previous copy is removed only after its replacement downloaded and decoded.
    """
    doc_id = doc["doc_id"]
    path = folder / f"{doc_id}-{doc.get('content_size') or 'unknown'}.mobi"
    downloaded = False
    try:
        if not path.is_file():
            if not may_download:
                logger.info("📱 Kindle document %s left for the next run (download limit reached)", doc_id)
                return None, False
            folder.mkdir(parents=True, exist_ok=True)
            downloaded = True
            client.download(doc_id, str(path))
            for old in _cached_file(folder, doc_id):
                if old != path:
                    old.unlink(missing_ok=True)
        text, _offsets = plain_text_map(mobi_html(path.read_bytes()))
        return text, downloaded
    except (KindleError, ValueError, OSError) as e:
        logger.warning("📱 Could not read Kindle document %s: %s", doc_id, e, exc_info=True)
        return None, downloaded


def _keep_linked_files_only(database_service, user_id: int, serial: str, folder: Path) -> None:
    linked = {link["doc_id"] for link in database_service.get_kindle_links(user_id, serial)
              if link["status"] == "linked"}
    for f in (folder.glob("*.mobi") if folder.is_dir() else []):
        if f.name.rsplit("-", 1)[0] not in linked:
            f.unlink(missing_ok=True)


def _judged_overlap(transcript: str, ebook: str) -> float:
    """``transcript_text_overlap``, or 0.0 when there was too little text to judge."""
    diagnostics: dict = {}
    overlap = transcript_text_overlap(transcript, ebook, diagnostics=diagnostics)
    if (not diagnostics.get("sampled")
            or min(diagnostics.get("transcript_tokens", 0), diagnostics.get("ebook_tokens", 0)) < TEXT_TOKENS_MIN):
        return 0.0
    return overlap


def _text_matches(ebook_parser, book, kindle_text: str) -> bool:
    """Whether the document and the book's EPUB contain each other (shared word runs both ways)."""
    try:
        epub_text, _map = ebook_parser.extract_text_and_map(book.ebook_filename)
    except Exception as e:
        logger.warning("📱 Could not read '%s' to confirm a Kindle match: %s", book.abs_id, e, exc_info=True)
        return False
    epub_text = epub_text or ""
    return min(_judged_overlap(kindle_text, epub_text), _judged_overlap(epub_text, kindle_text)) >= TEXT_OVERLAP_MIN
