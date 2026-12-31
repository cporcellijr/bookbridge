import base64
import math
import os
import requests
import logging
import threading
import time
from typing import Optional
from pathlib import PurePosixPath

from src.utils.file_transfers import (
    IncompleteTransferError,
    response_declares_size,
    stream_response_to_path,
    fingerprint_response,
)
from src.utils.kosync_headers import (
    hash_kosync_key,
    kosync_request_kwargs,
)
from src.utils.kosync_url import is_builtin_kosync_url
from src.utils.logging_utils import get_persistent_condition_logger, sanitize_log_data
from src.utils.user_config import resolve_setting

logger = logging.getLogger(__name__)

ABS_DISABLED_SENTINEL = "disabled"


def is_abs_disabled_value(value) -> bool:
    return str(value or "").strip().lower() == ABS_DISABLED_SENTINEL

# Sessions per request when the whole listening history is read.
_ALL_SESSIONS_PAGE_SIZE = 500


def is_podcast_session(session: object) -> bool:
    """Whether an ABS listening session is a podcast episode rather than an audiobook."""
    return isinstance(session, dict) and (session.get("mediaType") == "podcast" or bool(session.get("episodeId")))


# User permissions (ABS API docs, "User Permissions") that together let a user
# access every library item: all libraries, all tags, and explicit content.
_ABS_ALL_ITEMS_PERMISSIONS = ("accessAllLibraries", "accessAllTags", "accessExplicitContent")

_ABS_ITEM_LISTING_TTL_SECONDS = 1800

# Bridge-minted book keys: ebook-only mappings (`ebook-<kosync hash>`, `ebook:<key>`)
# and library audiobooks served by Grimmory/BookOrbit. None names an ABS item.
SYNTHETIC_KEY_PREFIXES = ("ebook-", "ebook:", "booklore:", "bookorbit:")


def is_synthetic_book_key(item_id) -> bool:
    """Whether ``item_id`` is a bridge-minted key rather than an ABS item id."""
    return str(item_id or "").strip().lower().startswith(SYNTHETIC_KEY_PREFIXES)

# ABS closes a user's open sessions on the same device when it starts another, so
# credited listening gets its own device, apart from the per-push "bookbridge-bot".
_ABS_LISTENING_DEVICE_ID = "bookbridge-listening"
# (server, token, item) -> (session id, last sync epoch). Module-level so it outlives
# a per-user client rebuilt after a settings change.
_listening_sessions: dict = {}
_listening_sessions_lock = threading.Lock()


class ABSBulkProgress(dict):
    """`mediaProgress` by library item id, plus whether this login can access every library item."""

    can_access_all_items: bool = False


