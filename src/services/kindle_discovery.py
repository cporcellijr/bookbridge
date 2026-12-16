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
from typing import Callable, Optional

from src.api import kindle_client
from src.api.bookfusion_upload_client import extract_epub_metadata
from src.api.kindle_client import (MAX_SEND_BYTES, KindleAuthError, KindleClient, KindleError, KindleRateLimited,
                                   KindleSendUncertain)
from src.db.models import State
from src.services.map_quality import transcript_text_overlap
from src.utils.logging_utils import get_persistent_condition_logger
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
# Books per "Send my books to Kindle" run, and per Kindle poll tick for "Send new matches to my Kindle".
# Every send adds a document to the reader's Amazon library; Amazon's limits for many sends are unknown.
SEND_BACKFILL_LIMIT = 20
SEND_ON_MATCH_LIMIT = 3
SEND_PAUSE_SECONDS = 5
# After a sign-in refusal or throttling, new matches wait this long before the next try.
AUTO_PAUSE_SECONDS = 3600
# A book Amazon refused is not sent again by the send runs for this long (its book page can still send it).
FAILED_BOOK_RETRY_SECONDS = 86400
BACKFILL, AUTO = "backfill", "auto"

_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_EBOOK_EXT_RE = re.compile(r"\.(epub|mobi|azw3?|kfx|pdf|txt|docx?|rtf|html?)\s*$", re.IGNORECASE)
_AUTHOR_SPLIT_RE = re.compile(r"\s*(?:&|;|\band\b)\s*", re.IGNORECASE)
_guard = threading.Lock()
_running: set = set()
_last_result: dict = {}
_discovered_on: dict = {}
_sending: set = set()
_send_runs: dict = {}
_send_results: dict = {}
_auto_paused_until: dict = {}
_failed_until: dict = {}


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
    if not kindle_client.AMAZON_ACCESS_ENABLED:
        return None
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
    with _guard:
        _last_result.pop(user_id, None)
        _discovered_on.pop(user_id, None)
    if not device_serial:
        return
    database_service.delete_kindle_links(user_id, device_serial=device_serial)
    if _ID_RE.match(device_serial):
        shutil.rmtree(kindle_cache_dir(user_id, device_serial), ignore_errors=True)


def forget_user(user_id: int) -> None:
    """Remove every downloaded Kindle document of a deleted reader."""
    shutil.rmtree(_user_cache_root(user_id), ignore_errors=True)


def discovery_state(user_id: int, device_serial: Optional[str] = None) -> dict:
    """``{"running": bool, "result": last result or None}`` for this reader.

    With ``device_serial``, a result from a run against another Kindle connection is None.
    """
    with _guard:
        result = _last_result.get(user_id)
        if device_serial is not None and _discovered_on.get(user_id) != device_serial:
            result = None
        return {"running": user_id in _running, "result": result}


def reserve(user_id: int) -> bool:
    """Mark a run as started for this reader; False when one is already going."""
    with _guard:
        if user_id in _running:
            return False
        _running.add(user_id)
        _last_result.pop(user_id, None)
        _discovered_on.pop(user_id, None)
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
    serial = None
    try:
        serial = (connected_device(database_service, user_id) or {}).get("device_serial")
        result = _discover(database_service, ebook_parser, user_id)
        return result
    finally:
        with _guard:
            _running.discard(user_id)
            _last_result[user_id] = result
            _discovered_on[user_id] = serial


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
        if saved["status"] == "linked":
            mark_on_kindle(user_id, serial, chosen.abs_id, doc_id)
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


def send_book(database_service, ebook_parser, user_id: int, abs_id: str, *, retry_uncertain: bool = False,
              still_wanted: Optional[Callable[[], bool]] = None) -> dict:
    """Send a book's local EPUB to the reader's Kindle library and link the new document to it.

    ``{"status": "sent", "doc_id"}``, or: ``not_connected``, ``not_found``, ``not_claimed``,
    ``already_linked``, ``no_epub``, ``too_large``, ``running`` (the same book is being sent),
    ``uncertain`` (a recent send may have reached Amazon), ``not_linked`` (sent, link not saved:
    a retry links the same document without sending again), ``failed`` (``reason`` ``auth``
    when the Kindle sign-in was refused), ``cancelled`` (``still_wanted`` answered False, checked
    before preparing and right before the upload is submitted).
    """
    key = (user_id, abs_id)
    with _guard:
        if key in _sending:
            return {"status": "running"}
        _sending.add(key)
    try:
        return _send_book(database_service, ebook_parser, user_id, abs_id, retry_uncertain, still_wanted)
    except (OSError, ValueError):
        logger.warning("📱 Could not prepare '%s' for user %s's Kindle", abs_id, user_id, exc_info=True)
        return {"status": "failed"}
    finally:
        with _guard:
            _sending.discard(key)


