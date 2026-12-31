# KoSync Server - Extracted from web_server.py for clean code separation
# Implements KOSync protocol compatible with kosync-dotnet
import hashlib
import hmac
import io
import ipaddress
import json
import logging
import math
import mimetypes
import os
import re
import threading
import time
import unicodedata
import zipfile
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import datetime, timezone
from functools import wraps
from pathlib import Path
from types import SimpleNamespace
from typing import Optional

from flask import Blueprint, jsonify, request, send_file, g, has_request_context
from flask.typing import ResponseReturnValue

from src.api.bookorbit_client import BookOrbitClient, BookOrbitHashUnresolved
from src.api.booklore_client import BookloreClient
from src.services.calibre_columns import calibre_book_uuids, calibre_column_memberships
from src.utils.auth_limiter import AuthAttemptLimiter
from src.utils.language_key import language_key
from src.api.hardcover_client import HardcoverClient
from src.utils.cache_paths import safe_cache_path
from src.utils.config_loader import env_truthy
from src.utils.kosync_canonical import canonical_file_key, load_persisted_pair
from src.utils.kosync_headers import BRIDGE_INTERNAL_HEADER, hash_kosync_key
from src.utils.logging_utils import get_persistent_condition_logger
from src.utils.progress_metadata import (
    get_kosync_approved_rewind_at, get_kosync_synced_pct, parse_service_timestamp, state_metadata_kwargs,
)
from src.utils.fixed_page_progress import is_cbz_book, page_from_persisted_state
from src.utils.time_utils import datetime_to_epoch, utcnow
from src.utils.user_context import get_current_user_id, set_current_user_id, reset_current_user_id
from src.services.bookorbit_hash_compatibility import (
    adopt_compatible_bookorbit_sibling,
    reader_bookorbit_ebook_id,
)
from src.services.koreader_rating_push import push_koreader_ratings
from src.services.story_recap import StoryRecapService, recap_available, recap_enabled, recap_on_for_book
from src.api.llm_client import create_llm_client
from src.utils.user_config import (
    _ALLOW_GLOBAL_FALLBACK_KEY,
    global_fallback_allowed,
    global_service_disabled,
    resolve_setting,
    user_preference_enabled,
)
from src.utils.string_utils import calculate_similarity, clean_book_title
from src.utils.ebook_sources import is_grimmory_source
from src.utils.service_names import AUDIO_CLIENT_KEYS, SERVICE_DISPLAY_NAMES
from src.utils.ebook_utils import LRUCache, is_regular_file
from src.services import kosync_device_arbiter, observation_trail
from src.services.llm_matching import judge_best_candidate
from src.db.models import State
from src.db.repositories.koreader_status import koreader_star_rating

logger = logging.getLogger(__name__)

# Create Blueprints for KoSync endpoints
# kosync_sync_bp: KOReader protocol routes (safe to expose to internet)
# kosync_admin_bp: Dashboard management routes (LAN only)
kosync_sync_bp = Blueprint('kosync', __name__)
kosync_admin_bp = Blueprint('kosync_admin', __name__)

# Module-level references - set via init_kosync_server()
_database_service = None
_container = None
_manager = None
_hash_cache = None
_ebook_dir = None
_active_scans = set()
_active_scans_lock = threading.Lock()
_koreader_rating_workers: dict[int | None, bool] = {}
_koreader_rating_workers_lock = threading.Lock()

# Bounded auto-discovery: cap concurrent + queued unique scans at 16.
_MAX_CONCURRENT_DISCOVERY = 2
_MAX_QUEUED_DISCOVERY = 16
_discovery_executor = ThreadPoolExecutor(
    max_workers=_MAX_CONCURRENT_DISCOVERY,
    thread_name_prefix="kosync-discovery",
)
_queued_discovery_count = 0
_queued_discovery_lock = threading.Lock()

_AUTH_LIMITER = AuthAttemptLimiter()
_LOOPBACK_PROXY_NETWORKS = ('127.0.0.0/8', '::1/128')

# Plugin self-update: resolved from src/api/ -> project root -> plugins/
_PLUGIN_DIR = Path(__file__).parent.parent.parent / "plugins" / "bridgesync.koplugin"
_plugin_zip_cache: Optional[tuple] = None  # (zip_bytes: bytes, max_mtime: float)
_plugin_zip_cache_lock = threading.Lock()

# Manifest pre-cache: background thread rebuilds this; endpoint reads from it.
_manifest_cache: Optional[dict] = None
_manifest_cache_lock = threading.Lock()
_manifest_rebuild_event = threading.Event()
_manifest_prebuilder_started = False
_booklore_shelf_mapping_cache: dict = {}
_booklore_shelf_mapping_cache_lock = threading.Lock()
_BOOKLORE_SHELF_MAPPING_TTL_SECONDS = 86400
_hardcover_list_mapping_cache: dict = {}
_hardcover_list_mapping_cache_lock = threading.Lock()
_HARDCOVER_LIST_MAPPING_TTL_SECONDS = 86400
_booklore_shelf_filter_cache: dict = {}
_booklore_shelf_filter_cache_lock = threading.Lock()
_BOOKLORE_SHELF_FILTER_TTL_SECONDS = 120

# KoSync PUT debounce state
_kosync_debounce: dict = {}  # {(abs_id, user_id): {'last_event': float, 'title': str, 'synced': bool, 'user_id', 'abs_id'}}
_kosync_debounce_lock = threading.Lock()
_device_sync_now_inflight: dict = {}  # {(abs_id, user_id): the sync-now or open-refresh thread running}
_device_sync_now_lock = threading.Lock()
_debounce_thread_started = False
_kosync_open_sessions: dict = {}  # {session_key: session_dict}
_kosync_open_sessions_lock = threading.Lock()
_KOSYNC_SESSION_GAP_SECONDS = 300
_KOSYNC_SESSION_MIN_SECONDS = 30
_KOSYNC_SESSION_MAX_SECONDS = 7200
_KOSYNC_PUT_DEBOUNCE_SECONDS_DEFAULT = 300
_KOSYNC_DEVICE_SESSION_REGISTRY_KEY = "KOSYNC_DEVICE_SESSION_REGISTRY"
_kosync_device_session_registry = None
_kosync_device_session_registry_lock = threading.Lock()
_kosync_recent_external_puts: dict = {}
_kosync_recent_external_puts_lock = threading.Lock()
_discovery_anchor_cache = LRUCache(capacity=1024)
# (document hash, abs_id) pairs whose CWA identity was already checked (#582).
_cwa_identity_checked = LRUCache(capacity=1024)
# A negative CWA identity check is retried after this long (CWA may checksum the file later).
_CWA_IDENTITY_RECHECK_SECONDS = 3600
_discovery_anchor_cache_lock = threading.Lock()
_KOREADER_STATS_MAX_BOOKS = 1000
_KOREADER_STATS_MAX_PAGE_STATS = 10000
_KOREADER_STATS_MERGE_LIMIT = 10000
_KOREADER_STATUS_MAX_BOOKS = 5000
_KOREADER_STATUS_MERGE_LIMIT = 5000
_DEVICE_HASH_PAIRS_MAX = 2000
_reported_hash_conflicts: set = set()
# KOReader's own vocabulary for sidecar summary.status. An unknown value is
# rejected rather than stored: these strings are written straight back into a
# device's sidecar, and a typo there is a status the reader can never clear.
_KOREADER_STATUS_VALUES = frozenset({'reading', 'complete', 'abandoned'})
# 'unread' is the bridge's CLEAR sentinel, not a KOReader status: a device applying
# it removes the sidecar's status. Devices may RECEIVE it but must never report it,
# so it is accepted on the merged response and refused on upload.
_KOREADER_STATUS_CLEARED = 'unread'
_BRIDGESYNC_LOG_MAX_LINES = 200
_BRIDGESYNC_LOG_MAX_LINE_CHARS = 1000
_BRIDGESYNC_LOG_MAX_PAYLOAD_BYTES = 64 * 1024

# Cached (device_index, synced_index) pairs, keyed by the exact inputs they
# were resolved from on the KoSync GET path.
#
# ``_respond_from_book_states`` is otherwise a pure-DB path, but resolving an
# XPath to a canonical index can cost a full EPUB parse: the EbookParser LRU is
# three entries by default and is shared with the sync scheduler, so a device
# GET frequently misses. Both XPaths are part of the key, so a new device PUT or
# a new bridge sync produces a new key on its own. The TTL only exists so a
# re-stamped EPUB behind an unchanged hash cannot pin a stale answer forever.
# Valid identical locators have an additional file-version key and can remain
# cached until that file changes or the bounded LRU evicts them.
_XPATH_INDEX_CACHE: "OrderedDict[tuple, tuple]" = OrderedDict()
_XPATH_INDEX_CACHE_LOCK = threading.Lock()
_XPATH_INDEX_CACHE_MAX_SIZE = 512
_XPATH_INDEX_CACHE_TTL_SECONDS = 600.0


def _xpath_index_cache_get(
    key: tuple,
) -> Optional[tuple]:
    """Return the cached (device_index, synced_index) pair for key, else None.

    A pair that failed to resolve is cached as ``(None, None)`` and returned as
    such, so an unresolvable locator does not re-parse the EPUB on every GET.
    A cache miss (absent or expired) falls through to the persistent per-file
    cache before giving up; only pairs prewarmed by the write path are ever
    persisted there, so a GET-time resolution stays RAM-only."""
    now = time.monotonic()
    with _XPATH_INDEX_CACHE_LOCK:
        entry = _XPATH_INDEX_CACHE.get(key)
        if entry is not None:
            device_index, synced_index, stored_at = entry
            versioned_success = len(key) == 5 and device_index is not None and synced_index is not None
            if versioned_success or now - stored_at <= _XPATH_INDEX_CACHE_TTL_SECONDS:
                _XPATH_INDEX_CACHE.move_to_end(key)
                return device_index, synced_index
            _XPATH_INDEX_CACHE.pop(key, None)

    # RAM miss. The persistent lookup runs OUTSIDE the cache lock — that lock is
    # never held across I/O. A cache read must not raise into the GET path.
    if not isinstance(key, tuple) or len(key) not in (4, 5):
        return None
    try:
        if _container is None:
            return None
        parser = _container.ebook_parser()
    except Exception:
        return None
    persisted = load_persisted_pair(key[:4], parser)
    if persisted is None or (len(key) == 5 and canonical_file_key(parser, key[1]) != key[4]):
        return None
    _xpath_index_cache_put(key, persisted[0], persisted[1])
    return persisted


def _xpath_index_cache_put(
    key: tuple,
    device_index: Optional[int],
    synced_index: Optional[int],
) -> None:
    """Cache a resolved index pair, evicting the oldest entry when full."""
    now = time.monotonic()
    with _XPATH_INDEX_CACHE_LOCK:
        if key not in _XPATH_INDEX_CACHE and len(_XPATH_INDEX_CACHE) >= _XPATH_INDEX_CACHE_MAX_SIZE:
            _XPATH_INDEX_CACHE.popitem(last=False)
        _XPATH_INDEX_CACHE[key] = (device_index, synced_index, now)
        _XPATH_INDEX_CACHE.move_to_end(key)


def _recent_external_put_ttl_seconds() -> int:
    configured = os.environ.get("KOSYNC_RECENT_EXTERNAL_PUT_SECONDS")
    if configured:
        try:
            return max(0, int(configured))
        except ValueError:
            logger.warning("Invalid KOSYNC_RECENT_EXTERNAL_PUT_SECONDS=%r; using default", configured, exc_info=True)
    return 600


def _record_recent_external_kosync_put(
    document_hash: str,
    device: str | None,
    device_id: str | None,
    percentage,
    now_ts: float,
    user_id=None,
) -> None:
    if not document_hash:
        return
    with _kosync_recent_external_puts_lock:
        _kosync_recent_external_puts[(document_hash, user_id)] = {
            "timestamp": now_ts,
            "device": device or "",
            "device_id": device_id or "",
            "percentage": float(percentage or 0),
        }


def _recent_external_kosync_put_metadata(document_hash: str | None, percentage=None, user_id=None) -> dict:
    if not document_hash:
        return {}
    now_ts = time.time()
    ttl = _recent_external_put_ttl_seconds()
    with _kosync_recent_external_puts_lock:
        entry = _kosync_recent_external_puts.get((document_hash, user_id))
        if not entry:
            return {}
        age = now_ts - float(entry.get("timestamp") or 0)
        if ttl <= 0 or age > ttl:
            _kosync_recent_external_puts.pop((document_hash, user_id), None)
            return {}

    if percentage is not None:
        try:
            if abs(float(entry.get("percentage") or 0) - float(percentage or 0)) > 0.0001:
                return {}
        except (TypeError, ValueError):
            return {}

    return {
        "_bridge_recent_external_put": True,
        "_bridge_recent_external_put_age_seconds": round(age, 3),
        "_bridge_recent_external_put_device": entry.get("device") or "",
        "_bridge_recent_external_put_device_id": entry.get("device_id") or "",
    }

_last_device_sync_activity: float = 0.0
_MANIFEST_CACHE_FILENAME = "device_sync_manifest.json"


def _manifest_cache_file() -> Optional[Path]:
    """On-disk home for the prebuilt manifest, or None if the data dir is unknown."""
    try:
        return Path(_container.data_dir()) / _MANIFEST_CACHE_FILENAME
    except Exception:
        return None


def _persist_manifest_cache(manifest: dict) -> None:
    """Save the built manifest so a restart does not start cold.

    Building one walks the whole catalogue — minutes on a large library — and the
    in-memory cache dies with the process, so a reader syncing just after a restart
    would otherwise block on an inline rebuild.
    """
    path = _manifest_cache_file()
    if path is None:
        return
    try:
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(manifest))
        os.replace(tmp, path)
    except Exception as e:
        logger.debug("Could not persist the device-sync manifest cache: %s", e)


def _load_persisted_manifest() -> Optional[dict]:
    """Load the last manifest written to disk, or None."""
    path = _manifest_cache_file()
    if path is None or not path.exists():
        return None
    try:
        manifest = json.loads(path.read_text())
    except Exception as e:
        logger.debug("Could not read the persisted device-sync manifest: %s", e)
        return None
    if not isinstance(manifest, dict) or "books" not in manifest:
        return None
    return manifest


def note_device_sync_activity() -> None:
    """Record that a reader is actively talking to the device-sync endpoints."""
    global _last_device_sync_activity
    _last_device_sync_activity = time.time()


def seconds_since_device_sync_activity() -> float:
    """Seconds since the last device-sync request, or a large number if never."""
    if not _last_device_sync_activity:
        return float("inf")
    return max(0.0, time.time() - _last_device_sync_activity)


def signal_manifest_rebuild() -> None:
    """Refresh used device-sync manifests as soon as the catalog changes."""
    _manifest_rebuild_event.set()
    if not _manifest_prebuilder_started:
        # A persisted manifest proves device sync was used before this restart.
        # Start now so a new match is ready before the next device request; keep
        # installs that have never used device sync idle (ref #342).
        path = _manifest_cache_file()
        if path is not None and path.exists():
            _start_manifest_prebuilder()


