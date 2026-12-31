"""BookOrbit API client.

BookOrbit (https://github.com/bookorbit/bookorbit) is a self-hosted ebook +
audiobook server (NestJS + Postgres). This client mirrors the role BookloreClient
plays for Grimmory: JWT auth, an in-memory book cache, filename/title resolution,
and ebook + audiobook progress read/write.

API quirks (verified against a live instance, see the `bookorbit-api` memo):
  * All percentages are 0–100 on the wire (we keep 0–1 fractions internally).
  * Login is throttled to 5 req/min, so the access token is cached for nearly its
    full 15-minute life and we never re-login on the hot path.
  * Book listing is `POST /api/v1/books/query` (no bare GET /books) with nested
    `pagination` and optional `q` search. List-row file stubs include id/format/role
    but omit filenames/paths, so per-book detail (`GET /api/v1/books/:id`) resolves
    the primary file id, filename and duration. Detail is cached per book id.
  * Current BookOrbit releases use revisioned audiobook manifests and
    `GET/PUT /api/v1/audiobooks/:id/playback-state`; older releases use
    `GET/PATCH /api/v1/books/:id/audio-progress`. Both are supported.
"""

import os
import hashlib
import json
import math
import re
import time
import unicodedata
import logging
import threading
import uuid
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Callable, Optional
from difflib import SequenceMatcher
from urllib.parse import quote, urlencode

import requests

from src.sync_clients.sync_client_interface import LocatorResult
from src.utils.file_transfers import (
    IncompleteTransferError,
    response_declares_size,
    stream_response_to_path,
    fingerprint_response,
)
from src.utils.logging_utils import get_persistent_condition_logger, sanitize_log_data
from src.utils.progress_metadata import parse_service_timestamp
from src.utils.user_config import resolve_setting

logger = logging.getLogger(__name__)

_CACHE_TTL = 3600
_REFRESH_COOLDOWN = 300
_DETAIL_TTL = 3600
_INVALID_DISCOVERY_FILTER = "__no_valid_library_ids__"
_MANIFEST_VERSION_CHECK_SECONDS = 600
_MANIFEST_PAGE_SIZE = 200
_MANIFEST_MAX_PAGES = 10000
_manifest_refused_logins: set[tuple] = set()
_manifest_refused_lock = threading.Lock()
# (server, user, key) -> monotonic time before which a refused KOReader login is not sent again.
# BookOrbit locks a login out for a minute after 5 failures (3.14).
_koreader_refused_until: dict[tuple, float] = {}
_koreader_refused_lock = threading.Lock()
_KOREADER_REFUSED_RETRY_SECONDS = 900
_KOREADER_LOCKED_RETRY_SECONDS = 60
# Login is throttled to 5/min; the JWT lives 15 min. Cache it for 14 min so a
# normal poll cadence never re-logs-in, and refresh just ahead of expiry.
_TOKEN_MAX_AGE = 840
_LOGIN_RETRY_COOLDOWN = 60
_SESSION_POOL_SIZE = 32
# A proxy blip (502) or dropped connection must not cost a book its CTC alignment.
_DOWNLOAD_ATTEMPTS = 3
_DOWNLOAD_RETRY_SECONDS = 5
_EBOOK_FORMATS = {"epub", "kepub", "pdf", "cbz", "cbr", "cb7", "mobi", "azw3", "azw", "fb2"}
_AUDIO_FORMATS = {"m4b", "mp3", "m4a", "opus", "ogg", "flac", "aax", "aac"}
# Which cached light-info id a kind-specific lookup may fall back to.
_KIND_FILE_ID_KEYS = {"ebook": "ebookFileId", "audiobook": "audioFileId"}
_MAX_FILENAME_QUERIES = 6
# How far from our session's end to look for one BookOrbit already logged, and how
# much progress overlap counts as "the same reading" (#424). The window is generous
# because BookOrbit stamps its session when the reader flushes it while ours is
# backdated from the poll that noticed the movement; the progress overlap, not the
# timestamp, is what actually identifies the duplicate.
_SESSION_DEDUPE_WINDOW_SECONDS = 7200
_SESSION_OVERLAP_EPSILON_PCT = 0.05


class BookOrbitUploadError(Exception):
    """An upload into a BookOrbit book entry was refused or failed.

    ``kind`` is one of: 'name_conflict' (a file with that name is already in the
    entry's folder), 'duplicate' (identical bytes already attached), 'conflict'
    (another 409), 'too_large' (413 from BookOrbit or a proxy in front of it),
    'auth' (no token), 'failed' (anything else).
    """

    def __init__(self, kind: str, status_code: Optional[int], message: str) -> None:
        super().__init__(message)
        self.kind = kind
        self.status_code = status_code
        self.message = message


class _MultipartFileBody:
    """A one-file multipart/form-data body read from disk in chunks.

    ``requests`` builds ``files=`` bodies in memory; read-along EPUBs run to
    hundreds of MB. ``__len__`` gives requests an exact Content-Length.
    """

    def __init__(self, field: str, filename: str, content_type: str, fh) -> None:
        self.boundary = uuid.uuid4().hex
        quoted = filename.replace("\\", "\\\\").replace('"', '\\"')
        crlf = "\r\n"
        self._head = (
            f"--{self.boundary}{crlf}"
            f"Content-Disposition: form-data; name=\"{field}\"; filename=\"{quoted}\"{crlf}"
            f"Content-Type: {content_type}{crlf}{crlf}"
        ).encode("utf-8")
        self._tail = f"{crlf}--{self.boundary}--{crlf}".encode("utf-8")
        self._fh = fh
        self._size = os.fstat(fh.fileno()).st_size
        self._parts = [self._head, None, self._tail]

    def __len__(self) -> int:
        return len(self._head) + self._size + len(self._tail)

    def read(self, size: int = -1) -> bytes:
        while self._parts:
            part = self._parts[0]
            if part is None:
                chunk = self._fh.read(size if size and size > 0 else 1 << 20)
                if chunk:
                    return chunk
                self._parts.pop(0)
                continue
            if size is None or size < 0 or size >= len(part):
                self._parts.pop(0)
            else:
                self._parts[0] = part[size:]
                part = part[:size]
            if part:
                return part
        return b""


class BookOrbitHashUnresolved(RuntimeError):
    """Reachable BookOrbit evidence is ambiguous or insufficient to link a hash."""


