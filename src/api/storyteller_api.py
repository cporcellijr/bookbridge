import base64
import json
import logging
import mimetypes
import os
import re
import shutil
import tempfile
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional, Tuple
from urllib.parse import unquote

import requests

from src.utils.file_transfers import (
    IncompleteTransferError,
    copy_file_to_path,
    response_declares_size,
    stream_response_to_path,
)
from src.sync_clients.sync_client_interface import LocatorResult
from src.utils.logging_utils import get_persistent_condition_logger, sanitize_log_data
from src.utils.audio_duration import probe_duration_seconds
from src.utils.smil_extractor import AUDIO_DURATIONS_ENTRY
from src.utils.user_config import resolve_setting

logger = logging.getLogger(__name__)


def _validate_epub_zip(path: Path) -> None:
    """Reject a readaloud artifact whose zip is truncated or corrupt.

    A short EPUB3 can otherwise sit in the cache looking usable and fail much
    later inside parsing, so the CRC check happens before the file is published.
    """
    try:
        with zipfile.ZipFile(path) as archive:
            broken = archive.testzip()
            if broken is not None:
                raise IncompleteTransferError(
                    f"corrupt entry {broken} in downloaded EPUB {path}",
                    actual_size=path.stat().st_size,
                )
            if not archive.namelist():
                raise IncompleteTransferError(
                    f"empty EPUB archive {path}", actual_size=path.stat().st_size
                )
    except zipfile.BadZipFile as e:
        raise IncompleteTransferError(
            f"downloaded EPUB {path} is not a valid zip: {e}",
            actual_size=path.stat().st_size,
        ) from e


