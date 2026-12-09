"""Find which of a reader's Send-to-Kindle documents are which BookBridge books.

A document is linked only when its title (and author, when both sides name one)
matches exactly one of the reader's books AND its downloaded text and that book's
EPUB contain each other. A title match the text cannot confirm, or that more than
one book confirms, becomes a suggestion for the reader. Documents already linked,
suggested or dismissed are left alone; a document that could not be downloaded is
skipped and tried again on the next run.
"""

import hashlib
import json
import logging
import math
import os
import re
import shutil
import tempfile
import threading
import time
from pathlib import Path
from typing import Optional

from src.api.bookfusion_upload_client import extract_epub_metadata
from src.api.kindle_client import (MAX_SEND_BYTES, KindleAuthError, KindleClient, KindleError, KindleRateLimited,
                                   KindleSendUncertain)
from src.db.models import State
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
# How long a send whose outcome is unknown blocks sending the same book again. (A sent document
# answers "not found" until its first open, with no time limit: see KindleSyncClient.)
SENT_GRACE_SECONDS = 3600
# Kindle state metadata key: this document was sent by BookBridge and its position is still the
# placeholder it started with (see KindleSyncClient.get_service_state).
SENT_MARKER = "kindle_sent"

_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_EBOOK_EXT_RE = re.compile(r"\.(epub|mobi|azw3?|kfx|pdf|txt|docx?|rtf|html?)\s*$", re.IGNORECASE)
_AUTHOR_SPLIT_RE = re.compile(r"\s*(?:&|;|\band\b)\s*", re.IGNORECASE)
_guard = threading.Lock()
_running: set = set()
_last_result: dict = {}
_sending: set = set()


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


def send_book(database_service, ebook_parser, user_id: int, abs_id: str, *, retry_uncertain: bool = False) -> dict:
    """Send a book's local EPUB to the reader's Kindle library and link the new document to it.

    ``{"status": "sent", "doc_id"}``, or: ``not_connected``, ``not_found``, ``not_claimed``,
    ``already_linked``, ``no_epub``, ``too_large``, ``running`` (the same book is being sent),
    ``uncertain`` (a recent send may have reached Amazon), ``not_linked`` (sent, link not saved:
    a retry links the same document without sending again), ``failed`` (``reason`` ``auth``
    when the Kindle sign-in was refused).
    """
    key = (user_id, abs_id)
    with _guard:
        if key in _sending:
            return {"status": "running"}
        _sending.add(key)
    try:
        return _send_book(database_service, ebook_parser, user_id, abs_id, retry_uncertain)
    except (OSError, ValueError):
        logger.warning("📱 Could not prepare '%s' for user %s's Kindle", abs_id, user_id, exc_info=True)
        return {"status": "failed"}
    finally:
        with _guard:
            _sending.discard(key)