class BookOrbitClient:
    def __init__(self, ollama_client=None, credentials: dict = None):
        self.ollama_client = ollama_client
        self._creds = credentials  # multi-user: per-user BOOKORBIT_* overrides
        self._token: Optional[str] = None
        self._token_timestamp: float = 0
        self._token_lock = threading.Lock()
        self._login_retry_after: float = 0
        self._me_cache: Optional[tuple] = None  # (login identity, BookOrbit user id)

        self._book_cache: dict = {}        # id -> light book info
        self._filename_index: dict = {}    # filename.lower() -> id (lazily filled)
        self._hash_index: dict = {}        # current hash -> set of (book id, file id)
        self._hash_files: dict = {}        # book id -> file metadata
        self._manifest_lock = threading.Lock()
        self._manifest_identity: Optional[tuple] = None
        self._manifest_index: Optional[dict] = None
        self._manifest_version: Optional[str] = None
        self._manifest_checked_at: float = 0
        self._manifest_valid = False
        # Memoized LLM rescue verdicts (query -> book id or None); never feeds
        # _filename_index, which is reserved for filename-confirmed matches.
        self._llm_match_cache: dict = {}
        self._unknown_discovery_libraries: set = set()
        self._detail_cache: dict = {}      # id -> (timestamp, detail dict)
        self._audiobook_api: Optional[str] = None
        self._reading_progress_api: Optional[bool] = None
        self._audiobook_manifests: dict = {}
        self._audiobook_playback_states: dict = {}
        self._cache_timestamp: float = 0
        self._cache_lock = threading.RLock()
        self._last_ebook_write_local = threading.local()
        self._refresh_lock = threading.Lock()
        self._last_refresh_failed: bool = False
        self._last_refresh_attempt: float = 0

        self.session = requests.Session()
        # Pages such as Suggestions load many BookOrbit covers at once through this
        # session (65 at once was seen). Requests past the pool size wait for a free
        # connection instead of opening an extra one that urllib3 then discards with
        # a "Connection pool is full" warning. Every request here has a timeout and
        # releases its connection, so a wait is always short.
        _adapter = requests.adapters.HTTPAdapter(
            pool_connections=_SESSION_POOL_SIZE, pool_maxsize=_SESSION_POOL_SIZE,
            pool_block=True,
        )
        self.session.mount("http://", _adapter)
        self.session.mount("https://", _adapter)

    # ------------------------------------------------------------------
    # Configuration helpers
    # ------------------------------------------------------------------

    def _get_base_url(self) -> str:
        raw = resolve_setting(self._creds, "BOOKORBIT_SERVER", "").rstrip("/")
        if raw and not raw.lower().startswith(("http://", "https://")):
            raw = f"http://{raw}"
        return raw

    def _get_username(self) -> str:
        return resolve_setting(self._creds, "BOOKORBIT_USER", "")

    def _get_password(self) -> str:
        return resolve_setting(self._creds, "BOOKORBIT_PASSWORD", "")

    def _get_api_key(self) -> str:
        """BookOrbit 3.8+ API key; when set it replaces the username/password login."""
        return str(resolve_setting(self._creds, "BOOKORBIT_API_KEY", "") or "").strip()

    def is_configured(self) -> bool:
        if str(resolve_setting(self._creds, "BOOKORBIT_ENABLED", "")).lower() == "false":
            return False
        has_login = self._get_api_key() or (self._get_username() and self._get_password())
        return bool(self._get_base_url() and has_login)

    # ------------------------------------------------------------------
    # Auth
    # ------------------------------------------------------------------

    def _token_is_fresh(self) -> bool:
        return bool(self._token) and (time.time() - self._token_timestamp) < _TOKEN_MAX_AGE

    def _get_fresh_token(self) -> Optional[str]:
        # BookOrbit accepts an API key as the Bearer token, so no login is needed.
        api_key = self._get_api_key()
        if api_key:
            return api_key
        if self._token_is_fresh():
            return self._token
        if time.time() < self._login_retry_after:
            return self._token
        base_url = self._get_base_url()
        username = self._get_username()
        password = self._get_password()
        if not all([base_url, username, password]):
            return None
        with self._token_lock:
            if self._token_is_fresh():
                return self._token
            if time.time() < self._login_retry_after:
                return self._token
            try:
                resp = self.session.post(
                    f"{base_url}/api/v1/auth/login",
                    json={"username": username, "password": password},
                    timeout=10,
                )
                if resp.status_code == 200:
                    data = resp.json()
                    if isinstance(data, dict):
                        token = data.get("accessToken") or data.get("token")
                        if token:
                            self._token = token
                            self._token_timestamp = time.time()
                            self._login_retry_after = 0
                            return self._token
                self._login_retry_after = time.time() + _LOGIN_RETRY_COOLDOWN
                if resp.status_code == 429:
                    if self._token:
                        logger.warning(
                            "BookOrbit login throttled (429); reusing stale cached token"
                        )
                        return self._token
                    logger.warning(
                        "BookOrbit login throttled (429); no cached token available"
                    )
                else:
                    logger.error("BookOrbit login failed: %s", resp.status_code)
            except Exception as exc:
                self._login_retry_after = time.time() + _LOGIN_RETRY_COOLDOWN
                logger.error("BookOrbit login error: %s", exc, exc_info=True)
        return self._token

    # ------------------------------------------------------------------
    # HTTP helpers
    # ------------------------------------------------------------------

    def _make_request(self, method: str, endpoint: str, json_data=None, *, timeout=None, stream: bool = False):
        token = self._get_fresh_token()
        if not token:
            return None
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        url = f"{self._get_base_url()}{endpoint}"
        try:
            resp = self._dispatch(method, url, headers, json_data, timeout=timeout, stream=stream)
            if resp is not None and self._get_api_key():
                # Retrying a refused key only feeds BookOrbit's per-IP failure limiter.
                conditions = get_persistent_condition_logger()
                key = f"bookorbit_api_key_refused:{self._get_base_url()}"
                if resp.status_code == 401:
                    conditions.warn(
                        logger, key,
                        "BookOrbit API key refused (401) — revoked, expired, or API keys turned off on the server",
                    )
                else:
                    conditions.resolve(logger, key, "BookOrbit API key accepted again")
                return resp
            if resp is not None and resp.status_code == 401:
                if stream:
                    close_fn = getattr(resp, "close", None)
                    if callable(close_fn):
                        close_fn()
                with self._token_lock:
                    self._token = None
                    self._token_timestamp = 0
                token = self._get_fresh_token()
                if not token:
                    return None
                headers["Authorization"] = f"Bearer {token}"
                resp = self._dispatch(method, url, headers, json_data, timeout=timeout, stream=stream)
            return resp
        except Exception as exc:
            logger.error("BookOrbit request failed (%s %s): %s", method, endpoint, exc, exc_info=True)
            return None

    def _dispatch(self, method: str, url: str, headers: dict, json_data, *, timeout=None, stream: bool = False):
        m = method.upper()
        if m == "GET":
            return self.session.get(url, headers=headers, timeout=timeout or 15, stream=stream)
        if m == "POST":
            return self.session.post(url, headers=headers, json=json_data, timeout=timeout or 20)
        if m == "PUT":
            return self.session.put(url, headers=headers, json=json_data, timeout=timeout or 15)
        if m == "PATCH":
            return self.session.patch(url, headers=headers, json=json_data, timeout=timeout or 15)
        if m == "DELETE":
            return self.session.delete(url, headers=headers, json=json_data, timeout=timeout or 15)
        return None

    @staticmethod
    def _parse_json(resp) -> Optional[object]:
        try:
            return resp.json()
        except Exception:
            return None

    # ------------------------------------------------------------------
    # Connection check
    # ------------------------------------------------------------------

    MAX_EBOOK_MEMORY_BYTES = 100 * 1024 * 1024  # 100 MiB cap for in-memory download_book()

    @staticmethod
    def _safe_path_segment(value) -> Optional[str]:
        """Validate and percent-encode an API path segment, rejecting path traversal or query/fragment chars."""
        if isinstance(value, bool) or not isinstance(value, (int, str)):
            return None
        raw = str(value)
        if any(ord(ch) < 0x20 or 0x7F <= ord(ch) <= 0x9F for ch in raw):
            return None
        s = raw.strip()
        if (
            not s
            or s == "."
            or ".." in s
            or "%" in s
            or any(ch in ("/", "\\", "?", "#") or ch.isspace() for ch in s)
        ):
            return None
        return quote(s, safe="")

    @staticmethod
    def _coerce_int_id(value) -> Optional[int]:
        """Strictly parse a non-boolean integer ID, returning None on invalid input."""
        if isinstance(value, bool) or value is None:
            return None
        if isinstance(value, int):
            return value
        if isinstance(value, str):
            s = value.strip()
            if s.isascii() and s.isdigit():
                return int(s)
        return None

    @staticmethod
    def _coerce_limit(limit, default: int = 100) -> int:
        """Coerce a positive integer query limit safely, falling back to default."""
        parsed = BookOrbitClient._coerce_int_id(limit)
        if parsed is None or parsed < 1:
            return default
        return parsed

    @staticmethod
    def _normalize_book_id(book_id):
        """Normalize numeric string book IDs (e.g. '42' -> 42) so cache lookups match JSON int keys."""
        if isinstance(book_id, str):
            stripped = book_id.strip()
            if stripped.isascii() and stripped.isdigit():
                return int(stripped)
        return book_id

    def check_connection(self) -> bool:
        if not self.is_configured():
            return False
        if not self._get_fresh_token():
            logger.error("❌ BookOrbit connection failed: could not obtain auth token")
            return False
        if self._get_api_key():
            resp = self._make_request("GET", "/api/v1/auth/me")
            if not resp or resp.status_code != 200:
                status = resp.status_code if resp is not None else "no response"
                logger.error("❌ BookOrbit API key connection probe failed: status=%s", status)
                return False
        logger.info("✅ Connected to BookOrbit at %s", self._get_base_url())
        return True

    # ------------------------------------------------------------------
    # Normalisation helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _normalize_string(s: str) -> str:
        if not s:
            return ""
        return re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", s).lower())

    @staticmethod
    def _format_authors(raw) -> str:
        if isinstance(raw, str):
            return raw.strip()
        if isinstance(raw, list):
            parts = []
            for a in raw:
                if isinstance(a, dict):
                    parts.append((a.get("name") or "").strip())
                elif isinstance(a, str):
                    parts.append(a.strip())
            return ", ".join(filter(None, parts))
        return ""

    @staticmethod
    def _classify_format(fmt: str) -> Optional[str]:
        f = (fmt or "").lower()
        if f in _AUDIO_FORMATS:
            return "audiobook"
        if f in _EBOOK_FORMATS:
            return "ebook"
        return None

    @staticmethod
    def _info_offers_kind(info: dict, kind: str) -> bool:
        """Whether a cached light-info entry offers `kind` ('ebook'|'audiobook').

        A book holding both an EPUB and an M4B is both kinds, so it lists each
        one in `kinds`; the single `kind` scalar only names the preferred one.
        Entries built without `kinds` fall back to that scalar.
        """
        if not isinstance(info, dict):
            return False
        kinds = info.get("kinds")
        if isinstance(kinds, (list, tuple, set)):
            return kind in kinds
        return info.get("kind") == kind

    @staticmethod
    def _edition_ids(book: dict, kind: str = "audiobook") -> list:
        """Ids of `kind` ('audiobook'|'ebook') editions BookOrbit groups with this card (v3.7+ `linked`); [] without it."""
        kind_formats = _AUDIO_FORMATS if kind == "audiobook" else _EBOOK_FORMATS
        linked = book.get("linked")
        members = linked.get("books") if isinstance(linked, dict) else None
        ids = []
        for member in members if isinstance(members, list) else []:
            if not isinstance(member, dict) or member.get("bookId") is None:
                continue
            formats = member.get("formats") if isinstance(member.get("formats"), list) else []
            if member.get("mediaKind") == kind or any(str(f).lower() in kind_formats for f in formats):
                ids.append(str(member["bookId"]))
        return ids

    def _cached_edition_audio_ids(self, raw: dict) -> list:
        """Audiobook editions of a non-list card (shelf, scroller), falling back to the list cache."""
        return self._edition_ids(raw) or (
            self.get_book_by_id(raw.get("id"), allow_refresh=False) or {}).get("editionAudioIds") or []

    def _card_language(self, raw: dict, detail: Optional[dict]) -> str:
        """Language of a non-list card (shelf, scroller): the card, its detail, then the list cache."""
        cached = self.get_book_by_id(raw.get("id"), allow_refresh=False) or {}
        return str(raw.get("language") or (detail or {}).get("language") or cached.get("language") or "").strip()

    def _build_light_info(self, book: dict) -> Optional[dict]:
        """Build a lightweight cache entry from a `/books/query` list row.

        Ebook selection shares the read path's primary-file preference. File
        ids remain kind-specific: a book-wide primary can be an audiobook and
        must never receive ebook progress (#417).
        """
        book_id = book.get("id")
        if book_id is None:
            return None
        ebook_file = self._primary_file(book, kind="ebook")
        audio_file = None
        for f in book.get("files") or []:
            if not isinstance(f, dict):
                continue
            fmt = (f.get("format") or "").lower()
            if audio_file is None and fmt in _AUDIO_FORMATS:
                audio_file = f
        kinds = []
        if ebook_file is not None:
            kinds.append("ebook")
        if audio_file is not None:
            kinds.append("audiobook")
        primary = ebook_file if ebook_file is not None else audio_file
        primary_format = (primary or {}).get("format")
        from src.utils.provider_ebook_files import ebook_files

        return {
            "id": book_id,
            "libraryId": book.get("libraryId"),
            "title": (book.get("title") or "").strip(),
            "subtitle": (book.get("subtitle") or "").strip(),
            "authors": self._format_authors(book.get("authors")),
            "language": str(book.get("language") or "").strip(),
            "isbn13": book.get("isbn13"),
            "seriesName": book.get("seriesName"),
            "seriesIndex": book.get("seriesIndex"),
            "seriesId": book.get("seriesId"),
            "seriesMemberships": book.get("seriesMemberships"),
            "ebookFileId": (ebook_file or {}).get("id"),
            "ebookFormat": ((ebook_file or {}).get("format") or "").lower(),
            "ebookFilenames": [file["filename"] for file in ebook_files(book, "BookOrbit")],
            "audioFileId": (audio_file or {}).get("id"),
            "audioFormat": ((audio_file or {}).get("format") or "").lower(),
            "kinds": kinds,
            "primaryFileId": (primary or {}).get("id"),
            "primaryFormat": (primary_format or "").lower(),
            "kind": self._classify_format(primary_format),
            "editionAudioIds": self._edition_ids(book),
            "editionEbookIds": self._edition_ids(book, "ebook"),
        }

    # ------------------------------------------------------------------
    # Book cache (paginated POST /books/query)
    # ------------------------------------------------------------------

    @property
    def catalog_complete(self) -> bool:
        """Whether a complete provider listing has been cached successfully."""
        return self._cache_timestamp > 0 and not self._last_refresh_failed

    def _is_refresh_on_cooldown(self) -> bool:
        return self._last_refresh_failed and (
            time.time() - self._last_refresh_attempt < _REFRESH_COOLDOWN
        )

    def _refresh_book_cache(self) -> bool:
        if not self.is_configured():
            return False
        if not self._refresh_lock.acquire(blocking=False):
            return True
        self._last_refresh_attempt = time.time()
        try:
            new_cache: dict = {}
            page = 0
            # /books/query expects pagination NESTED under "pagination" (the
            # server reads query.pagination.page/size; a flat {page,size} is
            # ignored and always returns page 0). offset = page*size.
            size = 200
            max_pages = 2000  # safety against a bad/zero total
            total = None
            partial = False
            while page < max_pages:
                resp = self._make_request(
                    "POST", "/api/v1/books/query", {"pagination": {"page": page, "size": size}}
                )
                # POST /books/query returns 201 Created (not 200).
                if not resp or resp.status_code not in (200, 201):
                    self._last_refresh_failed = True
                    return False
                data = self._parse_json(resp)
                if not isinstance(data, dict):
                    self._last_refresh_failed = True
                    return False
                page_total = data.get("total")
                items = data.get("items") or []
                if (
                    isinstance(page_total, bool)
                    or not isinstance(page_total, int)
                    or page_total < 0
                    or not isinstance(items, list)
                    or (page_total == 0 and items)
                ):
                    self._last_refresh_failed = True
                    logger.warning("BookOrbit: book listing returned inconsistent pagination metadata")
                    return False
                if total is not None and page_total != total:
                    logger.warning("BookOrbit: book listing returned inconsistent pagination metadata")
                    partial = True
                    break
                total = page_total
                for raw in items:
                    if not isinstance(raw, dict):
                        continue
                    info = self._build_light_info(raw)
                    if info:
                        new_cache[self._normalize_book_id(info["id"])] = info
                if len(new_cache) > total:
                    logger.warning("BookOrbit: book listing contained more books than its reported total")
                    partial = True
                    break
                page += 1
                if len(new_cache) >= total:
                    break
                if not items or len(items) < size:
                    if len(new_cache) < total:
                        logger.warning("BookOrbit: book listing ended before all %d books were loaded", total)
                        partial = True
                    break
            else:
                logger.warning("BookOrbit: book listing reached page cap (%d) before completion", max_pages)
                partial = True

            if partial:
                # Keep the last complete snapshot; a cold cache takes the partial listing so sync
                # lookups work, and the catalog stays incomplete until a full listing succeeds.
                self._last_refresh_failed = True
                if not self._book_cache:
                    with self._cache_lock:
                        self._book_cache = new_cache
                        self._llm_match_cache = {}
                return False

            with self._cache_lock:
                self._book_cache = new_cache
                self._llm_match_cache = {}
                self._cache_timestamp = time.time()

            logger.info("📚 BookOrbit: Loaded %d books", len(new_cache))
            self._last_refresh_failed = False
            return True
        finally:
            self._refresh_lock.release()

    def _ensure_cache(self) -> None:
        if not self._book_cache and not self._is_refresh_on_cooldown():
            self._refresh_book_cache()
        elif (
            time.time() - self._cache_timestamp > _CACHE_TTL
            and not self._is_refresh_on_cooldown()
        ):
            self._refresh_book_cache()

    def book_cache_snapshot(self) -> tuple[list, bool]:
        """The cached book listing and whether it is past its TTL, with no network call."""
        with self._cache_lock:
            books = list(self._book_cache.values())
        return books, time.time() - self._cache_timestamp > _CACHE_TTL

    def get_all_books(self, force_refresh: bool = False) -> list:
        if force_refresh:
            self._refresh_book_cache()
        else:
            self._ensure_cache()
        with self._cache_lock:
            return list(self._book_cache.values())

    def clear_and_refresh(self) -> bool:
        with self._cache_lock:
            self._book_cache = {}
            self._filename_index = {}
            self._hash_index.clear()
            self._hash_files.clear()
            self._detail_cache = {}
            self._audiobook_manifests = {}
            self._audiobook_playback_states = {}
            self._cache_timestamp = 0
        self._last_refresh_failed = False
        return self._refresh_book_cache()

    def discovery_library_ids(self) -> set[str]:
        """Resolve the reader's new-book library filter for this call."""
        raw = str(resolve_setting(self._creds, "BOOKORBIT_LIBRARY_ID", "") or "")
        ids = set()
        invalid = False
        for value in raw.split(","):
            value = value.strip()
            if not value:
                continue
            if value.isascii() and value.isdecimal() and value.lstrip("0"):
                ids.add(value.lstrip("0"))
            else:
                invalid = True
        if invalid:
            logger.debug("BookOrbit: ignoring invalid discovery library IDs")
        if raw.strip() and not ids:
            scope = self._creds or {}
            reader = str(scope.get("BOOKORBIT_USER") or scope.get("BOOKORBIT_API_KEY")
                         or scope.get("BOOKORBIT_KOSYNC_OWNER") or "default")
            identity = hashlib.sha256((reader + ":" + raw.strip()).encode("utf-8")).hexdigest()[:20]
            get_persistent_condition_logger().warn(
                logger, f"bookorbit_invalid_library_filter:{identity}",
                "BookOrbit discovery library filter has no valid IDs; excluding all new books",
                every=1000000000,
            )
            return {_INVALID_DISCOVERY_FILTER}
        return ids

    def _discovery_library_allows(self, book: dict, ids: set[str],
                                  detail: Optional[dict] = None) -> bool:
        if not ids:
            return True
        library = book.get("libraryId")
        if library is None and detail is not None:
            library = detail.get("libraryId")
        if library is None and detail is None:
            # The bulk catalog must not fetch one detail per entry. Reuse only
            # an already cached detail when the list card omitted the ID.
            with self._cache_lock:
                cached = self._detail_cache.get(book.get("id")) or self._detail_cache.get(str(book.get("id")))
            if cached and time.time() - cached[0] < _DETAIL_TTL:
                library = cached[1].get("libraryId")
        library = str(library) if library is not None else ""
        if not (library.isascii() and library.isdecimal() and library.lstrip("0")):
            book_id = str(book.get("id"))
            with self._cache_lock:
                if book_id not in self._unknown_discovery_libraries:
                    self._unknown_discovery_libraries.add(book_id)
                    logger.debug("BookOrbit: discovery excluded book %s with unknown library ID", book_id)
            return False
        return library.lstrip("0") in ids

    def discovery_book_library_status(self, book_id: object, *,
                                      cached: Optional[dict] = None,
                                      fresh: bool = True) -> str:
        """Return allowed, outside, or unavailable for a new BookOrbit mapping.

        A failed detail read is not evidence that the book left the filter.
        Scan/catalog metadata is preferred for bulk selections.
        """
        ids = self.discovery_library_ids()
        if not ids:
            return "allowed"
        ids = set(ids) - {_INVALID_DISCOVERY_FILTER}
        for setting in ("BOOKORBIT_REQUEST_LIBRARY_EBOOK", "BOOKORBIT_REQUEST_LIBRARY_AUDIOBOOK"):
            raw = str(resolve_setting(self._creds, setting, "") or "").strip()
            if raw.isascii() and raw.isdecimal() and raw.lstrip("0"):
                ids.add(raw.lstrip("0"))
        if not ids:
            return "outside"
        key = str(book_id or "")
        if not key.isascii() or not key.isdecimal() or not key.lstrip("0"):
            return "unavailable"
        detail = cached if isinstance(cached, dict) else None
        try:
            if detail is None and not fresh:
                with self._cache_lock:
                    detail = self._book_cache.get(int(key)) or self._book_cache.get(key)
                if not detail or detail.get("libraryId") is None:
                    detail = self.get_book_detail(book_id)
            elif detail is None:
                detail = self.get_book_detail(book_id, force=True, fresh_only=True)
        except Exception:
            logger.warning("BookOrbit discovery library verification failed for book %s",
                           key, exc_info=True)
            return "unavailable"
        if not isinstance(detail, dict) or (
                detail.get("id") is not None and str(detail["id"]) != key):
            return "unavailable"
        library = str(detail.get("libraryId") or "").strip()
        if not library.isascii() or not library.isdecimal() or not library.lstrip("0"):
            return "unavailable"
        return "allowed" if library.lstrip("0") in ids else "outside"

    def discovery_book_allowed(self, book_id: object) -> bool:
        """Recheck new mappings using fresh provider library information."""
        return self.discovery_book_library_status(book_id) == "allowed"

    def _enrich_ebook(self, book_id, light: dict) -> Optional[dict]:
        """Resolve an ebook's primary filename (via cached detail) for candidate use.
        Returns normalized metadata for a picker candidate.
        """
        detail = self.get_book_detail(book_id)
        if not detail:
            return None
        pf = self._primary_file(detail, kind="ebook")
        filename = (pf or {}).get("filename")
        if not filename:
            return None
        subtitle = (detail.get("subtitle") or "").strip()
        series_name = ((light or {}).get("seriesName") or detail.get("seriesName") or "").strip()
        series_index = detail.get("seriesIndex")
        from src.utils.provider_ebook_files import ebook_files

        with self._cache_lock:
            cached = self._book_cache.get(self._normalize_book_id(book_id)) or {}
        return {
            "id": book_id,
            "title": (light or {}).get("title") or detail.get("title") or "",
            "authors": (light or {}).get("authors") or self._format_authors(detail.get("authors")),
            "language": str(
                detail.get("language") or (light or {}).get("language") or ""
            ).strip(),
            "fileName": filename,
            "ebookFilenames": [file["filename"] for file in ebook_files(detail, "BookOrbit")],
            "subtitle": subtitle,
            "seriesName": series_name,
            "seriesIndex": series_index,
            "editionAudioIds": cached.get("editionAudioIds") or [],
        }

    # BookOrbit's GET /books/search rejects limit > 20 with HTTP 400.
    _SEARCH_MAX_LIMIT = 20

    def _search_raw(self, query: str, limit: int = 20, *, strict: bool = False,
                    allow_full: bool = False) -> list:
        """BookOrbit metadata search. Uses GET /books/search?q=. POST /books/query
        supports a `q` field; the old `search` field is a no-op. Returns hit dicts
        shaped ``{id, title, authors, libraryId, libraryName, formats:[...]}`` (no filename)."""
        if not query:
            return []
        limit = max(1, min(int(limit), self._SEARCH_MAX_LIMIT))
        resp = self._make_request("GET", f"/api/v1/books/search?q={quote(query)}&limit={limit}")
        if not resp or resp.status_code != 200:
            if strict:
                raise RuntimeError("BookOrbit catalog search failed")
            return []
        data = self._parse_json(resp)
        if strict and not isinstance(data, list):
            raise RuntimeError("BookOrbit catalog search returned an invalid response")
        if strict and not allow_full and len(data) >= limit:
            raise BookOrbitHashUnresolved("BookOrbit catalog search may have reached its result limit")
        return data if isinstance(data, list) else []

    def _with_catalog_hits(self, hits: list, query: str, kind: str, limit: int, ids: set[str]) -> list:
        """``hits`` plus cached-listing books of ``kind`` a typed search matches, best first.

        BookOrbit's own search wants the words as one phrase from one field, so
        "author title number" finds nothing; the cached listing fills that gap.
        Typo matches count only when no book has every word as typed, so
        "trailer" does not also list every "A Thriller".
        """
        from src.utils.string_utils import catalog_search_score

        seen = {str(hit.get("id")) for hit in hits if isinstance(hit, dict)}
        if ids:
            hits = [hit for hit in hits if isinstance(hit, dict) and (hit.get("libraryId") is None or self._discovery_library_allows(hit, ids))]
            seen = {str(hit.get("id")) for hit in hits}
        books = [info for info in self.get_all_books() if self._info_offers_kind(info, kind)
                 and self._discovery_library_allows(info, ids)]

        def score(info: dict, typos: bool) -> float:
            return catalog_search_score(
                query, info.get("title"), info.get("subtitle"), info.get("authors"),
                info.get("seriesName"), info.get("seriesIndex"), isbn=info.get("isbn13"), typos=typos,
            )

        scored = [(s, info) for info in books if (s := score(info, False))]
        if not hits and not scored:
            scored = [(s, info) for info in books if (s := score(info, True))]
        scored = [(s, info) for s, info in scored if str(info.get("id")) not in seen]
        scored.sort(key=lambda pair: (-pair[0], pair[1].get("title") or ""))
        fmt_key = "ebookFormat" if kind == "ebook" else "audioFormat"
        return hits + [dict(info, formats=[info.get(fmt_key)]) for _score, info in scored[:limit]]

    @staticmethod
    def _hit_is_ebook(hit: dict) -> bool:
        return any(str(f).lower() in _EBOOK_FORMATS for f in (hit.get("formats") or []))

    @staticmethod
    def _hit_is_audiobook(hit: dict) -> bool:
        return any(str(f).lower() in _AUDIO_FORMATS for f in (hit.get("formats") or []))

    def search_any(self, search_term: str, limit: int = 20) -> list:
        """Metadata search across all formats (ebook + audiobook), no per-book
        detail enrichment. Used for fast "do I own this title?" availability checks.
        Returns raw hit dicts ``{id, title, authors, formats:[...]}``."""
        return self._search_raw(search_term, limit)

    def search_ebooks(self, search_term: str, limit: int = 20, *, strict: bool = False,
                      include_files: bool = False, fuzzy: bool = False,
                      library_filter: bool = True) -> list:
        """Targeted server-side ebook search for the manual-match picker.

        Mirrors BookloreClient.search_books: query BookOrbit's metadata search,
        keep ebook-format hits, and enrich just those few with their filename.
        Returns normalized metadata including language when BookOrbit supplies it.
        ``fuzzy`` (searches a person types only) adds word, typo and ISBN matches
        from the cached listing; it is ignored with ``strict``.
        """
        ids = self.discovery_library_ids() if library_filter else set()
        out = []
        hits = self._search_raw(search_term, limit, strict=True) if strict else self._search_raw(search_term, limit)
        if fuzzy and not strict:
            hits = self._with_catalog_hits(hits, search_term, "ebook", limit, ids)
        for hit in hits:
            if strict and (not isinstance(hit, dict) or not isinstance(hit.get("formats"), list)):
                raise RuntimeError("BookOrbit ebook search returned an invalid hit")
            if not isinstance(hit, dict) or not self._hit_is_ebook(hit):
                continue
            if strict and include_files and not any(
                str(fmt).lower() in {"epub", "kepub", "cbz"} for fmt in hit["formats"]
            ):
                continue
            if ids and hit.get("libraryId") is not None:
                library = str(hit["libraryId"])
                if strict and not (library.isascii() and library.isdecimal() and library.lstrip("0")):
                    raise RuntimeError("BookOrbit ebook search library could not be verified")
                if not self._discovery_library_allows(hit, ids):
                    continue
            detail = None
            if strict:
                if not hit.get("id"):
                    raise RuntimeError("BookOrbit ebook search result has no ID")
                detail = self.get_book_detail(hit.get("id"), strict=True)
                if not detail or (detail.get("id") is not None and str(detail["id"]) != str(hit.get("id"))):
                    raise RuntimeError("BookOrbit ebook search result could not be verified")
                if ids and hit.get("libraryId") is None:
                    library = str(detail.get("libraryId") or "")
                    if not (library.isascii() and library.isdecimal() and library.lstrip("0")):
                        raise RuntimeError("BookOrbit ebook search library could not be verified")
            if ids and hit.get("libraryId") is None and not self._discovery_library_allows(
                    hit, ids, detail if strict else self.get_book_detail(hit.get("id"))):
                continue
            enriched = self._enrich_ebook(
                hit.get("id"),
                {
                    "title": hit.get("title"),
                    "authors": self._format_authors(hit.get("authors")),
                    "language": hit.get("language"),
                    "seriesName": hit.get("seriesName"),
                },
            )
            if enriched:
                if include_files:
                    from src.utils.provider_ebook_files import ebook_files
                    files = ebook_files(detail if strict else self.get_book_detail(hit.get("id")), "BookOrbit")
                    if strict and not files:
                        raise RuntimeError("BookOrbit ebook search files could not be verified")
                    for file in files:
                        out.append(dict(enriched, fileName=file["filename"],
                                        sourceFileId=file["id"], ebookFileId=file["id"], primaryEbook=file["primary"]))
                else:
                    out.append(enriched)
            elif strict:
                raise RuntimeError("BookOrbit ebook search result could not be verified")
        return out

    def search_audiobooks(self, search_term: str, limit: int = 20, *, strict: bool = False,
                          fuzzy: bool = False, library_filter: bool = True) -> list:
        """Audiobook picker search: ``{id, title, authors, duration_seconds, num_files}``.

        With a query, runs the server-side metadata search, keeps audio-format
        hits, and enriches just those few with duration/track-count from the
        per-book detail. An empty query lists every cached audiobook WITHOUT
        detail enrichment (a detail call per book would hit the request
        throttle on a large library — mirrors get_all_ebooks). ``fuzzy`` works
        as in ``search_ebooks``.
        Returns dicts with keys: id, title, authors, duration_seconds, num_files,
        total_size_bytes, subtitle, language, seriesName, seriesIndex.
        """
        ids = self.discovery_library_ids() if library_filter else set()
        safe_term = str(search_term or "").strip()
        if not safe_term:
            return [
                {"id": info.get("id"), "title": info.get("title") or "",
                 "authors": info.get("authors") or "",
                 "subtitle": info.get("subtitle") or "",
                 "language": info.get("language") or "",
                 "seriesName": info.get("seriesName"),
                 "seriesIndex": info.get("seriesIndex"),
                 "seriesId": info.get("seriesId"),
                 "seriesMemberships": info.get("seriesMemberships"),
                 "audioFileId": info.get("audioFileId"),
                 "sourceFileId": info.get("audioFileId"),
                 "duration_seconds": None, "num_files": None}
                for info in self.get_all_books()
                if self._info_offers_kind(info, "audiobook") and self._discovery_library_allows(info, ids)
            ]

        out = []
        hits = self._search_raw(safe_term, limit, strict=True) if strict else self._search_raw(safe_term, limit)
        if fuzzy and not strict:
            hits = self._with_catalog_hits(hits, safe_term, "audiobook", limit, ids)
        for hit in hits:
            if not isinstance(hit, dict) or not self._hit_is_audiobook(hit):
                continue
            if hit.get("id") is None:
                continue
            if ids and hit.get("libraryId") is not None and not self._discovery_library_allows(hit, ids):
                continue
            if ids and hit.get("libraryId") is None and not self._discovery_library_allows(
                    hit, ids, self.get_book_detail(hit["id"])):
                continue
            info = self.get_audiobook_info(hit["id"]) or {}
            # Fetch subtitle/series from book detail (cached per book id)
            detail = self.get_book_detail(hit["id"]) or {}
            subtitle = (detail.get("subtitle") or "").strip()
            series_name = (hit.get("seriesName") or detail.get("seriesName") or "").strip()
            series_index = detail.get("seriesIndex")
            tracks = info.get("tracks") or []
            total_size = 0
            for t in tracks:
                try:
                    total_size += int(t.get("size_bytes") or 0)
                except (TypeError, ValueError):
                    continue
            out.append({
                "id": hit["id"],
                "title": hit.get("title") or "",
                "authors": self._format_authors(hit.get("authors")),
                "language": str(detail.get("language") or hit.get("language") or "").strip(),
                "duration_seconds": info.get("duration_seconds"),
                "num_files": len(tracks),
                "total_size_bytes": total_size,
                "subtitle": subtitle,
                "seriesName": series_name,
                "seriesIndex": series_index,
            })
        return out

    def get_all_ebooks(self, *, library_filter: bool = True) -> list:
        """Light ebook-kind candidates for the suggestions pool: ``{id, title,
        authors}`` straight from the book cache — NO per-book detail calls.

        BookOrbit's list API omits filenames and a detail call per book (~1000s)
        would be too expensive on a large library, so we deliberately skip filenames here.
        Matching only needs title+author; the real filename is resolved cheaply
        elsewhere (local /books index for the pool, or by id at apply time)."""
        ids = self.discovery_library_ids() if library_filter else set()
        out = []
        for info in self.get_all_books():
            if not self._info_offers_kind(info, "ebook") or not self._discovery_library_allows(info, ids):
                continue
            out.append({
                "id": info.get("id"),
                "title": info.get("title") or "",
                "authors": info.get("authors") or "",
                "language": info.get("language") or "",
                "seriesName": info.get("seriesName"),
                "seriesIndex": info.get("seriesIndex"),
                "seriesId": info.get("seriesId"),
                "seriesMemberships": info.get("seriesMemberships"),
                "ebookFileId": info.get("ebookFileId"),
                "ebookFormat": info.get("ebookFormat"),
                "sourceFileId": info.get("ebookFileId"),
                "fileName": None,
                "ebookFilenames": info.get("ebookFilenames") or [],
                "editionAudioIds": info.get("editionAudioIds") or [],
            })
        return out

    # ------------------------------------------------------------------
    # Book detail (resolves primary file id, filename, duration, chapters)
    # ------------------------------------------------------------------

    def get_book_detail(self, book_id, force: bool = False, fresh_only: bool = False,
                        *, strict: bool = False) -> Optional[dict]:
        """Book detail, TTL-cached. ``fresh_only`` returns None instead of a cached copy when the fetch fails.

        ``strict`` raises when the read fails, so None means only that BookOrbit answered 404.
        """
        safe_id = self._safe_path_segment(book_id)
        if safe_id is None:
            if book_id is not None:
                logger.warning("BookOrbit: rejected unsafe book_id %r in get_book_detail", book_id)
            return None
        with self._cache_lock:
            cached = self._detail_cache.get(self._normalize_book_id(book_id))
        if cached and not force and (time.time() - cached[0]) < _DETAIL_TTL:
            return cached[1]
        fallback = None if fresh_only else (cached[1] if cached else None)
        resp = self._make_request("GET", f"/api/v1/books/{safe_id}")
        if strict and (resp is None or resp.status_code not in (200, 404)):
            raise RuntimeError("BookOrbit book detail could not be read")
        if resp is None or resp.status_code != 200:
            if resp is not None and resp.status_code == 404:
                with self._cache_lock:
                    self._replace_ebook_hashes(book_id, [])
                    for key in list(self._detail_cache):
                        if str(key) == str(book_id):
                            self._detail_cache.pop(key, None)
            return None if strict else fallback
        detail = self._parse_json(resp)
        if not isinstance(detail, dict):
            if strict:
                raise RuntimeError("BookOrbit book detail returned an invalid response")
            return fallback
        with self._cache_lock:
            self._detail_cache[self._normalize_book_id(book_id)] = (time.time(), detail)
            if detail.get("id") is None or str(detail["id"]) == str(book_id):
                self._replace_ebook_hashes(book_id, self.ebook_hash_files(detail))
            else:
                self._replace_ebook_hashes(book_id, [])
            # Opportunistically index filenames we now know about.
            for f in detail.get("files") or []:
                if isinstance(f, dict) and f.get("filename"):
                    self._filename_index[f["filename"].lower()] = book_id
        return detail

    @staticmethod
    def ebook_hash_files(detail: dict) -> list[dict]:
        """Return safe ebook file identities and their current content hashes."""
        files = (detail.get("files") or []) if isinstance(detail, dict) else []
        result = []
        for f in files:
            if not isinstance(f, dict) or str(f.get("format") or "").lower() not in _EBOOK_FORMATS:
                continue
            file_id, name = f.get("id"), f.get("filename")
            if (not isinstance(file_id, (str, int)) or isinstance(file_id, bool)
                    or not str(file_id).isdigit() or not isinstance(name, str)
                    or not name or Path(name).name != name or chr(92) in name or name in (".", "..")):
                continue
            value = f.get("fileHash")
            identity = {"fileId": int(file_id), "filename": name,
                        "fileHash": value.lower() if isinstance(value, str) and value else None}
            version = f.get("contentVersion")
            if isinstance(version, str) and version:
                identity["contentVersion"] = version
            result.append(identity)
        return result

    def _replace_ebook_hashes(self, book_id, files: list[dict]) -> None:
        """Replace a book's hash entries while holding the cache lock."""
        book_id = str(book_id)
        for f in self._hash_files.pop(book_id, []):
            h = f["fileHash"]
            if h and h in self._hash_index:
                self._hash_index[h].discard((book_id, f["fileId"]))
                if not self._hash_index[h]:
                    del self._hash_index[h]
        if files:
            self._hash_files[book_id] = files
        for f in files:
            if f["fileHash"]:
                self._hash_index.setdefault(f["fileHash"], set()).add((book_id, f["fileId"]))

    def is_ebook_hash_ambiguous(self, doc_hash: str) -> bool:
        """Whether fetched details associate this hash with multiple books."""
        with self._cache_lock:
            h = doc_hash.lower()
            books = {str(bid) for bid, _ in self._hash_index.get(h, set())}
            books.update(str(bid) for bid, _ in (self._manifest_index or {}).get(h, set()))
            return len(books) > 1

    @staticmethod
    def _choose_hash_file(files: list[dict], filename: Optional[str] = None) -> Optional[dict]:
        if not files:
            return None
        name = Path(filename).name.lower() if filename else None
        return min(files, key=lambda f: (f["filename"].lower() != name, f["fileId"]))

    def find_ebook_by_hash(self, doc_hash: str, *, filename: Optional[str] = None) -> Optional[dict]:
        """Find a current content hash in this reader's already fetched details."""
        if not doc_hash:
            return None
        h = doc_hash.lower()
        with self._cache_lock:
            entries = self._hash_index.get(h, set())
            books = {bid for bid, _ in entries}
            if self.is_ebook_hash_ambiguous(h):
                logger.info("BookOrbit: content hash %s is ambiguous across books; not linking", h)
                return None
            if not books:
                return None
            bid = next(iter(books))
            selected = self._choose_hash_file(
                [f for f in self._hash_files[bid] if f["fileHash"] == h], filename,
            )
            return {"id": int(bid) if bid.isdigit() else bid,
                    "fileId": selected["fileId"], "filename": selected["filename"]} if selected else None

    def confirm_ebook_hash_match(self, match: dict, doc_hash: str, *,
                                 verify_missing_hash: Optional[Callable[[dict], bool]] = None) -> Optional[dict]:
        """Revalidate a candidate's exact file and visibility before persisting it."""
        if not match or match.get("id") is None or match.get("fileId") is None:
            return None
        if self.is_ebook_hash_ambiguous(doc_hash):
            return None
        bid = match["id"]
        detail = self.get_book_detail(bid, force=True, strict=True)
        if not detail or (detail.get("id") is not None and str(detail["id"]) != str(bid)):
            return None
        for f in self.ebook_hash_files(detail):
            if str(f["fileId"]) != str(match["fileId"]):
                continue
            if f["fileHash"] == doc_hash.lower():
                if not self.is_ebook_hash_ambiguous(doc_hash):
                    return {"id": bid, **f}
            elif not f["fileHash"] and "fileHash" in match and match["fileHash"] is None:
                candidate = {"id": bid, **f}
                if verify_missing_hash is not None and verify_missing_hash(candidate):
                    return candidate
        return None

    @staticmethod
    def _primary_file(detail: dict, kind: Optional[str] = None) -> Optional[dict]:
        files = detail.get("files") or []
        for f in files:
            if not isinstance(f, dict):
                continue
            fmt = (f.get("format") or "").lower()
            if kind == "ebook" and fmt not in _EBOOK_FORMATS:
                continue
            if kind == "audiobook" and fmt not in _AUDIO_FORMATS:
                continue
            if f.get("role") == "primary":
                return f
        # fall back: first matching-format file
        for f in files:
            if not isinstance(f, dict):
                continue
            fmt = (f.get("format") or "").lower()
            if kind == "ebook" and fmt in _EBOOK_FORMATS:
                return f
            if kind == "audiobook" and fmt in _AUDIO_FORMATS:
                return f
            if kind is None:
                return f
        return None

    # ------------------------------------------------------------------
    # Read-along progress sync (BookOrbit v3.0.0+)
    # ------------------------------------------------------------------

    def get_read_aloud_sync(self, book_id, force: bool = False, *, cached_only: bool = False) -> Optional[dict]:
        """BookOrbit's own read-along sync status for one book entry, or None.

        v3.0.0 added an internal audiobook<->EPUB progress sync that runs within a
        single book entry holding a media-overlay EPUB and audio files of matching
        duration. It fires from the very endpoints BookBridge writes to, so the
        bridge has to know when BookOrbit is already mirroring a position it just
        pushed. Reads off the TTL-cached detail payload, so it costs no extra
        request; a pre-v3 server reports no such block and yields None.

        ``force`` bypasses the detail cache -- needed right after triggering a
        library scan (:meth:`scan_library`), since the scan runs asynchronously
        and a caller polling for the result must see fresh data, not whatever
        was cached up to an hour ago.
        """
        if cached_only:
            keys = [book_id, str(book_id)]
            if str(book_id).isdigit():
                keys.append(int(book_id))
            with self._cache_lock:
                hits = [self._detail_cache[key] for key in keys if key in self._detail_cache]
            detail = max(hits, key=lambda entry: entry[0])[1] if hits else None
        else:
            detail = self.get_book_detail(book_id, force=force)
        if not isinstance(detail, dict):
            return None
        sync = detail.get("readAloudSync")
        return sync if isinstance(sync, dict) else None

    @staticmethod
    def read_aloud_sync_is_active(sync: Optional[dict]) -> bool:
        """Whether BookOrbit will mirror a write between this entry's formats.

        BookOrbit resolves the whole question itself and reports the verdict as
        `state`: 'enabled' only once the mode is on, a media-overlay EPUB exists,
        audio exists, and the durations agree within its own tolerance. Every
        other value - 'disabled', 'unavailable', or a pre-v3 payload carrying no
        block at all - means BookBridge remains the only writer.
        """
        if not isinstance(sync, dict):
            return False
        return str(sync.get("state") or "").strip().lower() == "enabled"

    def set_read_aloud_sync_mode(self, book_id, mode: str) -> bool:
        """Set BookOrbit's per-entry read-along sync mode ('auto' or 'disabled').

        Used only by the 'takeover' policy, which hands the mapping back to
        BookBridge. Invalidates the cached detail so the new mode is observed on
        the next read rather than an hour later.
        """
        if book_id is None:
            return False
        normalized = (mode or "").strip().lower()
        if normalized not in ("auto", "disabled"):
            logger.warning(
                "BookOrbit: refusing to set read-along sync mode to an unknown value %s",
                sanitize_log_data(mode),
            )
            return False
        safe_book_id = self._safe_path_segment(book_id)
        if not safe_book_id:
            return False
        resp = self._make_request(
            "PATCH", f"/api/v1/books/{safe_book_id}/read-aloud-sync", {"mode": normalized}
        )
        if not resp or resp.status_code not in (200, 204):
            status = resp.status_code if resp else "no response"
            logger.warning(
                "BookOrbit: could not set read-along sync mode for book %s: status=%s",
                book_id, status,
            )
            return False
        with self._cache_lock:
            self._detail_cache.pop(self._normalize_book_id(book_id), None)
        return True

    def reset_reading_state(self, book_id) -> bool:
        """Reset one entry to never-opened for this account, as BookOrbit's "Reset book" does.

        BookOrbit deletes the account's progress, audio position, sessions, page stats
        and reading history for the entry and sets its status back to unread.
        """
        safe_book_id = self._safe_path_segment(book_id)
        if not safe_book_id:
            return False
        # Fastify refuses an empty body sent as JSON, so send an empty object.
        resp = self._make_request("POST", f"/api/v1/books/{safe_book_id}/reset-reading-state", {})
        if not resp or resp.status_code not in (200, 201, 204):
            status = resp.status_code if resp else "no response"
            logger.warning(
                "BookOrbit: could not reset reading state for book %s: status=%s", book_id, status,
            )
            return False
        with self._cache_lock:
            self._detail_cache.pop(self._normalize_book_id(book_id), None)
        return True

    # ------------------------------------------------------------------
    # Libraries & scanning (used by read-along delivery, Phase 5)
    # ------------------------------------------------------------------

    def get_libraries(self) -> list:
        """All configured BookOrbit libraries, each with its ``folders`` list.

        Used to derive a library id from a filesystem folder when a book
        detail's own ``libraryId`` is unavailable. Not cached: called at most
        once per read-along delivery, unlike book detail/audiobook info which
        sit on the hot sync-cycle path.
        """
        resp = self._make_request("GET", "/api/v1/libraries")
        if not resp or resp.status_code != 200:
            status = resp.status_code if resp else "no response"
            logger.warning("BookOrbit: could not fetch libraries: status=%s", status)
            return []
        data = self._parse_json(resp)
        return data if isinstance(data, list) else []

    # ------------------------------------------------------------------
    # Book requests (ask BookOrbit to fetch a book it does not have)
    # ------------------------------------------------------------------

    @staticmethod
    def _request_work_fields(title: str, authors=None, isbn13: Optional[str] = None,
                             series_name: Optional[str] = None, series_index=None) -> dict:
        """Work fields for a request body: the title plus whichever optional ones are present."""
        body = {"title": title}
        if authors:
            body["authors"] = [authors] if isinstance(authors, str) else list(authors)
        if isbn13:
            body["isbn13"] = isbn13
        if series_name:
            body["seriesName"] = series_name
        if series_index not in (None, ""):
            body["seriesIndex"] = int(series_index)
        return body

    def _request_destination(self, media_kind: str) -> dict:
        """``{"targetLibraryId": n}`` from this account's request-library setting, else ``{}``.

        Without one BookOrbit files the book in its instance default for that medium,
        which on a shared server may be another reader's library.
        """
        key = {"ebook": "BOOKORBIT_REQUEST_LIBRARY_EBOOK",
               "audiobook": "BOOKORBIT_REQUEST_LIBRARY_AUDIOBOOK"}.get(media_kind)
        raw = str(resolve_setting(self._creds, key, "") or "").strip() if key else ""
        if not raw:
            return {}
        try:
            library_id = int(raw)
        except ValueError:
            logger.warning("BookOrbit: %s is not a library id; using BookOrbit's default library", key, exc_info=True)
            return {}
        return {"targetLibraryId": library_id} if library_id > 0 else {}

    def _request_json(self, method: str, endpoint: str, body=None, ok=(200, 201)) -> Optional[object]:
        """Call a book-requests route; the parsed JSON on success, None otherwise."""
        resp = self._make_request(method, endpoint, body)
        if resp is None or resp.status_code not in ok:
            if resp is not None and resp.status_code == 403:
                logger.debug("BookOrbit: %s %s refused (403): the account cannot request books", method, endpoint)
            else:
                logger.warning(
                    "BookOrbit: %s %s failed: status=%s", method, endpoint,
                    resp.status_code if resp is not None else "no response",
                )
            return None
        data = self._parse_json(resp)
        return data if data is not None else {}

    def set_personal_rating(self, book_id, rating: float) -> bool:
        """Set this account's own star rating on a book (``PATCH /books/:id/personal-rating``)."""
        safe_book_id = self._safe_path_segment(book_id)
        if not safe_book_id:
            return False
        endpoint = f"/api/v1/books/{safe_book_id}/personal-rating"
        resp = self._make_request("PATCH", endpoint, {"rating": rating})
        if resp is None or resp.status_code not in (200, 201, 204):
            logger.warning("BookOrbit: rating book %s failed: status=%s", book_id,
                           resp.status_code if resp is not None else "no response")
            return False
        return True

    def request_sources(self) -> Optional[object]:
        """Whether BookOrbit can search for requests; None when refused (403) or unreachable."""
        return self._request_json("GET", "/api/v1/book-requests/source-status", ok=(200,))

    def check_request_availability(self, items: list[dict]) -> Optional[list]:
        """Per item ``{ownedBookId, existingRequestId, ...}``, or None on failure."""
        data = self._request_json("POST", "/api/v1/book-requests/availability", {"items": items}, ok=(200,))
        if isinstance(data, dict):
            data = data.get("items")
        return data if isinstance(data, list) else None

    def create_request(self, title: str, media_kind: str, authors=None, isbn13: Optional[str] = None,
                       series_name: Optional[str] = None, series_index=None) -> Optional[dict]:
        """File one request; ``{request, subscribed}``.

        ``{"error": "refused", "status_code": n}`` when BookOrbit definitely rejected it
        (nothing was created); None when the outcome is unknown (no answer, 5xx, odd reply).
        """
        body = self._request_work_fields(title, authors, isbn13, series_name, series_index)
        body["mediaKind"] = media_kind
        body.update(self._request_destination(media_kind))
        resp = self._make_request("POST", "/api/v1/book-requests", body)
        if resp is not None and resp.status_code in (400, 401, 403, 404, 422):
            logger.warning("BookOrbit: POST /api/v1/book-requests refused: status=%s", resp.status_code)
            return {"error": "refused", "status_code": resp.status_code}
        if resp is None or resp.status_code not in (200, 201):
            logger.warning(
                "BookOrbit: POST /api/v1/book-requests failed: status=%s",
                resp.status_code if resp is not None else "no response",
            )
            return None
        data = self._parse_json(resp)
        return data if isinstance(data, dict) else ({} if data is None else None)

    def create_request_pair(self, title: str, authors=None, isbn13: Optional[str] = None,
                            series_name: Optional[str] = None, series_index=None) -> Optional[dict]:
        """File the ebook and audiobook together; ``{ebook, audiobook}`` results or None."""
        body = self._request_work_fields(title, authors, isbn13, series_name, series_index)
        body["ebook"] = self._request_destination("ebook")
        body["audiobook"] = self._request_destination("audiobook")
        data = self._request_json("POST", "/api/v1/book-requests/pairs", body)
        return data if isinstance(data, dict) else None

    def list_requests(self, status: Optional[str] = None, media_kind: Optional[str] = None,
                      page: int = 1, limit: int = 50) -> Optional[dict]:
        """The caller's requests as ``{items, total}``, or None on failure."""
        params = {"page": page, "limit": min(limit, 100)}
        if status:
            params["status"] = status
        if media_kind:
            params["mediaKind"] = media_kind
        data = self._request_json("GET", f"/api/v1/book-requests?{urlencode(params)}", ok=(200,))
        return data if isinstance(data, dict) else None

    def login_identity(self) -> tuple:
        """The server and account in use; a change means another reader or another library."""
        return (self._get_base_url(), self._get_api_key(), self._get_username(), self._get_password())

    def current_user_id(self) -> Optional[int]:
        """BookOrbit's own id for the account in use (cached per login), or None when it cannot be read."""
        identity = self.login_identity()
        if self._me_cache and self._me_cache[0] == identity:
            return self._me_cache[1]
        data = self._request_json("GET", "/api/v1/auth/me", ok=(200,))
        found = data.get("id") if isinstance(data, dict) else None
        if isinstance(found, bool) or not isinstance(found, int):
            return None
        self._me_cache = (identity, found)
        return found

    def get_request(self, request_id) -> Optional[dict]:
        """One request, or None when missing or unreachable."""
        safe_id = self._safe_path_segment(request_id)
        if not safe_id:
            return None
        data = self._request_json("GET", f"/api/v1/book-requests/{safe_id}", ok=(200,))
        return data if isinstance(data, dict) else None

    def cancel_request(self, request_id) -> bool:
        """Cancel a request; True when BookOrbit accepted it."""
        safe_id = self._safe_path_segment(request_id)
        if not safe_id:
            return False
        return self._request_json(
            "POST", f"/api/v1/book-requests/{safe_id}/cancel", ok=(200, 201, 204),
        ) is not None

    # ---- Release picking (book-request-fulfilment) ----------------------

    def _fulfilment_call(self, method: str, endpoint: str, body=None) -> tuple[Optional[object], Optional[str]]:
        """Call a fulfilment route; (parsed JSON, None) on success, else (None, error code).

        Codes: no_pick_permission (403), request_state_changed (404, or 400 for the request's state),
        no_destination_library (400 naming the destination library), already_picked (409), unreachable.
        """
        resp = self._make_request(method, endpoint, body)
        if resp is None:
            return None, "unreachable"
        status = resp.status_code
        if status in (200, 201):
            data = self._parse_json(resp)
            return (data if data is not None else {}), None
        message = ""
        if status == 400:
            parsed = self._parse_json(resp)
            message = str(parsed.get("message") if isinstance(parsed, dict) else "").lower()
        code = {403: "no_pick_permission", 404: "request_state_changed", 409: "already_picked"}.get(status)
        if status == 400:
            code = "no_destination_library" if "destination library" in message else "request_state_changed"
        logger.info("BookOrbit: %s %s refused (%s): %s", method, endpoint, status, code or "unexpected status")
        return None, code or "unreachable"

    def can_pick_releases(self) -> bool:
        """Whether the account may pick releases (the download-client list answers 200)."""
        resp = self._make_request("GET", "/api/v1/book-request-fulfilment/download-clients")
        return resp is not None and resp.status_code == 200

    def list_request_releases(self, request_id) -> tuple[Optional[dict], Optional[str]]:
        """The releases BookOrbit's indexers offer for one request: (result, None) or (None, error code)."""
        safe_id = self._safe_path_segment(request_id)
        if not safe_id:
            return None, "request_state_changed"
        data, error = self._fulfilment_call(
            "GET", f"/api/v1/book-request-fulfilment/{safe_id}/releases?refresh=false")
        return (data if isinstance(data, dict) else None), (error or (None if isinstance(data, dict) else "unreachable"))

    def grab_request_release(self, request_id, indexer_id: int, guid: str) -> tuple[Optional[dict], Optional[str]]:
        """Send one release to BookOrbit's download client: (updated request, None) or (None, error code)."""
        safe_id = self._safe_path_segment(request_id)
        if not safe_id:
            return None, "request_state_changed"
        data, error = self._fulfilment_call(
            "POST", f"/api/v1/book-request-fulfilment/{safe_id}/grab",
            {"indexerId": indexer_id, "releaseGuid": guid},
        )
        return (data if isinstance(data, dict) else None), (error or (None if isinstance(data, dict) else "unreachable"))

    def get_scan_scope(self) -> str:
        """Stable BookOrbit server identity for safely coalescing scan claims.

        Excludes URL userinfo and credentials; the destination library ID is
        stored separately. Different servers can both have library ID 7.
        """
        from urllib.parse import urlsplit

        url = urlsplit(self._get_base_url())
        if not url.scheme or not url.hostname:
            return ""
        host = url.hostname.casefold()
        netloc = f"[{host}]" if ":" in host else host
        try:
            port = url.port
        except ValueError:
            return ""
        if port:
            netloc += f":{port}"
        return f"{url.scheme.casefold()}://{netloc}{url.path.rstrip('/')}"

    @staticmethod
    def _valid_scan_library_id(library_id) -> Optional[int]:
        """Validate a text or integer library ID without accepting booleans or paths."""
        if isinstance(library_id, bool) or not str(library_id).isdigit():
            return None
        parsed = int(library_id)
        return parsed if parsed > 0 else None

    def get_scan_history(self, library_id, limit: int = 10) -> tuple[Optional[list], Optional[str]]:
        """Read verified scan operations for an accessible library (requires manage_libraries)."""
        library = self._valid_scan_library_id(library_id)
        if library is None:
            return None, "invalid_library"
        resp = self._make_request("GET", f"/api/v1/scanner/libraries/{library}/scan-history?limit={max(1, min(int(limit), 20))}")
        if resp is None:
            return None, "unreachable"
        if resp.status_code != 200:
            return None, {403: "scan_forbidden", 404: "library_unavailable"}.get(resp.status_code, "unreachable")
        payload = self._parse_json(resp)
        if not isinstance(payload, list) or any(
            not isinstance(entry, dict) or entry.get("id") is None or not entry.get("status")
            for entry in payload
        ):
            return None, "invalid_scan_history"
        return payload, None

    def start_library_scan_tracked(self, library_id) -> dict:
        """Ask BookOrbit to scan once; only a 202 with jobId proves acceptance.

        The caller must persist a claim before calling this non-idempotent operation.
        An ambiguous network or response failure must not be retried blindly.
        """
        library = self._valid_scan_library_id(library_id)
        if library is None:
            return {"state": "refused", "reason": "invalid_library", "job_id": None}
        resp = self._make_request("POST", f"/api/v1/scanner/libraries/{library}/scan")
        if resp is None:
            return {"state": "uncertain", "reason": "scan_acknowledgement_missing", "job_id": None}
        status = resp.status_code
        if status == 202:
            payload = self._parse_json(resp)
            job_id = payload.get("jobId") if isinstance(payload, dict) else None
            if isinstance(job_id, bool) or not str(job_id or "").isdigit() or int(job_id) <= 0:
                return {"state": "uncertain", "reason": "scan_job_id_missing", "job_id": None}
            return {"state": "accepted", "reason": None, "job_id": str(job_id)}
        if status == 409:
            return {"state": "conflict", "reason": "library_operation_conflict", "job_id": None}
        if status in (401, 403):
            return {"state": "refused", "reason": "scan_forbidden", "job_id": None}
        if status == 404:
            return {"state": "refused", "reason": "library_unavailable", "job_id": None}
        if status in (400, 422):
            return {"state": "refused", "reason": "invalid_scan_request", "job_id": None}
        return {"state": "uncertain", "reason": "scan_response_uncertain", "job_id": None}

    def scan_library(self, library_id: Optional[int]) -> bool:
        """Trigger a BookOrbit library scan so newly-written files get indexed.

        Fire-and-forget: BookOrbit runs the scan asynchronously and returns
        202 once the request is accepted, before the scan itself finishes.
        Returning ``True`` here confirms only that BookOrbit *accepted* the
        request -- a caller that needs to know the scan's actual outcome
        (e.g. whether a newly-placed file was indexed) must poll
        :meth:`get_book_detail` / :meth:`get_read_aloud_sync` with
        ``force=True`` afterward rather than trust this return value alone.
        """
        safe_library_id = self._safe_path_segment(library_id)
        if not safe_library_id:
            return False
        resp = self._make_request("POST", f"/api/v1/scanner/libraries/{safe_library_id}/scan")
        if not resp or resp.status_code not in (200, 202, 204):
            status = resp.status_code if resp else "no response"
            logger.warning(
                "BookOrbit: library scan request failed for library %s: status=%s",
                library_id, status,
            )
            return False
        return True

    def delete_book_file(self, file_id: Optional[int]) -> bool:
        """Remove a single file from a BookOrbit book entry (not the whole entry).

        Used to clean up a read-along EPUB this bridge generated without
        touching the rest of the entry (its real audio tracks, cover,
        metadata) -- unlike ``DELETE /api/v1/books``, which deletes the whole
        book. Invalidates no cache entry directly since the caller does not
        have the owning book id here; callers that immediately re-read detail
        for that book should pass ``force=True``.
        """
        safe_file_id = self._safe_path_segment(file_id)
        if not safe_file_id:
            return False
        resp = self._make_request("DELETE", f"/api/v1/books/files/{safe_file_id}")
        if not resp or resp.status_code not in (200, 204):
            status = resp.status_code if resp else "no response"
            logger.warning(
                "BookOrbit: could not delete file %s: status=%s", file_id, status,
            )
            return False
        return True

    def upload_book_file(self, book_id: int, file_path: Path, filename: str) -> dict:
        """Upload a file into a BookOrbit book entry (``POST /api/v1/books/{id}/files``).

        BookOrbit writes it into the entry's own folder and indexes it at once.
        Streams from disk. Returns the 201 body (with the new file ``id``);
        raises :class:`BookOrbitUploadError` otherwise.
        """
        safe_book_id = self._safe_path_segment(book_id)
        if not safe_book_id:
            raise BookOrbitUploadError("failed", None, "Invalid BookOrbit book id")
        file_path = Path(file_path)
        endpoint = f"/api/v1/books/{safe_book_id}/files"
        resp = None
        for attempt in range(2):
            token = self._get_fresh_token()
            if not token:
                raise BookOrbitUploadError("auth", None, "BookOrbit login unavailable")
            try:
                with open(file_path, "rb") as fh:
                    body = _MultipartFileBody("file", filename, "application/epub+zip", fh)
                    resp = self.session.post(
                        f"{self._get_base_url()}{endpoint}",
                        headers={
                            "Authorization": f"Bearer {token}",
                            "Content-Type": f"multipart/form-data; boundary={body.boundary}",
                            # BookOrbit can refuse before reading the file; a reused connection then hangs.
                            "Connection": "close",
                        },
                        data=body,
                        timeout=(15, 1800),
                    )
            except Exception as exc:
                logger.warning("BookOrbit: upload of '%s' into book %s failed: %s",
                               sanitize_log_data(filename), book_id, exc, exc_info=True)
                raise BookOrbitUploadError("failed", None, str(exc)) from exc
            if resp.status_code != 401 or attempt or self._get_api_key():
                break
            with self._token_lock:
                self._token = None
                self._token_timestamp = 0

        if resp.status_code == 201:
            size_mb = file_path.stat().st_size / (1024 * 1024)
            logger.info("📤 BookOrbit: uploaded '%s' (%.1f MB) into book %s",
                        sanitize_log_data(filename), size_mb, book_id)
            return self._parse_json(resp) or {}

        body = self._parse_json(resp)
        message = str(body.get("message") or "") if isinstance(body, dict) else ""
        if resp.status_code == 409:
            if "already exists in this book" in message:
                kind = "name_conflict"
            elif "already attached" in message:
                kind = "duplicate"
            else:
                kind = "conflict"
        elif resp.status_code == 413:
            kind = "too_large"
        else:
            kind = "failed"
        # The read-along uploader resolves a name clash or an identical file itself.
        level = logging.INFO if kind in ("name_conflict", "duplicate") else logging.WARNING
        logger.log(level, "BookOrbit: upload of '%s' into book %s refused: status=%s kind=%s",
                   sanitize_log_data(filename), book_id, resp.status_code, kind)
        raise BookOrbitUploadError(kind, resp.status_code, message or f"HTTP {resp.status_code}")

    # ------------------------------------------------------------------
    # Resolution
    # ------------------------------------------------------------------

    def get_recently_read(self, limit: int = 20) -> Optional[list]:
        """This account's most recently read or listened books, newest first.

        One ``POST /books/query`` sorted by BookOrbit's own last-read time (ebook
        progress, audio progress and reading sessions). Rows carry no timestamp, only
        the merged ``readingProgress`` and ``readStatus``. None when the request fails.
        """
        resp = self._make_request("POST", "/api/v1/books/query", {
            "pagination": {"page": 0, "size": limit},  # pages count from 0 (offset = page*size)
            "sort": [{"field": "lastReadAt", "dir": "desc"}],
        })
        if resp is None or resp.status_code not in (200, 201):
            return None
        data = self._parse_json(resp)
        items = data.get("items") if isinstance(data, dict) else None
        return items if isinstance(items, list) else None

    def get_finished_book_ids(self) -> Optional[list]:
        """Ids of the books this account has marked read, or None when the read failed."""
        ids: list = []
        seen = page = 0
        while True:
            resp = self._make_request("POST", "/api/v1/books/query", {
                "pagination": {"page": page, "size": 200},
                "filter": {"type": "group", "join": "AND", "rules": [
                    {"type": "rule", "field": "readStatus", "operator": "includesAny", "value": ["read"]},
                ]},
            })
            data = self._parse_json(resp) if resp is not None and resp.status_code in (200, 201) else None
            items = data.get("items") if isinstance(data, dict) else None
            total = data.get("total") if isinstance(data, dict) else None
            if not isinstance(items, list) or not isinstance(total, int):
                return None
            # The status is checked again: a server that ignored the filter would list every book.
            ids.extend(row["id"] for row in items if (row.get("readStatus") or {}).get("status") == "read")
            seen += len(items)
            if not items or seen >= total:
                return ids
            page += 1

    def get_book_by_id(self, book_id, allow_refresh: bool = True) -> Optional[dict]:
        if book_id is None:
            return None
        norm_id = self._normalize_book_id(book_id)
        with self._cache_lock:
            info = self._book_cache.get(norm_id)
        if info:
            return info
        if allow_refresh:
            self._ensure_cache()
            with self._cache_lock:
                return self._book_cache.get(norm_id)
        return None

    def find_book_by_filename(self, ebook_filename: str, allow_refresh: bool = True,
                              *, content_hash: Optional[str] = None,
                              verify_missing_hash: Optional[Callable[[dict], bool]] = None,
                              extra_candidates: tuple[dict, ...] = ()) -> Optional[dict]:
        """Best-effort filename → book resolution.

        In content mode a current hash takes precedence over the name; a file
        with a different known hash cannot match, including through LLM rescue.

        Search hits omit filenames, so we run the metadata search (GET
        /books/search?q=) on the filename stem and confirm against each
        candidate's detail files. Resolved filenames are indexed for O(1) repeats.

        Query variants tried (in order, deduplicated, capped at _MAX_FILENAME_QUERIES):
        - the raw stem
        - the portion before the first " - " (often the title)
        - stem with leading volume/series prefix AND trailing year both stripped
        - the portion before the first " - " of the above
        - the title before an underscore-space subtitle separator in that stem
        - stem with leading volume/series prefix stripped
        - the portion before the first " - " of the above
        - stem with trailing parenthesised year stripped
        - the portion before the first " - " of the above
        """
        if not ebook_filename:
            return None
        target_name = Path(ebook_filename).name.lower()
        with self._cache_lock:
            indexed = self._filename_index.get(target_name)
            named_ids = [bid for bid, files in self._hash_files.items()
                         if any(f["filename"].lower() == target_name for f in files)] if content_hash else []
        if content_hash:
            content_hash = content_hash.lower()
            if self.is_ebook_hash_ambiguous(content_hash):
                return None
            cached = self.find_ebook_by_hash(content_hash, filename=ebook_filename)
        elif indexed is not None:
            return self.get_book_by_id(indexed) or {"id": indexed}

        if not allow_refresh:
            return None

        stem = Path(ebook_filename).stem
        target_stem_norm = self._normalize_string(stem)
        seen_ids = set()
        search_capped = False
        hash_matches = []
        legacy_matches = []
        extra_file_ids = {(str(f["id"]), str(f["fileId"])) for f in extra_candidates}
        seeds = []
        if content_hash:
            seeds = [{"id": f["id"]} for f in extra_candidates]
            seeds.extend({"id": int(bid) if bid.isdigit() else bid} for bid in named_ids)
            if cached:
                seeds.append({"id": cached["id"]})
            if indexed is not None:
                seeds.append({"id": indexed})

        def _add_query(qs: list[str], q: str) -> None:
            q = q.strip()
            if q and q not in qs:
                qs.append(q)

        def _strip_leading_series(s: str) -> str:
            # Strip leading digits + separator (. - _ or whitespace) at the very start
            return re.sub(r"^\d+[\.\-_]\s*", "", s)

        def _strip_trailing_year(s: str) -> str:
            # Strip trailing (1900)-(2099) at the end
            return re.sub(r"\s*\((19|20)\d{2}\)\s*$", "", s)

        queries: list[str] = []
        _add_query(queries, stem)
        if " - " in stem:
            _add_query(queries, stem.split(" - ", 1)[0].strip())

        # Derived variants: for each base form, emit the base then its " - " prefix
        stem_no_both = _strip_trailing_year(_strip_leading_series(stem))
        _add_query(queries, stem_no_both)
        if " - " in stem_no_both:
            _add_query(queries, stem_no_both.split(" - ", 1)[0].strip())

        if "_ " in stem_no_both:
            _add_query(queries, stem_no_both.split("_ ", 1)[0])

        stem_no_series = _strip_leading_series(stem)
        _add_query(queries, stem_no_series)
        if " - " in stem_no_series:
            _add_query(queries, stem_no_series.split(" - ", 1)[0].strip())

        stem_no_year = _strip_trailing_year(stem)
        _add_query(queries, stem_no_year)
        if " - " in stem_no_year:
            _add_query(queries, stem_no_year.split(" - ", 1)[0].strip())

        # Cap total queries
        queries = queries[:_MAX_FILENAME_QUERIES]

        # BookOrbit search matches on metadata (title), so a "Title - Author.epub"
        # stem often returns nothing. Try the full stem, then the portion before
        # the first " - " (usually the title), plus the derived variants above,
        # confirming by the real filename.
        for q in queries:
            try:
                hits = (self._search_raw(q, limit=20, strict=True, allow_full=True) if content_hash
                        else self._search_raw(q, limit=20))
            except BookOrbitHashUnresolved:
                raise
            except Exception as exc:
                if content_hash and (seeds or seen_ids):
                    raise BookOrbitHashUnresolved("candidate search failed") from exc
                raise
            if content_hash:
                if not isinstance(hits, list):
                    raise BookOrbitHashUnresolved("candidate search incomplete")
                search_capped = search_capped or len(hits) >= 20
                if not seen_ids:
                    hits = [*seeds, *hits]
            for hit in hits:
                if not isinstance(hit, dict) or hit.get("id") is None:
                    if content_hash:
                        raise BookOrbitHashUnresolved("candidate search returned invalid book")
                    continue
                bid = hit["id"]
                key = str(bid) if content_hash else bid
                if key in seen_ids:
                    continue
                seen_ids.add(key)
                try:
                    detail = (self.get_book_detail(bid, force=True, strict=True) if content_hash
                              else self.get_book_detail(bid))
                except Exception as exc:
                    if content_hash:
                        raise BookOrbitHashUnresolved("candidate detail failed") from exc
                    raise
                if detail is None or (not content_hash and not detail):
                    continue
                if content_hash:
                    if (detail.get("id") is not None and str(detail["id"]) != str(bid)
                            or not isinstance(detail.get("files"), list)):
                        raise BookOrbitHashUnresolved("candidate detail incomplete")
                    for f in self.ebook_hash_files(detail):
                        candidate = {"id": hit["id"], "title": hit.get("title"), **f}
                        if f["fileHash"] == content_hash:
                            hash_matches.append(candidate)
                        elif not f["fileHash"] and (
                            f["filename"].lower() == target_name
                            or self._normalize_string(Path(f["filename"]).stem) == target_stem_norm
                            or (str(bid), str(f["fileId"])) in extra_file_ids
                        ):
                            legacy_matches.append(candidate)
                    continue
                for f in detail.get("files") or []:
                    if not isinstance(f, dict):
                        continue
                    fmt = (f.get("format") or Path(f.get("filename") or "").suffix.lstrip(".")).lower()
                    if fmt and fmt not in _EBOOK_FORMATS:
                        continue
                    fname = f.get("filename") or ""
                    if not fname:
                        continue
                    if fname.lower() == target_name or self._normalize_string(Path(fname).stem) == target_stem_norm:
                        return {"id": hit.get("id"), "title": hit.get("title"), "fileId": f.get("id")}

        if content_hash:
            if self.is_ebook_hash_ambiguous(content_hash) or len({str(f["id"]) for f in hash_matches}) > 1:
                logger.info("BookOrbit: content hash %s is ambiguous across books; not linking", content_hash)
                return None
            # A partial index is not proof of uniqueness. All reachable search
            # candidates have now been inspected, including the cached hit. An
            # exact hash in a capped result page is still exact (callers sweep
            # for rivals); an absent match there is unknown, not empty.
            if search_capped and not hash_matches:
                raise BookOrbitHashUnresolved("candidate search incomplete")
            if legacy_matches and verify_missing_hash is None:
                return None
            verified = []
            for candidate in [*hash_matches, *legacy_matches]:
                try:
                    match = self.confirm_ebook_hash_match(
                        candidate, content_hash, verify_missing_hash=verify_missing_hash,
                    )
                except Exception as exc:
                    raise BookOrbitHashUnresolved("exact file verification incomplete") from exc
                if match:
                    verified.append(match)
                elif candidate["fileHash"] == content_hash:
                    # A formerly matching candidate changed or disappeared.
                    raise BookOrbitHashUnresolved("matching file changed during verification")
            if len({str(f["id"]) for f in verified}) > 1:
                logger.info("BookOrbit: content hash %s is ambiguous across books; not linking", content_hash)
                raise BookOrbitHashUnresolved("verified hash belongs to multiple books")
            # Never rescue a known hash mismatch with a title/LLM guess.
            return self._choose_hash_file(verified, ebook_filename)

        # LLM rescue over the cached catalog (last resort; linking paths only).
        humanized = re.sub(r"[_\.\-]+", " ", stem).strip()
        rescued = self._llm_match_from_cache(humanized, ebook_only=True)
        if rescued is not None:
            logger.info("🧠 BookOrbit LLM match: '%s' → '%s'", stem, rescued.get("title"))
            return {"id": rescued.get("id"), "title": rescued.get("title")}
        return None

    def find_book_by_title(self, title: str) -> Optional[dict]:
        self._ensure_cache()
        if not title:
            return None
        title_lower = title.lower()
        title_norm = self._normalize_string(title)
        with self._cache_lock:
            items = list(self._book_cache.values())

        for info in items:
            cached = (info.get("title") or "").lower()
            if title_lower == cached or (cached and (title_lower in cached or cached in title_lower)):
                return info

        best, best_ratio = None, 0.0
        for info in items:
            cached_norm = self._normalize_string(info.get("title") or "")
            if not cached_norm:
                continue
            ratio = SequenceMatcher(None, title_norm, cached_norm).ratio()
            if ratio > 0.85 and ratio > best_ratio:
                best_ratio, best = ratio, info
        if best is not None:
            return best

        rescued = self._llm_match_from_cache(title)
        if rescued is not None:
            logger.info("🧠 BookOrbit LLM match: '%s' → '%s'", title, rescued.get("title"))
        return rescued

    def _llm_match_from_cache(self, query: str, ebook_only: bool = False) -> Optional[dict]:
        """Judge-confirmed rescue over the cached book list. Returns light info or None."""
        from src.services.llm_matching import library_match_enabled, rescue_from_catalog

        client = self.ollama_client
        if not library_match_enabled() or not (client and client.is_configured()) or not query:
            return None

        memo_key = (query.lower(), ebook_only)
        with self._cache_lock:
            if memo_key in self._llm_match_cache:
                book_id = self._llm_match_cache[memo_key]
                if book_id is None:
                    return None
                return self._book_cache.get(self._normalize_book_id(book_id))

        with self._cache_lock:
            items = list(self._book_cache.values())
        if ebook_only:
            items = [i for i in items if self._info_offers_kind(i, "ebook")]
        if not items:
            return None

        entries = [
            {"title": i.get("title") or "", "author": i.get("authors") or ""}
            for i in items
        ]
        min_conf = float(os.environ.get("OLLAMA_JUDGE_CONFIDENCE_MIN", 85))
        choice = rescue_from_catalog(client, query, entries, min_conf)
        if choice is None:
            with self._cache_lock:
                self._llm_match_cache[memo_key] = None
            return None
        info = items[choice]
        with self._cache_lock:
            self._llm_match_cache[memo_key] = self._normalize_book_id(info.get("id"))
        return info

    # ------------------------------------------------------------------
    # Progress conversion helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _to_pct_fraction(raw) -> Optional[float]:
        if raw is None:
            return None
        try:
            return float(raw) / 100.0
        except (TypeError, ValueError):
            return None

    def _resolve_primary_file_id(self, book_id, kind: str) -> Optional[int]:
        """Resolve the file id `kind` ('ebook'|'audiobook') should act on.

        The cache fallback used when the detail call fails is kind-specific: the
        format-agnostic `primaryFileId` can name the wrong format's file, and
        returning it here misrouted ebook writes onto the audiobook (#417).
        None means "unknown" - callers refuse the write rather than guess.
        """
        detail = self.get_book_detail(book_id)
        if not detail:
            with self._cache_lock:
                info = self._book_cache.get(self._normalize_book_id(book_id))
            cache_key = _KIND_FILE_ID_KEYS.get(kind)
            return (info or {}).get(cache_key or "primaryFileId")
        pf = self._primary_file(detail, kind=kind)
        return (pf or {}).get("id")

    # ------------------------------------------------------------------
    # Ebook progress (per file)
    # ------------------------------------------------------------------

    def get_ebook_progress(self, book_id) -> tuple:
        """Returns (pct_fraction 0-1, cfi). (None, None) only on a real failure."""
        rich = self.get_ebook_progress_rich(book_id)
        if rich is None:
            return None, None
        return rich["pct"], rich["cfi"]

    def _ebook_write_local(self) -> threading.local:
        local = self.__dict__.get("_last_ebook_write_local")
        if local is None:
            local = self.__dict__.setdefault("_last_ebook_write_local", threading.local())
        return local

    def _set_last_ebook_write_outcome(self, outcome: Optional[dict]) -> None:
        self._ebook_write_local().outcome = outcome

    def pop_last_ebook_write_outcome(self) -> Optional[dict]:
        """Return and clear this thread's most recent update_ebook_progress outcome."""
        local = self._ebook_write_local()
        outcome = getattr(local, "outcome", None)
        local.outcome = None
        return outcome

    @staticmethod
    def _latest_timestamp_str(*values):
        """Return the newest non-empty timestamp value among candidates, or None."""
        best_val = None
        best_ts = None
        fallback = None
        for value in values:
            if value is None or isinstance(value, bool):
                continue
            if isinstance(value, (int, float)):
                try:
                    fval = float(value)
                except OverflowError:
                    continue
                if not math.isfinite(fval):
                    continue
                if fallback is None and fval > 0:
                    fallback = value
            elif isinstance(value, str):
                if not value.strip():
                    continue
                if fallback is None:
                    fallback = value
            else:
                continue
            try:
                ts = parse_service_timestamp(value)
            except OverflowError:
                continue
            if ts is not None and math.isfinite(ts):
                if best_ts is None or ts > best_ts:
                    best_ts = ts
                    best_val = value
        return best_val if best_val is not None else fallback

    @staticmethod
    def _extract_progress_timestamps(progress: dict) -> tuple[Optional[object], Optional[object]]:
        """Extract (latest_ts_value, text_cfi) from a BookOrbit reading-progress entry."""
        if not isinstance(progress, dict):
            return None, None
        text_block = progress.get("text")
        nested_text_updated_at = text_block.get("updatedAt") if isinstance(text_block, dict) else None
        latest_ts = BookOrbitClient._latest_timestamp_str(
            progress.get("updatedAt"),
            nested_text_updated_at,
            progress.get("textUpdatedAt"),
        )
        cfi = (text_block.get("cfi") if isinstance(text_block, dict) else None) or progress.get("cfi")
        return latest_ts, cfi

    def _select_progress_file(self, book_id, filename: str, file_id=None) -> Optional[dict]:
        """Return the entry's file a mapping points at, warning once when it is gone."""
        from src.utils.provider_ebook_files import select_ebook_file
        detail = self.get_book_detail(book_id, force=True, fresh_only=True)
        selected = select_ebook_file(detail, "BookOrbit", filename, file_id)
        key = f"bookorbit-mapped-file-gone:{book_id}:{file_id}:{filename}"
        if selected:
            get_persistent_condition_logger().resolve(
                logger, key, "BookOrbit: the mapped ebook file '%s' is back in book %s", filename, book_id)
        elif isinstance(detail, dict):  # no detail means the request failed, which is logged there
            get_persistent_condition_logger().warn(
                logger, key,
                "⚠️ BookOrbit: the mapped ebook file '%s' (file %s) was removed or replaced in book %s; "
                "its BookOrbit progress stops syncing until you match the book again",
                filename, file_id, book_id)
        return selected

    def get_ebook_progress_rich(self, book_id, ebook_filename=None, ebook_file_id=None) -> Optional[dict]:
        """Ebook progress plus BookOrbit's own metadata, or None on failure.

        GET /books/:id/progress returns a LIST of per-file entries
        ``[{fileId, cfi, pageNumber, percentage, updatedAt, textUpdatedAt,
        koreaderProgress, koboLocation*}]`` (percentage 0-100; updatedAt and
        textUpdatedAt null until started, with textUpdatedAt advancing on
        KOReader/text syncs even when updatedAt does not; koreaderProgress is
        a native KOReader xpointer when the book syncs via BookOrbit's own
        kosync). An unstarted book must read as the 0.0 baseline (a writable
        follower), NOT None (which would drop BookOrbit from sync and deadlock
        its first write).
        """
        baseline = {
            "pct": 0.0, "cfi": None, "updated_at": None, "text_updated_at": None,
            "file_id": None, "page_number": None, "koreader_progress": None,
        }
        selected_id = None
        if ebook_filename:
            selected = self._select_progress_file(book_id, ebook_filename, ebook_file_id)
            if not selected:
                return None
            selected_id = selected["id"]
            baseline["file_id"] = selected_id
        resp = self._make_request("GET", f"/api/v1/books/{book_id}/progress")
        if not resp:
            return None
        if resp.status_code == 204:
            return dict(baseline)
        if resp.status_code != 200:
            return None
        try:
            data = resp.json()
        except Exception:
            logger.warning("BookOrbit: malformed/non-JSON progress response for book %s", book_id, exc_info=True)
            return None
        if data is None:
            return dict(baseline)
        if isinstance(data, dict):
            entries = [data]
        elif isinstance(data, list):
            entries = [e for e in data if isinstance(e, dict)]
        else:
            return None
        if not entries:
            return dict(baseline)

        ebook_file_id = selected_id if ebook_filename else self._resolve_primary_file_id(book_id, "ebook")
        if ebook_file_id is None:
            if len(entries) == 1:
                chosen = entries[0]
            else:
                logger.warning(
                    "BookOrbit: could not resolve ebook fileId for book %s; refusing to guess from %d progress rows",
                    book_id, len(entries),
                )
                return None
        else:
            chosen = next((e for e in entries if e.get("fileId") == ebook_file_id), None)
        if chosen is None:
            # The ebook file has no progress row of its own. Standing another
            # file's row in for it is how an audiobook row came back as ebook
            # progress (#417); an unstarted ebook is the 0.0 baseline.
            return dict(baseline)

        raw_pct = chosen.get("percentage")
        pct = self._to_pct_fraction(raw_pct) if raw_pct is not None else 0.0
        return {
            "pct": pct if pct is not None else 0.0,
            "cfi": chosen.get("cfi"),
            "updated_at": chosen.get("updatedAt"),
            "text_updated_at": chosen.get("textUpdatedAt"),
            "file_id": chosen.get("fileId"),
            "page_number": chosen.get("pageNumber"),
            "koreader_progress": chosen.get("koreaderProgress"),
        }

    def update_ebook_progress(
        self, book_info: dict, percentage: float, locator: Optional[LocatorResult] = None,
        edited_at: Optional[float] = None,
    ) -> bool:
        """Push ebook progress (percentage is a 0-1 fraction).

        When the locator carries a truthy `perfect_ko_xpath`, it is sent as
        `koreaderProgress`. BookOrbit relays this value to KOReader as the pull
        position; without it BookOrbit derives a chapter-root xpointer from the CFI.

        Writes go through `PUT /api/v1/reading-progress` (BookOrbit 3.6+); the
        legacy file-progress POST requires App Attest on current servers. Pre-3.6
        servers 404 the route once and stay on the legacy POST.

        `edited_at` is BookOrbit's effective ebook timestamp (epoch seconds,
        `max(updatedAt, textUpdatedAt)`) from this cycle's read. With it the
        write is a compare-and-set: a position saved in BookOrbit after that
        read wins and the write is skipped (returns False). Without it
        (never-started book) the write is unconditional.
        """
        self._set_last_ebook_write_outcome(None)
        book_id = book_info.get("id")
        filename = book_info.get("bridgeEbookFilename")
        if filename:
            selected = self._select_progress_file(book_id, filename, book_info.get("bridgeEbookFileId"))
            if not selected:
                return False
            file_id = selected["id"]
        else:
            file_id = self._resolve_primary_file_id(book_id, "ebook")
        if file_id is None and not filename:
            file_id = book_info.get("ebookFileId")
        if file_id is None:
            cached_id = book_info.get("primaryFileId")
            cached_format = (book_info.get("primaryFormat") or "").lower()
            if cached_id is not None and cached_format in _EBOOK_FORMATS:
                file_id = cached_id
            else:
                if cached_id is not None:
                    logger.info(
                        "BookOrbit: ignoring cached primary file %s (format=%s) for book %s "
                        "- it is not an ebook file; resolving the ebook file instead",
                        cached_id, cached_format or "unknown", book_id,
                    )
        if file_id is None:
            logger.error("BookOrbit: cannot update ebook — no primary file id for book %s", book_id)
            return False

        if self._reading_progress_api is not False:
            write = {
                "fileId": int(file_id),
                "percentage": round(percentage * 100.0, 4),
            }
            iso_edited = None
            if (
                edited_at is not None
                and isinstance(edited_at, (int, float))
                and not isinstance(edited_at, bool)
                and edited_at > 0
            ):
                # BookOrbit truncates stored timestamps to milliseconds via
                # date_trunc('milliseconds', ...). Round to the nearest microsecond
                # to absorb float64 ULP noise, then floor to milliseconds so exact
                # ms values round-trip identically without overshooting sub-ms rows.
                try:
                    if not math.isfinite(edited_at):
                        edited = None
                    else:
                        edited_ms = round(edited_at * 1_000_000) // 1000
                        edited = datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(milliseconds=edited_ms)
                except (OverflowError, OSError, ValueError):
                    logger.warning("BookOrbit: ignoring out-of-range edited_at %r for book %s", edited_at, book_id, exc_info=True)
                    edited = None
                if edited is not None:
                    iso_edited = edited.isoformat(timespec="milliseconds").replace("+00:00", "Z")
                    write["editedAt"] = iso_edited
            if locator and locator.cfi:
                write["text"] = {"cfi": locator.cfi}
            if locator and locator.perfect_ko_xpath:
                write["koreader"] = locator.perfect_ko_xpath
            body = {"writes": [write]}
            resp = self._make_request("PUT", "/api/v1/reading-progress", body)
            if resp is not None and resp.status_code == 404:
                with self._cache_lock:
                    if self._reading_progress_api is None:
                        self._reading_progress_api = False
                    elif self._reading_progress_api is True:
                        logger.error("BookOrbit: transient 404 on /api/v1/reading-progress for %s", book_id)
                        return False
            elif resp is not None and resp.status_code == 200:
                data = self._parse_json(resp)
                if not isinstance(data, dict):
                    logger.error("BookOrbit: non-JSON/invalid HTTP 200 body on reading-progress write for %s", book_id)
                    return False
                results = data.get("results")
                if not isinstance(results, list) or not results or not isinstance(results[0], dict):
                    logger.error("BookOrbit: empty/invalid results on reading-progress write for %s: %s", book_id, data)
                    return False
                result = results[0]
                item_status = str(result.get("status") or "").strip().lower()
                if item_status == "superseded":
                    with self._cache_lock:
                        self._reading_progress_api = True
                    progress = result.get("progress")
                    if not isinstance(progress, dict):
                        progress = {}
                    server_updated_at, _ = self._extract_progress_timestamps(progress)
                    raw_pct = progress.get("percentage")
                    pct_display = 0.0
                    if raw_pct is not None and not isinstance(raw_pct, bool):
                        try:
                            parsed_pct = float(raw_pct)
                        except (TypeError, ValueError, OverflowError):
                            parsed_pct = None
                        if parsed_pct is not None and math.isfinite(parsed_pct):
                            pct_display = parsed_pct
                    self._set_last_ebook_write_outcome({"status": "superseded"})
                    logger.info(
                        "BookOrbit: kept the newer position for %s — BookOrbit saved %.1f%% at %s, "
                        "after this cycle read it at %s; skipping write",
                        book_info.get("title") or book_id,
                        pct_display,
                        server_updated_at,
                        iso_edited,
                    )
                    return False
                if item_status not in ("applied", "updated", "created", "ok", "saved", "unchanged"):
                    logger.error(
                        "BookOrbit: reading-progress write rejected for %s (status=%s)",
                        book_info.get("title") or book_id, item_status or "<missing>",
                    )
                    return False
                with self._cache_lock:
                    self._reading_progress_api = True
                saved_progress = result.get("progress")
                saved_ts_raw, _ = self._extract_progress_timestamps(saved_progress if isinstance(saved_progress, dict) else {})
                self._set_last_ebook_write_outcome({
                    "status": "saved",
                    "service_updated_at": parse_service_timestamp(saved_ts_raw),
                })
                logger.info(
                    "BookOrbit: %s → %.1f%% (koreader_xpath=%s)",
                    book_info.get("title") or book_id, percentage * 100, "koreader" in write,
                )
                return True
            else:
                status = resp.status_code if resp is not None else "no response"
                logger.error("BookOrbit ebook update failed: %s", status)
                return False

        payload: dict = {"percentage": round(percentage * 100.0, 4)}
        if locator and locator.cfi:
            payload["cfi"] = locator.cfi
        if locator and locator.perfect_ko_xpath:
            payload["koreaderProgress"] = locator.perfect_ko_xpath
        resp = self._make_request("POST", f"/api/v1/books/files/{file_id}/progress", payload)
        if resp is not None and resp.status_code in (200, 201, 204):
            has_ko_xpath = bool(locator and locator.perfect_ko_xpath)
            logger.info(
                "BookOrbit: %s → %.1f%% (koreader_xpath=%s)",
                book_info.get("title") or book_id, percentage * 100, has_ko_xpath,
            )
            return True
        status = resp.status_code if resp is not None else "no response"
        logger.error("BookOrbit ebook update failed: %s", status)
        return False

    # ------------------------------------------------------------------
    # Audiobook progress
    # ------------------------------------------------------------------

    def _get_audiobook_manifest(self, book_id, force: bool = False) -> Optional[dict]:
        """Return BookOrbit's v2 audiobook manifest, cached by book id."""
        with self._cache_lock:
            cached = self._audiobook_manifests.get(self._normalize_book_id(book_id))
            state = self._audiobook_playback_states.get(self._normalize_book_id(book_id))
        # The playback state keeps the revision of its last write, so it can't flag a
        # newer manifest; one still missing durations is refetched until BookOrbit
        # measures the files, since that measurement bumps the revision (#602).
        complete = cached and all(
            (asset.get("durationMs") or 0) > 0 for asset in cached.get("assets") or []
        )
        if cached and complete and not force:
            state_revision = state.get("manifestRevision") if isinstance(state, dict) else None
            if not state_revision or cached.get("revision") == state_revision:
                return cached

        resp = self._make_request("GET", f"/api/v1/audiobooks/{book_id}/manifest")
        if resp is None or resp.status_code != 200:
            return None
        data = self._parse_json(resp)
        if not isinstance(data, dict) or not isinstance(data.get("assets"), list):
            return None
        with self._cache_lock:
            self._audiobook_manifests[self._normalize_book_id(book_id)] = data
        return data

    def get_audiobook_info(self, book_id) -> Optional[dict]:
        """Returns {'duration_seconds', 'primary_file_id', 'filename', 'chapters',
        'tracks'} or None.

        ``tracks`` lists every audio file in the book detail's array order — the
        order the BookOrbit player plays them in (it filters detail.files to audio
        formats without re-sorting). A multi-file audiobook has one entry per
        track; the player's stored positionSeconds is relative to currentFileId's
        track, so callers need these per-track durations to reconstruct absolute
        timestamps.
        """
        detail = self.get_book_detail(book_id)
        if not detail:
            return None
        pf = self._primary_file(detail, kind="audiobook")
        audio_meta = detail.get("audioMetadata") or {}

        tracks = []
        for f in detail.get("files") or []:
            if not isinstance(f, dict):
                continue
            if (f.get("format") or "").lower() not in _AUDIO_FORMATS:
                continue
            try:
                track_duration = float(f.get("durationSeconds") or 0.0)
            except (TypeError, ValueError):
                track_duration = 0.0
            tracks.append({
                "id": f.get("id"),
                "filename": f.get("filename"),
                "format": (f.get("format") or "").lower(),
                "duration_seconds": track_duration,
                "size_bytes": f.get("sizeBytes"),
                # absolutePath is in BookOrbit's container namespace; it
                # resolves here only when the bridge mounts the library at the
                # same path (staging fast path), never assumed.
                "absolute_path": f.get("absolutePath"),
            })

        manifest = (
            self._get_audiobook_manifest(book_id)
            if self._audiobook_api == "playback" and len(tracks) > 1
            else None
        )
        playback_tracks = []
        if manifest:
            for asset in sorted(manifest.get("assets") or [], key=lambda item: item.get("sequence", 0)):
                duration_ms = asset.get("durationMs")
                playback_tracks.append({
                    "id": asset.get("assetId"),
                    "duration_seconds": float(duration_ms) / 1000.0 if duration_ms is not None else 0.0,
                })

        # Whole-book duration: audioMetadata total, else the track sum (the
        # primary file alone under-reports on multi-file books), else primary.
        duration = audio_meta.get("durationSeconds")
        if manifest and manifest.get("totalDurationMs") is not None:
            duration = float(manifest["totalDurationMs"]) / 1000.0
        if duration is None and tracks:
            duration = sum(t["duration_seconds"] for t in tracks) or None
        if duration is None and pf:
            duration = pf.get("durationSeconds")

        return {
            "duration_seconds": duration,
            "primary_file_id": (pf or {}).get("id"),
            "primary_playback_id": playback_tracks[0]["id"] if playback_tracks else None,
            "filename": (pf or {}).get("filename"),
            "chapters": (manifest or {}).get("chapters") or audio_meta.get("chapters") or [],
            "tracks": tracks,
            "playback_tracks": playback_tracks,
        }

    # Unstarted-audiobook baseline: a writable follower at 0, NOT None (None would
    # drop BookOrbit from sync and deadlock its first write — mirrors get_ebook_progress).
    _AUDIO_UNSTARTED = {"pct": 0.0, "position_seconds": 0.0, "current_file_id": None,
                        "updated_at": None}

    def get_audiobook_bookmarks(self, book_id: str | int) -> list[dict] | None:
        """The reader's audiobook bookmarks, or None when the list could not be read."""
        safe_book_id = self._safe_path_segment(book_id)
        if not safe_book_id:
            return None
        resp = self._make_request("GET", f"/api/v1/audiobooks/{safe_book_id}/bookmarks")
        if resp is None or resp.status_code != 200:
            return None
        data = self._parse_json(resp)
        return data if isinstance(data, list) else None

    def create_audiobook_bookmark(self, book_id: str | int, client_id: str, position_ms: int,
                                  title: str, note: Optional[str] = None) -> str:
        """Create a bookmark. Returns "created", "conflict" (position/id already taken or rejected) or "failed"."""
        safe_book_id = self._safe_path_segment(book_id)
        if not safe_book_id:
            return "failed"
        body = {"clientId": client_id, "positionMs": int(position_ms), "title": title}
        if note:
            body["note"] = note
        resp = self._make_request("POST", f"/api/v1/audiobooks/{safe_book_id}/bookmarks", json_data=body)
        if resp is None:
            return "failed"
        if resp.status_code in (200, 201):
            return "created"
        return "conflict" if resp.status_code in (400, 409) else "failed"

    def update_audiobook_bookmark(self, book_id: str | int, client_id: str, title: str,
                                  note: Optional[str]) -> bool:
        """Rewrite a bookmark's title and note (a cleared note is sent as null)."""
        safe_book_id = self._safe_path_segment(book_id)
        safe_client_id = self._safe_path_segment(client_id)
        if not safe_book_id or not safe_client_id:
            return False
        resp = self._make_request("PATCH", f"/api/v1/audiobooks/{safe_book_id}/bookmarks/{safe_client_id}",
                                  json_data={"title": title, "note": note})
        return resp is not None and resp.status_code in (200, 204)

    def delete_audiobook_bookmark(self, book_id: str | int, client_id: str) -> bool:
        """Delete a bookmark; an already-missing one counts as deleted."""
        safe_book_id = self._safe_path_segment(book_id)
        safe_client_id = self._safe_path_segment(client_id)
        if not safe_book_id or not safe_client_id:
            return False
        resp = self._make_request("DELETE", f"/api/v1/audiobooks/{safe_book_id}/bookmarks/{safe_client_id}")
        return resp is not None and resp.status_code in (200, 204, 404)

    def get_audiobook_progress(self, book_id) -> Optional[dict]:
        """Return normalized audiobook progress across old and current APIs.

        An unstarted audiobook reads as the 0.0 baseline. BookOrbit signals "no
        progress yet" two ways: 204 No Content (pre-1.9) and, since v1.9.0, HTTP 200
        with a JSON ``null`` body. Both map to the baseline, never None.
        """
        safe_book_id = self._safe_path_segment(book_id)
        if not safe_book_id:
            return None
        if self._audiobook_api != "legacy":
            resp = self._make_request("GET", f"/api/v1/audiobooks/{safe_book_id}/playback-state")
            if resp is None:
                return None
            if resp.status_code in (200, 204):
                if resp.status_code == 200:
                    try:
                        data = resp.json()
                    except Exception:
                        logger.warning("BookOrbit: malformed/non-JSON playback-state response for book %s", book_id, exc_info=True)
                        return None
                    if data is not None and not isinstance(data, dict):
                        logger.warning("BookOrbit: unexpected playback-state payload type for book %s", book_id)
                        return None
                else:
                    data = None
                self._audiobook_api = "playback"
                with self._cache_lock:
                    self._audiobook_playback_states[self._normalize_book_id(book_id)] = data
                if data is None:
                    return {**self._AUDIO_UNSTARTED, "revision": 0}
                try:
                    position_seconds = float(data.get("positionMs") or 0.0) / 1000.0
                except (TypeError, ValueError):
                    position_seconds = 0.0
                return {
                    "pct": self._to_pct_fraction(data.get("percentage")) or 0.0,
                    "position_seconds": position_seconds,
                    "current_file_id": data.get("assetId"),
                    "updated_at": data.get("capturedAt"),
                    "revision": data.get("revision"),
                }
            if resp.status_code != 404:
                return None
            if self._audiobook_api == "playback":
                return None

        resp = self._make_request("GET", f"/api/v1/books/{safe_book_id}/audio-progress")
        if resp is None:
            return None
        if resp.status_code != 404:
            self._audiobook_api = "legacy"
        if resp.status_code == 204:
            return dict(self._AUDIO_UNSTARTED)
        if resp.status_code != 200:
            return None
        try:
            data = resp.json()
        except Exception:
            logger.warning("BookOrbit: malformed/non-JSON audio-progress response for book %s", book_id, exc_info=True)
            return None
        if data is None:
            # 200 + JSON null = unstarted (v1.9.0); treat as the 0.0 baseline.
            return dict(self._AUDIO_UNSTARTED)
        if not isinstance(data, dict):
            return None
        pct = self._to_pct_fraction(data.get("percentage")) or 0.0
        try:
            position_seconds = float(data.get("positionSeconds") or 0.0)
        except (TypeError, ValueError):
            position_seconds = 0.0
        return {
            "pct": pct,
            "position_seconds": position_seconds,
            "current_file_id": data.get("currentFileId"),
            "updated_at": data.get("updatedAt"),
        }

    def update_audiobook_progress(
        self, book_id, position_seconds: float, percentage: float,
        current_file_id: Optional[object] = None, base_revision: Optional[int] = None,
        captured_at: Optional[str] = None,
    ) -> bool:
        """Push track-local audiobook progress through the server's supported API.

        ``base_revision``: the revision this write was decided on; BookOrbit refuses it when
        the position has moved since. Default: the last one this client read.
        ``captured_at``: ISO time of this position. BookOrbit with revisions gives it back
        unchanged until the next save. Default: now.
        """
        safe_book_id = self._safe_path_segment(book_id)
        if not safe_book_id:
            return False
        if self._audiobook_api is None:
            self.get_audiobook_progress(book_id)
        if self._audiobook_api is None:
            # Unanswered probe: falling through to the pre-3.2 route asked for a file id
            # the failed lookup could not supply, and blamed the book instead.
            logger.error(
                "BookOrbit audio: cannot update book %s — BookOrbit's audiobook progress API "
                "did not answer", book_id,
            )
            return False

        if self._audiobook_api == "playback":
            info = self.get_audiobook_info(book_id) or {}
            manifest = self._get_audiobook_manifest(book_id)
            assets = sorted(
                (manifest or {}).get("assets") or [],
                key=lambda item: item.get("sequence", 0),
            )
            playback_id = current_file_id if str(current_file_id or "").startswith("aud_") else None
            if playback_id is None and current_file_id is not None:
                track_ids = [track.get("id") for track in info.get("tracks") or []]
                try:
                    index = track_ids.index(current_file_id)
                    playback_tracks = info.get("playback_tracks") or assets
                    playback_id = playback_tracks[index].get("id") or playback_tracks[index].get("assetId")
                except (ValueError, IndexError, AttributeError):
                    pass
            playback_id = (
                playback_id
                or info.get("primary_playback_id")
                or (assets[0].get("assetId") if assets else None)
            )
            with self._cache_lock:
                state = self._audiobook_playback_states.get(self._normalize_book_id(book_id))
            if not playback_id or not manifest or not manifest.get("revision"):
                logger.error("BookOrbit audio: cannot update book %s — no playback asset", book_id)
                return False
            payload = {
                "assetId": playback_id,
                "positionMs": max(0, round(float(position_seconds) * 1000)),
                "capturedAt": captured_at or datetime.now(timezone.utc)
                .isoformat(timespec="milliseconds")
                .replace("+00:00", "Z"),
                "operationId": str(uuid.uuid4()),
                "baseRevision": int(((state or {}).get("revision") if base_revision is None else base_revision) or 0),
                "manifestRevision": manifest["revision"],
            }
            resp = self._make_request("PUT", f"/api/v1/audiobooks/{safe_book_id}/playback-state", payload)
            if resp is not None and resp.status_code in (200, 201, 204):
                data = self._parse_json(resp)
                if isinstance(data, dict):
                    with self._cache_lock:
                        self._audiobook_playback_states[self._normalize_book_id(book_id)] = data
                logger.info(
                    "BookOrbit audio: book_id=%s → %.2fs (%.1f%%)",
                    book_id, position_seconds, percentage * 100,
                )
                return True
            status = resp.status_code if resp is not None else "no response"
            if status == 409:
                # Someone is listening: their newer position stays, and the next sync starts from it.
                logger.info(
                    "BookOrbit audio: book_id=%s not moved to %.2fs, its position changed since it was read",
                    book_id, position_seconds,
                )
                return False
            if status == 412:
                # Track layout changed: drop it so the next cycle places the position
                # on the new layout; resending this one could land in the wrong track.
                with self._cache_lock:
                    self._audiobook_manifests.pop(self._normalize_book_id(book_id), None)
                    self._detail_cache.pop(self._normalize_book_id(book_id), None)
                logger.error(
                    "BookOrbit audiobook update failed: book_id=%s status=%s "
                    "(manifest changed; refreshing it for the next sync)", book_id, status,
                )
                return False
            logger.error("BookOrbit audiobook update failed: book_id=%s status=%s", book_id, status)
            return False

        if current_file_id is None:
            current_file_id = self._resolve_primary_file_id(book_id, "audiobook")
        coerced_file_id = self._coerce_int_id(current_file_id)
        if coerced_file_id is None:
            if current_file_id is None:
                logger.error("BookOrbit audio: cannot update book %s — no currentFileId", book_id)
            else:
                logger.error("BookOrbit audio: cannot update book %s — no currentFileId (invalid value %r)", book_id, current_file_id)
            return False
        payload = {
            "currentFileId": coerced_file_id,
            "positionSeconds": max(0.0, round(float(position_seconds), 3)),
            "percentage": round(float(percentage) * 100.0, 4),
        }
        resp = self._make_request("PATCH", f"/api/v1/books/{safe_book_id}/audio-progress", payload)
        if resp and resp.status_code in (200, 201, 204):
            logger.info(
                "BookOrbit audio: book_id=%s → %.2fs (%.1f%%)",
                book_id, position_seconds, percentage * 100,
            )
            return True
        status = resp.status_code if resp else "no response"
        logger.error("BookOrbit audiobook update failed: book_id=%s status=%s", book_id, status)
        return False

    # ------------------------------------------------------------------
    # Ebook download (for KOSync hash computation in BookMappingService)
    # ------------------------------------------------------------------

    def download_book(self, book_id, ebook_filename=None, ebook_file_id=None, *,
                      quiet_oversize: bool = False) -> Optional[bytes]:
        """Download the primary ebook file's bytes, or None.

        quiet_oversize: the caller copes with a file over the in-memory cap, so log that at INFO.
        """
        if ebook_filename:
            from src.utils.provider_ebook_files import select_ebook_file
            file = select_ebook_file(self.get_book_detail(book_id, force=True, fresh_only=True), "BookOrbit", ebook_filename, ebook_file_id)
            file_id = file["id"] if file else None
        else:
            file_id = self._resolve_primary_file_id(book_id, "ebook")
        if file_id is None:
            logger.warning("BookOrbit: no primary ebook file to download for book %s", book_id)
            return None
        safe_file_id = self._safe_path_segment(file_id)
        if safe_file_id is None:
            logger.warning("BookOrbit: rejected unsafe file_id %r in download_book", file_id)
            return None
        resp = self._make_request("GET", f"/api/v1/books/files/{safe_file_id}/download", timeout=300, stream=True)
        if resp is None:
            logger.error("BookOrbit ebook download failed for file %s: HTTP no response", file_id)
            return None
        try:
            if resp.status_code != 200:
                logger.error("BookOrbit ebook download failed for file %s: HTTP %s", file_id, resp.status_code)
                return None
            headers = getattr(resp, "headers", None) or {}
            raw_len = headers.get("Content-Length") or headers.get("content-length")
            if raw_len is not None:
                try:
                    if int(raw_len) > self.MAX_EBOOK_MEMORY_BYTES:
                        (logger.info if quiet_oversize else logger.error)(
                            "BookOrbit: ebook file %s exceeds in-memory limit (%s > %d bytes); use download_ebook_to_path",
                            file_id, raw_len, self.MAX_EBOOK_MEMORY_BYTES,
                        )
                        return None
                except (TypeError, ValueError):
                    pass
            if isinstance(resp, requests.Response):
                chunks = []
                total = 0
                for chunk in resp.iter_content(chunk_size=65536):
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > self.MAX_EBOOK_MEMORY_BYTES:
                        (logger.info if quiet_oversize else logger.error)(
                            "BookOrbit: ebook file %s exceeded in-memory limit (%d bytes) during stream",
                            file_id, self.MAX_EBOOK_MEMORY_BYTES,
                        )
                        return None
                    chunks.append(chunk)
                return b"".join(chunks)
            content = resp.content
            if len(content) > self.MAX_EBOOK_MEMORY_BYTES:
                (logger.info if quiet_oversize else logger.error)(
                    "BookOrbit: ebook file %s exceeds in-memory limit (%d > %d bytes)",
                    file_id, len(content), self.MAX_EBOOK_MEMORY_BYTES,
                )
                return None
            return content
        except Exception as exc:
            logger.error("BookOrbit ebook download stream failed for file %s: %s", file_id, exc, exc_info=True)
            return None
        finally:
            close_fn = getattr(resp, "close", None)
            if callable(close_fn):
                close_fn()

    def download_ebook_to_path(self, book_id, ebook_filename: Optional[str], output_path, *, ebook_file_id=None) -> bool:
        """Stream the exact selected publication, or the entry's primary ebook when no file is named.

        A pinned file id without a filename still fails closed: it must not become the primary.
        """
        if ebook_filename is None and ebook_file_id is None:
            file_id = self._resolve_primary_file_id(book_id, "ebook")
            if file_id is None:
                logger.warning("BookOrbit: no primary ebook file to download for book %s", book_id)
                return False
            return bool(self.download_file_to_path(file_id, output_path))
        from src.utils.provider_ebook_files import select_ebook_file
        selected = select_ebook_file(self.get_book_detail(book_id, force=True, fresh_only=True), "BookOrbit", ebook_filename, ebook_file_id)
        return bool(selected and self.download_file_to_path(selected["id"], output_path))

    def download_file_to_path(self, file_id, output_path) -> bool:
        """Stream-download any book file (audio tracks included) directly to disk.

        Audio files run to hundreds of MB, so this never buffers the body in
        memory the way download_book does for ebooks.
        """
        return self._read_book_file(file_id, lambda response: stream_response_to_path(
            response, output_path, expected_size=response_declares_size(response),
        ))

    def fingerprint_file(self, file_id):
        return self._read_book_file(file_id, fingerprint_response) or None

    def _read_book_file(self, file_id, consume):
        safe_file_id = self._safe_path_segment(file_id)
        if safe_file_id is None:
            logger.warning("BookOrbit: rejected unsafe file_id %r in _read_book_file", file_id)
            return False
        token = self._get_fresh_token()
        conditions = get_persistent_condition_logger()
        # Per account: one reader's successful download must not announce another's recovery.
        no_token_key = f"bookorbit_download_no_token:{self._get_base_url()}:{self._get_username()}"
        if not token:
            # Every other failure below logs its cause; without this the caller's error had none.
            conditions.warn(
                logger, no_token_key,
                "BookOrbit file download skipped: not signed in (no API key or login, or login retry "
                "cooling down after a failed login): file_id=%s", file_id,
            )
            return False
        conditions.resolve(
            logger, no_token_key, "BookOrbit file downloads signed in again",
        )
        url = f"{self._get_base_url()}/api/v1/books/files/{safe_file_id}/download"
        headers = {"Authorization": f"Bearer {token}", "Accept-Encoding": "identity"}
        api_key_cond = f"bookorbit_api_key_refused:{self._get_base_url()}"
        auth_retried = False
        attempt = 1
        while attempt <= _DOWNLOAD_ATTEMPTS:
            action = None
            try:
                with self.session.get(url, headers=headers, stream=True, timeout=300) as resp:
                    if self._get_api_key():
                        if resp.status_code == 401:
                            conditions.warn(
                                logger, api_key_cond,
                                "BookOrbit API key refused (401) — revoked, expired, or API keys turned off on the server",
                            )
                            return False
                        conditions.resolve(logger, api_key_cond, "BookOrbit API key accepted again")
                    elif resp.status_code == 401:
                        if not auth_retried:
                            action = "refresh_auth"
                        else:
                            logger.error(
                                "BookOrbit file download failed after token refresh: file_id=%s status=401",
                                file_id,
                            )
                            return False
                    if action is None:
                        if resp.status_code >= 500 and attempt < _DOWNLOAD_ATTEMPTS:
                            logger.warning(
                                "BookOrbit file download got status=%s: file_id=%s, retrying (attempt %s of %s)",
                                resp.status_code, file_id, attempt + 1, _DOWNLOAD_ATTEMPTS,
                            )
                            action = "retry_backoff"
                        elif resp.status_code != 200:
                            logger.error(
                                "BookOrbit file download failed: file_id=%s status=%s",
                                file_id, resp.status_code,
                            )
                            return False
                        else:
                            try:
                                return consume(resp)
                            except IncompleteTransferError as e:
                                logger.error(
                                    "BookOrbit file download incomplete: file_id=%s got=%s expected=%s",
                                    file_id,
                                    e.actual_size,
                                    e.expected_size if e.expected_size is not None else "unknown",
                                    exc_info=True,
                                )
                                return False
            except (requests.ConnectionError, requests.Timeout) as e:
                if attempt < _DOWNLOAD_ATTEMPTS:
                    logger.warning(
                        "BookOrbit file download connection failed: file_id=%s, retrying (attempt %s of %s): %s",
                        file_id, attempt + 1, _DOWNLOAD_ATTEMPTS, e, exc_info=True,
                    )
                    action = "retry_backoff"
                else:
                    logger.error("BookOrbit file download error: file_id=%s: %s", file_id, e, exc_info=True)
                    return False
            except Exception as e:
                logger.error("BookOrbit file download error: file_id=%s: %s", file_id, e, exc_info=True)
                return False

            # Perform token refresh or backoff sleep strictly AFTER closing the streamed response
            # so the connection is returned to the pool before acquiring _token_lock or sleeping.
            if action == "refresh_auth":
                auth_retried = True
                with self._token_lock:
                    if self._token == token:
                        self._token = None
                        self._token_timestamp = 0
                token = self._get_fresh_token()
                if not token:
                    logger.error(
                        "BookOrbit file download aborted: unable to refresh token after 401 for file_id=%s",
                        file_id,
                    )
                    return False
                headers["Authorization"] = f"Bearer {token}"
                continue
            if action == "retry_backoff":
                time.sleep(_DOWNLOAD_RETRY_SECONDS * attempt)
                attempt += 1
                continue
        return False

    def get_cover_bytes(self, book_id) -> tuple:
        """Fetch a book's cover image. Returns (bytes, content_type) or (None, None)."""
        resp = self._make_request("GET", f"/api/v1/books/{book_id}/cover")
        if not resp or resp.status_code != 200:
            return None, None
        return resp.content, resp.headers.get("Content-Type", "image/jpeg")

    # ------------------------------------------------------------------
    # KOReader annotation exchange (kosync-style header auth, NOT JWT)
    # ------------------------------------------------------------------

    _KOSYNC_DEVICE_ID = "bookbridge-hub"
    _KOSYNC_DEVICE_MODEL = "BookBridge"

    @staticmethod
    def normalize_kosync_key(value: str) -> str:
        """BookOrbit's KOReader auth key is md5(sync password); accept either the
        plain password or the already-hashed 32-hex key."""
        import hashlib
        value = str(value or "").strip()
        if not value:
            return ""
        if len(value) == 32 and all(c in "0123456789abcdef" for c in value.lower()):
            return value.lower()
        # BookOrbit's KOReader plugin protocol requires MD5(password) auth keys.
        return hashlib.md5(value.encode("utf-8")).hexdigest()  # nosec B324

    def koreader_login_refused(self, kosync_user: str, kosync_key: str) -> bool:
        """True while a KOReader login BookOrbit refused is waiting for its next try.

        A changed username, password or server is a new login, so it is tried at once.
        """
        login = (self._get_base_url(), kosync_user, kosync_key)
        return time.monotonic() < _koreader_refused_until.get(login, 0.0)

    def _koreader_plugin_request(self, kosync_user: str, kosync_key: str,
                                 path: str, payload: dict,
                                 fallback_payload: Optional[dict] = None) -> Optional[dict]:
        """POST to a BookOrbit /koreader/plugin endpoint with x-auth headers."""
        if not kosync_user or not kosync_key or self.koreader_login_refused(kosync_user, kosync_key):
            return None
        url = f"{self._get_base_url()}{path}"
        headers = {
            "x-auth-user": kosync_user,
            "x-auth-key": kosync_key,
            "Content-Type": "application/json",
        }
        try:
            resp = self.session.post(url, headers=headers, json=payload, timeout=30)
        except Exception as exc:
            logger.error("BookOrbit koreader request failed (%s): %s", path, exc, exc_info=True)
            return None
        if resp.status_code not in (200, 201):
            response_text = (resp.text or "")
            if (fallback_payload is not None and resp.status_code == 400
                    and "sidecarstate" in response_text.lower()
                    and any(word in response_text.lower()
                            for word in ("unknown", "unrecognized", "not allowed", "extra",
                                         "should not exist"))):
                try:
                    resp = self.session.post(url, headers=headers, json=fallback_payload, timeout=30)
                except Exception as exc:
                    logger.error("BookOrbit koreader compatibility retry failed (%s): %s", path, exc,
                                 exc_info=True)
                    return None
                if resp.status_code in (200, 201):
                    return self._parse_json(resp) or {}
                response_text = resp.text or ""
            logger.warning(
                "BookOrbit koreader request %s returned %s: %s",
                path, resp.status_code, response_text[:200],
            )
            if resp.status_code in (401, 429):
                wait = _KOREADER_REFUSED_RETRY_SECONDS if resp.status_code == 401 else _KOREADER_LOCKED_RETRY_SECONDS
                login = (self._get_base_url(), kosync_user, kosync_key)
                with _koreader_refused_lock:
                    # The annotation and page syncs overlap: a late 429 must not shorten a 401's wait.
                    _koreader_refused_until[login] = max(
                        _koreader_refused_until.get(login, 0.0), time.monotonic() + wait)
            return None
        return self._parse_json(resp) or {}

    def _manifest_page(self, login: tuple, size: int, cursor: Optional[str] = None) -> dict:
        """Read one original-variant manifest page using only KOReader auth."""
        base, _, user, key = login
        params = {"variant": "original", "size": size}
        if cursor is not None:
            params["cursor"] = cursor
        resp = self.session.get(
            f"{base}/api/v1/koreader/plugin/catalog/manifest",
            headers={"x-auth-user": user, "x-auth-key": key},
            params=params, timeout=30, allow_redirects=False,
        )
        if resp.status_code == 401:
            with _manifest_refused_lock:
                _manifest_refused_logins.add(login)
        if resp.status_code != 200:
            raise RuntimeError(f"manifest HTTP {resp.status_code}")
        page = resp.json()
        if (not isinstance(page, dict)
                or not isinstance(page.get("manifestVersion"), str)
                or not page["manifestVersion"]
                or type(page.get("restartRequired")) is not bool
                or type(page.get("hasNext")) is not bool
                or not isinstance(page.get("items"), list)):
            raise ValueError("invalid manifest page contract")
        if page["hasNext"]:
            if not isinstance(page.get("nextCursor"), str) or not page["nextCursor"]:
                raise ValueError("missing manifest cursor")
        elif page.get("nextCursor") is not None:
            raise ValueError("unexpected final manifest cursor")
        return page

    @staticmethod
    def _add_manifest_page(index: dict, page: dict, seen_books: set) -> None:
        """Validate and accumulate file identities, retaining every collision."""
        for book in page["items"]:
            if (not isinstance(book, dict) or type(book.get("id")) is not int
                    or book["id"] <= 0 or not isinstance(book.get("files"), list)):
                raise ValueError("invalid manifest book")
            bid = book["id"]
            if bid in seen_books:
                raise ValueError("duplicate manifest book")
            seen_books.add(bid)
            for f in book["files"]:
                if (not isinstance(f, dict) or type(f.get("id")) is not int or f["id"] <= 0
                        or not isinstance(f.get("format"), str)):
                    raise ValueError("invalid manifest file")
                if f["format"].lower() not in _EBOOK_FORMATS:
                    continue
                if f.get("downloadVariant") != "original" or "fileHash" not in f:
                    raise ValueError("manifest did not return original file hashes")
                h = f["fileHash"]
                if h is None:
                    continue
                if not isinstance(h, str) or not re.fullmatch(r"[0-9a-fA-F]{32}", h):
                    raise ValueError("invalid manifest file hash")
                index.setdefault(h.lower(), set()).add((bid, f["id"]))

    def clear_koreader_hash_index(self) -> None:
        """Discard a snapshot when its reader no longer has eligible credentials."""
        with self._manifest_lock, self._cache_lock:
            self._manifest_identity = None
            self._manifest_index = None
            self._manifest_valid = False

    def koreader_hash_index(self, kosync_user: str, kosync_key: str, *,
                            user_id: Optional[int] = None) -> Optional[dict]:
        """Build/check a complete reader-scoped manifest in a background worker.

        Never holds the detail-cache lock during network I/O. Unavailable and
        incomplete manifests are not misses; retain earlier collision evidence
        for the same login, but do not use stale snapshots to select a hit.
        """
        if not kosync_user or not kosync_key:
            return None
        login = (self._get_base_url(), user_id, kosync_user, kosync_key)
        warning = f"bookorbit_manifest_index:{user_id}"
        conditions = get_persistent_condition_logger()
        with self._manifest_lock:
            with self._cache_lock:
                if self._manifest_identity != login:
                    self._manifest_identity = login
                    self._manifest_index = None
                    self._manifest_valid = False
                    self._manifest_version = None
                snapshot = self._manifest_index if self._manifest_valid else None
            with _manifest_refused_lock:
                refused = login in _manifest_refused_logins
            if refused:
                return None
            now = time.monotonic()
            if snapshot is not None and now - self._manifest_checked_at < _MANIFEST_VERSION_CHECK_SECONDS:
                return snapshot
            try:
                if snapshot is not None:
                    check = self._manifest_page(login, 1)
                    if not check["restartRequired"]:
                        self._add_manifest_page({}, check, set())
                    if (not check["restartRequired"]
                            and check["manifestVersion"] == self._manifest_version):
                        self._manifest_checked_at = time.monotonic()
                        conditions.resolve(logger, warning, "BookOrbit manifest index recovered for reader %s", user_id)
                        return snapshot
                # Version changes can occur without restartRequired.
                for attempt in range(2):
                    index, seen_books, cursors = {}, set(), set()
                    cursor, version = None, None
                    for _ in range(_MANIFEST_MAX_PAGES):
                        page = self._manifest_page(login, _MANIFEST_PAGE_SIZE, cursor)
                        current = page["manifestVersion"]
                        if page["restartRequired"] or (version is not None and current != version):
                            break
                        version = current
                        self._add_manifest_page(index, page, seen_books)
                        if not page["hasNext"]:
                            with self._cache_lock:
                                self._manifest_index = index
                                self._manifest_version = version
                                self._manifest_valid = True
                                self._manifest_checked_at = time.monotonic()
                            conditions.resolve(logger, warning, "BookOrbit manifest index recovered for reader %s", user_id)
                            return index
                        cursor = page["nextCursor"]
                        if cursor in cursors or not page["items"]:
                            raise ValueError("manifest cursor did not advance")
                        cursors.add(cursor)
                    else:
                        raise ValueError("manifest page limit exceeded")
                raise ValueError("manifest changed twice during enumeration")
            except Exception as exc:
                with self._cache_lock:
                    self._manifest_valid = False
                reason = str(exc) if type(exc) in (ValueError, RuntimeError) else type(exc).__name__
                conditions.warn(logger, warning, "BookOrbit manifest index unavailable for reader %s: %s",
                                user_id, reason)
                return None

    def cached_manifest_hash_entries(self, doc_hash: str) -> set:
        """Read only in-memory evidence, never refresh the manifest on a request."""
        with self._cache_lock:
            return set((self._manifest_index or {}).get(doc_hash.lower(), set()))

    def koreader_upload_page_stats(self, kosync_user: str, kosync_key: str, device_id: str,
                                   device_model: str, books: list) -> Optional[dict]:
        """Preserve the source KOReader UUID. This is not the bridge's own activity."""
        if not device_id or len(device_id) > 100:
            return None
        return self._koreader_plugin_request(kosync_user, kosync_key, '/api/v1/koreader/plugin/page-stats', {
            'deviceId': device_id, 'deviceModel': device_model[:100],
            'pluginVersion': 'bridge-page-relay-1', 'books': books,
        })

    def _koreader_device_fields(self) -> dict:
        from src.utils.time_utils import utcnow
        return {
            "deviceId": self._KOSYNC_DEVICE_ID,
            "deviceModel": self._KOSYNC_DEVICE_MODEL,
            "pluginVersion": "bridge-1.0",
            "deviceTime": utcnow().strftime("%Y-%m-%d %H:%M:%S"),
        }

    def koreader_exchange_annotations(self, kosync_user: str, kosync_key: str,
                                      books: list) -> Optional[dict]:
        """Two-way annotation exchange (the bridge acts as a KOReader device).

        Returns ``{results: [{hash, toApply: {add, edit, delete}, more, ...}],
        unmatched: [hash...]}`` or None on failure."""
        payload = dict(self._koreader_device_fields(), books=books)
        fallback = None
        if any("sidecarState" in book for book in books):
            fallback = dict(
                payload,
                books=[{key: value for key, value in book.items() if key != "sidecarState"}
                       for book in books],
            )
        return self._koreader_plugin_request(
            kosync_user, kosync_key, "/api/v1/koreader/plugin/annotations/exchange", payload,
            fallback_payload=fallback,
        )

    def koreader_exchange_annotations_ack(self, kosync_user: str, kosync_key: str,
                                          books: list) -> bool:
        payload = dict(self._koreader_device_fields(), books=books)
        result = self._koreader_plugin_request(
            kosync_user, kosync_key, "/api/v1/koreader/plugin/annotations/exchange-ack", payload
        )
        return result is not None

    # ------------------------------------------------------------------
    # Reading sessions (per file)
    #
    # BookOrbit logs its own session whenever the reading happened in ITS OWN web
    # reader or web player, so an estimated session posted for the same span
    # double-counts it (#424). It logs nothing when the progress arrived from a
    # third-party app that only writes position — verified live 2026-08-31: a book
    # played in BookOrbit's web player got BookOrbit's own session (endProgress
    # 15.068159 — six decimals, where we round to two), while a book listened to in
    # an external player had 25 of 25 sessions written solely by the bridge.
    # Both are the same call here: ask what BookOrbit already has, skip if it has it.

    @staticmethod
    def _parse_session_timestamp(value: Optional[str]) -> Optional[float]:
        """Parse a BookOrbit session ISO-8601 timestamp into a POSIX timestamp."""
        if not value:
            return None
        from datetime import datetime
        try:
            return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
        except (TypeError, ValueError):
            return None

    def find_overlapping_session(
        self,
        book_ids,
        start_progress: float,
        end_progress: float,
        end_time: float,
        window_seconds: int = _SESSION_DEDUPE_WINDOW_SECONDS,
    ) -> Optional[dict]:
        """Return the first existing session overlapping this reading, if any.

        Thin wrapper over :meth:`find_covering_sessions` for callers that only need
        to know whether anything overlaps at all.
        """
        matches = self.find_covering_sessions(
            book_ids, start_progress, end_progress, end_time, window_seconds,
        )
        return matches[0] if matches else None

    def find_covering_sessions(
        self,
        book_ids,
        start_progress: float,
        end_progress: float,
        end_time: float,
        window_seconds: int = _SESSION_DEDUPE_WINDOW_SECONDS,
    ) -> list[dict]:
        """Return every existing session overlapping the same reading.

        All of them, not just the first: an aggregated session covers a long span,
        and a caller has to weigh how much of that span BookOrbit already logged
        before deciding to skip it. Suppressing a whole session on one sliver of
        overlap would lose most of the reading it represents.

        Matching is by progress range rather than timestamp: BookOrbit stamps its
        session when the reader flushes it, while ours is backdated from the poll
        that noticed the movement, so the two windows are offset by up to a poll
        interval even for identical reading. ``window_seconds`` only bounds how far
        back to look so an unrelated re-read of the same pages is not mistaken for
        this one.

        The search deliberately spans **formats**: a stretch of a book is consumed
        once whether it was read or listened to, and BookBridge itself syncs the
        position from one format onto the other, so an audiobook session and an
        ebook session over the same percentages are the same reading counted twice.
        ``book_ids`` therefore takes every BookOrbit id for the work — audio and
        ebook are separate books in BookOrbit and keep separate session lists.

        Progress args are 0-1 fractions; BookOrbit's session fields are 0-100.
        Returns the matching session dicts, each carrying BookOrbit's own 0-100
        ``endProgress``/``progressDelta``, newest-first per book.
        """
        if isinstance(book_ids, (str, int)):
            book_ids = [book_ids]
        wanted = []
        for raw in book_ids or ():
            if isinstance(raw, bool):
                continue
            try:
                value = int(raw)
            except (TypeError, ValueError):
                continue
            if value not in wanted:
                wanted.append(value)
        if not wanted:
            return []

        matches = []
        lo = min(float(start_progress), float(end_progress)) * 100
        hi = max(float(start_progress), float(end_progress)) * 100
        for book_id in wanted:
            resp = self._make_request("GET", f"/api/v1/books/{book_id}/sessions")
            if not resp or resp.status_code != 200:
                raise RuntimeError(
                    f"BookOrbit session lookup for book {book_id} failed "
                    f"(status={getattr(resp, 'status_code', None)})"
                )
            data = self._parse_json(resp)
            if not isinstance(data, dict) or not isinstance(data.get("items"), list):
                raise RuntimeError(
                    f"BookOrbit session lookup for book {book_id} returned "
                    "a malformed response"
                )
            items = data["items"]
            for session in items:
                if not isinstance(session, dict):
                    continue
                ended = self._parse_session_timestamp(session.get("endedAt"))
                if ended is None or abs(ended - float(end_time)) > window_seconds:
                    continue
                try:
                    s_end = float(session.get("endProgress") or 0)
                    s_start = s_end - float(session.get("progressDelta") or 0)
                except (TypeError, ValueError):
                    continue
                s_lo, s_hi = min(s_start, s_end), max(s_start, s_end)
                if min(hi, s_hi) - max(lo, s_lo) > _SESSION_OVERLAP_EPSILON_PCT:
                    matches.append(session)
        return matches
    # ------------------------------------------------------------------

    def _resolve_pinned_session_file_and_kind(
        self, book_id: int, requested_kind: str, book_file_id
    ) -> tuple[Optional[int], str]:
        """Validate a pinned book_file_id against fresh book detail and infer its session kind."""
        safe_target_id = self._safe_path_segment(book_file_id)
        if not safe_target_id:
            return None, requested_kind
        detail = self.get_book_detail(book_id, force=True, fresh_only=True)
        files = detail.get("files") if isinstance(detail, dict) else None
        if not isinstance(files, list):
            return None, requested_kind
        matched = next(
            (
                file for file in files
                if isinstance(file, dict)
                and self._safe_path_segment(file.get("id")) == safe_target_id
            ),
            None,
        )
        if matched is None:
            return None, requested_kind
        raw_fmt = matched.get("format")
        if not raw_fmt:
            raw_name = matched.get("filename") or matched.get("fileName")
            raw_fmt = Path(raw_name).suffix if isinstance(raw_name, str) else ""
        fmt = str(raw_fmt or "").strip().lstrip(".").strip().lower()
        resolved_id = matched["id"]
        if fmt in _AUDIO_FORMATS:
            return resolved_id, "audiobook"
        if fmt in _EBOOK_FORMATS:
            return resolved_id, "ebook"
        return resolved_id, requested_kind

    def _resolve_session_file_and_kind(
        self, book_id: int, requested_kind: str, book_file_id: Optional[int]
    ) -> tuple[Optional[int], str]:
        """Resolve the target file_id and its matching session kind (audiobook vs ebook).

        When an audio-leader session falls back to an ebook file (either directly or
        via a pinned ``book_file_id``), report ``"ebook"`` so BookOrbit receives
        ``sessionType: "read"`` instead of posting ``"listen"`` against an EPUB file.
        """
        kind = "audiobook" if str(requested_kind or "").strip().lower() in ("audiobook", "audio") else "ebook"
        if not self._safe_path_segment(book_id):
            return None, kind
        if book_file_id is not None:
            return self._resolve_pinned_session_file_and_kind(book_id, kind, book_file_id)

        kinds = ("audiobook", "ebook") if kind == "audiobook" else (kind,)
        for candidate_kind in kinds:
            file_id = self._resolve_primary_file_id(book_id, candidate_kind)
            if file_id is not None:
                return file_id, candidate_kind
        return None, kind

    def create_reading_session(
        self,
        book_id: int,
        start_time: float,
        end_time: float,
        start_progress: float,
        end_progress: float,
        book_type: Optional[str] = None,
        start_location: Optional[str] = None,
        end_location: Optional[str] = None,
        *, duration_seconds: Optional[int] = None, session_id: Optional[str] = None,
        book_file_id: Optional[int] = None,
    ) -> bool:
        """Record a reading session on the book's primary file.

        Progress args are 0-1 fractions; BookOrbit's session fields are 0-100.
        """
        start_time = round(float(start_time) * 1000) / 1000
        end_time = round(float(end_time) * 1000) / 1000
        elapsed = (round(end_time * 1000) - round(start_time * 1000)) // 1000
        duration_seconds = int(min(elapsed, duration_seconds)
                               if duration_seconds is not None else elapsed)
        if duration_seconds <= 0:
            return False
        max_duration = 14400  # cap at 4h, mirroring the Grimmory client
        if duration_seconds > max_duration:
            duration_seconds = max_duration

        kind = "audiobook" if (book_type or "").lower() in ("audiobook", "audio") else "ebook"
        file_id, resolved_kind = self._resolve_session_file_and_kind(book_id, kind, book_file_id)
        safe_file_id = self._safe_path_segment(file_id)
        if not safe_file_id:
            logger.debug("BookOrbit: no file to attach reading session for book %s%s", book_id,
                         " (invalid file id)" if file_id else "")
            return False

        import uuid
        from datetime import datetime, timezone

        start_pct = round(float(start_progress) * 100, 2) if start_progress is not None else None
        end_pct = round(float(end_progress) * 100, 2) if end_progress is not None else None
        payload = {
            "sessionId": session_id or str(uuid.uuid5(uuid.NAMESPACE_URL, json.dumps(
                [self._get_base_url(), book_id, file_id, start_time, end_time,
                 duration_seconds, start_progress, end_progress, resolved_kind], separators=(',', ':')
            ))),
            "startedAt": datetime.fromtimestamp(start_time, tz=timezone.utc).isoformat(timespec='milliseconds'),
            "endedAt": datetime.fromtimestamp(end_time, tz=timezone.utc).isoformat(timespec='milliseconds'),
            "durationSeconds": duration_seconds,
            "progressDelta": round(end_pct - start_pct, 2) if start_pct is not None and end_pct is not None else None,
            "endProgress": end_pct,
            "sessionType": "listen" if resolved_kind == "audiobook" else "read",
        }
        resp = self._make_request("POST", f"/api/v1/books/files/{safe_file_id}/sessions", payload)
        if resp and resp.status_code in (200, 201, 202, 204):
            logger.debug(
                "BookOrbit: recorded reading session for book %s file %s (%ds, %s%%->%s%%)",
                book_id, file_id, duration_seconds, start_pct, end_pct,
            )
            return True
        status = resp.status_code if resp else "no response"
        logger.debug("BookOrbit: failed to record session for book %s: %s", book_id, status)
        return False

    # ------------------------------------------------------------------
    # Collections (writable manual shelves — used for "Up Next"/Kobo)
    # ------------------------------------------------------------------

    def get_all_shelves(self) -> list:
        """Return all collections as dicts ``{id, name, ...}`` (shelf parity)."""
        resp = self._make_request("GET", "/api/v1/collections")
        if not resp or resp.status_code != 200:
            return []
        data = self._parse_json(resp)
        return data if isinstance(data, list) else []

    @staticmethod
    def _shelf_key(name: str) -> str:
        """Collection-name identity as BookOrbit resolves it.

        Every name comparison must go through this: BookOrbit matches collections
        case-insensitively, so any caller that compares raw names can decide two
        spellings are different shelves while the server treats them as one.
        """
        return (name or "").strip().lower()

    def _get_collection_id(self, name: str) -> Optional[int]:
        if not name:
            return None
        target = self._shelf_key(name)
        for col in self.get_all_shelves():
            if isinstance(col, dict) and self._shelf_key(col.get("name")) == target:
                return col.get("id")
        return None

    @staticmethod
    def _response_text_preview(response, limit: int = 300) -> str:
        try:
            return (response.text or "")[:limit]
        except Exception:
            return "<unavailable>"

    def ensure_shelf_exists(self, name: str, icon: str = "bookmark") -> Optional[int]:
        cid = self._get_collection_id(name)
        if cid is not None:
            return cid
        resp = self._make_request("POST", "/api/v1/collections", {"name": name, "icon": icon})
        # Use `is not None`: requests.Response.__bool__ is False for >=400 status
        # codes, so a truthiness check would report a real 4xx as "No response".
        if resp is not None and resp.status_code in (200, 201):
            data = self._parse_json(resp)
            if isinstance(data, dict) and data.get("id") is not None:
                return data.get("id")
        # Include the status and body: BookOrbit requires the `icon` field here
        # (a name-only body is a 400), so a future payload-contract change is only
        # diagnosable if the rejection detail reaches the log.
        logger.error(
            "BookOrbit: failed to create collection '%s' (status=%s, body=%s)",
            name,
            resp.status_code if resp is not None else "No response",
            self._response_text_preview(resp) if resp is not None else "<unavailable>",
        )
        return None

    def list_books_on_shelf(self, shelf_name: str) -> list:
        """List books on a collection, enriched with the primary ebook filename.

        Returns dicts shaped for ShelfWatchService: ``{id, title, author, fileName, language, editionAudioIds, seriesName, seriesIndex}``.
        Resolving the filename per book also seeds the filename→id index so a
        subsequent ``move_between_shelves(filename, ...)`` can map back to the id.
        """
        cid = self._get_collection_id(shelf_name)
        safe_cid = self._safe_path_segment(cid)
        if not safe_cid:
            return []
        resp = self._make_request("GET", f"/api/v1/collections/{safe_cid}/books")
        if not resp or resp.status_code != 200:
            return []
        data = self._parse_json(resp)
        items = data.get("items") if isinstance(data, dict) else (data if isinstance(data, list) else [])
        ids = self.discovery_library_ids()
        out = []
        for raw in items or []:
            if not isinstance(raw, dict):
                continue
            book_id = raw.get("id")
            if ids and raw.get("libraryId") is not None and not self._discovery_library_allows(raw, ids):
                continue
            detail = self.get_book_detail(book_id)
            if not self._discovery_library_allows(raw, ids, detail):
                continue
            filename = ""
            pf = None
            if detail:
                pf = self._primary_file(detail, kind="ebook") or self._primary_file(detail)
                filename = (pf or {}).get("filename") or ""
            out.append({
                "id": book_id,
                "title": (raw.get("title") or "").strip(),
                "author": self._format_authors(raw.get("authors")),
                "fileName": filename,
                **({"sourceFileId": pf["id"]} if pf and pf.get("id") is not None else {}),
                "language": self._card_language(raw, detail),
                "editionAudioIds": self._cached_edition_audio_ids(raw),
                "seriesName": (detail or {}).get("seriesName"),
                "seriesIndex": (detail or {}).get("seriesIndex"),
            })
        return out

    def list_continue_reading_books(self, min_progress: float = 0.0, limit: int = 100) -> list:
        """List this user's in-progress ebooks via the Continue Reading scroller.

        ``GET /api/v1/dashboard/scrollers/continue-reading`` returns only this
        user's in-progress non-audio books (0 < progress < 100, not marked
        read/abandoned) as ``{"books": [...], "total": N}``. Entries below
        *min_progress* (percent, 0-100; a null/invalid value coerces to 0) are
        dropped before resolving each kept book's primary ebook filename via
        its detail — the same lookup ``list_books_on_shelf`` uses.

        Returns dicts shaped for ShelfWatchService's reading-watch pass:
        ``{id, title, author, fileName, progress, language, editionAudioIds, seriesName, seriesIndex}``.
        """
        safe_limit = self._coerce_limit(limit)
        resp = self._make_request(
            "GET", f"/api/v1/dashboard/scrollers/continue-reading?limit={safe_limit}"
        )
        if not resp or resp.status_code != 200:
            return []
        data = self._parse_json(resp)
        items = data.get("books") if isinstance(data, dict) else None
        ids = self.discovery_library_ids()
        out = []
        for raw in items or []:
            if not isinstance(raw, dict):
                continue
            try:
                progress = float(raw.get("readingProgress") or 0.0)
            except (TypeError, ValueError):
                progress = 0.0
            if progress < min_progress:
                continue
            book_id = raw.get("id")
            if ids and raw.get("libraryId") is not None and not self._discovery_library_allows(raw, ids):
                continue
            detail = self.get_book_detail(book_id)
            if not self._discovery_library_allows(raw, ids, detail):
                continue
            filename = ""
            pf = None
            if detail:
                pf = self._primary_file(detail, kind="ebook") or self._primary_file(detail)
                filename = (pf or {}).get("filename") or ""
            out.append({
                "id": book_id,
                "title": (raw.get("title") or "").strip(),
                "author": self._format_authors(raw.get("authors")),
                "fileName": filename,
                **({"sourceFileId": pf["id"]} if pf and pf.get("id") is not None else {}),
                "progress": progress,
                "language": self._card_language(raw, detail),
                "editionAudioIds": self._cached_edition_audio_ids(raw),
                "seriesName": (detail or {}).get("seriesName"),
                "seriesIndex": (detail or {}).get("seriesIndex"),
            })
        return out

    def list_continue_listening_books(self, limit: int = 100) -> list:
        """This user's in-progress audiobooks (Continue Listening scroller) with their ebook editions.

        Returns ``{id, title, language, editionEbookIds}``; the ebook ids come from the card's
        `linked` group, else from the list cache.
        """
        safe_limit = self._coerce_limit(limit)
        resp = self._make_request(
            "GET", f"/api/v1/dashboard/scrollers/continue-listening?limit={safe_limit}"
        )
        if not resp or resp.status_code != 200:
            return []
        data = self._parse_json(resp)
        items = data.get("books") if isinstance(data, dict) else None
        out = []
        for raw in items or []:
            if not isinstance(raw, dict) or raw.get("id") is None:
                continue
            cached = self.get_book_by_id(raw["id"], allow_refresh=False) or {}
            out.append({
                "id": raw["id"],
                "title": (raw.get("title") or cached.get("title") or "").strip(),
                "language": str(raw.get("language") or cached.get("language") or "").strip(),
                "editionEbookIds": self._edition_ids(raw, "ebook") or cached.get("editionEbookIds") or [],
            })
        return out

    def _resolve_book_id_for_filename(self, filename: str) -> Optional[int]:
        with self._cache_lock:
            bid = self._filename_index.get(Path(filename).name.lower())
        if bid is not None:
            return bid
        info = self.find_book_by_filename(filename)
        return info.get("id") if info else None

    def add_book_id_to_shelf(self, book_id, shelf_name: str = None) -> bool:
        """Add a known BookOrbit book id to a collection (no filename lookup)."""
        int_book_id = self._coerce_int_id(book_id)
        if int_book_id is None:
            return False
        shelf_name = shelf_name or resolve_setting(self._creds, "BOOKORBIT_SHELF_NAME", "")
        cid = self.ensure_shelf_exists(shelf_name.strip() or "Kobo")
        safe_cid = self._safe_path_segment(cid)
        if not safe_cid:
            return False
        resp = self._make_request(
            "POST", f"/api/v1/collections/{safe_cid}/books", {"bookIds": [int_book_id]}
        )
        return bool(resp and resp.status_code in (200, 201, 204))

    def remove_book_id_from_shelf(self, book_id, shelf_name: str = None) -> bool:
        int_book_id = self._coerce_int_id(book_id)
        if int_book_id is None:
            return False
        shelf_name = shelf_name or resolve_setting(self._creds, "BOOKORBIT_SHELF_NAME", "Kobo")
        cid = self._get_collection_id(shelf_name)
        safe_cid = self._safe_path_segment(cid)
        if not safe_cid:
            return False
        resp = self._make_request(
            "DELETE", f"/api/v1/collections/{safe_cid}/books", {"bookIds": [int_book_id]}
        )
        return bool(resp and resp.status_code in (200, 201, 204))

    def add_to_shelf(self, ebook_filename: str, shelf_name: str = None) -> bool:
        book_id = self._resolve_book_id_for_filename(ebook_filename)
        return self.add_book_id_to_shelf(book_id, shelf_name)

    def remove_from_shelf(self, ebook_filename: str, shelf_name: str = None) -> bool:
        shelf_name = shelf_name or resolve_setting(self._creds, "BOOKORBIT_SHELF_NAME", "Kobo")
        cid = self._get_collection_id(shelf_name)
        book_id = self._resolve_book_id_for_filename(ebook_filename)
        safe_cid = self._safe_path_segment(cid)
        int_book_id = self._coerce_int_id(book_id)
        if not safe_cid or int_book_id is None:
            return False
        resp = self._make_request(
            "DELETE", f"/api/v1/collections/{safe_cid}/books", {"bookIds": [int_book_id]}
        )
        return bool(resp and resp.status_code in (200, 201, 204))

    def move_between_shelves(self, ebook_filename: str, from_shelf: str, to_shelf: str) -> bool:
        if not ebook_filename or not from_shelf or not to_shelf:
            return False
        # Compare on the resolved key, not the raw string: "Kobo" and "kobo" are one
        # collection to BookOrbit, so a case-sensitive guard fell through to
        # add-then-remove against that single collection and unshelved the book.
        if self._shelf_key(from_shelf) == self._shelf_key(to_shelf):
            return True
        book_id = self._resolve_book_id_for_filename(ebook_filename)
        if book_id is None:
            return False
        if not self.add_book_id_to_shelf(book_id, to_shelf):
            return False
        return self.remove_book_id_from_shelf(book_id, from_shelf)