class StorytellerAPIClient:
    # Audio resources embedded in a ReadAloud EPUB. The bridge only needs the
    # XHTML + SMIL media overlays to compute valid sync locators, so these are
    # stripped when caching a slim copy for locator work.
    _AUDIO_EXTENSIONS = frozenset({
        ".mp3", ".m4a", ".m4b", ".aac", ".opus", ".ogg", ".oga",
        ".wav", ".flac", ".mp4", ".m4v",
    })

    def __init__(self, credentials: dict = None):
        # `credentials` (multi-user) overrides per-user keys (STORYTELLER_USER/
        # PASSWORD/ENABLED); the server URL stays global. None => global client.
        self._creds = credentials
        raw_url = resolve_setting(credentials, "STORYTELLER_API_URL", "").rstrip('/')
        if raw_url and not raw_url.lower().startswith(('http://', 'https://')):
            raw_url = f"http://{raw_url}"
        self.base_url = raw_url
        self.username = resolve_setting(credentials, "STORYTELLER_USER")
        self.password = resolve_setting(credentials, "STORYTELLER_PASSWORD")
        self._book_cache: Dict[str, Dict] = {}
        self._cache_timestamp = 0
        self._token = None
        self._token_expire_timestamp = 0
        self.session = requests.Session()
        self.session.headers.update({"Content-Type": "application/json"})
        self._filename_to_book_cache = {}  # Cache filename -> book mapping

    def clear_cache(self):
        """Call at start of each sync cycle to refresh."""
        self._filename_to_book_cache = {}
        self._book_cache = {}

    def is_configured(self):
        enabled_val = str(resolve_setting(self._creds, "STORYTELLER_ENABLED", "")).lower()
        if enabled_val == 'false':
            return False
        # A blank STORYTELLER_API_URL leaves base_url empty; without this guard the
        # client reports configured and builds requests against an empty base URL
        # instead of being cleanly skipped.
        return bool(self.base_url and self.username and self.password)

    @staticmethod
    def _token_expiry_epoch(expires_in) -> float:
        """Convert Storyteller's millisecond token TTL into an epoch timestamp."""
        try:
            ttl_seconds = float(expires_in) / 1000.0
        except (TypeError, ValueError):
            ttl_seconds = 15 * 60
        return time.time() + max(ttl_seconds - 30, 60)

    @staticmethod
    def _coerce_float(value, *, percentage: bool = False) -> Optional[float]:
        try:
            result = float(value)
        except (TypeError, ValueError):
            return None
        if percentage and result > 1.0:
            result = result / 100.0
        return result

    @staticmethod
    def _coerce_int(value) -> Optional[int]:
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _coerce_timestamp(value) -> int:
        numeric = StorytellerAPIClient._coerce_int(value)
        if numeric is not None:
            return numeric
        if isinstance(value, str):
            try:
                parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=timezone.utc)
                return int(parsed.timestamp() * 1000)
            except ValueError:
                pass
        return 0

    def _get_fresh_token(self) -> Optional[str]:
        if self._token and time.time() < self._token_expire_timestamp:
            return self._token
        if not self.username or not self.password:
            return None

        attempts = [
            ("/api/v2/token", {"usernameOrEmail": self.username, "password": self.password}),
            ("/api/token", {"username": self.username, "password": self.password}),
        ]
        for endpoint, payload in attempts:
            try:
                response = requests.post(
                    f"{self.base_url}{endpoint}",
                    data=payload,
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                    timeout=10
                )
                if response.status_code == 200:
                    data = response.json()
                    token = data.get("access_token")
                    if token:
                        self._token = token
                        self._token_expire_timestamp = self._token_expiry_epoch(data.get("expires_in"))
                        return self._token
                elif response.status_code not in (400, 404, 405, 422):
                    logger.debug(f"Storyteller login via {endpoint} returned {response.status_code}")
            except Exception as e:
                logger.error(f"Storyteller login error via {endpoint}: {e}", exc_info=True)
        return None

    @staticmethod
    def _library_timeout() -> float:
        """Read timeout (seconds) for whole-library requests, from STORYTELLER_LIBRARY_TIMEOUT."""
        raw = os.environ.get("STORYTELLER_LIBRARY_TIMEOUT", "10")
        try:
            value = float(str(raw).strip())
        except (TypeError, ValueError):
            value = float("nan")
        if value != value:
            get_persistent_condition_logger().warn(
                logger,
                "storyteller_library_timeout_invalid",
                "⚠️ Invalid STORYTELLER_LIBRARY_TIMEOUT value, using 10s",
            )
            return 10.0
        return min(300.0, max(5.0, value))

    def _library_request_timeout(self) -> tuple:
        """requests timeout tuple (connect, read) for whole-library requests."""
        return (10, self._library_timeout())

    def _make_request(self, method: str, endpoint: str, json_data: dict = None,
                      timeout: Any = 10) -> Optional[requests.Response]:
        token = self._get_fresh_token()
        if not token: return None
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        try:
            url = f"{self.base_url}{endpoint}"
            if method.upper() == "GET":
                response = self.session.get(url, headers=headers, timeout=timeout)
            elif method.upper() == "POST":
                response = self.session.post(url, headers=headers, json=json_data, timeout=timeout)
            elif method.upper() == "PUT":
                response = self.session.put(url, headers=headers, json=json_data, timeout=timeout)
            elif method.upper() == "DELETE":
                response = self.session.delete(url, headers=headers, json=json_data, timeout=timeout)
            else: return None

            if response.status_code == 401:
                self._token = None
                token = self._get_fresh_token()
                if not token: return None
                headers["Authorization"] = f"Bearer {token}"
                if method.upper() == "GET":
                    response = self.session.get(url, headers=headers, timeout=timeout)
                elif method.upper() == "POST":
                    response = self.session.post(url, headers=headers, json=json_data, timeout=timeout)
                elif method.upper() == "PUT":
                    response = self.session.put(url, headers=headers, json=json_data, timeout=timeout)
                elif method.upper() == "DELETE":
                    response = self.session.delete(url, headers=headers, json=json_data, timeout=timeout)
            return response
        except requests.exceptions.ReadTimeout as e:
            logger.error(f"❌ Storyteller API request failed ('{method}' '{endpoint}'): {e}", exc_info=True)
            read_timeout = timeout[1] if isinstance(timeout, tuple) else timeout
            logger.warning(
                f"⚠️ Storyteller did not answer '{endpoint}' within {read_timeout:g}s — "
                f"raise Settings → Storyteller → Library Timeout if your library is large",
                exc_info=True,
            )
            return None
        except Exception as e:
            logger.error(f"❌ Storyteller API request failed ('{method}' '{endpoint}'): {e}", exc_info=True)
            return None

    def check_connection(self) -> bool:
        return bool(self._get_fresh_token())

    def _refresh_book_cache(self) -> bool:
        response = self._make_request("GET", "/api/v2/books", timeout=self._library_request_timeout())
        if response and response.status_code == 200:
            books = response.json()
            self._book_cache = {}
            for book in books:
                title = book.get('title', '').lower()
                self._book_cache[title] = {
                    'id': book.get('id'),
                    'uuid': book.get('uuid'),
                    'title': book.get('title')
                }
            self._cache_timestamp = time.time()
            return True
        return False

    def find_book_by_title(self, ebook_filename: str) -> Optional[Dict]:
        if time.time() - self._cache_timestamp > 3600: self._refresh_book_cache()
        if not self._book_cache: self._refresh_book_cache()

        stem = Path(ebook_filename).stem.lower()
        clean_stem = re.sub(r'\s*\([^)]*\)\s*$', '', stem)
        clean_stem = re.sub(r'\s*\[[^\]]*\]\s*$', '', clean_stem)
        clean_stem = clean_stem.strip().lower()

        clean_stem = clean_stem.strip().lower()

        # Check cache first
        cache_key = ebook_filename.lower()
        if cache_key in self._filename_to_book_cache:
            return self._filename_to_book_cache[cache_key]

        if clean_stem in self._book_cache: 
            self._filename_to_book_cache[cache_key] = self._book_cache[clean_stem]
            return self._book_cache[clean_stem]

        for title, book_info in self._book_cache.items():
            if clean_stem in title or title in clean_stem: 
                self._filename_to_book_cache[cache_key] = book_info
                return book_info

        stem_words = set(clean_stem.split())
        for title, book_info in self._book_cache.items():
            title_words = set(title.split())
            common = stem_words & title_words
            if len(common) >= min(len(stem_words), len(title_words)) * 0.7:
                self._filename_to_book_cache[cache_key] = book_info
                return book_info
        return None

    def _find_book_by_uuid(self, book_uuid: str) -> Optional[Dict]:
        """Find a Storyteller book entry by UUID."""
        if not book_uuid:
            return None

        response = self._make_request("GET", "/api/v2/books", timeout=self._library_request_timeout())
        if not response or response.status_code != 200:
            return None

        for book in response.json():
            candidate_uuid = book.get("uuid") or book.get("id")
            if candidate_uuid == book_uuid:
                return book

        return None

    def get_book_title_by_uuid(self, book_uuid: str) -> Optional[str]:
        """Get Storyteller's internal title for a book by UUID."""
        if not book_uuid:
            return None

        book = self._find_book_by_uuid(book_uuid)
        if not book:
            return None
        return book.get("title")

    def get_position_details_payload(self, book_uuid: str) -> Optional[dict]:
        response = self._make_request("GET", f"/api/v2/books/{book_uuid}/positions")
        if response and response.status_code == 200:
            data = response.json()
            if isinstance(data.get("position"), dict) and not data.get("locator"):
                data = data["position"]

            locator = data.get('locator', {})
            if not isinstance(locator, dict):
                locator = {}
            locations = locator.get('locations', {})
            if not isinstance(locations, dict):
                locations = {}

            chapter_progression = self._coerce_float(locations.get("progression"))
            fragments = locations.get("fragments")
            if isinstance(fragments, str):
                fragments = [fragments]
            if not isinstance(fragments, list):
                fragments = []
            position = self._coerce_int(locations.get("position"))
            pct = self._coerce_float(locations.get('totalProgression'))
            if pct is None:
                pct = self._coerce_float(data.get("progress"), percentage=True)
            if pct is None:
                pct = self._coerce_float(data.get("percentage"), percentage=True)
            if pct is None:
                pct = 0.0

            # "timestamp" is caller-supplied and stored verbatim (see
            # update_position/_build_position_payload), so it identifies who wrote
            # the current position (#447). "updatedAt" is server-generated and never
            # equals a timestamp we sent, so it must not serve as that marker.
            position_ts = self._coerce_timestamp(data.get('timestamp'))
            if not position_ts:
                position_ts = None

            return {
                "pct": pct,
                "ts": self._coerce_timestamp(data.get('timestamp') or data.get("updatedAt")),
                "position_ts": position_ts,
                "href": locator.get('href'),
                "type": locator.get("type"),
                "frag": fragments[0] if fragments else None,
                "fragment": fragments[0] if fragments else None,
                "fragments": fragments,
                "chapter_progress": chapter_progression,
                "position": position,
                "match_index": position,
                "cfi": locations.get("cfi") or locations.get("partialCfi"),
                "css_selector": locations.get("cssSelector") or locations.get("css_selector"),
            }

        return None

    def get_position_details_rich(
        self, book_uuid: str
    ) -> Tuple[Optional[float], Optional[int], Optional[str], Optional[str], Optional[float]]:
        """
        Returns: (percentage, timestamp, href, fragment_id, chapter_progression)
        """
        payload = self.get_position_details_payload(book_uuid)
        if isinstance(payload, dict):
            return (
                payload.get("pct"),
                payload.get("ts"),
                payload.get("href"),
                payload.get("fragment"),
                payload.get("chapter_progress"),
            )

        return None, None, None, None, None

    def get_position_details(self, book_uuid: str) -> Tuple[Optional[float], Optional[int], Optional[str], Optional[str]]:
        """
        Returns: (percentage, timestamp, href, fragment_id)
        """
        pct, ts, href, fragment, _chapter_progress = self.get_position_details_rich(book_uuid)
        return pct, ts, href, fragment

    def get_readium_positions(self, book_uuid: str) -> list:
        """Return Readium positions array for a book, or [] on failure."""
        response = self._make_request("GET", f"/api/v2/books/{book_uuid}/read/~readium/positions.json")
        if not response or response.status_code != 200:
            return []
        try:
            data = response.json()
        except Exception:
            return []

        if isinstance(data, list):
            return data
        if isinstance(data, dict):
            positions = data.get("positions")
            if isinstance(positions, list):
                return positions
        return []

    def resolve_exact_position(self, book_uuid: str, href: str, chapter_progress: float) -> Optional[int]:
        """Resolve the nearest Readium position index for a locator href + progression."""
        try:
            target_progress = float(chapter_progress)
        except (TypeError, ValueError):
            return None

        target_href = unquote(href)
        matches = []
        for entry in self.get_readium_positions(book_uuid):
            if not isinstance(entry, dict):
                continue

            entry_href = entry.get("href")
            if not isinstance(entry_href, str):
                continue
            if unquote(entry_href) != target_href:
                continue

            locations = entry.get("locations")
            if not isinstance(locations, dict):
                continue

            progression = locations.get("progression")
            position = locations.get("position")
            try:
                progression = float(progression)
                position = int(position)
            except (TypeError, ValueError):
                continue

            matches.append((abs(progression - target_progress), position))

        if not matches:
            return None

        matches.sort(key=lambda item: (item[0], item[1]))
        return matches[0][1]

    def get_all_positions_bulk(self) -> dict:
        """Fetch all book positions in one pass. Returns {title_lower: {pct, ts, href, frag, chapter_progress, uuid}}"""
        if not self._book_cache:
            self._refresh_book_cache()
        
        positions = {}
        for title, book in self._book_cache.items():
            uuid = book.get('uuid')
            if not uuid:
                continue
            payload = self.get_position_details_payload(uuid)
            if isinstance(payload, dict):
                positions[title.lower()] = {
                    'pct': payload.get('pct'),
                    'ts': payload.get('ts'),
                    'href': payload.get('href'),
                    'frag': payload.get('fragment'),
                    'fragment': payload.get('fragment'),
                    'fragments': payload.get('fragments'),
                    'chapter_progress': payload.get('chapter_progress'),
                    'css_selector': payload.get('css_selector'),
                    'position': payload.get('position'),
                    'cfi': payload.get('cfi'),
                    'uuid': uuid,
                }
        return positions

    @staticmethod
    def _normalize_storyteller_href(href: Optional[str]) -> str:
        if not isinstance(href, str):
            return ""
        return unquote(href)

    @staticmethod
    def _normalize_storyteller_fragments(rich_locator: Optional[LocatorResult]) -> Optional[list]:
        if not rich_locator:
            return None

        if isinstance(rich_locator.fragments, list):
            cleaned = [fragment for fragment in rich_locator.fragments if isinstance(fragment, str) and fragment]
            if cleaned:
                return cleaned

        if isinstance(rich_locator.fragment, str) and rich_locator.fragment:
            return [rich_locator.fragment]

        return None

    @staticmethod
    def _normalize_locator_compare_value(value):
        if value in ("", [], (), {}):
            return None
        return value

    def _build_position_payload(
        self,
        book_uuid: str,
        percentage: float,
        rich_locator: Optional[LocatorResult],
        previous_payload: Optional[dict] = None,
        timestamp: Optional[int] = None,
    ) -> dict:
        locator = {
            "href": "",
            "type": "application/xhtml+xml",
            "locations": {
                "totalProgression": float(percentage),
            },
        }

        if previous_payload:
            previous_href = self._normalize_storyteller_href(previous_payload.get("href"))
            if previous_href:
                locator["href"] = previous_href
            previous_type = previous_payload.get("type")
            if isinstance(previous_type, str) and previous_type:
                locator["type"] = previous_type

        if rich_locator:
            href = self._normalize_storyteller_href(rich_locator.href)
            if href:
                locator["href"] = href
            if rich_locator.css_selector:
                locator["locations"]["cssSelector"] = rich_locator.css_selector
            fragments = self._normalize_storyteller_fragments(rich_locator)
            if fragments:
                locator["locations"]["fragments"] = fragments
            if rich_locator.chapter_progress is not None:
                locator["locations"]["progression"] = rich_locator.chapter_progress
            if rich_locator.cfi:
                locator["locations"]["partialCfi"] = rich_locator.cfi

        return {
            "timestamp": int(timestamp) if timestamp is not None else int(time.time() * 1000),
            "locator": locator,
        }

    def _summarize_locator_payload(self, payload: dict) -> dict:
        locator = payload.get("locator", {}) if isinstance(payload, dict) else {}
        locations = locator.get("locations", {}) if isinstance(locator, dict) else {}
        fragments = locations.get("fragments") if isinstance(locations.get("fragments"), list) else None
        return {
            "href": self._normalize_storyteller_href(locator.get("href")),
            "type": locator.get("type"),
            "fragments": fragments,
            "chapter_progress": locations.get("progression"),
            "total_progression": locations.get("totalProgression"),
            "position": locations.get("position"),
            "cfi": locations.get("cfi") or locations.get("partialCfi"),
            "css_selector": locations.get("cssSelector"),
        }

    def _log_locator_diff(self, book_uuid: str, previous_payload: Optional[dict], outgoing_payload: dict) -> None:
        if not logger.isEnabledFor(logging.DEBUG):
            return

        before = previous_payload or {}
        after = self._summarize_locator_payload(outgoing_payload)
        changes = {}
        for key, next_value in after.items():
            prev_value = before.get(key)
            if self._normalize_locator_compare_value(prev_value) == self._normalize_locator_compare_value(next_value):
                continue
            changes[key] = {"from": prev_value, "to": next_value}

        if changes:
            logger.debug(
                "Storyteller locator diff: book_uuid=%s changes=%s",
                book_uuid[:8],
                sanitize_log_data(changes),
            )

    def update_position(
        self,
        book_uuid: str,
        percentage: float,
        rich_locator: LocatorResult = None,
        timestamp: Optional[int] = None,
    ) -> bool:
        previous_payload = None
        if not rich_locator or logger.isEnabledFor(logging.DEBUG):
            previous_payload = self.get_position_details_payload(book_uuid)

        exact_position = None
        if rich_locator and rich_locator.href and rich_locator.chapter_progress is not None:
            try:
                exact_position = self.resolve_exact_position(
                    book_uuid, rich_locator.href, rich_locator.chapter_progress
                )
            except Exception:
                exact_position = None

        payload = self._build_position_payload(
            book_uuid=book_uuid,
            percentage=percentage,
            rich_locator=rich_locator,
            previous_payload=previous_payload,
            timestamp=timestamp,
        )

        if exact_position is not None:
            payload["locator"]["locations"]["position"] = exact_position

        new_ts = payload["timestamp"]
        self._log_locator_diff(book_uuid, previous_payload, payload)

        response = self._make_request("POST", f"/api/v2/books/{book_uuid}/positions", payload)
        
        if response:
            if response.status_code == 204:
                logger.info(f"✅ Storyteller API: {book_uuid[:8]}... -> {percentage:.1%} (TS: {new_ts})")
                return True
            elif response.status_code == 409:
                logger.warning(f"⚠️ Storyteller rejected update for '{book_uuid[:8]}...': Timestamp older than server state (Ignored)")
                return True # Treat as 'handled' to prevent retry loops
            else:
                logger.warning(f"⚠️ Storyteller API error: {response.status_code} - {response.text[:100]}")
        
        return False

    def get_progress_by_filename(self, ebook_filename: str) -> Tuple[Optional[float], Optional[int], Optional[str], Optional[str]]:
        book = self.find_book_by_title(ebook_filename)
        if not book: return None, None, None, None
        return self.get_position_details(book['uuid'])

    def update_progress_by_filename(self, ebook_filename: str, percentage: float, rich_locator: LocatorResult = None) -> bool:
        book = self.find_book_by_title(ebook_filename)
        if not book: return False
        return self.update_position(book['uuid'], percentage, rich_locator)

    def add_to_collection(self, ebook_filename: str, collection_name: str = None) -> bool:
        if not collection_name:
            collection_name = os.environ.get("STORYTELLER_COLLECTION_NAME", "Synced with KOReader")
        book = self.find_book_by_title(ebook_filename)
        if not book: return False

        # 1. Get Collections
        r = self._make_request("GET", "/api/v2/collections")
        if not r or r.status_code != 200: return False
        collections = r.json()
        target_col = next((c for c in collections if c.get('name') == collection_name), None)

        # 2. Create if missing
        if not target_col:
            # Create public (Storyteller collections default to public=0/private, which
            # hides their books); a private sync collection would hide everything in it.
            r_create = self._make_request("POST", "/api/v2/collections", {"name": collection_name, "public": True})
            if r_create and r_create.status_code in [200, 201]:
                target_col = r_create.json()
            else: return False

        col_uuid = target_col.get('uuid') or target_col.get('id')
        book_uuid = book.get('uuid') or book.get('id')

        # 3. Add book (Batch Endpoint from route(2).ts)
        endpoint = "/api/v2/collections/books"
        payload = {"collections": [col_uuid], "books": [book_uuid]}
        r_add = self._make_request("POST", endpoint, payload)
        if r_add and r_add.status_code in [200, 204]:
             logger.info(f"🏷️ Added '{sanitize_log_data(ebook_filename)}' to Storyteller Collection: '{collection_name}'")
             return True
        # Backup strategy (singular)
        fallback = f"/api/v2/collections/{col_uuid}/books"
        r_back = self._make_request("POST", fallback, {"books": [book_uuid]})
        return bool(r_back and r_back.status_code in [200, 204])
        
    def add_to_collection_by_uuid(self, book_uuid: str, collection_name: str = None) -> bool:
        if not collection_name:
            collection_name = os.environ.get("STORYTELLER_COLLECTION_NAME", "Synced with KOReader")

        # 1. Get Collections
        r = self._make_request("GET", "/api/v2/collections")
        if not r or r.status_code != 200: return False
        collections = r.json()
        target_col = next((c for c in collections if c.get('name') == collection_name), None)

        # 2. Create if missing
        if not target_col:
            # Create public (Storyteller collections default to public=0/private, which
            # hides their books); a private sync collection would hide everything in it.
            r_create = self._make_request("POST", "/api/v2/collections", {"name": collection_name, "public": True})
            if r_create and r_create.status_code in [200, 201]:
                target_col = r_create.json()
            else: return False

        col_uuid = target_col.get('uuid') or target_col.get('id')

        # 3. Add book (Batch Endpoint from route(2).ts)
        endpoint = "/api/v2/collections/books"
        payload = {"collections": [col_uuid], "books": [book_uuid]}
        r_add = self._make_request("POST", endpoint, payload)
        if r_add and r_add.status_code in [200, 204]:
             logger.info(f"🏷️ Added '{book_uuid[:8]}' to Storyteller Collection: '{collection_name}'")
             return True
        # Backup strategy (singular)
        fallback = f"/api/v2/collections/{col_uuid}/books"
        r_back = self._make_request("POST", fallback, {"books": [book_uuid]})
        return bool(r_back and r_back.status_code in [200, 204])

    def remove_from_collection_by_uuid(self, book_uuid: str, collection_name: str = None) -> bool:
        """Remove a Storyteller book from a collection by UUID."""
        if not book_uuid:
            return False
        if not collection_name:
            collection_name = os.environ.get("STORYTELLER_COLLECTION_NAME", "Synced with KOReader")

        # Resolve collection UUID (do not create missing collection on remove)
        r = self._make_request("GET", "/api/v2/collections")
        if not r or r.status_code != 200:
            return False
        collections = r.json()
        target_col = next((c for c in collections if c.get('name') == collection_name), None)
        if not target_col:
            return False

        col_uuid = target_col.get('uuid') or target_col.get('id')
        if not col_uuid:
            return False

        # Try endpoint variants for compatibility across Storyteller builds.
        attempts = [
            ("DELETE", "/api/v2/collections/books", {"collections": [col_uuid], "books": [book_uuid]}),
            ("DELETE", f"/api/v2/collections/{col_uuid}/books", {"books": [book_uuid]}),
            ("DELETE", f"/api/v2/collections/{col_uuid}/books/{book_uuid}", None),
        ]

        for method, endpoint, payload in attempts:
            resp = self._make_request(method, endpoint, payload)
            if resp and resp.status_code in [200, 202, 204]:
                logger.info(f"Removed '{book_uuid[:8]}' from Storyteller Collection: '{collection_name}'")
                return True

        return False
    def _has_transcript_on_disk(self, title: str, storyteller_uuid: str = None) -> bool:
        """Check if a Storyteller book has transcription files in the assets directory."""
        assets_dir_raw = os.environ.get("STORYTELLER_ASSETS_DIR", "").strip()
        if not assets_dir_raw:
            return False

        lookup_title = title
        if storyteller_uuid:
            storyteller_title = self.get_book_title_by_uuid(storyteller_uuid)
            if storyteller_title:
                lookup_title = storyteller_title

        transcriptions_dir = Path(assets_dir_raw) / "assets" / lookup_title / "transcriptions"
        if transcriptions_dir.is_dir() and any(transcriptions_dir.glob("*.json")):
            return True

        if lookup_title != title:
            fallback_dir = Path(assets_dir_raw) / "assets" / title / "transcriptions"
            if fallback_dir.is_dir() and any(fallback_dir.glob("*.json")):
                return True

        return False

    def list_library_books(self) -> Optional[list]:
        """List Storyteller books with alignment fingerprints; None means failure."""
        response = self._make_request("GET", "/api/v2/books", timeout=self._library_request_timeout())
        if response is None or response.status_code != 200:
            return None
        try:
            books = response.json()
            get_persistent_condition_logger().resolve(
                logger, f"storyteller-library-decode:{self.username}", "Storyteller library list decode recovered")
            return books if isinstance(books, list) else None
        except Exception as exc:
            get_persistent_condition_logger().warn(
                logger, f"storyteller-library-decode:{self.username}",
                "Storyteller library list decode failed: %s", exc, exc_info=True)
            return None

    def get_kosync_content_hash(self, book_uuid: str, file_format: str) -> Optional[str]:
        """Hash exact OPDS-delivered bytes using KOReader's partial-MD5 ranges."""
        import hashlib

        if os.environ.get("KOSYNC_HASH_METHOD", "content").strip().lower() != "content":
            return None
        if not book_uuid or file_format not in {"ebook", "readaloud"}:
            return None
        token = self._get_fresh_token()
        if not token:
            return None

        conditions = get_persistent_condition_logger()
        failure_key = f"storyteller-hash:{self.username}:{book_uuid}:{file_format}"
        offsets = [0] + [1024 * (4 ** i) for i in range(11)]
        digest = hashlib.md5(usedforsecurity=False)
        url = f"{self.base_url}/api/v2/books/{book_uuid}/files"
        for offset in offsets:
            response = None
            try:
                for attempt in range(2):
                    response = self.session.get(
                        url,
                        params={"format": file_format},
                        headers={
                            "Authorization": f"Bearer {token}",
                            "Range": f"bytes={offset}-{offset + 1023}",
                        },
                        timeout=(10, 90),
                        stream=True,
                    )
                    if response.status_code != 401 or attempt:
                        break
                    response.close()
                    self._token = None
                    token = self._get_fresh_token()
                    if not token:
                        return None

                if response.status_code == 416:
                    if offset == 0:
                        return None
                    break
                if response.status_code == 206:
                    content_range = response.headers.get("Content-Range", "")
                    if content_range and not content_range.startswith(f"bytes {offset}-"):
                        conditions.warn(logger, failure_key, "Storyteller hash: wrong range for %s (%s)",
                                        book_uuid, content_range)
                        return None
                    sample = response.content
                    if not sample or len(sample) > 1024:
                        return None
                    digest.update(sample)
                    if len(sample) < 1024:
                        break
                    continue
                if response.status_code == 200:
                    # Servers ignoring Range return the entire body. Stream the
                    # requested samples without holding a multi-GB EPUB in RAM.
                    samples = [bytearray() for _ in offsets]
                    position = 0
                    chunks = (response.iter_content(chunk_size=256 * 1024)
                              if hasattr(response, "iter_content") else [response.content])
                    for chunk in chunks:
                        if not chunk:
                            continue
                        end = position + len(chunk)
                        for idx, start in enumerate(offsets):
                            if start >= end:
                                break
                            if start + 1024 <= position:
                                continue
                            samples[idx].extend(
                                chunk[max(start - position, 0):min(start + 1024 - position, len(chunk))]
                            )
                        position = end
                    if not samples[0]:
                        return None
                    full_digest = hashlib.md5(usedforsecurity=False)
                    for sample in samples:
                        if not sample:
                            break
                        full_digest.update(sample)
                    conditions.resolve(logger, failure_key, "Storyteller hash recovered for %s", book_uuid)
                    return full_digest.hexdigest()

                logger.info(
                    "Storyteller hash: %s format=%s responded HTTP %s",
                    book_uuid, file_format, response.status_code,
                )
                return None
            except Exception as exc:
                conditions.warn(
                    logger, failure_key, "Storyteller hash failed for %s format=%s at %d: %s",
                    book_uuid, file_format, offset, exc, exc_info=True,
                )
                return None
            finally:
                if response is not None:
                    response.close()
        conditions.resolve(logger, failure_key, "Storyteller hash recovered for %s", book_uuid)
        return digest.hexdigest()

    def search_books(self, query: str) -> Optional[list]:
        """Search Storyteller's library. Returns [] for no matches, None if the request failed."""
        response = self._make_request("GET", "/api/v2/books", None, timeout=self._library_request_timeout())
        if response and response.status_code == 200:
            all_books = response.json()
            stopwords = {'the', 'a', 'an', 'and', 'or', 'but', 'in', 'on', 'at', 'to', 'for', 'of', 'is'}
            query_lower = query.lower()
            query_tokens = [w for w in re.split(r'\W+', query_lower) if w and w not in stopwords]

            if not query_tokens:
                return []

            query_set = set(query_tokens)
            results = []
            for book in all_books:
                title = book.get('title', '')
                author_names = ' '.join(a.get('name', '') for a in book.get('authors', []))
                searchable = f"{title} {author_names}".lower()

                if len(query_tokens) == 1:
                    matched = query_tokens[0] in searchable
                else:
                    searchable_tokens = set(w for w in re.split(r'\W+', searchable) if w and w not in stopwords)
                    overlap = len(query_set & searchable_tokens)
                    matched = overlap >= min(len(query_set), len(searchable_tokens)) * 0.5

                if matched:
                    book_uuid = book.get('uuid') or book.get('id')
                    results.append({
                        'uuid': book_uuid,
                        'title': title,
                        'authors': [a.get('name') for a in book.get('authors', [])],
                        'cover_url': f"/api/v2/books/{book_uuid}/cover",
                        'has_transcript': self._has_transcript_on_disk(title),
                    })
            return results
        return None

    @staticmethod
    def _is_readaloud_not_ready(status_code: int, body: str) -> bool:
        body_lower = (body or "").lower()
        return status_code == 404 and "could not open readaloud" in body_lower

    def download_book(self, book_uuid: str, output_path: Path, polling: bool = False, *,
                      allow_local_fallback: bool = True) -> bool:
        """Download the processed EPUB3 artifact."""
        # Endpoint: GET /api/v2/books/{uuid}/files?format=readaloud
        # Note: 'readaloud' format usually implies the processed EPUB3
        url = f"{self.base_url}/api/v2/books/{book_uuid}/files"
        # We need to manually construct the request to handle streaming
        token = self._get_fresh_token()
        if not token: return False
        # identity encoding keeps Content-Length comparable with the bytes written.
        headers = {"Authorization": f"Bearer {token}", "Accept-Encoding": "identity"}

        # Try API Download First
        not_ready = False
        try:
            if polling:
                logger.debug(f"Storyteller poll: probing readaloud download for '{book_uuid[:8]}...'")
            else:
                logger.info(f"⚡ Attempting download from '{url}'")
            with self.session.get(url, headers=headers, params={"format": "readaloud"}, stream=True, timeout=60) as r:
                if r.status_code == 200:
                    # Publish only a complete, readable EPUB: a truncated readaloud
                    # artifact must never replace a good one in the cache.
                    stream_response_to_path(
                        r,
                        output_path,
                        expected_size=response_declares_size(r),
                        validator=_validate_epub_zip,
                    )
                    logger.info(f"✅ Downloaded Storyteller artifact for '{book_uuid}' to '{output_path}'")
                    return True
                else:
                    body_excerpt = (r.text or "")[:200]
                    if self._is_readaloud_not_ready(r.status_code, body_excerpt):
                        not_ready = True
                        if polling:
                            logger.debug(f"Storyteller poll: readaloud not ready yet for '{book_uuid[:8]}...'")
                            return False
                        logger.info(f"Storyteller readaloud not ready yet for '{book_uuid}'")
                    else:
                        log_fn = logger.debug if polling else logger.warning
                        log_fn(f"⚠️ Storyteller API download failed: {r.status_code} - {body_excerpt}")
        except Exception as e:
            log_fn = logger.debug if polling else logger.warning
            log_fn(f"⚠️ API download raised exception: {e}")

        if polling or not allow_local_fallback:
            return False

        # Fallback: Local File Copy
        try:
            # 1. Get Book Details for Filepath
            r_details = self._make_request("GET", f"/api/v2/books/{book_uuid}")
            if r_details is None or r_details.status_code != 200:
                details_status = getattr(r_details, "status_code", "No Response")
                if polling:
                    logger.debug(
                        f"Storyteller poll: details unavailable for '{book_uuid[:8]}...' "
                        f"({details_status})"
                    )
                    return False
                logger.error(f"❌ Failed to fetch book details for fallback: {details_status}")
                raise Exception("API download failed and could not fetch details for fallback.")

            book_data = r_details.json()
            if not isinstance(book_data, dict):
                logger.error("❌ Invalid book details response for fallback: expected an object")
                return False
            readaloud = book_data.get('readaloud')
            if not isinstance(readaloud, dict):
                readaloud = {}
            source_path = readaloud.get('filepath')
            
            if not source_path:
                if polling:
                    logger.debug(f"Storyteller poll: readaloud filepath not yet available for '{book_uuid[:8]}...'")
                    return False
                logger.info(f"Storyteller readaloud filepath not yet available for '{book_uuid}'")
                return False

            # 2. Map Storyteller's /ebooks library onto our mount of it (setting first,
            # then the legacy hardcoded mount), then try the path as given.
            candidates = [source_path]
            if source_path.startswith("/ebooks"):
                rest = source_path[len("/ebooks"):]
                library_dir = os.environ.get("STORYTELLER_LIBRARY_DIR", "").strip() or "/storyteller_library"
                candidates = [library_dir.rstrip("/") + rest, "/storyteller/library" + rest, source_path]
            candidates = list(dict.fromkeys(candidates))

            logger.info(f"🔄 Attempting local fallback from: '{candidates[0]}'")

            missing_key = f"storyteller-local-fallback:{book_uuid}"
            for candidate in candidates:
                if Path(candidate).exists():
                    copy_file_to_path(candidate, output_path, validator=_validate_epub_zip)
                    if candidate == source_path:
                        logger.info(f"✅ Downloaded (via Direct Path) Storyteller artifact")
                    else:
                        logger.info(f"✅ Downloaded (via Local Copy) Storyteller artifact for '{book_uuid}'")
                    get_persistent_condition_logger().resolve(
                        logger, missing_key, f"Storyteller local fallback found '{candidate}'")
                    return True

            if not_ready:
                return False  # Still processing, already logged above: no file is expected yet.

            # Unmounted library: retried next cycle, so warn once.
            get_persistent_condition_logger().warn(
                logger, missing_key, f"❌ Local fallback file not found: '{' or '.join(candidates)}'")
            return False

        except Exception as e:
            if polling:
                logger.debug(f"Storyteller poll: download not ready for '{book_uuid[:8]}...': {e}")
                return False
            logger.error(f"❌ Failed to download Storyteller book '{book_uuid}' (API & Fallback): {e}", exc_info=True)
            raise e

    @classmethod
    def _strip_audio_from_epub(cls, src_path, dst_path) -> None:
        """Rewrite an EPUB zip, emptying audio resources.

        Audio entries are kept in the archive (so the OPF manifest stays resolvable
        for ebooklib) but written empty, shrinking a ~100MB ReadAloud EPUB to ~1MB.
        Each audio file's length is recorded first, in ``AUDIO_DURATIONS_ENTRY``:
        SMIL clip times count from the start of their own audio file, so placing them
        on the audiobook's timeline needs the length of every file before it.
        Every other resource (XHTML, SMIL overlays, OPF, nav, CSS, images) is copied
        verbatim, preserving each entry's original compression so the EPUB
        ``mimetype`` entry stays stored.
        """
        src_path = Path(src_path)
        dst_path = Path(dst_path)
        with zipfile.ZipFile(src_path, "r") as zin, \
                zipfile.ZipFile(dst_path, "w", zipfile.ZIP_DEFLATED) as zout, \
                tempfile.TemporaryDirectory(dir=dst_path.parent, prefix=".audio-probe.") as scratch:
            # A copy stripped before keeps the lengths it recorded then.
            try:
                durations = json.loads(zin.read(AUDIO_DURATIONS_ENTRY))
            except (KeyError, ValueError):
                durations = {}
            if not isinstance(durations, dict):
                durations = {}
            for item in zin.infolist():
                if item.filename == AUDIO_DURATIONS_ENTRY:
                    continue
                ext = os.path.splitext(item.filename)[1].lower()
                if ext in cls._AUDIO_EXTENSIONS:
                    # A length already recorded (a builder's exact one) beats a padded re-probe.
                    if item.file_size > 0 and item.filename not in durations:
                        probe_path = Path(scratch) / f"audio{ext}"
                        with zin.open(item) as audio, open(probe_path, "wb") as out:
                            shutil.copyfileobj(audio, out, 1 << 20)
                        seconds = probe_duration_seconds(probe_path)
                        probe_path.unlink()
                        if seconds is not None:
                            durations[item.filename] = round(seconds, 3)
                    placeholder = zipfile.ZipInfo(item.filename, date_time=item.date_time)
                    placeholder.compress_type = zipfile.ZIP_DEFLATED
                    zout.writestr(placeholder, b"")
                else:
                    zout.writestr(item, zin.read(item.filename))
            if durations:
                zout.writestr(AUDIO_DURATIONS_ENTRY, json.dumps(durations, sort_keys=True))

    @classmethod
    def _epub_has_embedded_audio(cls, path) -> bool:
        """True when the archive still carries non-empty narration audio.

        Reads only the zip central directory so a multi-GB artifact costs nothing
        to inspect.
        """
        try:
            with zipfile.ZipFile(path, "r") as zf:
                for item in zf.infolist():
                    ext = os.path.splitext(item.filename)[1].lower()
                    if ext in cls._AUDIO_EXTENSIONS and item.file_size > 0:
                        return True
            return False
        except Exception as e:
            logger.debug(f"Could not inspect EPUB for audio: {e}")
            return False

    def download_slim_book(self, book_uuid: str, dest_path, *, polling: bool = False,
                           allow_local_fallback: bool = True) -> bool:
        """Download the ReadAloud EPUB and cache an audio-stripped copy at dest_path.

        The full artifact only exists in a private staging directory. Returns True
        when the slim copy is in place.
        """
        dest_path = Path(dest_path)
        try:
            with tempfile.TemporaryDirectory(dir=dest_path.parent, prefix=dest_path.name + ".") as staging:
                tmp_full = Path(staging) / "full.tmp"
                tmp_slim = Path(staging) / "slim.tmp"
                if not self.download_book(book_uuid, tmp_full, polling=polling,
                                          **({} if allow_local_fallback else {"allow_local_fallback": False})):
                    return False
                self._strip_audio_from_epub(tmp_full, tmp_slim)
                os.replace(tmp_slim, dest_path)
            if dest_path.exists():
                logger.info(
                    f"📦 Cached slim ReadAloud EPUB for '{book_uuid[:8]}...' "
                    f"({dest_path.stat().st_size / 1e6:.2f} MB, audio stripped)"
                )
                return True
            return False
        except Exception as e:
            logger.warning(
                f"⚠️ Failed to materialize slim ReadAloud EPUB for '{book_uuid[:8]}...': {e}",
                exc_info=True,
            )
            return False

    def strip_cached_audio_in_place(self, cache_path) -> bool:
        """Rewrite an already-cached artifact that still carries narration audio,
        in place and atomically; returns True when it actually shrank one.
        """
        cache_path = Path(cache_path)
        if not cache_path.exists():
            return False
        if not self._epub_has_embedded_audio(cache_path):
            return False
        original_size = cache_path.stat().st_size
        try:
            with tempfile.TemporaryDirectory(dir=cache_path.parent, prefix=cache_path.name + ".") as staging:
                tmp_slim = Path(staging) / "slim.tmp"
                self._strip_audio_from_epub(cache_path, tmp_slim)
                os.replace(tmp_slim, cache_path)
            logger.info(
                f"🛠️ Re-stripped audio from cached ReadAloud EPUB '{cache_path.name}' "
                f"({original_size / 1e6:.2f} MB → {cache_path.stat().st_size / 1e6:.2f} MB)"
            )
            return True
        except Exception as e:
            logger.warning(
                f"⚠️ Could not re-strip cached ReadAloud EPUB '{cache_path.name}': {e}",
                exc_info=True,
            )
            return False

    def ensure_readaloud_epub_cached(self, book_uuid: str, epub_cache_dir) -> bool:
        """Ensure a slim (audio-stripped) ReadAloud EPUB is cached for locator work.

        The processed ReadAloud EPUB carries the media-overlay (SMIL) fragment ids
        required for valid Storyteller sync locators, but it embeds the narration
        audio (~100MB) and is not cached when ``STORYTELLER_NO_EPUB_CACHE`` (a
        Forge text-extraction setting) is enabled. Without it the sync path falls
        back to the original EPUB, whose anchor ids are not in the SMIL guide, and
        Storyteller's readalong snaps back to the chapter start. This materializes a
        small audio-stripped copy at ``epub_cache_dir/storyteller_<uuid>.epub`` when
        one is not already present.

        An artifact already sitting in the cache is re-stripped when it still carries
        narration audio: older builds (and, before #414, the match/Batch Match/Forge
        paths) wrote the full multi-GB EPUB here, which OOM-kills the container on the
        next parse. Self-healing here spares those installs the manual cache delete.

        Returns True when the slim EPUB is present afterwards.
        """
        if not book_uuid:
            return False
        cache_dir = Path(epub_cache_dir)
        cache_path = cache_dir / f"storyteller_{book_uuid}.epub"
        if cache_path.exists():
            self.strip_cached_audio_in_place(cache_path)
            return True
        try:
            cache_dir.mkdir(parents=True, exist_ok=True)
        except Exception as e:
            logger.warning(f"⚠️ Could not create epub cache dir '{cache_dir}': {e}", exc_info=True)
            return False

        if not self.download_slim_book(book_uuid, cache_path):
            logger.warning(
                f"⚠️ ReadAloud EPUB download failed for '{book_uuid[:8]}...'; "
                "cannot cache slim copy for sync locators"
            )
            return False
        return True

    def trigger_processing(self, book_uuid: str) -> bool:
        """Trigger the Storyteller processing for a book."""
        try:
            response = self._make_request("POST", f"/api/v2/books/{book_uuid}/process", {})
            if response and response.status_code in [200, 201, 202, 204]:
                logger.info(f"✅ Triggered Storyteller processing for '{book_uuid}'")
                return True
            else:
                logger.warning(f"⚠️ Failed to trigger processing: {response.status_code if response else 'No Resp'}")
                return False
        except Exception as e:
            logger.error(f"❌ Error triggering processing: {e}", exc_info=True)
            return False

    def get_book_details(self, book_uuid: str) -> Optional[Dict]:
        """Fetch full book details from Storyteller API."""
        try:
            response = self._make_request("GET", f"/api/v2/books/{book_uuid}")
            if response and response.status_code == 200:
                return response.json()
        except Exception as e:
            logger.error(f"❌ Error fetching book details: {e}", exc_info=True)
        return None

    def get_progress(self, ebook_filename: str) -> Tuple[Optional[float], Optional[int]]:
        """Legacy compatibility wrapper."""
        pct, ts, _, _ = self.get_progress_by_filename(ebook_filename)
        return pct, ts

    def get_progress_with_fragment(self, ebook_filename: str) -> Tuple[Optional[float], Optional[int], Optional[str], Optional[str]]:
        """Legacy compatibility wrapper."""
        return self.get_progress_by_filename(ebook_filename)

    # ── TUS Resumable Upload ───────────────────────────────────────────

    @staticmethod
    def _encode_tus_metadata(pairs: Dict[str, str]) -> str:
        """Encode metadata pairs for TUS Upload-Metadata header.

        Format: comma-separated 'key base64value' pairs.
        """
        parts = []
        for key, value in pairs.items():
            encoded = base64.b64encode(str(value).encode("utf-8")).decode("ascii")
            parts.append(f"{key} {encoded}")
        return ",".join(parts)

    def _tus_upload_file(self, file_path: str, book_uuid: str,
                         filetype: Optional[str] = None,
                         relative_path: Optional[str] = None) -> bool:
        """Upload a file to Storyteller via TUS resumable upload protocol."""
        file_path = Path(file_path)
        file_size = file_path.stat().st_size
        filename = file_path.name

        chunk_size = int(os.environ.get("STORYTELLER_UPLOAD_CHUNK_SIZE", "5242880"))

        metadata = {"bookUuid": book_uuid, "filename": filename}
        if filetype:
            metadata["filetype"] = filetype
        if relative_path:
            metadata["relativePath"] = relative_path

        token = self._get_fresh_token()
        if not token:
            logger.error("TUS upload: failed to get auth token")
            return False

        try:
            create_resp = requests.post(
                f"{self.base_url}/api/v2/books/upload",
                headers={
                    "Authorization": f"Bearer {token}",
                    "Tus-Resumable": "1.0.0",
                    "Upload-Length": str(file_size),
                    "Upload-Metadata": self._encode_tus_metadata(metadata),
                    "Content-Length": "0",
                },
                timeout=30,
            )
            if create_resp.status_code != 201:
                logger.error(f"TUS create failed ({create_resp.status_code}): {create_resp.text[:200]}")
                return False

            upload_url = create_resp.headers.get("Location")
            if not upload_url:
                logger.error("TUS create response missing Location header")
                return False

            if upload_url.startswith("/"):
                upload_url = f"{self.base_url}{upload_url}"

            logger.info(f"TUS upload started: '{filename}' ({file_size} bytes) → {book_uuid}")

            offset = 0
            with open(file_path, "rb") as f:
                while offset < file_size:
                    chunk = f.read(chunk_size)
                    if not chunk:
                        break

                    token = self._get_fresh_token()
                    if not token:
                        logger.error("TUS upload: lost auth token mid-upload")
                        return False

                    patch_resp = requests.patch(
                        upload_url,
                        headers={
                            "Authorization": f"Bearer {token}",
                            "Tus-Resumable": "1.0.0",
                            "Upload-Offset": str(offset),
                            "Content-Type": "application/offset+octet-stream",
                        },
                        data=chunk,
                        timeout=120,
                    )
                    if patch_resp.status_code not in (200, 204):
                        logger.error(f"TUS PATCH failed at offset {offset} ({patch_resp.status_code}): {patch_resp.text[:200]}")
                        return False

                    offset += len(chunk)
                    pct = int(offset / file_size * 100)
                    logger.debug(f"TUS upload progress: {pct}% ({offset}/{file_size})")

            logger.info(f"TUS upload complete: '{filename}' → {book_uuid}")
            return True

        except Exception as e:
            logger.error(f"TUS upload error for '{filename}': {e}", exc_info=True)
            return False

    def upload_epub(self, file_path: str, book_uuid: str) -> bool:
        """Upload an EPUB file to Storyteller via TUS."""
        return self._tus_upload_file(file_path, book_uuid, filetype="application/epub+zip")

    def upload_audio_file(self, file_path: str, book_uuid: str, relative_path: Optional[str] = None) -> bool:
        """Upload an audio file to Storyteller via TUS."""
        ext = Path(file_path).suffix.lower()
        mime_map = {
            ".mp3": "audio/mpeg",
            ".m4b": "audio/mp4",
            ".m4a": "audio/mp4",
            ".flac": "audio/flac",
            ".ogg": "audio/ogg",
            ".opus": "audio/opus",
            ".wav": "audio/wav",
            ".aac": "audio/aac",
        }
        filetype = mime_map.get(ext) or mimetypes.guess_type(file_path)[0] or "application/octet-stream"
        return self._tus_upload_file(file_path, book_uuid, filetype=filetype, relative_path=relative_path)