def _write_send_receipt(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         delete=False) as handle:
            temp = Path(handle.name)
            json.dump(data, handle)
            handle.flush()
            os.fsync(handle.fileno())
        temp.replace(path)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def _send_book(database_service, ebook_parser, user_id: int, abs_id: str, retry_uncertain: bool) -> dict:
    device = connected_device(database_service, user_id)
    if device is None:
        return {"status": "not_connected"}
    book = database_service.get_book(abs_id)
    if book is None:
        return {"status": "not_found"}
    if not database_service.is_user_linked(user_id, abs_id):
        return {"status": "not_claimed"}
    serial = device["device_serial"]
    links = database_service.get_kindle_links(user_id, serial)
    if any(link["abs_id"] == abs_id and link["status"] == "linked" for link in links):
        return {"status": "already_linked"}
    key = hashlib.sha256(abs_id.encode()).hexdigest()
    receipt = kindle_cache_dir(user_id, serial) / f"send-{key}.json"
    try:
        pending = json.loads(receipt.read_text(encoding="utf-8"))
    except FileNotFoundError:
        pending = None
    else:
        if not isinstance(pending, dict) or not isinstance(pending.get("submitted_at"), (int, float)):
            raise ValueError("invalid Kindle send receipt")
    if pending and pending.get("doc_id"):
        return _link_sent(database_service, user_id, abs_id, serial, receipt, pending)
    if any(link["abs_id"] == abs_id and link["status"] == "suggested" for link in links):
        return {"status": "suggested"}
    if pending:
        ready = time.time() - pending["submitted_at"] >= SENT_GRACE_SECONDS
        if not (ready and retry_uncertain):
            return {"status": "uncertain", "can_retry": ready}
    files = (book.original_ebook_filename, book.ebook_filename)
    filename = files[0] or files[1]
    try:
        path = Path(ebook_parser.resolve_book_path(filename)).resolve(strict=True) if filename else None
    except (OSError, TypeError, ValueError):
        logger.warning("📱 Ebook file for '%s' could not be found to send to the Kindle", abs_id, exc_info=True)
        path = None
    if path is None or not path.is_file() or path.suffix.lower() != ".epub":
        return {"status": "no_epub"}
    roots = [*ebook_parser.search_dirs(), ebook_parser.epub_cache_dir]
    if not any(path.is_relative_to(Path(root).resolve()) for root in roots if root):
        logger.warning("📱 Ebook file for '%s' links outside the library; not sending it to the Kindle", abs_id)
        return {"status": "no_epub"}

    attempt = None
    try:
        with open(path, "rb") as fh:
            original = os.fstat(fh.fileno())
            size = original.st_size
            if size > MAX_SEND_BYTES:
                return {"status": "too_large"}
            metadata = extract_epub_metadata(fh)
            title = (metadata.get("title") or "").strip() or book.abs_title or path.stem
            author = ((metadata.get("authors") or [""])[0] or "").strip()

            def reserve_submission() -> bool:
                nonlocal attempt
                current = database_service.get_book(abs_id)
                if (connected_device(database_service, user_id) != device
                        or not database_service.is_user_linked(user_id, abs_id)
                        or current is None or (current.original_ebook_filename, current.ebook_filename) != files
                        or any(row["abs_id"] == abs_id and row["status"] in ("linked", "suggested")
                               for row in database_service.get_kindle_links(user_id, serial))):
                    return False
                current_file = path.stat()
                if (not os.path.samestat(original, current_file)
                        or (original.st_size, original.st_mtime_ns) != (current_file.st_size, current_file.st_mtime_ns)):
                    return False
                record = {"submitted_at": time.time(), "files": files, "title": title, "author": author}
                _write_send_receipt(receipt, record)
                attempt = record
                return True

            doc_id = KindleClient(device).send_document(fh, size, title, author, before_send=reserve_submission)
    except KindleSendUncertain:
        logger.warning("📱 Sending '%s' to user %s's Kindle may have reached Amazon",
                       abs_id, user_id, exc_info=True)
        return {"status": "uncertain"}
    except (KindleError, OSError) as e:
        if attempt is not None:
            receipt.unlink(missing_ok=True)
        logger.warning("📱 Sending '%s' to user %s's Kindle failed: %s", abs_id, user_id, e, exc_info=True)
        reason = "auth" if isinstance(e, KindleAuthError) else "throttled" if isinstance(e, KindleRateLimited) else "amazon"
        return {"status": "failed", "reason": reason}
    if attempt is None:
        raise ValueError("Kindle send bypassed submission check")
    attempt["doc_id"] = doc_id
    try:
        _write_send_receipt(receipt, attempt)
    except OSError:
        logger.warning("📱 Could not save the receipt for Kindle document %s", doc_id, exc_info=True)
    return _link_sent(database_service, user_id, abs_id, serial, receipt, attempt)


def _link_sent(database_service, user_id: int, abs_id: str, serial: str, receipt: Path, attempt: dict) -> dict:
    """Link a document BookBridge sent to the book, and mark its position as a placeholder."""
    doc_id = attempt["doc_id"]
    sent_state = State(
        abs_id=abs_id, client_name="kindle", user_id=user_id, last_updated=attempt["submitted_at"], percentage=0.0,
        locator_json=json.dumps({"kindle_doc": f"{serial}:{doc_id}", SENT_MARKER: True}, sort_keys=True),
    )
    try:
        saved = database_service.save_kindle_link(user_id, doc_id, abs_id, serial, "linked",
                                                  title=attempt["title"], author=attempt["author"] or None,
                                                  sent_state=sent_state, expected_files=tuple(attempt["files"]))
    except Exception:
        logger.warning("📱 '%s' was sent to user %s's Kindle as %s, but the link could not be saved",
                       abs_id, user_id, doc_id, exc_info=True)
        saved = None
    if not saved or saved.get("status") != "linked":
        logger.warning("📱 '%s' was sent to user %s's Kindle as %s, but the link was not saved", abs_id, user_id, doc_id)
        return {"status": "not_linked", "doc_id": doc_id}
    try:
        receipt.unlink(missing_ok=True)
    except OSError:
        logger.warning("📱 Could not remove the linked Kindle receipt for '%s'", abs_id, exc_info=True)
    logger.info("📱 '%s' sent to user %s's Kindle as document %s; it syncs once opened on the Kindle",
                abs_id, user_id, doc_id)
    return {"status": "sent", "doc_id": doc_id}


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