def _receipt_path(user_id: int, serial: str, abs_id: str) -> Path:
    return kindle_cache_dir(user_id, serial) / f"send-{hashlib.sha256(abs_id.encode()).hexdigest()}.json"


def _sent_marker_path(user_id: int, serial: str, abs_id: str) -> Path:
    return kindle_cache_dir(user_id, serial) / f"sent-{hashlib.sha256(abs_id.encode()).hexdigest()}"


def _send_file(book) -> Optional[str]:
    return book.original_ebook_filename or book.ebook_filename


def mark_on_kindle(user_id: int, serial: str, abs_id: str, doc_id: str, sent: bool = False) -> None:
    """Remember that ``abs_id`` is on the Kindle as ``doc_id``, so the send runs never upload it again.

    Kept when the link goes (the book removed and added again); dropped when the book gets
    another ebook (``forget_replaced_ebook``).
    """
    path = _sent_marker_path(user_id, serial, abs_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"doc_id": doc_id, "sent": sent}), encoding="utf-8")


def forget_replaced_ebook(database_service, previous, book) -> None:
    """After a book was matched again: when its ebook changed, end every reader's Kindle pairing for it.

    The Kindle documents hold the old ebook, so their links, positions and send records no longer
    apply, and the new ebook can be sent.
    """
    if previous is None or not _send_file(previous) or _send_file(previous) == _send_file(book):
        return
    try:
        dropped = database_service.forget_kindle_book(book.abs_id)
        for user in database_service.list_users():
            serial = (database_service.get_user_credentials(user.id) or {}).get("KINDLE_DEVICE_SERIAL") or ""
            if _ID_RE.match(serial):
                _sent_marker_path(user.id, serial, book.abs_id).unlink(missing_ok=True)
                _receipt_path(user.id, serial, book.abs_id).unlink(missing_ok=True)
    except Exception:
        # The match itself is saved; only the Kindle bookkeeping is left behind.
        logger.warning("📱 Could not remove the Kindle pairings of '%s' after its ebook changed", book.abs_id,
                       exc_info=True)
        return
    logger.info("📱 '%s' has another ebook now; %d Kindle pairing(s) for it were removed", book.abs_id, dropped)


def forget_found(user_id: int, serial: str, abs_id: str, doc_id: str) -> None:
    """Drop the on-Kindle marker of a document discovery paired with ``abs_id`` and the reader rejected."""
    path = _sent_marker_path(user_id, serial, abs_id)
    try:
        marker = json.loads(path.read_text(encoding="utf-8") or "{}")
    except (OSError, ValueError):
        return
    if isinstance(marker, dict) and marker.get("doc_id") == doc_id and not marker.get("sent"):
        path.unlink(missing_ok=True)




def send_on_match_since(database_service, user_id: int) -> Optional[float]:
    """When this reader switched "Send new matches to my Kindle" on, or None while it is off."""
    creds = database_service.get_user_credentials(user_id) or {}
    if str(creds.get("KINDLE_SEND_ON_MATCH") or "").strip().lower() not in {"true", "1", "yes", "on"}:
        return None
    try:
        since = float(creds.get("KINDLE_SEND_ON_MATCH_SINCE") or "")
    except ValueError:
        return None
    return since if math.isfinite(since) else None


def restart_send_on_match(database_service, user_id: int) -> None:
    """Count only books claimed from now on, when "Send new matches to my Kindle" is on.

    For changes that are not the reader adding books: a new Kindle connection (its
    links and send records start empty) or a bulk claim of the whole library.
    """
    with _guard:
        _auto_paused_until.pop(user_id, None)
    if send_on_match_since(database_service, user_id) is not None:
        database_service.set_user_credentials(user_id, {"KINDLE_SEND_ON_MATCH_SINCE": str(time.time())})