def _compute_manifest_revision(items, unavailable_abs_ids=()) -> str:
    """Deterministic revision over a manifest's book items.

    Mirrors KOReaderDeviceSyncService._compute_revision so a user-scoped manifest
    advertises a stable, content-derived revision the koplugin can diff — computed
    locally so serving never depends on rebuilding via the device-sync service."""
    digest_items = [
        {
            "abs_id": item.get("abs_id"),
            "filename": item.get("filename"),
            "content_hash": item.get("content_hash"),
            "size": item.get("size"),
            "shelves": item.get("shelves") or [],
        }
        for item in sorted(items, key=lambda value: str(value.get("abs_id")))
    ]
    if unavailable_abs_ids:
        # A kept-but-unresolvable book must change the revision, or its later removal is skipped.
        digest_items.append({"unavailable": sorted(str(abs_id) for abs_id in unavailable_abs_ids)})
    payload = json.dumps(digest_items, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _device_collection_source(credentials: Optional[dict] = None) -> str:
    source = str(resolve_setting(credentials, "DEVICE_SYNC_COLLECTION_SOURCE", "off") or "off").strip().lower()
    if source not in {"off", "grimmory", "hardcover", "calibre"}:
        source = "off"
    mode = str(resolve_setting(credentials, "DEVICE_SYNC_COLLECTIONS", "off") or "off").strip().lower()
    if source == "grimmory" and mode == "off":
        return "off"
    return source


def _split_csv(value: str) -> list[str]:
    return [part.strip() for part in str(value or "").split(",") if part.strip()]


def _manifest_fallback_policy(user_id) -> Optional[bool]:
    """Whether manifest collection resolution may fall back to the global config.

    Mirrors the app-wide policy (see _bind_request_user_context): only the
    primary admin inherits the shared os.environ settings/credentials, every
    other user is isolated to their own so one reader's shelves/lists never
    bleed into another's manifest. None when the user could not be read."""
    try:
        user = _database_service.get_user(user_id) if _database_service else None
    except Exception as e:
        logger.warning("Manifest fallback-policy lookup failed (user_id=%s): %s", user_id, e, exc_info=True)
        return None
    return global_fallback_allowed(_database_service, user)


def _manifest_fallback_allowed(user_id) -> bool:
    """_manifest_fallback_policy, with an unreadable user isolated (False, never None:
    resolve_setting only isolates on `is False`)."""
    return _manifest_fallback_policy(user_id) is True


_CREDENTIALS_LOOKUP_FAILED_KEY = "_credentials_lookup_failed"


def _booklore_credentials_for_manifest(user_id):
    if user_id is None or _database_service is None:
        return None
    try:
        credentials = _database_service.get_user_credentials(user_id)
    except Exception as e:
        logger.warning("Manifest Grimmory shelf credentials lookup failed (user_id=%s): %s", user_id, e, exc_info=True)
        return {_ALLOW_GLOBAL_FALLBACK_KEY: False, _CREDENTIALS_LOOKUP_FAILED_KEY: True}
    allowed = _manifest_fallback_policy(user_id)
    credentials[_ALLOW_GLOBAL_FALLBACK_KEY] = allowed is True
    if allowed is None:
        credentials[_CREDENTIALS_LOOKUP_FAILED_KEY] = True
    return credentials


def _booklore_shelf_cache_key(user_id, credentials: Optional[dict]) -> tuple:
    server = resolve_setting(credentials, "BOOKLORE_SERVER", "") or ""
    username = resolve_setting(credentials, "BOOKLORE_USER", "") or ""
    password = resolve_setting(credentials, "BOOKLORE_PASSWORD", "") or ""
    library_id = resolve_setting(credentials, "BOOKLORE_LIBRARY_ID", "") or ""
    secret_hash = hashlib.sha256(f"{username}\0{password}".encode("utf-8")).hexdigest()[:16]
    mode = str(resolve_setting(credentials, "DEVICE_SYNC_COLLECTIONS", "off") or "off").strip().lower()
    excludes = tuple(sorted(_split_csv(str(resolve_setting(credentials, "DEVICE_SYNC_EXCLUDED_SHELVES", "") or ""))))
    sync_shelf = resolve_setting(credentials, "BOOKLORE_SHELF_NAME", "") or ""
    global_sync_shelf = os.environ.get("BOOKLORE_SHELF_NAME", "") or ""
    return (user_id, server, library_id, secret_hash, mode, excludes, sync_shelf, global_sync_shelf)


def _is_booklore_manifest_book(book) -> bool:
    source = str(getattr(book, "ebook_source", "") or "").strip().lower()
    return source in {"booklore", "grimmory"} and bool(getattr(book, "ebook_source_id", None))


def _build_booklore_shelf_mapping(user_id) -> Optional[dict[str, list[str]]]:
    """Return Grimmory book id -> shelf names for the manifest user, cached daily."""
    credentials = _booklore_credentials_for_manifest(user_id)
    mode = str(resolve_setting(credentials, "DEVICE_SYNC_COLLECTIONS", "off") or "off").strip().lower()
    if mode == "off" or _database_service is None:
        return None

    cache_key = _booklore_shelf_cache_key(user_id, credentials)
    now = time.time()
    with _booklore_shelf_mapping_cache_lock:
        cached = _booklore_shelf_mapping_cache.get(cache_key)
        if cached and (now - cached["time"]) < _BOOKLORE_SHELF_MAPPING_TTL_SECONDS:
            return cached["mapping"]

    try:
        client = BookloreClient(database_service=_database_service, credentials=credentials)
        if not client.is_configured():
            return None
        excludes = _split_csv(str(resolve_setting(credentials, "DEVICE_SYNC_EXCLUDED_SHELVES", "") or ""))
        sync_shelves = [str(resolve_setting(credentials, "BOOKLORE_SHELF_NAME", "") or "").strip()]
        if credentials is None or credentials.get(_ALLOW_GLOBAL_FALLBACK_KEY):
            # Only a reader who inherits the global Grimmory config shares its sync shelf.
            sync_shelves.append(str(os.environ.get("BOOKLORE_SHELF_NAME", "") or "").strip())
        for sync_shelf in sync_shelves:
            if sync_shelf and sync_shelf not in excludes:
                excludes.append(sync_shelf)
        books = _database_service.get_books_by_status("active", user_id=user_id) if user_id else _database_service.get_books_by_status("active")
        target_book_ids = [
            str(book.ebook_source_id)
            for book in books
            if _is_booklore_manifest_book(book)
        ]
        mapping = client.get_book_shelf_mapping(
            mode=mode,
            excludes=excludes,
            target_book_ids=target_book_ids,
        )
        with _booklore_shelf_mapping_cache_lock:
            _booklore_shelf_mapping_cache[cache_key] = {"time": now, "mapping": mapping}
        return mapping
    except Exception as e:
        logger.warning("Manifest Grimmory shelf mapping failed (user_id=%s): %s", user_id, e, exc_info=True)
        with _booklore_shelf_mapping_cache_lock:
            cached = _booklore_shelf_mapping_cache.get(cache_key)
        return cached["mapping"] if cached else None


def _hardcover_list_cache_key(user_id, credentials: Optional[dict]) -> tuple:
    token = ""
    if credentials:
        token = str(credentials.get("HARDCOVER_TOKEN") or "")
    elif user_id is None:
        token = os.environ.get("HARDCOVER_TOKEN", "")
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()[:16] if token else ""
    mode = str(resolve_setting(credentials, "DEVICE_SYNC_HARDCOVER_LISTS", "all") or "all").strip().lower()
    names = tuple(sorted(_split_csv(str(resolve_setting(credentials, "DEVICE_SYNC_HARDCOVER_LIST_NAMES", "") or ""))))
    return (user_id, token_hash, mode, names)


def _hardcover_credentials_for_manifest(user_id):
    if user_id is None or _database_service is None:
        return None
    try:
        credentials = _database_service.get_user_credentials(user_id)
    except Exception as e:
        logger.warning("Manifest Hardcover list credentials lookup failed (user_id=%s): %s", user_id, e, exc_info=True)
        return {_ALLOW_GLOBAL_FALLBACK_KEY: False}
    credentials[_ALLOW_GLOBAL_FALLBACK_KEY] = _manifest_fallback_allowed(user_id)
    return credentials


def _build_hardcover_list_mapping(user_id) -> Optional[dict[str, list[str]]]:
    """Return Hardcover book id -> list names for the manifest user, cached daily."""
    credentials = _hardcover_credentials_for_manifest(user_id)
    cache_key = _hardcover_list_cache_key(user_id, credentials)
    now = time.time()
    with _hardcover_list_mapping_cache_lock:
        cached = _hardcover_list_mapping_cache.get(cache_key)
        if cached and (now - cached["time"]) < _HARDCOVER_LIST_MAPPING_TTL_SECONDS:
            return cached["mapping"]

    try:
        client = HardcoverClient(credentials=credentials)
        if not client.is_configured():
            return None
        lists = client.get_user_lists()
        if lists is None:
            raise RuntimeError("Hardcover lists could not be read")
        mode = str(resolve_setting(credentials, "DEVICE_SYNC_HARDCOVER_LISTS", "all") or "all").strip().lower()
        if mode == "selected":
            selected = {
                name.lower()
                for name in _split_csv(str(resolve_setting(credentials, "DEVICE_SYNC_HARDCOVER_LIST_NAMES", "") or ""))
            }
            lists = [entry for entry in lists if str(entry.get("name") or "").strip().lower() in selected]
        if not lists:
            mapping = {}
        else:
            list_names = {
                int(entry["id"]): str(entry.get("name") or "").strip()
                for entry in lists
                if entry.get("id") and str(entry.get("name") or "").strip()
            }
            memberships = client.get_list_book_memberships(list(list_names.keys()))
            if memberships is None:
                raise RuntimeError("Hardcover list memberships could not be read")
            mapping = {}
            for row in memberships:
                book_id = str(row.get("book_id") or "").strip()
                try:
                    list_id = int(row.get("list_id"))
                except (TypeError, ValueError):
                    continue
                if not book_id or list_id not in list_names:
                    continue
                mapping.setdefault(book_id, [])
                list_name = list_names[list_id]
                if list_name not in mapping[book_id]:
                    mapping[book_id].append(list_name)
        with _hardcover_list_mapping_cache_lock:
            _hardcover_list_mapping_cache[cache_key] = {"time": now, "mapping": mapping}
        return mapping
    except Exception as e:
        logger.warning("Manifest Hardcover list mapping failed (user_id=%s): %s", user_id, e, exc_info=True)
        with _hardcover_list_mapping_cache_lock:
            cached = _hardcover_list_mapping_cache.get(cache_key)
        return cached["mapping"] if cached else None


def _apply_hardcover_list_collections(manifest: dict, user_id) -> bool:
    """Set item shelves from Hardcover lists; False when no mapping could be applied."""
    mapping = _build_hardcover_list_mapping(user_id)
    if mapping is None or _database_service is None:
        return False
    try:
        details_by_abs = {
            str(getattr(details, "abs_id", "") or ""): details
            for details in _database_service.get_all_hardcover_details()
        }
    except Exception as e:
        logger.warning("Manifest Hardcover details lookup failed (user_id=%s): %s", user_id, e, exc_info=True)
        return False
    for item in manifest.get("books") or []:
        abs_id = str(item.get("abs_id") or "")
        if not abs_id:
            continue
        details = details_by_abs.get(abs_id)
        hardcover_book_id = str(getattr(details, "hardcover_book_id", "") or "").strip()
        if not hardcover_book_id:
            item.pop("shelves", None)
            continue
        item["shelves"] = mapping.get(hardcover_book_id) or ["Unsorted"]
    return True


def _apply_booklore_shelf_collections(manifest: dict, user_id) -> bool:
    """Set item shelves from Grimmory shelves; False when no mapping could be applied."""
    mapping = _build_booklore_shelf_mapping(user_id)
    if mapping is None or _database_service is None:
        return False
    try:
        books = _database_service.get_books_by_status("active", user_id=user_id) if user_id else _database_service.get_books_by_status("active")
    except Exception as e:
        logger.warning("Manifest Grimmory shelf book lookup failed (user_id=%s): %s", user_id, e, exc_info=True)
        return False
    books_by_abs = {str(book.abs_id): book for book in books}
    for item in manifest.get("books") or []:
        book = books_by_abs.get(str(item.get("abs_id") or ""))
        if not book or not _is_booklore_manifest_book(book):
            item.pop("shelves", None)
            continue
        source_id = str(getattr(book, "ebook_source_id", "") or "").strip()
        item["shelves"] = mapping.get(source_id) or ["Unsorted"]
    return True


def _apply_calibre_column_collections(manifest: dict, user_id, calibre_ids_out: Optional[dict] = None) -> bool:
    """Set each item's shelves from the user's Calibre custom columns.

    Returns False when no mapping could be applied. ``calibre_ids_out`` receives
    ``{abs_id: calibre_id}`` for the items that resolved a Calibre id.
    """
    credentials = _booklore_credentials_for_manifest(user_id)
    labels = _split_csv(str(resolve_setting(credentials, "DEVICE_SYNC_CALIBRE_COLUMNS", "") or ""))
    if not labels or _database_service is None:
        return False
    prefix = str(resolve_setting(credentials, "DEVICE_SYNC_CALIBRE_COLLECTION_PREFIX", "") or "")
    try:
        library_dirs = _container.ebook_parser().search_dirs() if _container is not None else ()
    except Exception as e:
        logger.warning("Manifest Calibre library folders unavailable (user_id=%s): %s", user_id, e, exc_info=True)
        library_dirs = ()
    mapping = calibre_column_memberships(labels, library_dirs)
    if mapping is None:
        return False
    try:
        books = _database_service.get_books_by_status("active", user_id=user_id) if user_id else _database_service.get_books_by_status("active")
    except Exception as e:
        logger.warning("Manifest Calibre collection book lookup failed (user_id=%s): %s", user_id, e, exc_info=True)
        return False
    books_by_abs = {str(book.abs_id): book for book in books}
    items = manifest.get("books") or []
    calibre_ids = []
    try:
        item_books = [books_by_abs.get(str(item.get("abs_id") or "")) for item in items]
        known_ids = _database_service.get_calibre_book_ids(
            name
            for book in item_books if book is not None
            for name in (getattr(book, "original_ebook_filename", None), book.ebook_filename)
        )
        for book in item_books:
            calibre_id = None
            if book is not None:
                if getattr(book, "ebook_source", None) == "CWA":
                    calibre_id = str(getattr(book, "ebook_source_id", "") or "").strip() or None
                # Device sync delivers original_ebook_filename first, so try it first too.
                for filename in (getattr(book, "original_ebook_filename", None), book.ebook_filename):
                    if calibre_id is None and filename:
                        calibre_id = known_ids.get(filename)
            calibre_ids.append(calibre_id)
    except Exception as e:
        logger.warning("Manifest Calibre book id lookup failed (user_id=%s): %s", user_id, e, exc_info=True)
        return False
    for item, calibre_id in zip(items, calibre_ids):
        if calibre_id is None:
            item.pop("shelves", None)
            continue
        if calibre_ids_out is not None:
            calibre_ids_out[str(item.get("abs_id") or "")] = str(calibre_id)
        item["shelves"] = [prefix + name for name in mapping.get(str(calibre_id)) or ["Unsorted"]]
    return True


def _apply_user_collection_source(manifest: dict, user_id) -> bool:
    """Apply the user's collection source to the manifest items; False when nothing was applied."""
    credentials = _booklore_credentials_for_manifest(user_id)
    source = _device_collection_source(credentials)
    if source == "grimmory":
        return _apply_booklore_shelf_collections(manifest, user_id)
    if source == "hardcover":
        return _apply_hardcover_list_collections(manifest, user_id)
    if source == "calibre":
        return _apply_calibre_column_collections(manifest, user_id)
    return False


class ManifestShelfFilterUnavailable(Exception):
    """The device-sync shelf filter cannot be evaluated, so no manifest may be served."""


class ManifestOwnershipUnavailable(Exception):
    """The device user's manifest ownership cannot be verified safely."""


def _booklore_shelf_members(user_id, credentials: Optional[dict], shelf_names: list[str]) -> set[str]:
    wanted = tuple(sorted({name.casefold() for name in shelf_names}))
    cache_key = (_booklore_shelf_cache_key(user_id, credentials), wanted)
    now = time.time()
    with _booklore_shelf_filter_cache_lock:
        cached = _booklore_shelf_filter_cache.get(user_id)
    if cached and cached["key"] != cache_key:
        cached = None
    if cached and (now - cached["time"]) < _BOOKLORE_SHELF_FILTER_TTL_SECONDS:
        return cached["members"]

    condition_logger = get_persistent_condition_logger()
    failure = None
    shelves = None
    try:
        if user_id is None:
            client = _container.booklore_client()
        else:
            client = _container.user_client_registry().get_clients(user_id).booklore_client
        if not client.is_configured():
            reason = "Grimmory is not configured for this reader"
        else:
            shelves = client.get_shelf_book_ids(shelf_names)
            if shelves is None:
                reason = "Grimmory shelves could not be read"
            elif not shelves:
                reason = "none of the shelves %s exist in Grimmory" % ", ".join(sorted(shelf_names))
    except Exception as e:
        failure = e
        reason = str(e) or type(e).__name__

    if shelves:
        members = set().union(*shelves.values())
        with _booklore_shelf_filter_cache_lock:
            _booklore_shelf_filter_cache[user_id] = {"key": cache_key, "time": now, "members": members}
        for condition in ("stale", "withheld"):
            condition_logger.resolve(
                logger, f"manifest-shelf-filter-{condition}:{user_id}",
                "Device-sync shelf filter can read Grimmory again (user_id=%s)", user_id,
            )
        return members
    if cached:
        condition_logger.warn(
            logger, f"manifest-shelf-filter-stale:{user_id}",
            "Device-sync shelf filter is using its last known shelf membership (user_id=%s): %s",
            user_id, reason, exc_info=failure,
        )
        return cached["members"]
    raise ManifestShelfFilterUnavailable(reason) from failure


def _apply_manifest_shelf_filter(items: list, user_id, credentials: Optional[dict],
                                 active_books: Optional[list] = None) -> list:
    shelf_names = _split_csv(str(resolve_setting(credentials, "DEVICE_SYNC_SHELF_FILTER", "") or ""))
    if not shelf_names:
        return items
    if active_books is None:
        active_books = _database_service.get_books_by_status("active")
    grimmory_ids = {
        str(book.abs_id): str(book.ebook_source_id)
        for book in active_books
        if _is_booklore_manifest_book(book)
    }
    members = _booklore_shelf_members(user_id, credentials, shelf_names)
    return [
        item for item in items
        if grimmory_ids.get(str(item.get("abs_id") or "")) in members
    ]


def _scope_manifest_to_user(manifest, user_id):
    """Return a copy of the manifest containing only the books owned by `user_id`.

    The prebuilt manifest cache covers every active book (one global build); each
    device must only receive its own user's matches, so we filter at serve time
    by ownership and recompute the revision over the trimmed set. `user_id` None
    (single-user install / no accounts) serves the manifest unscoped; when the
    user owns the whole manifest the original (revision included) is returned."""
    if not manifest or _database_service is None:
        return manifest
    if user_id is None:
        scoped = dict(manifest)
        scoped["books"] = [dict(item) for item in manifest.get("books") or []]
        scoped["books"] = _apply_manifest_shelf_filter(scoped["books"], user_id, None)
        _apply_user_collection_source(scoped, user_id)
        scoped["revision"] = _compute_manifest_revision(scoped["books"], scoped.get("unavailable_abs_ids"))
        return scoped
    try:
        owned_books = _database_service.get_books_by_status("active", user_id=user_id)
    except Exception as e:
        logger.warning("Manifest user-scoping failed (user_id=%s): %s", user_id, e, exc_info=True)
        raise ManifestOwnershipUnavailable from e
    owned_ids = {str(book.abs_id) for book in owned_books}
    all_books = manifest.get("books") or []
    books = [dict(item) for item in all_books if str(item.get("abs_id")) in owned_ids]
    credentials = _booklore_credentials_for_manifest(user_id)
    books = _apply_manifest_shelf_filter(books, user_id, credentials, owned_books)
    unavailable = manifest.get("unavailable_abs_ids") or []
    owned_unavailable = [abs_id for abs_id in unavailable if str(abs_id) in owned_ids]
    if (len(books) == len(all_books) and len(owned_unavailable) == len(unavailable)
            and _device_collection_source(credentials) == "off"):
        return manifest
    scoped = dict(manifest)
    scoped["books"] = books
    scoped["unavailable_abs_ids"] = owned_unavailable
    _apply_user_collection_source(scoped, user_id)
    scoped["revision"] = _compute_manifest_revision(scoped["books"], scoped.get("unavailable_abs_ids"))
    return scoped


def _manifest_prebuilder_loop() -> None:
    """Daemon thread: rebuild the manifest cache when signaled, or as a backstop.

    Catalog changes signal this loop directly (DatabaseService fires a
    catalog-change callback on book create/delete/catalog-field changes), so the
    timeout is only a safety net for unannounced changes -- chiefly a book's bytes
    changing on disk while its catalog row stays put. It is deliberately long:
    a short interval rebuilt an unchanged manifest hundreds of times a day.
    """
    global _manifest_cache
    _REBUILD_INTERVAL = 1800
    logger.info("Manifest prebuilder thread started")
    while True:
        _manifest_rebuild_event.wait(timeout=_REBUILD_INTERVAL)
        _manifest_rebuild_event.clear()
        service = _get_koreader_device_sync_service()
        if not service:
            continue
        try:
            manifest = service.build_manifest()
            with _manifest_cache_lock:
                _manifest_cache = manifest
            _persist_manifest_cache(manifest)
            logger.debug(
                "Manifest cache rebuilt (%d books, revision=%.8s)",
                len(manifest.get("books", [])),
                manifest.get("revision", ""),
            )
        except Exception as e:
            logger.error("Manifest prebuilder error: %s", e, exc_info=True)


def _start_manifest_prebuilder() -> None:
    global _manifest_prebuilder_started
    with _manifest_cache_lock:
        if not _manifest_prebuilder_started:
            threading.Thread(target=_manifest_prebuilder_loop, daemon=True).start()
            _manifest_prebuilder_started = True


def init_kosync_server(database_service, container, manager, ebook_dir=None):
    """Initialize KoSync server with required dependencies."""
    global _database_service, _container, _manager, _ebook_dir, _kosync_device_session_registry
    _database_service = database_service
    _container = container
    _manager = manager
    _ebook_dir = ebook_dir
    _kosync_device_session_registry = None
    _catalog_changed()
    register_callback = getattr(database_service, "register_catalog_change_callback", None)
    if callable(register_callback):
        register_callback(_catalog_changed)
    # First-time device sync starts the prebuilder on request. After that,
    # catalog-change signals can start it again following a restart.


def _get_koreader_device_sync_service():
    if not _container:
        return None
    try:
        return _container.koreader_device_sync_service()
    except Exception as e:
        logger.warning(f"KOReader device-sync service unavailable: {e}", exc_info=True)
        return None


def _record_kosync_event(abs_id: str, title: str, user_id=None) -> None:
    """Record a KoSync PUT event for debounced sync triggering.

    `user_id` is the BookBridge user the device authenticated as; the debounced
    sync runs for that user only (a device PUT is one person's progress)."""
    with _kosync_debounce_lock:
        # Key by (abs_id, user_id): two users reading the same shared book must
        # each get their own debounced sync — a bare abs_id key lets the second
        # PUT overwrite the first, dropping that user's cross-service propagation.
        _kosync_debounce[(abs_id, user_id)] = {
            'last_event': time.time(),
            'title': title,
            'synced': False,
            'user_id': user_id,
            'abs_id': abs_id,
        }
    _start_kosync_debounce_thread()


def _start_kosync_debounce_thread() -> None:
    """Start the debounce loop once per process (the test suite turns this into a no-op)."""
    global _debounce_thread_started
    if not _debounce_thread_started:
        _debounce_thread_started = True
        threading.Thread(target=_kosync_debounce_loop, daemon=True, name="kosync-debounce").start()


def _normalize_kosync_device_value(value: str | None) -> str:
    return (value or "").strip().lower()


def _is_internal_kosync_device(device: str | None, device_id: str | None = None) -> bool:
    normalized_device = _normalize_kosync_device_value(device)
    normalized_device_id = _normalize_kosync_device_value(device_id)
    return normalized_device in ("abs-sync-bot", "abs-kosync-bridge") or normalized_device_id in (
        "abs-sync-bot",
        "abs-kosync-bridge",
    )


def _record_external_kosync_observation(kosync_doc, percentage, device: str | None, user_id) -> None:
    """Record one device-reported position on the book's observation trail.

    Called before furthest-wins decides anything, so a report the guard goes on to
    reject still counts as evidence of where that reader is.
    """
    linked_abs_id = getattr(kosync_doc, "linked_abs_id", None) if kosync_doc else None
    if not linked_abs_id:
        return
    try:
        observation_trail.record_observation(
            "KoSync", linked_abs_id, percentage, source="put",
            user_id=user_id, device=device or "",
        )
    except Exception as trail_err:
        logger.debug(f"Could not record KoSync observation: {trail_err}", exc_info=True)


def _backward_move_is_corroborated(kosync_doc, device: str | None, user_id) -> bool:
    """Whether this DEVICE has proved a backward move by reading on from it.

    Furthest-wins defends one device's position against another's, and the only thing
    that tells a deliberate rewind apart from a stale reader being opened is what the
    device does NEXT — which is exactly what the trail records. So ask it about this
    device alone: a second device reporting where it already sits must never answer
    for the reader who actually moved. One report is what opening a stale reader looks
    like, and never qualifies.
    """
    if not env_truthy("SYNC_TRUST_CORROBORATED_REWIND", "true"):
        return False
    linked_abs_id = getattr(kosync_doc, "linked_abs_id", None) if kosync_doc else None
    if not linked_abs_id or not device:
        return False
    try:
        corroboration = observation_trail.evaluate(
            "KoSync", linked_abs_id, user_id=user_id, device=device,
        )
    except Exception as trail_err:
        logger.warning(
            "KOSync: could not evaluate rewind corroboration for %s: %s",
            linked_abs_id, trail_err, exc_info=True,
        )
        return False
    if corroboration.corroborated:
        logger.info(
            "KOSync: rewind corroboration for '%s' on %s — %s",
            device, linked_abs_id, corroboration.describe(),
        )
    return corroboration.corroborated


def _get_kosync_device_key(device: str | None, device_id: str | None) -> str:
    normalized_device_id = (device_id or "").strip()
    if normalized_device_id:
        return normalized_device_id
    return _normalize_kosync_device_value(device)


def _load_kosync_device_session_registry() -> dict:
    global _kosync_device_session_registry
    with _kosync_device_session_registry_lock:
        if _kosync_device_session_registry is None:
            if not _database_service:
                _kosync_device_session_registry = {}
            else:
                loaded = _database_service.get_json_setting(_KOSYNC_DEVICE_SESSION_REGISTRY_KEY, default={})
                _kosync_device_session_registry = loaded if isinstance(loaded, dict) else {}
        return dict(_kosync_device_session_registry)


def _save_kosync_device_session_registry(registry: dict) -> None:
    global _kosync_device_session_registry
    with _kosync_device_session_registry_lock:
        _kosync_device_session_registry = dict(registry)
        if _database_service:
            _database_service.set_json_setting(_KOSYNC_DEVICE_SESSION_REGISTRY_KEY, _kosync_device_session_registry)


def _get_kosync_device_session_entry(device: str | None, device_id: str | None) -> dict | None:
    device_key = _get_kosync_device_key(device, device_id)
    if not device_key:
        return None
    registry = _load_kosync_device_session_registry()
    entry = registry.get(device_key)
    return dict(entry) if isinstance(entry, dict) else None


def _upsert_kosync_device_session_entry(
    device: str | None,
    device_id: str | None,
    mode: str,
    source: str,
    last_document_hash: str | None = None,
    seen_time: datetime | None = None,
) -> bool:
    device_key = _get_kosync_device_key(device, device_id)
    if not device_key:
        return False

    now_iso = (seen_time or utcnow()).isoformat() + "Z"
    registry = _load_kosync_device_session_registry()
    existing = registry.get(device_key) if isinstance(registry.get(device_key), dict) else {}
    first_seen = existing.get("first_seen") or now_iso

    registry[device_key] = {
        "mode": mode,
        "device": device or existing.get("device"),
        "device_id": device_id or existing.get("device_id"),
        "source": source,
        "first_seen": first_seen,
        "last_seen": now_iso,
        "last_document_hash": last_document_hash or existing.get("last_document_hash"),
    }
    _save_kosync_device_session_registry(registry)
    return True


def _supports_estimated_kosync_sessions(device: str | None, device_id: str | None) -> bool:
    """Estimate KOSync sessions for any classified-or-unclassified non-plugin device."""
    device_key = _get_kosync_device_key(device, device_id)
    if not device_key:
        return False

    entry = _get_kosync_device_session_entry(device, device_id)
    if not entry:
        return True

    mode = (entry.get("mode") or "").strip().lower()
    if mode in ("plugin", "ignored"):
        return False
    return True


def _get_kosync_put_debounce_seconds() -> int:
    """Return the KoSync PUT debounce interval in seconds."""
    try:
        value = int(os.environ.get("KOSYNC_PUT_DEBOUNCE_SECONDS", str(_KOSYNC_PUT_DEBOUNCE_SECONDS_DEFAULT)))
        return max(0, value)
    except ValueError:
        return _KOSYNC_PUT_DEBOUNCE_SECONDS_DEFAULT


def _get_kosync_session_key(doc_hash: str, device: str, device_id: str) -> str:
    device_key = _get_kosync_device_key(device, device_id) or "unknown"
    return f"{doc_hash}::{device_key}"


def _get_kosync_session_type(book) -> str:
    ebook_filename = (getattr(book, "ebook_filename", None) or "").lower()
    if ebook_filename.endswith(".epub"):
        return "EPUB"
    if ebook_filename.endswith(".pdf"):
        return "PDF"
    return "EBOOK"


def _persist_grouped_kosync_session(session_data: dict) -> None:
    if not _supports_estimated_kosync_sessions(session_data["device"], session_data["device_id"]):
        logger.debug(
            "KOSync estimated session skipped for '%s' (device '%s' classified as plugin/ignored)",
            session_data["title"],
            session_data["device"] or "unknown",
        )
        return

    duration_seconds = int(session_data["last_time"] - session_data["start_time"])
    if duration_seconds < _KOSYNC_SESSION_MIN_SECONDS or duration_seconds > _KOSYNC_SESSION_MAX_SECONDS:
        return

    _database_service.record_reading_session(
        abs_id=session_data["abs_id"],
        session_type=session_data["session_type"],
        start_time=session_data["start_time"],
        end_time=session_data["last_time"],
        duration_seconds=duration_seconds,
        start_progress=session_data["start_progress"],
        end_progress=session_data["last_progress"],
        leader_client=f"KoSync:{session_data['device'] or 'unknown'}",
    )
    logger.info(
        "KOSync session recorded for '%s' from %s: %.2f%% -> %.2f%% over %ss",
        session_data["title"],
        session_data["device"] or "unknown",
        float(session_data["start_progress"]) * 100.0,
        float(session_data["last_progress"]) * 100.0,
        duration_seconds,
    )

    if (
        env_truthy("GRIMMORY_READING_SESSIONS", "true")
        and _manager
        and hasattr(_manager, "booklore_client")
        and _manager.booklore_client
        and _manager.booklore_client.is_configured()
        and hasattr(_manager, "_resolve_grimmory_ebook_id")
    ):
        try:
            book = _database_service.get_book(session_data["abs_id"])
            grimmory_id = _manager._resolve_grimmory_ebook_id(book) if book else None
            if grimmory_id:
                _manager.booklore_client.create_reading_session(
                    book_id=int(grimmory_id),
                    start_time=session_data["start_time"],
                    end_time=session_data["last_time"],
                    start_progress=session_data["start_progress"],
                    end_progress=session_data["last_progress"],
                    book_type=session_data["session_type"],
                )
        except Exception as e:
            logger.warning("KOSync session forwarding failed for '%s': %s", session_data["abs_id"], e, exc_info=True)

def _discard_open_kosync_session(document_hash: str | None, device: str | None, device_id: str | None) -> bool:
    if not document_hash:
        return False
    session_key = _get_kosync_session_key(document_hash, device, device_id)
    with _kosync_open_sessions_lock:
        removed = _kosync_open_sessions.pop(session_key, None) is not None
    logger.debug(
        "_discard_open_kosync_session: key='%s' found=%s",
        session_key,
        removed,
    )
    return removed


def _discard_open_kosync_sessions_for_book(abs_id: str) -> list[dict]:
    """Remove and return all open estimated sessions for a given book, matched by abs_id.

    Used as a fallback when the document-hash/device key-based discard cannot resolve
    the session key (e.g. because the KosyncDocument has no device info populated).
    """
    with _kosync_open_sessions_lock:
        keys = [k for k, v in _kosync_open_sessions.items() if v.get("abs_id") == abs_id]
        removed = [_kosync_open_sessions.pop(k) for k in keys]
    if removed:
        logger.debug(
            "_discard_open_kosync_sessions_for_book: abs_id='%s' discarded %d session(s): %s",
            abs_id,
            len(removed),
            [s.get("device") or "unknown" for s in removed],
        )
    return removed


def _flush_stale_kosync_sessions(now_ts: float | None = None) -> None:
    if not _database_service:
        return

    current_ts = now_ts if now_ts is not None else time.time()
    stale_sessions = []
    with _kosync_open_sessions_lock:
        stale_keys = [
            key for key, data in _kosync_open_sessions.items()
            if (current_ts - data["last_time"]) > _KOSYNC_SESSION_GAP_SECONDS
        ]
        for key in stale_keys:
            stale_sessions.append(_kosync_open_sessions.pop(key))

    for session_data in stale_sessions:
        logger.debug(
            "KOSync session stale-finalize for doc %s from %s: %.2f%% -> %.2f%% over %ss",
            session_data["document_hash"],
            session_data["device"] or "unknown",
            float(session_data["start_progress"]) * 100.0,
            float(session_data["last_progress"]) * 100.0,
            int(session_data["last_time"] - session_data["start_time"]),
        )
        _persist_grouped_kosync_session(session_data)


def _update_grouped_kosync_session(book, doc_hash: str, device: str, device_id: str, percentage, now_ts: float) -> None:
    if not _database_service or not book or not _supports_estimated_kosync_sessions(device, device_id):
        return

    current_progress = float(percentage or 0.0)
    session_key = _get_kosync_session_key(doc_hash, device, device_id)
    new_session = {
        "abs_id": book.abs_id,
        "title": getattr(book, "abs_title", book.abs_id),
        "document_hash": doc_hash,
        "device": device,
        "device_id": device_id,
        "session_type": _get_kosync_session_type(book),
        "start_time": now_ts,
        "last_time": now_ts,
        "start_progress": current_progress,
        "last_progress": current_progress,
    }

    session_to_finalize = None
    with _kosync_open_sessions_lock:
        existing = _kosync_open_sessions.get(session_key)
        if not existing:
            _kosync_open_sessions[session_key] = new_session
            logger.debug(
                "KOSync session opened for doc %s from %s at %.2f%%",
                doc_hash,
                device or "unknown",
                current_progress * 100.0,
            )
            existing = None
        elif existing["abs_id"] != book.abs_id or (now_ts - existing["last_time"]) > _KOSYNC_SESSION_GAP_SECONDS:
            session_to_finalize = existing
            _kosync_open_sessions[session_key] = new_session
            logger.debug(
                "KOSync session split for doc %s from %s after gap/book change: new start %.2f%%",
                doc_hash,
                device or "unknown",
                current_progress * 100.0,
            )
        elif current_progress > float(existing["last_progress"]) + 0.0001:
            existing["last_time"] = now_ts
            existing["last_progress"] = current_progress
            logger.debug(
                "KOSync session extended for doc %s from %s to %.2f%%",
                doc_hash,
                device or "unknown",
                current_progress * 100.0,
            )
        else:
            logger.debug(
                "KOSync session heartbeat ignored for doc %s from %s at %.2f%% (last forward %.2f%%)",
                doc_hash,
                device or "unknown",
                current_progress * 100.0,
                float(existing["last_progress"]) * 100.0,
            )

    if session_to_finalize:
        _persist_grouped_kosync_session(session_to_finalize)

    _start_kosync_debounce_thread()


def _kosync_debounce_loop() -> None:
    """Check every 10s for books that stopped receiving KoSync PUTs."""
    while True:
        time.sleep(10)
        now = time.time()
        debounce_seconds = _get_kosync_put_debounce_seconds()
        _flush_stale_kosync_sessions(now)
        to_sync = []

        with _kosync_debounce_lock:
            for _key, info in _kosync_debounce.items():
                if not info['synced'] and (now - info['last_event']) > debounce_seconds:
                    info['synced'] = True
                    to_sync.append((info['abs_id'], info['title'], info.get('user_id')))

        for abs_id, title, user_id in to_sync:
            if _manager:
                logger.info(f"⚡ KOSync PUT: Triggering sync for '{title}' (debounced)")
                # A device PUT is one user's progress: sync that user only when
                # known; otherwise (single-user/global) sync all eligible users.
                if user_id is not None:
                    target, kwargs = _manager.sync_cycle, {'target_abs_id': abs_id, 'user_id': user_id}
                else:
                    target, kwargs = _manager.run_sync_for_all_users, {'target_abs_id': abs_id}
                threading.Thread(target=target, kwargs=kwargs, daemon=True).start()

        # Clean up entries older than the same debounce window.
        with _kosync_debounce_lock:
            stale = [k for k, v in _kosync_debounce.items() if now - v['last_event'] > debounce_seconds]
            for k in stale:
                del _kosync_debounce[k]


def _kosync_creds_match(presented_key: str, stored_secret: str) -> bool:
    """KOReader sends either the raw key or its md5 hash. Compared in constant time."""
    if not isinstance(presented_key, str) or not presented_key or not stored_secret:
        return False
    presented = presented_key.encode("utf-8")
    return (
        hmac.compare_digest(presented, stored_secret.encode("utf-8"))
        or hmac.compare_digest(presented, hash_kosync_key(stored_secret).encode("utf-8"))
    )


def _kosync_trusted_proxies() -> list:
    """Reverse proxies whose X-Forwarded-For names the KoSync client, read per call.

    KOSYNC_TRUSTED_PROXIES is a comma-separated list of IPs/CIDRs; blank means
    localhost only. Malformed entries are skipped, never widening the list.
    """
    raw = os.environ.get('KOSYNC_TRUSTED_PROXIES', '') or ''
    entries = [part.strip() for part in raw.replace('\n', ',').split(',') if part.strip()]
    networks = []
    for entry in entries or _LOOPBACK_PROXY_NETWORKS:
        try:
            networks.append(ipaddress.ip_network(entry, strict=False))
        except ValueError:
            get_persistent_condition_logger().warn(
                logger,
                f"kosync_bad_proxy_entry:{entry}",
                "⚠️ KOSYNC_TRUSTED_PROXIES entry %s is not a valid IP or CIDR — ignoring it",
                entry,
            )
    return networks


def _kosync_client_address() -> str:
    """The KoSync client's address for rate limiting.

    The TCP peer, unless the peer is a trusted proxy: then the right-most
    X-Forwarded-For hop that is not itself a trusted proxy. Behind a proxy every
    request otherwise shares the proxy's address, and five bad keys from anyone
    would lock the real reader out.
    """
    networks = _kosync_trusted_proxies()

    def trusted(address: str) -> bool:
        try:
            ip = ipaddress.ip_address(address)
        except ValueError:
            return False
        return any(ip in network for network in networks)

    peer = (request.remote_addr or "").strip()
    if not trusted(peer):
        return peer
    hops = [hop.strip() for hop in request.headers.get("X-Forwarded-For", "").split(",") if hop.strip()]
    for hop in reversed(hops):
        if not trusted(hop):
            return hop
    return peer


def _authenticate_kosync_limited(username, key) -> tuple[bool, Optional[int], bool]:
    """authenticate_kosync behind the attempt limiter.

    Returns (authenticated, user_id, limited). The attempt is counted before the
    credentials are checked, so parallel guesses cannot outrun the limit; a limited
    request is refused unchecked and a success clears that username's attempts.
    """
    reservation = _AUTH_LIMITER.reserve(username, _kosync_client_address())
    if reservation is None:
        return False, None, True
    authenticated, user_id = authenticate_kosync(username, key)
    if authenticated:
        _AUTH_LIMITER.succeeded(reservation)
    return authenticated, user_id, False


def _kosync_user_may_access_book(book) -> bool:
    user_id = getattr(g, "kosync_user_id", None)
    if user_id is None or book is None:
        return True
    return bool(_database_service.is_user_linked(user_id, book.abs_id))


def _defer_kosync_book_access(doc_id: str, book, *, source: str, discover: bool = True):
    """Keep a foreign mapping private while discovery verifies the user's copy."""
    user_id = getattr(g, "kosync_user_id", None)
    if discover:
        logger.warning(
            "KOSync: hash '%s' resolved to book '%s' but user %s has no UserBook claim; "
            "attempting user-scoped auto-discovery",
            doc_id,
            book.abs_id,
            user_id,
        )
        if _is_valid_hex_hash(doc_id):
            _schedule_auto_discovery(doc_id, user_id=user_id, source=source)
    else:
        logger.info(
            "KOSync: Not claiming '%s' for user %s from %s of %s: a match waits for this reader to read forward",
            book.abs_id,
            user_id,
            source,
            doc_id,
        )
    if source == "get":
        return jsonify({"message": "Document not found on server"}), 404
    return jsonify({"error": "Document not found"}), 404


def authenticate_kosync(username: str, key: str):
    """Authenticate a KOReader (username, key).

    Returns (authenticated, user_id). Multi-user: each user stores their own
    KOSYNC_USER/KOSYNC_KEY, so different e-readers authenticate as different
    users. Falls back to the global KOSYNC_USER/KEY (single-user setup), in
    which case user_id is the default/admin user (or None if no users exist —
    still authenticated, scoping then falls back to the default).
    """
    if not isinstance(username, str) or not isinstance(key, str) or not username or not key:
        return False, None

    # 1. Per-user credentials
    if _database_service is not None and hasattr(_database_service, "list_users"):
        try:
            for u in _database_service.list_users():
                if not getattr(u, "active", 1):
                    continue
                creds = _database_service.get_user_credentials(u.id)
                ku, kk = creds.get("KOSYNC_USER"), creds.get("KOSYNC_KEY")
                if ku and username.lower() == ku.lower() and _kosync_creds_match(key, kk):
                    return True, u.id
        except Exception as e:
            logger.debug(f"KoSync user resolve (per-user) failed: {e}")

    # 2. Global fallback -> default (admin) user
    g_user = os.environ.get("KOSYNC_USER")
    g_pw = os.environ.get("KOSYNC_KEY")
    if g_user and username.lower() == g_user.lower() and _kosync_creds_match(key, g_pw):
        try:
            default_uid = _database_service._default_user_id() if _database_service else None
        except Exception:
            # A failed lookup must not pass as "no users": user_id None skips every book-claim check.
            logger.warning("KOSync: could not resolve the default user for the global login; refusing it",
                           exc_info=True)
            return False, None
        return True, default_uid
    return False, None


def kosync_auth_required(f):
    """Decorator for KOSync authentication. Resolves the device to a BookBridge
    user and scopes the request's state reads/writes to that user."""
    @wraps(f)
    def decorated_function(*args, **kwargs):
        user = request.headers.get('x-auth-user')
        key = request.headers.get('x-auth-key')
        authenticated, user_id, limited = _authenticate_kosync_limited(user, key)
        if limited:
            return jsonify({"error": "Too many authentication attempts"}), 429
        if not authenticated:
            logger.warning(f"⚠️ KOSync Integrated Server: Unauthorized access attempt from '{request.remote_addr}' (user: '{user}')")
            return jsonify({"error": "Unauthorized"}), 401

        g.kosync_user_id = user_id
        token = set_current_user_id(user_id)
        try:
            return f(*args, **kwargs)
        finally:
            reset_current_user_id(token)
    return decorated_function


# ---------------- KOSync Protocol Endpoints ----------------

@kosync_sync_bp.route('/healthcheck')
@kosync_sync_bp.route('/koreader/healthcheck')
def kosync_healthcheck():
    """KOSync connectivity check"""
    return "OK", 200


@kosync_sync_bp.route('/users/auth', methods=['GET'])
@kosync_sync_bp.route('/koreader/users/auth', methods=['GET'])
def kosync_users_auth():
    """KOReader auth check - validates credentials per kosync-dotnet spec"""
    user = request.headers.get('x-auth-user')
    key = request.headers.get('x-auth-key')

    if not user or not key:
        logger.warning(f"⚠️ KOSync Auth: Missing credentials from '{request.remote_addr}'")
        return jsonify({"message": "Invalid credentials"}), 401

    authenticated, _, limited = _authenticate_kosync_limited(user, key)
    if limited:
        return jsonify({"message": "Too many authentication attempts"}), 429
    if authenticated:
        logger.debug(f"KOSync Auth: User '{user}' authenticated successfully")
        return jsonify({"username": user}), 200

    logger.warning(f"⚠️ KOSync Auth: Failed auth attempt for user '{user}' from '{request.remote_addr}'")
    return jsonify({"message": "Unauthorized"}), 401


@kosync_sync_bp.route('/users/create', methods=['POST'])
@kosync_sync_bp.route('/koreader/users/create', methods=['POST'])
def kosync_users_create():
    """KOReader user registration check.

    BookBridge manages accounts in its web UI, not via KOReader registration, so
    nothing is created here. It succeeds only when the username/password already
    match configured KoSync credentials (global or per-user), exactly like
    /users/login. Acknowledging any other name would tell the client the account
    exists and every following /users/auth would fail (#446). It echoes back the
    *requested* username (never the server's configured KOSYNC_USER) to avoid
    disclosing credentials to an unauthenticated caller.
    """
    data = request.get_json(silent=True) or {}
    requested = data.get("username") or request.form.get("username") or ""
    password = data.get("password") or request.form.get("password") or ""

    authenticated, _, limited = _authenticate_kosync_limited(requested, password)
    if limited:
        return jsonify({"message": "Too many authentication attempts"}), 429
    if not authenticated:
        logger.warning(
            f"⚠️ KOSync Create: Registration refused for unconfigured user '{requested}' from "
            f"'{request.remote_addr}' — accounts are set up in BookBridge Settings, then use Login"
        )
        return jsonify({
            "message": "BookBridge does not create accounts from the reader. Set your KoSync "
                       "username and password in BookBridge Settings, then use Login."
        }), 401

    return jsonify({"username": requested}), 201


@kosync_sync_bp.route('/users/login', methods=['POST'])
@kosync_sync_bp.route('/koreader/users/login', methods=['POST'])
def kosync_users_login():
    """KOReader login check.

    Validates the supplied credentials (header or JSON body) and returns success
    without disclosing any secret. Previously this stub echoed back KOSYNC_KEY as
    a "token" to any unauthenticated caller, leaking the global sync key.
    """
    user = request.headers.get('x-auth-user')
    key = request.headers.get('x-auth-key')
    if not user or not key:
        data = request.get_json(silent=True) or {}
        user = user or data.get("username")
        key = key or data.get("password")

    authenticated, _, limited = _authenticate_kosync_limited(user, key)
    if limited:
        return jsonify({"message": "Too many authentication attempts"}), 429
    if not authenticated:
        logger.warning(f"⚠️ KOSync Login: Failed attempt for user '{user}' from '{request.remote_addr}'")
        return jsonify({"message": "Unauthorized"}), 401

    return jsonify({"username": user}), 200


@kosync_sync_bp.route('/syncs/progress/<doc_id>', methods=['GET'])
@kosync_sync_bp.route('/koreader/syncs/progress/<doc_id>', methods=['GET'])
@kosync_auth_required
def kosync_get_progress(doc_id):
    """
    Fetch progress for a specific document.
    Returns 404 if document not found. (kosync-dotnet returns 502 here, the original
    sync server returns 200 + {}; we use 404 because strict clients like Crosspoint
    treat 5xx as a fatal server error and abort sync, while KOReader treats any
    non-200 the same. See issue #332.)

    Lookup order:
      1. Direct hash match in kosync_documents
      2. Book lookup by kosync_doc_id
      3. Sibling hash resolution (same book, different epub hash)
      4. Background auto-discovery for completely unknown hashes
    """
    if not doc_id or doc_id.lower() in ("none", "null"):
        logger.warning(
            f"⚠️ KOSync: Invalid or placeholder document ID requested: '{doc_id}'. This cannot be resolved."
        )
        return jsonify({"message": "Document not found on server"}), 404

    logger.info(f"KOSync: GET progress for doc {doc_id} from {request.remote_addr}")

    # Step 1: Direct hash lookup
    kosync_doc = _database_service.get_kosync_document(doc_id)
    if kosync_doc:
        # If linked to a book, always check siblings for freshest progress.
        # This prevents "shadow" docs (created by sync-bot PUTs) from returning
        # stale data when the real device hash has advanced further.
        if kosync_doc.linked_abs_id:
            book = _database_service.get_book(kosync_doc.linked_abs_id)
            if book:
                if not _kosync_user_may_access_book(book):
                    return _defer_kosync_book_access(
                        doc_id, book, source="get",
                        discover=_reader_position(doc_id, kosync_doc, getattr(g, "kosync_user_id", None)) is None
                    )
                return _respond_from_book_states(doc_id, book)

        # The variant match runs before this step serves the reader's own position, so
        # a copy that matches one of their books gets the book's position. Step 2
        # handles a book that names this hash exactly.
        resolved_book = _resolve_book_by_sibling_hash(
            doc_id, existing_doc=kosync_doc, user_id=getattr(g, "kosync_user_id", None),
            filename_variants=_database_service.get_book_by_kosync_id(doc_id) is None,
        )
        if resolved_book:
            if not _kosync_user_may_access_book(resolved_book):
                return _defer_kosync_book_access(
                    doc_id, resolved_book, source="get",
                    discover=_reader_position(doc_id, kosync_doc, getattr(g, "kosync_user_id", None)) is None
                )
            _register_hash_for_book(doc_id, resolved_book, user_id=getattr(g, "kosync_user_id", None))
            return _respond_from_book_states(doc_id, resolved_book)

        request_user_id = getattr(g, "kosync_user_id", None)
        # Per-user device progress lives in kosync_user_progress. Fall back to the
        # shared kosync_doc row (legacy / pre-migration) only when it is this
        # user's own or unstamped (legacy) — never another user's position.
        progress_row = _reader_progress_row(doc_id, kosync_doc, request_user_id)
        has_progress = (
            progress_row is not None
            and progress_row.percentage
            and float(progress_row.percentage) > 0
        )
        if has_progress:
            poison_pill = _suppress_empty_progress_response(
                doc_id,
                float(progress_row.percentage),
                progress_row.progress,
            )
            if poison_pill is not None:
                return poison_pill
            response_data = {
                "device": progress_row.device or "",
                "device_id": progress_row.device_id or "",
                "document": doc_id,
                "percentage": float(progress_row.percentage),
                "progress": progress_row.progress or "",
                "timestamp": int(datetime_to_epoch(progress_row.timestamp)) if progress_row.timestamp else 0
            }
            response_data.update(
                _recent_external_kosync_put_metadata(
                    doc_id,
                    response_data["percentage"],
                    request_user_id,
                )
            )
            if not kosync_doc.linked_abs_id and _is_valid_hex_hash(doc_id):
                logger.info(
                    "KOSync: Not matching %s on open: this reader already has a position for it; it matches once they read forward from it",
                    doc_id,
                )
            return jsonify(response_data), 200
        # Document exists but has no progress and no linked book — fall through
        # to try sibling resolution for better data

    # Step 2: Book lookup by kosync_doc_id
    book = _database_service.get_book_by_kosync_id(doc_id)
    if book:
        if not _kosync_user_may_access_book(book):
            return _defer_kosync_book_access(
                doc_id, book, source="get",
                discover=_reader_position(doc_id, kosync_doc, getattr(g, "kosync_user_id", None)) is None
            )
        # The book names this hash but an existing document row may still be unlinked,
        # which hides its stored per-user progress from _respond_from_book_states (#431).
        # Register it the way Step 3 does so the pairing heals on this read.
        _register_hash_for_book(doc_id, book, user_id=getattr(g, "kosync_user_id", None), exact=True)
        return _respond_from_book_states(doc_id, book)

    # Step 3: Sibling hash resolution — find the book via other linked hashes, then
    # (last, as a heuristic) via the filename-mode hashes of the user's library.
    # When a kosync_doc existed, Step 1 already ran the sibling part (same doc_id,
    # no intervening state change), so only the variant match remains. The bridge's
    # own reads always carry a book's exact hash and are answered by Step 2.
    if kosync_doc is None:
        resolved_book = _resolve_book_by_sibling_hash(
            doc_id, existing_doc=kosync_doc,
            user_id=getattr(g, "kosync_user_id", None), filename_variants=True,
        )
    else:
        resolved_book = _resolve_book_by_filename_variants(doc_id, user_id=getattr(g, "kosync_user_id", None))
    if resolved_book:
        if not _kosync_user_may_access_book(resolved_book):
            return _defer_kosync_book_access(
                doc_id, resolved_book, source="get",
                discover=_reader_position(doc_id, kosync_doc, getattr(g, "kosync_user_id", None)) is None
            )
        _register_hash_for_book(doc_id, resolved_book, user_id=getattr(g, "kosync_user_id", None))
        return _respond_from_book_states(doc_id, resolved_book)

    # Step 4: Unknown hash — register stub and start background discovery
    if not _is_valid_hex_hash(doc_id):
        logger.warning(
            f"⚠️ KOSync: Rejected malformed document ID: '{doc_id}' (GET from {request.remote_addr})"
        )
        return jsonify({"message": "Document not found on server"}), 404
    if _reader_position(doc_id, kosync_doc, getattr(g, "kosync_user_id", None)) is not None:
        logger.info(
            "KOSync: Not matching %s on open: this reader already has a position for it; "
            "it matches once they read forward from it", doc_id,
        )
        return jsonify({"message": "Document not found on server"}), 404
    _schedule_auto_discovery(
        doc_id,
        user_id=getattr(g, "kosync_user_id", None),
        source="get",
    )
    # An unknown hash is usually a file that was edited since we last hashed it, so
    # wake the reconciler now rather than leaving the device unresolved until its
    # next scheduled pass. Cheap and coalescing: many signals produce one pass.
    try:
        from src.services.hash_reconciler import signal_reconcile_soon
        signal_reconcile_soon()
    except Exception as e:
        logger.debug(f"KOSync: could not signal the hash reconciler: {e}")

    logger.warning(
        f"⚠️ KOSync: Document not found: '{doc_id}' (GET from {request.remote_addr}). "
        "If auto-discovery can't match it (e.g. the device's copy isn't byte-identical to "
        "the library file), link it manually from Add / Update Book -> Reader Documents, or re-deliver "
        "the book via the BridgeSync plugin's 'Sync books' so the hash matches."
    )
    return jsonify({"message": "Document not found on server"}), 404


def _discovery_client(provider_name: str):
    """Use the requesting reader's clients in background discovery."""
    user_id = get_current_user_id()
    if user_id is not None:
        return getattr(_container.user_client_registry().get_clients(user_id), provider_name)
    return getattr(_container, provider_name)()


def _autodiscovery_audiobook_candidates(epub_filename, ebook_meta):
    """Score every ABS audiobook against the EPUB's title/author.

    Returns candidates (loosely gated on title overlap) with real similarity scores,
    identifiers, and listening progress — the input for both auto-map and suggestions.
    """
    candidates = []
    try:
        abs_client = _discovery_client("abs_client")
    except Exception:
        return candidates
    if not abs_client.is_configured():
        return candidates

    title = (ebook_meta.get("title") or "").strip() or Path(epub_filename).stem
    author = (ebook_meta.get("author") or "").strip()
    clean_title = clean_book_title(title)

    try:
        audiobooks = abs_client.get_all_audiobooks()
    except Exception as e:
        logger.warning(f"⚠️ Auto-discovery: error listing audiobooks: {e}", exc_info=True)
        return candidates

    logger.debug(f"Auto-discovery: scoring '{title}' (author='{author}') against {len(audiobooks)} audiobooks")
    for ab in audiobooks:
        media = ab.get("media", {}) or {}
        metadata = media.get("metadata", {}) or {}
        ab_title = metadata.get("title") or ab.get("name", "") or ""
        ab_author = metadata.get("authorName", "") or ""
        if not ab_title:
            continue

        title_sim = calculate_similarity(clean_title, clean_book_title(ab_title))
        if title_sim < 0.55:
            continue
        author_sim = calculate_similarity(author.lower(), ab_author.lower()) if (author and ab_author) else None

        duration = media.get("duration", 0)
        progress_pct = 0
        if duration and duration > 0:
            try:
                ab_progress = abs_client.get_progress(ab["id"])
                if ab_progress:
                    progress_pct = ab_progress.get("progress", 0) * 100
            except Exception as e:
                logger.debug(f"Auto-discovery: failed to get ABS progress: {e}")

        candidates.append({
            "abs_id": ab["id"],
            "title": ab_title,
            "author": ab_author,
            "isbn": (metadata.get("isbn") or "").strip(),
            "asin": (metadata.get("asin") or "").strip(),
            "duration": duration,
            "progress_pct": progress_pct,
            "title_sim": title_sim,
            "author_sim": author_sim,
        })

    candidates.sort(key=lambda c: c["title_sim"], reverse=True)
    return candidates


def _trailing_volume(title):
    """Extract a trailing volume number, ignoring trailing parentheticals like '(Unabridged)'."""
    text = (title or "").strip()
    text = re.sub(r"\s*\([^)]*\)\s*$", "", text).strip()
    match = re.search(r"(\d+)\s*$", text)
    return match.group(1) if match else None


def _select_auto_map_candidate(ebook_meta, candidates):
    """Decide whether one audiobook is an exact, unambiguous match worth auto-mapping.

    Tier 0: EPUB ISBN/ASIN matches an audiobook identifier (authoritative, no LLM).
    Tier 1: among the strong fuzzy candidates (title>=0.90, author>=0.80, capped at 3),
    the Ollama judge confidently picks the same work, no confusingly-named rival sits just
    outside the strong set, and the chosen volume number matches the EPUB's. Returns
    (candidate, reason) or (None, None).
    """
    pool = [c for c in candidates if (c.get("progress_pct") or 0) <= 75]
    if not pool:
        return None, None

    # Tier 0 — identifier match.
    epub_ids = {str(v).replace("-", "").lower() for v in (ebook_meta.get("isbn"), ebook_meta.get("asin")) if v}
    if epub_ids:
        for candidate in pool:
            cand_ids = {str(v).replace("-", "").lower() for v in (candidate.get("isbn"), candidate.get("asin")) if v}
            if epub_ids & cand_ids:
                return candidate, "identifier"

    # Tier 1 — strict fuzzy gate, then let the Ollama judge arbitrate the strong set.
    author_known = bool((ebook_meta.get("author") or "").strip())
    strong = [
        c for c in pool
        if c["title_sim"] >= 0.90 and (not author_known or (c.get("author_sim") or 0) >= 0.80)
    ]
    if not strong or len(strong) > 3:
        return None, None  # nothing strong, or too many rivals — leave for manual review

    try:
        ollama = _container.ollama_client()
    except Exception:
        ollama = None
    if not ollama or not ollama.is_configured():
        return None, None  # no Ollama → never auto-map on fuzzy alone

    epub_title = (ebook_meta.get("title") or "").strip()
    epub_author = (ebook_meta.get("author") or "").strip()
    conf_min = float(os.environ.get("OLLAMA_JUDGE_CONFIDENCE_MIN", 85))

    idx = judge_best_candidate(
        ollama,
        epub_title,
        epub_author,
        [{"title": c["title"], "author": c["author"]} for c in strong],
        conf_min,
    )
    if idx is None:
        return None, None
    best = strong[idx]

    # A non-strong rival with a near-equal title (e.g. same name, different author) is
    # genuine ambiguity the judge never saw — leave it for the user.
    strong_ids = {id(c) for c in strong}
    if any(
        id(c) not in strong_ids and c["title_sim"] >= best["title_sim"] - 0.05
        for c in pool
    ):
        return None, None

    # Volume guard: a base title fuzzy-matches its sequel well above threshold; the
    # trailing volume number must agree so we never auto-map the wrong book in a series.
    if _trailing_volume(epub_title) != _trailing_volume(best["title"]):
        return None, None
    return best, "agreement"


class _BookOrbitDownloadBudget:
    """One discovery's remaining byte-verification attempts (never shared across readers)."""

    def __init__(self, remaining: int) -> None:
        self.remaining = remaining
        self.unresolved = False


def _bookorbit_manifest_login(user_id: Optional[int]) -> Optional[tuple[str, str]]:
    """Use only this reader's stored KOReader credentials and account assertion."""
    if user_id is None:
        return None
    creds = _database_service.get_user_credentials(user_id)
    if not isinstance(creds, dict):
        return None
    creds = {**creds, _ALLOW_GLOBAL_FALLBACK_KEY: False}
    user = str(resolve_setting(creds, "BOOKORBIT_KOSYNC_USER", "") or "").strip()
    key = BookOrbitClient.normalize_kosync_key(resolve_setting(creds, "BOOKORBIT_KOSYNC_KEY", ""))
    if not user or not key:
        return None
    # Same explicit ownership rule as AnnotationSyncService._annotation_owner_matches.
    owner = str(resolve_setting(creds, "BOOKORBIT_KOSYNC_OWNER", "") or "").strip() or user
    account = str(resolve_setting(creds, "BOOKORBIT_USER", "") or "").strip()
    if not account or owner.lower() != account.lower():
        logger.info("BookOrbit manifest skipped for reader %s: KOReader account ownership not established", user_id)
        return None
    return user, key


def _lookup_bookorbit_manifest_hash(client, doc_hash: str, *,
                                    filename: Optional[str] = None) -> Optional[dict]:
    """Background-only lookup; confirm the exact manifest file with regular reader auth."""
    if has_request_context():
        return None
    user_id = get_current_user_id()
    login = _bookorbit_manifest_login(user_id)
    if not login:
        client.clear_koreader_hash_index()
        return None
    index = client.koreader_hash_index(*login, user_id=user_id)
    if client.is_ebook_hash_ambiguous(doc_hash) is True:
        raise BookOrbitHashUnresolved("known cross-book hash collision")
    if not isinstance(index, dict):
        return None
    entries = index.get(doc_hash.lower(), set())
    if not entries:
        return None
    book_ids = {bid for bid, _ in entries}
    if len(book_ids) != 1:
        raise BookOrbitHashUnresolved("manifest hash belongs to multiple books")
    bid = next(iter(book_ids))
    try:
        detail = client.get_book_detail(bid, force=True, strict=True)
        if not detail or str(detail.get("id")) != str(bid):
            raise BookOrbitHashUnresolved("manifest book no longer visible")
        file_ids = {fid for _, fid in entries}
        files = [f for f in client.ebook_hash_files(detail)
                 if f["fileId"] in file_ids and f["fileHash"] == doc_hash.lower()]
        if not files or client.is_ebook_hash_ambiguous(doc_hash) is True:
            raise BookOrbitHashUnresolved("manifest file or hash no longer confirmed")
        # Prefer a mapping's exact file when identical hashes occur within one book.
        preferred = set()
        if len(files) > 1:
            for book in _database_service.get_all_books(user_id=user_id):
                link = _database_service.get_user_bookorbit_link(user_id, book.abs_id)
                source_id = link.get("ebook_id") if link else None
                if not source_id and str(book.ebook_source or "").lower() == "bookorbit":
                    source_id = book.ebook_source_id
                if str(source_id) == str(bid):
                    preferred.add(str(book.ebook_source_file_id))
        selected = min(files, key=lambda f: (
            str(f["fileId"]) not in preferred,
            f["filename"].lower() != (Path(filename).name.lower() if filename else ""),
            f["fileId"],
        ))
        logger.info("KOSync: BookOrbit manifest hash %s matched book %s file %s",
                    doc_hash, bid, selected["fileId"])
        return {"id": bid, **selected}
    except BookOrbitHashUnresolved:
        raise
    except Exception as exc:
        raise BookOrbitHashUnresolved("manifest detail confirmation failed") from exc


def _resolve_library_ebook_identity(epub_filename: str, doc_hash: Optional[str] = None, *,
                                    download_budget: Optional[_BookOrbitDownloadBudget] = None) -> tuple:
    """Resolve a filesystem EPUB to its library identity.

    The mapping must reference the library copy by source id so progress actually
    syncs to BookOrbit/Grimmory/Kavita rather than treating it as a bare local file.
    With ``doc_hash``, CWA's checksum history is the last fallback (a CWA download).
    Returns source, book ID, file ID and confirmed provider filename.
    """
    try:
        bookorbit = _discovery_client("bookorbit_client")
        if bookorbit and bookorbit.is_configured():
            content_mode = doc_hash and _container.ebook_parser().hash_method == "content"
            if content_mode:
                budget = download_budget or _BookOrbitDownloadBudget(_bookorbit_discovery_limit())
                if budget.unresolved:
                    raise BookOrbitHashUnresolved("earlier catalog sweep found unresolved evidence")
                manifest_match = _lookup_bookorbit_manifest_hash(bookorbit, doc_hash, filename=epub_filename)
                if manifest_match:
                    return "BookOrbit", str(manifest_match["id"]), str(manifest_match["fileId"]), manifest_match["filename"]
                parser = _container.ebook_parser()
                verify = _bookorbit_missing_hash_verifier(bookorbit, parser, doc_hash, budget)
                match = bookorbit.find_book_by_filename(
                    epub_filename, allow_refresh=True, content_hash=doc_hash, verify_missing_hash=verify,
                )
                if isinstance(match, dict) and _bookorbit_discovery_limit() > 0:
                    match = _scan_bookorbit_content_hash(
                        bookorbit, parser, doc_hash, budget, filename=epub_filename,
                        known_match=match, verify_missing_hash=verify,
                    )
                    if not isinstance(match, dict):
                        raise BookOrbitHashUnresolved("catalog did not confirm the local file's BookOrbit match")
                if isinstance(match, dict):
                    logger.info("KOSync: BookOrbit content hash %s matched book %s file %s",
                                doc_hash, match["id"], match["fileId"])
                    return "BookOrbit", str(match["id"]), str(match["fileId"]), match["filename"]
            else:
                match = bookorbit.find_book_by_filename(epub_filename, allow_refresh=True)
                if match and match.get("id") is not None:
                    return "BookOrbit", str(match["id"]), None, None
    except BookOrbitHashUnresolved:
        raise
    except Exception as e:
        logger.debug(f"Auto-map: BookOrbit filename resolve failed: {e}", exc_info=True)
    try:
        booklore = _discovery_client("booklore_client")
        if booklore and booklore.is_configured():
            match = booklore.find_book_by_filename(epub_filename, allow_refresh=False)
            if match and match.get("id") is not None:
                return "BookLore", str(match["id"]), None, None
    except Exception as e:
        logger.debug(f"Auto-map: Grimmory filename resolve failed: {e}")
    try:
        kavita = _discovery_client("kavita_client")
        if kavita and kavita.is_configured():
            # Kavita stores content-mode hashes only; a filename-mode hash must not match them.
            match = ((doc_hash and _container.ebook_parser().hash_method == "content"
                      and kavita.find_book_by_koreader_hash(doc_hash, allow_refresh=False))
                     or kavita.find_book_by_filename(epub_filename, allow_refresh=False))
            if match and match.get("id") is not None:
                return "Kavita", str(match["id"]), None, None
    except Exception as e:
        logger.debug(f"Auto-map: Kavita filename resolve failed: {e}")
    if doc_hash:
        from src.services.cwa_checksum_resolver import find_calibre_book_id
        calibre_book_id = find_calibre_book_id(doc_hash)
        if calibre_book_id:
            return "CWA", calibre_book_id, None, None
    return None, None, None, None

def _resolve_library_ebook_source(epub_filename: str, doc_hash: Optional[str] = None) -> tuple:
    """Return the library source and book ID for an ebook."""
    try:
        return _resolve_library_ebook_identity(epub_filename, doc_hash)[:2]
    except BookOrbitHashUnresolved as exc:
        logger.info("BookOrbit: content hash %s evidence incomplete; not linking: %s",
                    doc_hash, exc, exc_info=True)
        return None, None


def _bookorbit_hash_ambiguous(doc_hash: str) -> bool:
    """Block automatic linking when a reader's detail index proves a collision."""
    try:
        if _container.ebook_parser().hash_method != "content":
            return False
        client = _discovery_client("bookorbit_client")
        return bool(client and client.is_configured() and client.is_ebook_hash_ambiguous(doc_hash) is True)
    except Exception as exc:
        logger.debug("Auto-map: BookOrbit hash ambiguity check failed: %s", exc, exc_info=True)
        return False


def _bookorbit_new_mapping_allowed(doc_hash: str, source_id: str, user_id: Optional[int]) -> bool:
    """Phase one creates new mappings only; never replaces a mapped book or document."""
    doc = _database_service.get_kosync_document(doc_hash)
    if (doc and (doc.linked_abs_id or (user_id is not None and doc.user_id not in (None, user_id)))) or (
        user_id is not None and _database_service.kosync_document_has_other_user_progress(doc_hash, user_id)
    ) or _database_service.get_book_by_kosync_id(doc_hash):
        logger.info("KOSync: BookOrbit hash %s already has an owner; not creating a mapping", doc_hash)
        return False
    for book in _database_service.get_all_books(user_id=user_id):
        link = _database_service.get_user_bookorbit_link(user_id, book.abs_id) if user_id is not None else None
        bid = link.get("ebook_id") if link else None
        if not bid and str(book.ebook_source or "").lower() == "bookorbit":
            bid = book.ebook_source_id
        if str(bid) == source_id:
            logger.info("KOSync: BookOrbit book %s already has a mapping; leaving its hashes unchanged", source_id)
            return False
    return True


def _resolve_abs_ebook_item(epub_filename) -> Optional[str]:
    """Return the Audiobookshelf item whose primary ebook is this file, or None.

    Resolved on its own so a copy in BookOrbit/Grimmory/Kavita does not hide the ABS
    link; only runs with ABS ebook sync on, as the reader.
    """
    try:
        if env_truthy("SYNC_ABS_EBOOK"):
            abs_client = _discovery_client("abs_client")
            if abs_client and abs_client.is_configured():
                item_id = abs_client.find_ebook_item_for_file(
                    _container.ebook_parser().resolve_book_path(epub_filename)
                )
                if item_id:
                    logger.info("Auto-map: '%s' is the ebook of Audiobookshelf item %s", epub_filename, item_id)
                    return item_id
    except Exception as e:
        logger.debug(f"Auto-map: Audiobookshelf ebook resolve failed: {e}")
    return None


def _auto_map_ebook_to_audiobook(doc_hash_val, epub_filename, candidate, reason, user_id=None, *, ebook_identity=None):
    """Create a full ebook↔audiobook mapping and link the KOSync document. Returns Book or None."""
    try:
        mapping_service = _container.book_mapping_service()
    except Exception as e:
        logger.warning(f"Auto-map: book mapping service unavailable: {e}", exc_info=True)
        return None

    try:
        ebook_source, ebook_source_id, ebook_source_file_id, provider_filename = (
            ebook_identity if ebook_identity is not None
            else _resolve_library_ebook_identity(epub_filename, doc_hash_val)
        )
    except BookOrbitHashUnresolved as exc:
        logger.info("BookOrbit: content hash %s evidence incomplete; not linking: %s",
                    doc_hash_val, exc, exc_info=True)
        return None
    abs_ebook_item_id = _resolve_abs_ebook_item(epub_filename)
    hash_selected = ebook_source == "BookOrbit" and ebook_source_file_id is not None
    if hash_selected and not _bookorbit_new_mapping_allowed(doc_hash_val, ebook_source_id, user_id):
        return None

    audio_source = candidate.get("audio_source") or "abs"
    saved = mapping_service.create_audio_mapping_from_match(
        audio_source=audio_source,
        audio_source_id=candidate["abs_id"],
        audio_title=candidate["title"],
        ebook_filename=provider_filename or epub_filename,
        audio_duration=candidate.get("duration") or None,
        audio_cover_url=f"/api/cover-proxy/{candidate['abs_id']}" if audio_source == "abs" else None,
        ebook_source=ebook_source,
        ebook_source_id=ebook_source_id,
        ebook_source_file_id=ebook_source_file_id,
        booklore_ebook_id=ebook_source_id if is_grimmory_source(ebook_source) else None,
        kosync_doc_id=doc_hash_val,
        user_id=user_id,
        abs_ebook_item_id=abs_ebook_item_id,
        **({"create_only": True} if hash_selected else {}),
    )
    if not saved:
        return None

    try:
        if not hash_selected:
            _database_service.link_kosync_document(doc_hash_val, saved.abs_id)
    except Exception as e:
        logger.debug(f"Auto-map: link_kosync_document failed: {e}")
    try:
        _database_service.dismiss_suggestion(doc_hash_val, user_id=user_id)
    except Exception:
        pass

    ebook_label = f"{saved.ebook_source}:{saved.ebook_source_id}" if saved.ebook_source else "local file"
    logger.info(
        f"✅ Auto-mapped '{candidate['title']}' ({audio_source} {candidate['abs_id']}) ↔ '{epub_filename}' "
        f"[ebook={ebook_label}] via {reason} (title_sim={candidate.get('title_sim')}, author_sim={candidate.get('author_sim')})"
    )
    if _manager:
        try:
            _manager.run_sync_for_all_users(target_abs_id=saved.abs_id)
        except Exception as e:
            logger.debug(f"Auto-map: initial sync_cycle failed: {e}")
    return saved


def _bookorbit_edition_audio_candidate(epub_filename, doc_hash=None, *, ebook_identity=None):
    """The one unmapped BookOrbit audiobook BookOrbit groups with this EPUB as an edition, else None."""
    if not env_truthy("BOOKORBIT_AUDIO_ENABLED", "true"):
        return None
    source, source_id = (ebook_identity[:2] if ebook_identity is not None
                         else _resolve_library_ebook_source(epub_filename, doc_hash))
    if source != "BookOrbit":
        return None
    try:
        client = _discovery_client("bookorbit_client")
        ebook = client.get_book_by_id(int(source_id)) or {}
    except Exception as e:
        logger.debug(f"Auto-map: BookOrbit edition lookup failed: {e}")
        return None
    audio_ids = ebook.get("editionAudioIds") or []
    if len(audio_ids) != 1 or (
            _database_service.get_book(f"bookorbit:{audio_ids[0]}")
            # A mapping made before BookOrbit was the audio source keeps its old key.
            or _database_service.get_book_by_audio_source("BookOrbit", str(audio_ids[0]))):
        return None
    audio = client.get_book_by_id(int(audio_ids[0]), allow_refresh=False) or {}
    languages = {language_key(info.get("language")) for info in (ebook, audio)} - {""}
    if len(languages) > 1:
        return None
    return {"audio_source": "BookOrbit", "abs_id": audio_ids[0],
            "title": audio.get("title") or ebook.get("title") or Path(epub_filename).stem}


def _record_user_kosync_state(book, percentage, progress, timestamp, user_id, only_if_missing=False):
    """Persist a KoSync PUT into the per-user State table.

    The kosync_documents row is keyed only by document hash, so two users reading
    the same EPUB share that transient row. State is keyed by user and is the
    durable isolation boundary for subsequent GETs and sync cycles. With
    `only_if_missing` (a re-sent position), it writes only for a reader who has none.
    """
    if not book or user_id is None:
        return
    try:
        # Under the lock every KoSync State save takes, so a sync cycle's save cannot
        # land between this read and write and be answered with a stale baseline.
        with getattr(_database_service, "kosync_state_lock", None) or nullcontext():
            previous = _database_service.get_state(book.abs_id, "kosync", user_id=user_id)
            if only_if_missing and previous is not None:
                return
            # Keep the percentage the cycle last saw, across several PUTs, so the cycle
            # measures (and accumulates) movement from it instead of seeing a delta of 0.
            # Keep an approved rewind's cutoff too, as the cycle's own writes do.
            metadata = state_metadata_kwargs({
                "synced_pct": get_kosync_synced_pct(previous),
                "kosync_approved_rewind_at": get_kosync_approved_rewind_at(previous),
            })
            if is_cbz_book(book):
                # PUT updates the wire position immediately. Retain the last synced
                # page until the cycle consumes it, including across several PUTs,
                # so a single page turn is still detectable when its pct delta is 0.
                metadata = state_metadata_kwargs({
                    "page": page_from_persisted_state(previous),
                    "kosync_approved_rewind_at": get_kosync_approved_rewind_at(previous),
                })
            _database_service.save_state(State(
                abs_id=book.abs_id,
                client_name="kosync",
                percentage=float(percentage or 0),
                timestamp=int(datetime_to_epoch(timestamp)) if timestamp else int(time.time()),
                last_updated=int(time.time()),
                xpath=progress or "",
                user_id=user_id,
                **metadata,
            ))
    except Exception as exc:
        logger.warning(
            "KOSync: failed to persist user-scoped state for '%s' user_id=%s: %s",
            getattr(book, "abs_id", None),
            user_id,
            exc,
            exc_info=True,
        )


def _kosync_position_is_held(doc_hash: str, kosync_doc, baseline, user_id) -> bool:
    """True when the requesting user already has a position stored for the document:
    a device/user progress row with a percentage, or a KoSync State on the linked book.
    The GET can hide such a position (no locator), so absence there proves nothing."""
    if baseline is not None and baseline.percentage and float(baseline.percentage) > 0:
        return True
    abs_id = getattr(kosync_doc, "linked_abs_id", None)
    if not abs_id:
        linked = _database_service.get_book_by_kosync_id(doc_hash)
        abs_id = linked.abs_id if linked else None
    return bool(abs_id and _database_service.get_state(abs_id, "kosync", user_id=user_id))


def _reader_progress_row(doc_hash: str, kosync_doc, user_id):
    """Return per-user progress row for a doc, falling back to shared kosync_doc when appropriate."""
    progress_row = _database_service.get_user_kosync_progress(doc_hash, user_id)
    if progress_row is None:
        doc_user_id = getattr(kosync_doc, "user_id", None) if kosync_doc else None
        if user_id is None or doc_user_id in (None, user_id):
            progress_row = kosync_doc
    return progress_row


def _resent_position_time(doc_hash: str, user_id, device_id, progress, percentage):
    """The time a device's position was first reported, when the device re-sends it.

    KOReader pushes on every suspend, network disconnect and close, moved or not. Dated
    on arrival, a re-sent position would outrank one the reader reached since on another
    copy. Rows keep 6 decimals of the percentage, so it is compared within that."""
    row = _reader_progress_row(doc_hash, _database_service.get_kosync_document(doc_hash), user_id)
    if (
        row is not None and device_id and getattr(row, "device_id", None) == device_id
        and str(getattr(row, "progress", None) or "") == str(progress or "")  # a client may send a page number
        and getattr(row, "percentage", None) is not None
        and abs(float(row.percentage) - float(percentage)) < 1e-6
    ):
        return getattr(row, "timestamp", None)
    return None


def _resent_over_newer_report(user_id, doc_hash: str, device_id, progress, percentage) -> bool:
    """Whether a device re-sends its last report (kept in kosync_device_reports) on a copy
    that another device or the sync cycle has written since: called when the reader's row
    no longer shows that report. A copy not linked yet, or a reader with no KoSync State,
    is handled as any PUT (it gets one), and so is a report that cannot be read."""
    try:
        last = _database_service.get_kosync_device_report(doc_hash, device_id, user_id)
    except Exception as e:
        logger.warning("KOSync: Could not read the last report of '%s' for doc %s: %s", device_id, doc_hash, e,
                       exc_info=True)
        return False
    if last is None or last[0] != str(progress or "") or abs(last[1] - float(percentage)) >= 1e-6:
        return False
    doc = _database_service.get_kosync_document(doc_hash)
    book_id = getattr(doc, "linked_abs_id", None)
    row_device = getattr(_reader_progress_row(doc_hash, doc, user_id), "device_id", None)
    return bool(
        book_id and row_device and row_device != device_id
        and _database_service.get_state(book_id, "kosync", user_id=user_id) is not None
    )


def _repeats_report_before_restore(abs_id: str, user_id, doc_hash: str, device_id, progress, percentage,
                                   data: dict) -> bool:
    """Whether a device only re-sends what it had reported before the reader restored an
    earlier position. KOReader pushes on every close and suspend, moved or not, and that
    push would undo the restore. One marked deliberate is the reader's own choice."""
    metadata = data.get("metadata")
    if not device_id or data.get("force") or (isinstance(metadata, dict) and metadata.get("deliberate") is True):
        return False
    try:
        last = _database_service.get_kosync_device_report(doc_hash, device_id, user_id)
        if last is None or last[0] != str(progress or "") or abs(last[1] - float(percentage)) >= 1e-6:
            return False
        reports = _database_service.get_kosync_reports_before_restore(abs_id, user_id)
        before = reports.get(f"{doc_hash}|{device_id}") if isinstance(reports, dict) else None
        return bool(before) and before[0] == last[0] and abs(before[1] - last[1]) < 1e-6
    except Exception as e:
        logger.warning("KOSync: Could not compare '%s' with its report before the restore: %s", device_id, e,
                       exc_info=True)
        return False


def _record_device_report(user_id, doc_hash: str, device_id, progress, percentage) -> None:
    if device_id:
        # The position is saved by now. If this fails, the table keeps the device's previous
        # report until its next one is kept: this one is not recognised when re-sent, and the
        # device going back to exactly the previous one is ignored while the reader's row for
        # that copy was last written by another device or the sync cycle.
        try:
            _database_service.upsert_kosync_device_report(doc_hash, device_id, str(progress or ""),
                                                          float(percentage), user_id)
        except Exception as e:
            logger.warning("KOSync: Could not keep the last report of '%s' for doc %s: %s", device_id, doc_hash, e,
                           exc_info=True)


def _forward_reading_threshold() -> float:
    """How far a PUT must move past the stored position to count as reading on.

    KoSync's own change threshold, so a page reflow's jitter is not mistaken for it."""
    try:
        return max(0.0, float(os.environ.get("SYNC_DELTA_KOSYNC_PERCENT", "1") or 1)) / 100.0
    except (TypeError, ValueError):
        return 0.01


def _discovery_anchor_may_match(
    user_id, doc_hash, device_key, percentage: float, *, baseline=None,
    minimum_delta=None, consume: bool = False,
) -> bool:
    """Observe fresh, cumulative forward reading by one user and device."""
    if minimum_delta is None:
        minimum_delta = _forward_reading_threshold()
    now = time.monotonic()
    pct = float(percentage or 0)
    key = (user_id, doc_hash, device_key, _variant_index_generation, baseline)
    with _discovery_anchor_cache_lock:
        entry = _discovery_anchor_cache.get(key)
        if entry is None or now - entry[2] >= 600 or pct < entry[1]:
            _discovery_anchor_cache.put(key, (pct, pct, now))
            return False
        anchor, last_pct, _ = entry
        advanced = pct > last_pct and pct - anchor + 1e-9 >= minimum_delta
        _discovery_anchor_cache.put(key, (anchor, pct, now))
        if advanced and consume:
            _discovery_anchor_cache.delete(key)
        return advanced


def _reader_position(doc_hash: str, kosync_doc, user_id) -> Optional[float]:
    """Return the reader's stored percentage for this document, or None if there is none."""
    row = _reader_progress_row(doc_hash, kosync_doc, user_id)
    if row is not None and getattr(row, "percentage", None) is not None:
        try:
            pct = float(row.percentage)
            if pct > 0 or row is not kosync_doc or any(
                getattr(row, field, None) for field in ("progress", "device", "device_id", "timestamp")
            ):
                return pct
        except (TypeError, ValueError):
            return None
    return None


# The book position a GET last sent to each (user_id, document hash). A push behind
# the book counts toward a rewind only from a copy that a GET sent to where the book
# is now. The record lives in memory only, so after a restart a copy behind the book
# needs one pull before it can take the book back.
_book_positions_sent: dict = {}
_book_positions_sent_lock = threading.Lock()


def _last_book_position_sent(user_id, doc_hash: str):
    """The percentage a GET last sent this reader's copy, or None if none has since startup."""
    with _book_positions_sent_lock:
        return _book_positions_sent.get((user_id, doc_hash))


def _record_book_position_sent(user_id, doc_hash: str, percentage: float) -> None:
    with _book_positions_sent_lock:
        _book_positions_sent[(user_id, doc_hash)] = percentage


def _book_for_put_baseline(doc_hash: str, kosync_doc, user_id):
    """The book a PUT's hash resolves to without writing anything, or None."""
    if kosync_doc is not None and kosync_doc.linked_abs_id:
        return _database_service.get_book(kosync_doc.linked_abs_id)
    return _database_service.get_book_by_kosync_id(doc_hash) or _resolve_book_by_sibling_hash(
        doc_hash, existing_doc=kosync_doc, user_id=user_id, filename_variants=True,
    )


def _note_kosync_off_server_wide(user_id, device) -> None:
    """Warn once per user (per process) that progress arriving from their device
    stops here while KoSync is switched off server-wide, and say once when it is
    switched back on. Goes through the persistent-condition logger, so the first
    PUT logs at WARNING and later ones at DEBUG, with its usual periodic reminder
    while the condition lasts."""
    condition_logger = get_persistent_condition_logger()
    key = f"kosync-off-server-wide:{user_id}"
    if global_service_disabled("KOSYNC_ENABLED"):
        condition_logger.warn(
            logger, key,
            "KOSync: received progress from device '%s' for user_id=%s, but KoSync is switched "
            "off server-wide in Settings, so it is kept here and will not reach the other services",
            device or "unknown", user_id,
        )
    else:
        condition_logger.resolve(
            logger, key,
            "KOSync: KoSync is switched on server-wide again, so progress from user_id=%s "
            "reaches the other services", user_id,
        )


def _xpath_order_max_pct_delta() -> float:
    """How far apart two percentages may be for text order to overturn them."""
    try:
        return float(os.getenv("KOSYNC_XPATH_ORDER_MAX_PCT_DELTA", "0.10"))
    except ValueError:
        logger.warning(
            "Invalid KOSYNC_XPATH_ORDER_MAX_PCT_DELTA=%r; using default",
            os.getenv("KOSYNC_XPATH_ORDER_MAX_PCT_DELTA"),
            exc_info=True,
        )
        return 0.10


def _xpointer_block(xpointer: str) -> tuple[str, bool]:
    """(block path, True when the pointer is at the block's start) for a KOReader XPointer."""
    m = re.fullmatch(r"(.*?)(?:/text\(\)(?:\[\d+\])?)?\.(\d+)", xpointer)
    if not m:
        return xpointer, True
    return m.group(1), int(m.group(2)) == 0


def _put_not_behind_in_text(doc_hash, book_or_doc, new_progress, baseline_progress,
                            new_pct: float, baseline_pct: float) -> bool:
    """True when a pushed XPointer sits at or after the stored one in the book's text.

    Percentages are each reader's own scale (KOReader pages, Readest locations,
    BookBridge's normalized timeline), so a reader that moved forward can report a lower
    percentage than the stored position. Under the same rules as the GET-side
    comparison (KOSYNC_XPATH_ORDER_ENABLED, the percentage-gap bound, and the
    document's file being the book's own file), their order in the text decides
    instead. Any doubt keeps the percentage rule.
    """
    try:
        if not env_truthy("KOSYNC_XPATH_ORDER_ENABLED"):
            return False
        if not (isinstance(new_progress, str) and new_progress.startswith("/")
                and isinstance(baseline_progress, str) and baseline_progress.startswith("/")):
            return False
        if abs(baseline_pct - new_pct) > _xpath_order_max_pct_delta():
            return False
        # A block-start baseline (BookBridge writes those) stands for anywhere in the
        # block, so a push inside that block is not provably ahead of it.
        base_block, base_is_start = _xpointer_block(baseline_progress)
        new_block, _ = _xpointer_block(new_progress)
        if base_is_start and (new_block == base_block or new_block.startswith(base_block + "/")):
            return False
        if _database_service is None or _container is None:
            return False
        book = book_or_doc
        if book is not None and not getattr(book, "ebook_filename", None):
            linked = getattr(book_or_doc, "linked_abs_id", None)
            book = _database_service.get_book(linked) if linked else None
        if book is None or is_cbz_book(book):
            return False
        # The pushed XPointer belongs to this hash's file. Only resolve when that file
        # is the book's own, so a different EPUB layout cannot reverse the order.
        document = _database_service.get_kosync_document(doc_hash)
        filename = str(getattr(document, "filename", "") or "").strip() if document else ""
        book_files = {
            str(getattr(book, "ebook_filename", "") or "").strip(),
            str(getattr(book, "original_ebook_filename", "") or "").strip(),
        }
        if not filename or filename not in book_files:
            return False
        parser = _container.ebook_parser()
        new_index = parser.resolve_xpath_to_index(filename, new_progress)
        old_index = parser.resolve_xpath_to_index(filename, baseline_progress)
        return new_index is not None and old_index is not None and int(new_index) >= int(old_index)
    except Exception as exc:
        logger.debug("KOSync: text-order check skipped: %s", exc)
        return False


@kosync_sync_bp.route('/syncs/progress', methods=['PUT'])
@kosync_sync_bp.route('/koreader/syncs/progress', methods=['PUT'])
@kosync_auth_required
def kosync_put_progress():
    """
    Receive progress update from KOReader.
    Stores ALL documents, whether mapped to ABS or not.
    """
    from flask import current_app
    from src.db.models import KosyncDocument, Book

    data = request.json
    if not data or not isinstance(data, dict):
        logger.warning(f"KOSync: PUT progress with no JSON data from {request.remote_addr}")
        return jsonify({"error": "No data"}), 400

    doc_hash = data.get('document')
    if not doc_hash:
        logger.warning(f"KOSync: PUT progress with no document ID from {request.remote_addr}")
        return jsonify({"error": "Missing document ID"}), 400

    raw_percentage = data.get('percentage', 0)
    if (isinstance(raw_percentage, bool) or not isinstance(raw_percentage, (int, float))
            or not 0 <= raw_percentage <= 1):  # NaN fails the comparison; isfinite() overflows on huge ints
        logger.warning(f"KOSync: PUT progress with invalid percentage for doc {doc_hash} from {request.remote_addr}")
        return jsonify({"error": "Invalid percentage"}), 400

    logger.info(f"KOSync: PUT progress request for doc {doc_hash} from {request.remote_addr} (device: {data.get('device', 'unknown')})")

    percentage = data.get('percentage', 0)
    progress = data.get('progress', '')
    device = data.get('device', '')
    device_id = data.get('device_id', '')
    now = utcnow()
    now_ts = time.time()
    _flush_stale_kosync_sessions(now_ts)

    kosync_doc = _database_service.get_kosync_document(doc_hash)
    request_user_id = getattr(g, 'kosync_user_id', None)
    is_internal = _is_internal_kosync_device(device, device_id)
    read_started_at = data.get("_bridge_observed_at")
    if read_started_at is not None and (
        not is_internal
        or isinstance(read_started_at, bool)
        or not isinstance(read_started_at, (int, float))
        or read_started_at < 946684800
        or read_started_at > now_ts + 300
        or not math.isfinite(float(read_started_at))
    ):
        logger.warning("KOSync: PUT progress with invalid bridge observation time for doc %s", doc_hash)
        return jsonify({"error": "Invalid bridge observation time"}), 400
    progress_timestamp = (
        datetime.fromtimestamp(read_started_at, timezone.utc).replace(tzinfo=None)
        if is_internal and read_started_at is not None else now
    )
    device_key = _get_kosync_device_key(device, device_id)
    may_match = is_internal or _discovery_anchor_may_match(
        request_user_id, doc_hash, device_key, percentage,
    )
    put_book = None
    if not is_internal:
        put_book = _book_for_put_baseline(doc_hash, kosync_doc, request_user_id)
    elif kosync_doc and kosync_doc.linked_abs_id:
        put_book = _database_service.get_book(kosync_doc.linked_abs_id)
    if put_book and not _kosync_user_may_access_book(put_book):
        if not is_internal:
            with getattr(_database_service, "kosync_state_lock", None) or nullcontext():
                _database_service.upsert_user_kosync_progress(
                    doc_hash, percentage, progress=progress, device=device,
                    device_id=device_id, timestamp=now, user_id=request_user_id,
                )
                _record_device_report(request_user_id, doc_hash, device_id, progress, percentage)
        return _defer_kosync_book_access(doc_hash, put_book, source="put", discover=may_match)

    if not is_internal and put_book and _repeats_report_before_restore(
        put_book.abs_id, request_user_id, doc_hash, device_id, progress, percentage, data,
    ):
        logger.info(
            "KOSync: Kept the restored position for doc %s: '%s' only repeated %.2f%%, which it had "
            "reported before the reader went back",
            doc_hash, device, float(percentage) * 100,
        )
        return jsonify({"document": doc_hash, "timestamp": int(datetime_to_epoch(now))}), 200

    # Optional "furthest wins" protection
    furthest_wins = user_preference_enabled('KOSYNC_FURTHEST_WINS', 'true', _database_service)
    force_update = data.get('force', False)

    # This server does not read the service gate: devices keep authenticating and
    # their positions are kept, by design, so nothing is lost while KoSync is off
    # in Settings. But the KoSync sync client sits out every cycle for as long as
    # it is, so what arrives here goes no further. Say so once per reader rather
    # than letting a working-looking device hide a stopped sync.
    if not is_internal:
        _note_kosync_off_server_wide(request_user_id, device)

    # Forced/internal writes bypass furthest-wins; linked device rewinds need fresh reading.
    # Furthest-wins compares against THIS user's own last position
    # (kosync_user_progress), so one user's rewind is never judged against
    # another user's further position on the same shared hash. Falls back to the
    # shared row only for a single-user-no-accounts install (no per-user row).
    user_prog = _database_service.get_user_kosync_progress(doc_hash, request_user_id)
    baseline = user_prog
    if baseline is None and kosync_doc is not None:
        # Pre-migration / first PUT: use the shared row as baseline only when it
        # is this user's own or unstamped (legacy), never another user's.
        doc_user_id = getattr(kosync_doc, "user_id", None)
        if request_user_id is None or doc_user_id in (None, request_user_id):
            baseline = kosync_doc
    # A copy's own last report shows where its device has been, unless BookBridge wrote it.
    device_reported_pct = 0.0
    if baseline is not None and baseline.percentage and not _is_internal_kosync_device(
        getattr(baseline, "device", None), getattr(baseline, "device_id", None)
    ):
        device_reported_pct = float(baseline.percentage)
    # A GET answers with the reader's KoSync State for the book, so a stale device
    # must not regress that State. That holds when the hash has no saved position of
    # its own (newly linked through a sibling or filename match), and when the book has
    # moved past the saved one (by the audiobook or another device). A push that takes
    # the book back from there needs the rewind proof that follows (#215).
    state_baseline = False
    observation_doc = kosync_doc
    newly_matched = bool(put_book) and not getattr(kosync_doc, "linked_abs_id", None)
    if newly_matched:
        observation_doc = SimpleNamespace(linked_abs_id=put_book.abs_id)
    if put_book and furthest_wins and not is_internal and not force_update:
        state_book = put_book
        state = _database_service.get_state(state_book.abs_id, "kosync", user_id=request_user_id) if state_book else None
        own_pct = float(baseline.percentage) if baseline is not None and baseline.percentage else 0.0
        if state is not None and state.percentage and float(state.percentage) > own_pct + 0.0001:
            baseline = SimpleNamespace(percentage=state.percentage, device=None, device_id=None, timestamp=None,
                                       progress=getattr(state, "xpath", None))
            state_baseline = True
    baseline_pct = float(baseline.percentage) if baseline and baseline.percentage else 0
    baseline_device = getattr(baseline, "device", None)
    baseline_device_id = getattr(baseline, "device_id", None)
    same_device = bool(baseline and baseline_device_id and baseline_device_id == device_id)

    if data.get('fill_if_absent') and is_internal and _kosync_position_is_held(
        doc_hash, kosync_doc, baseline, request_user_id
    ):
        logger.info(
            f"KOSync: Ignored fill-if-absent push for doc {doc_hash}: this user already has a "
            f"stored position, which a starting-position fill must not replace"
        )
        # 409, not 200: the caller must not record the fill as the position held here.
        return jsonify({"document": doc_hash, "message": "Position already stored"}), 409

    # Unlinked documents retain the legacy unclaimed-device behavior.
    # Linked books need fresh reading proof even after a bot wrote the baseline.
    baseline_unclaimed = not state_baseline and (
        not baseline_device_id or _is_internal_kosync_device(baseline_device, baseline_device_id)
    )

    # A copy that has never been where the book is now, because no GET sent it there and
    # its device never reported it, can only say where that copy was, not where the
    # reader meant to be: one that just matched, or one behind the book after a restart.
    # A push from it behind the book saves to the copy, but it doesn't move the book
    # or count toward a deliberate rewind (#215).
    book_state = None
    if put_book is not None and furthest_wins and not force_update and not is_internal:
        book_state = _database_service.get_state(put_book.abs_id, "kosync", user_id=request_user_id)
    if book_state is not None and book_state.percentage \
            and float(percentage) < float(book_state.percentage) - 0.0001:
        known_pct = max(float(_last_book_position_sent(request_user_id, doc_hash) or 0.0), device_reported_pct)
        if known_pct < float(book_state.percentage) - 0.0001:
            if newly_matched:
                _register_hash_for_book(
                    doc_hash, put_book, user_id=request_user_id,
                    exact=getattr(put_book, "kosync_doc_id", None) == doc_hash,
                )
            with getattr(_database_service, "kosync_state_lock", None) or nullcontext():
                if _database_service.upsert_user_kosync_progress(
                    doc_hash, percentage, progress=progress, device=device,
                    device_id=device_id, timestamp=now, user_id=request_user_id,
                ) is not None:  # Kept nowhere without accounts: then it is no report to compare with.
                    _record_device_report(request_user_id, doc_hash, device_id, progress, percentage)
            logger.info(
                "KOSync: Held progress from '%s' for doc %s (%.2f%%): '%s' is at %.2f%% and "
                "this copy hasn't been sent that position yet",
                device, doc_hash, float(percentage) * 100, put_book.abs_title,
                float(book_state.percentage) * 100,
            )
            return jsonify({"document": doc_hash, "timestamp": int(datetime_to_epoch(now))}), 200

    # Record what the device said BEFORE furthest-wins can reject it. A rejected
    # report is still a true observation of where that reader is, and recording it
    # only after the gate made the corroborated-rewind rule unreachable for a second
    # device: proving the rewind needs observations, observations needed accepted
    # PUTs, and the PUTs were rejected for being the rewind (issue #215).
    if not is_internal:
        _record_external_kosync_observation(observation_doc, percentage, device, request_user_id)

    linked_position = bool(getattr(observation_doc, "linked_abs_id", None))
    if (
        furthest_wins
        and baseline_pct
        and not force_update
        and (linked_position or not same_device)
        and not is_internal
    ):
        new_pct = float(percentage)
        if new_pct < baseline_pct - 0.0001 and _put_not_behind_in_text(
            doc_hash, put_book or observation_doc, progress, getattr(baseline, "progress", None),
            new_pct, baseline_pct,
        ):
            logger.info(
                "KOSync: Accepting progress from '%s' for doc %s (%.2f%% vs stored %.2f%%): "
                "percentages differ between readers, and its position is not behind the stored one in the text",
                device, doc_hash, new_pct * 100, baseline_pct * 100,
            )
        elif new_pct < baseline_pct - 0.0001:
            corroborated = False
            fresh_movement = True
            if linked_position or not baseline_unclaimed:
                corroborated = _backward_move_is_corroborated(
                    observation_doc, device, request_user_id,
                )
            if linked_position:
                fresh_movement = _discovery_anchor_may_match(
                    request_user_id, doc_hash, device_key, percentage,
                    baseline=baseline_pct, minimum_delta=0.0, consume=corroborated,
                )
            if baseline_unclaimed and not linked_position:
                logger.info(
                    f"KOSync: Allowing rewind from '{device}' for doc {doc_hash} "
                    f"({baseline_pct:.2%} -> {new_pct:.2%}): the higher position was never "
                    f"claimed by another device (stored device_id="
                    f"{baseline_device_id or 'none'}), so furthest-wins has no peer to defend"
                )
            elif corroborated and fresh_movement:
                logger.info(
                    f"KOSync: Allowing rewind from '{device}' for doc {doc_hash} "
                    f"({baseline_pct:.2%} -> {new_pct:.2%}): that device has kept reading on "
                    f"from the new position, which is what separates a deliberate rewind "
                    f"from a stale reader simply being opened"
                )
            else:
                logger.info(
                    "KOSync: Ignored progress from '%s' for doc %s "
                    "(user has higher: %.2f%% vs new %.2f%%): awaiting fresh forward reading",
                    device, doc_hash, baseline_pct * 100, new_pct * 100,
                )
                # Still this device's last report: a later re-send must be compared with it.
                with getattr(_database_service, "kosync_state_lock", None) or nullcontext():
                    _record_device_report(request_user_id, doc_hash, device_id, progress, percentage)
                return jsonify({
                    "document": doc_hash,
                    "timestamp": int(datetime_to_epoch(baseline.timestamp)) if baseline and baseline.timestamp else int(datetime_to_epoch(now))
                }), 200

    # An internal write for this user must not land in a shared row another user
    # owns: _respond_from_book_states serves owned rows as that owner's position.
    prior_owner = kosync_doc.user_id if kosync_doc is not None else None
    other_owned = request_user_id is not None and prior_owner not in (None, request_user_id)
    foreign_row = is_internal and other_owned

    if kosync_doc is None:
        kosync_doc = KosyncDocument(
            document_hash=doc_hash,
            progress=progress,
            percentage=percentage,
            device=device,
            device_id=device_id,
            timestamp=progress_timestamp,
            user_id=request_user_id,
        )
        logger.info(f"KOSync: New document tracked: {doc_hash} from device '{device}'")
    else:
        logger.info(
            f"KOSync: Received progress from '{device}' for doc {doc_hash} -> "
            f"{float(percentage):.2%} (Updated from {float(kosync_doc.percentage) if kosync_doc.percentage else 0:.2%})"
        )
        existing_device = kosync_doc.device
        existing_device_id = kosync_doc.device_id
        kosync_doc.progress = progress
        kosync_doc.percentage = percentage
        if is_internal and not _is_internal_kosync_device(existing_device, existing_device_id):
            logger.debug(
                "KOSync: Preserving external device identity '%s' (%s) for doc %s during internal update from '%s'",
                existing_device or "unknown",
                existing_device_id or "no-device-id",
                doc_hash,
                device or "unknown",
            )
        else:
            kosync_doc.device = device
            kosync_doc.device_id = device_id
        kosync_doc.timestamp = progress_timestamp
        if request_user_id is not None and not is_internal:
            kosync_doc.user_id = request_user_id

    # Serialize accepted progress persistence with the snapshot check. A device update that
    # arrives after the cycle read must not be overwritten by that cycle's push.
    resent_at = None
    with getattr(_database_service, "kosync_state_lock", None) or nullcontext():
        if not is_internal:
            # Dated when it becomes readable: a cycle read that missed it started earlier.
            # With latest-wins, a position the device re-sends keeps the time it was first reported, unless marked deliberate.
            if not (furthest_wins or isinstance(data.get("metadata"), dict) and data["metadata"].get("deliberate") is True):
                resent_at = _resent_position_time(doc_hash, request_user_id, device_id, progress, percentage)
                if resent_at is None and _resent_over_newer_report(
                    request_user_id, doc_hash, device_id, progress, percentage,
                ):
                    # The row no longer shows this report: what the copy holds now is more recent.
                    logger.info(
                        "KOSync: Ignored progress re-sent by '%s' for doc %s (%.2f%%): this copy has "
                        "been written since that device reported it", device, doc_hash, float(percentage) * 100,
                    )
                    return jsonify({"document": doc_hash, "timestamp": int(datetime_to_epoch(now))}), 200
            progress_timestamp = kosync_doc.timestamp = resent_at or utcnow()
        if is_internal and read_started_at is not None and put_book and (
            not furthest_wins or data.get("_bridge_keep_newer") is True
        ):
            rows = _database_service.get_user_kosync_progress_for_book(
                put_book.abs_id, user_id=request_user_id,
            )
            if not rows:
                rows = _database_service.get_kosync_documents_for_book(put_book.abs_id)
                if request_user_id is not None:
                    rows = [row for row in rows if getattr(row, "user_id", None) in (None, request_user_id)]
            # Rows are dated to the microsecond, so compare against the snapshot rounded the
            # same way: the raw float can sit just below the bridge's own row from it.
            snapshot_at = parse_service_timestamp(progress_timestamp) or read_started_at
            newer_device_row = any(
                (parse_service_timestamp(row.timestamp) or 0) > snapshot_at
                for row in rows
            )
            if newer_device_row:
                logger.info(
                    "KOSync: Ignored stale bridge write for doc %s; device progress arrived after the cycle read",
                    doc_hash,
                )
                return jsonify({"document": doc_hash, "message": "Newer device progress was received"}), 409
        if not foreign_row:
            _database_service.save_kosync_document(kosync_doc)
        # Every accepted write is recorded for the user who made it, including
        # bridge pushes; the per-user row is the GET isolation boundary.
        _database_service.upsert_user_kosync_progress(
            doc_hash, percentage, progress=progress, device=device,
            device_id=device_id, timestamp=progress_timestamp, user_id=request_user_id,
        )
        if not is_internal:
            _record_device_report(request_user_id, doc_hash, device_id, progress, percentage)
    if not is_internal and not resent_at:
        _record_recent_external_kosync_put(doc_hash, device, device_id, percentage, now_ts, request_user_id)

    # Update linked book if exists
    linked_book = None
    if kosync_doc.linked_abs_id:
        linked_book = _database_service.get_book(kosync_doc.linked_abs_id)
    else:
        linked_book = _database_service.get_book_by_kosync_id(doc_hash)
        exact_hit = linked_book is not None
        if not linked_book and not is_internal:
            # A device push links the book the furthest-wins gate judged it against.
            # A second lookup can match where the gate's did not (the filename
            # index fills in the background) and link a stale position without that check.
            linked_book = put_book
        elif not linked_book:
            # Mirror the GET path: an unlinked device hash may belong to an
            # already-mapped book (e.g. a different EPUB build of the same title),
            # resolvable via a filename sibling. Try that before falling through to
            # auto-discovery so we link instead of creating a duplicate mapping.
            linked_book = _resolve_book_by_sibling_hash(
                doc_hash, existing_doc=kosync_doc,
                user_id=request_user_id, filename_variants=False,
            )
        if linked_book and (exact_hit or not other_owned):
            _register_hash_for_book(doc_hash, linked_book, user_id=request_user_id, exact=exact_hit)

    if linked_book and not is_internal:
        if not _kosync_user_may_access_book(linked_book):
            return _defer_kosync_book_access(doc_hash, linked_book, source="put", discover=may_match)
        # A match route may have linked this hash itself, skipping _register_hash_for_book.
        _adopt_cwa_identity(doc_hash, linked_book)
        # A re-send is no new position: the State and the sync cycle keep theirs (a State
        # is written only for a reader who has none).
        _record_user_kosync_state(
            linked_book, percentage, progress, now, request_user_id, only_if_missing=bool(resent_at),
        )
        if not resent_at and linked_book.kosync_doc_id and linked_book.kosync_doc_id != doc_hash:
            # The sync cycle reads that State back with a GET on the book's own hash.
            _record_recent_external_kosync_put(
                linked_book.kosync_doc_id, device, device_id, percentage, now_ts, request_user_id,
            )

    # AUTO-DISCOVERY
    if not linked_book:
        if not _is_valid_hex_hash(doc_hash):
            logger.warning(
                f"⚠️ KOSync: Rejected malformed document ID: '{doc_hash}' (PUT from {request.remote_addr})"
            )
        else:
            if may_match:
                _schedule_auto_discovery(
                    doc_hash,
                    user_id=request_user_id,
                    source="put",
                )
            else:
                reason = "no qualifying forward reading from this device"
                logger.info(
                    "KOSync: Not matching %s from '%s' yet: %s — a match needs this reader to read forward",
                    doc_hash,
                    device,
                    reason,
                )

    if linked_book:
        # _record_user_kosync_state already wrote the per-user State (a re-send only when
        # there was none); it keeps the cycle's last-seen position as the baseline so
        # delta detection still works.
        logger.debug(f"KOSync: Updated linked book '{linked_book.abs_title}' to {percentage:.2%}")

        # Debounce sync trigger — wait until the reader stops turning pages
        # Skip if the update came from the sync bot itself (prevents sync→PUT→sync loop)
        # Skip if instant sync is globally disabled.
        if linked_book.status == 'active' and not is_internal:
            try:
                _update_grouped_kosync_session(
                    linked_book,
                    doc_hash,
                    device,
                    device_id,
                    percentage,
                    now_ts,
                )
            except Exception as e:
                logger.warning(f"KOSync session grouping failed for '{linked_book.abs_id}': {e}", exc_info=True)

        instant_sync_enabled = env_truthy('INSTANT_SYNC_ENABLED', 'true')
        if is_internal:
            # Internal writes (sync/reset flows) should cancel any pending user debounce
            # event for this book so we don't replay stale progress right after a reset.
            with _kosync_debounce_lock:
                # Only this reader's: another reader's pending device progress still needs its sync.
                own_key = (linked_book.abs_id, getattr(g, 'kosync_user_id', None))
                cleared = [k for k in _kosync_debounce if k == own_key]
                for k in cleared:
                    del _kosync_debounce[k]
                if cleared:
                    logger.debug(f"KOSync PUT: Cleared pending debounce for internal update on '{linked_book.abs_title}'")
        if linked_book.status == 'active' and _manager and not is_internal and instant_sync_enabled:
            logger.debug(f"KOSync PUT: Progress event recorded for '{linked_book.abs_title}'")
            _record_kosync_event(linked_book.abs_id, linked_book.abs_title, user_id=getattr(g, 'kosync_user_id', None))

    response_timestamp = now.isoformat() + "Z"
    if device and device.lower() == "booknexus":
        # BookNexus expects an integer timestamp (Unix epoch)
        response_timestamp = int(datetime_to_epoch(now))

    return jsonify({
        "document": doc_hash,
        "timestamp": response_timestamp
    }), 200


def _scoped_manifest_response(manifest, user_id):
    try:
        return jsonify(_scope_manifest_to_user(manifest, user_id)), 200
    except ManifestOwnershipUnavailable:
        get_persistent_condition_logger().warn(
            logger, f"manifest-ownership-withheld:{user_id}",
            "Device-sync manifest withheld because ownership lookup failed (user_id=%s)",
            user_id, exc_info=True,
        )
        return jsonify({"error": "Manifest ownership unavailable"}), 503
    except ManifestShelfFilterUnavailable as e:
        get_persistent_condition_logger().warn(
            logger, f"manifest-shelf-filter-withheld:{user_id}",
            "Device-sync manifest withheld, shelf filter unavailable (user_id=%s): %s",
            user_id, e, exc_info=True,
        )
        return jsonify({"error": "Shelf filter unavailable", "detail": str(e)}), 503


@kosync_sync_bp.route('/device-sync/manifest', methods=['GET'])
@kosync_sync_bp.route('/koreader/device-sync/manifest', methods=['GET'])
@kosync_auth_required
def koreader_device_sync_manifest():
    """Return the optional KOReader managed-folder sync manifest.

    The response is always served from a pre-built cache maintained by
    _manifest_prebuilder_loop(), so this endpoint returns in <200 ms.
    On a cold start (cache not yet populated) it falls back to an inline
    build and primes the cache so subsequent requests are instant.
    """
    global _manifest_cache
    # First-time device sync starts here; returning installs can also start
    # the prebuilder on a catalog change before the device connects.
    _start_manifest_prebuilder()
    note_device_sync_activity()

    user_id = getattr(g, "kosync_user_id", None)

    with _manifest_cache_lock:
        cached = _manifest_cache

    if cached is not None:
        return _scoped_manifest_response(cached, user_id)

    # Cold start after a restart: serve the last manifest written to disk rather
    # than rebuilding inline. A rebuild walks the whole catalogue (minutes on a
    # large library) and readers commonly sync straight after a restart. The
    # prebuilder refreshes this within its next cycle, and the manifest's own
    # revision lets the device notice when it changes.
    persisted = _load_persisted_manifest()
    if persisted is not None:
        with _manifest_cache_lock:
            _manifest_cache = persisted
        signal_manifest_rebuild()
        logger.info("📄 Served the persisted device-sync manifest while the cache rebuilds")
        return _scoped_manifest_response(persisted, user_id)

    # Never built before (fresh install): no choice but to build inline.
    service = _get_koreader_device_sync_service()
    if not service:
        return jsonify({"error": "Device sync service unavailable"}), 503

    manifest = service.build_manifest()
    with _manifest_cache_lock:
        _manifest_cache = manifest
    _persist_manifest_cache(manifest)

    return _scoped_manifest_response(manifest, user_id)


@kosync_sync_bp.route('/device-sync/books/<path:abs_id>/download', methods=['GET'])
@kosync_sync_bp.route('/koreader/device-sync/books/<path:abs_id>/download', methods=['GET'])
@kosync_auth_required
def koreader_device_sync_download(abs_id):
    """Download the original ebook for a bridge-managed KOReader sync item."""
    note_device_sync_activity()
    service = _get_koreader_device_sync_service()
    if not service:
        return jsonify({"error": "Device sync service unavailable"}), 503

    # Membership gate: a device may only download books its user has claimed.
    # Deny only when the book is claimed by other users and not this one (a book
    # with no claims stays downloadable for back-compat). 404 (not 403) so a
    # foreign abs_id is indistinguishable from a missing one.
    user_id = getattr(g, "kosync_user_id", None)
    if user_id is not None and _database_service is not None:
        claimants = _database_service.get_book_user_ids(abs_id)
        # Require an explicit claim: a device may only download books its user has
        # matched (an unclaimed book is on nobody's manifest and is not served).
        if user_id not in claimants:
            return jsonify({"error": "Book not available"}), 404

    resolved = service.resolve_download(abs_id)
    if not resolved:
        return jsonify({"error": "Book not available"}), 404

    path = resolved["path"]
    filename = resolved["filename"]
    content_hash = resolved["content_hash"]
    mime_type = resolved.get("mime_type") or mimetypes.guess_type(filename)[0] or "application/octet-stream"

    response = send_file(
        path,
        mimetype=mime_type,
        as_attachment=True,
        download_name=filename,
        conditional=True,
        etag=False,
        max_age=0,
    )
    response.set_etag(content_hash)
    # Content-Disposition is left to send_file, which RFC 5987-encodes a non-ASCII
    # download_name. Overwriting it with a raw f-string put the literal filename in
    # the header, and a WSGI server encodes headers as latin-1: a curly apostrophe
    # (any curly apostrophe) raised UnicodeEncodeError while writing the
    # response, killing the connection mid-download. The device saw only a read
    # timeout and retried forever. BridgeSync never reads this header anyway -- it
    # takes the filename from the manifest.
    return response


# ---------------- Device word map and sync trigger ----------------
#
# For reader apps that pair an ebook with its audiobook (read-along, and jumping
# from one to the other at the same word). Same per-user KOSync credentials and
# the same claim rule as the download route above: a device sees only books its
# user has matched, and a foreign book answers 404 like a missing one.

_word_map_service = None
_word_map_service_lock = threading.Lock()


def _get_word_map_service():
    global _word_map_service
    if _container is None or _database_service is None:
        return None
    with _word_map_service_lock:
        if _word_map_service is None:
            from src.services.word_map_service import WordMapService
            _word_map_service = WordMapService(
                _database_service,
                _container.alignment_service(),
                _container.ebook_parser(),
            )
        return _word_map_service


def _device_claimed_book(abs_id):
    """The book when the authenticated device's user has claimed it, else None."""
    if _database_service is None:
        return None
    book = _database_service.get_book(abs_id)
    if book is None:
        return None
    user_id = getattr(g, "kosync_user_id", None)
    if user_id is not None and user_id not in _database_service.get_book_user_ids(abs_id):
        return None
    return book


@kosync_sync_bp.route('/device-sync/books/lookup', methods=['GET'])
@kosync_sync_bp.route('/koreader/device-sync/books/lookup', methods=['GET'])
@kosync_auth_required
def device_sync_book_lookup() -> ResponseReturnValue:
    """Find the user's BookBridge books for a Grimmory or BookOrbit book id.

    A reader app knows its library's ids, not BookBridge's ``abs_id``. Pass
    ``source`` (``grimmory`` or ``bookorbit``) and ``id``; ``grimmory_id=<id>``
    is kept as shorthand. The id can be the ebook's or the audiobook's, so an
    entry holding both files matches on either side.
    """
    source = (request.args.get('source') or '').strip().lower()
    source_id = (request.args.get('id') or '').strip()
    if not source and request.args.get('grimmory_id'):
        source, source_id = 'grimmory', request.args['grimmory_id'].strip()
    if not source_id or not (is_grimmory_source(source) or source == 'bookorbit'):
        return jsonify({"error": "source (grimmory or bookorbit) and id are required"}), 400
    if _database_service is None:
        return jsonify({"error": "Database unavailable"}), 503

    db = _database_service
    user_id = getattr(g, "kosync_user_id", None)
    if source == 'bookorbit':
        # BookOrbit ids are per user: confirm each candidate resolves to this id for them.
        candidates = [
            book for book in db.find_books_by_bookorbit_id(user_id, source_id)
            if source_id in (db.resolve_bookorbit_ebook_id(user_id, book),
                             db.resolve_bookorbit_audio_id(user_id, book))
        ]
    else:
        candidates = [
            db.get_book_by_ebook_source("BookLore", source_id),
            db.get_book_by_audio_source("BookLore", source_id),
        ]
    books, seen = [], set()
    for book in candidates:
        if book is None or book.abs_id in seen:
            continue
        seen.add(book.abs_id)
        if _device_claimed_book(book.abs_id) is None:
            continue
        # The same test the sync engine uses before reading a stored map.
        has_map = getattr(book, "transcript_file", None) == "DB_MANAGED"
        books.append({
            "abs_id": book.abs_id,
            "title": getattr(book, "abs_title", None),
            "sync_mode": getattr(book, "sync_mode", None),
            "status": getattr(book, "status", None),
            "ebook_grimmory_id": getattr(book, "ebook_source_id", None) if is_grimmory_source(getattr(book, "ebook_source", None)) else None,
            "audio_grimmory_id": getattr(book, "audio_source_id", None) if getattr(book, "audio_source", None) == "BookLore" else None,
            "ebook_bookorbit_id": db.resolve_bookorbit_ebook_id(user_id, book),
            "audio_bookorbit_id": db.resolve_bookorbit_audio_id(user_id, book),
            "has_word_map": has_map,
        })
    return jsonify({"books": books})


@kosync_sync_bp.route('/device-sync/books/by-hash', methods=['GET'])
@kosync_sync_bp.route('/koreader/device-sync/books/by-hash', methods=['GET'])
@kosync_auth_required
def device_sync_book_by_hash() -> ResponseReturnValue:
    """The reader's book for a KOReader document hash, with each reading app's position.

    For the plugin's "This book" sheet. Pass ``hash`` once or more (KOSync's own
    digest, the file's partial MD5); the first one linked to a book the device's
    user has wins. Read-only: an unknown hash is not resolved or registered here,
    so the sheet shows "not matched yet" until KOSync has synced the book once.
    Trackers are left out; ``pct`` is a 0-1 fraction, ``seconds`` set for audio.
    """
    if _database_service is None:
        return jsonify({"error": "Database unavailable"}), 503
    db = _database_service
    book = None
    for doc_hash in request.args.getlist('hash')[:4]:
        doc_hash = (doc_hash or '').strip().lower()
        if not doc_hash:
            continue
        doc = db.get_kosync_document(doc_hash)
        abs_id = getattr(doc, "linked_abs_id", None) or getattr(db.get_book_by_kosync_id(doc_hash), "abs_id", None)
        book = _device_claimed_book(abs_id) if abs_id else None
        if book is not None:
            break
    if book is None:
        return jsonify({"error": "Book not matched"}), 404, _NO_STORE

    positions = []
    for state in db.get_states_for_book(book.abs_id, user_id=getattr(g, "kosync_user_id", None)):
        key = (state.client_name or "").lower()
        name = SERVICE_DISPLAY_NAMES.get(key)
        if name is None or state.percentage is None:
            continue
        audio = key in AUDIO_CLIENT_KEYS
        positions.append({
            "service": key,
            "name": name,
            "audio": audio,
            "pct": min(max(float(state.percentage), 0.0), 1.0),
            "seconds": float(state.timestamp) if audio and state.timestamp is not None else None,
            "updated_at": state.service_updated_at or state.last_updated,
        })
    positions.sort(key=lambda item: item["updated_at"] or 0, reverse=True)
    return jsonify({
        "abs_id": book.abs_id,
        "title": getattr(book, "abs_title", None),
        "status": getattr(book, "status", None),
        "positions": positions,
        "recap": recap_available(book),
    }), 200, _NO_STORE


# Per-reader answers behind custom auth headers: no shared cache may keep them.
_NO_STORE = {"Cache-Control": "private, no-store"}


@kosync_sync_bp.route('/device-sync/books/<path:abs_id>/recap', methods=['GET'])
@kosync_sync_bp.route('/koreader/device-sync/books/<path:abs_id>/recap', methods=['GET'])
@kosync_auth_required
def device_sync_book_recap(abs_id: str) -> ResponseReturnValue:
    """The reader's story so far and characters, as on the web book page, for the plugin.

    Same position rule and background build as ``/api/book/<abs_id>/recap``; the
    per-part summaries are left out to keep the answer small.
    """
    book = _device_claimed_book(abs_id)
    if book is None:
        return jsonify({"error": "Book not available"}), 404, _NO_STORE
    if not recap_enabled() or not recap_on_for_book(book):
        return jsonify({"state": "off"}), 404, _NO_STORE
    try:
        states = _database_service.get_states_for_book(abs_id, user_id=getattr(g, "kosync_user_id", None))
        service = StoryRecapService(_database_service, _container.ebook_parser(), create_llm_client(),
                                    getattr(_manager, "alignment_service", None))
        view = service.reader_view(book, states)
    except Exception as exc:
        logger.warning("Story recap unavailable for %s: %s", abs_id, exc, exc_info=True)
        return jsonify({"state": "unavailable"}), 200, _NO_STORE
    return jsonify({
        "state": view.get("state"),
        "recap": view.get("recap"),
        "through": view.get("through"),
        "building": bool(view.get("building")),
        "characters": [
            {key: person.get(key) for key in ("name", "role", "description", "connections")}
            for person in view.get("characters") or []
        ],
    }), 200, _NO_STORE


@kosync_sync_bp.route('/device-sync/books/<path:abs_id>/word-map', methods=['GET'])
@kosync_sync_bp.route('/koreader/device-sync/books/<path:abs_id>/word-map', methods=['GET'])
@kosync_auth_required
def device_sync_word_map(abs_id: str) -> ResponseReturnValue:
    """Audio timestamps paired with in-text EPUB CFIs, for read-along and handoff.

    200 with the map once matching is done; 202 with progress while it isn't;
    409 when the book has no ebook or its text can't be placed in the EPUB.
    The map is built on first request after each re-match and then cached, so
    the first call for a long book can take several seconds.

    ``?locator=xpath`` returns KOReader XPaths instead of CFI paths, for readers
    built on crengine; that map is built and cached separately.
    """
    book = _device_claimed_book(abs_id)
    if book is None:
        return jsonify({"error": "Book not available"}), 404
    service = _get_word_map_service()
    if service is None:
        return jsonify({"error": "Word map service unavailable"}), 503

    # The EPUB whose text the alignment map was built against, when that is certain.
    epub = (_manager and _manager._get_alignment_epub_filename(book)) or getattr(book, "ebook_filename", None)
    locator = (request.args.get("locator") or "cfi").strip().lower()
    # The XPath map is slow to build (about a minute for a long book): build it off
    # the request and say when to ask again.
    status, body = service.get_word_map(book, epub, locator=locator, background=(locator == "xpath"))
    if status != 200:
        response = jsonify(body)
        if status == 202 and body.get("retry_after"):
            response.headers["Retry-After"] = str(body["retry_after"])
        return response, status

    from src.services.word_map_service import word_map_etag
    response = jsonify(body)
    response.set_etag(word_map_etag(body))
    return response.make_conditional(request)


@kosync_sync_bp.route('/device-sync/books/<path:abs_id>/sentences', methods=['GET'])
@kosync_sync_bp.route('/koreader/device-sync/books/<path:abs_id>/sentences', methods=['GET'])
@kosync_auth_required
def device_sync_sentences(abs_id: str) -> ResponseReturnValue:
    """KOReader positions of the sentences narrated in a stretch of the audiobook.

    ``?from=<seconds>&to=<seconds>`` (at most 15 minutes). For a reader that
    marks the sentence being narrated: small and quick, where the word map is
    the whole book. Same 202 / 409 answers as the word map.
    """
    book = _device_claimed_book(abs_id)
    if book is None:
        return jsonify({"error": "Book not available"}), 404
    service = _get_word_map_service()
    if service is None:
        return jsonify({"error": "Word map service unavailable"}), 503
    try:
        start = float(request.args.get("from", 0))
        end = float(request.args.get("to", start + 300.0))
    except ValueError:
        return jsonify({"status": "bad_range", "error": "from and to must be numbers"}), 400

    epub = (_manager and _manager._get_alignment_epub_filename(book)) or getattr(book, "ebook_filename", None)
    if not (math.isfinite(start) and math.isfinite(end)):
        return jsonify({"status": "bad_range", "error": "from and to must be numbers"}), 400
    status, body = service.get_sentences(book, epub, start, end)
    response = jsonify(body)
    response.headers["Cache-Control"] = "no-store"
    return response, status


@kosync_sync_bp.route('/device-sync/books/<path:abs_id>/playback', methods=['GET'])
@kosync_sync_bp.route('/koreader/device-sync/books/<path:abs_id>/playback', methods=['GET'])
@kosync_auth_required
def device_sync_playback(abs_id: str) -> ResponseReturnValue:
    """Where the audiobook is playing right now, for a device that follows the narration.

    200 with playing / position / rate, estimated from the player's reports to
    Audiobookshelf. With ``?rev=<last rev>&wait=<seconds>`` the request is held
    until the answer changes (play, pause, skip, new speed) or the wait runs out.
    409 when the book's audio is not an Audiobookshelf item; 503 when BookBridge
    has no live connection to Audiobookshelf for this reader right now.
    """
    book = _device_claimed_book(abs_id)
    if book is None:
        return jsonify({"error": "Book not available"}), 404

    if getattr(book, "sync_mode", None) == "ebook_only":
        return jsonify({"status": "no_audio", "error": "This book has no audiobook in BookBridge"}), 409
    item_id = _playback_item_id(book)
    if item_id is None:
        return jsonify({"status": "unsupported_source",
                        "error": "Live playback needs the audiobook to be in Audiobookshelf"}), 409

    from src.services.playback_service import MAX_WAIT_SECONDS, get_playback_service
    service = get_playback_service()
    rev = request.args.get("rev")
    try:
        wait = float(request.args.get("wait", 0))
    except ValueError:
        wait = float("nan")
    if not 0.0 <= wait < float("inf"):
        return jsonify({"status": "bad_request", "error": "wait must be a number of seconds, 0 or more"}), 400

    state = service.get(_playback_scope(getattr(g, "kosync_user_id", None)), book.abs_id,
                        item_id=item_id, rev=rev, wait=min(wait, MAX_WAIT_SECONDS))
    if state is None:
        return jsonify({"status": "no_live_source",
                        "error": "No live Audiobookshelf connection for this reader"}), 503
    state["abs_id"] = book.abs_id
    response = jsonify(state)
    response.headers["Cache-Control"] = "no-store"
    return response


def _playback_scope(user_id):
    """Whose Audiobookshelf listener answers for this reader.

    A reader's own listener, always. The shared listener (``None``) is the
    primary admin's account (see ``global_fallback_allowed``), so only that
    admin, or a single-user install with no accounts, is served from it:
    anyone else would be shown another person's listening. A reader whose own
    listener is down gets "no live source", never the shared one.
    """
    if user_id is None:
        return None
    from src.services.playback_service import get_playback_service
    if get_playback_service().has_source(user_id):
        return user_id
    return None if _manifest_fallback_policy(user_id) else user_id


def _playback_item_id(book):
    """The Audiobookshelf library item whose progress is this book's audio position."""
    if str(getattr(book, "audio_source", "") or "").upper() == "ABS" and getattr(book, "audio_source_id", None):
        return str(book.audio_source_id)
    abs_id = str(getattr(book, "abs_id", "") or "")
    return abs_id if abs_id and ":" not in abs_id else None


@kosync_sync_bp.route('/device-sync/books/<path:abs_id>/sync-now', methods=['POST'])
@kosync_sync_bp.route('/koreader/device-sync/books/<path:abs_id>/sync-now', methods=['POST'])
@kosync_auth_required
def device_sync_now(abs_id: str) -> ResponseReturnValue:
    """Sync one book for the device's user now, instead of at the next poll.

    For an app that just saved a position to one service (closing the ebook, say)
    and wants the other services caught up before the user switches to the
    audiobook. Runs in the background; the response only says it started.
    """
    book = _device_claimed_book(abs_id)
    if book is None:
        return jsonify({"error": "Book not available"}), 404
    if not _manager:
        return jsonify({"error": "Sync engine unavailable"}), 503

    user_id = getattr(g, "kosync_user_id", None)
    if user_id is not None:
        target, kwargs = _manager.sync_cycle, {'target_abs_id': abs_id, 'user_id': user_id}
    else:
        target, kwargs = _manager.run_sync_for_all_users, {'target_abs_id': abs_id}
    key = (abs_id, user_id)
    with _device_sync_now_lock:
        already_running = key in _device_sync_now_inflight
        if already_running:
            # One thread per book and reader; a repeat while it runs becomes one queued follow-up.
            # Queued under the lock so the running thread's exit always dispatches it.
            _manager._queue_pending_sync(abs_id, user_id=user_id)
        else:
            worker = threading.Thread(target=_run_device_sync_now, args=(key, target, kwargs), daemon=True)
            _device_sync_now_inflight[key] = worker
            worker.start()
    if already_running:
        logger.info(f"⚡ Device sync-now: '{getattr(book, 'abs_title', abs_id)}' already syncing, queued a follow-up")
        return jsonify({"started": True, "abs_id": abs_id}), 202
    logger.info(f"⚡ Device sync-now: syncing '{getattr(book, 'abs_title', abs_id)}'")
    return jsonify({"started": True, "abs_id": abs_id}), 202


def _run_device_sync_now(key: tuple, target, kwargs: dict) -> None:
    """Run one device sync-now and free its in-flight slot."""
    try:
        target(**kwargs)
    finally:
        with _device_sync_now_lock:
            _device_sync_now_inflight.pop(key, None)
        # A follow-up queued while this ran may have missed the cycle's own dispatch.
        dispatch = getattr(_manager, "_dispatch_pending_syncs", None)
        if dispatch is not None:
            dispatch()


@kosync_sync_bp.route('/device-sync/statistics', methods=['POST'])
@kosync_sync_bp.route('/koreader/device-sync/statistics', methods=['POST'])
@kosync_auth_required
def koreader_upload_statistics():
    """Receive incremental KOReader reading statistics uploads."""
    data = request.json
    if not data or not isinstance(data, dict):
        return jsonify({"error": "Expected JSON object"}), 400

    books = data.get("books")
    page_stats = data.get("page_stats")
    if not isinstance(books, list) or not isinstance(page_stats, list):
        return jsonify({"error": "Expected 'books' and 'page_stats' arrays"}), 400
    if len(books) > _KOREADER_STATS_MAX_BOOKS:
        return jsonify({"error": f"Too many books in statistics upload (max {_KOREADER_STATS_MAX_BOOKS})"}), 413
    if len(page_stats) > _KOREADER_STATS_MAX_PAGE_STATS:
        return jsonify({"error": f"Too many page_stats in statistics upload (max {_KOREADER_STATS_MAX_PAGE_STATS})"}), 413

    device = str(data.get("device") or "").strip()
    device_id = str(data.get("device_id") or "").strip()
    device_key = (device_id or device).strip()
    if not device_key:
        return jsonify({"error": "Missing device identity"}), 400

    if not _database_service:
        return jsonify({"error": "Database service unavailable"}), 503
    user_id = getattr(g, "kosync_user_id", None)

    def _persist():
        accepted = _database_service.upsert_koreader_book_stats(
            device=device,
            device_id=device_id,
            books=books,
            user_id=user_id,
        )
        result = _database_service.bulk_insert_koreader_page_stats(
            device=device,
            device_id=device_id,
            page_stats=page_stats,
            user_id=user_id,
        )
        if env_truthy('BOOKORBIT_READING_SESSIONS', 'true'):
            client = (_discovery_client('bookorbit_client') if get_current_user_id() is not None
                      else getattr(_manager, 'bookorbit_client', None) if _manager else None)
            if client and client.is_configured():
                from src.services.bookorbit_page_stat_service import BookOrbitPageStatService
                BookOrbitPageStatService(_database_service, client).enqueue_upload(device_id, page_stats)
        return accepted, result

    # A long sync cycle can hold the SQLite writer past the busy timeout, so a
    # single "database is locked" shouldn't surface as a 500. Retry with
    # exponential backoff before giving up (see issue #315).
    max_attempts = 3

    accepted_books = None
    page_insert_result = None
    for attempt in range(1, max_attempts + 1):
        try:
            accepted_books, page_insert_result = _persist()
            break
        except Exception as e:
            is_locked = "database is locked" in str(e).lower()
            if is_locked and attempt < max_attempts:
                backoff = 0.5 * (2 ** (attempt - 1))
                logger.warning(
                    "KOReader statistics write for device '%s' hit a locked database "
                    "(attempt %d/%d); retrying in %.1fs",
                    device_key, attempt, max_attempts, backoff, exc_info=True,
                )
                time.sleep(backoff)
                continue
            logger.error("KOReader statistics upload failed for device '%s': %s", device_key, e, exc_info=True)
            return jsonify({"error": "Failed to persist statistics upload"}), 500

    return jsonify({
        "accepted_books": int(accepted_books or 0),
        "accepted_page_stats": int(page_insert_result.get("accepted") or 0),
        "duplicate_page_stats": int(page_insert_result.get("duplicates") or 0),
        "echoed_page_stats": int(page_insert_result.get("echoes") or 0),
    }), 200


@kosync_sync_bp.route('/device-sync/statistics/merged', methods=['GET'])
@kosync_sync_bp.route('/koreader/device-sync/statistics/merged', methods=['GET'])
@kosync_auth_required
def koreader_merged_statistics():
    """Return other devices' page-stat events so the plugin can merge them locally."""
    if not env_truthy("KOREADER_COMBINE_DEVICE_STATS", "true"):
        return jsonify({"enabled": False, "page_stats": []}), 200

    device = str(request.args.get("device") or "").strip()
    device_id = str(request.args.get("device_id") or "").strip()
    device_key = (device_id or device).strip()
    if not device_key:
        return jsonify({"error": "Missing device identity"}), 400

    if not _database_service:
        return jsonify({"error": "Database service unavailable"}), 503

    since = None
    since_raw = request.args.get("since")
    if since_raw:
        try:
            since = float(since_raw)
        except (TypeError, ValueError):
            return jsonify({"error": "Invalid 'since' value"}), 400
    limit = _KOREADER_STATS_MERGE_LIMIT
    limit_raw = request.args.get("limit")
    if limit_raw:
        try:
            limit = max(min(int(limit_raw), _KOREADER_STATS_MERGE_LIMIT), 1)
        except (TypeError, ValueError):
            return jsonify({"error": "Invalid 'limit' value"}), 400

    try:
        user_id = getattr(g, "kosync_user_id", None)
        merged = _database_service.get_merged_koreader_page_stats(
            exclude_device_key=device_key,
            since=since,
            user_id=user_id,
            limit=limit,
        )
        page_stats = merged.get("page_stats") or []
        md5s = {row["md5"] for row in page_stats}
        books_meta = (
            _database_service.get_merged_koreader_book_meta(device_key, md5s, user_id=user_id) if md5s else []
        )
    except Exception as e:
        logger.error("KOReader merged statistics fetch failed for device '%s': %s", device_key, e, exc_info=True)
        return jsonify({"error": "Failed to fetch merged statistics"}), 500

    return jsonify({
        "enabled": True,
        "page_stats": page_stats,
        "books": books_meta,
        "watermark": merged.get("watermark"),
        "truncated": bool(merged.get("truncated")),
        # Whether the device should also file these merged reads into KOReader's
        # own reading history. That list is per-device by design ("books I opened
        # here"), so widening it to "books I read anywhere" is opt-in.
        "merge_history": user_preference_enabled("KOREADER_SYNC_READ_HISTORY", "false", _database_service),
    }), 200


@kosync_sync_bp.route('/device-sync/status', methods=['POST'])
@kosync_sync_bp.route('/koreader/device-sync/status', methods=['POST'])
@kosync_auth_required
def koreader_upload_book_status():
    """Receive each device's sidecar reading statuses (summary.status)."""
    if not user_preference_enabled("KOREADER_STATUS_SYNC_ENABLED", "true", _database_service):
        return jsonify({"enabled": False, "accepted": 0}), 200

    data = request.json
    if not data or not isinstance(data, dict):
        return jsonify({"error": "Expected JSON object"}), 400

    books = data.get("books")
    if not isinstance(books, list):
        return jsonify({"error": "Expected 'books' array"}), 400
    if len(books) > _KOREADER_STATUS_MAX_BOOKS:
        return jsonify({"error": f"Too many books in status upload (max {_KOREADER_STATUS_MAX_BOOKS})"}), 413

    device = str(data.get("device") or "").strip()
    device_id = str(data.get("device_id") or "").strip()
    if not (device_id or device).strip():
        return jsonify({"error": "Missing device identity"}), 400

    if not _database_service:
        return jsonify({"error": "Database service unavailable"}), 503

    accepted_rows = []
    rejected = 0
    for book in books:
        if not isinstance(book, dict):
            rejected += 1
            continue
        status = str(book.get("status") or "").strip().lower()
        if status not in _KOREADER_STATUS_VALUES:
            # Includes KOReader's empty status, which carries no decision.
            rejected += 1
            continue
        accepted_rows.append({
            "md5": book.get("md5"),
            "status": status,
            "modified": book.get("modified"),
            "rating": koreader_star_rating(book.get("rating")),
        })

    user_id = getattr(g, "kosync_user_id", None)
    try:
        accepted = _database_service.upsert_koreader_book_status(
            device=device,
            device_id=device_id,
            books=accepted_rows,
            user_id=user_id,
        )
    except Exception as e:
        logger.error(
            "KOReader status upload failed for device '%s': %s",
            (device_id or device), e, exc_info=True,
        )
        return jsonify({"error": "Failed to persist status upload"}), 500

    if accepted and any(row["rating"] is not None for row in accepted_rows):
        _schedule_koreader_rating_push(user_id)
    return jsonify({"enabled": True, "accepted": int(accepted or 0), "rejected": rejected}), 200


def _push_koreader_ratings(user_id: int | None) -> None:
    """Write the device's changed star ratings to the reader's BookOrbit."""
    token = set_current_user_id(user_id)
    try:
        push_koreader_ratings(_database_service, _discovery_client("bookorbit_client"), user_id)
    except Exception as e:
        logger.error("KOReader rating push to BookOrbit failed for user %s: %s", user_id, e, exc_info=True)
    finally:
        reset_current_user_id(token)


def _schedule_koreader_rating_push(user_id: int | None) -> None:
    """Coalesce this user's rating uploads onto one worker plus one rerun."""
    with _koreader_rating_workers_lock:
        if user_id in _koreader_rating_workers:
            _koreader_rating_workers[user_id] = True
            return
        _koreader_rating_workers[user_id] = False
    try:
        threading.Thread(target=_run_koreader_rating_worker, args=(user_id,), daemon=True,
                         name="koreader-rating-push").start()
    except RuntimeError as exc:
        with _koreader_rating_workers_lock:
            _koreader_rating_workers.pop(user_id, None)
        logger.warning("⭐ KOReader rating: could not start push worker for user %s: %s",
                       user_id, exc, exc_info=True)


def _run_koreader_rating_worker(user_id: int | None) -> None:
    """Run a user's rating push serially and consume uploads that arrived meanwhile."""
    while True:
        _push_koreader_ratings(user_id)
        with _koreader_rating_workers_lock:
            if _koreader_rating_workers.get(user_id):
                _koreader_rating_workers[user_id] = False
                continue
            _koreader_rating_workers.pop(user_id, None)
            return


@kosync_sync_bp.route('/device-sync/status/merged', methods=['GET'])
@kosync_sync_bp.route('/koreader/device-sync/status/merged', methods=['GET'])
@kosync_auth_required
def koreader_merged_book_status():
    """Return the winning reading status per book for the calling user.

    Every known book is returned rather than a per-device delta: the device
    resolves md5 -> local file through its own hash index and skips anything it
    already agrees with, so a device that has never reported a book still learns
    that book's status.
    """
    if not user_preference_enabled("KOREADER_STATUS_SYNC_ENABLED", "true", _database_service):
        return jsonify({"enabled": False, "books": []}), 200

    if not _database_service:
        return jsonify({"error": "Database service unavailable"}), 503

    limit = _KOREADER_STATUS_MERGE_LIMIT
    limit_raw = request.args.get("limit")
    if limit_raw:
        try:
            limit = max(min(int(limit_raw), _KOREADER_STATUS_MERGE_LIMIT), 1)
        except (TypeError, ValueError):
            return jsonify({"error": "Invalid 'limit' value"}), 400

    try:
        user_id = getattr(g, "kosync_user_id", None)
        winners = _database_service.resolve_koreader_book_status(user_id=user_id, limit=limit)
    except Exception as e:
        logger.error("KOReader merged status fetch failed: %s", e, exc_info=True)
        return jsonify({"error": "Failed to fetch merged status"}), 500

    return jsonify({"enabled": True, "books": winners}), 200


@kosync_sync_bp.route('/device-sync/collections', methods=['GET'])
@kosync_sync_bp.route('/koreader/device-sync/collections', methods=['GET'])
@kosync_auth_required
def koreader_device_collections():
    """Return the reader's collections keyed by book id, content hash and Calibre uuid.

    Lets the device place books it already holds (outside the Managed Folder)
    into collections. 503 when the mapping is unavailable so the device keeps
    its current collections.
    """
    if not _database_service:
        return jsonify({"error": "Database service unavailable"}), 503
    try:
        user_id = getattr(g, "kosync_user_id", None)
        credentials = _booklore_credentials_for_manifest(user_id)
        if credentials and credentials.get(_CREDENTIALS_LOOKUP_FAILED_KEY):
            # Unknown settings are not "off": an off answer clears the device's collections.
            return jsonify({"error": "Collections unavailable"}), 503
        source = _device_collection_source(credentials)
        if source == "off":
            return jsonify({"source": "off", "by_abs_id": {}, "by_hash": {}, "by_uuid": {}}), 200
        books = _database_service.get_books_by_status("active", user_id=user_id) if user_id else _database_service.get_books_by_status("active")
        manifest = {"books": [{"abs_id": str(b.abs_id)} for b in books]}
        calibre_ids: dict[str, str] = {}
        if source == "calibre":
            applied = _apply_calibre_column_collections(manifest, user_id, calibre_ids_out=calibre_ids)
        else:
            applied = _apply_user_collection_source(manifest, user_id)
        if not applied:
            return jsonify({"error": "Collections unavailable"}), 503
        shelved = {
            item["abs_id"]: list(item["shelves"]) for item in manifest["books"] if item.get("shelves")
        }
        by_hash: dict[str, list[str]] = {}
        for abs_id, hashes in _database_service.get_linked_hashes_for_books(list(shelved)).items():
            for md5 in hashes:
                merged = by_hash.setdefault(md5, [])
                merged.extend(name for name in shelved[abs_id] if name not in merged)
        by_uuid: dict[str, list[str]] = {}
        if source == "calibre":
            try:
                library_dirs = _container.ebook_parser().search_dirs() if _container is not None else ()
            except Exception as e:
                logger.warning("Collections Calibre library folders unavailable (user_id=%s): %s",
                               user_id, e, exc_info=True)
                library_dirs = ()
            uuids = calibre_book_uuids(library_dirs)
            if uuids is None:
                # An empty uuid map would drop every book the device only knows by uuid.
                return jsonify({"error": "Collections unavailable"}), 503
            for abs_id, shelves in shelved.items():
                uuid = uuids.get(calibre_ids.get(abs_id, ""))
                if uuid:
                    merged = by_uuid.setdefault(uuid, [])
                    merged.extend(name for name in shelves if name not in merged)
        logger.info("KOReader collections: source=%s books=%d hashes=%d uuids=%d (user_id=%s)",
                    source, len(shelved), len(by_hash), len(by_uuid), user_id)
        return jsonify({"source": source, "by_abs_id": shelved, "by_hash": by_hash, "by_uuid": by_uuid}), 200
    except Exception as e:
        logger.error("KOReader collections fetch failed: %s", e, exc_info=True)
        return jsonify({"error": "Failed to fetch collections"}), 500


def _link_device_hash_pair(content_hash, filename_hash, user_id) -> str:
    """Link a reader's own copy's content hash to the book its filename hash names.

    In filename mode KOSync identifies a copy by its filename hash, but KOReader's
    statistics, statuses and highlights use its content hash, and a copy added
    outside Bridge Sync has bytes the bridge never served. Returns the counter
    this pair falls under: linked, unchanged, unresolved, conflicts or invalid.
    """
    if not (isinstance(content_hash, str) and isinstance(filename_hash, str)
            and _is_valid_hex_hash(content_hash) and _is_valid_hex_hash(filename_hash)):
        return "invalid"
    content_hash, filename_hash = content_hash.lower(), filename_hash.lower()

    doc = _database_service.get_kosync_document(filename_hash)
    book = None
    if doc and doc.linked_abs_id:
        book = _database_service.get_book(doc.linked_abs_id)
    if not book:
        book = _database_service.get_book_by_kosync_id(filename_hash)
    if not book:
        book = _resolve_book_by_sibling_hash(filename_hash, doc, user_id=user_id, filename_variants=True)
    if not book or not _kosync_user_may_access_book(book):
        return "unresolved"

    current = _database_service.get_kosync_document(content_hash)
    if current and current.linked_abs_id == book.abs_id:
        return "unchanged"
    if content_hash != book.kosync_doc_id and _bookorbit_mapping_needs_proof(book, user_id):
        return "unresolved"
    owner = _database_service.get_book_by_kosync_id(content_hash)
    foreign_user = current is not None and current.user_id not in (None, user_id)
    # The same bytes already belong to another book, or are another user's
    # unlinked document; relinking would move them on every sync. The adopt
    # write repeats the book checks atomically and never relinks a linked row.
    if (current and current.linked_abs_id) or (owner and owner.abs_id != book.abs_id) or foreign_user \
            or not _database_service.adopt_kosync_document_if_unowned(
                content_hash, book.abs_id, owner_user_id=user_id):
        # A device reports the same pair on every stats sync, so warn only the
        # first time this process sees the conflict.
        log = logger.debug if (content_hash, book.abs_id) in _reported_hash_conflicts else logger.warning
        _reported_hash_conflicts.add((content_hash, book.abs_id))
        log(
            "⚠️ Device copy: content hash %s belongs to another book or user, not linking it to '%s'",
            content_hash, book.abs_id,
        )
        return "conflicts"

    logger.info(f"🔗 Device copy: linked content hash {content_hash} to '{book.abs_title}'")
    return "linked"


@kosync_sync_bp.route('/device-sync/hashes', methods=['POST'])
@kosync_sync_bp.route('/koreader/device-sync/hashes', methods=['POST'])
@kosync_auth_required
def koreader_link_device_hashes():
    """Link the content hashes of a reader's own copies to their books."""
    data = request.json
    if not data or not isinstance(data, dict):
        return jsonify({"error": "Expected JSON object"}), 400
    pairs = data.get("pairs")
    if not isinstance(pairs, list):
        return jsonify({"error": "Expected 'pairs' array"}), 400
    if len(pairs) > _DEVICE_HASH_PAIRS_MAX:
        return jsonify({"error": f"Too many pairs (max {_DEVICE_HASH_PAIRS_MAX})"}), 413
    if not _database_service:
        return jsonify({"error": "Database service unavailable"}), 503

    user_id = getattr(g, "kosync_user_id", None)
    counts = {"linked": 0, "unchanged": 0, "unresolved": 0, "conflicts": 0, "invalid": 0}
    for pair in pairs:
        if not isinstance(pair, dict):
            counts["invalid"] += 1
            continue
        try:
            outcome = _link_device_hash_pair(pair.get("content_hash"), pair.get("filename_hash"), user_id)
        except Exception as e:
            logger.warning("Device copy: linking a hash pair failed: %s", e, exc_info=True)
            outcome = "unresolved"
        counts[outcome] += 1
    return jsonify(counts), 200


def _annotation_sync_enabled() -> bool:
    return user_preference_enabled("KOREADER_ANNOTATION_SYNC", "true", _database_service)


@kosync_sync_bp.route('/device-sync/annotations/exchange', methods=['POST'])
@kosync_sync_bp.route('/koreader/device-sync/annotations/exchange', methods=['POST'])
@kosync_auth_required
def koreader_exchange_annotations():
    """Two-way highlight/annotation exchange for one device.

    Body mirrors the exchange convention the BookOrbit koplugin established:
    ``{device, device_id, books: [{hash, keys: [{k, dt}], keysComplete,
    changes: [...]}]}``. The response returns this device's pending delta per
    book: ``{books: [{hash, toApply: {add, edit, delete}, more}]}``. ``more``
    tells paged clients to acknowledge this batch and immediately pull the
    remainder. The device reports applied changes via the exchange-ack endpoint.
    """
    if not _annotation_sync_enabled():
        return jsonify({"enabled": False, "books": []}), 200

    data = request.json
    if not data or not isinstance(data, dict):
        return jsonify({"error": "Expected JSON object"}), 400
    books = data.get("books")
    if not isinstance(books, list) or not books:
        return jsonify({"error": "Expected non-empty 'books' array"}), 400
    if len(books) > 20:
        return jsonify({"error": "Too many books per exchange (max 20)"}), 400

    device = str(data.get("device") or "").strip()
    device_id = str(data.get("device_id") or "").strip()
    device_key = (device_id or device).strip()
    if not device_key:
        return jsonify({"error": "Missing device identity"}), 400
    if device_key.startswith("@"):
        # The annotation hub keys spokes as "@name"; a device must not borrow their acks.
        return jsonify({"error": "Invalid device identity"}), 400

    if not _database_service:
        return jsonify({"error": "Database service unavailable"}), 503

    points_enabled = _native_bookmark_sync_enabled(g.kosync_user_id)
    capabilities = data.get("capabilities")
    points = points_enabled and isinstance(capabilities, list) and "points" in capabilities
    try:
        result = _database_service.exchange_koreader_annotations(
            user_id=g.kosync_user_id,
            device_key=device_key,
            books=books,
            points=points,
        )
    except Exception as e:
        logger.error("KOReader annotation exchange failed for device '%s': %s", device_key, e, exc_info=True)
        return jsonify({"error": "Annotation exchange failed"}), 500

    result["enabled"] = True
    # Tells an updated plugin whether to include page bookmarks (dog-ears) from its next exchange on.
    result["points"] = points_enabled
    return jsonify(result), 200


def _native_bookmark_sync_enabled(user_id) -> bool:
    """Whether this reader syncs KOReader page bookmarks (dog-ears) through the bridge."""
    try:
        credentials = _database_service.get_user_credentials(user_id)
    except Exception as e:
        logger.warning("KOReader bookmark sync setting lookup failed (user_id=%s): %s", user_id, e, exc_info=True)
        return False
    credentials = dict(credentials or {})
    credentials[_ALLOW_GLOBAL_FALLBACK_KEY] = _manifest_fallback_allowed(user_id)
    value = resolve_setting(credentials, "KOREADER_NATIVE_BOOKMARK_SYNC", "false")
    return str(value or "").strip().lower() in {"true", "1", "yes", "on"}


@kosync_sync_bp.route('/device-sync/annotations/exchange-ack', methods=['POST'])
@kosync_sync_bp.route('/koreader/device-sync/annotations/exchange-ack', methods=['POST'])
@kosync_auth_required
def koreader_exchange_annotations_ack():
    """Record which exchanged annotations the device actually applied/deleted."""
    if not _annotation_sync_enabled():
        return jsonify({"enabled": False, "acked": 0}), 200

    data = request.json
    if not data or not isinstance(data, dict):
        return jsonify({"error": "Expected JSON object"}), 400
    books = data.get("books")
    if not isinstance(books, list):
        return jsonify({"error": "Expected 'books' array"}), 400

    device = str(data.get("device") or "").strip()
    device_id = str(data.get("device_id") or "").strip()
    device_key = (device_id or device).strip()
    if not device_key:
        return jsonify({"error": "Missing device identity"}), 400
    if device_key.startswith("@"):
        # The annotation hub keys spokes as "@name"; a device must not borrow their acks.
        return jsonify({"error": "Invalid device identity"}), 400

    if not _database_service:
        return jsonify({"error": "Database service unavailable"}), 503

    try:
        result = _database_service.ack_koreader_annotations(
            user_id=g.kosync_user_id,
            device_key=device_key,
            books=books,
        )
    except Exception as e:
        logger.error("KOReader annotation ack failed for device '%s': %s", device_key, e, exc_info=True)
        return jsonify({"error": "Annotation ack failed"}), 500

    result["enabled"] = True
    return jsonify(result), 200


@kosync_sync_bp.route('/device-sync/sessions', methods=['POST'])
@kosync_sync_bp.route('/koreader/device-sync/sessions', methods=['POST'])
@kosync_auth_required
def kosync_upload_sessions():
    """Receive reading sessions from BridgeSync plugin and persist locally + forward to Grimmory."""
    data = request.json
    if not data or not isinstance(data, list):
        return jsonify({"error": "Expected JSON array"}), 400

    accepted = 0
    rejected = 0
    results = []

    def record_result(index: int, session: dict, was_accepted: bool,
                      reason: str = None) -> None:
        """Record one ordered acknowledgement for the plugin's local queue."""
        result = {"index": index, "accepted": was_accepted}
        session_id = session.get('session_id') if isinstance(session, dict) else None
        if session_id:
            result["session_id"] = session_id
        if reason:
            result["reason"] = reason
        results.append(result)

    for index, session in enumerate(data, start=1):
        if not isinstance(session, dict):
            logger.warning("Session upload: invalid session at index %d", index)
            rejected += 1
            record_result(index, {}, False, "invalid_session")
            continue

        abs_id = session.get('abs_id')
        doc_hash = session.get('document_hash')
        book = None
        kosync_doc = None

        if abs_id and _database_service:
            book = _database_service.get_book(abs_id)

        if _database_service and doc_hash:
            kosync_doc = _database_service.get_kosync_document(doc_hash)

        # Fallback: resolve through the same linked/sibling KOSync document data
        # used by the ordinary progress path. Plugin sessions may carry only a
        # document hash when the device manifest has no abs_id.
        if not book and _database_service and doc_hash:
            book = _database_service.get_book_by_kosync_id(doc_hash)
            if not book and kosync_doc and kosync_doc.linked_abs_id:
                book = _database_service.get_book(kosync_doc.linked_abs_id)
            if not book:
                book = _resolve_book_by_sibling_hash(doc_hash, kosync_doc)
            if book:
                abs_id = book.abs_id

        # A device keeps the abs_id its manifest gave it, so a match removed since
        # then would otherwise cost the reader this time read.
        if not book and abs_id and _database_service and _database_service.has_reading_history(abs_id):
            logger.info("Session upload: keeping session for '%s': its match was removed, "
                        "but this reader's history for it remains", abs_id)
        elif not book:
            logger.warning(f"Session upload: book not found for abs_id='{abs_id}' hash='{doc_hash}'")
            rejected += 1
            record_result(index, session, False, "book_not_found")
            continue

        session_type = session.get('session_type', 'EBOOK')
        start_time = session.get('start_time', 0)
        end_time = session.get('end_time', 0)
        duration_seconds = session.get('duration_seconds', 0)
        start_progress = session.get('start_progress')
        end_progress = session.get('end_progress')

        # Plugin sends progress as 0-100, DB stores as 0-1
        if start_progress is not None:
            start_progress = float(start_progress) / 100.0
        if end_progress is not None:
            end_progress = float(end_progress) / 100.0

        # A plugin keeps its local queue until SQLite acknowledges the remote
        # upload. If that acknowledgement fails, the same payload is retried.
        # Treat an identical, already-recorded plugin session as accepted so the
        # retry is idempotent and does not inflate reading statistics.
        already_recorded = False
        if _database_service:
            try:
                already_recorded = _database_service.has_matching_reading_session(
                    abs_id=abs_id,
                    session_type=session_type,
                    start_time=float(start_time),
                    end_time=float(end_time),
                    duration_seconds=int(duration_seconds),
                    start_progress=start_progress,
                    end_progress=end_progress,
                    leader_client="BridgeSync_Plugin",
                ) is True
            except Exception as e:
                logger.warning(
                    "Session upload: duplicate check failed for '%s': %s",
                    abs_id,
                    e,
                    exc_info=True,
                )
        if already_recorded:
            logger.info("Session upload: accepted duplicate retry for '%s'", abs_id)
            accepted += 1
            record_result(index, session, True)
            continue

        try:
            _database_service.record_reading_session(
                abs_id=abs_id,
                session_type=session_type,
                start_time=float(start_time),
                end_time=float(end_time),
                duration_seconds=int(duration_seconds),
                start_progress=start_progress,
                end_progress=end_progress,
                leader_client="BridgeSync_Plugin",
            )
            accepted += 1
        except Exception as e:
            logger.warning(f"Session upload: failed to record session for '{abs_id}': {e}", exc_info=True)
            rejected += 1
            record_result(index, session, False, "record_failed")
            continue

        record_result(index, session, True)

        if _database_service:
            try:
                deleted = _database_service.delete_recent_estimated_kosync_session(
                    abs_id=abs_id,
                    start_time=float(start_time),
                    end_time=float(end_time),
                    start_progress=start_progress,
                    end_progress=end_progress,
                )
                if deleted:
                    logger.info("Session upload: replaced overlapping estimated KoSync session for '%s'", abs_id)
            except Exception as e:
                logger.warning(f"Session upload: failed to dedupe estimated KoSync session for '{abs_id}': {e}", exc_info=True)

        if kosync_doc and (kosync_doc.device_id or kosync_doc.device):
            seen_time = None
            try:
                seen_time = datetime.utcfromtimestamp(float(end_time)) if end_time is not None else None
            except (TypeError, ValueError, OSError):
                seen_time = None

            if _is_internal_kosync_device(kosync_doc.device, kosync_doc.device_id):
                logger.info(
                    "Session upload: skipping plugin classification for internal device '%s' (%s)",
                    kosync_doc.device or "unknown",
                    kosync_doc.device_id or "no-device-id",
                )
            else:
                try:
                    _upsert_kosync_device_session_entry(
                        device=kosync_doc.device,
                        device_id=kosync_doc.device_id,
                        mode="plugin",
                        source="plugin_session_auto",
                        last_document_hash=doc_hash,
                        seen_time=seen_time,
                    )
                    discarded = _discard_open_kosync_session(doc_hash, kosync_doc.device, kosync_doc.device_id)
                    logger.info(
                        "Session upload: classified device '%s' (%s) as plugin-backed%s",
                        kosync_doc.device or "unknown",
                        kosync_doc.device_id or "no-device-id",
                        " and dropped open estimated session" if discarded else "",
                    )
                except Exception as e:
                    logger.warning(f"Session upload: failed to classify plugin-backed device for '{abs_id}': {e}", exc_info=True)

        # Fallback: discard any remaining open estimated sessions for this book by abs_id.
        # Handles the case where kosync_doc had no device info and the key-based discard above was
        # skipped entirely — e.g. when the plugin's document_hash maps to a stub KosyncDocument
        # with no device fields (common when the plugin file hash differs from the KOSync PUT hash).
        # Also classify those devices as plugin-backed so future PUT requests don't re-open sessions.
        fallback_discarded = _discard_open_kosync_sessions_for_book(abs_id)
        if fallback_discarded:
            logger.info(
                "Session upload: fallback-discarded %d open estimated session(s) for book '%s'",
                len(fallback_discarded),
                abs_id,
            )
            fallback_seen_time = None
            try:
                fallback_seen_time = datetime.utcfromtimestamp(float(end_time)) if end_time is not None else None
            except (TypeError, ValueError, OSError):
                pass
            for est_session in fallback_discarded:
                est_device = est_session.get("device")
                est_device_id = est_session.get("device_id")
                if (est_device or est_device_id) and not _is_internal_kosync_device(est_device, est_device_id):
                    try:
                        _upsert_kosync_device_session_entry(
                            device=est_device,
                            device_id=est_device_id,
                            mode="plugin",
                            source="plugin_session_auto",
                            last_document_hash=doc_hash,
                            seen_time=fallback_seen_time,
                        )
                        logger.info(
                            "Session upload: classified device '%s' (%s) as plugin-backed via open session fallback",
                            est_device or "unknown",
                            est_device_id or "no-device-id",
                        )
                    except Exception as e:
                        logger.warning(
                            "Session upload: failed to classify device from open session for '%s': %s",
                            abs_id, e, exc_info=True,
                        )

        # Forward to Grimmory if configured
        if (
            book
            and env_truthy("GRIMMORY_READING_SESSIONS", "true")
            and _manager
            and hasattr(_manager, 'booklore_client')
            and _manager.booklore_client
            and _manager.booklore_client.is_configured()
        ):
            try:
                grimmory_id = _manager._resolve_grimmory_ebook_id(book)
                if grimmory_id:
                    _manager.booklore_client.create_reading_session(
                        book_id=int(grimmory_id),
                        start_time=float(start_time),
                        end_time=float(end_time),
                        start_progress=start_progress,
                        end_progress=end_progress,
                        book_type=session_type,
                    )
                    logger.debug(f"Forwarded session to Grimmory for '{book.abs_title}' (id={grimmory_id})")
            except Exception as e:
                logger.warning(f"Session upload: Grimmory forwarding failed for '{abs_id}': {e}", exc_info=True)

    logger.info(f"Session upload: accepted={accepted}, rejected={rejected}")
    return jsonify({"accepted": accepted, "rejected": rejected, "results": results}), 200


@kosync_sync_bp.route('/device-sync/logs', methods=['POST'])
@kosync_sync_bp.route('/koreader/device-sync/logs', methods=['POST'])
@kosync_auth_required
def kosync_upload_device_logs():
    """Relay a bounded BridgeSync log tail into the bridge's Docker logs."""
    if request.content_length and request.content_length > _BRIDGESYNC_LOG_MAX_PAYLOAD_BYTES:
        return jsonify({"error": "Log payload is too large"}), 413

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Expected JSON object"}), 400

    raw_lines = data.get("lines", [])
    if not isinstance(raw_lines, list):
        return jsonify({"error": "lines must be an array"}), 400

    def clean_field(value, limit: int) -> str:
        text = str(value or "").replace("\r", " ").replace("\n", " ")
        return " ".join(text.split())[:limit]

    operation = clean_field(data.get("operation"), 64) or "unknown"
    status = clean_field(data.get("status"), 16).lower()
    if status not in {"success", "partial", "failure"}:
        status = "unknown"
    device = clean_field(data.get("device"), 128) or "KOReader"
    device_id = clean_field(data.get("device_id"), 128) or "unknown"
    plugin_version = clean_field(data.get("plugin_version"), 32) or "unknown"
    user_id = getattr(g, "kosync_user_id", None)

    accepted_lines = []
    for raw_line in raw_lines[:_BRIDGESYNC_LOG_MAX_LINES]:
        if not isinstance(raw_line, (str, int, float, bool)):
            continue
        line = clean_field(raw_line, _BRIDGESYNC_LOG_MAX_LINE_CHARS)
        if line:
            accepted_lines.append(line)

    report_logger = (
        logger.error if status == "failure"
        else logger.warning if status == "partial"
        else logger.info
    )
    report_logger(
        "BridgeSync device report: user_id=%s device=%s device_id=%s plugin=%s "
        "operation=%s status=%s lines=%d",
        user_id,
        device,
        device_id,
        plugin_version,
        operation,
        status,
        len(accepted_lines),
    )

    prefix = f"BridgeSync device log [{device}/{device_id}] [{operation}]"
    for line in accepted_lines:
        lowered = line.lower()
        if "[error]" in lowered or "[err]" in lowered:
            logger.error("%s %s", prefix, line)
        elif "[warn]" in lowered or "[warning]" in lowered:
            logger.warning("%s %s", prefix, line)
        else:
            logger.info("%s %s", prefix, line)

    return jsonify({"accepted": len(accepted_lines)}), 200


# ── Plugin self-update helpers ──

def _parse_meta_lua_version(meta_path: Path) -> Optional[str]:
    """Extract the version string from a Lua table file of the form: version = "x.y.z"."""
    try:
        content = meta_path.read_text(encoding="utf-8")
        m = re.search(r'version\s*=\s*"([^"]+)"', content)
        if m:
            return m.group(1)
    except OSError:
        pass
    return None


def _get_plugin_dir_max_mtime(plugin_dir: Path) -> float:
    """Return the latest mtime across all files in plugin_dir (recursive)."""
    max_mtime = 0.0
    for path in plugin_dir.rglob("*"):
        if path.is_file():
            mtime = path.stat().st_mtime
            if mtime > max_mtime:
                max_mtime = mtime
    return max_mtime


def _build_plugin_zip(plugin_dir: Path) -> bytes:
    """Build an in-memory zip of plugin_dir with bridgesync.koplugin/ as the top-level folder."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for path in sorted(plugin_dir.rglob("*")):
            if not path.is_file():
                continue
            parts = path.parts
            if "__pycache__" in parts or ".git" in parts:
                continue
            if path.name.endswith(".pyc"):
                continue
            arcname = "bridgesync.koplugin/" + str(path.relative_to(plugin_dir))
            zf.write(str(path), arcname)
    return buf.getvalue()


@kosync_sync_bp.route('/device-sync/plugin/version', methods=['GET'])
@kosync_sync_bp.route('/koreader/device-sync/plugin/version', methods=['GET'])
@kosync_auth_required
def koreader_plugin_version():
    """Return the current BridgeSync plugin version from _meta.lua."""
    logger.debug("Plugin directory path: %s (exists: %s)", _PLUGIN_DIR, _PLUGIN_DIR.is_dir())
    if not _PLUGIN_DIR.is_dir():
        return jsonify({"error": "Plugin directory not found"}), 404

    version = _parse_meta_lua_version(_PLUGIN_DIR / "_meta.lua")
    if not version:
        return jsonify({"error": "Could not determine plugin version"}), 404

    return jsonify({"version": version, "name": "bridgesync"}), 200


@kosync_sync_bp.route('/device-sync/plugin/download', methods=['GET'])
@kosync_sync_bp.route('/koreader/device-sync/plugin/download', methods=['GET'])
@kosync_auth_required
def koreader_plugin_download():
    """Serve the BridgeSync plugin as a zip archive; cached until any file's mtime changes."""
    global _plugin_zip_cache

    if not _PLUGIN_DIR.is_dir():
        return jsonify({"error": "Plugin directory not found"}), 404

    version = _parse_meta_lua_version(_PLUGIN_DIR / "_meta.lua")
    if not version:
        return jsonify({"error": "Could not determine plugin version"}), 404

    current_mtime = _get_plugin_dir_max_mtime(_PLUGIN_DIR)

    with _plugin_zip_cache_lock:
        if _plugin_zip_cache is None or _plugin_zip_cache[1] < current_mtime:
            logger.info("Plugin zip cache miss — rebuilding bridgesync plugin archive")
            zip_bytes = _build_plugin_zip(_PLUGIN_DIR)
            _plugin_zip_cache = (zip_bytes, current_mtime)
        zip_bytes = _plugin_zip_cache[0]

    filename = f"bridgesync-{version}.zip"
    response = send_file(
        io.BytesIO(zip_bytes),
        mimetype="application/zip",
        as_attachment=True,
        download_name=filename,
    )
    response.headers["X-Content-SHA256"] = hashlib.sha256(zip_bytes).hexdigest()
    return response


@kosync_admin_bp.route('/api/kosync-plugin/version', methods=['GET'])
def admin_plugin_version():
    """Return the BridgeSync plugin version for the settings-page download card."""
    if not _PLUGIN_DIR.is_dir():
        return jsonify({"error": "Plugin directory not found"}), 404

    version = _parse_meta_lua_version(_PLUGIN_DIR / "_meta.lua")
    if not version:
        return jsonify({"error": "Could not determine plugin version"}), 404

    return jsonify({"version": version, "name": "bridgesync"}), 200


@kosync_admin_bp.route('/api/kosync-plugin/download', methods=['GET'])
def admin_plugin_download():
    """Serve the BridgeSync plugin zip to the browser (settings-page download).

    Unlike the device self-update route on kosync_sync_bp, this is a same-origin
    dashboard route with no KOSync device auth, so the settings page can link to
    it directly. Shares the plugin zip cache with the device-facing endpoint.
    """
    global _plugin_zip_cache

    if not _PLUGIN_DIR.is_dir():
        return jsonify({"error": "Plugin directory not found"}), 404

    version = _parse_meta_lua_version(_PLUGIN_DIR / "_meta.lua")
    if not version:
        return jsonify({"error": "Could not determine plugin version"}), 404

    current_mtime = _get_plugin_dir_max_mtime(_PLUGIN_DIR)

    with _plugin_zip_cache_lock:
        if _plugin_zip_cache is None or _plugin_zip_cache[1] < current_mtime:
            logger.info("Plugin zip cache miss — rebuilding bridgesync plugin archive")
            zip_bytes = _build_plugin_zip(_PLUGIN_DIR)
            _plugin_zip_cache = (zip_bytes, current_mtime)
        zip_bytes = _plugin_zip_cache[0]

    response = send_file(
        io.BytesIO(zip_bytes),
        mimetype="application/zip",
        as_attachment=True,
        download_name=f"bridgesync-{version}.zip",
    )
    response.headers["X-Content-SHA256"] = hashlib.sha256(zip_bytes).hexdigest()
    return response


# ---------------- Helper Functions ----------------

def _cache_kosync_metadata(document_hash, filename, source, mtime=None, booklore_id=None,
                           cached_doc=None, hash_method=None):
    """Cache hash metadata (never touching progress/link columns) tagged with its hash method.

    A stale ``cached_doc`` under a different hash (the file's content changed) loses
    its lookup metadata only when it was cached with the same method; a row of the
    other method belongs to devices still hashing that way.
    """
    if not document_hash:
        return None
    method = hash_method or _container.ebook_parser().hash_method
    saved = _database_service.upsert_kosync_hash_metadata(
        document_hash, filename, source, mtime=mtime, booklore_id=booklore_id, hash_method=method,
    )
    if cached_doc and cached_doc.document_hash != document_hash:
        _database_service.clear_kosync_hash_metadata(
            cached_doc.document_hash, filename=filename, booklore_id=booklore_id, hash_method=method,
        )
    return saved


def _ebook_search_dirs() -> list:
    """Directories to scan for ebook files: BOOKS_DIR plus EXTRA_EBOOK_DIRS libraries."""
    dirs = []
    if _ebook_dir:
        dirs.append(_ebook_dir)
    try:
        dirs.extend(_container.ebook_parser().extra_book_dirs)
    except Exception as e:
        logger.debug(f"KOSync: could not read extra ebook dirs: {e}")
    return dirs


def _scan_directory_for_hash(scan_dir, doc_hash: str) -> Optional[str]:
    """Hash-scan one directory's *.epub files for doc_hash. Returns filename or None."""
    if not scan_dir or not scan_dir.exists():
        return None
    try:
        parser = _container.ebook_parser()
        method = parser.hash_method
    except Exception as e:
        logger.warning(f"KOSync: ebook parser unavailable, skipping scan of {scan_dir}: {e}", exc_info=True)
        return None
    logger.info(f"🔎 Starting filesystem search in {scan_dir} for hash {doc_hash}...")

    # A row already holding doc_hash is valid under either method (devices may mix),
    # so trust its cached filename while the file is unchanged.
    known = _database_service.get_kosync_document(doc_hash)
    if known and known.filename and known.mtime is not None:
        for epub_path in scan_dir.rglob("*.epub"):
            if (epub_path.name == known.filename and is_regular_file(epub_path)
                    and epub_path.stat().st_mtime == known.mtime):
                logger.info(f"📚 Matched EPUB via DB hash lookup: {epub_path.name}")
                return epub_path.name

    count = 0
    for epub_path in scan_dir.rglob("*.epub"):
        if not is_regular_file(epub_path):
            continue
        count += 1
        if count % 100 == 0:
            logger.debug(f"Checked {count} local EPUBs...")

        try:
            current_mtime = epub_path.stat().st_mtime
            cached_doc = None
            if method != "filename":
                # Content hashing is the expensive path: reuse this method's cached hash.
                cached_doc = _database_service.get_kosync_doc_by_filename(epub_path.name, hash_method=method)
                if cached_doc and cached_doc.mtime == current_mtime:
                    if cached_doc.document_hash == doc_hash:
                        logger.info(f"📚 Matched EPUB via DB filename lookup: {epub_path.name}")
                        return epub_path.name
                    continue
            computed_hash = parser.get_kosync_id(epub_path)
            if method != "filename" or computed_hash == doc_hash:
                _cache_kosync_metadata(
                    computed_hash,
                    epub_path.name,
                    'filesystem',
                    mtime=current_mtime,
                    cached_doc=cached_doc,
                    hash_method=method,
                )
            if computed_hash == doc_hash:
                logger.info(f"📚 Matched EPUB via filesystem: {epub_path.name}")
                return epub_path.name
        except Exception as e:
            logger.debug(f"Error checking file {epub_path.name}: {e}")
    logger.info(f"🔍 Filesystem search in {scan_dir} finished. Checked {count} files. No match found")
    return None


def _bookorbit_discovery_limit() -> int:
    """How many BookOrbit books a single hash discovery may download."""
    try:
        return max(0, int(float(os.environ.get("KOSYNC_BOOKORBIT_DISCOVERY_LIMIT", "40"))))
    except (TypeError, ValueError):
        return 40


_BOOKORBIT_DETAIL_CHECK_CAP = 200


class _BookOrbitBudgetExhausted(RuntimeError):
    """This discovery may not download another BookOrbit file."""


def _bookorbit_missing_hash_verifier(client, parser, doc_hash: str, budget: _BookOrbitDownloadBudget):
    """Verify exact unhashed files once per discovery and file revision."""
    verified = {}

    def verify(candidate: dict) -> bool:
        version = candidate.get("contentVersion")
        key = (str(candidate["id"]), str(candidate["fileId"]), candidate["filename"], version)
        if key in verified:
            return verified[key]
        if budget.remaining <= 0:
            raise _BookOrbitBudgetExhausted("BookOrbit content hash verification download budget exhausted")
        budget.remaining -= 1
        content = client.download_book(
            candidate["id"], ebook_filename=candidate["filename"],
            ebook_file_id=candidate["fileId"],
        )
        if not content:
            raise RuntimeError("BookOrbit exact ebook could not be downloaded for hash verification")
        actual = parser.get_kosync_id_from_bytes(candidate["filename"], content)
        if not actual:
            raise RuntimeError("BookOrbit exact ebook could not be hashed")
        matches = actual.lower() == doc_hash.lower()
        verified[key] = matches
        return matches

    return verify


def _scan_bookorbit_content_hash(client, parser, doc_hash: str, budget: _BookOrbitDownloadBudget, *,
                                 filename: Optional[str] = None, known_match: Optional[dict] = None,
                                 verify_missing_hash=None) -> Optional[dict]:
    """Check a bounded catalog window, then search the matched filename for rivals.

    Phase 1 cannot prove uniqueness across unseen catalog entries; Phase 2b
    supplies that coverage. Never treat a failed detail as an absent hash.
    """
    try:
        manifest_match = _lookup_bookorbit_manifest_hash(client, doc_hash, filename=filename)
        if manifest_match:
            return manifest_match
    except BookOrbitHashUnresolved as exc:
        budget.unresolved = True
        logger.info("BookOrbit: content hash %s evidence incomplete; not linking: %s", doc_hash, exc)
        return None
    if client.is_ebook_hash_ambiguous(doc_hash) is True:
        budget.unresolved = True
        return None
    cached = client.find_ebook_by_hash(doc_hash)

    def candidate_ids():
        if known_match:
            yield known_match["id"]
        user_id = get_current_user_id()
        for book in _database_service.get_books_by_status("active", user_id=user_id) or []:
            if str(getattr(book, "ebook_source", "") or "").lower() != "bookorbit":
                continue
            bid = getattr(book, "ebook_source_id", None)
            if user_id is not None:
                link = _database_service.get_user_bookorbit_link(user_id, book.abs_id)
                if link and link.get("ebook_id"):
                    bid = link["ebook_id"]
                elif _database_service.has_user_bookorbit_link(book.abs_id):
                    continue
            if bid:
                yield bid
        if isinstance(cached, dict):
            yield cached["id"]
        catalog = client.get_all_books() or []
        if getattr(client, "_last_refresh_failed", False) is True:
            raise RuntimeError("BookOrbit catalog listing incomplete")
        for info in catalog:
            if info.get("id") and "ebook" in info.get("kinds", [info.get("kind")]):
                yield info["id"]

    seen = set()
    candidates = []
    verify = verify_missing_hash or _bookorbit_missing_hash_verifier(client, parser, doc_hash, budget)
    try:
        for bid in candidate_ids():
            bid = str(bid)
            if bid in seen:
                continue
            if len(seen) >= _BOOKORBIT_DETAIL_CHECK_CAP:
                logger.info("BookOrbit: content hash %s catalog detail cap reached; unseen books not checked", doc_hash)
                break
            seen.add(bid)
            detail = client.get_book_detail(int(bid) if bid.isdigit() else bid, strict=True)
            if detail is None:
                continue
            if (not isinstance(detail, dict) or not isinstance(detail.get("files"), list)
                    or (detail.get("id") is not None and str(detail["id"]) != bid)):
                raise BookOrbitHashUnresolved("catalog candidate detail incomplete")
            for f in client.ebook_hash_files(detail):
                if f["fileHash"] == doc_hash.lower() or f["fileHash"] is None:
                    candidates.append({"id": int(bid) if bid.isdigit() else bid, **f})

        if client.is_ebook_hash_ambiguous(doc_hash) is True:
            budget.unresolved = True
            return None
        matches = []
        for index, candidate in enumerate(candidates):
            if candidate["fileHash"] is not None:
                matches.append(candidate)
                continue
            try:
                confirmed = client.confirm_ebook_hash_match(
                    candidate, doc_hash, verify_missing_hash=verify,
                )
            except _BookOrbitBudgetExhausted:
                if not matches:
                    raise
                unchecked = sum(1 for c in candidates[index:] if c["fileHash"] is None)
                logger.info("BookOrbit: content hash %s matched before the download budget ran out; "
                            "%d unhashed candidates not checked", doc_hash, unchecked)
                matches.extend(c for c in candidates[index:] if c["fileHash"] is not None)
                break
            if confirmed:
                matches.append(confirmed)
        if len({str(f["id"]) for f in matches}) > 1:
            logger.info("BookOrbit: content hash %s is ambiguous across books; not linking", doc_hash)
            budget.unresolved = True
            return None
        if not matches:
            return None
        selected = min(matches, key=lambda f: f["fileId"])
        match = client.find_book_by_filename(
            filename or selected["filename"], content_hash=doc_hash,
            verify_missing_hash=verify, extra_candidates=tuple(matches),
        )
        if isinstance(match, dict):
            logger.info("KOSync: BookOrbit content hash %s matched book %s file %s",
                        doc_hash, match["id"], match["fileId"])
            return match
        # An exact candidate was found but its final search/confirmation failed.
        budget.unresolved = True
    except Exception as exc:
        if candidates or isinstance(cached, dict):
            budget.unresolved = True
        logger.info("BookOrbit: content hash %s evidence incomplete; not linking: %s",
                    doc_hash, exc, exc_info=True)
    return None


def _scan_bookorbit_for_hash(doc_hash: str, *, return_identity: bool = False,
                             download_budget: Optional[_BookOrbitDownloadBudget] = None) -> Optional[str | dict]:
    """Discover a BookOrbit ebook by hash.

    Content mode uses current file hashes and verifies exact unhashed files.
    With return_identity, content-mode hits retain the confirmed book/file IDs;
    other callers receive a filename. Filename mode retains its prior fallback.
    """
    download_budget = download_budget or _BookOrbitDownloadBudget(_bookorbit_discovery_limit())
    budget = download_budget.remaining
    if budget <= 0:
        return None
    try:
        bookorbit_client = _discovery_client("bookorbit_client")
    except Exception:
        return None
    if not bookorbit_client or not bookorbit_client.is_configured():
        return None

    parser = _container.ebook_parser()
    if parser.hash_method == "content":
        match = _scan_bookorbit_content_hash(bookorbit_client, parser, doc_hash, download_budget)
        return (match if return_identity else match["filename"]) if match else None

    cache_dir = _container.data_dir() / "epub_cache"
    logger.info("🔎 Starting BookOrbit search for hash %s (budget %d)...", doc_hash, budget)
    downloads = 0
    def candidates():
        seen = set()
        for book in _database_service.get_books_by_status("active") or []:
            if str(getattr(book, "ebook_source", "") or "").strip().lower() != "bookorbit":
                continue
            source_id = str(getattr(book, "ebook_source_id", "") or "").strip()
            user_id = get_current_user_id()
            if user_id is not None:
                link = _database_service.get_user_bookorbit_link(user_id, book.abs_id)
                if link and link.get("ebook_id"):
                    source_id = str(link["ebook_id"])
                elif _database_service.has_user_bookorbit_link(book.abs_id):
                    continue
            filename = str(getattr(book, "original_ebook_filename", None)
                           or getattr(book, "ebook_filename", None) or "").strip()
            seen.add(source_id)
            yield source_id, filename
        remaining = budget - downloads
        if remaining <= 0:
            return
        for info in bookorbit_client.get_all_books() or []:
            source_id = str(info.get("id") or "")
            if not source_id or source_id in seen or "ebook" not in info.get("kinds", [info.get("kind")]):
                continue
            if remaining <= 0:
                break
            remaining -= 1  # Bound detail requests even when filenames cannot be resolved.
            seen.add(source_id)
            try:
                ebook = bookorbit_client._enrich_ebook(info["id"], info)
                if ebook:
                    yield source_id, ebook.get("fileName")
            except Exception as exc:
                logger.debug("BookOrbit discovery detail failed for '%s': %s", source_id, exc)

    for source_id, filename in candidates():
        if not source_id or not filename:
            continue

        # Prefer an existing cached copy: free to hash, no download spent.
        cached_path = safe_cache_path(cache_dir, filename)
        if cached_path and cached_path.exists() and cached_path.stat().st_size > 0:
            try:
                if parser.get_kosync_id(cached_path) == doc_hash:
                    logger.info(f"📚 Matched EPUB via BookOrbit cache: {filename}")
                    return filename
            except Exception as e:
                logger.debug(f"BookOrbit cache hash failed for '{filename}': {e}")
            continue

        if downloads >= budget:
            continue
        downloads += 1
        try:
            content = bookorbit_client.download_book(source_id)
            if not content:
                continue
            if parser.get_kosync_id_from_bytes(filename, content) != doc_hash:
                continue
            if cached_path is None:
                logger.warning("KOSync: refused unsafe cache filename '%s'", filename)
                continue
            cache_dir.mkdir(parents=True, exist_ok=True)
            cached_path.write_bytes(content)
            _cache_kosync_metadata(doc_hash, filename, 'bookorbit')
            logger.info(f"📚 Matched EPUB via BookOrbit download: {filename}")
            return filename
        except Exception as e:
            logger.debug(f"BookOrbit discovery failed for '{filename}': {e}")

    logger.info(
        "🔍 BookOrbit search finished (%d downloaded, budget %d). No match found",
        downloads, budget,
    )
    return None


def _find_epub_by_kavita_hash(doc_hash: str) -> Optional[str]:
    """Fetch the Kavita EPUB whose stored KOReader hash matches, after checking its bytes."""
    parser = _container.ebook_parser()
    if parser.hash_method != "content":
        return None
    doc_hash = str(doc_hash or "").lower()
    try:
        kavita = _discovery_client("kavita_client")
        if not kavita or not kavita.is_configured():
            return None
        book = kavita.find_book_by_koreader_hash(doc_hash)
        if not book:
            return None
        filename = book["fileName"]
        content = kavita.download_book(book["id"])
        if not content or parser.get_kosync_id_from_bytes(filename, content) != doc_hash:
            logger.info("KOSync: Kavita file for hash %s (chapter %s) did not match its bytes; not linking",
                        doc_hash, book["id"])
            return None
        cache_dir = _container.data_dir() / "epub_cache"
        cache_path = safe_cache_path(cache_dir, filename)
        owner = _database_service.get_book_by_ebook_filename(filename)
        if ((owner is not None and not (str(owner.ebook_source or "").lower() == "kavita"
                                        and str(owner.ebook_source_id) == str(book["id"])))
                or (cache_path is not None and cache_path.is_file() and cache_path.read_bytes() != content)):
            # The shared cache name belongs to another book or file: never overwrite it,
            # and keep filename linking from attaching this hash to that book.
            filename = f"kavita_{book['id']}.epub"
            cache_path = safe_cache_path(cache_dir, filename)
        if cache_path is None:
            logger.warning("KOSync: refused unsafe cache filename '%s'", filename)
            return None
        cache_dir.mkdir(parents=True, exist_ok=True)
        cache_path.write_bytes(content)
        _cache_kosync_metadata(doc_hash, filename, 'kavita')
        logger.info(f"📚 Matched EPUB via Kavita hash: {filename}")
        return filename
    except Exception as e:
        logger.debug(f"Kavita hash discovery failed for {doc_hash}: {e}", exc_info=True)
        return None


def _try_find_epub_by_hash(doc_hash: str, *,
                           download_budget: Optional[_BookOrbitDownloadBudget] = None) -> Optional[str | dict]:
    """Try to find matching EPUB file for a KOSync document hash."""
    try:
        # Check database for linked document first
        doc = _database_service.get_kosync_document(doc_hash)
        if doc and doc.filename:
            try:
                _container.ebook_parser().resolve_book_path(doc.filename)
                logger.info(f"📚 Matched EPUB via DB: {doc.filename}")
                return doc.filename
            except FileNotFoundError:
                logger.debug(f"🔍 DB suggested '{doc.filename}' but file is missing — Re-scanning")
        
        # Check for a valid linked book with the original filename.
        if doc and doc.linked_abs_id:
             book = _database_service.get_book(doc.linked_abs_id)
             if book and book.original_ebook_filename:
                 try:
                     _container.ebook_parser().resolve_book_path(book.original_ebook_filename)
                     logger.info(f"📚 Matched EPUB via Linked Book Original Filename: {book.original_ebook_filename}")
                     return book.original_ebook_filename
                 except Exception:
                     pass

        # CWA serves re-stamped copies whose hash no library file has; its checksum
        # history names the Calibre book, so take that book's library EPUB.
        matched = _find_epub_by_cwa_checksum(doc_hash)
        if matched:
            return matched

        # Check filesystem — BOOKS_DIR plus any EXTRA_EBOOK_DIRS libraries.
        for scan_dir in _ebook_search_dirs():
            matched = _scan_directory_for_hash(scan_dir, doc_hash)
            if matched:
                return matched

        # Fallback to BookOrbit (API-hosted library with no local files)
        matched = _scan_bookorbit_for_hash(doc_hash, return_identity=True, download_budget=download_budget)
        if matched:
            return matched

        matched = _find_epub_by_kavita_hash(doc_hash)
        if matched:
            return matched

        # Fallback to Grimmory
        booklore_client = _discovery_client("booklore_client")
        if booklore_client.is_configured():
            logger.info("🔎 Starting Grimmory API search...")

            try:
                # Query BookloreBook cache in DB first
                books = _database_service.get_all_booklore_books()
                scan_source = "Grimmory DB cache"
                if not books:
                    books = booklore_client.get_all_books() or []
                    scan_source = "Grimmory in-memory cache"

                logger.info(f"Scanning {len(books)} books from {scan_source}...")

                for book in books:
                    if hasattr(book, 'raw_metadata_dict'):
                        raw_id = book.raw_metadata_dict.get('id')
                        book_id = str(raw_id) if raw_id is not None else None
                        filename = book.filename
                        book_title = getattr(book, 'title', None)

                        # Fallback to parsing raw_metadata if needed
                        if not book_id:
                            import json
                            try:
                                meta = json.loads(book.raw_metadata)
                                raw_id = meta.get('id')
                                book_id = str(raw_id) if raw_id is not None else None
                            except (json.JSONDecodeError, AttributeError) as e:
                                logger.debug(f"Failed to parse raw_metadata JSON: {e}")
                                continue
                    else:
                        raw_id = book.get('id')
                        book_id = str(raw_id) if raw_id is not None else None
                        filename = book.get('fileName')
                        book_title = book.get('title')

                        if book_id and not filename:
                            hydrated = booklore_client._fetch_and_cache_detail(raw_id)
                            if hydrated:
                                book = hydrated
                                filename = hydrated.get('fileName')
                                book_title = hydrated.get('title')

                    if not book_id or not filename:
                        logger.debug("Skipping Grimmory candidate without both id and filename")
                        continue
                    if not hasattr(book, 'raw_metadata_dict'):
                        book = SimpleNamespace(filename=filename, title=book_title)

                    # Check if we have a KosyncDocument for this Grimmory ID
                    cached_doc = _database_service.get_kosync_doc_by_booklore_id(book_id)
                    if cached_doc:
                        if cached_doc.document_hash == doc_hash:
                            logger.info(f"📚 Matched EPUB via Grimmory ID in DB: {book.filename}")
                            return filename

                    try:
                        book_content = booklore_client.download_book(book_id)
                        if book_content:
                            computed_hash = _container.ebook_parser().get_kosync_id_from_bytes(filename, book_content)

                            if computed_hash == doc_hash:
                                safe_title = filename
                                cache_dir = _container.data_dir() / "epub_cache"
                                cache_dir.mkdir(parents=True, exist_ok=True)
                                cache_path = safe_cache_path(cache_dir, safe_title)
                                if cache_path is None:
                                    logger.warning("KOSync: refused unsafe cache filename '%s'", safe_title)
                                    continue
                                with open(cache_path, 'wb') as f:
                                    f.write(book_content)
                                logger.info(f"📥 Persisted Grimmory book to cache: {safe_title}")

                                # Save/Update KosyncDocument in DB
                                _cache_kosync_metadata(
                                    computed_hash,
                                    safe_title,
                                    'booklore',
                                    booklore_id=book_id,
                                    cached_doc=cached_doc,
                                )

                                logger.info(f"📚 Matched EPUB via Grimmory download: {safe_title}")
                                return safe_title
                    except Exception as e:
                        logger.warning(f"⚠️ Failed to check Grimmory book '{book.title}': {e}", exc_info=True)

                logger.info(f"🔍 Grimmory search finished. Checked {len(books)} books. No match found")

            except Exception as e:
                logger.debug(f"Error querying Grimmory for EPUB matching: {e}")

    except Exception as e:
        logger.error(f"❌ Error in EPUB auto-discovery: {e}", exc_info=True)

    logger.info("🔍 Auto-discovery finished. No match found")
    return None


def _resolves_to_file(parser, name: str, path: Path) -> bool:
    """True when the stored name ``name`` resolves to the same file as ``path``."""
    try:
        return os.path.samefile(parser.resolve_book_path(name), path)
    except OSError:
        return False


def _exact_library_name(parser, path: Path, calibre_root: Optional[Path] = None) -> Optional[str]:
    """A stored name that resolves to the very file ``path``, or None.

    The bare filename when no other file shadows it, otherwise the path within a
    library root, which ``resolve_book_path`` looks up at that exact location. The
    Calibre library may be mounted again under a scanned folder, so its own relative
    path is tried as well.
    """
    names = [path.name]
    for root in [*parser.search_dirs(), *([calibre_root] if calibre_root else [])]:
        try:
            names.append(path.relative_to(Path(root).resolve()).as_posix())
        except (OSError, ValueError):
            continue
    return next((name for name in names if _resolves_to_file(parser, name, path)), None)


def _find_epub_by_cwa_checksum(doc_hash: str) -> Optional[str]:
    """Library EPUB name of the Calibre book CWA served with this hash, or None."""
    from src.services.cwa_checksum_resolver import (
        calibre_library_root, find_calibre_book_id, find_calibre_epub_path,
    )

    try:
        calibre_book_id = find_calibre_book_id(doc_hash)
        if not calibre_book_id:
            return None
        path = find_calibre_epub_path(calibre_book_id)
        if path is None:
            return None
        name = _exact_library_name(_container.ebook_parser(), path, calibre_library_root())
    except Exception as e:
        logger.warning(f"⚠️ KOSync: CWA checksum EPUB lookup failed for {doc_hash}: {e}", exc_info=True)
        return None
    if name is None:
        logger.info(
            f"🔍 KOSync: Calibre book {calibre_book_id} EPUB '{path.name}' is not under "
            "BOOKS_DIR or EXTRA_EBOOK_DIRS — cannot use it"
        )
        return None
    logger.info(f"📚 Matched EPUB via CWA checksum history: {name} (Calibre book {calibre_book_id})")
    return name


def _adopt_cwa_identity(doc_id: str, book) -> None:
    """Give a book with no library identity the CWA id of the copy CWA served (#582).

    Only when the book's own file is exactly that Calibre book's EPUB, so a mapping
    made from the local file (an accepted suggestion) still syncs to CWA.
    """
    if getattr(book, "ebook_source", None):
        return
    filenames = {
        name for name in (getattr(book, "original_ebook_filename", None), getattr(book, "ebook_filename", None))
        if name
    }
    if not filenames:
        return
    from src.services.cwa_checksum_resolver import find_calibre_book_id, find_calibre_epub_path

    # Runs on every KoSync PUT: query metadata.db and walk the library once per hash and book.
    key = (doc_id, book.abs_id)
    checked_at = _cwa_identity_checked.get(key)
    if checked_at is not None and time.monotonic() - checked_at < _CWA_IDENTITY_RECHECK_SECONDS:
        return
    _cwa_identity_checked.put(key, time.monotonic())
    try:
        calibre_book_id = find_calibre_book_id(doc_id)
        if not calibre_book_id or _database_service.get_book_by_ebook_source("CWA", calibre_book_id):
            return
        library_epub = find_calibre_epub_path(calibre_book_id)
        if library_epub is None:
            return
        parser = _container.ebook_parser()
        if not any(_resolves_to_file(parser, name, library_epub) for name in filenames):
            return
        if _database_service.update_book_fields(book.abs_id, ebook_source="CWA", ebook_source_id=calibre_book_id):
            book.ebook_source, book.ebook_source_id = "CWA", calibre_book_id
            logger.info(
                f"🔗 KOSync: '{book.abs_title}' is Calibre book {calibre_book_id} — CWA set as its ebook source"
            )
    except Exception as e:
        logger.warning(f"⚠️ KOSync: CWA identity check failed for '{book.abs_id}': {e}", exc_info=True)


# ---------------- GET Fallback Helpers ----------------

_OPEN_REFRESH_SECONDS = 1.0


def _refresh_book_before_answer(book) -> None:
    """Sync the reader's book before answering a device's GET, for up to one second.

    A position saved in another app (BookOrbit's reader or player) then reaches the
    device on this open instead of after the next poll. A sync that takes longer keeps
    running in the background and the device gets the stored position, as before.
    """
    user_id = getattr(g, "kosync_user_id", None)
    if (not _manager or user_id is None or getattr(book, "status", None) != 'active'
            or request.headers.get(BRIDGE_INTERNAL_HEADER)
            or not env_truthy('INSTANT_SYNC_ENABLED', 'true')):
        return
    title = getattr(book, 'abs_title', book.abs_id)
    key = (book.abs_id, user_id)
    started = time.monotonic()
    worker = running = None
    try:
        worker = threading.Thread(
            target=_run_device_sync_now,
            args=(key, _manager.sync_cycle, {'target_abs_id': book.abs_id, 'user_id': user_id}),
            daemon=True,
        )
        with _device_sync_now_lock:
            running = _device_sync_now_inflight.get(key)
            if running is None:
                # Started under the lock: a thread anyone can find here is always joinable.
                _device_sync_now_inflight[key] = worker
                worker.start()
    except Exception:
        # The device still gets the stored position; a refresh is never worth a failed open.
        with _device_sync_now_lock:
            if worker is not None and _device_sync_now_inflight.get(key) is worker:
                _device_sync_now_inflight.pop(key, None)
        logger.warning(f"KOSync open refresh: could not start a sync for '{title}'", exc_info=True)
        return
    if running is not None:
        # A sync of this book is already running: wait on it within this open's own budget.
        worker = running
    worker.join(_OPEN_REFRESH_SECONDS)
    elapsed = time.monotonic() - started
    if worker.is_alive():
        logger.info(f"⚡ KOSync open refresh: '{title}' still syncing after {elapsed:.1f}s - "
                    "answered the stored position, the sync finishes in the background")
    else:
        logger.info(f"⚡ KOSync open refresh: '{title}' synced in {elapsed:.1f}s before answering")


def _respond_from_book_states(doc_id, book):
    """Build a GET response from a book's state data. Returns (response, status_code)."""
    _refresh_book_before_answer(book)
    response, status = _book_states_response(doc_id, book)
    # A 404 sends the copy nothing, and BookBridge's own read sends no device anything.
    if status == 200 and not request.headers.get(BRIDGE_INTERNAL_HEADER):
        sent = (response.get_json(silent=True) or {}).get("percentage")
        if sent is not None:
            _record_book_position_sent(getattr(g, "kosync_user_id", None), doc_id, float(sent))
    return response, status


def _book_states_response(doc_id, book):
    """The GET response for a book's state data, as (response, status_code)."""
    # get_states_for_book resolves the authenticated user from the ambient context
    # (set by kosync_auth_required), so states are already user-scoped.
    user_id = getattr(g, "kosync_user_id", None)
    # Read under the lock PUTs save under, so a cycle's read cannot miss a save in progress.
    with getattr(_database_service, "kosync_state_lock", None) or nullcontext():
        states = _database_service.get_states_for_book(book.abs_id)
        progress_rows = _database_service.get_user_kosync_progress_for_book(book.abs_id, user_id)
        sibling_docs = None if progress_rows else _database_service.get_kosync_documents_for_book(book.abs_id)

    # The bridge-synced KoSync position for this book — where ABS/Storyteller/etc.
    # have placed it. A device's own reported position is only honored when it is
    # AHEAD of this (see the furthest-wins gate below); otherwise the device is
    # behind a cross-source sync and must be pulled forward.
    kosync_state = (
        next((s for s in states if s.client_name.lower() == 'kosync'), None)
        if states else None
    )
    synced_pct = float(kosync_state.percentage) if kosync_state and kosync_state.percentage else 0.0

    # Also check this user's per-user progress across the book's hashes — so a
    # device position that advanced past the synced State (e.g. a different EPUB
    # build of the same title) is honored, without leaking another user's
    # position on the same shared title.
    if not progress_rows:
        # Fallback: shared sibling docs (legacy / pre-migration), scoped to this
        # user's own or unstamped (legacy) rows so no cross-user position leaks.
        if user_id is not None:
            sibling_docs = [d for d in sibling_docs if getattr(d, "user_id", None) in (None, user_id)]
        progress_rows = sibling_docs
    docs_with_progress = [
        d for d in progress_rows
        if d.percentage and float(d.percentage) > 0 and (d.progress or "").strip()
    ]
    # Only a corroborated rewind may supersede an older device position. Ordinary
    # sync writes can be slightly behind through locator rounding (#434). Keep the
    # original rewind cutoff, not State.last_updated, which advances on every sync.
    rewind_at = get_kosync_approved_rewind_at(kosync_state)
    if rewind_at is not None:
        eligible_docs = []
        for device_doc in docs_with_progress:
            device_at = parse_service_timestamp(getattr(device_doc, "timestamp", None))
            if device_at is not None and device_at < rewind_at - 1.0:
                logger.info(
                    f"KOSync: Ignoring stale device position {float(device_doc.percentage):.2%} for {doc_id} — "
                    f"it predates the approved rewind; keeping the bridge-synced position {synced_pct:.2%}"
                )
            else:
                eligible_docs.append(device_doc)
        docs_with_progress = eligible_docs
    # Latest-wins uses only the reader's newest row across copies. Internal
    # snapshots retain the cycle's read time; other PUTs use their arrival time,
    # so a device that persists late still outranks an older cycle snapshot.
    # State.last_updated is its save time, not the position's observation time.
    # An unusable newest row (such as a 0% push without a locator) falls back to State.
    latest_wins = not user_preference_enabled('KOSYNC_FURTHEST_WINS', 'true', _database_service)
    if progress_rows and latest_wins:
        newest = max(progress_rows, key=lambda d: (
            parse_service_timestamp(getattr(d, "timestamp", None)) or 0.0, float(d.percentage or 0),
        ))
        docs_with_progress = [d for d in docs_with_progress if d is newest]
    if docs_with_progress:
        best_doc = max(docs_with_progress, key=lambda d: float(d.percentage))
        # Furthest-wins is the default answer, but a second device the reader is
        # demonstrably working through should not be dragged to a row nobody has
        # touched in weeks. The arbiter decides; in shadow mode it only says what it
        # would have decided (issue #215, KOSYNC_ACTIVE_DEVICE_WINS).
        try:
            choice = kosync_device_arbiter.choose_device_row(
                docs_with_progress,
                abs_id=book.abs_id,
                user_id=user_id,
                parse_timestamp=parse_service_timestamp,
                is_internal_device=_is_internal_kosync_device,
            )
        except Exception as arbiter_err:
            logger.warning(
                "KOSync: device arbiter unavailable for %s: %s", doc_id, arbiter_err, exc_info=True,
            )
            choice = None
        if choice is not None and choice.overrides_furthest:
            mode = kosync_device_arbiter.arbiter_mode()
            logger.info(
                "🎯 KOSync: device arbiter (%s) for %s — %s", mode, doc_id, choice.reason,
            )
            if mode == kosync_device_arbiter.MODE_ON:
                # Answer with the proven reader directly. Feeding it through the
                # furthest-wins gate below would discard it again: the synced State
                # holds the very position the stale row put there, so the reader who
                # is actually reading is never "ahead" of it. Choosing current over
                # furthest IS the policy this mode enables.
                arbiter_doc = choice.row
                poison_pill = _suppress_empty_progress_response(
                    doc_id, float(arbiter_doc.percentage), arbiter_doc.progress
                )
                if poison_pill is not None:
                    return poison_pill
                response_data = {
                    "device": "abs-kosync-bridge",
                    "device_id": "abs-kosync-bridge",
                    "document": doc_id,
                    "percentage": float(arbiter_doc.percentage),
                    "progress": arbiter_doc.progress or "",
                    "timestamp": int(datetime_to_epoch(arbiter_doc.timestamp)) if arbiter_doc.timestamp else 0,
                }
                response_data.update(
                    _recent_external_kosync_put_metadata(
                        arbiter_doc.document_hash,
                        response_data["percentage"],
                        user_id,
                    )
                )
                if arbiter_doc.document_hash != doc_id:
                    # Another hash's XPath may be from a different EPUB build; say whose it is.
                    response_data["_bridge_position_document"] = arbiter_doc.document_hash
                return jsonify(response_data), 200
        # Furthest-wins: only hand back the device's own position when it is genuinely
        # ahead of the bridge-synced position. The bridge's internal sync-push advances
        # the synced State but not this per-user row, so a device that is *behind* (the
        # book was just advanced from ABS/Storyteller/etc.) must be pulled forward —
        # returning its stale spot here drags the reader back and starts a GET/PUT
        # tug-of-war (e.g. a 40% audiobook position repeatedly snapping back to 9%).
        # An ahead sibling still wins. An equal sibling is only a locator fallback
        # when the synced State has no viable locator of its own; otherwise an old
        # sibling XPath from another EPUB build could replace the authoritative
        # synced locator at the same percentage.
        sibling_pct = float(best_doc.percentage)
        synced_has_locator = bool(
            kosync_state
            and (
                str(getattr(kosync_state, "xpath", "") or "").strip()
                or str(getattr(kosync_state, "cfi", "") or "").strip()
            )
        )
        sibling_is_ahead = sibling_pct > synced_pct + 0.0001

        # KOReader's reported percentage and the bridge-synced percentage can
        # use different position scales even for the same EPUB. The bridge
        # generates the synced State XPath for book.kosync_doc_id, so the gate
        # resolves both positions in that hash's file, whether the device row is
        # on that hash or on another one linked to the book.
        # If resolution is unavailable, keep the existing percentage-based behavior.
        state_doc_id = str(getattr(book, "kosync_doc_id", "") or "").strip()
        device_doc_id = getattr(best_doc, "document_hash", None)
        same_document = (
            device_doc_id == doc_id
            and state_doc_id == doc_id
        )
        cross_hash = bool(state_doc_id) and device_doc_id != state_doc_id
        sibling_xpath = str(getattr(best_doc, "progress", "") or "").strip()
        synced_xpath = str(getattr(kosync_state, "xpath", "") or "").strip() if kosync_state else ""

        # KOReader's percentage and the bridge's percentage can use different
        # position scales for the same EPUB, so a small disagreement is plausibly
        # a scale artifact and the resolved text order is the better signal. A
        # large gap is more likely real movement or a mis-resolved XPath, where
        # the percentage is safer — so bound how much the comparison may overturn.
        pct_delta_bound = _xpath_order_max_pct_delta()
        within_pct_bound = abs(sibling_pct - synced_pct) <= pct_delta_bound

        if (
            env_truthy("KOSYNC_XPATH_ORDER_ENABLED")
            and not is_cbz_book(book)
            and (same_document or cross_hash)
            and sibling_xpath
            and synced_xpath
            and within_pct_bound
        ):
            try:
                def _cached_filename(document_hash):
                    document = _database_service.get_kosync_document(document_hash)
                    return str(getattr(document, "filename", "") or "").strip() if document else ""

                filename = _cached_filename(state_doc_id)

                # Both XPaths are resolved against this one file, but the synced
                # State's XPath was generated against the book's own ebook file.
                # A manual link can point kosync_doc_id at a device hash whose
                # cached filename is a different EPUB build, and DocFragment
                # indices need not line up across builds — so only compare when
                # the document's file IS the book's file.
                book_files = {
                    str(getattr(book, "ebook_filename", "") or "").strip(),
                    str(getattr(book, "original_ebook_filename", "") or "").strip(),
                }
                book_files.discard("")

                comparable = bool(filename) and filename in book_files
                if comparable and cross_hash:
                    # Linked hashes can belong to different EPUB layouts, including
                    # the book's original copy. Resolve only the same cached file.
                    device_filename = _cached_filename(device_doc_id)
                    comparable = device_filename == filename

                identical = sibling_xpath == synced_xpath
                if comparable and (not identical or sibling_is_ahead):
                    cache_key = (state_doc_id, filename, sibling_xpath, synced_xpath)
                    parser = None
                    file_key = None
                    if identical:
                        parser = _container.ebook_parser()
                        file_key = canonical_file_key(parser, filename)
                        if file_key is not None:
                            cache_key += (file_key,)

                    if identical and file_key is None:
                        # No accessible comparable file: retain percentage ordering.
                        sibling_index = synced_index = None
                    else:
                        cached = _xpath_index_cache_get(cache_key)
                        if cached is not None:
                            sibling_index, synced_index = cached
                        else:
                            parser = parser if parser is not None else _container.ebook_parser()
                            sibling_index = parser.resolve_xpath_to_index(filename, sibling_xpath)
                            synced_index = (sibling_index if identical
                                            else parser.resolve_xpath_to_index(filename, synced_xpath))
                            if identical and canonical_file_key(parser, filename) != file_key:
                                sibling_index = synced_index = None
                            else:
                                _xpath_index_cache_put(cache_key, sibling_index, synced_index)

                    if sibling_index is not None and synced_index is not None:
                        resolved_is_ahead = not identical and sibling_index > synced_index
                        if sibling_xpath == synced_xpath and sibling_is_ahead:
                            logger.info(
                                "🔀 KOSync: identical XPath overrides percentage for %s: device_pct=%.4f synced_pct=%.4f",
                                doc_id, sibling_pct, synced_pct,
                            )
                        elif resolved_is_ahead != sibling_is_ahead:
                            logger.info(
                                "🔀 KOSync: canonical XPath order overrides percentage for %s: "
                                "device_index=%d synced_index=%d device_pct=%.4f synced_pct=%.4f "
                                "percentage_ahead=%s resolved_ahead=%s",
                                doc_id,
                                sibling_index,
                                synced_index,
                                sibling_pct,
                                synced_pct,
                                sibling_is_ahead,
                                resolved_is_ahead,
                            )
                        else:
                            logger.debug(
                                "KOSync: canonical XPath order for %s: device=%d synced=%d",
                                doc_id,
                                sibling_index,
                                synced_index,
                            )
                        sibling_is_ahead = resolved_is_ahead
            except Exception as e:
                logger.debug(
                    "KOSync: canonical XPath comparison unavailable for %s: %s",
                    doc_id,
                    e,
                )

        sibling_is_equal_fallback = (
            abs(sibling_pct - synced_pct) <= 0.0001
            and not synced_has_locator
        )
        if sibling_is_ahead or sibling_is_equal_fallback or latest_wins:
            logger.info(f"KOSync: Resolved {doc_id} to '{book.abs_title}' via sibling hash {best_doc.document_hash} ({float(best_doc.percentage):.2%})")
            poison_pill = _suppress_empty_progress_response(doc_id, float(best_doc.percentage), best_doc.progress)
            if poison_pill is not None:
                return poison_pill
            response_data = {
                "device": "abs-kosync-bridge",
                "device_id": "abs-kosync-bridge",
                "document": doc_id,
                "percentage": float(best_doc.percentage),
                "progress": best_doc.progress or "",
                "timestamp": int(datetime_to_epoch(best_doc.timestamp)) if best_doc.timestamp else 0
            }
            response_data.update(
                _recent_external_kosync_put_metadata(
                    best_doc.document_hash,
                    response_data["percentage"],
                    user_id,
                )
            )
            if best_doc.document_hash != doc_id:
                # Another hash's XPath may be from a different EPUB build; say whose it is.
                response_data["_bridge_position_document"] = best_doc.document_hash
            return jsonify(response_data), 200

    if not states:
        return jsonify({"message": "Document not found on server"}), 404

    latest_state = kosync_state or max(states, key=lambda s: s.last_updated if s.last_updated else 0)
    latest_progress = (latest_state.xpath or latest_state.cfi or "") if hasattr(latest_state, 'xpath') else ""
    latest_pct = float(latest_state.percentage) if latest_state.percentage else 0
    poison_pill = _suppress_empty_progress_response(doc_id, latest_pct, latest_progress)
    if poison_pill is not None:
        return poison_pill

    response_data = {
        "device": "abs-kosync-bridge",
        "device_id": "abs-kosync-bridge",
        "document": doc_id,
        "percentage": latest_pct,
        "progress": latest_progress,
        "timestamp": int(latest_state.last_updated) if latest_state.last_updated else 0
    }
    # A LINKED book exits Step 1 of the GET handler straight into this function, so
    # this is the response every book the bridge actually syncs receives — and it
    # was the one response that never carried the recent-external-PUT marker. Only
    # the sibling-hash branch above and the unlinked-document path in the handler
    # attached it, which is why `_kosync_recent_external_put` was never set and the
    # "Trusting recent external KoSync PUT" path in `_determine_leader` could not
    # fire for any synced book (issue #215).
    #
    # The percentage guard inside the helper still applies: the marker is dropped
    # unless the position being returned IS the one the device just PUT, so this
    # cannot label a bridge-synced position as a device report.
    response_data.update(
        _recent_external_kosync_put_metadata(doc_id, latest_pct, user_id)
    )
    return jsonify(response_data), 200


def linked_documents_without_progress(username: str, key: str) -> Optional[dict[str, str]]:
    """Map document hash -> abs_id for every linked document whose GET from this
    login can only end in the read-only 404 of _respond_from_book_states: the
    login's user may access the book, and the book has no State, per-user
    progress or document progress. None when the login would be rejected."""
    if _database_service is None:
        return None
    authenticated, user_id = authenticate_kosync(username, key)
    if not authenticated:
        return None

    return _database_service.get_linked_kosync_documents_without_progress(user_id)


def _adopt_confirmed_bookorbit_sibling(doc_hash: str, identity: tuple,
                                       user_id: Optional[int]) -> bool:
    """Handle an existing owned mapping, including a safe refusal to link.

    Returns True when a mapping already exists so discovery must not create
    another one. Fresh confirmation and byte comparison occur only in workers.
    """
    if user_id is None:
        return False
    if get_current_user_id() != user_id:
        logger.info("BookOrbit sibling %s not linked: reader context mismatch", doc_hash)
        return True
    _, ebook_id, file_id, filename = identity
    books = [book for book in _database_service.get_all_books(user_id=user_id)
             if reader_bookorbit_ebook_id(_database_service, book, user_id) == ebook_id]
    if not books:
        return False
    if len(books) != 1:
        logger.info("BookOrbit sibling %s not linked: multiple owned mappings for book %s", doc_hash, ebook_id)
        return True
    try:
        adopt_compatible_bookorbit_sibling(
            _database_service, _container.ebook_parser(), _discovery_client("bookorbit_client"),
            books[0], user_id, ebook_id, doc_hash, file_id, filename,
        )
    except Exception:
        logger.info("BookOrbit sibling %s not linked: compatibility or confirmation failed",
                    doc_hash, exc_info=True)
    return True


def _bookorbit_content_evidence(doc_id: str) -> bool:
    """Request-path hint only: known content hashes must await worker confirmation."""
    try:
        if get_current_user_id() is None or _container.ebook_parser().hash_method != "content":
            return False
        client = _discovery_client("bookorbit_client")
        entries = client.cached_manifest_hash_entries(doc_id)
        return (isinstance(entries, set) and bool(entries)
                or client.is_ebook_hash_ambiguous(doc_id) is True
                or isinstance(client.find_ebook_by_hash(doc_id), dict))
    except Exception:
        return False


def _bookorbit_mapping_needs_proof(book, user_id: Optional[int]) -> bool:
    """Filename equality alone cannot prove a BookOrbit content-hash sibling."""
    try:
        if _container.ebook_parser().hash_method != "content":
            return False
        if str(getattr(book, "ebook_source", "") or "").lower() == "bookorbit":
            return True
        return (user_id is not None
                and reader_bookorbit_ebook_id(_database_service, book, user_id) is not None)
    except Exception:
        return False


def _resolve_book_by_sibling_hash(doc_id: str, existing_doc=None, *, user_id=None, filename_variants=False):
    """
    Try to resolve an unknown hash to a known book using DB-only lookups.
    Checks if any other KosyncDocument with the same filename is already linked.

    With ``filename_variants``, also tries the KOReader filename-mode hashes of
    the user's library filenames (see ``_resolve_book_by_filename_variants``).
    Callers enable it only for hashes a reading device sent.
    """
    # Check if this hash has a filename cached (from a prior scan/PUT)
    doc = existing_doc or _database_service.get_kosync_document(doc_id)
    if doc and doc.filename and not _bookorbit_content_evidence(doc_id):
        # Find a sibling document with the same filename that's linked to a book
        sibling = _database_service.get_linked_kosync_sibling_by_filename(doc.filename, doc_id)
        if sibling:
            book = _database_service.get_book(sibling.linked_abs_id)
            if book and not _bookorbit_mapping_needs_proof(book, user_id):
                logger.info(f"🔗 KOSync: Resolved {doc_id} to '{book.abs_title}' via filename sibling")
                return book

        # Check if the filename matches a book's ebook_filename directly
        book = _database_service.get_book_by_ebook_filename(doc.filename)
        if book and not _bookorbit_mapping_needs_proof(book, user_id):
            logger.info(f"🔗 KOSync: Resolved {doc_id} to '{book.abs_title}' via ebook filename match")
            return book

    # CWA re-exports with embedded metadata on every download, so a reader's copy
    # rarely matches our hash. CWA records each served copy's hash in metadata.db.
    book = _resolve_book_by_cwa_checksum(doc_id)
    if book or not filename_variants or _bookorbit_content_evidence(doc_id):
        return book

    # After the exact CWA identity: a reordered library filename is a heuristic.
    return _resolve_book_by_filename_variants(doc_id, user_id=user_id)


def _resolve_book_by_cwa_checksum(doc_id: str):
    """Resolve a hash through CWA's checksum history (needs CALIBRE_LIBRARY_PATH)."""
    from src.services.cwa_checksum_resolver import find_calibre_book_id

    calibre_book_id = find_calibre_book_id(doc_id)
    if not calibre_book_id:
        return None
    book = _database_service.get_book_by_ebook_source("CWA", calibre_book_id)
    if book:
        logger.info(
            f"🔗 KOSync: Resolved {doc_id} to '{book.abs_title}' via CWA checksum history "
            f"(Calibre book {calibre_book_id})"
        )
    else:
        logger.info(
            f"🔍 KOSync: {doc_id} is Calibre book {calibre_book_id} in CWA checksum history, "
            "but no BookBridge mapping uses it yet"
        )
    return book


# Longest first so ".kepub.epub" wins over ".epub". Only known extensions are
# stripped: Path.suffixes would split names such as "J.R.R. Tolkien" on their dots.
_FILENAME_VARIANT_EXTENSIONS = (".kepub.epub", ".epub", ".pdf", ".mobi", ".azw3", ".cbz", ".fb2")


def _filename_variant_hashes(filename, authors: tuple = ()) -> tuple[set, set]:
    """Return ``(exact, reordered)`` KOReader filename-mode hashes for a library filename.

    Calibre names the library file "Title - Author" but sends the device copy as
    "Author - Title", so the device hashes a reordering of the same " - " parts.
    Both Unicode forms are hashed because KOReader hashes the basename bytes as
    the device stores them, while the bridge's own filename hash does not normalize.

    The library name carries only the first author, while an OPDS download can be
    named after another one (KOReader keeps the last <author> of an Atom entry) or
    after all of them, so ``authors`` adds those names for the same title.
    """
    if not isinstance(filename, str) or not filename.strip():
        return set(), set()
    name = Path(filename.strip()).name
    lowered = name.lower()
    ext_length = next((len(ext) for ext in _FILENAME_VARIANT_EXTENSIONS if lowered.endswith(ext)), 0)
    if not ext_length or ext_length == len(name):
        return set(), set()
    stem, ext = name[:-ext_length], name[-ext_length:]
    parts = stem.split(" - ")
    reordered = {" - ".join(parts[i:] + parts[:i]) for i in range(1, len(parts))}
    for author in authors:
        suffix = f" - {author}"
        if stem.endswith(suffix) and len(stem) > len(suffix):
            title = stem[:-len(suffix)]
            reordered |= {f"{name} - {title}" for name in authors}
            reordered.add(f"{', '.join(authors)} - {title}")
            break
    reordered -= {stem}

    def _hashes(stems):
        return {
            hashlib.md5(unicodedata.normalize(form, s + ext).encode("utf-8"), usedforsecurity=False).hexdigest()
            for s in stems
            for form in ("NFC", "NFD")
        }

    return _hashes({stem}), _hashes(reordered)


# KOReader's util.replaceAllInvalidChars, which names its OPDS downloads.
_KOREADER_INVALID_FILENAME_CHARS = re.compile(r'[\\/:*?"<>|]')
_KOREADER_TRAILING_DOTS_AND_SPACES = re.compile(r"[.\s]+$")


def _catalog_title_hashes(filename, title: str, authors: tuple = ()) -> set:
    """Return KOReader filename-mode hashes of an OPDS download of this book.

    KOReader names a catalog download "<author> - <title>" from the feed entry,
    not after the served file, so a book stored under a name without " - ", such
    as the bridge-generated "cwa_398.epub", matches only through the title and
    authors embedded in its EPUB, which CWA and Storyteller also publish in their
    feeds. KOReader
    joins several authors with ", ". Without an author the device name is
    "Unknown Author - <title>", which is too loose to match on.
    """
    if not isinstance(filename, str) or not title or not authors:
        return set()
    lowered = Path(filename.strip()).name.lower()
    ext = next((ext for ext in _FILENAME_VARIANT_EXTENSIONS if lowered.endswith(ext)), None)
    if not ext:
        return set()
    stems = {f"{author} - {title}" for author in authors}
    stems.add(f"{', '.join(authors)} - {title}")
    names = {
        _KOREADER_TRAILING_DOTS_AND_SPACES.sub("", _KOREADER_INVALID_FILENAME_CHARS.sub("_", stem)) + ext
        for stem in stems
    }
    return {
        hashlib.md5(unicodedata.normalize(form, name).encode("utf-8"), usedforsecurity=False).hexdigest()
        for name in names
        for form in ("NFC", "NFD")
    }


_variant_index_lock = threading.Lock()
_variant_index: dict = {}
_variant_index_generation = 0


def _invalidate_filename_variant_index() -> None:
    """Drop every per-user variant index (catalog or user-book links changed)."""
    global _variant_index_generation
    with _variant_index_lock:
        _variant_index.clear()
        _variant_index_generation += 1


def _reads_catalog_title(filename: str) -> bool:
    """Whether the index matches ``filename``'s book by catalog title: an EPUB stored under
    a name without " - ", such as a bridge-generated "cwa_398.epub" or a bare "Dune.epub"."""
    name = Path(filename).name
    return " - " not in name and name.lower().endswith(".epub")


def _needs_metadata_read(filename: str) -> bool:
    """Whether the variant index is still missing EPUB metadata it can use for ``filename``.

    A "Title - Author" library name needs only its authors; a name matched by
    catalog title needs the embedded title as well. A file that wasn't found is
    left alone until the catalog changes, because looking for it again walks the
    whole library.
    """
    if filename in _epub_missing:
        return False
    now = time.monotonic()
    needs_authors = filename not in _epub_author_cache and now >= _epub_author_retry_at.get(filename, 0)
    if " - " in Path(filename).name:
        return needs_authors
    if not _reads_catalog_title(filename):
        return False
    needs_title = filename not in _epub_title_cache and now >= _epub_title_retry_at.get(filename, 0)
    return needs_authors or needs_title


def _filename_variant_index(user_id) -> tuple[dict, dict, dict]:
    """Per-user ``(exact, reordered, catalog title)`` maps of variant hash -> ``{abs_id: filename}``.

    Built lazily from the user's active books and kept until the catalog or a
    user<->book link changes, so a request costs a dict lookup, not an MD5 sweep.
    """
    with _variant_index_lock:
        cached = _variant_index.get(user_id)
        generation = _variant_index_generation
    if cached is not None:
        return cached
    exact_map: dict = {}
    reordered_map: dict = {}
    catalog_map: dict = {}
    unread: list = []
    for book in _database_service.get_books_by_status("active", user_id=user_id) or []:
        for filename in (getattr(book, "original_ebook_filename", None), getattr(book, "ebook_filename", None)):
            # Metadata comes only from the cache: reading every library EPUB here
            # delays the device request that triggered the build.
            authors = _epub_author_cache.get(filename, ()) if filename else ()
            if filename and _needs_metadata_read(filename):
                unread.append(filename)
            exact, reordered = _filename_variant_hashes(filename, authors)
            for variant in exact:
                exact_map.setdefault(variant, {}).setdefault(book.abs_id, filename)
            for variant in reordered - exact:
                reordered_map.setdefault(variant, {}).setdefault(book.abs_id, filename)
            if filename and _reads_catalog_title(filename):
                title = _epub_title_cache.get(filename, "")
                for variant in _catalog_title_hashes(filename, title, authors):
                    catalog_map.setdefault(variant, {}).setdefault(book.abs_id, filename)
    built = (exact_map, reordered_map, catalog_map)
    with _variant_index_lock:
        if generation == _variant_index_generation:
            _variant_index[user_id] = built
    if unread:
        _start_author_warm(unread)
    return built


def _resolve_book_by_filename_variants(doc_id: str, user_id=None):
    """Resolve a device's filename-mode hash to one of the user's active books.

    An exact library filename (allowing a Unicode-form difference) takes precedence
    over a reordered one, so "Foo - Bar.epub" and "Bar - Foo.epub" in the same
    library don't block each other. The catalog title of a book stored under a
    name without " - " comes last. More than one book in the deciding tier is
    ambiguous and resolves nothing.
    """
    if not doc_id or not _is_valid_hex_hash(doc_id) or _bookorbit_content_evidence(doc_id):
        return None
    target = doc_id.lower()
    conflict_key = f"kosync_filename_variant_conflict:{target}"

    exact_map, reordered_map, catalog_map = _filename_variant_index(user_id)
    for tier, matches in (
        ("library filename", exact_map.get(target, {})),
        ("reordered filename", reordered_map.get(target, {})),
        ("catalog title", catalog_map.get(target, {})),
    ):
        if len(matches) > 1:
            get_persistent_condition_logger().warn(
                logger,
                conflict_key,
                "⚠️ KOSync: %s matches the %s of %d books (%s); leaving it unlinked",
                target, tier, len(matches), ", ".join(sorted(str(abs_id) for abs_id in matches)),
            )
            return None
        if matches:
            get_persistent_condition_logger().resolve(
                logger, conflict_key, "KOSync: %s now matches a single book by filename", target,
            )
            abs_id, filename = next(iter(matches.items()))
            book = _database_service.get_book(abs_id)
            if book:
                logger.info(f"🔗 KOSync: Resolved {target} to '{book.abs_title}' via {tier} '{filename}'")
            return book

    get_persistent_condition_logger().resolve(
        logger, conflict_key, "KOSync: %s no longer matches multiple books by filename", target,
    )
    logger.debug(f"KOSync: no library filename variant matches {target}")
    return None


_epub_identifier_cache: dict = {}


def _epub_identifiers_for(filename: str) -> set:
    """Cached read of an ebook's embedded DC identifiers (keyed by filename)."""
    if filename in _epub_identifier_cache:
        return _epub_identifier_cache[filename]
    try:
        ids = _container.ebook_parser().get_book_identifiers(filename)
    except Exception as e:
        logger.debug(f"KOSync: identifier read failed for '{filename}': {e}")
        ids = set()
    _epub_identifier_cache[filename] = ids
    return ids


_epub_author_cache: dict = {}
_epub_author_retry_at: dict = {}
_AUTHOR_RETRY_SECONDS = 600


def _epub_authors_for(filename: str) -> tuple:
    """Cached read of an ebook's dc:creator names (keyed by filename); () if unreadable."""
    if filename in _epub_author_cache:
        return _epub_author_cache[filename]
    try:
        authors = tuple(_container.ebook_parser().get_book_authors(filename))
    except Exception as e:
        logger.debug(f"KOSync: author read failed for '{filename}': {e}")
        authors = ()
    if authors:
        _epub_author_cache[filename] = authors
        _epub_author_retry_at.pop(filename, None)
    else:
        _epub_author_retry_at[filename] = time.monotonic() + _AUTHOR_RETRY_SECONDS
    return authors


_epub_title_cache: dict = {}
_epub_title_retry_at: dict = {}
# Library filenames that resolve_book_path couldn't find, kept until the catalog changes.
_epub_missing: set = set()


def _catalog_changed() -> None:
    """Forget which files were missing, then drop every variant index."""
    _epub_missing.clear()
    _invalidate_filename_variant_index()


def _epub_title_for(filename: str) -> str:
    """Cached read of an ebook's dc:title (keyed by filename); "" if unreadable."""
    if filename in _epub_title_cache:
        return _epub_title_cache[filename]
    try:
        title = (_container.ebook_parser().get_book_title(filename) or "").strip()
    except Exception as e:
        logger.debug(f"KOSync: title read failed for '{filename}': {e}")
        title = ""
    if title:
        _epub_title_cache[filename] = title
        _epub_title_retry_at.pop(filename, None)
    else:
        _epub_title_retry_at[filename] = time.monotonic() + _AUTHOR_RETRY_SECONDS
    return title


_author_warm_lock = threading.Lock()
_author_warm_running = False


def _start_author_warm(filenames) -> None:
    """Read these files' metadata in the background; one warm runs at a time."""
    global _author_warm_running
    with _author_warm_lock:
        if _author_warm_running:
            return
        _author_warm_running = True
    threading.Thread(
        target=_warm_epub_authors, args=(list(filenames),), name="epub-author-warm", daemon=True,
    ).start()


def _warm_epub_authors(filenames) -> None:
    """Cache each file's authors (and its title, when the index matches it by catalog title), then rebuild the variant index."""
    global _author_warm_running
    try:
        for filename in filenames:
            try:
                _container.ebook_parser().resolve_book_path(filename)
            except FileNotFoundError:
                _epub_missing.add(filename)
                continue
            _epub_authors_for(filename)
            if _reads_catalog_title(filename):
                _epub_title_for(filename)
    finally:
        with _author_warm_lock:
            _author_warm_running = False
        _invalidate_filename_variant_index()


def _resolve_book_by_epub_identifier(epub_filename: str, doc_id: str = None):
    """Link a hash-discovered library file to an existing mapping by a shared EPUB
    identifier.

    Handles a raw library file vs the re-stamped copy of the same work (different
    bytes and filename, but the same embedded Calibre/ISBN id) — e.g. a Kindle/Kobo
    reading the raw Calibre file while the bridge matched the re-stamped CWA copy.
    Scoped to the document's owning user.
    """
    found_ids = _epub_identifiers_for(epub_filename)
    if not found_ids:
        return None

    user_id = None
    if doc_id:
        doc = _database_service.get_kosync_document(doc_id)
        user_id = getattr(doc, "user_id", None) if doc else None

    try:
        candidates = _database_service.get_books_by_status("active", user_id=user_id)
    except TypeError:
        candidates = _database_service.get_books_by_status("active")

    for book in candidates or []:
        book_file = book.ebook_filename or book.original_ebook_filename
        if not book_file or book_file == epub_filename:
            continue
        if found_ids & _epub_identifiers_for(book_file):
            logger.info(
                f"🔗 KOSync: Matched '{epub_filename}' to '{book.abs_title}' via shared EPUB identifier"
            )
            return book
    return None


def _register_hash_for_book(doc_id: str, book, *, user_id=None, exact: bool = False) -> None:
    """Register a new hash and link it to an existing book.

    ``user_id`` stamps a newly created document with the reader it came from. A
    heuristic match (``exact=False``) never relinks an existing unlinked document
    that another user owns: the link is global but the match only searched this
    reader's books.
    """
    from src.db.models import KosyncDocument as KD

    existing = _database_service.get_kosync_document(doc_id)
    if existing:
        if not existing.linked_abs_id:
            if not exact and user_id is not None and (
                getattr(existing, "user_id", None) not in (None, user_id)
                or _database_service.kosync_document_has_other_user_progress(doc_id, user_id)
            ):
                logger.info(
                    f"KOSync: Not relinking {doc_id} to '{book.abs_title}' by heuristic match - "
                    "the document belongs to another user"
                )
                return
            _database_service.link_kosync_document(doc_id, book.abs_id)
            logger.info(f"🔗 KOSync: Linked existing document {doc_id} to '{book.abs_title}'")
            _adopt_cwa_identity(doc_id, book)
    else:
        doc = KD(document_hash=doc_id, linked_abs_id=book.abs_id, user_id=user_id)
        _database_service.save_kosync_document(doc)
        logger.info(f"🔗 KOSync: Created and linked new document {doc_id} to '{book.abs_title}'")
        _adopt_cwa_identity(doc_id, book)


def _is_valid_hex_hash(value: str) -> bool:
    """Return True if value is a 32-character lowercase or uppercase hex string."""
    return re.fullmatch(r"[0-9a-fA-F]{32}", value) is not None


def _schedule_auto_discovery(doc_id: str, user_id=None, *, source: str = "get") -> None:
    """Attempt to schedule a bounded auto-discovery scan for doc_id.

    Returns immediately if the hash is already being scanned, the queue is full,
    or AUTO_CREATE_EBOOK_MAPPING is off. Preserves _active_scans dedupe.
    """
    global _queued_discovery_count
    auto_create = env_truthy('AUTO_CREATE_EBOOK_MAPPING', 'true')
    if not auto_create:
        return
    with _active_scans_lock:
        if doc_id in _active_scans:
            return
    with _queued_discovery_lock:
        if _queued_discovery_count >= _MAX_QUEUED_DISCOVERY:
            logger.warning(
                "KOSync: %s-discovery for '%s' dropped — discovery queue full (%d/%d)",
                source, doc_id, _queued_discovery_count, _MAX_QUEUED_DISCOVERY,
            )
            return

    # Create stub and register BEFORE submitting so concurrent requests for the
    # same hash skip immediately.
    from src.db.models import KosyncDocument as KD
    existing = _database_service.get_kosync_document(doc_id)
    if not existing:
        stub = KD(document_hash=doc_id, user_id=user_id)
        _database_service.save_kosync_document(stub)

    with _active_scans_lock:
        if doc_id in _active_scans:
            return
        _active_scans.add(doc_id)

    with _queued_discovery_lock:
        _queued_discovery_count += 1

    def _wrapped():
        global _queued_discovery_count
        token = set_current_user_id(user_id)
        try:
            if source == "get":
                _run_get_auto_discovery(doc_id, user_id)
            else:
                _run_put_auto_discovery_inner(doc_id, user_id)
        finally:
            reset_current_user_id(token)
            with _active_scans_lock:
                _active_scans.discard(doc_id)
            with _queued_discovery_lock:
                _queued_discovery_count = max(0, _queued_discovery_count - 1)

    logger.info(
        "🔍 KOSync: Starting %s background discovery for %s",
        source, doc_id,
    )
    _discovery_executor.submit(_wrapped)


def _run_get_auto_discovery(doc_id: str, user_id=None) -> None:
    """Background auto-discovery triggered by GET for an unknown hash.
    Finds the matching epub and links the hash to an existing book and user."""
    try:
        logger.info(f"🔍 KOSync: Background discovery (GET) for {doc_id}...")
        download_budget = _BookOrbitDownloadBudget(_bookorbit_discovery_limit())
        epub_filename = _try_find_epub_by_hash(doc_id, download_budget=download_budget)

        if not epub_filename:
            logger.info(f"🔍 KOSync: GET-discovery found no epub for {doc_id}...")
            return

        if isinstance(epub_filename, dict):
            match = epub_filename
            identity = ("BookOrbit", str(match["id"]), str(match["fileId"]), match["filename"])
            _run_put_auto_discovery_inner(doc_id, user_id, epub_filename=match["filename"], ebook_identity=identity)
            return

        # A verified BookOrbit identity must take precedence over local filename aliases.
        identity = None
        if _container.ebook_parser().hash_method == "content":
            identity = _resolve_library_ebook_identity(epub_filename, doc_id, download_budget=download_budget)
            if identity[0] == "BookOrbit" or _bookorbit_hash_ambiguous(doc_id):
                _run_put_auto_discovery_inner(doc_id, user_id, epub_filename=epub_filename, ebook_identity=identity)
                return

        # Update stub with filename
        doc = _database_service.get_kosync_document(doc_id)
        if doc and not doc.filename:
            doc.filename = epub_filename
            _database_service.save_kosync_document(doc)

        # Try to find an existing book that uses this epub — by filename, then by
        # shared EPUB identifier (raw library file vs the re-stamped matched copy).
        book = (
            _database_service.get_book_by_ebook_filename(epub_filename)
            or _resolve_book_by_cwa_checksum(doc_id)
            or _resolve_book_by_epub_identifier(epub_filename, doc_id=doc_id)
        )
        if book:
            if (identity is not None and identity[0] != "BookOrbit"
                    and _bookorbit_mapping_needs_proof(book, user_id)):
                logger.info("KOSync: BookOrbit identity not confirmed for hash %s; leaving existing mapping unchanged", doc_id)
                return
            _database_service.link_kosync_document(doc_id, book.abs_id)
            if user_id is not None:
                _database_service.link_user_book(user_id, book.abs_id)
            logger.info(f"✅ KOSync: GET-discovery linked {doc_id} to '{book.abs_title}'")
            return

        logger.info(f"🔍 KOSync: GET-discovery found epub '{epub_filename}' but no matching book")
        _run_put_auto_discovery_inner(doc_id, user_id, epub_filename=epub_filename, ebook_identity=identity)
    except BookOrbitHashUnresolved as exc:
        logger.info("BookOrbit: content hash %s evidence incomplete; not linking: %s",
                    doc_id, exc, exc_info=True)
    except Exception as e:
        logger.error(f"❌ Error in GET auto-discovery: {e}", exc_info=True)


def _run_put_auto_discovery_inner(doc_hash_val: str, user_id=None, *, epub_filename: Optional[str] = None,
                                  ebook_identity: Optional[tuple] = None) -> None:
    """Discover and map an EPUB submitted by an authenticated KoSync user."""
    from src.db.models import Book, PendingSuggestion

    logger.info("KOSync: Scheduled auto-discovery for unmapped document %s", doc_hash_val)
    download_budget = _BookOrbitDownloadBudget(_bookorbit_discovery_limit())
    epub_filename = epub_filename or _try_find_epub_by_hash(doc_hash_val, download_budget=download_budget)
    if not epub_filename:
        return
    if isinstance(epub_filename, dict):
        match = epub_filename
        ebook_identity = ("BookOrbit", str(match["id"]), str(match["fileId"]), match["filename"])
        epub_filename = match["filename"]
    if ebook_identity is None and _container.ebook_parser().hash_method == "content":
        try:
            ebook_identity = _resolve_library_ebook_identity(
                epub_filename, doc_hash_val, download_budget=download_budget,
            )
        except BookOrbitHashUnresolved as exc:
            logger.info("BookOrbit: content hash %s evidence incomplete; not linking: %s",
                        doc_hash_val, exc, exc_info=True)
            return
    if _bookorbit_hash_ambiguous(doc_hash_val):
        logger.info("KOSync: BookOrbit content hash %s is ambiguous; not auto-mapping", doc_hash_val)
        return
    hash_selected = ebook_identity and ebook_identity[0] == "BookOrbit" and ebook_identity[2] is not None
    if hash_selected:
        if _adopt_confirmed_bookorbit_sibling(doc_hash_val, ebook_identity, user_id):
            return
        if not _bookorbit_new_mapping_allowed(doc_hash_val, ebook_identity[1], user_id):
            return
        existing_book = None
    else:
        existing_book = (
            _database_service.get_book_by_ebook_filename(epub_filename)
            or _resolve_book_by_cwa_checksum(doc_hash_val)
            or _resolve_book_by_epub_identifier(epub_filename, doc_id=doc_hash_val)
        )
    if existing_book:
        if (ebook_identity is not None and ebook_identity[0] != "BookOrbit"
                and _bookorbit_mapping_needs_proof(existing_book, user_id)):
            logger.info("KOSync: BookOrbit identity not confirmed for hash %s; leaving existing mapping unchanged", doc_hash_val)
            return
        _register_hash_for_book(doc_hash_val, existing_book, user_id=user_id)
        if user_id is not None:
            _database_service.link_user_book(user_id, existing_book.abs_id)
        _database_service.dismiss_suggestion(doc_hash_val, user_id=user_id)
        return

    title = Path(epub_filename).stem
    try:
        ebook_meta = _container.ebook_parser().get_book_metadata(epub_filename) or {}
    except Exception as exc:
        logger.debug("Auto-discovery: EPUB metadata read failed: %s", exc)
        ebook_meta = {}
    ebook_meta.setdefault("title", title)
    if ebook_identity is None:
        ebook_identity = _resolve_library_ebook_identity(epub_filename, doc_hash_val)
    if env_truthy('KOSYNC_AUTO_MAP_ON_AGREEMENT', default=True):
        edition = _bookorbit_edition_audio_candidate(epub_filename, doc_hash_val, ebook_identity=ebook_identity)
        if edition and _auto_map_ebook_to_audiobook(
                doc_hash_val, epub_filename, edition, "BookOrbit edition", user_id=user_id, ebook_identity=ebook_identity):
            return
    candidates = _autodiscovery_audiobook_candidates(epub_filename, ebook_meta)
    if candidates and env_truthy('KOSYNC_AUTO_MAP_ON_AGREEMENT', default=True):
        chosen, reason = _select_auto_map_candidate(ebook_meta, candidates)
        if chosen and _auto_map_ebook_to_audiobook(doc_hash_val, epub_filename, chosen, reason, user_id=user_id, ebook_identity=ebook_identity):
            return
    matches = [
        {
            "source": "abs", "abs_id": c["abs_id"], "title": c["title"],
            "author": c["author"], "duration": c["duration"],
            "confidence": "high" if c["title_sim"] >= 0.85 else "medium",
        }
        for c in candidates if (c.get("progress_pct") or 0) <= 75
    ]
    if matches:
        if not _database_service.suggestion_exists(doc_hash_val, user_id=user_id):
            matches.append({"source": "ebook", "filename": epub_filename, "confidence": "high"})
            _database_service.save_pending_suggestion(PendingSuggestion(
                source_id=doc_hash_val,
                title=ebook_meta.get("title") or title,
                author=ebook_meta.get("author"),
                cover_url=f"/api/cover-proxy/{matches[0]['abs_id']}",
                matches_json=json.dumps(matches),
            ), user_id=user_id)
        return
    book_id = f"ebook-{doc_hash_val[:16]}"
    ebook_source, ebook_source_id, ebook_source_file_id, provider_filename = ebook_identity
    abs_ebook_item_id = _resolve_abs_ebook_item(epub_filename)
    new_book = Book(
        abs_id=book_id, abs_title=ebook_meta.get("title") or title, ebook_filename=epub_filename,
        ebook_source=ebook_source, ebook_source_id=ebook_source_id,
        ebook_source_file_id=ebook_source_file_id,
        original_ebook_filename=provider_filename,
        abs_ebook_item_id=abs_ebook_item_id,
        kosync_doc_id=doc_hash_val, status='active', sync_mode='ebook_only',
    )
    if hash_selected:
        if not _database_service.create_book_with_kosync_claim(new_book, user_id):
            return
    else:
        _database_service.save_book(new_book)
        _database_service.link_kosync_document(doc_hash_val, book_id)
    _database_service.dismiss_suggestion(doc_hash_val, user_id=user_id)
    if not hash_selected and user_id is not None:
        _database_service.link_user_book(user_id, book_id)
        if ebook_source == "BookOrbit":
            _database_service.set_user_bookorbit_link(user_id, book_id, ebook_id=ebook_source_id)
    if _manager:
        _manager.run_sync_for_all_users(target_abs_id=book_id)


# ---------------- KOSync Document Management API ----------------

def _suppress_empty_progress_response(doc_id: str, percentage: float, progress: Optional[str]):
    safe_progress = progress.strip() if isinstance(progress, str) else ""
    if percentage > 0 and not safe_progress:
        logger.warning(
            "KOSync: Suppressing response for '%s' - percentage %.2f%% but no locator available. Returning 404 to prevent page-0 reset.",
            doc_id,
            percentage * 100.0,
        )
        return jsonify({"message": "Document not found on server"}), 404
    return None

@kosync_admin_bp.route('/api/kosync-documents', methods=['GET'])
def api_get_kosync_documents():
    """Get all KOSync documents with their link status.
    Optional query param ?user_id= to scope results to a specific user
    (only reachable by admins via _ADMIN_ONLY_ENDPOINTS; when omitted returns all)."""
    user_id = request.args.get('user_id', type=int)
    docs = _database_service.get_all_kosync_documents(user_id=user_id)
    result = []
    for doc in docs:
        linked_book = None
        if doc.linked_abs_id:
            linked_book = _database_service.get_book(doc.linked_abs_id)

        result.append({
            'document_hash': doc.document_hash,
            'progress': doc.progress,
            'percentage': float(doc.percentage) if doc.percentage else 0,
            'device': doc.device,
            'device_id': doc.device_id,
            'timestamp': doc.timestamp.isoformat() if doc.timestamp else None,
            'first_seen': doc.first_seen.isoformat() if doc.first_seen else None,
            'last_updated': doc.last_updated.isoformat() if doc.last_updated else None,
            'linked_abs_id': doc.linked_abs_id,
            'linked_book_title': linked_book.abs_title if linked_book else None
        })

    return jsonify({
        'documents': result,
        'total': len(result),
        'linked': sum(1 for d in result if d['linked_abs_id']),
        'unlinked': sum(1 for d in result if not d['linked_abs_id'])
    })


@kosync_admin_bp.route('/api/kosync-documents/<doc_hash>/link', methods=['POST'])
def api_link_kosync_document(doc_hash):
    """Link a KOSync document to an ABS book."""
    data = request.json
    if not data or 'abs_id' not in data:
        return jsonify({'error': 'Missing abs_id'}), 400

    abs_id = data['abs_id']

    book = _database_service.get_book(abs_id)
    if not book:
        return jsonify({'error': 'Book not found'}), 404

    doc = _database_service.get_kosync_document(doc_hash)
    if not doc:
        return jsonify({'error': 'KOSync document not found'}), 404

    success = _database_service.link_kosync_document(doc_hash, abs_id)
    if success:
        # Always update the book's KoSync ID to match the link.
        # This handles cases where the book had a "wrong" hash (e.g. from Storyteller artifact)
        # and we want to align it with the actual device hash.
        current_id = book.kosync_doc_id
        if current_id != doc_hash:
            logger.info(f"🔗 Updating Book {book.abs_title} KOSync ID: {current_id} -> {doc_hash}")
            book.kosync_doc_id = doc_hash
            _database_service.save_book(book)
        elif not current_id:
            book.kosync_doc_id = doc_hash
            _database_service.save_book(book)

        # Cleanup: Dismiss any pending suggestion for this document since it's now linked
        _database_service.dismiss_suggestion(doc_hash)

        return jsonify({'success': True, 'message': f'Linked to {book.abs_title}'})

    return jsonify({'error': 'Failed to link document'}), 500


@kosync_admin_bp.route('/api/kosync-documents/<doc_hash>/unlink', methods=['POST'])
def api_unlink_kosync_document(doc_hash):
    """Remove the ABS book link from a KOSync document."""
    success = _database_service.unlink_kosync_document(doc_hash)
    if success:
        # Cleanup cached EPUB for this hash
        _cleanup_cache_for_hash(doc_hash)
        return jsonify({'success': True, 'message': 'Document unlinked'})
    return jsonify({'error': 'Document not found'}), 404


@kosync_admin_bp.route('/api/kosync-documents/<doc_hash>', methods=['DELETE'])
def api_delete_kosync_document(doc_hash):
    """Delete a KOSync document."""
    success = _database_service.delete_kosync_document(doc_hash)
    if success:
        # Cleanup cached EPUB for this hash
        _cleanup_cache_for_hash(doc_hash)
        return jsonify({'success': True, 'message': 'Document deleted'})
    return jsonify({'error': 'Document not found'}), 404


def _cleanup_cache_for_hash(doc_hash):
    """Delete cached EPUB file for a document."""
    try:
        # Identify filename from DB
        doc = _database_service.get_kosync_document(doc_hash)
        filename = doc.filename if doc else None
        
        # Fallback: check linked book
        if not filename and doc and doc.linked_abs_id:
            book = _database_service.get_book(doc.linked_abs_id)
            if book:
                filename = book.original_ebook_filename or book.ebook_filename

        if filename:
            # Delete file if in epub_cache
            if _container:
                cache_dir = _container.data_dir() / "epub_cache"
                file_path = safe_cache_path(cache_dir, filename)
                if file_path and file_path.exists():
                    try:
                        os.remove(file_path)
                        logger.info(f"🗑️ Deleted cached EPUB: {filename}")
                    except Exception as e:
                        logger.warning(f"⚠️ Failed to delete cached file '{filename}': {e}", exc_info=True)
        
        # Note: We don't delete the KosyncDocument record here, 
        # as it may contain important progress data. 
        # The filename/mtime/source fields just become stale or are cleared if unlinked.

    except Exception as e:
        logger.error(f"❌ Error cleaning up cache for '{doc_hash}': {e}", exc_info=True)
