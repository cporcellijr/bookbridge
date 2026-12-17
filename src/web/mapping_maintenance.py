"""Administrator-only catalog projection and explicit source availability checks."""
import hashlib
import json
import logging
import threading
import time
from collections import OrderedDict
from urllib.parse import quote

from src.api.api_clients import is_synthetic_book_key
from src.services.grimmory_relink import unresolved_grimmory_mapping

logger = logging.getLogger(__name__)
_checks = OrderedDict()
_lock = threading.Lock()
_CHECK_TTL = 600
_FIELDS = ("user_id", "audio_source", "audio_source_id", "audio_provider_book_id",
           "audio_provider_file_id", "ebook_source", "ebook_source_id", "ebook_source_file_id",
           "ebook_filename", "original_ebook_filename", "abs_ebook_item_id", "storyteller_uuid",
           "bookfusion_id", "kosync_doc_id", "sync_mode")


def mapping_fields(book):
    return {field: getattr(book, field, None) for field in _FIELDS}


def mapping_revision(book, claimants):
    values = [book.abs_id, *mapping_fields(book).values(), sorted(claimants)]
    return hashlib.sha256(json.dumps(values, default=str).encode()).hexdigest()


def source_specs(book):
    mode = book.sync_mode
    audio = book.audio_source or ("ABS" if mode != "ebook_only" and not is_synthetic_book_key(book.abs_id) else "")
    audio_id = book.audio_provider_book_id or book.audio_source_id or (book.abs_id if audio == "ABS" else None)
    ebook = book.ebook_source or ("Storyteller" if book.storyteller_uuid else
                                  "ABS" if book.abs_ebook_item_id else
                                  "Local / legacy" if book.ebook_filename else "")
    ebook_id = book.ebook_source_id or (book.storyteller_uuid if ebook.lower() == "storyteller" else
                                       book.abs_ebook_item_id if ebook.lower() == "abs" else None)
    return {
        "audio": (audio, audio_id) if mode != "ebook_only" else ("", None),
        "ebook": (ebook, ebook_id) if mode != "audiobook_only" else ("", None),
    }


def _initial_status(provider, source_id):
    if not provider:
        return "not_applicable"
    if not source_id and provider.lower() in ("booklore", "grimmory"):
        return "unresolved"
    return "unknown"


def _probe(client, provider, source_id):
    if not client or not client.is_configured() or not source_id:
        return "unknown"
    segment = quote(str(source_id), safe="")
    if segment in (".", ".."):
        return "unknown"
    if provider == "abs":
        if is_synthetic_book_key(source_id):
            return "unknown"
        response = client.session.get(f"{client.base_url}/api/items/{segment}",
                                      headers=client.headers, timeout=10)
    elif provider in ("booklore", "grimmory", "bookorbit"):
        response = client._make_request("GET", f"/api/v1/books/{segment}", timeout=10)
    elif provider == "kavita":
        response = client._request("GET", "/api/Series/chapter", params={"chapterId": source_id}, timeout=10)
    elif provider == "storyteller":
        response = client._make_request("GET", f"/api/v2/books/{segment}", timeout=10)
    else:
        return "unknown"
    if response is None:
        return "unavailable"
    code = response.status_code
    if code == 404:
        return "missing"
    if code in (401, 403):
        return "permission"
    if code == 429 or code >= 500:
        return "unavailable"
    if code == 200:
        data = response.json()
        if isinstance(data, dict) and str(data.get("uuid") if provider == "storyteller" and data.get("uuid") else data.get("id")) == str(source_id):
            return "available"
    return "unknown"


def check_sources(db, registry, book):
    """Probe exact stored identities through the mapping creator's credentials."""
    results = {}
    specs = source_specs(book)
    owner = db.get_user(book.user_id) if book.user_id is not None else None
    bundle = None
    if owner and owner.active:
        try:
            bundle = registry.get_clients(owner.id)
        except Exception:
            logger.warning("Mapping source account unavailable for %s", book.abs_id, exc_info=True)
    for kind, (provider, source_id) in specs.items():
        status = _initial_status(provider, source_id)
        if bundle is not None and status == "unknown":
            try:
                normalized = provider.lower()
                if normalized == "bookorbit":
                    resolver = db.resolve_bookorbit_audio_id if kind == "audio" else db.resolve_bookorbit_ebook_id
                    source_id = resolver(owner.id, book)
                attr = {"abs": "abs_client", "booklore": "booklore_client", "grimmory": "booklore_client",
                        "bookorbit": "bookorbit_client", "kavita": "kavita_client",
                        "storyteller": "storyteller_client"}.get(normalized)
                if attr and source_id:
                    status = _probe(getattr(bundle, attr, None), normalized, source_id)
            except Exception:
                logger.warning("Mapping source check unavailable for %s (%s)", book.abs_id, kind, exc_info=True)
                status = "unavailable"
        results[kind] = status
    return results


def remember_check(actor_id, revision, result):
    with _lock:
        _checks[(actor_id, revision)] = (time.monotonic(), dict(result))
        _checks.move_to_end((actor_id, revision))
        while len(_checks) > 4096:
            _checks.popitem(last=False)


def catalog_rows(db, actor_id):
    """Never load or project reader progress, credentials or reading history."""
    claims = db.get_catalog_claimants()
    rows = []
    for book in db.get_all_books():
        claimants = claims.get(book.abs_id, [])
        ids = [claim["id"] for claim in claimants]
        revision = mapping_revision(book, ids)
        specs = source_specs(book)
        status = {kind: _initial_status(*spec) for kind, spec in specs.items()}
        with _lock:
            cached = _checks.get((actor_id, revision))
            if cached and time.monotonic() - cached[0] < _CHECK_TTL:
                status.update(cached[1])
        rows.append(dict(id=book.abs_id, title=book.abs_title or book.abs_id,
                         status=book.status, sources=specs, availability=status,
                         claimants=claimants, claimed=actor_id in ids, revision=revision,
                         orphan=not claimants or "missing" in status.values(),
                         unresolved=unresolved_grimmory_mapping(book)))
    return sorted(rows, key=lambda row: (row["title"].casefold(), row["id"]))