def missing_books(database_service, user_id: int, since: Optional[float] = None) -> list:
    """The reader's active books with an EPUB to send and nothing on the connected Kindle, oldest claim first.

    Skipped: books with a linked or suggested document, a send receipt, or already sent by
    BookBridge to this device. With ``since``, only books claimed after it (a book with
    no claim time is not new).
    """
    device = connected_device(database_service, user_id)
    if device is None:
        return []
    serial = device["device_serial"]
    on_kindle = {link["abs_id"] for link in database_service.get_kindle_links(user_id, serial)
                 if link["status"] in ("linked", "suggested")}
    claims = database_service.get_book_claim_times(user_id)
    books = []
    for book in database_service.get_books_by_status("active", user_id=user_id):
        claimed = claims.get(book.abs_id)
        if since is not None and (claimed is None or claimed <= since):
            continue
        filename = _send_file(book)
        if (book.abs_id in on_kindle or not filename or not filename.lower().endswith(".epub")
                or _receipt_path(user_id, serial, book.abs_id).exists()
                or _sent_marker_path(user_id, serial, book.abs_id).exists()):
            continue
        books.append((claimed or 0.0, book))
    return [book for _claimed, book in sorted(books, key=lambda pair: pair[0])]


def send_missing_state(user_id: int) -> dict:
    """This reader's "Send my books to Kindle" run: ``running``, ``busy`` (any send run,
    including new matches) and ``result`` (progress or the last result, or None)."""
    with _guard:
        result = _send_results.get(user_id)
        kind = _send_runs.get(user_id)
        return {"running": kind == BACKFILL, "busy": kind is not None, "result": dict(result) if result else None}


def reserve_send(user_id: int, kind: str = BACKFILL) -> bool:
    """Mark a send run as started for this reader; False when one is already going."""
    with _guard:
        if user_id in _send_runs:
            return False
        _send_runs[user_id] = kind
        if kind == BACKFILL:
            _send_results.pop(user_id, None)
        return True


def release_send(user_id: int) -> None:
    """Undo ``reserve_send`` for a run that never started."""
    with _guard:
        _send_runs.pop(user_id, None)


def send_new_matches(database_service, ebook_parser, user_id: int) -> Optional[dict]:
    """"Send new matches to my Kindle" for one reader (the Kindle poll tick); None when off or paused.

    A run stopped by a sign-in refusal or throttling pauses this for ``AUTO_PAUSE_SECONDS``.
    """
    since = send_on_match_since(database_service, user_id)
    if since is None:
        return None
    with _guard:
        if time.time() < _auto_paused_until.get(user_id, 0.0):
            return None
    result = send_missing(database_service, ebook_parser, user_id, since, SEND_ON_MATCH_LIMIT, kind=AUTO)
    if result.get("status") == "stopped" and result.get("reason") in ("auth", "throttled"):
        with _guard:
            _auto_paused_until[user_id] = time.time() + AUTO_PAUSE_SECONDS
    return result


def send_missing(database_service, ebook_parser, user_id: int, since: Optional[float] = None,
                 limit: int = SEND_BACKFILL_LIMIT, reserved: bool = False, kind: str = BACKFILL,
                 abs_ids: Optional[list] = None) -> dict:
    """Send up to ``limit`` of ``missing_books`` one at a time with ``send_book``.

    Only uploads count toward ``limit``; books ``send_book`` refuses are skipped. With
    ``abs_ids``, only those books (the ones the reader confirmed). The run stops before any
    further upload once the Kindle connection changes or, for new matches, once "Send new
    matches" is switched off or on again. Returns the counts (``sent``, ``skipped``,
    ``failed``, ``total`` eligible, ``remaining`` not looked at) with ``status`` ``done``,
    ``stopped`` (``reason`` ``auth``, ``throttled``, ``uncertain``, ``cancelled`` or ``error``)
    or ``not_connected``; ``running`` when this reader already has a run going. ``reserved``
    means the caller already called ``reserve_send``.
    """
    if not reserved and not reserve_send(user_id, kind):
        return {"status": "running"}
    progress = {"status": "running", "sent": 0, "skipped": 0, "failed": 0, "total": 0, "remaining": 0}
    if kind == BACKFILL:
        with _guard:
            _send_results[user_id] = progress
    try:
        _send_missing(database_service, ebook_parser, user_id, since, limit, progress, kind, abs_ids)
    except Exception:
        logger.warning("📱 Sending books to user %s's Kindle stopped unexpectedly", user_id, exc_info=True)
        with _guard:
            progress.update(status="stopped", reason="error")
    finally:
        with _guard:
            if progress["status"] == "running":
                progress["status"] = "stopped"
            _send_runs.pop(user_id, None)
            final = dict(progress)
    return final