class ABSClient:
    def __init__(self, credentials: dict = None):
        # Configuration is dynamic via properties (no caching). `credentials`
        # (multi-user) overrides per-user keys; everything else falls back to
        # os.environ. None => global/admin client (original behavior).
        self._creds = credentials
        self.session = requests.Session()
        self.timeout = 30
        self._item_ids_cache: Optional[tuple] = None  # (server+token key, expires_at, item ids)
        self._library_catalog_cache: Optional[tuple] = None  # (server+token key, expires_at, raw items)

    def _cfg(self, key, default=None):
        return resolve_setting(self._creds, key, default)

    @property
    def base_url(self):
        """Dynamic base_url (ABS_SERVER is global; falls back to os.environ)."""
        raw_url = self._cfg("ABS_SERVER", "")
        if is_abs_disabled_value(raw_url):
            return ""

        url = str(raw_url).strip().rstrip('/')
        # Validate URL scheme to help catch configuration errors
        if url and not url.startswith(('http://', 'https://')):
            logger.warning(f"⚠️ ABS_SERVER missing http:// or https:// scheme: {url}")
        return url

    @property
    def token(self):
        """Dynamic token (ABS_KEY is per-user when credentials are provided)."""
        raw_token = self._cfg("ABS_KEY", "")
        if is_abs_disabled_value(raw_token):
            return ""
        token = str(raw_token).strip()
        if token.lower().startswith("bearer "):
            token = token[7:].strip()
        return token

    @property
    def headers(self):
        """Dynamic headers with current token."""
        return {"Authorization": f"Bearer {self.token}"}

    def _update_session_headers(self):
        """Update session headers with current token (called before requests)."""
        self.session.headers.update(self.headers)

    def is_configured(self):
        """Check if ABS is enabled and configured with URL and token.

        Only an explicit falsey ABS_ENABLED disables: the key is per-user, and
        `resolve_setting` hands a regular user the default rather than the global
        value, so blank has to keep ABS on for everyone who never touched it.
        """
        enabled_val = str(self._cfg("ABS_ENABLED", "")).strip().lower()
        if enabled_val in ('false', '0', 'no', 'off'):
            return False
        if is_abs_disabled_value(self._cfg("ABS_SERVER")) or is_abs_disabled_value(self._cfg("ABS_KEY")):
            return False
        return bool(self.base_url and self.token)

    def check_connection(self):
        # Verify configuration first
        if not self.is_configured():
            if is_abs_disabled_value(self._cfg("ABS_SERVER")) or is_abs_disabled_value(self._cfg("ABS_KEY")):
                logger.info("Audiobookshelf intentionally disabled")
                return False
            logger.warning("⚠️ Audiobookshelf not configured (skipping)")
            return False

        self._update_session_headers()
        url = f"{self.base_url}/api/me"
        try:
            r = self.session.get(url, timeout=self.timeout)
            if r.status_code == 200:
                # If this is the first container start, show INFO for visibility; otherwise use DEBUG
                first_run_marker = '/data/.first_run_done'
                try:
                    first_run = not os.path.exists(first_run_marker)
                except Exception:
                    first_run = False

                if first_run:
                    logger.info(f"✅ Connected to Audiobookshelf as user: {r.json().get('username', 'Unknown')}")
                    try:
                        open(first_run_marker, 'w').close()
                    except Exception:
                        pass
                return True
            else:
                # Keep failure visible as warning
                guidance = " — check ABS_KEY in Settings" if r.status_code == 401 else ""
                logger.error(
                    f"❌ Audiobookshelf Connection Failed: {r.status_code} - "
                    f"{sanitize_log_data(r.text)}{guidance}"
                )
                return False
        except requests.exceptions.ConnectionError:
            logger.error(f"❌ Could not connect to Audiobookshelf at {self.base_url} — Check URL and Docker Network", exc_info=True)
            return False
        except Exception as e:
            logger.error(f"❌ Audiobookshelf Error: {e}", exc_info=True)
            return False

    def get_all_audiobooks(self):
        if not self.is_configured(): return []
        self._update_session_headers()
        lib_url = f"{self.base_url}/api/libraries"
        try:
            r = self.session.get(lib_url, timeout=self.timeout)
            if r.status_code != 200: return []
            libraries = r.json().get('libraries', [])
            all_audiobooks = []
            for lib in libraries:
                r_items = self.get_audiobooks_for_lib(lib['id'])
                all_audiobooks.extend(r_items)
            return all_audiobooks
        except Exception as e:
            logger.error(f"ABS: Exception fetching audiobooks: {e}", exc_info=True)
            return []

    def get_libraries(self):
        if not self.is_configured():
            return []
        self._update_session_headers()
        lib_url = f"{self.base_url}/api/libraries"
        try:
            r = self.session.get(lib_url, timeout=self.timeout)
            if r.status_code != 200:
                logger.warning(f"ABS: Failed to fetch libraries (status {r.status_code})")
                return []
            return r.json().get('libraries', []) or []
        except Exception as e:
            logger.error(f"ABS: Exception fetching libraries: {e}", exc_info=True)
            return []

    @staticmethod
    def _item_has_audio(item: dict) -> bool:
        media = (item or {}).get('media', {}) or {}
        audio_files = media.get('audioFiles') or []
        if isinstance(audio_files, list) and len(audio_files) > 0:
            return True
        num_audio_files = media.get('numAudioFiles')
        try:
            if int(num_audio_files or 0) > 0:
                return True
        except (TypeError, ValueError):
            pass
        duration = media.get('duration')
        try:
            return float(duration or 0) > 0
        except (TypeError, ValueError):
            return False

    @staticmethod
    def _filter_audiobooks_or_fallback(items: list[dict]) -> list[dict]:
        """Filter items to keep only those with audio metadata.

        If the raw list is non-empty but filtering would remove everything,
        return the unfiltered list instead. This guards against servers that
        omit audio metadata entirely, which would otherwise make a user's
        entire library vanish from Add Book and Suggestions.
        """
        if not items:
            return []
        filtered = [item for item in items if ABSClient._item_has_audio(item)]
        if filtered:
            return filtered
        logger.debug(
            "ABS: library listing had %d item(s) but none carried audio metadata; "
            "returning the unfiltered list as a safety fallback",
            len(items),
        )
        return items

    def get_audiobooks_for_lib(self, lib: str):
        if not self.is_configured():
            return []
        self._update_session_headers()
        items_url = f"{self.base_url}/api/libraries/{lib}/items"

        # Preferred path for dedicated audiobook libraries.
        r_items = self.session.get(items_url, params={"mediaType": "audiobook"}, timeout=self.timeout)
        if r_items.status_code == 200:
            items = r_items.json().get('results', []) or []
            if items:
                return self._filter_audiobooks_or_fallback(items)

        # Fallback for ABS "book" libraries where audio and ebook content are mixed.
        r_fallback = self.session.get(items_url, timeout=self.timeout)
        if r_fallback.status_code == 200:
            all_items = r_fallback.json().get('results', []) or []
            return self._filter_audiobooks_or_fallback(all_items)

        logger.warning(f"ABS: Failed to fetch audiobooks for library '{lib}'")
        return []

    def search_audiobooks(self, query: str, library_id: str = None, *, strict: bool = False):
        """Search libraries for audiobook-capable items."""
        if not self.is_configured():
            if strict:
                raise RuntimeError("ABS is not configured")
            return []
        self._update_session_headers()
        results = []
        seen_ids = set()
        try:
            r_libs = self.session.get(f"{self.base_url}/api/libraries", timeout=self.timeout)
            if r_libs.status_code != 200:
                logger.warning(f"ABS Audio Search: Failed to get libraries (status {r_libs.status_code})")
                if strict:
                    raise RuntimeError(f"ABS library lookup failed ({r_libs.status_code})")
                return []

            library_payload = r_libs.json()
            if strict and (not isinstance(library_payload, dict)
                           or not isinstance(library_payload.get("libraries"), list)):
                raise RuntimeError("ABS library lookup returned an invalid response")
            libraries = library_payload.get('libraries', []) or []
            if library_id:
                libraries = [lib for lib in libraries if str(lib.get('id')) == str(library_id)]
                if strict and not libraries:
                    raise RuntimeError("ABS target library is unavailable")

            logger.debug(f"ABS Audio Search: Found {len(libraries)} libraries to search")
            for lib in libraries:
                lib_name = lib.get('name', 'Unknown')
                lib_type = lib.get('mediaType', 'unknown')
                logger.debug(f"   Searching audio in library '{lib_name}' (type: {lib_type})")
                search_url = f"{self.base_url}/api/libraries/{lib['id']}/search"
                r = self.session.get(search_url, params={'q': query, 'limit': 20}, timeout=self.timeout)
                if r.status_code != 200:
                    if strict:
                        raise RuntimeError(f"ABS audio search failed ({r.status_code})")
                    continue

                data = r.json() or {}
                if strict and not isinstance(data, dict):
                    raise RuntimeError("ABS audio search returned an invalid response")
                items = list(data.get('book', []) or data.get('libraryItem', []) or data.get('results', []) or [])
                if strict and len(items) >= 20:
                    raise RuntimeError("ABS audio search may have reached its result limit")
                if not strict:
                    # ABS matches books on title/subtitle/ASIN/ISBN only; author and series hits come back separately.
                    # Their books are re-read through the library filter: series hits embed books with empty authors/series.
                    series_ids = [((hit or {}).get('series') or {}).get('id') for hit in data.get('series') or []]
                    author_ids = [(hit or {}).get('id') for hit in data.get('authors') or []]
                    for group, entity_ids in (('series', series_ids), ('authors', author_ids)):
                        for entity_id in entity_ids:
                            items.extend(self._get_filtered_library_items(lib['id'], group, entity_id))
                hit_count = 0
                for item in items:
                    lib_item = item.get('libraryItem', item) if isinstance(item, dict) else {}
                    if not isinstance(lib_item, dict):
                        continue
                    item_id = lib_item.get('id') or item.get('id')
                    if not item_id or item_id in seen_ids:
                        continue
                    if not self._item_has_audio(lib_item):
                        # ABS search in mixed "book" libraries can return skeletal matches
                        # without media/audio fields. Re-hydrate details before rejecting.
                        details = self.get_item_details(item_id)
                        if strict and not details:
                            raise RuntimeError("ABS audio item detail could not be verified")
                        if not details or not self._item_has_audio(details):
                            continue
                        lib_item = details
                    seen_ids.add(item_id)
                    results.append(lib_item)
                    hit_count += 1
                logger.debug(f"   ABS Audio Search: Found {hit_count} audio hits in library '{lib_name}'")

            return results
        except Exception as e:
            if strict:
                raise
            logger.error(f"ABS: Error searching audiobooks: {e}", exc_info=True)
            return []

    def _get_filtered_library_items(self, library_id: str, group: str, entity_id: str | None) -> list[dict]:
        """Minified library items in one ABS filter group (``series``/``authors``), or [] when unavailable."""
        if not entity_id:
            return []
        try:
            r = self.session.get(
                f"{self.base_url}/api/libraries/{library_id}/items",
                params={
                    'filter': f"{group}.{base64.b64encode(str(entity_id).encode()).decode()}",
                    'minified': 1,
                    'limit': 0,
                },
                timeout=self.timeout,
            )
            if r.status_code != 200:
                logger.warning(f"ABS Audio Search: Failed to get {group} items (status {r.status_code})")
                return []
            return (r.json() or {}).get('results') or []
        except Exception as e:
            logger.warning(f"ABS Audio Search: Error getting {group} items: {e}", exc_info=True)
            return []

    @staticmethod
    def _coerce_optional_int(value) -> Optional[int]:
        if isinstance(value, bool) or value is None:
            return None
        if isinstance(value, int):
            return value
        if isinstance(value, str):
            stripped = value.strip()
            if stripped and (stripped.isdigit() or (stripped.startswith("-") and stripped[1:].isdigit())):
                try:
                    return int(stripped)
                except ValueError:
                    return None
        return None

    @staticmethod
    def _is_excluded_audio_file(value) -> bool:
        if isinstance(value, bool):
            return value
        if value is None:
            return False
        if isinstance(value, (int, float)):
            return value != 0
        if isinstance(value, str):
            norm = value.strip().lower()
            if norm in ("", "0", "false", "no", "off", "none", "null"):
                return False
            if norm in ("1", "true", "yes", "on"):
                return True
        return bool(value)

    @classmethod
    def _audio_file_sort_key(cls, af: dict) -> tuple[int, int, bool, int]:
        disc = None
        for key in ("discNumFromMeta", "discNumFromFilename", "disc"):
            disc = cls._coerce_optional_int(af.get(key))
            if disc is not None:
                break
        track = None
        for key in ("trackNumFromMeta", "trackNumFromFilename", "track"):
            track = cls._coerce_optional_int(af.get(key))
            if track is not None:
                break
        index = cls._coerce_optional_int(af.get("index"))
        return (disc or 0, track or 0, index is None, index if index is not None else 0)

    @staticmethod
    def _extract_audio_file_ext(af: dict) -> str:
        metadata = af.get("metadata")
        candidates = []
        if isinstance(metadata, dict):
            candidates.append(metadata.get("ext"))
        candidates.append(af.get("ext"))
        if isinstance(metadata, dict):
            for path_key in ("filename", "path"):
                raw_path = metadata.get(path_key)
                if isinstance(raw_path, str) and raw_path:
                    clean_path = raw_path.split("?", 1)[0].split("#", 1)[0]
                    candidates.append(os.path.splitext(clean_path)[1])
        for raw in candidates:
            if isinstance(raw, str):
                cleaned = raw.strip().lstrip(".").strip().lower()
                if cleaned and cleaned.isalnum():
                    return cleaned
        return "mp3"

    def get_audio_files(self, item_id):
        if not self.is_configured():
            logger.warning(
                f"⚠️ ABS: get_audio_files('{item_id}') skipped — client is not configured "
                "(missing/unset ABS_SERVER or per-user ABS_KEY for this credential context)"
            )
            return []
        self._update_session_headers()
        url = f"{self.base_url}/api/items/{item_id}"
        try:
            # expanded=1 is required: the base (non-expanded) Library Item
            # response does not reliably include media.audioFiles per the
            # ABS API docs (https://api.audiobookshelf.org/), which caused
            # this to silently return [] for valid, playable audiobooks.
            r = self.session.get(url, params={"expanded": 1}, timeout=self.timeout)
            if r.status_code == 200:
                data = r.json()
                files = []
                # Return stream URLs and any matching mounted audio paths.
                raw_audio_files = data.get('media', {}).get('audioFiles', [])
                audio_files = [
                    af for af in raw_audio_files
                    if isinstance(af, dict) and not self._is_excluded_audio_file(af.get('exclude'))
                ]
                if audio_files and all(self._coerce_optional_int(af.get('index')) is not None for af in audio_files):
                    audio_files.sort(key=lambda af: (self._coerce_optional_int(af.get('index')),) + self._audio_file_sort_key(af))
                else:
                    audio_files.sort(key=self._audio_file_sort_key)

                root = os.environ.get("AUDIOBOOKS_DIR", "/audiobooks")
                mounted_root = os.path.realpath(root) if root and os.path.isabs(root) else None
                for af in audio_files:
                    ino = af.get('ino')
                    if ino is None or isinstance(ino, bool):
                        continue
                    ino_str = ino.strip() if isinstance(ino, str) else str(ino)
                    if not ino_str:
                        continue
                    stream_url = f"{self.base_url}/api/items/{item_id}/file/{ino_str}?token={self.token}"
                    entry = {
                        "stream_url": stream_url,
                        "ext": self._extract_audio_file_ext(af)
                    }
                    metadata = af.get("metadata") or {}
                    path = metadata.get("path") if isinstance(metadata, dict) else None
                    size = metadata.get("size") if isinstance(metadata, dict) else None
                    if self._coerce_optional_int(size):
                        entry["size"] = self._coerce_optional_int(size)
                    if isinstance(path, str) and os.path.isabs(path) and mounted_root:
                        try:
                            mounted_path = os.path.realpath(path)
                            expected_size = int(size)
                            if (expected_size > 0
                                    and os.path.commonpath((mounted_root, mounted_path)) == mounted_root
                                    and os.path.isfile(mounted_path)
                                    and os.path.getsize(mounted_path) == expected_size):
                                entry["local_path"] = mounted_path
                        except (TypeError, ValueError, OSError):
                            pass
                    files.append(entry)
                if not files:
                    logger.warning(f"⚠️ ABS item '{item_id}' returned 200 but media.audioFiles was empty")
                return files
            logger.warning(f"⚠️ ABS: Failed to fetch audio files for item '{item_id}' (status {r.status_code})")
            return []
        except Exception as e:
            logger.error(f"❌ Error getting audio files: {e}", exc_info=True)
            return []

    def get_ebook_files(self, item_id, *, strict: bool = False, ext: str = "epub") -> list[dict]:
        """Get an item's ebook files of one format (from libraryFiles).

        ABS also holds PDF, MOBI and AZW3 books, but BookBridge can only align, sync or forge EPUBs.
        Only a caller fetching the file of an existing mapping asks for that mapping's format.
        """
        # ABS can never serve a key BookBridge minted for a book with no ABS item.
        if is_synthetic_book_key(item_id):
            return []
        if not self.is_configured():
            if strict:
                raise RuntimeError("ABS is not configured")
            return []
        self._update_session_headers()
        url = f"{self.base_url}/api/items/{item_id}"
        try:
            r = self.session.get(url, timeout=self.timeout)
            if r.status_code == 200:
                data = r.json()
                if strict and not isinstance(data, dict):
                    raise RuntimeError("ABS item detail returned an invalid response")
                if strict and "libraryFiles" not in data:
                    raise RuntimeError("ABS item detail is missing its library file list")
                library_files = data.get('libraryFiles', [])
                if strict and (not isinstance(library_files, list)
                               or any(not isinstance(item, dict) for item in library_files)):
                    raise RuntimeError("ABS item detail has an invalid library file list")
                ebook_files = []
                
                for f in library_files:
                    file_ext = f.get('metadata', {}).get('ext') or f.get('ext') or ""
                    if file_ext.lower().replace('.', '') == ext:
                         stream_url = f"{self.base_url}/api/items/{item_id}/file/{f['ino']}?token={self.token}"
                         ebook_files.append({
                             "stream_url": stream_url,
                             "ext": ext,
                             "ino": f['ino']
                         })
                return ebook_files
            if strict:
                raise RuntimeError(f"ABS item detail failed ({r.status_code})")
            return []
        except Exception as e:
            if strict:
                raise
            logger.error(f"❌ Error getting ebook files: {e}", exc_info=True)
            return []

    def find_ebook_item_for_file(self, local_path) -> Optional[str]:
        """Return the ABS item whose primary ebook is the file at local_path, or None.

        The primary ebook must have the same filename and size. ABS and BookBridge may
        mount one library at different roots, so among several matches the one sharing
        the most trailing folder names wins; a tie links nothing. Supplementary ebooks
        never match because ABS keeps ebook progress on the primary file only.
        """
        local = PurePosixPath(str(local_path).replace("\\", "/"))
        try:
            local_size = os.stat(local_path).st_size
        except OSError:
            return None
        if not self.is_configured():
            return None
        self._update_session_headers()
        suffix = local.suffix.lstrip(".").lower()
        scored = []
        # shortcut: lists every library per lookup; cache the listing if discovery gets frequent.
        for lib in self.get_libraries():
            # An unchecked library could hold a rival match, so fail closed.
            try:
                r = self.session.get(f"{self.base_url}/api/libraries/{lib['id']}/items", timeout=self.timeout)
                if r.status_code != 200:
                    logger.warning(
                        "ABS: Library %s returned status %s for ebook lookup; file '%s' is not linked",
                        lib.get("id"), r.status_code, local.name,
                    )
                    return None
                items = r.json().get("results", []) or []
            except Exception as e:
                logger.warning(
                    "ABS: Library %s failed for ebook lookup; file '%s' is not linked",
                    lib.get("id"), local.name, exc_info=True,
                )
                return None
            for item in items:
                if str((item.get("media") or {}).get("ebookFormat") or "").lower() != suffix:
                    continue
                if PurePosixPath(str(item.get("path") or "")).name not in (local.parent.name, local.name):
                    continue
                details = self.get_item_details(item["id"])
                if not details:
                    logger.warning(
                        "ABS: Item %s details unavailable; file '%s' is not linked",
                        item["id"], local.name,
                    )
                    return None
                ebook = (details.get("media") or {}).get("ebookFile") or {}
                meta = ebook.get("metadata") or {}
                if meta.get("filename") != local.name or meta.get("size") != local_size:
                    continue
                shared = 0
                for remote_part, local_part in zip(reversed(PurePosixPath(str(meta.get("path") or "")).parts), reversed(local.parts)):
                    if remote_part != local_part:
                        break
                    shared += 1
                scored.append((shared, str(item["id"])))
        scored.sort(reverse=True)
        if len(scored) > 1 and scored[0][0] == scored[1][0]:
            logger.info("ABS: '%s' matches %d Audiobookshelf ebooks equally; not linking it", local.name, len(scored))
            return None
        return scored[0][1] if scored else None

    def search_ebooks(self, query, *, strict: bool = False):
        """Search for ebooks across all book libraries.

        Results carry "subtitle" and "seriesName" when ABS supplies them.
        """
        if not self.is_configured():
            if strict:
                raise RuntimeError("ABS is not configured")
            return []
        self._update_session_headers()
        results = []
        try:
            # Get all libraries first
            r_libs = self.session.get(f"{self.base_url}/api/libraries", timeout=self.timeout)
            if r_libs.status_code != 200:
                logger.warning(f"⚠️ ABS Search: Failed to get libraries (status {r_libs.status_code})")
                if strict:
                    raise RuntimeError(f"ABS library lookup failed ({r_libs.status_code})")
                return []

            library_payload = r_libs.json()
            if strict and (not isinstance(library_payload, dict)
                           or not isinstance(library_payload.get("libraries"), list)):
                raise RuntimeError("ABS library lookup returned an invalid response")
            libraries = library_payload.get('libraries', [])
            logger.debug(f"ABS Search: Found {len(libraries)} libraries to search")
            
            # Search ALL libraries to support mixed content (e.g. ebooks in audiobook libraries)
            for lib in libraries:
                lib_name = lib.get('name', 'Unknown')
                lib_type = lib.get('mediaType', 'unknown')
                logger.debug(f"   Searching library '{lib_name}' (type: {lib_type})")
                
                search_url = f"{self.base_url}/api/libraries/{lib['id']}/search"
                params = {'q': query, 'limit': 10}
                r = self.session.get(search_url, params=params, timeout=self.timeout)
                
                if r.status_code == 200:
                    data = r.json()
                    if strict and not isinstance(data, dict):
                        raise RuntimeError("ABS ebook search returned an invalid response")
                    if strict:
                        result_keys = {"book", "libraryItem", "results", "podcast"}
                        if not result_keys.intersection(data) or any(
                            not isinstance(data[key], list) for key in result_keys.intersection(data)
                        ):
                            raise RuntimeError("ABS ebook search returned an invalid response")
                    # ABS returns different keys: book, podcast, libraryItem, etc.
                    # For books: data.get('book', [])
                    # For audiobooks in mixed mode: data might have 'libraryItem' or similar
                    
                    # Try different possible keys
                    items = data.get('book', []) or data.get('libraryItem', []) or data.get('results', [])
                    if strict and len(items) >= 10:
                        raise RuntimeError("ABS ebook search may have reached its result limit")
                    
                    if items:
                        logger.debug(f"   ABS Search: Found {len(items)} hits in library '{lib_name}'")
                        for item in items:
                            if strict and (
                                not isinstance(item, dict)
                                or not isinstance(item.get("libraryItem", item), dict)
                                or not item.get("libraryItem", item).get("id")
                            ):
                                raise RuntimeError("ABS ebook search returned an invalid item")
                            # Handle different response structures
                            if isinstance(item, dict):
                                lib_item = item.get('libraryItem', item)
                                metadata = lib_item.get('media', {}).get('metadata', {}) or lib_item.get('metadata', {})
                                item_id = lib_item.get('id', item.get('id'))
                                title = metadata.get('title') or item.get('matchKey')
                                author = metadata.get('authorName') or metadata.get('author')
                                
                                results.append({
                                    "id": item_id,
                                    "title": title,
                                    "author": author,
                                    "libraryId": lib['id'],
                                    "source": "ABS",
                                    "ext": "epub",
                                    "subtitle": metadata.get('subtitle'),
                                    "seriesName": metadata.get('seriesName'),
                                    "language": metadata.get('language')
                                })
                    else:
                        logger.debug(f"   No items found in library '{lib_name}'")
                else:
                    logger.warning(f"⚠️    Search failed for library '{lib_name}' (status {r.status_code})")
                    if strict:
                        raise RuntimeError(f"ABS ebook search failed ({r.status_code})")
                    
            return results
        except Exception as e:
            if strict:
                raise
            logger.error(f"❌ Error searching ABS ebooks: {e}", exc_info=True)
            return []

    def download_file(self, stream_url, output_path):
        """Download file from stream_url to output_path."""
        return self._read_file(stream_url, lambda response: stream_response_to_path(
            response, output_path, expected_size=response_declares_size(response), min_size=1024,
        ), output_path=output_path)

    def fingerprint_file(self, stream_url):
        return self._read_file(stream_url, lambda response: fingerprint_response(response, min_size=1024)) or None

    def _read_file(self, stream_url, consume, *, output_path=None):
        self._update_session_headers()
        try:
            logger.info(f"⬇️ ABS: Downloading file from {stream_url.split('?', 1)[0]}...")
            # identity encoding keeps Content-Length comparable with the bytes written.
            headers = {"Accept-Encoding": "identity"}
            with self.session.get(stream_url, headers=headers, stream=True, timeout=120) as r:
                r.raise_for_status()
                try:
                    return consume(r)
                except IncompleteTransferError as e:
                    if output_path is not None:
                        logger.error(
                            "❌ ABS Download truncated: got %s bytes, expected %s (%s)",
                            e.actual_size,
                            e.expected_size if e.expected_size is not None else "unknown",
                            output_path,
                            exc_info=True,
                        )
                    else:
                        logger.error("ABS audio fingerprint rejected an incomplete response: %s", e, exc_info=True)
                    return False
        except Exception as e:
            error = str(e).replace(stream_url, stream_url.split("?", 1)[0])
            if self.token:
                error = error.replace(self.token, "[redacted]")
            logger.error("❌ ABS Download failed: %s", error)
            # A failed transfer must not destroy a previously valid destination; the
            # staged-file publication path only replaces the final file after success.
            return False

    def get_item_details(self, item_id):
        # ABS can never serve a key BookBridge minted for a book with no ABS item.
        if is_synthetic_book_key(item_id):
            return None
        if not self.is_configured():
            logger.warning(
                f"⚠️ ABS: get_item_details('{item_id}') skipped — client is not configured "
                "(missing/unset ABS_SERVER or per-user ABS_KEY for this credential context)"
            )
            return None
        self._update_session_headers()
        url = f"{self.base_url}/api/items/{item_id}"
        try:
            # expanded=1 mirrors get_audio_files(): callers of get_item_details
            # read media.audioFiles / media.chapters, which are only reliably
            # populated on the expanded response per the ABS API docs.
            r = self.session.get(url, params={"expanded": 1}, timeout=self.timeout)
            if r.status_code == 200: return r.json()
            logger.warning(f"⚠️ ABS: Failed to fetch item details for '{item_id}' (status {r.status_code})")
        except Exception as e:
            logger.error(f"❌ Error getting item details: {e}", exc_info=True)
        return None

    def get_listening_stats(self):
        """Fetch aggregated audiobook listening stats for the current ABS user."""
        if not self.is_configured():
            return None

        self._update_session_headers()
        url = f"{self.base_url}/api/me/listening-stats"
        try:
            r = self.session.get(url, timeout=self.timeout)
            if r.status_code == 200:
                return self._listening_stats_without_podcasts(r.json())
            logger.warning(
                "ABS: Failed to fetch listening stats (%s) - %s",
                r.status_code,
                sanitize_log_data(r.text),
            )
        except Exception as e:
            logger.error(f"ABS: Error fetching listening stats: {e}", exc_info=True)
        return None

    def _listening_stats_without_podcasts(self, stats: Optional[dict]) -> Optional[dict]:
        """ABS adds podcast episodes into its listening totals and has no way to leave them
        out, so a podcast listener's totals are added up again from the audiobook sessions.
        None when those cannot be read."""
        items = ((stats or {}).get("items") or {}).values()
        # Only a podcast's metadata has a feed.
        if not any("feedUrl" in ((item or {}).get("mediaMetadata") or {}) for item in items):
            return stats
        sessions = self._get_all_listening_sessions()
        if sessions is None:
            return None
        books = [session for session in sessions if not is_podcast_session(session)]
        totals = {"totalTime": 0.0, "items": {}, "days": {}, "recentSessions": books[:10]}
        for session in books:
            seconds = float(session.get("timeListening") or 0)
            item = totals["items"].setdefault(session.get("libraryItemId"), {
                "id": session.get("libraryItemId"), "timeListening": 0.0,
                "mediaMetadata": session.get("mediaMetadata"),
            })
            item["timeListening"] += seconds
            totals["totalTime"] += seconds
            if session.get("date") and seconds > 0:
                totals["days"][session["date"]] = totals["days"].get(session["date"], 0.0) + seconds
        return totals

    def _get_all_listening_sessions(self) -> Optional[list]:
        """Every listening session of the current ABS user, newest first, or None if a page fails."""
        sessions = {}
        page = 0
        while True:
            batch = self._get_listening_sessions_page(_ALL_SESSIONS_PAGE_SIZE, page)
            if batch is None:
                return None
            known = len(sessions)
            # By id: a listen between two reads moves the last row onto the next page.
            sessions.update((session.get("id"), session) for session in batch if isinstance(session, dict))
            if len(batch) < _ALL_SESSIONS_PAGE_SIZE or len(sessions) == known:
                return list(sessions.values())
            page += 1

    def get_listening_sessions(self, limit=10, page=0):
        """Fetch one page of the current ABS user's listening sessions, newest first.

        Podcast episodes are included, so that a short page still means the last one."""
        return self._get_listening_sessions_page(limit, page) or []

    def _get_listening_sessions_page(self, limit: int, page: int) -> Optional[list]:
        """One page of listening sessions, or None when it cannot be read."""
        if not self.is_configured():
            return None

        self._update_session_headers()
        url = f"{self.base_url}/api/me/listening-sessions"
        try:
            r = self.session.get(
                url,
                params={"itemsPerPage": int(limit or 10), "page": int(page or 0)},
                timeout=self.timeout,
            )
            if r.status_code == 200:
                data = r.json() or {}
                return data.get("sessions", []) or []
            logger.warning(
                "ABS: Failed to fetch listening sessions (%s) - %s",
                r.status_code,
                sanitize_log_data(r.text),
            )
        except Exception as e:
            logger.error(f"ABS: Error fetching listening sessions: {e}", exc_info=True)
        return None

    def get_item_listening_sessions(self, item_id, items_per_page=100, page=0):
        """Fetch one page of the current ABS user's sessions for one library item, newest first."""
        if not self.is_configured():
            return None

        self._update_session_headers()
        url = f"{self.base_url}/api/me/item/listening-sessions/{item_id}"
        try:
            r = self.session.get(
                url,
                params={"itemsPerPage": int(items_per_page or 100), "page": int(page or 0)},
                timeout=self.timeout,
            )
            if r.status_code == 200:
                return r.json() or {}
            logger.warning(
                "ABS: Failed to fetch listening sessions for item '%s' (%s) - %s",
                item_id,
                r.status_code,
                sanitize_log_data(r.text),
            )
        except Exception as e:
            logger.error(f"ABS: Error fetching listening sessions for item '{item_id}': {e}", exc_info=True)
        return None

    def get_progress_with_status(self, item_id: str) -> tuple[dict | None, int | None]:
        """Return progress and its HTTP status, preserving an expected 404."""
        if not self.is_configured():
            return None, None
        self._update_session_headers()
        url = f"{self.base_url}/api/me/progress/{item_id}"
        try:
            r = self.session.get(url, timeout=self.timeout)
            if r.status_code == 200:
                data = r.json()
                if not isinstance(data, dict):
                    logger.warning(
                        "⚠️ ABS progress returned non-object JSON for item %s: %s",
                        item_id, type(data).__name__,
                    )
                    return None, 200
                return data, 200
            return None, r.status_code
        except Exception:
            logger.exception(f"Error fetching ABS progress for item {item_id}")
            return None, None

    def get_progress(self, item_id: str, *, strict: bool = False) -> dict | None:
        """This user's progress for an item. ``strict`` raises when the read fails, so None means only that ABS answered 404."""
        response, status = self.get_progress_with_status(item_id)
        if strict and not ((status == 404 and response is None) or (status == 200 and isinstance(response, dict))):
            raise RuntimeError(f"ABS progress could not be read (status={status})")
        return response

    def item_exists(self, item_id: str) -> Optional[bool]:
        """
        Check if an Audiobookshelf library item exists.

        Returns:
            True if the item exists (HTTP 200).
            False only on a definitive 404 (item is gone).
            None when existence could not be determined (not configured,
            transport error, or any non-200/404 status).
        Callers treat False as proof the mapping is stale.
        """
        if not self.is_configured():
            return None
        self._update_session_headers()
        url = f"{self.base_url}/api/items/{item_id}"
        try:
            r = self.session.get(url, timeout=self.timeout)
            if r.status_code == 200:
                return True
            if r.status_code == 404:
                logger.debug("ABS library item not found: %s", item_id)
                return False
            logger.debug("ABS item_exists unexpected status %s for item %s", r.status_code, item_id)
            return None
        except Exception as e:
            logger.debug("ABS item_exists error for item %s: %s", item_id, e, exc_info=True)
            return None

    @staticmethod
    def _positive_number(value) -> float | None:
        try:
            number = float(value)
        except (TypeError, ValueError):
            return None
        return number if number > 0 else None

    def _completion_duration(self, abs_id: str, progress: dict | None = None) -> float | None:
        """Resolve the authoritative ABS duration used for a completion sync."""
        duration = self._positive_number((progress or {}).get("duration"))
        if duration is not None:
            return duration

        details = self.get_item_details(abs_id) or {}
        media = details.get("media") or {}
        return self._positive_number(media.get("duration"))

    @staticmethod
    def _session_update_succeeded(result) -> bool:
        return isinstance(result, dict) and bool(result.get("success"))

    def _refresh_finished_progress_event(self, abs_id: str) -> None:
        """Best-effort session sync of an already-finished item at its current position.

        Audiobookshelf's direct progress endpoint emits ``user_updated`` while
        playback-session sync emits ``user_item_progress_updated``. Some clients
        subscribe only to the latter. Re-syncing the unchanged currentTime after
        the explicit finished flag is set carries that flag through the normal
        progress event without adding listening time or moving the position.
        """
        progress = self.get_progress(abs_id)
        if not progress or not progress.get("isFinished"):
            logger.warning(
                "⚠️ ABS completion was not readable as finished after direct update; "
                "skipping session refresh for '%s'",
                abs_id,
            )
            return

        try:
            current_time = float(progress.get("currentTime"))
        except (TypeError, ValueError):
            logger.warning(
                "⚠️ ABS completion has no usable currentTime; skipping session refresh for '%s'",
                abs_id,
            )
            return

        result = self.update_progress(abs_id, current_time, 0.0)
        if not self._session_update_succeeded(result):
            logger.warning(
                "⚠️ ABS item '%s' was marked finished, but the follow-up session refresh failed",
                abs_id,
            )

    def mark_finished(self, abs_id):
        """Mark an ABS item finished and notify session-progress subscribers."""
        if not self.is_configured():
            logger.error("❌ Cannot mark ABS item finished: ABS is not configured")
            return False

        # Prefer the same playback-session path as ordinary progress writes. ABS
        # emits user_item_progress_updated for this path, which keeps official and
        # third-party clients current without polling. A zero timeListened value is
        # deliberate: completion propagated from reading is not listening time.
        progress = self.get_progress(abs_id)
        duration = self._completion_duration(abs_id, progress)
        if duration is not None:
            session_result = self.update_progress(abs_id, duration, 0.0)
            if self._session_update_succeeded(session_result):
                confirmed = self.get_progress(abs_id)
                if confirmed and confirmed.get("isFinished"):
                    logger.info(f"✅ Marked ABS item as finished via session sync: {abs_id}")
                    return True
                logger.debug(
                    "ABS session reached the end for '%s' but did not set isFinished; "
                    "falling back to an explicit progress update",
                    abs_id,
                )
            else:
                logger.warning(
                    "⚠️ ABS session-based completion failed for '%s'; falling back to an explicit progress update",
                    abs_id,
                )
        else:
            logger.warning(
                "⚠️ ABS item '%s' has no usable duration; falling back to an explicit progress update",
                abs_id,
            )

        url = f"{self.base_url}/api/me/progress/{abs_id}"
        payload = {"isFinished": True}

        try:
            r = self.session.patch(url, json=payload, headers=self.headers, timeout=self.timeout)
            if r.status_code in (200, 204):
                logger.info(f"✅ Marked ABS item as finished: {abs_id}")
                # If the session path could not establish completion (for example
                # a library configured to mark finished at exactly 100%), the
                # explicit PATCH is authoritative. Refresh the unchanged position
                # through a session so clients that only consume
                # user_item_progress_updated receive the finished flag as well.
                self._refresh_finished_progress_event(abs_id)
                return True

            logger.error(f"❌ Failed to mark ABS item finished: {r.status_code} - {sanitize_log_data(r.text)}")
            return False
        except Exception as e:
            logger.error(f"❌ Error marking ABS item finished '{abs_id}': {e}", exc_info=True)
            return False

    def clear_finished(self, abs_id, current_time: Optional[float] = None, duration: Optional[float] = None) -> bool:
        """Clear an ABS item's finished state before rewriting progress backward."""
        if not self.is_configured():
            logger.error("❌ Cannot clear ABS finished state: ABS is not configured")
            return False

        url = f"{self.base_url}/api/me/progress/{abs_id}"
        payload = {"isFinished": False, "hideFromContinueListening": False}
        if (
            current_time is not None
            and not isinstance(current_time, bool)
            and isinstance(current_time, (int, float))
            and math.isfinite(current_time)
            and current_time >= 0
        ):
            payload["currentTime"] = float(current_time)
            if (
                duration is not None
                and not isinstance(duration, bool)
                and isinstance(duration, (int, float))
                and math.isfinite(duration)
                and duration > 0
            ):
                payload["progress"] = max(0.0, min(1.0, float(current_time) / float(duration)))

        try:
            r = self.session.patch(url, json=payload, headers=self.headers, timeout=self.timeout)
            if r.status_code in (200, 204):
                logger.info(f"↩️ Cleared ABS finished state before rewind: {abs_id}")
                return True
            logger.error(f"❌ Failed to clear ABS finished state: {r.status_code} - {sanitize_log_data(r.text)}")
            return False
        except Exception as e:
            logger.error(f"❌ Error clearing ABS finished state '{abs_id}': {e}", exc_info=True)
            return False

    def update_ebook_progress(self, item_id, progress, location):
        """
        Update ebook progress for an item.

        Args:
            item_id: The item ID to update
            progress: The ebook progress as a float (0.0 to 1.0)
            location: Required ebook location (EPUB CFI format)
        """
        # Validate required parameters
        if location is None:
            logger.error("❌ Ebook location is required for progress updates")
            return False

        self._update_session_headers()
        # Ensure we use a float for the progress
        progress = float(progress)
        url = f"{self.base_url}/api/me/progress/{item_id}"
        payload = {
            "ebookProgress": progress,
            "ebookLocation": location
        }

        try:
            r = self.session.patch(url, json=payload, timeout=self.timeout)
            if r.status_code in (200, 204):
                logger.debug(f"ABS ebook progress updated: {item_id} -> {progress} at location: {location[:50]}...")
                return True
            else:
                logger.error(f"❌ ABS ebook update failed: {r.status_code} - {r.text}")
                return False
        except Exception as e:
            logger.error(f"❌ Failed to update ABS ebook progress: {e}", exc_info=True)
            return False

    def update_progress(self, abs_id, timestamp, time_listened,
                        listening_gap_seconds: Optional[float] = None):
        """
        Update progress using session-based sync.
        Creates a session, syncs progress, then closes the session. With
        ``listening_gap_seconds``, credited listening continues one open session instead.
        """
        if timestamp > 1000000:
            timestamp = timestamp / 1000.0
            logger.warning(f"⚠️ Converted ABS timestamp from milliseconds to seconds: {timestamp}")

        timestamp = float(timestamp)
        if time_listened is None:
            time_listened = 0.0
        time_listened = float(time_listened)

        payload = {
            "currentTime": timestamp,
            "timeListened": time_listened
        }
        if listening_gap_seconds:
            return self._sync_listening_session(abs_id, payload, listening_gap_seconds)
        return self.update_progress_using_payload(abs_id, payload)

    def update_progress_using_payload(self, abs_id, payload: dict):
        session_id = self.create_session(abs_id)
        if not session_id:
            logger.error(f"❌ Failed to create ABS session for item '{abs_id}'")
            return {"success": False, "code": None, "reason": f"Failed to create ABS session for item {abs_id}"}
        result = None
        try:
            result = self._post_session_sync(abs_id, session_id, payload)
            return result
        finally:
            if not (isinstance(result, dict) and result.get("code") == 404):
                try:
                    self.close_session(session_id)
                except Exception as close_err:
                    logger.debug(f"Failed to close ABS session {session_id}: {close_err}")

    def _sync_listening_session(self, abs_id, payload: dict, gap_seconds: float) -> dict:
        """Credit listening to one open session per sitting, as an ABS player does.

        ABS saves a session on every sync, so its time is kept even if it is never closed.
        """
        from src.services.reading_session_aggregator import unexplained_idle_seconds

        key = (self.base_url, self.token, abs_id)
        now = time.time()
        with _listening_sessions_lock:
            entry = _listening_sessions.get(key)
        if entry and unexplained_idle_seconds(now - entry[1], payload["timeListened"]) <= gap_seconds:
            result = self._post_session_sync(abs_id, entry[0], payload)
            # 404: ABS restarted or closed it, so start another below.
            if result["code"] != 404:
                if result["success"]:
                    with _listening_sessions_lock:
                        _listening_sessions[key] = (entry[0], now)
                return result
        session_id = self.create_session(abs_id, device_id=_ABS_LISTENING_DEVICE_ID)
        if not session_id:
            logger.error(f"❌ Failed to create ABS session for item '{abs_id}'")
            return {"success": False, "code": None, "reason": f"Failed to create ABS session for item {abs_id}"}
        result = None
        try:
            result = self._post_session_sync(abs_id, session_id, payload)
            with _listening_sessions_lock:
                if result["success"]:
                    _listening_sessions[key] = (session_id, now)
                else:
                    _listening_sessions.pop(key, None)
            return result
        finally:
            if not (isinstance(result, dict) and (result.get("success") or result.get("code") == 404)):
                with _listening_sessions_lock:
                    _listening_sessions.pop(key, None)
                try:
                    self.close_session(session_id)
                except Exception as close_err:
                    logger.debug(f"Failed to close ABS listening session {session_id}: {close_err}")

    def close_idle_listening_sessions(self, idle_seconds: float) -> None:
        """Close this ABS user's listening sessions with no sync for ``idle_seconds``."""
        now = time.time()
        with _listening_sessions_lock:
            idle = [key for key, (_, last) in _listening_sessions.items()
                    if key[:2] == (self.base_url, self.token) and now - last > idle_seconds]
            session_ids = [_listening_sessions.pop(key)[0] for key in idle]
        for session_id in session_ids:
            self.close_session(session_id)

    def _post_session_sync(self, abs_id, session_id, payload: dict) -> dict:
        self._update_session_headers()
        try:
            url = f"{self.base_url}/api/session/{session_id}/sync"
            r = self.session.post(url, json=payload, timeout=self.timeout)
            if r.status_code in (200, 204):
                logger.debug(f"ABS progress updated via session: {abs_id}, payload: {payload}")
                return {"success": True, "code": r.status_code, "response": r.text}
            elif r.status_code == 404:
                logger.warning(f"⚠️ ABS session not found (404): '{session_id}'")
                return {"success": False, "code": 404, "response": r.text}
            else:
                logger.error(f"❌ ABS session sync failed: {r.status_code} - {r.text}")
                return {"success": False, "code": r.status_code, "response": r.text}
        except Exception as e:
            logger.error(f"❌ Failed to sync ABS session progress: {e}", exc_info=True)
            return {"success": False, "code": None, "reason": str(e)}

    def get_bookmarks(self) -> Optional[list[dict]]:
        """Every bookmark of this user (``[{libraryItemId, title, time, createdAt}]``), None when unreadable.

        Older servers lack ``GET /api/me/bookmarks``; their ``GET /api/me`` carries the same list.
        """
        self._update_session_headers()
        for path, key in (("/api/me/bookmarks", "bookmarks"), ("/api/me", "bookmarks")):
            try:
                r = self.session.get(f"{self.base_url}{path}", timeout=self.timeout)
                if r.status_code != 200:
                    continue
                data = r.json()
                data = data.get(key) if isinstance(data, dict) else data
                if isinstance(data, list):
                    # Callers read a missing bookmark as a deletion, so a partly unreadable list is no list.
                    if all(isinstance(bm, dict) and bm.get("libraryItemId")
                           and isinstance(bm.get("time"), (int, float)) and not isinstance(bm.get("time"), bool)
                           for bm in data):
                        return data
                    logger.warning("⚠️ ABS bookmark list has unreadable entries; skipping this read")
                    return None
            except Exception as e:
                logger.error(f"❌ Error fetching ABS bookmarks: {e}", exc_info=True)
        return None

    def _bookmark_request(self, method: str, item_id: str, body: Optional[dict] = None,
                          time_s: Optional[float] = None) -> bool:
        self._update_session_headers()
        suffix = "" if time_s is None else f"/{time_s}"
        try:
            r = self.session.request(method, f"{self.base_url}/api/me/item/{item_id}/bookmark{suffix}",
                                     json=body, timeout=self.timeout)
            return r.status_code == 200
        except Exception as e:
            logger.error(f"❌ ABS bookmark {method} failed: {e}", exc_info=True)
            return False

    def create_bookmark(self, item_id: str, time_s: int, title: str) -> bool:
        """Create a bookmark. ABS overwrites the title of one already at that time, so check first."""
        return self._bookmark_request("POST", item_id, {"time": time_s, "title": title})

    def update_bookmark(self, item_id: str, time_s: float, title: str) -> bool:
        """Change the title of the bookmark at ``time_s``."""
        return self._bookmark_request("PATCH", item_id, {"time": time_s, "title": title})

    def delete_bookmark(self, item_id: str, time_s: float) -> bool:
        """Delete the bookmark at ``time_s``."""
        return self._bookmark_request("DELETE", item_id, time_s=time_s)

    def get_all_progress_raw(self) -> Optional[ABSBulkProgress]:
        """Fetch all user progress in one API call (`mediaProgress` from GET /api/me).

        Returns None when the read failed, so callers can tell it from "no progress".
        """
        self._update_session_headers()
        url = f"{self.base_url}/api/me"
        try:
            r = self.session.get(url, timeout=self.timeout)
            if r.status_code != 200:
                logger.warning(f"⚠️ Failed to fetch all progress: {r.status_code}")
                return None
            # The User object includes the user's token: keep only what is used here
            user = r.json()
            progress = ABSBulkProgress(
                (item.get('libraryItemId'), item) for item in user['mediaProgress'] if item.get('libraryItemId')
            )
            # librariesAccessible must also be empty: GET /api/libraries lists only those when set
            permissions = user.get('permissions') or {}
            progress.can_access_all_items = not user.get('librariesAccessible') and all(
                permissions.get(key) is True
                for key in _ABS_ALL_ITEMS_PERMISSIONS
            )
            return progress
        except Exception as e:
            logger.error(f"❌ Error fetching all ABS progress: {e}", exc_info=True)
            return None

    def get_finished_book_ids(self) -> Optional[list]:
        """Library item ids this account has finished, or None when the read failed."""
        progress = self.get_all_progress_raw()
        if progress is None:
            return None
        return [
            item_id for item_id, item in progress.items()
            if item.get("isFinished") and not item.get("episodeId")
        ]

    def _fetch_library_catalog(self) -> Optional[list[dict]]:
        """Fetch all library items with their complete raw metadata."""
        self._update_session_headers()
        condition_key = f"abs-item-listing:{self.base_url}:{hash(self.token) & 0xffff}"
        try:
            response = self.session.get(f"{self.base_url}/api/libraries", timeout=self.timeout)
            response.raise_for_status()
            payload = response.json()
            libraries = payload.get('libraries') if isinstance(payload, dict) else None
            if not isinstance(libraries, list):
                raise ValueError("libraries response is malformed")
            items = []
            for library in libraries:
                if not isinstance(library, dict):
                    raise ValueError("library row is malformed")
                library_id = library.get('id')
                if (
                    isinstance(library_id, bool)
                    or library_id is None
                    or not str(library_id).strip()
                ):
                    raise ValueError("library row has no usable id")
                response = self.session.get(
                    f"{self.base_url}/api/libraries/{library_id}/items",
                    params={"limit": 0, "minified": 1},
                    timeout=self.timeout,
                )
                response.raise_for_status()
                data = response.json()
                if not isinstance(data, dict):
                    raise ValueError("library item response is malformed")
                rows, total = data.get('results'), data.get('total')
                if (
                    not isinstance(rows, list)
                    or isinstance(total, bool)
                    or not isinstance(total, int)
                    or total < 0
                    or len(rows) != total
                ):
                    raise ValueError("library item count is malformed or incomplete")
                for item in rows:
                    if (
                        not isinstance(item, dict)
                        or isinstance(item.get("id"), bool)
                        or item.get("id") is None
                        or not str(item.get("id")).strip()
                    ):
                        raise ValueError("library item has no usable id")
                    item.setdefault("libraryId", library_id)
                items.extend(rows)
        except Exception as exc:
            get_persistent_condition_logger().warn(
                logger, condition_key, "⚠️ ABS: Failed to list library items: %s", exc, exc_info=True
            )
            return None
        get_persistent_condition_logger().resolve(logger, condition_key, "✅ ABS: Library item listing recovered")
        return items

    def get_library_catalog(
        self, force_refresh: bool = False
    ) -> Optional[list[dict]]:
        """Return complete raw library items, or None if any listing is incomplete.

        Results are cached per client and server+token for the same 30-minute
        window as the id listing, preserving raw metadata and library provenance.
        """
        cache_key = (self.base_url, self.token)
        cached = self._library_catalog_cache
        if (
            not force_refresh
            and cached and cached[0] == cache_key and cached[1] > time.monotonic()
        ):
            return cached[2]
        items = self._fetch_library_catalog()
        if items is None:
            return None
        expires_at = time.monotonic() + _ABS_ITEM_LISTING_TTL_SECONDS
        self._library_catalog_cache = (cache_key, expires_at, items)
        self._item_ids_cache = (cache_key, expires_at, {item['id'] for item in items})
        return items

    def get_all_item_ids(self) -> Optional[set[str]]:
        """Ids of every item in the user's libraries, or None when a listing failed.

        The listing is cached per server+token for 30 minutes: callers treat an
        id in it as present and must verify a miss themselves (it may be new).
        """
        cache_key = (self.base_url, self.token)
        cached = self._item_ids_cache
        if cached and cached[0] == cache_key and cached[1] > time.monotonic():
            return cached[2]
        items = self._fetch_library_catalog()
        if items is None:
            return None
        item_ids = {item['id'] for item in items}
        expires_at = time.monotonic() + _ABS_ITEM_LISTING_TTL_SECONDS
        self._item_ids_cache = (cache_key, expires_at, item_ids)
        self._library_catalog_cache = (cache_key, expires_at, items)
        return item_ids

    def get_in_progress(self, min_progress=0.01):
        """Fetch in-progress items, optimized to avoid redundant detail fetches if possible."""
        self._update_session_headers()
        url = f"{self.base_url}/api/me/progress"
        try:
            r = self.session.get(url, timeout=self.timeout)
            if r.status_code != 200: return []
            data = r.json()
            items = data if isinstance(data, list) else data.get('libraryItemsInProgress', [])
            active_items = []
            for item in items:
                # Filter for audiobooks only
                if item.get('mediaType') and item.get('mediaType') != 'audiobook': continue

                duration = item.get('duration', 0)
                current_time = item.get('currentTime', 0)
                if duration == 0 or item.get('isFinished'): continue

                pct = current_time / duration
                if pct >= min_progress:
                    lib_item_id = item.get('libraryItemId') or item.get('itemId')
                    if not lib_item_id: continue

                    # Return basic info without recursive detail fetch if possible
                    # but if we need title/author we might still need it unless we have it in the list
                    title = item.get('metadata', {}).get('title') or "Unknown"
                    author = item.get('metadata', {}).get('authorName')

                    active_items.append({
                        "id": lib_item_id,
                        "title": title,
                        "author": author,
                        "progress": pct,
                        "duration": duration,
                        "source": "ABS",
                        "currentTime": current_time
                    })
            return active_items
        except Exception as e:
            logger.error(f"❌ Error fetching ABS in-progress: {e}", exc_info=True)
            return []

    def create_session(self, abs_id, device_id: str = "bookbridge-bot"):
        """Create a new ABS session for the given abs_id (item id). Returns session_id or None."""
        self._update_session_headers()
        play_url = f"{self.base_url}/api/items/{abs_id}/play"
        play_payload = {
            "deviceInfo": {
                "id": device_id,
                "deviceId": device_id,
                "clientName": "BookBridge",
                "clientVersion": "1.0",
                "manufacturer": "BookBridge",
                "model": "BookBridge",
                "sdkVersion": "1.0"
            },
            "mediaPlayer": "BookBridge",
            "supportedMimeTypes": ["audio/mpeg", "audio/mp4"],
            "forceDirectPlay": True,
            "forceTranscode": False
        }
        try:
            r = self.session.post(play_url, json=play_payload, timeout=self.timeout)
            if r.status_code == 200:
                id = r.json().get('id')
                logger.debug(f"Created new ABS session for item {abs_id}, id: {id}")
                return id
            else:
                logger.error(f"❌ Failed to create ABS session: {r.status_code} - {r.text}")
        except Exception as e:
            logger.error(f"❌ Exception creating ABS session: {e}", exc_info=True)
        return None

    def close_session(self, session_id):
        self._update_session_headers()
        try:
            close_url = f"{self.base_url}/api/session/{session_id}/close"
            self.session.post(close_url, timeout=5)
        except Exception as e:
            logger.warning(f"⚠️ Failed to close session for ABS: {e}", exc_info=True)

    def _resolve_collection_library_id(self, item_id) -> Optional[str]:
        """The id of the library hosting ``item_id``, for creating a collection in it.

        An ABS collection belongs to one library and only accepts books from that
        library, so picking the first library on the server is a coin flip on a
        multi-library install. Fall back to the only library when there is exactly
        one, where there is nothing to get wrong.
        """
        details = self.get_item_details(item_id)
        library_id = (details or {}).get('libraryId')
        if library_id:
            return library_id

        r_lib = self.session.get(f"{self.base_url}/api/libraries", timeout=self.timeout)
        if r_lib.status_code != 200:
            logger.warning("⚠️ ABS: Failed to list libraries (status %s)", r_lib.status_code)
            return None
        libraries = r_lib.json().get('libraries', [])
        if len(libraries) == 1:
            return libraries[0].get('id')
        logger.warning(
            "⚠️ ABS: Could not resolve the library hosting item '%s' (%s libraries on the server)",
            item_id, len(libraries)
        )
        return None

    def add_to_collection(self, item_id, collection_name=None):
        """Add an audiobook to a collection, creating the collection if it doesn't exist."""
        if collection_name is None:
            collection_name = os.environ.get("ABS_COLLECTION_NAME", "abs-kosync")
        if not isinstance(collection_name, str) or not collection_name.strip():
            return False
        if not self.is_configured() or is_synthetic_book_key(item_id):
            return False

        self._update_session_headers()
        try:
            collections_url = f"{self.base_url}/api/collections"
            r = self.session.get(collections_url, timeout=self.timeout)
            if r.status_code != 200:
                logger.warning(
                    "Failed to add item to ABS collection '%s': listing collections returned %s",
                    collection_name, r.status_code
                )
                return False

            collections = r.json().get('collections', [])
            # An ABS collection belongs to one library and rejects books from any other,
            # so a same-name collection in another library is never the target.
            library_id = self._resolve_collection_library_id(item_id)
            if not library_id:
                logger.warning(
                    "Failed to add item to ABS collection '%s': no library resolved for the item",
                    collection_name
                )
                return False
            target_collection = next(
                (c for c in collections
                 if c.get('name') == collection_name and c.get('libraryId') == library_id),
                None,
            )

            if not target_collection:
                r_create = self.session.post(collections_url,
                                             json={"libraryId": library_id, "name": collection_name,
                                                   "books": [item_id]},
                                             timeout=self.timeout)
                if r_create.status_code in [200, 201]:
                    logger.info("Added item to newly created ABS Collection: %s", collection_name)
                    return True

                # Say what ABS actually answered: this used to fall through to the
                # generic 'collection id unavailable' warning below, which named a
                # cause that was never the real one (#2808).
                logger.warning(
                    "Failed to add item to ABS collection '%s': create returned %s - %s",
                    collection_name, r_create.status_code, sanitize_log_data(r_create.text)
                )
                return False

            collection_id = target_collection.get('id') if isinstance(target_collection, dict) else None
            if not collection_id:
                logger.warning("Failed to add item to ABS collection '%s': collection id unavailable", collection_name)
                return False

            add_url = f"{self.base_url}/api/collections/{collection_id}/book"
            r_add = self.session.post(add_url, json={"id": item_id}, timeout=self.timeout)
            if r_add.status_code in [200, 201, 204]:
                try:
                    details = self.get_item_details(item_id)
                    title = details.get('media', {}).get('metadata', {}).get('title') if details else None
                except Exception:
                    title = None
                logger.info(f"🏷️ Added '{sanitize_log_data(title or str(item_id))}' to ABS Collection: {collection_name}")
                return True
            if r_add.status_code == 400 and (r_add.text or "").strip() == "Book already in collection":
                return True
            logger.warning(
                "Failed to add item to ABS collection '%s': add returned %s - %s",
                collection_name, r_add.status_code, sanitize_log_data(r_add.text)
            )
            return False
        except Exception as e:
            logger.error(f"❌ Error adding item to ABS collection: {e}", exc_info=True)
            return False

    def add_missing_to_collection(self, item_ids: list[str], collection_name: str) -> tuple[int, list[str]]:
        """Add the items that are not yet in ``collection_name``.

        An ABS collection belongs to one library, so the collection is matched or
        created in each item's own library. Returns the number of items added and
        one line per item that could not be. Raises when the listing fails or ABS
        stops answering, so nothing is added blind and a stalled server costs a
        single timeout.
        """
        if not isinstance(collection_name, str) or not collection_name.strip():
            return 0, []
        if not self.is_configured():
            return 0, []
        self._update_session_headers()
        collections_url = f"{self.base_url}/api/collections"
        r = self.session.get(collections_url, timeout=self.timeout)
        r.raise_for_status()
        collection_ids = {}
        present = set()
        for collection in r.json().get('collections', []):
            if collection.get('name') == collection_name:
                collection_ids.setdefault(collection.get('libraryId'), collection.get('id'))
                present.update(book.get('id') for book in collection.get('books') or [])

        refused = []
        missing = {}
        for item_id in item_ids:
            if item_id in present:
                continue
            r_item = self.session.get(f"{self.base_url}/api/items/{item_id}", timeout=self.timeout)
            library_id = r_item.json().get('libraryId') if r_item.status_code == 200 else None
            if library_id:
                missing.setdefault(library_id, []).append(item_id)
            else:
                refused.append(f"{item_id}: no library (item lookup returned {r_item.status_code})")

        added = 0
        for library_id, library_items in missing.items():
            if library_id not in collection_ids:
                r_create = self.session.post(collections_url,
                                             json={"libraryId": library_id, "name": collection_name,
                                                   "books": library_items},
                                             timeout=self.timeout)
                if r_create.status_code in [200, 201]:
                    added += len(library_items)
                else:
                    refused.extend(
                        f"{item_id}: create returned {r_create.status_code} - {sanitize_log_data(r_create.text)}"
                        for item_id in library_items
                    )
                continue
            add_url = f"{collections_url}/{collection_ids[library_id]}/book"
            for item_id in library_items:
                r_add = self.session.post(add_url, json={"id": item_id}, timeout=self.timeout)
                if r_add.status_code in [200, 201, 204]:
                    added += 1
                elif r_add.status_code == 400 and (r_add.text or "").strip() == "Book already in collection":
                    continue
                else:
                    refused.append(
                        f"{item_id}: add returned {r_add.status_code} - {sanitize_log_data(r_add.text)}"
                    )
        return added, refused

    def remove_from_collection(self, item_id, collection_name="abs-kosync"):
        """Remove an audiobook from a collection."""
        if not self.is_configured() or is_synthetic_book_key(item_id):
            return False
        self._update_session_headers()
        try:
            # Get collection by name
            collections_url = f"{self.base_url}/api/collections"
            r = self.session.get(collections_url, timeout=self.timeout)
            if r.status_code != 200:
                logger.warning(f"⚠️ Failed to fetch collections to remove item '{item_id}'")
                return False

            collections = r.json().get('collections', [])
            named = [c for c in collections if c.get('name') == collection_name]
            # Same-name collections can exist in several libraries; take the one holding the item.
            target_collection = next(
                (c for c in named if any(b.get('id') == item_id for b in c.get('books') or [])),
                named[0] if named else None,
            )

            if not target_collection:
                # Only reached from delete/unlink cleanup, where a missing collection
                # is a normal no-op (the collection was never created, or was removed
                # in ABS) — not a problem worth a warning.
                logger.debug(f"⚠️ Collection '{collection_name}' not found, cannot remove item '{item_id}'")
                return False

            # Remove from collection
            remove_url = f"{self.base_url}/api/collections/{target_collection['id']}/book/{item_id}"
            r_remove = self.session.delete(remove_url, timeout=self.timeout)
            
            if r_remove.status_code in [200, 201, 204, 404]:
                logger.info(f"🗑️ Removed item '{item_id}' from ABS Collection: '{collection_name}'")
                return True
            else:
                logger.warning(f"⚠️ Failed to remove item '{item_id}' from collection '{collection_name}': {r_remove.status_code} - {r_remove.text}")
                return False

        except Exception as e:
            logger.error(f"❌ Error removing item from ABS collection: {e}", exc_info=True)
            return False

class KoSyncClient:
    def __init__(self, credentials: dict = None):
        # Configuration is dynamic via properties; `credentials` (multi-user)
        # overrides per-user keys, else falls back to os.environ.
        self._creds = credentials
        self.session = requests.Session()

    def _cfg(self, key, default=None):
        return resolve_setting(self._creds, key, default)

    @property
    def base_url(self):
        url = (self._cfg("KOSYNC_SERVER", "") or "").strip().rstrip('/')
        if not url:
            port = str(self._cfg("KOSYNC_PORT", "") or "").strip() or "5757"
            return f"http://127.0.0.1:{port}"

        # Ensure scheme is present (case-insensitive check)
        if url and not url.lower().startswith(('http://', 'https://')):
            logger.warning(f"⚠️ KOSYNC_SERVER missing scheme, auto-correcting: {url}")
            url = f"http://{url}"

        return url

    @property
    def user(self):
        return self._cfg("KOSYNC_USER")

    @property
    def auth_token(self):
        key = self._cfg("KOSYNC_KEY", "")
        if not key:
            return ""
        return hash_kosync_key(key)

    def _request_kwargs(self) -> dict:
        return kosync_request_kwargs(
            self.user,
            self._cfg("KOSYNC_KEY", ""),
            self._cfg("KOSYNC_AUTH_METHOD", "kosync"),
        )

    def is_configured(self):
        enabled_val = str(self._cfg("KOSYNC_ENABLED", "")).lower()
        if enabled_val == 'false':
            return False
        return bool(self.base_url and self.user)

    def _is_local_server(self):
        return '127.0.0.1' in self.base_url or 'localhost' in self.base_url

    def check_connection(self):
        if not self.is_configured():
            logger.warning("⚠️ KoSync not configured (skipping)")
            return False
            
        is_local = self._is_local_server()
        url = f"{self.base_url}/healthcheck"
        request_kwargs = self._request_kwargs()
        try:
            r = self.session.get(url, timeout=5, **request_kwargs)
            if r.status_code == 200:
                # First-run visible INFO, otherwise DEBUG
                first_run_marker = '/data/.first_run_done'
                try:
                    first_run = not os.path.exists(first_run_marker)
                except Exception:
                    first_run = False

                if first_run:
                    logger.info(f"✅ Connected to KoSync Server at {self.base_url}")
                    try:
                        open(first_run_marker, 'w').close()
                    except Exception:
                        pass
                return True
            # Fallback check
            url_sync = f"{self.base_url}/syncs/progress/test-connection"
            r = self.session.get(url_sync, timeout=5, **request_kwargs)
            if r.status_code == 200:
                return True
            logger.error(f"❌ KoSync connection failed (Response: {r.status_code})")
            return False
        except Exception as e:
            if is_local:
                # Expected race condition during startup
                logger.debug(f"ℹ️  KoSync (Internal): Server check skipped during startup (will be ready shortly)")
                return True
            logger.error(f"❌ KoSync Error: {e}", exc_info=True)
            return False

    def get_progress(self, doc_id):
        """
        Returns a tuple of (percentage, xpath_string).
        This prevents the 'cannot unpack non-iterable float' crash.
        """
        pct, xpath, _metadata = self.get_progress_with_metadata(doc_id)
        return pct, xpath

    def get_progress_with_metadata(self, doc_id):
        """Return percentage, progress locator, and bridge-specific response metadata."""
        url = f"{self.base_url}/syncs/progress/{doc_id}"
        try:
            r = self.session.get(url, **self._request_kwargs())
            if r.status_code == 200:
                data = r.json()
                if not isinstance(data, dict):
                    # Some third-party sync servers answer 200 with a JSON list for an unknown document.
                    return None, None, {"_http_status": 200}
                raw_pct = data.get('percentage')
                if raw_pct is None:
                    # The original sync server answers 200 + {} for an unknown document.
                    return None, None, {**data, "_http_status": 200}
                pct = float(raw_pct)
                # Grab the raw progress string (XPath)
                xpath = data.get('progress')
                return pct, xpath, data
            # The status lets callers tell "no position stored" (404) from an outage.
            return None, None, {"_http_status": r.status_code}
        except requests.exceptions.ConnectionError as e:
            if self._is_local_server():
                logger.debug(
                    "KoSync (Internal): Progress read skipped while server starts: %s",
                    e,
                )
                return None, None, {}
            logger.error(f"❌ Error fetching KoSync progress for doc '{doc_id}': {e}", exc_info=True)
        except Exception as e:
            logger.error(f"❌ Error fetching KoSync progress for doc '{doc_id}': {e}", exc_info=True)
        return None, None, {}

    def update_progress(self, doc_id, percentage, xpath=None, fill_if_absent=False, read_started_at: float | None = None,
                        keep_newer_report: bool = False):
        if not self.is_configured(): return False

        request_kwargs = self._request_kwargs()
        request_kwargs["headers"] = {
            **request_kwargs["headers"],
            "content-type": "application/json",
        }
        url = f"{self.base_url}/syncs/progress"

        # Match KOReader's payload shape for external KoSync servers.
        progress_val = str(xpath) if xpath else ""

        payload = {
            "document": doc_id,
            "percentage": percentage,
            "progress": progress_val,
            "device": "abs-sync-bot",
            "device_id": "abs-sync-bot",
        }
        sent_snapshot = False
        if self._is_local_server():
            payload["timestamp"] = int(time.time())
            payload["force"] = True
            if fill_if_absent:
                payload["fill_if_absent"] = True
        if read_started_at is not None and is_builtin_kosync_url(self.base_url):
            payload["_bridge_observed_at"] = read_started_at
            if keep_newer_report:
                payload["_bridge_keep_newer"] = True
            sent_snapshot = True
        try:
            r = self.session.put(url, json=payload, timeout=10, **request_kwargs)
            if r.status_code in (200, 202, 201, 204):
                logger.debug(f"   📡 KoSync Updated: {percentage:.1%} with progress '{progress_val}' for doc {doc_id}")
                return True
            elif r.status_code == 409 and sent_snapshot and (
                (r.json() or {}).get("message") == "Newer device progress was received"
            ):
                logger.info("KoSync write skipped for doc %s; newer device progress was received during the sync", doc_id)
                return None
            elif fill_if_absent and r.status_code == 409:
                logger.info(f"KoSync already holds a position for doc {doc_id}; starting-position fill not applied")
                return False
            else:
                logger.error(f"❌ Failed to update KoSync: {r.status_code} - {r.text}")
                return False
        except Exception as e:
            logger.error(f"❌ Failed to update KoSync: {e}", exc_info=True)
            return False