def _send_missing(database_service, ebook_parser, user_id: int, since: Optional[float], limit: int,
                  progress: dict, kind: str = BACKFILL, abs_ids: Optional[list] = None) -> None:
    def update(**changes) -> None:
        with _guard:
            progress.update(changes)

    device = connected_device(database_service, user_id)
    if device is None:
        update(status="not_connected")
        return
    serial = device["device_serial"]

    def still_wanted() -> bool:
        if (connected_device(database_service, user_id) or {}).get("device_serial") != serial:
            return False
        return kind != AUTO or send_on_match_since(database_service, user_id) == since

    wanted = None if abs_ids is None else set(abs_ids)
    now = time.time()
    with _guard:
        books = [book for book in missing_books(database_service, user_id, since)
                 if now >= _failed_until.get((user_id, book.abs_id), 0.0)
                 and (wanted is None or book.abs_id in wanted)]
    update(total=len(books), remaining=len(books))
    condition = f"kindle_send_missing:{user_id}"
    uploads = 0
    for index, book in enumerate(books):
        if uploads >= limit:
            break
        result = send_book(database_service, ebook_parser, user_id, book.abs_id, still_wanted=still_wanted)
        status = result["status"]
        update(remaining=len(books) - index - 1)
        if status == "not_connected":
            update(status="not_connected", remaining=len(books) - index)
            return
        if status == "cancelled":
            update(status="stopped", reason="cancelled", remaining=len(books) - index)
            logger.info("📱 Sending books to user %s's Kindle stopped: the Kindle connection or the reader's "
                        "choice changed", user_id)
            return
        if status not in ("sent", "failed", "uncertain", "not_linked"):
            update(skipped=progress["skipped"] + 1)
            logger.debug("📱 Not sending '%s' to user %s's Kindle: %s", book.abs_id, user_id, status)
            continue
        uploads += 1
        if status == "sent":
            update(sent=progress["sent"] + 1)
        else:
            update(failed=progress["failed"] + 1)
        reason = "uncertain" if status == "uncertain" else result.get("reason")
        if reason in ("auth", "throttled", "uncertain"):
            update(status="stopped", reason=reason)
            get_persistent_condition_logger().warn(
                logger, condition, "📱 Sending books to user %s's Kindle stopped: %s", user_id,
                {"auth": "Amazon refused the Kindle sign-in", "throttled": "Amazon is limiting Kindle requests",
                 "uncertain": "Amazon may not have received a book"}[reason])
            return
        if status == "failed":
            with _guard:
                _failed_until[(user_id, book.abs_id)] = time.time() + FAILED_BOOK_RETRY_SECONDS
        if uploads < limit:
            time.sleep(SEND_PAUSE_SECONDS)
    update(status="done")
    get_persistent_condition_logger().resolve(logger, condition, "📱 Sending books to user %s's Kindle works again",
                                              user_id)
    if progress["sent"]:
        logger.info("📱 Sent %d book(s) to user %s's Kindle (%d skipped, %d failed, %d left for later)",
                    progress["sent"], user_id, progress["skipped"], progress["failed"], progress["remaining"])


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


def _send_book(database_service, ebook_parser, user_id: int, abs_id: str, retry_uncertain: bool,
               still_wanted: Optional[Callable[[], bool]] = None) -> dict:
    device = connected_device(database_service, user_id)
    if device is None:
        return {"status": "not_connected"}
    if still_wanted is not None and not still_wanted():
        return {"status": "cancelled"}
    book = database_service.get_book(abs_id)
    if book is None:
        return {"status": "not_found"}
    if not database_service.is_user_linked(user_id, abs_id):
        return {"status": "not_claimed"}
    serial = device["device_serial"]
    links = database_service.get_kindle_links(user_id, serial)
    if any(link["abs_id"] == abs_id and link["status"] == "linked" for link in links):
        return {"status": "already_linked"}
    receipt = _receipt_path(user_id, serial, abs_id)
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
    cancelled = False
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
                nonlocal attempt, cancelled
                if still_wanted is not None and not still_wanted():
                    cancelled = True
                    return False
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
        if cancelled:
            logger.info("📱 Sending '%s' to user %s's Kindle cancelled before the upload was submitted",
                        abs_id, user_id)
            return {"status": "cancelled"}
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
        # Kept after the link: if the book is removed and added again, the send runs do not upload it twice.
        mark_on_kindle(user_id, serial, abs_id, doc_id, sent=True)
        receipt.unlink(missing_ok=True)
    except OSError:
        logger.warning("📱 Could not remove the linked Kindle receipt for '%s'", abs_id, exc_info=True)
    logger.info("📱 '%s' sent to user %s's Kindle as document %s; BookBridge sets its place once Amazon "
                "has prepared it",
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
