"""
Ebook Utilities for abs-kosync-bridge

"""
from typing import Iterable, List, Optional

import ebooklib
from ebooklib import epub
from bs4 import BeautifulSoup, CData, NavigableString, Tag
from lxml import etree, html
from urllib.parse import unquote, urlsplit
import hashlib
import json
import logging
import os
import re
import glob
import posixpath
import threading
import urllib.parse
from contextlib import contextmanager

from src.utils.config_loader import env_truthy
import rapidfuzz
import zipfile
import shutil
import tempfile
from pathlib import Path
from collections import OrderedDict
from src.sync_clients.sync_client_interface import LocatorResult
from src.utils.cache_paths import safe_cache_path, is_plain_basename, contained_library_file
from src.utils.ebook_dom_map import (
    INLINE_TEXT_JOINER,
    content_string_nodes,
    joined_text,
    runs_from_nodes,
    strip_inline_joiner,
    strip_inline_joiner_with_map,
)
from src.utils.logging_utils import get_persistent_condition_logger

logger = logging.getLogger(__name__)
# bs4 warns once per spine item whose bytes need U+FFFD replacements; the text is still
# extracted, so a dirty EPUB otherwise floods diagnostics with WARNINGs (finding 10446).
logging.getLogger("bs4.dammit").setLevel(logging.ERROR)

# Import epubcfi library for accurate CFI parsing
import epubcfi

# Comic archives: '.cbz' only, matching is_cbz_filename() in fixed_page_progress.
# The other CBX containers (.cbr/.cbt/.cb7) are invisible outside the Grimmory
# client, and the zipfile-based page counter cannot open RAR/7z/tar archives,
# so a linked .cbr would be sent to the EPUB parser and fail to sync.
COMIC_EBOOK_EXTENSIONS = frozenset({'.cbz'})
LINKABLE_EBOOK_EXTENSIONS = frozenset({'.epub', *COMIC_EBOOK_EXTENSIONS})
_NON_EPUB_COVER_SUFFIXES = frozenset({'.pdf', *COMIC_EBOOK_EXTENSIONS})


class _TolerantEpubReader(epub.EpubReader):
    """EpubReader that survives EPUB3 nav documents lacking a toc nav or its list."""

    def _parse_nav(self, *args, **kwargs):
        try:
            return super()._parse_nav(*args, **kwargs)
        except (IndexError, AttributeError):
            # nav doc without a toc/page-list nav (IndexError) or without its <ol> (AttributeError);
            # the TOC is not needed by our readers
            return None


def _read_epub(path: str) -> epub.EpubBook:
    """``epub.read_epub``, retried with the tolerant reader on a nav doc without a toc nav or list."""
    try:
        return epub.read_epub(path)
    except (IndexError, AttributeError):
        reader = _TolerantEpubReader(path, None)
        book = reader.load()
        reader.process()
        return book


def is_linkable_ebook_filename(name: str | None) -> bool:
    """True for filenames BookBridge can link (EPUB plus CBZ comics)."""
    return str(name or '').strip().lower().endswith(tuple(LINKABLE_EBOOK_EXTENSIONS))


def is_comic_ebook_filename(name: str | None) -> bool:
    """True for comic archive filenames (currently CBZ only)."""
    return str(name or '').strip().lower().endswith(tuple(COMIC_EBOOK_EXTENSIONS))


def normalize_href(href: str | None) -> str:
    """Percent-decode a locator/spine href so the two can be compared.

    Readium-based readers (AudioBooth among them) store the chapter href
    URL-encoded (``Some%20Chapter_split_016.htm``) while the EPUB's spine lists the
    raw name (``Some Chapter_split_016.htm``). Compared as-is the two never match,
    and the position drops to the whole-book percentage.
    """
    return urllib.parse.unquote(str(href or '')).strip()


def find_spine_item(spine_map: list[dict], href: str | None) -> Optional[dict]:
    """Return the spine item a locator href points at, or None.

    Spine hrefs are already-decoded paths, so an exact match compares them as they
    are: decoding them again turns a file named ``a%20b.xhtml`` into ``a b.xhtml``.
    The partial match covers hrefs that lack the OPF folder or spell the name
    differently.
    """
    decoded = normalize_href(href)
    if not decoded:
        return None
    items = [item for item in spine_map if normalize_href(item.get('href'))]
    for exact in (decoded, str(href).strip()):
        for item in items:
            if item['href'] == exact:
                return item
    decoded = decoded.lower()
    for item in items:
        item_href = normalize_href(item['href']).lower()
        if decoded in item_href or item_href in decoded:
            return item
    return None


def is_in_hidden_folder(path, root) -> bool:
    """True when ``path`` sits in a hidden folder under ``root``.

    Hidden folders in a library hold copies nobody means to match: Calibre's
    ``.caltrash``, desktop trash, sync and snapshot folders. Only folders below
    ``root`` count, so a library mounted under a hidden path still scans.
    """
    try:
        folders = Path(path).relative_to(root).parts[:-1]
    except ValueError:
        return False
    return any(folder.startswith('.') for folder in folders)


# Names the bridge writes into the epub cache when it acquires an ebook for an
# ABS item: ``<item_id>_direct.<ext>``, ``<item_id>_cwa.<ext>`` and
# ``<item_id>_abs_search.<ext>`` (see LibraryService.acquire_ebook).
_GENERATED_CACHE_FILENAME_RE = re.compile(r"^.+_(?:direct|cwa|abs_search)\.[A-Za-z0-9]+$")


def is_regular_file(path: Path) -> bool:
    """Whether path is a regular file (False on stat errors): unpacked EPUB folders are named *.epub too."""
    try:
        return path.is_file()
    except OSError:
        return False


def is_managed_cache_filename(filename: str) -> bool:
    """True when ``filename`` is one the bridge generates into the epub cache.

    Covers provider downloads (``bookfusion_*``, ``storyteller_*``, CWA's
    ``cwa_*``) and the ABS-item acquisition names. Such a file lives in the cache, not the library,
    so ``EbookParser.resolve_book_path`` checks the cache before walking the
    library for it.
    """
    name = str(filename or "")
    return (
        name.startswith("bookfusion_")
        or name.startswith("storyteller_")
        or name.startswith("cwa_")
        or bool(_GENERATED_CACHE_FILENAME_RE.match(name))
    )


class LRUCache:
    def __init__(self, capacity: int = 3):
        self.cache = OrderedDict()
        self.capacity = capacity
        self._lock = threading.Lock()

    def get(self, key):
        with self._lock:
            if key not in self.cache:
                return None
            self.cache.move_to_end(key)
            return self.cache[key]

    def put(self, key, value):
        with self._lock:
            if key in self.cache:
                self.cache.move_to_end(key)
            self.cache[key] = value
            while len(self.cache) > self.capacity:
                self.cache.popitem(last=False)

    def delete(self, key):
        with self._lock:
            self.cache.pop(key, None)

    def clear(self):
        with self._lock:
            self.cache.clear()


class EbookParser:
    CRENGINE_FRAGILE_INLINE_TAGS = {
        "span", "em", "strong", "b", "i", "u", "a", "font", "small", "big", "sub", "sup",
        "ruby", "rb", "rt", "rp", "rtc",
    }
    CRENGINE_STRUCTURAL_TAGS = {
        "p", "div", "section", "article", "blockquote",
        "h1", "h2", "h3", "h4", "h5", "h6",
        "li", "header", "footer", "aside",
        "td", "th", "dt", "dd", "figcaption", "pre"
    }
    # BeautifulSoup inserts a separator between every text node. That is correct
    # for block boundaries but corrupts inline markup such as ``<b>T</b>he``.
    # ``src.utils.ebook_dom_map.joined_text`` keeps one character at inline
    # joins so existing EPUB coordinate offsets stay stable, using a
    # non-whitespace marker (see ``INLINE_TEXT_JOINER``'s own docstring) that
    # this class's own return paths and ``map_quality``'s tokenizer strip
    # before matching words. Class attribute kept as an alias of the
    # module-level constant re-exported from ``ebook_dom_map`` (its one true
    # definition) so existing ``EbookParser.INLINE_TEXT_JOINER`` callers and
    # tests keep working.
    INLINE_TEXT_JOINER = INLINE_TEXT_JOINER

    def __init__(self, books_dir, epub_cache_dir=None, ollama_client=None, calibre_file_ids=None):
        self.books_dir = Path(books_dir)
        self.epub_cache_dir = Path(epub_cache_dir) if epub_cache_dir else Path("/data/epub_cache")
        self.ollama_client = ollama_client
        # Records which Calibre book each library file name was found as
        # (DatabaseService), so the parser can follow a name that Calibre has
        # since renamed.
        self.calibre_file_ids = calibre_file_ids
        # Additional library folders to search for ebook files (multi-library
        # setups where a user's library is not under BOOKS_DIR). Comma- or
        # newline-separated container paths from EXTRA_EBOOK_DIRS.
        self.extra_book_dirs = self._parse_extra_book_dirs(os.getenv("EXTRA_EBOOK_DIRS", ""))

        cache_size = int(os.getenv("EBOOK_CACHE_SIZE", 3))
        self.cache = LRUCache(capacity=cache_size)
        self._text_lengths: dict[str, int] = {}
        self._media_overlay_ids_cache = LRUCache(capacity=cache_size)
        self.fuzzy_threshold = int(os.getenv("FUZZY_MATCH_THRESHOLD", 80))
        self.hash_method = os.getenv("KOSYNC_HASH_METHOD", "content").lower()
        self.useXpathSegmentFallback = env_truthy("XPATH_FALLBACK_TO_PREVIOUS_SEGMENT", "false")
        self.locator_roundtrip_tolerance = int(os.getenv("LOCATOR_ROUNDTRIP_TOLERANCE_CHARS", 2))

        # Path-resolution cache: filename -> resolved Path. Avoids repeated 6-7s
        # recursive rglob scans for frequently-looked-up files. Entries are
        # validated on access (path must still exist). Cleared on invalidate call.
        # Catalogue-wide passes visit every book in the same order, so a bound below
        # the library size evicts each entry before reuse and every lookup rescans.
        self._path_cache: OrderedDict[str, Path] = OrderedDict()
        self._path_cache_max = max(0, int(os.getenv("EBOOK_PATH_CACHE_SIZE", "5000")))
        self._path_cache_lock = threading.Lock()
        # Positive CBZ counts are cached only within one sync cycle. Failures are
        # deliberately not cached so a transient NAS/ZIP error can recover.
        self._fixed_page_count_cache: dict[str, int] = {}
        self._fixed_page_count_cache_lock = threading.Lock()

        logger.info(
            f"✅ EbookParser initialized (cache={cache_size}, hash={self.hash_method}, "
            f"xpath_fallback={self.useXpathSegmentFallback}, extra_dirs={len(self.extra_book_dirs)}, "
            f"path_cache={self._path_cache_max})"
        )

    @staticmethod
    def _file_cache_key(filepath) -> str:
        """Cache key for a parsed file: path plus its mtime and size.

        Keying on the path alone means replacing a file in place — which is what
        editing metadata in Calibre/CWA does — keeps serving the old text and spine
        until the entry is evicted or the process restarts. Falls back to the bare
        path when the file cannot be stat'ed, preserving the previous behavior.
        """
        path_str = str(filepath)
        try:
            stat = Path(filepath).stat()
        except OSError:
            return path_str
        return f"{path_str}|{stat.st_mtime_ns}|{stat.st_size}"

    @staticmethod
    def _parse_extra_book_dirs(raw: str) -> list:
        """Parse EXTRA_EBOOK_DIRS into a list of Paths (comma/newline separated)."""
        if not raw:
            return []
        parts = re.split(r"[,\n]", raw)
        return [Path(p.strip()) for p in parts if p.strip()]

    def search_dirs(self) -> list:
        """All directories to search for ebook files: BOOKS_DIR + extra libraries."""
        return [self.books_dir, *self.extra_book_dirs]

    def cached_book_path(self, filename):
        """Resolve a known local file without scanning a mounted library."""
        if not is_plain_basename(filename):
            return None
        with self._path_cache_lock:
            cached = self._path_cache.get(filename)
        if cached is not None and cached.is_file():
            return cached
        candidate = safe_cache_path(self.epub_cache_dir, filename)
        return candidate if candidate and candidate.is_file() else None

    def resolve_book_path(self, filename):
        # 0. A name carrying a folder ("Author/Book.epub") is looked up only at that
        #    exact path inside a library root: the glob scans below would follow its
        #    "..", and a same-named file elsewhere is a different book.
        if not is_plain_basename(filename):
            path = contained_library_file(self.search_dirs(), filename)
            if path:
                with self._path_cache_lock:
                    known = self._path_cache.get(filename) == path
                self._remember_resolved_path(filename, path)
                if not known:  # this step runs on every lookup; record the Calibre id once
                    self._note_calibre_book(filename, path)
                get_persistent_condition_logger().resolve(
                    logger, f"non-basename-path:{filename}", "Book path found again: %s", filename,
                )
                return path
            # A rename already followed is cached; don't reopen metadata.db on every lookup.
            with self._path_cache_lock:
                followed = self._path_cache.get(filename)
            try:
                if followed is not None and followed.is_file():
                    return followed
            except OSError as e:
                logger.debug("Could not check cached ebook path '%s': %s", followed, e)
            # Only the Calibre id recorded for this exact name, never a same-named file.
            renamed = self._follow_calibre_rename(filename)
            if renamed is not None:
                get_persistent_condition_logger().resolve(
                    logger, f"non-basename-path:{filename}", "Book path found again: %s", filename,
                )
                return renamed
            get_persistent_condition_logger().warn(
                logger, f"non-basename-path:{filename}",
                "Refused book path lookup for a non-basename filename: %s", filename,
            )
            raise FileNotFoundError(f"Could not locate {filename}")

        # 1. Path-resolution cache: avoid repeated recursive scans for the same file.
        with self._path_cache_lock:
            cached = self._path_cache.get(filename)
            if cached is not None:
                try:
                    if cached.exists():
                        self._path_cache.move_to_end(filename)
                        return cached
                except OSError as e:
                    logger.debug("Could not check cached ebook path '%s': %s", cached, e)
                # Stale entry (file moved/deleted) — drop and re-resolve.
                self._path_cache.pop(filename, None)

        # 2. Managed cache files bypass recursive library scans. These are
        #    provider-downloaded EPUBs (BookFusion, Storyteller) and the ebooks
        #    acquired for ABS items (<item_id>_direct/_cwa/_abs_search), all of
        #    which live in the cache directory, not in the library. A miss on
        #    the library costs two full walks — over a minute on a network
        #    share, past the device-sync download stall timeout (#454).
        if is_managed_cache_filename(filename):
            try:
                if self.epub_cache_dir.exists():
                    cached_path = safe_cache_path(self.epub_cache_dir, filename)
                    if cached_path and cached_path.exists():
                        self._remember_resolved_path(filename, cached_path)
                        return cached_path
            except OSError as e:
                logger.debug("Could not check managed ebook cache path for '%s': %s", filename, e)

        # 3. Recursive library scans (existing precedence: glob before rglob).
        safe_name = glob.escape(filename)
        for d in self.search_dirs():
            try:
                if d.exists():
                    result = next(p for p in d.glob(f"**/{safe_name}") if is_regular_file(p))
                    self._remember_resolved_path(filename, result)
                    self._note_calibre_book(filename, result)
                    return result
            except StopIteration:
                continue
            except OSError as e:
                logger.debug("Could not glob ebook directory '%s' for '%s': %s", d, filename, e)
                continue

        for d in self.search_dirs():
            try:
                if not d.exists():
                    continue
                for f in d.rglob("*"):
                    if f.name == filename and is_regular_file(f):
                        self._remember_resolved_path(filename, f)
                        self._note_calibre_book(filename, f)
                        return f
            except OSError as e:
                logger.debug("Could not scan ebook directory '%s' for '%s': %s", d, filename, e)
                continue

        # 4. Fall back to cache directory for ordinary filenames too.
        try:
            if self.epub_cache_dir.exists():
                cached_path = safe_cache_path(self.epub_cache_dir, filename)
                if cached_path and cached_path.exists():
                    self._remember_resolved_path(filename, cached_path)
                    return cached_path
        except OSError as e:
            logger.debug("Could not check ebook cache path for '%s': %s", filename, e)

        # 5. Calibre renames a book's file when its title or author changes.
        renamed = self._follow_calibre_rename(filename)
        if renamed is not None:
            return renamed

        raise FileNotFoundError(f"Could not locate {filename}")

    def _note_calibre_book(self, filename: str, path: Path) -> None:
        """Record which Calibre book a library file name was found as."""
        if self.calibre_file_ids is None:
            return
        from src.services.cwa_checksum_resolver import find_calibre_book_id_for_path

        try:
            calibre_book_id = find_calibre_book_id_for_path(path, self.search_dirs())
            if calibre_book_id:
                self.calibre_file_ids.remember_calibre_book_id(filename, calibre_book_id)
        except Exception as e:
            logger.debug("Could not record the Calibre book for '%s': %s", filename, e)

    def _follow_calibre_rename(self, filename: str) -> Optional[Path]:
        """Return the current file of the Calibre book a missing name was found as."""
        if self.calibre_file_ids is None:
            return None
        from src.services.cwa_checksum_resolver import find_calibre_epub_path

        try:
            calibre_book_id = self.calibre_file_ids.get_calibre_book_id(filename)
            path = find_calibre_epub_path(calibre_book_id, self.search_dirs()) if calibre_book_id else None
        except Exception as e:
            logger.debug("Could not follow '%s' through Calibre: %s", filename, e)
            return None
        if path is None:
            return None
        logger.info(f"📚 '{filename}' was renamed in Calibre (book {calibre_book_id}); using '{path}'")
        self._remember_resolved_path(filename, path)
        return path

    def _remember_resolved_path(self, filename: str, path: Path) -> None:
        """Store a resolved path and evict least-recently-used entries."""
        if self._path_cache_max <= 0:
            return
        with self._path_cache_lock:
            self._path_cache.pop(filename, None)
            self._path_cache[filename] = path
            while len(self._path_cache) > self._path_cache_max:
                self._path_cache.popitem(last=False)

    def invalidate_path_cache(self, filename: str | None = None) -> None:
        """Drop path-resolution cache entries. Used when files are known to have
        been added, removed, or renamed so stale entries are not reused."""
        with self._path_cache_lock:
            if filename:
                self._path_cache.pop(filename, None)
            else:
                self._path_cache.clear()

    def get_book_identifiers(self, filepath) -> set:
        """Return the set of normalized DC identifiers embedded in an EPUB.

        Used to link a hash-discovered library file to an existing mapping when
        filenames differ (e.g. a raw Calibre file vs the re-stamped CWA copy that
        share the same Calibre/ISBN identifier). Never raises.
        """
        path = Path(filepath)
        if not path.is_absolute():
            try:
                path = self.resolve_book_path(str(path))
            except FileNotFoundError:
                return set()
        try:
            book = _read_epub(str(path))
        except Exception as e:
            logger.debug(f"Could not read identifiers for '{path}': {e}")
            return set()
        ids = set()
        for value, _attrs in book.get_metadata("DC", "identifier"):
            norm = self._normalize_identifier(value)
            if norm:
                ids.add(norm)
        return ids

    def _read_package_document(self, filepath, purpose: str):
        """Return an EPUB's parsed package document, or None if it can't be read.

        Reads only the container and the package document, not the whole book,
        because filename matching calls this for every library book.
        """
        import xml.etree.ElementTree as ElementTree

        path = Path(filepath)
        if not path.is_absolute():
            try:
                path = self.resolve_book_path(str(path))
            except FileNotFoundError:
                return None
        try:
            with zipfile.ZipFile(path) as archive:
                container = ElementTree.fromstring(archive.read("META-INF/container.xml"))
                rootfile = next(
                    (el for el in container.iter() if el.tag.rsplit("}", 1)[-1] == "rootfile"), None
                )
                if rootfile is None or not rootfile.get("full-path"):
                    return None
                return ElementTree.fromstring(archive.read(rootfile.get("full-path")))
        except Exception as e:
            logger.debug(f"Could not read {purpose} for '{path}': {e}")
            return None

    def get_book_title(self, filepath) -> str:
        """Return an EPUB's first non-empty dc:title, or "" if unreadable."""
        package = self._read_package_document(filepath, "title")
        if package is None:
            return ""
        for el in package.iter():
            if el.tag == "{http://purl.org/dc/elements/1.1/}title" and el.text and el.text.strip():
                return el.text.strip()
        return ""

    def get_book_authors(self, filepath) -> list[str]:
        """Return the authors among an EPUB's dc:creators in package order, or [] if unreadable.

        A creator whose role (EPUB 2 ``opf:role`` or an EPUB 3 ``refines`` meta) is
        not ``aut`` is skipped, unless no creator is an author.
        """
        package = self._read_package_document(filepath, "authors")
        if package is None:
            return []
        refined_roles = {
            el.get("refines")[1:]: (el.text or "").strip().lower()
            for el in package.iter()
            if el.tag.rsplit("}", 1)[-1] == "meta" and el.get("property") == "role"
            and (el.get("refines") or "").startswith("#")
        }
        creators = []
        for el in package.iter():
            if el.tag.rsplit("}", 1)[-1] != "creator" or not (el.text and el.text.strip()):
                continue
            role = refined_roles.get(el.get("id")) or el.get("{http://www.idpf.org/2007/opf}role") or ""
            creators.append((el.text.strip(), role.strip().lower()))
        authors = [name for name, role in creators if role in ("", "aut")]
        # An anthology may credit only its editor; that name beats no name for matching.
        return authors or [name for name, _role in creators]

    @staticmethod
    def _normalize_identifier(raw) -> str:
        """Normalize an EPUB identifier for cross-file comparison.

        Strips common scheme prefixes (urn:uuid:, urn:isbn:, calibre:, isbn:) and
        lowercases, so the same work matches across library copies.
        """
        if not raw:
            return ""
        val = str(raw).strip().lower()
        for prefix in ("urn:uuid:", "urn:isbn:", "uuid:", "isbn:", "calibre:"):
            if val.startswith(prefix):
                val = val[len(prefix):]
                break
        return val.strip()

    @staticmethod
    def _extract_epub_metadata(book) -> dict:
        """Pull {title, author, isbn, asin} out of an opened EPUB's Dublin Core fields."""
        result = {"title": "", "author": "", "isbn": "", "asin": ""}

        titles = book.get_metadata("DC", "title")
        if titles and titles[0][0]:
            result["title"] = titles[0][0].strip()

        creators = book.get_metadata("DC", "creator")
        if creators and creators[0][0]:
            result["author"] = creators[0][0].strip()

        for value, attrs in book.get_metadata("DC", "identifier"):
            raw = (value or "").strip()
            if not raw:
                continue
            scheme = ""
            for k, v in (attrs or {}).items():
                if str(k).endswith("scheme"):
                    scheme = (v or "").upper()
                    break
            low = raw.lower()
            if not result["isbn"] and (scheme == "ISBN" or low.startswith("urn:isbn:")):
                result["isbn"] = re.sub(r"^urn:isbn:", "", low).replace("-", "").strip()
            elif not result["asin"] and (scheme == "AMAZON" or low.startswith("urn:amazon:")):
                result["asin"] = re.sub(r"^urn:amazon:", "", raw, flags=re.IGNORECASE).strip()

        return result

    def get_book_metadata(self, filename: str) -> dict:
        """Extract {title, author, isbn, asin} from an ebook's embedded metadata.

        Resolves `filename` under books_dir and reads the EPUB's Dublin Core fields.
        Used to match ABS-less (ebook-only) books to trackers. Returns empty strings
        for anything missing and never raises.
        """
        result = {"title": "", "author": "", "isbn": "", "asin": ""}
        if not filename:
            return result
        try:
            path = self.resolve_book_path(filename)
        except FileNotFoundError:
            return result
        try:
            book = _read_epub(str(path))
        except Exception as e:
            logger.warning(f"⚠️ Could not read EPUB metadata for '{filename}': {e}", exc_info=True)
            return result

        return self._extract_epub_metadata(book)

    def get_book_metadata_from_bytes(self, filename: str, content: bytes) -> dict:
        """Extract {title, author, isbn, asin} from raw EPUB bytes.

        For library-hosted (BookOrbit/Grimmory) ebooks that aren't on the local
        filesystem: the caller downloads the bytes from the source and we read the
        embedded Dublin Core fields via a short-lived temp file (ebooklib needs a
        path). Returns empty strings for anything missing and never raises.
        """
        result = {"title": "", "author": "", "isbn": "", "asin": ""}
        if not content:
            return result
        tmp_path = None
        try:
            with tempfile.NamedTemporaryFile(suffix=".epub", delete=False) as tmp:
                tmp.write(content)
                tmp_path = tmp.name
            book = _read_epub(tmp_path)
        except Exception as e:
            logger.warning(f"⚠️ Could not read EPUB metadata from bytes for '{filename}': {e}", exc_info=True)
            return result
        finally:
            if tmp_path:
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass

        return self._extract_epub_metadata(book)

    def get_kosync_id(self, filepath):
        filepath = Path(filepath)
        if self.hash_method == "filename":
            return hashlib.md5(filepath.name.encode('utf-8'), usedforsecurity=False).hexdigest()
        return self.get_kosync_content_id(filepath)

    def get_kosync_content_id(self, filepath):
        """KOReader's partial MD5 of the file's bytes, whatever the hash method is.

        BridgeSync checks every download against this hash, so a device-sync
        manifest has to carry it in filename mode too.
        """
        filepath = Path(filepath)
        md5 = hashlib.md5(usedforsecurity=False)
        try:
            file_size = os.path.getsize(filepath)
            with open(filepath, 'rb') as f:
                for i in range(-1, 11):
                    offset = 0 if i == -1 else 1024 * (4 ** i)
                    if offset >= file_size:
                        break
                    f.seek(offset)
                    chunk = f.read(1024)
                    if not chunk:
                        break
                    md5.update(chunk)
            return md5.hexdigest()
        except Exception as e:
            logger.error(f"❌ Error computing hash for {filepath}: {e}", exc_info=True)
            return None

    def _compute_koreader_hash_from_bytes(self, content):
        md5 = hashlib.md5(usedforsecurity=False)
        try:
            file_size = len(content)
            for i in range(-1, 11):
                offset = 0 if i == -1 else 1024 * (4 ** i)
                if offset >= file_size: break

                chunk = content[offset:offset + 1024]
                if not chunk: break
                md5.update(chunk)
            return md5.hexdigest()
        except Exception as e:
            logger.error(f"❌ Error computing KOReader hash from bytes: {e}", exc_info=True)
            return None

    def get_kosync_id_from_bytes(self, filename, content):
        if self.hash_method == "filename":
            return hashlib.md5(filename.encode('utf-8'), usedforsecurity=False).hexdigest()
        return self._compute_koreader_hash_from_bytes(content)

    def extract_cover(self, filepath: str | Path, output_path: str | Path) -> bool:
        """Extract only EPUB cover metadata and image, never embedded audio."""
        # Mappings can also point at comics and PDFs, which are not broken EPUBs.
        if Path(filepath).suffix.lower() in _NON_EPUB_COVER_SUFFIXES:
            return False
        temporary_path = None
        try:
            filepath = Path(filepath)
            with zipfile.ZipFile(filepath) as archive:
                def read_entry(name, limit):
                    try:
                        info = archive.getinfo(name)
                    except KeyError:
                        raise zipfile.BadZipFile(f"no {name} entry") from None
                    if info.file_size > limit:
                        raise ValueError(f"Cover extraction entry exceeds {limit} bytes")
                    with archive.open(name) as entry:
                        data = entry.read(limit + 1)
                    if len(data) > limit:
                        raise ValueError("Cover extraction entry exceeds size limit")
                    return data

                def parse_metadata(name):
                    return etree.fromstring(
                        read_entry(name, 2 * 1024 * 1024),
                        parser=etree.XMLParser(resolve_entities=False, no_network=True),
                    )

                container = parse_metadata('META-INF/container.xml')
                roots = container.xpath('//*[local-name()="rootfile"]/@full-path')
                if not roots:
                    return False
                opf_path = roots[0]
                package = parse_metadata(opf_path)
                images = package.xpath(
                    '//*[local-name()="manifest"]/*[local-name()="item"]'
                    '[starts-with(@media-type, "image/")]'
                )
                cover_ids = package.xpath(
                    '//*[local-name()="metadata"]/*[local-name()="meta"]'
                    '[@name="cover"]/@content'
                )
                candidates = [item for item in images if 'cover-image' in item.get('properties', '').split()]
                candidates += [item for item in images if item.get('id') in cover_ids]
                candidates += [item for item in images if 'cover' in item.get('href', '').lower()]
                found = False
                for item in candidates:
                    href = urlsplit(item.get('href', ''))
                    if href.scheme or href.netloc:
                        continue
                    name = posixpath.normpath(posixpath.join(posixpath.dirname(opf_path), unquote(href.path)))
                    if name.startswith(('/', '../')) or name not in archive.namelist():
                        continue
                    data = read_entry(name, 32 * 1024 * 1024)
                    if not data:
                        continue
                    output_path = Path(output_path)
                    with tempfile.NamedTemporaryFile(dir=output_path.parent, delete=False) as output:
                        temporary_path = output.name
                        output.write(data)
                    os.replace(temporary_path, output_path)
                    temporary_path = None
                    logger.debug(f"Extracted cover for {filepath.name}")
                    found = True
                    break
                # Only after the image read: a corrupt cover entry fails there, not in the OPF.
                get_persistent_condition_logger().resolve(
                    logger, f"cover-not-epub:{filepath}", "✅ Cover extraction can read '%s' again", filepath,
                )
                return found
        except zipfile.BadZipFile as e:
            # A corrupt file or one missing its EPUB entries is a data problem, not a bridge fault.
            get_persistent_condition_logger().warn(
                logger, f"cover-not-epub:{filepath}",
                "⚠️ Error extracting cover from '%s': not a valid EPUB archive (%s: %s)",
                filepath, type(e).__name__, e, exc_info=True,
            )
            return False
        except Exception as e:
            logger.error(f"❌ Error extracting cover from '{filepath}': {e}", exc_info=True)
            return False
        finally:
            if temporary_path is not None:
                os.unlink(temporary_path)

    def _build_href_resolver(self, str_path):
        """Return a fn mapping an ebooklib OPF-relative href to its full archive
        path.

        ebooklib's `item.get_name()` is relative to the OPF file. When the OPF
        lives in a subdirectory (e.g. `OEBPS/package.opf`), the name omits that
        prefix (`xhtml/chapter3.xhtml`), but Readium/Storyteller key their
        reading-order and stored positions on the full archive path
        (`OEBPS/xhtml/chapter3.xhtml`). Pushing the bare name leaves the
        position unresolvable, so the reader opens at the cover. Resolve against
        the OPF directory (verified against the zip entries) so our hrefs match.
        """
        opf_dir = ""
        zip_names = set()
        try:
            with zipfile.ZipFile(str_path) as zf:
                zip_names = set(zf.namelist())
                container = zf.read("META-INF/container.xml").decode("utf-8", "replace")
                match = re.search(r'full-path="([^"]+)"', container)
                if match:
                    opf_dir = posixpath.dirname(match.group(1))
        except Exception as e:
            logger.debug(f"href resolver: could not read container for '{str_path}': {e}")

        def resolve(name):
            if not name:
                return name
            if name in zip_names:
                return name
            if opf_dir:
                candidate = posixpath.normpath(posixpath.join(opf_dir, name))
                if not zip_names or candidate in zip_names:
                    return candidate
            return name

        return resolve

    def _sanitize_epub(self, str_path):
        """Rewrite an EPUB with manifest items whose files are absent from the
        archive removed, so ebooklib can read a malformed book (e.g. an OPF that
        references a missing Adobe ``page-template.xpgt``). ``read_epub`` eagerly
        reads every manifest item and aborts the whole book on the first missing
        one. Returns a temp path to the repaired copy, or None when there is
        nothing to repair (so the caller re-raises the original error)."""
        from lxml import etree
        try:
            with zipfile.ZipFile(str_path) as zf:
                names = set(zf.namelist())
                container = zf.read("META-INF/container.xml").decode("utf-8", "replace")
                match = re.search(r'full-path="([^"]+)"', container)
                if not match or match.group(1) not in names:
                    return None
                opf_path = match.group(1)
                opf_dir = posixpath.dirname(opf_path)
                opf_bytes = zf.read(opf_path)

            root = etree.fromstring(opf_bytes)
            removed = 0
            for item in root.findall('.//{*}manifest/{*}item'):
                href = item.get('href')
                if not href:
                    continue
                full = posixpath.normpath(posixpath.join(opf_dir, href)) if opf_dir else href
                if href not in names and full not in names:
                    item.getparent().remove(item)
                    removed += 1
            if not removed:
                return None

            patched = etree.tostring(root, xml_declaration=True, encoding="utf-8")
            tmp = tempfile.NamedTemporaryFile(suffix=".epub", delete=False)
            tmp_path = tmp.name
            tmp.close()
            with zipfile.ZipFile(str_path) as zin, \
                    zipfile.ZipFile(tmp_path, "w", zipfile.ZIP_DEFLATED) as zout:
                for info in zin.infolist():
                    data = patched if info.filename == opf_path else zin.read(info.filename)
                    zout.writestr(info, data)
            logger.warning(
                "⚠️ EPUB '%s' manifest references %d item(s) missing from the archive; "
                "parsing a repaired copy with them removed", Path(str_path).name, removed,
            )
            return tmp_path
        except Exception as e:
            logger.debug(f"EPUB sanitize failed for '{str_path}': {e}", exc_info=True)
            return None

    @classmethod
    def _extract_text_from_soup(cls, soup) -> str:
        """Extract readable text without splitting words at inline tags.

        BeautifulSoup's ``get_text(separator=' ')`` treats every text-node
        boundary as a word boundary. EPUBs that use bold or other inline tags
        for bionic reading can therefore turn ``<b>T</b>he`` into ``T he``.

        Delegates entirely to :mod:`src.utils.ebook_dom_map`'s
        ``content_string_nodes``/``runs_from_nodes``/``joined_text`` -- the
        exact same node enumeration and inline-join decision
        ``build_dom_anchor_map`` (the read-along builder's DOM-anchored map)
        uses, so the two can never drift apart. They used to: a hand-rolled
        node walker here that didn't match ``content_string_nodes``'s type
        filtering (e.g. it would surface ``<rt>``/``<rp>`` ruby annotation
        text that bs4's own ``get_text()`` -- and therefore every existing
        character offset -- has always excluded) or its own inline-join
        decision would silently corrupt every downstream xpath/CFI/percentage
        offset, or raise "DOM anchor mismatch" and abort read-along
        generation. ``content_string_nodes`` also enumerates via bs4's
        already-iterative ``.descendants`` rather than a recursive walk, so it
        does not risk ``RecursionError`` on pathologically deep markup.

        Preserves one output character for every separator bs4's own
        ``get_text`` would have emitted, so existing character offsets remain
        stable; see ``INLINE_TEXT_JOINER``'s docstring for when a joiner
        replaces the usual space.
        """
        nodes = content_string_nodes(soup)
        return joined_text(nodes, runs_from_nodes(nodes))

    def get_text_length(self, filepath) -> int:
        """Length of ``extract_text_and_map``'s text, remembered per file version.

        The parsed-text LRU holds only a few books, so callers that need just the
        length would otherwise re-parse every mapped book on every sync cycle.
        """
        filepath = Path(filepath)
        key = self._file_cache_key(filepath) if filepath.exists() else None
        if key is not None and key in self._text_lengths:
            return self._text_lengths[key]
        full_text, _ = self.extract_text_and_map(filepath)
        length = len(full_text or "")
        if key is not None and length:
            # shortcut: wholesale clear at the cap, upgrade to an LRU if libraries outgrow it.
            if len(self._text_lengths) >= 8192:
                self._text_lengths.clear()
            self._text_lengths[key] = length
        return length

    def extract_text_and_map(self, filepath, progress_callback=None):
        """
        Used for fuzzy matching and general content extraction.
        Uses BeautifulSoup.
        """
        filepath = Path(filepath)
        # This is the common EPUB-text boundary for all callers, not just the
        # sync-cycle resolver. PDFs, CBZs and other containers must never reach
        # ebooklib's EPUB reader or its repair fallback.
        if filepath.suffix.lower() != ".epub":
            logger.debug("Skipping non-EPUB text extraction: %s", filepath.name)
            if progress_callback:
                progress_callback(1.0)
            return "", []
        if not filepath.exists():
            filepath = self.resolve_book_path(filepath.name)
            if filepath is None or Path(filepath).suffix.lower() != ".epub":
                logger.warning(
                    "Resolved ebook is missing or is not an EPUB; skipping text extraction: %s",
                    filepath,
                )
                return "", []
        str_path = str(filepath)
        cache_key = self._file_cache_key(filepath)

        cached = self.cache.get(cache_key)
        if cached:
            if progress_callback: progress_callback(1.0)
            return cached['text'], cached['map']

        logger.info(f"Parsing EPUB: {filepath.name}")

        try:
            try:
                book = _read_epub(str_path)
            except Exception as read_error:
                repaired = self._sanitize_epub(str_path)
                if not repaired:
                    raise
                try:
                    book = _read_epub(repaired)
                finally:
                    try:
                        os.unlink(repaired)
                    except OSError:
                        pass
            href_resolver = self._build_href_resolver(str_path)
            full_text_parts = []
            spine_map = []
            current_idx = 0

            total_spine = len(book.spine)

            for i, item_ref in enumerate(book.spine):
                if progress_callback:
                    progress_callback(i / total_spine)

                item = book.get_item_with_id(item_ref[0])
                if item is None:
                    # A spine entry can reference an idref that isn't in the
                    # manifest (malformed EPUB). ebooklib returns None rather
                    # than raising, so calling get_type() on it threw
                    # AttributeError, hit the except below, and abandoned the
                    # WHOLE book as ("", []) -- which then surfaced downstream
                    # as misleading "Could not resolve XPath" warnings.
                    logger.debug(
                        "Skipping spine entry %s: no manifest item with that id",
                        item_ref[0],
                    )
                    continue
                if item.get_type() == ebooklib.ITEM_DOCUMENT:
                    soup = BeautifulSoup(item.get_content(), 'html.parser')
                    text = self._extract_text_from_soup(soup)

                    start = current_idx
                    length = len(text)
                    end = current_idx + length

                    spine_map.append({
                        "start": start,
                        "end": end,
                        "char_len": length,
                        "spine_index": i + 1,
                        "href": href_resolver(item.get_name()),
                        "content": item.get_content()
                    })

                    full_text_parts.append(text)
                    current_idx = end + 1

            combined_text = " ".join(full_text_parts)
            self.cache.put(cache_key, {'text': combined_text, 'map': spine_map})
            return combined_text, spine_map

        except Exception as e:
            logger.error(f"❌ Failed to parse EPUB '{filepath}': {e}", exc_info=True)
            return "", []

    def get_text_at_percentage(self, filename, percentage):
        """Get text snippet at a given percentage through the book."""
        try:
            book_path = self.resolve_book_path(filename)
            full_text, spine_map = self.extract_text_and_map(book_path)

            if not full_text:
                return None

            target_pos = int(len(full_text) * percentage)
            # Grab a window of text around the calculated character position
            start = max(0, target_pos - 400)
            end = min(len(full_text), target_pos + 400)

            return full_text[start:end].replace(self.INLINE_TEXT_JOINER, "")
        except Exception as e:
            logger.error(f"❌ Error getting text at percentage: {e}", exc_info=True)
            return None

    def bookfusion_reading_anchor(self, filename, percentage) -> Optional[dict]:
        """Map a whole-book fraction to a BookFusion reading-position anchor.

        BookFusion restores a reflowable EPUB from ``cfi`` (primary) and
        ``chapter_index`` + a spine-normalized ``page_position_in_book``; a bare
        ``percentage`` is only a coarse fallback. ``page_position_in_book`` is
        ``(spine_index + fraction_within_chapter) / spine_count`` — each spine
        item weighted equally — not the whole-book fraction.

        Anchors are computed against ``filename`` (BookFusion's own cached copy),
        because a book's chapter/spine structure is not portable across its
        different source EPUBs. Returns ``{'chapter_index',
        'page_position_in_book', 'cfi'}`` or ``None`` when the EPUB can't be
        mapped.
        """
        try:
            pct = max(0.0, min(1.0, float(percentage)))
        except (TypeError, ValueError):
            return None
        try:
            book_path = self.resolve_book_path(filename)
            full_text, spine_map = self.extract_text_and_map(book_path)
        except Exception as e:
            logger.debug("BookFusion anchor: could not parse '%s': %s", filename, e)
            return None
        if not full_text or not spine_map:
            return None

        total = len(full_text)
        target_pos = max(0, min(int(total * pct), total))
        chosen = next((item for item in spine_map if target_pos < item["end"]), spine_map[-1])

        char_len = int(chosen.get("char_len") or 0)
        local_index = max(0, min(target_pos - int(chosen["start"]), char_len))
        chapter_index = int(chosen["spine_index"]) - 1
        frac = (local_index / char_len) if char_len > 0 else 0.0
        spine_count = len(spine_map)
        page_position = (chapter_index + frac) / spine_count if spine_count else pct

        try:
            cfi = self._generate_cfi(chapter_index, chosen["content"], local_index)
        except Exception as e:
            logger.debug("BookFusion anchor: CFI generation failed for '%s': %s", filename, e)
            cfi = None

        return {
            "chapter_index": chapter_index,
            "page_position_in_book": round(max(0.0, min(1.0, page_position)), 10),
            "cfi": cfi,
        }

    def get_character_delta(self, filename, percentage_prev, percentage_new):
        """Calculate character difference between two percentages."""
        try:
            book_path = self.resolve_book_path(filename)
            full_text, _ = self.extract_text_and_map(book_path)
            if not full_text:
                return None
            total_len = len(full_text)
            return abs(int(total_len * percentage_prev) - int(total_len * percentage_new))
        except Exception as e:
            logger.error(f"❌ Error calculating character delta: {e}", exc_info=True)
            return None

    # =========================================================================
    # STORYTELLER / READIUM / GENERAL UTILS
    # Uses BeautifulSoup for broad compatibility
    # =========================================================================

    def resolve_locator_id(self, filename, href, fragment_id):
        """
        Returns a text snippet starting at the element identified by href + #fragment_id.
        Useful for syncing from Storyteller or any Readium-based reader that uses DOM IDs.
        """
        try:
            if not href:
                logger.debug(f"resolve_locator_id: missing href for '{filename}'")
                return None
            if not fragment_id:
                logger.debug(f"resolve_locator_id: missing fragment_id for href='{href}' in '{filename}'")
                return None

            book_path = self.resolve_book_path(filename)
            full_text, spine_map = self.extract_text_and_map(book_path)

            target_item = find_spine_item(spine_map, href)
            if not target_item: return None

            soup = BeautifulSoup(target_item['content'], 'html.parser')
            clean_id = fragment_id.lstrip('#')
            element = soup.find(id=clean_id)

            if not element: return None

            # The element starts at its first canonical text run. Walking
            # soup.find_all(string=True) instead counted the <?xml?> declaration
            # and doctype as text and dropped the separator space between runs.
            found_offset = -1
            nodes = content_string_nodes(soup)
            for run in runs_from_nodes(nodes):
                node = nodes[run.node_index]
                if node.parent is element or element in node.parents:
                    found_offset = run.start
                    break

            if found_offset == -1:
                # Fallback
                elem_text = element.get_text(separator=' ', strip=True)
                chapter_text = soup.get_text(separator=' ', strip=True)
                found_offset = chapter_text.find(elem_text)

            if found_offset == -1: return None

            global_offset = target_item['start'] + found_offset
            start = max(0, global_offset)
            end = min(len(full_text), global_offset + 500)
            return strip_inline_joiner(full_text[start:end])

        except Exception as e:
            logger.error(f"❌ Error resolving locator ID '{fragment_id}' in '{filename}': {e}", exc_info=True)
            return None

    def resolve_href_progression(self, filename, href, chapter_progress) -> Optional[str]:
        """Return text at a Readium href + in-chapter progression (no fragment needed).

        :meth:`resolve_locator_id` requires a fragment id, but real Audiobookshelf
        ecosystem locators carry none — they store only ``href`` plus
        ``locations.progression``. Those positions therefore fell through to the
        whole-book percentage, which lands somewhere else entirely: measured on a live
        position, 6725 characters away, 0.99% of the book and a different scene. The
        chapter's own span answers it exactly.

        ``char_len`` is the chapter's EXTRACTED-TEXT length. ``content`` is raw HTML
        and runs materially longer (~1.17x on a real book), so it must never be used
        for this arithmetic — mixing the two spaces is what makes the naive version of
        this calculation wrong.

        Returns None when the href matches no spine item, mirroring the "not found"
        convention of its sibling.
        """
        try:
            if not href:
                logger.debug(f"resolve_href_progression: missing href for '{filename}'")
                return None

            try:
                progression = float(chapter_progress) if chapter_progress is not None else 0.0
            except (TypeError, ValueError):
                progression = 0.0
            # A locator may legitimately omit progression; the chapter's start is still
            # far closer than the whole-book percentage.
            progression = max(0.0, min(1.0, progression))

            book_path = self.resolve_book_path(filename)
            full_text, spine_map = self.extract_text_and_map(book_path)
            if not full_text or not spine_map:
                return None

            target_item = find_spine_item(spine_map, href)
            if not target_item:
                logger.debug(
                    f"resolve_href_progression: href='{href}' matches no spine item in '{filename}'"
                )
                return None

            start = int(target_item['start'])
            char_len = int(target_item.get('char_len') or 0)
            offset = start + int(progression * char_len)
            offset = max(start, min(offset, start + char_len))

            logger.debug(
                "resolve_href_progression: '%s' href='%s' progression=%.4f -> char %d "
                "(chapter %d..%d)", filename, href, progression, offset, start, start + char_len,
            )
            return strip_inline_joiner(full_text[offset: min(len(full_text), offset + 500)]) or None

        except Exception as e:
            logger.error(
                f"❌ Error resolving href progression '{href}' in '{filename}': {e}", exc_info=True
            )
            return None

    def _generate_css_selector(self, target_tag):
        """Generate a Readium-compatible CSS selector."""
        if not target_tag: return ""
        segments = []
        curr = target_tag
        while curr and curr.name != '[document]':
            if not isinstance(curr, Tag):
                curr = curr.parent
                continue
            index = 1
            sibling = curr.previous_sibling
            while sibling:
                if isinstance(sibling, Tag):
                    index += 1
                sibling = sibling.previous_sibling
            segments.append(f"{curr.name}:nth-child({index})")
            curr = curr.parent
        return " > ".join(reversed(segments))

    @staticmethod
    def _py_index_to_utf16_offset(text: str, py_index: int) -> int:
        clamped = max(0, min(py_index, len(text)))
        return len(text[:clamped].encode('utf-16-le')) // 2

    @staticmethod
    def _utf16_offset_to_py_index(text: str, utf16_offset: int) -> int:
        if utf16_offset <= 0 or not text:
            return 0
        encoded = text.encode('utf-16-le')
        byte_pos = min(utf16_offset * 2, len(encoded))
        return len(encoded[:byte_pos].decode('utf-16-le', errors='ignore'))

    def _generate_cfi(self, spine_index, html_content, local_target_index):
        """Generate an EPUB CFI 1.1 locator with odd text-node step and UTF-16 char offset.

        Uses ``lxml.html.fromstring`` directly so text-chunk offsets (including
        whitespace-only nodes before comments/PIs and root-to-body sibling indices)
        match ``_canonical_offset_in_element`` and EPUB 3 readers.
        """
        spine_step = (spine_index + 1) * 2
        try:
            tree = html.fromstring(html_content)
        except Exception:
            return f"epubcfi(/6/{spine_step}!/4/2/1:0)"

        current_char_count = 0
        target_el = None
        target_slot = 0
        target_raw = None
        target_prefix_utf16 = 0
        local_in_stripped = 0

        def walk(el):
            if not isinstance(el.tag, str) or self._local_tag_name(el) in self._CANONICAL_EXCLUDED_TAGS:
                return False

            slot_idx = 0
            slot_prefix_utf16 = 0

            def consider(raw: Optional[str]) -> bool:
                nonlocal current_char_count, target_el, target_slot, target_raw, target_prefix_utf16, local_in_stripped, slot_prefix_utf16
                if not raw:
                    return False
                stripped = raw.strip()
                if not stripped:
                    slot_prefix_utf16 += len(raw.encode('utf-16-le')) // 2
                    return False
                text_len = len(stripped)
                if current_char_count + text_len >= local_target_index:
                    target_el = el
                    target_slot = slot_idx
                    target_raw = raw
                    target_prefix_utf16 = slot_prefix_utf16
                    local_in_stripped = max(0, min(local_target_index - current_char_count, text_len))
                    return True
                current_char_count += text_len
                if current_char_count < local_target_index:
                    current_char_count += 1
                slot_prefix_utf16 += len(raw.encode('utf-16-le')) // 2
                return False

            if consider(el.text):
                return True

            for child in el:
                if isinstance(child.tag, str):
                    if walk(child):
                        return True
                    slot_idx += 1
                    slot_prefix_utf16 = 0
                    if consider(child.tail):
                        return True
                else:
                    # Comment / processing instruction: its tail stays in the current logical text chunk
                    if consider(child.tail):
                        return True
            return False

        walk(tree)

        if target_el is None or target_raw is None:
            return f"epubcfi(/6/{spine_step}!/4/2/1:0)"

        leading_ws = len(target_raw) - len(target_raw.lstrip())
        utf16_offset = target_prefix_utf16 + self._py_index_to_utf16_offset(target_raw, leading_ws + local_in_stripped)
        text_step = 2 * target_slot + 1

        path_segments = []
        curr = target_el
        while curr is not None and curr is not tree and curr.getparent() is not None:
            parent = curr.getparent()
            elem_children = [c for c in parent if isinstance(c.tag, str)]
            try:
                index = elem_children.index(curr) + 1
            except ValueError:
                break
            path_segments.append(str(index * 2))
            curr = parent

        element_path = "/".join(reversed(path_segments))
        if not element_path:
            return f"epubcfi(/6/{spine_step}!/4/2/1:{utf16_offset})"
        return f"epubcfi(/6/{spine_step}!/{element_path}/{text_step}:{utf16_offset})"

    def _generate_xpath_bs4(self, html_content, local_target_index):
        """
        Original BS4 XPath generator (kept for fuzzy matching references).
        Returns: (xpath_string, target_tag_object, is_anchored)
        """
        soup = BeautifulSoup(html_content, 'html.parser')
        current_char_count = 0
        target_tag = None

        # Only the strings extract_text_and_map counts (see _generate_cfi).
        elements = content_string_nodes(soup)
        for string in elements:
            text_len = len(string.strip())
            if text_len == 0: continue
            if current_char_count + text_len >= local_target_index:
                target_tag = string.parent
                break
            current_char_count += text_len
            if current_char_count < local_target_index:
                current_char_count += 1

        if not target_tag: return "/body/div/p[1]", None, False

        path_segments = []
        curr = target_tag
        found_anchor = False

        while curr and curr.name != '[document]':
            if curr.name == 'body':
                path_segments.append("body")
                break
            if curr.has_attr('id') and curr['id']:
                path_segments.append(f"*[@id='{curr['id']}']")
                found_anchor = True
                break
            index = 1
            sibling = curr.previous_sibling
            while sibling:
                if isinstance(sibling, Tag) and sibling.name == curr.name:
                    index += 1
                sibling = sibling.previous_sibling
            path_segments.append(f"{curr.name}[{index}]")
            curr = curr.parent

        if not path_segments:
            return "/body/p[1]", target_tag, False

        xpath = "//" + "/".join(reversed(path_segments)) if found_anchor else "/" + "/".join(reversed(path_segments))
        xpath = xpath.rstrip("/")
        if xpath in ("", "/", "//", "/body", "//body"):
            xpath = "/body/p[1]"
            found_anchor = False
        return xpath, target_tag, found_anchor

    _SEMANTIC_WINDOW_CHARS = 1500
    _SEMANTIC_MAX_WINDOWS = 40
    _SEMANTIC_EMBED_MAX_CHARS = 4000  # keep embedded text under the model's token limit

    def _semantic_text_fallback(self, search_phrase: str, full_text: str,
                                hint_percentage: Optional[float]) -> int:
        """Embedding-based position rescue when fuzzy matching fails.

        Slices the hint neighborhood (or the whole book) into windows, embeds them
        alongside the search phrase, and returns a char index inside the most
        similar window — or -1 when disabled, unavailable, or below threshold.
        """
        client = self.ollama_client
        if not client or not client.is_configured():
            return -1
        from src.api.llm_settings import llm_setting_truthy, llm_setting_value
        if not llm_setting_truthy("OLLAMA_EBOOK_TEXT_FALLBACK", "false"):
            return -1
        clean_search = " ".join((search_phrase or "").split())
        if not clean_search or not full_text:
            return -1

        try:
            threshold = float(llm_setting_value("OLLAMA_ALIGN_SIM_THRESHOLD", "0.72"))
        except (TypeError, ValueError):
            threshold = 0.72

        total_len = len(full_text)
        region_start = 0
        region = full_text
        if hint_percentage is not None:
            region_start = int(max(0.0, hint_percentage - 0.10) * total_len)
            region_end = int(min(1.0, hint_percentage + 0.10) * total_len)
            if full_text[region_start:region_end].strip():
                region = full_text[region_start:region_end]
            else:
                region_start = 0

        size = max(self._SEMANTIC_WINDOW_CHARS, -(-len(region) // self._SEMANTIC_MAX_WINDOWS))
        windows = []
        for start in range(0, len(region), size):
            text = region[start:start + size]
            if text.strip():
                windows.append((region_start + start, text))
        if not windows:
            return -1

        from src.services.llm_matching import best_semantic_window

        embed_texts = [t[:self._SEMANTIC_EMBED_MAX_CHARS] for _, t in windows]
        best = best_semantic_window(client, clean_search, embed_texts, threshold)
        if best is None:
            return -1
        win_start, win_text = windows[best[0]]
        # Refine inside the winning window; fall back to its start.
        alignment = rapidfuzz.fuzz.partial_ratio_alignment(clean_search, win_text, score_cutoff=50)
        offset = alignment.dest_start if alignment else 0
        logger.info(
            f"🧠 Semantic position rescue: window at char {win_start} (cosine {best[1]:.2f})"
        )
        return win_start + offset

    def find_text_location(self, filename, search_phrase, hint_percentage=None) -> Optional[LocatorResult]:
        """
        Uses BS4 Engine. Good for fuzzy matching phrases from external apps.
        Returns: LocatorResult or None
        """
        try:
            book_path = self.resolve_book_path(filename)
            full_text, spine_map = self.extract_text_and_map(book_path)

            if not full_text:
                return None
            total_len = len(full_text)

            # Exact substring/uniqueness matching below must run against a
            # joiner-free view of full_text: search_phrase is always
            # joiner-free (it comes from callers like get_text_at_percentage,
            # which already strips it), but full_text still has one wherever
            # the book has an inline (e.g. bionic-reading) word split. Without
            # this, both `full_text.find(...)` and the count()==1 uniqueness
            # check below silently fail to match any phrase spanning such a
            # split, and every sync for that book falls back to the slow
            # normalized full-book scan (step 2), which has no uniqueness
            # guarantee. `display_to_raw` converts a match position found in
            # the joiner-free text back into full_text's own offset space,
            # which spine_map bounds and xpath/CFI generation assume.
            if INLINE_TEXT_JOINER in full_text:
                display_text, display_to_raw = strip_inline_joiner_with_map(full_text)
            else:
                display_text, display_to_raw = full_text, None

            def _to_raw_index(display_index: int) -> int:
                return display_to_raw[display_index] if display_to_raw is not None else display_index

            # Global uniqueness check (the anchor logic)
            # Try to find a 10-word sequence that appears EXACTLY once in the book.
            # This prevents jumping to duplicate phrases (e.g., "Chapter 1" in the ToC vs the actual chapter).
            clean_search = " ".join(search_phrase.split())
            words = clean_search.split()

            match_index = -1

            if len(words) >= 10:
                N = 10
                # Scan through the search phrase to find a unique anchor
                for i in range(len(words) - N + 1):
                    candidate = " ".join(words[i:i+N])

                    # Check if this phrase exists exactly ONCE in the text
                    if display_text.count(candidate) == 1:
                        found_idx = display_text.find(candidate)
                        if found_idx != -1:
                            match_index = _to_raw_index(found_idx)
                            logger.info(f"⚓ Found unique text anchor: '{candidate[:30]}...' at index {match_index}")
                            break

            # [End of NEW logic] - Continue to existing fallbacks

            # 1. Exact match (if anchor logic didn't find anything)
            if match_index == -1:
                found_idx = display_text.find(search_phrase)
                if found_idx != -1:
                    match_index = _to_raw_index(found_idx)

            # 2. Normalized match
            if match_index == -1:
                norm_content, norm_to_raw = self._normalize_with_map(full_text)
                norm_search = self._normalize(search_phrase)
                if norm_content and norm_search:
                    norm_index = norm_content.find(norm_search)
                    if norm_index != -1:
                        if norm_index < len(norm_to_raw):
                            match_index = norm_to_raw[norm_index]
                        else:
                            match_index = norm_to_raw[-1]

            # 3. Fuzzy match
            if match_index == -1:
                cutoff = self.fuzzy_threshold
                if hint_percentage is not None:
                    w_start = int(max(0, hint_percentage - 0.10) * total_len)
                    w_end = int(min(1.0, hint_percentage + 0.10) * total_len)
                    alignment = rapidfuzz.fuzz.partial_ratio_alignment(
                        search_phrase, full_text[w_start:w_end], score_cutoff=cutoff
                    )
                    if alignment: match_index = w_start + alignment.dest_start

                if match_index == -1:
                    alignment = rapidfuzz.fuzz.partial_ratio_alignment(
                        search_phrase, full_text, score_cutoff=cutoff
                    )
                    if alignment: match_index = alignment.dest_start

            # 4. Semantic fallback (optional, Ollama-gated)
            if match_index == -1:
                match_index = self._semantic_text_fallback(search_phrase, full_text, hint_percentage)

            if match_index != -1:
                percentage = match_index / total_len
                for item in spine_map:
                    if item['start'] <= match_index < item['end']:
                        local_index = match_index - item['start']

                        # Use BS4 generator here for Rich Locators
                        xpath_str, target_tag, is_anchored = self._generate_xpath_bs4(item['content'], local_index)
                        css_selector = self._generate_css_selector(target_tag)
                        cfi = self._generate_cfi(item['spine_index'] - 1, item['content'], local_index)

                        # Handle double slashes gracefully.
                        doc_frag_prefix = f"/body/DocFragment[{item['spine_index']}]"
                        if xpath_str.startswith('//'):
                            final_xpath = doc_frag_prefix + xpath_str[1:] # //id -> /DocFragment/id (or keep // if valid)
                        elif xpath_str.startswith('/'):
                            final_xpath = doc_frag_prefix + xpath_str
                        else:
                            final_xpath = f"{doc_frag_prefix}/{xpath_str}"
                        # Calculate chapter progress (critical for Storyteller)
                        chapter_len = len(item['content']) # Rough approximation using HTML length
                        if hasattr(item, 'get_content'): # double check if item object available or just dict
                             pass 
                        
                        # better: use start/end from map
                        spine_item_len = item['end'] - item['start']
                        chapter_progress = 0.0
                        if spine_item_len > 0:
                            chapter_progress = local_index / spine_item_len

                        perfect_ko = self.get_perfect_ko_xpath(filename, match_index)

                        overlay_ids = self.get_media_overlay_fragment_ids(book_path)
                        fragment_id = self.get_fragment_for_tag(target_tag, valid_ids=overlay_ids)

                        return LocatorResult(
                            percentage=percentage,
                            xpath=final_xpath,
                            perfect_ko_xpath=perfect_ko,
                            match_index=match_index,
                            cfi=cfi,
                            href=item['href'],
                            fragment=fragment_id,
                            css_selector=css_selector,
                            chapter_progress=chapter_progress
                        )

            return None
        except Exception as e:
            logger.error(f"❌ Error finding text in '{filename}': {e}", exc_info=True)
            return None

    def get_media_overlay_fragment_ids(self, book_path) -> set:
        """
        Collect every text fragment id referenced by the EPUB's media-overlay
        SMIL files. Storyteller's readalong can only seek audio for these ids;
        anchoring a locator to any other id makes playback fall back to the
        start of the chapter. Returns an empty set for books without overlays.
        """
        str_path = str(book_path)
        cache_key = self._file_cache_key(book_path)
        cached = self._media_overlay_ids_cache.get(cache_key)
        if cached is not None:
            return cached

        ids: set = set()
        try:
            with zipfile.ZipFile(str_path) as zf:
                for name in zf.namelist():
                    if not name.lower().endswith('.smil'):
                        continue
                    content = zf.read(name).decode('utf-8', 'replace')
                    ids.update(re.findall(r'<text[^>]+src="[^"#]*#([^"]+)"', content))
        except Exception as e:
            logger.debug(f"Media overlay scan failed for '{str_path}': {e}")

        self._media_overlay_ids_cache.put(cache_key, ids)
        return ids

    def get_fragment_for_tag(self, tag, valid_ids: Optional[set] = None):
        """
        Walks backwards from the given tag to find the nearest element with an id.
        Returns the id of the element if found, otherwise None.
        This id is used by the Storyteller to sync progress.

        When valid_ids is provided (media-overlay fragment ids), the nearest
        ancestor id in that set wins so Storyteller readalong can map the
        fragment to an audio clip; the innermost id is kept as a fallback.
        """
        fragment_id = None
        curr_tag = tag
        while curr_tag and curr_tag.name not in ['[document]', 'html', 'body']:
            if curr_tag.has_attr('id') and curr_tag['id']:
                candidate = curr_tag['id']
                if not valid_ids or candidate in valid_ids:
                    return candidate
                if fragment_id is None:
                    fragment_id = candidate
            curr_tag = curr_tag.parent
        return fragment_id

    def _resolve_spine_item_for_position(self, spine_map, target_index):
        """Resolve the spine item containing a character position.
        Handles synthetic separator gaps between spine items and trailing
        positions past the last real character. For gaps between items, snaps
        to the following non-empty spine item. For positions past the last
        item, clamps to the last real character position and returns its item.
        Returns (spine_item, clamped_index) or (None, None) when the spine
        map is empty or the position is unrecoverable.
        """
        if not spine_map:
            return None, None

        non_empty_items = [
            item for item in spine_map
            if item['end'] > item['start']
        ]
        if not non_empty_items:
            return None, None

        # 1. Exact match — position falls inside a spine item's range.
        for item in non_empty_items:
            if item['start'] <= target_index < item['end']:
                return item, target_index
        # 2. Gap between spine items: snap to the start of the following item
        # that contains real text, skipping empty cover/navigation documents.
        for item in non_empty_items:
            if target_index < item['start']:
                return item, item['start']
        # 3. Trailing position past the last spine item: clamp to the last
        #    real character, never an empty trailing item.
        last = non_empty_items[-1]
        clamped = min(target_index, last['end'] - 1)
        return last, max(last['start'], clamped)

    def get_locator_from_char_offset(self, filename, char_offset: int) -> Optional[LocatorResult]:
        """
        Resolve a rich locator directly from a global character offset.
        This bypasses fuzzy text search entirely.
        """
        try:
            book_path = self.resolve_book_path(filename)
            full_text, spine_map = self.extract_text_and_map(book_path)
            if not full_text or not spine_map:
                return None

            total_len = len(full_text)
            if total_len <= 0:
                return None

            target_index = max(0, min(int(char_offset), total_len - 1))
            percentage = target_index / total_len

            target_item, clamped_index = self._resolve_spine_item_for_position(spine_map, target_index)
            if not target_item:
                return None

            local_index = max(0, clamped_index - target_item['start'])
            # Use pre-resolved data to avoid a second resolve_book_path + extract_text_and_map
            # inside get_perfect_ko_xpath. xpath and perfect_ko_xpath are identical here
            # (both are the KOReader XPath), so compute once via the shared implementation.
            perfect_ko = self._compute_xpath_at_position(
                filename, clamped_index,
                book_path=book_path, full_text=full_text, spine_map=spine_map,
            )
            cfi = self._generate_cfi(target_item['spine_index'] - 1, target_item['content'], local_index)
            spine_item_len = max(1, target_item['end'] - target_item['start'])
            chapter_progress = local_index / spine_item_len

            return LocatorResult(
                percentage=percentage,
                xpath=perfect_ko,
                perfect_ko_xpath=perfect_ko,
                match_index=target_index,
                cfi=cfi,
                href=target_item.get('href'),
                fragment=None,
                css_selector=None,
                chapter_progress=chapter_progress,
            )
        except Exception as e:
            logger.error(f"❌ Error resolving locator from char offset in '{filename}': {e}", exc_info=True)
            return None

    def _normalize_with_map(self, text):
        """
        Normalize text and return a map from normalized char index -> raw char index.
        This prevents using normalized offsets as if they were raw offsets.
        """
        normalized_chars = []
        norm_to_raw = []
        for raw_idx, ch in enumerate(text):
            if ch.isalnum():
                normalized_chars.append(ch.lower())
                norm_to_raw.append(raw_idx)
        return "".join(normalized_chars), norm_to_raw

    def _normalize(self, text):
        normalized, _ = self._normalize_with_map(text)
        return normalized



    def _local_tag_name(self, node) -> str:
        tag = getattr(node, "tag", None)
        if not isinstance(tag, str):
            tag = getattr(node, "name", None)
        if not isinstance(tag, str):
            return ""
        if "}" in tag:
            tag = tag.split("}", 1)[1]
        return tag.lower()

    def _get_parent_node(self, node):
        if node is None:
            return None
        getparent = getattr(node, "getparent", None)
        if callable(getparent):
            return getparent()
        return getattr(node, "parent", None)

    def _nearest_crengine_anchor(self, node):
        current = node
        while current is not None:
            tag_name = self._local_tag_name(current)
            if tag_name == "body":
                return current
            if tag_name in self.CRENGINE_STRUCTURAL_TAGS:
                return current
            if tag_name in ("html", "document", "[document]"):
                break
            current = self._get_parent_node(current)
        return node

    def _first_non_empty_direct_text_suffix(self, element) -> Optional[str]:
        if element is None:
            return None
        try:
            direct_text_nodes = element.xpath("text()")
            for i, node in enumerate(direct_text_nodes, start=1):
                if str(node).strip():
                    return "/text()" if i == 1 else f"/text()[{i}]"
        except Exception:
            pass

        if isinstance(element, Tag):
            text_nodes = [child for child in element.children if type(child) in (NavigableString, CData)]
            for i, node in enumerate(text_nodes, start=1):
                if str(node).strip():
                    return "/text()" if i == 1 else f"/text()[{i}]"
        return None

    def _build_inline_step(self, parent_el, inline_child) -> Optional[str]:
        """
        Return the XPath step for inline_child relative to parent_el.
        Returns '/span' or '/span[2]' — used when text lives inside an inline
        child element rather than directly under the structural block ancestor.
        Returns None if inline_child is not a direct child of parent_el.
        """
        try:
            tag = self._local_tag_name(inline_child)
            if not tag:
                return None
            direct_children = list(parent_el)
            if inline_child not in direct_children:
                return None
            siblings = [s for s in direct_children if self._local_tag_name(s) == tag]
            if len(siblings) == 1:
                return f"/{tag}"
            return f"/{tag}[{siblings.index(inline_child) + 1}]"
        except Exception:
            return None

    @staticmethod
    def _has_leading_non_empty_direct_text(element) -> bool:
        if element is None:
            return False
        if isinstance(element, Tag):
            for child in element.children:
                if isinstance(child, Tag):
                    return False
                if type(child) in (NavigableString, CData) and str(child).strip():
                    return True
            return False
        if getattr(element, "text", None) and str(element.text).strip():
            return True
        for child in element:
            if isinstance(child.tag, str):
                return False
            if getattr(child, "tail", None) and str(child.tail).strip():
                return True
        return False

    @staticmethod
    def _has_any_direct_text_node(element) -> bool:
        if element is None:
            return False
        if isinstance(element, Tag):
            return any(type(child) in (NavigableString, CData) and bool(str(child)) for child in element.children)
        try:
            return bool(element.xpath("text()"))
        except Exception:
            return False

    def _build_crengine_safe_text_xpath(self, element, spine_index, html_content) -> str:
        anchor = self._nearest_crengine_anchor(element)
        suffix = self._first_non_empty_direct_text_suffix(anchor)
        xpath_base = self._build_xpath(anchor)

        if (
            element is not anchor
            and self._has_any_direct_text_node(anchor)
            and not self._has_leading_non_empty_direct_text(anchor)
        ):
            return f"/body/DocFragment[{spine_index}]/{xpath_base}.0"

        if not suffix:
            suffix = "/text()"

        return f"/body/DocFragment[{spine_index}]/{xpath_base}{suffix}.0"

    # Inline elements whose text crengine lays out apart from the base text; a
    # path through them is not attempted.
    _INLINE_WORD_EXCLUDED_TAGS = frozenset({"ruby", "rb", "rt", "rp", "rtc"})

    def _inline_steps_below_anchor(self, anchor, owner) -> Optional[str]:
        """``/em`` or ``/span[2]/i``: the element steps from ``anchor`` down to ``owner``.

        None when ``owner`` is not below ``anchor`` or the way down passes ruby markup.
        """
        steps = []
        current = owner
        while current is not None and current is not anchor:
            parent = current.getparent()
            if parent is None or self._local_tag_name(current) in self._INLINE_WORD_EXCLUDED_TAGS:
                return None
            step = self._build_inline_step(parent, current)
            if not step:
                return None
            steps.insert(0, step)
            current = parent
        return "".join(steps) if current is anchor else None

    def _build_word_offset_xpath(self, owner, carrier, is_tail, raw_text, offset_in_string,
                                 spine_index, through_inline: bool = False) -> Optional[str]:
        """Word-level KOReader XPointer into one of ``owner``'s direct text nodes.

        ``raw_text`` is ``carrier.text`` (``is_tail`` False, carrier is owner) or
        ``carrier.tail`` (``is_tail`` True, carrier is a child of owner). Only used
        when ``owner`` is itself the crengine anchor, so the text node really is a
        direct child of the element the path names; otherwise returns None and the
        caller keeps the element-start pointer. The offset is snapped back to the
        start of its word and counted with whitespace runs collapsed, the way
        crengine stores text.

        ``through_inline`` also accepts text inside inline markup below the anchor
        (``<p>.. <em>word</em></p>``) and names the inline elements in the path
        (``p/em/text().0``). The KoSync writer leaves it off and keeps the block
        start for such text; the device word map turns it on, because one block
        start for every italic sentence sends a follower back up the page.
        """
        try:
            if owner is None or not raw_text or not raw_text.strip():
                return None
            anchor = self._nearest_crengine_anchor(owner)
            inline_steps = ""
            if anchor is not owner:
                if not through_inline:
                    return None
                inline_steps = self._inline_steps_below_anchor(anchor, owner)
                if not inline_steps:
                    return None
            index = None
            for i, node in enumerate(owner.xpath("text()"), start=1):
                if bool(node.is_tail) == is_tail and node.getparent() is carrier:
                    index = i
                    break
            if index is None:
                return None
            stripped = raw_text.strip()
            offset = min(max(0, int(offset_in_string)), len(stripped))
            while offset > 0 and not stripped[offset - 1].isspace():
                offset -= 1
            if offset == 0 and index == 1 and not inline_steps:
                return None  # element start: the existing builder already says this
            cre_offset = len(re.sub(r"\s+", " ", stripped[:offset]))
            if (is_tail or inline_steps) and raw_text[:1].isspace():
                cre_offset += 1  # text after other inline content keeps its (collapsed) leading space
            suffix = "/text()" if index == 1 else f"/text()[{index}]"
            xpath_base = self._build_xpath(anchor)
            if not xpath_base:
                return None
            return f"/body/DocFragment[{spine_index}]/{xpath_base}{inline_steps}{suffix}.{cre_offset}"
        except Exception as e:
            logger.debug(f"Word-offset XPath fell back to element start: {e}")
            return None

    def _structural_anchor_xpath(self, tree, spine_index) -> Optional[str]:
        """Anchor to the nearest structural ancestor of the first real text node.

        Text living inside inline markup (``<p><span>text</span></p>``) has no
        *direct* text parent, so the direct-text passes miss every element in the
        chapter. Walking up from the text keeps the document's real parent chain
        rather than inventing one.
        """
        for element in tree.iter():
            if not str(element.text or "").strip():
                continue
            ancestor = element
            while ancestor is not None:
                if self._local_tag_name(ancestor) in self.CRENGINE_STRUCTURAL_TAGS:
                    xpath_base = self._build_xpath(ancestor)
                    if xpath_base:
                        return f"/body/DocFragment[{spine_index}]/{xpath_base}.0"
                    break
                ancestor = ancestor.getparent()
        return None

    def _build_sentence_level_chapter_fallback_xpath(self, html_content, spine_index) -> Optional[str]:
        """
        Build a safe sentence-level XPath anchored to the first readable text node
        in the chapter. This intentionally targets node starts (.0) instead of
        character-level offsets.

        Returns None when the chapter offers no real anchor. It must never invent
        one: a structurally impossible XPointer (``body/p[1]`` for a chapter whose
        DOM is ``body/div/p``) cannot be resolved by KOReader, which then opens at
        the start of the book and writes that near-zero position back (#420).
        Every caller already treats None as "no locator" and skips the write.
        """
        try:
            tree = html.fromstring(html_content)
        except Exception:
            logger.debug(
                "Chapter fallback: spine %s content could not be parsed; no anchor emitted",
                spine_index,
            )
            return None

        sentence_tags = (
            "p", "li", "h1", "h2", "h3", "h4", "h5", "h6",
            "blockquote", "figcaption", "dd", "dt", "td", "th",
            "div", "section", "article", "pre"
        )

        for tag in sentence_tags:
            for element in tree.iter(tag):
                suffix = self._first_non_empty_direct_text_suffix(element)
                if suffix:
                    xpath_base = self._build_xpath(element)
                    return f"/body/DocFragment[{spine_index}]/{xpath_base}{suffix}.0"

        for element in tree.iter():
            if self._local_tag_name(element) not in self.CRENGINE_STRUCTURAL_TAGS:
                continue
            suffix = self._first_non_empty_direct_text_suffix(element)
            if suffix:
                xpath_base = self._build_xpath(element)
                return f"/body/DocFragment[{spine_index}]/{xpath_base}{suffix}.0"

        anchored = self._structural_anchor_xpath(tree, spine_index)
        if anchored:
            return anchored

        logger.debug(
            "Chapter fallback: spine %s has no anchorable text; no anchor emitted",
            spine_index,
        )
        return None

    def get_cached_fixed_page_count(self, filename: str) -> Optional[int]:
        with self._fixed_page_count_cache_lock:
            return self._fixed_page_count_cache.get(filename)

    def cache_fixed_page_count(self, filename: str, page_count: int) -> None:
        if page_count <= 0:
            return
        with self._fixed_page_count_cache_lock:
            self._fixed_page_count_cache[filename] = page_count

    def clear_fixed_page_count_cache(self) -> None:
        with self._fixed_page_count_cache_lock:
            self._fixed_page_count_cache.clear()

    def get_sentence_level_ko_xpath(self, filename, percentage) -> Optional[str]:
        """
        Resolve a sentence-level KOReader XPath from percentage.
        Returns node-start offset (.0), not word-level offsets.
        """
        try:
            book_path = self.resolve_book_path(filename)
            full_text, _ = self.extract_text_and_map(book_path)
            if not full_text:
                return None

            pct = float(percentage if percentage is not None else 0.0)
            pct = max(0.0, min(1.0, pct))
            position = int((len(full_text) - 1) * pct) if len(full_text) > 1 else 0
            xpath = self.get_perfect_ko_xpath(filename, position)

            # Truncate character offsets to node start for sentence-level syncing.
            if xpath:
                xpath = re.sub(r'(text\(\)(?:\[\d+\])?)\.\d+$', r'\1.0', xpath)

            return xpath
        except Exception as e:
            logger.error(f"Error generating sentence-level KOReader XPath: {e}", exc_info=True)
            return None

    # Parses kept for the length of one ``xpath_batch()``; None outside a batch.
    _xpath_batch_local = threading.local()

    @contextmanager
    def xpath_batch(self):
        """Reuse each chapter's parse while many positions are turned into XPaths.

        ``_compute_xpath_at_position`` parses the chapter twice per call
        (html.parser for the offset, lxml for the path). For one position that
        is fine; for an export with a position per word it is most of the time
        spent. Inside this block the parses are kept per chapter, for this
        thread only, and dropped on exit. The results are the same either way.
        Only the last few chapters are kept (``_XPATH_BATCH_CHAPTERS``): positions
        come in reading order, and a whole book's trees are hundreds of MB.
        """
        previous = getattr(self._xpath_batch_local, "cache", None)
        self._xpath_batch_local.cache = OrderedDict()
        try:
            yield
        finally:
            self._xpath_batch_local.cache = previous

    _XPATH_BATCH_CHAPTERS = 3

    @classmethod
    def _trim_xpath_batch(cls, cache) -> None:
        while len(cache) > cls._XPATH_BATCH_CHAPTERS * 2:      # a soup and a tree per chapter
            cache.popitem(last=False)

    def _xpath_item_soup(self, target_item):
        """``(soup, string nodes)`` for a spine item, shared within an ``xpath_batch()``."""
        cache = getattr(self._xpath_batch_local, "cache", None)
        content = target_item['content']
        key = ("soup", id(content))
        if cache is not None and key in cache:
            cache.move_to_end(key)
            return cache[key][1]
        soup = BeautifulSoup(content, 'html.parser')
        parsed = (soup, content_string_nodes(soup))
        if cache is not None:
            cache[key] = (content, parsed)       # holding content keeps its id() from being reused
            self._trim_xpath_batch(cache)
        return parsed

    def _xpath_item_tree(self, target_item):
        """The lxml tree for a spine item, shared within an ``xpath_batch()``."""
        cache = getattr(self._xpath_batch_local, "cache", None)
        content = target_item['content']
        key = ("tree", id(content))
        if cache is not None and key in cache:
            cache.move_to_end(key)
            return cache[key][1]
        tree = html.fromstring(content)
        if cache is not None:
            cache[key] = (content, tree)
            self._trim_xpath_batch(cache)
        return tree

    def get_perfect_ko_xpath(self, filename, position=0, word_level: bool = False) -> Optional[str]:
        """
        Generate KOReader XPath for a specific character position in the book.
        Uses BeautifulSoup (Engine A) to perfectly align with the text extraction,
        eliminating parser drift compared to the old LXML offset logic.
        ``word_level`` points at the word inside the block instead of its start
        (KOSYNC_WORD_LEVEL_XPATH; only the KoSync writer asks for it).
        """
        try:
            # Get full text and spine mapping
            book_path = self.resolve_book_path(filename)
            full_text, spine_map = self.extract_text_and_map(book_path)

            if not full_text or not spine_map:
                return None

            # Delegate to the shared implementation that accepts pre-resolved data.
            return self._compute_xpath_at_position(
                filename, position,
                book_path=book_path, full_text=full_text, spine_map=spine_map,
                word_level=word_level,
            )
        except Exception as e:
            logger.error(f"❌ Error generating KOReader XPath: {e}", exc_info=True)
            return None

    def get_ko_xpaths(self, filename, positions: Iterable[int], word_level: bool = True,
                      inline_words: bool = False) -> List[Optional[str]]:
        """KOReader XPaths for many character positions of one book, in the order given.

        The same answer as :meth:`get_perfect_ko_xpath` for each, with the book
        resolved and each chapter parsed once (see :meth:`xpath_batch`).
        ``inline_words`` also points at a word inside inline markup such as
        ``<em>`` instead of falling back to the start of its block; the KoSync
        writer does not ask for that, a reader following the narration does.
        A position that cannot be placed is ``None``.
        """
        book_path = self.resolve_book_path(filename)
        full_text, spine_map = self.extract_text_and_map(book_path)
        if not full_text or not spine_map:
            return [None for _ in positions]
        with self.xpath_batch():
            return [
                self._compute_xpath_at_position(
                    filename, int(position),
                    book_path=book_path, full_text=full_text, spine_map=spine_map,
                    word_level=word_level, inline_words=inline_words,
                )
                for position in positions
            ]

    def _compute_xpath_at_position(self, filename, position,
                                    book_path=None, full_text=None, spine_map=None,
                                    word_level: bool = False,
                                    inline_words: bool = False) -> Optional[str]:
        """Core xpath computation shared by get_perfect_ko_xpath and
        get_locator_from_char_offset.

        When book_path/full_text/spine_map are provided (already resolved by the
        caller), this skips the redundant resolve_book_path + extract_text_and_map
        that would otherwise add 6-7s for a 40 MB EPUB. Uses the path-resolution
        cache that resolve_book_path now populates so even a direct call with the
        same filename returns instantly.
        """
        try:
            if book_path is None or full_text is None or spine_map is None:
                book_path = self.resolve_book_path(filename)
                full_text, spine_map = self.extract_text_and_map(book_path)

            if not full_text or not spine_map:
                return None

            # Clamp position to valid range
            position = max(0, min(position, len(full_text) - 1))

            # Find which spine item contains this position (or snap to nearest valid)
            target_item, clamped_pos = self._resolve_spine_item_for_position(spine_map, position)
            if not target_item:
                return None

            local_pos = clamped_pos - target_item['start']

            # Parse HTML content with BeautifulSoup
            soup, elements = self._xpath_item_soup(target_item)
            
            # Find the exact text element matching the character count
            current_char_count = 0
            target_string = None
            first_non_empty_string = None
            last_non_empty_string = None

            # Only the strings extract_text_and_map counts: soup.find_all(string=True)
            # also returns the <?xml?> declaration and doctype (~40 chars), which
            # put positions near a paragraph start in the previous paragraph.
            for string in elements:
                # Count lengths exactly like extract_text_and_map's get_text(strip=True)
                clean_text = string.strip()
                text_len = len(clean_text)
                
                if text_len == 0:
                    continue

                if first_non_empty_string is None:
                    first_non_empty_string = string
                last_non_empty_string = string
                
                if current_char_count + text_len > local_pos:
                    target_string = string
                    break
                
                current_char_count += text_len
                # extract_text_and_map uses separator=' ', adding exactly 1 space between words
                if current_char_count <= local_pos:
                    current_char_count += 1

            # Character offset of the position inside the target string (stripped
            # coordinates), used to point KOReader at the word rather than the
            # start of a long paragraph.
            offset_in_string = 0
            if target_string is not None:
                offset_in_string = max(0, min(local_pos - current_char_count, len(target_string.strip())))
            else:
                target_string = last_non_empty_string or first_non_empty_string

            if not target_string:
                logger.warning(f"⚠️ No matching text element found in spine {target_item['spine_index']}")
                return self._build_sentence_level_chapter_fallback_xpath(
                    target_item['content'],
                    target_item['spine_index']
                )

            target_tag = target_string.parent
            if not target_tag or target_tag.name == '[document]':
                return self._build_sentence_level_chapter_fallback_xpath(
                    target_item['content'],
                    target_item['spine_index']
                )

            # =================================================================
            # HYBRID ANCHOR MAPPING: BS4 -> LXML
            # 1. We have the exact mathematical text offset via BS4.
            # 2. We use the raw text as a unique "anchor" to find the exact
            #    same node in LXML's strictly structured tree.
            # 3. This guarantees perfect KOReader XPaths with zero parser drift.
            # =================================================================
            search_text = str(target_string)
            occurrence_index = 0
            
            # Count which occurrence of this exact text this is in the BS4 document
            for string in elements:
                if string is target_string:
                    break
                if str(string) == search_text:
                    occurrence_index += 1
                    
            tree = self._xpath_item_tree(target_item)
            current_occurrence = 0
            matched_el = None
            matched_text = None  # (owner, carrier, is_tail) of the matched text node

            def _walk_canonical_anchor(el) -> bool:
                nonlocal current_occurrence, matched_el, matched_text
                if not isinstance(el.tag, str) or self._local_tag_name(el) in self._CANONICAL_EXCLUDED_TAGS:
                    return False
                if el.text and el.text == search_text:
                    if current_occurrence == occurrence_index:
                        matched_el = el
                        matched_text = (el, el, False)
                        return True
                    current_occurrence += 1
                for child in el:
                    if _walk_canonical_anchor(child):
                        return True
                    if child.tail and child.tail == search_text:
                        if current_occurrence == occurrence_index:
                            matched_el = el
                            matched_text = (el, child, True)
                            return True
                        current_occurrence += 1
                return False

            if _walk_canonical_anchor(tree) and matched_el is not None:
                if word_level and matched_text is not None:
                    owner, carrier, is_tail = matched_text
                    word_xpath = self._build_word_offset_xpath(
                        owner, carrier, is_tail, search_text, offset_in_string,
                        target_item['spine_index'], through_inline=inline_words)
                    if word_xpath:
                        return word_xpath
                return self._build_crengine_safe_text_xpath(
                    matched_el,
                    target_item['spine_index'],
                    target_item['content']
                )

            logger.warning(f"⚠️ Hybrid Anchor mapping failed for '{search_text}'. Falling back to BS4 structural path.")

            # Build KOReader-compatible strictly positional XPath using BS4 (Fallback)
            path_segments = []
            curr = target_tag
            anchored = False
            anchor_tag = None

            while curr and curr.name != '[document]':
                if curr.name == 'body':
                    path_segments.append("body")
                    break

                # Fragile tags are skipped only below the anchor; above it they wrap blocks and CREngine keeps them.
                if curr.name in self.CRENGINE_FRAGILE_INLINE_TAGS and not anchored:
                    curr = curr.parent
                    continue
                if not anchored:
                    anchor_tag = curr
                anchored = True

                index = 1
                sibling = curr.previous_sibling
                while sibling:
                    if isinstance(sibling, Tag) and sibling.name == curr.name:
                        index += 1
                    sibling = sibling.previous_sibling

                path_segments.append(f"{curr.name}[{index}]")
                curr = curr.parent

            # Ensure the path starts with body
            if not path_segments or path_segments[-1] != 'body':
                path_segments.append('body')

            xpath = "/".join(reversed(path_segments))
            if xpath == "body":
                return self._build_sentence_level_chapter_fallback_xpath(
                    target_item['content'],
                    target_item['spine_index']
                )
            climbed_inline = anchor_tag is not None and anchor_tag is not target_tag
            if (
                climbed_inline
                and self._has_any_direct_text_node(anchor_tag)
                and not self._has_leading_non_empty_direct_text(anchor_tag)
            ):
                return f"/body/DocFragment[{target_item['spine_index']}]/{xpath}.0"
            return f"/body/DocFragment[{target_item['spine_index']}]/{xpath}/text().0"

        except Exception as e:
            logger.error(f"❌ Error generating KOReader XPath: {e}", exc_info=True)
            return None

    def _has_text_content(self, element):
        """Check if element directly contains text (not just in children)."""
        return element.text and element.text.strip() and len(element.text.strip()) > 0

    def _build_xpath(self, element):
        """Build XPath for an element, ensuring proper KOReader format."""
        parts = []
        current = element
        anchored = False

        while current is not None and current.tag not in ['html', 'document']:
            tag_name = self._local_tag_name(current)

            # Fragile tags are skipped only below the anchor; above it they wrap blocks and CREngine keeps them.
            if tag_name in self.CRENGINE_FRAGILE_INLINE_TAGS and not anchored:
                current = current.getparent()
                continue
            anchored = True

            # Get siblings of same tag to determine index
            parent = current.getparent()
            if parent is not None:
                siblings = [s for s in parent if self._local_tag_name(s) == tag_name]
                if len(siblings) > 1:
                    index = siblings.index(current) + 1
                    parts.insert(0, f"{tag_name}[{index}]")
                else:
                    parts.insert(0, tag_name)
            else:
                parts.insert(0, tag_name)
            current = parent

        # Clean up the path
        if parts and parts[0] == 'html':
            parts.pop(0)
        if not parts or parts[0] != 'body':
            parts.insert(0, 'body')

        # If we have no meaningful path, create a default
        if len(parts) <= 1:  # Just 'body' or empty
            parts = ['body', 'p[1]']

        return '/'.join(parts)

    def _iter_docfragment_candidates(self, spine_map, reported_spine_index):
        """
        Yield spine items ordered by proximity to the reported DocFragment index.
        KOReader can report fragment numbers that drift away from the physical
        EPUB spine because of internal chunking, so nearby items are valid
        fallbacks when the reported segment does not resolve cleanly.
        """
        by_index = {item.get("spine_index"): item for item in spine_map}
        seen = set()

        def _get_candidate(index):
            item = by_index.get(index)
            if item is None or index in seen:
                return None
            seen.add(index)
            return item

        exact_item = _get_candidate(reported_spine_index)
        if exact_item is not None:
            yield exact_item

        if not by_index:
            return

        max_distance = max(abs(index - reported_spine_index) for index in by_index.keys())
        for distance in range(1, max_distance + 1):
            previous_item = _get_candidate(reported_spine_index - distance)
            if previous_item is not None:
                yield previous_item

            next_item = _get_candidate(reported_spine_index + distance)
            if next_item is not None:
                yield next_item

    @staticmethod
    def _normalize_ascii_whitespace(text: str) -> str:
        """Collapse ASCII whitespace while preserving Unicode spaces such as U+3000."""
        return re.sub(r'[ \t\r\n\f\v]+', ' ', text).strip(' \t\r\n\f\v')

    @staticmethod
    def _split_xpath_text_node_offset(relative_path: str):
        """Split a KOReader relative xpath into (clean_xpath, text_node_index, char_offset).

        Preserves the 1-based text-node index from ``/text()[N].MMM`` (or ``1`` for
        bare ``/text().MMM`` / ``/text()``) so callers can locate the Nth direct
        text node inside the target element instead of applying ``char_offset``
        from the element start. Returns ``text_node_index = None`` when no
        ``/text()`` segment is present (e.g. element boundary ``p[167].0``).
        """
        if re.search(r'/text\(\)(?!(?:\[[0-9]{1,9}\])?(?:\.[0-9]{1,9})?\Z)', relative_path):
            return relative_path, None, 0
        if re.search(r'\.[0-9]*\.[0-9]{1,9}\Z', relative_path):
            return relative_path, None, 0
        match = re.search(r'(?:/text\(\)(?:\[([0-9]{1,9})\])?)?(?:\.([0-9]{1,9}))?\Z', relative_path)
        if not match or match.start() == len(relative_path):
            return relative_path, None, 0
        suffix = match.group(0)
        has_text_step = '/text()' in suffix
        raw_index = match.group(1)
        if raw_index is not None:
            parsed_index = int(raw_index)
            text_node_index = parsed_index if parsed_index > 0 else None
        elif has_text_step:
            text_node_index = 1
        else:
            text_node_index = None
        offset = int(match.group(2)) if match.group(2) is not None else 0
        clean_xpath = relative_path[:match.start()]
        return clean_xpath, text_node_index, offset

    @staticmethod
    def _split_xpath_char_offset(relative_path: str):
        """Split a KOReader relative xpath into (clean_xpath, char_offset).

        KOReader appends the trailing character offset as ".NNN". It may sit on a
        text node ("/text().5", "/text()[2].5") OR directly on an element when the
        position is at an element boundary ("p[167].0"). All forms must be stripped
        before the path is handed to an XPath engine, otherwise lxml rejects the
        leftover ".0" as an "Invalid expression".
        """
        clean_xpath, _text_node_index, offset = EbookParser._split_xpath_text_node_offset(relative_path)
        return clean_xpath, offset

    def _has_excluded_ancestor_or_self(self, node) -> bool:
        curr = node
        while curr is not None:
            if not isinstance(curr.tag, str) or self._local_tag_name(curr) in self._CANONICAL_EXCLUDED_TAGS:
                return True
            curr = curr.getparent()
        return False

    def _nearest_non_excluded_ancestor(self, node):
        curr = node
        while curr is not None and self._has_excluded_ancestor_or_self(curr):
            curr = curr.getparent()
        return curr

    @staticmethod
    def _append_canonical_text_len(count: int, seen_text: bool, value: Optional[str]):
        stripped = (value or "").strip()
        if not stripped:
            return count, seen_text
        return count + (1 if seen_text else 0) + len(stripped), True

    def _accumulate_canonical_subtree_len(self, element, count: int, seen_text: bool):
        if not isinstance(element.tag, str) or self._local_tag_name(element) in self._CANONICAL_EXCLUDED_TAGS:
            return count, seen_text
        count, seen_text = self._append_canonical_text_len(count, seen_text, element.text)
        for child in element:
            count, seen_text = self._accumulate_canonical_subtree_len(child, count, seen_text)
            count, seen_text = self._append_canonical_text_len(count, seen_text, child.tail)
        return count, seen_text

    @staticmethod
    def _offset_into_direct_text(raw: str, count: int, seen_text: bool, safe_char_offset: int) -> int:
        stripped = raw.strip()
        if not stripped:
            return count
        node_start = count + 1 if seen_text else 0
        if safe_char_offset <= 0:
            return node_start
        leading_ws = len(raw) - len(raw.lstrip())
        return node_start + max(0, min(safe_char_offset - leading_ws, len(stripped)))

    def _canonical_offset_within_element_for_text_node(
        self, target_node, text_node_index: Optional[int], char_offset: int
    ) -> int:
        """Compute canonical character offset within ``target_node`` for ``/text()[N].M``.

        Walks ``target_node`` in canonical ``_canonical_text_of_subtree`` order
        (excluding ``_CANONICAL_EXCLUDED_TAGS`` and comments/PIs) to find the
        ``text_node_index``-th direct text node (matching XPath ``text()``), then
        adds ``char_offset`` adjusted for stripped leading whitespace.
        """
        if self._has_excluded_ancestor_or_self(target_node):
            return 0

        safe_char_offset = max(0, char_offset)
        if text_node_index is None:
            if safe_char_offset > 0 and target_node.text and target_node.text.strip():
                leading_ws = len(target_node.text) - len(target_node.text.lstrip())
                return max(0, safe_char_offset - leading_ws)
            return safe_char_offset

        count = 0
        seen_text = False
        direct_text_seen = 0

        if target_node.text:
            direct_text_seen += 1
            if direct_text_seen == text_node_index:
                return self._offset_into_direct_text(target_node.text, count, seen_text, safe_char_offset)
            count, seen_text = self._append_canonical_text_len(count, seen_text, target_node.text)

        for child in target_node:
            count, seen_text = self._accumulate_canonical_subtree_len(child, count, seen_text)
            if child.tail:
                direct_text_seen += 1
                if direct_text_seen == text_node_index:
                    return self._offset_into_direct_text(child.tail, count, seen_text, safe_char_offset)
                count, seen_text = self._append_canonical_text_len(count, seen_text, child.tail)

        return min(safe_char_offset, count) if direct_text_seen == 0 else count

    def _resolve_xpath_target_node(self, filename, spine_map, reported_spine_index, clean_xpath):
        """
        Resolve the XPath against the reported DocFragment first, then against
        nearby spine items when KOReader fragment numbering drifts.
        """
        candidate_items = list(self._iter_docfragment_candidates(spine_map, reported_spine_index))

        def _log_fallback(candidate_item):
            if candidate_item['spine_index'] != reported_spine_index:
                logger.info(
                    "KOReader DocFragment fallback mapped reported DocFragment[%s] to spine %s for '%s'",
                    reported_spine_index,
                    candidate_item['spine_index'],
                    Path(filename).name,
                )

        def _strict_resolve(tree):
            try:
                elements = tree.xpath(clean_xpath)
            except Exception as e:
                logger.debug(f"XPath query failed: {e}")
                elements = []

            if not elements and clean_xpath.startswith('./'):
                try:
                    elements = tree.xpath(clean_xpath[2:])
                except Exception:
                    pass

            if not elements:
                id_match = re.search(r"@id='([^']+)'", clean_xpath)
                if id_match:
                    try:
                        elements = tree.xpath(f"//*[@id='{id_match.group(1)}']")
                    except Exception:
                        pass

            return elements

        for candidate_item in candidate_items:
            tree = html.fromstring(candidate_item['content'])
            elements = _strict_resolve(tree)
            if elements:
                _log_fallback(candidate_item)
                return candidate_item, tree, elements[0]

        simple_path = re.sub(r'\[\d+]', '', clean_xpath)
        if simple_path != clean_xpath:
            for candidate_item in candidate_items:
                tree = html.fromstring(candidate_item['content'])
                try:
                    elements = tree.xpath(simple_path)
                except Exception:
                    elements = []
                if elements:
                    _log_fallback(candidate_item)
                    return candidate_item, tree, elements[0]

        get_persistent_condition_logger().warn(
            logger,
            "xpath_unresolved",
            f"Could not resolve XPath in {filename}: {clean_xpath}",
        )
        return None, None, None

    def resolve_xpath(self, filename, xpath_str):
        """
        RESOLVER:
        Locates the text at a KOReader xpath via the canonical
        ``resolve_xpath_to_index`` offset resolver, then slices the matching
        600-char window out of the same canonical ``full_text``. A raw
        first-occurrence text search (the old approach, kept below as a
        fallback for the rare case ``resolve_xpath_to_index`` can't resolve)
        can land on an earlier copy of the anchor text elsewhere in the book,
        or miss it entirely when inline markup (e.g. an opening quote mark in
        its own ``<span>``) splits it across nodes BeautifulSoup renders
        differently than lxml.
        """
        try:
            logger.debug(f"🔍 Resolving XPath (Hybrid): {xpath_str}")

            index = self.resolve_xpath_to_index(filename, xpath_str)
            if index is not None:
                book_path = self.resolve_book_path(filename)
                full_text, _ = self.extract_text_and_map(book_path)
                start = max(0, index)
                end = min(len(full_text), index + 600)
                return strip_inline_joiner(full_text[start:end])

            match = re.search(r'DocFragment(?:\[(\d+)])?', xpath_str)
            if not match:
                return None

            book_path = self.resolve_book_path(filename)
            full_text, spine_map = self.extract_text_and_map(book_path)
            if match.group(1) is None:
                if len(spine_map) != 1:
                    return None
                spine_index = spine_map[0]["spine_index"]
                relative_path = xpath_str.split("DocFragment", 1)[-1]
            else:
                spine_index = int(match.group(1))
                relative_path = xpath_str.split(f"DocFragment[{spine_index}]")[-1]

            # Parse path and offset. KOReader emits two forms for the trailing
            # character offset: "/text().NNN" (single text node) and
            # "/text()[N].MMM" (Nth text node when inline children split a
            # paragraph's text into multiple nodes). Both must be recognised.
            clean_xpath, target_text_index, target_offset = self._split_xpath_text_node_offset(relative_path)

            if clean_xpath.startswith('/'):
                clean_xpath = '.' + clean_xpath

            target_item, tree, target_node = self._resolve_xpath_target_node(
                filename,
                spine_map,
                spine_index,
                clean_xpath,
            )
            if target_item is None or target_node is None:
                return None
            elements = [target_node]

            



            if not elements:
                logger.warning(f"⚠️ Could not resolve XPath in {filename}: {clean_xpath}")
                return None

            target_node = elements[0]

            # [NEW LOGIC STARTS HERE]
            # Instead of calculating offset via LXML iteration (which drifts),
            # grab the text and FIND it in the spine item content.
            
            # 1. Extract canonical anchor text (excluding <rt>/<rp>/<rtc>/<script>/<style>)
            #    while preserving non-ASCII spaces such as U+3000.
            node_text = self._canonical_text_of_subtree(target_node)
            clean_anchor = self._normalize_ascii_whitespace(node_text)
            if not clean_anchor and (
                target_offset > 0 or target_item['spine_index'] != spine_index
            ):
                return None

            within_elem_offset = self._canonical_offset_within_element_for_text_node(
                target_node, target_text_index, target_offset
            )
            chapter_len = max(0, target_item['end'] - target_item['start'])
            bs4_chapter_text = full_text[target_item['start']:target_item['end']].replace(
                self.INLINE_TEXT_JOINER, " "
            )

            # 2. Find this anchor in the canonical chapter slice
            local_start_index = None
            matched_anchor = clean_anchor
            if clean_anchor:
                candidates = [node_text] if node_text else []
                if clean_anchor not in candidates:
                    candidates.append(clean_anchor)
                for candidate in candidates:
                    first = bs4_chapter_text.find(candidate)
                    if first != -1:
                        local_start_index = first
                        matched_anchor = candidate
                        break

            if local_start_index is not None:
                safe_offset = min(max(within_elem_offset, 0), len(matched_anchor))
                local_pos = min(local_start_index + safe_offset, chapter_len)
                global_index = min(len(full_text), target_item['start'] + local_pos)

                # 3. Return text from the Main Source of Truth (full_text)
                start = max(0, global_index)
                end = min(len(full_text), global_index + 600)
                return strip_inline_joiner(full_text[start:end])

            # Fallback: If unique exact match fails (rare), use canonical LXML offset calculation
            logger.debug("Exact text match failed, falling back to LXML offset calculation")
            offset_target = self._nearest_non_excluded_ancestor(target_node)
            elem_start = self._canonical_offset_of_element(tree, offset_target) if offset_target is not None else None
            if elem_start is not None:
                safe_offset = min(max(within_elem_offset, 0), len(node_text))
                local_pos = min(elem_start + safe_offset, chapter_len)
                global_offset = min(len(full_text), target_item['start'] + local_pos)
                start = max(0, global_offset)
                end = min(len(full_text), global_offset + 500)
                return strip_inline_joiner(full_text[start:end])

            return None

        except Exception as e:
            logger.error(f"❌ Error resolving XPath '{xpath_str}': {e}", exc_info=True)
            return None

    def resolve_xpath_to_index(self, filename, xpath_str, *, raise_on_error=False) -> Optional[int]:
        """
        Resolve KOReader XPath to canonical global character offset.
        Reuses the same hybrid XPath logic as resolve_xpath().
        """
        try:
            logger.debug(f"Resolving XPath->index (Hybrid): {xpath_str}")

            def _find_unique_index(haystack: str, needle: str):
                if not haystack or not needle:
                    return None, 0
                first = haystack.find(needle)
                if first == -1:
                    return None, 0
                second = haystack.find(needle, first + 1)
                if second != -1:
                    return None, 2
                return first, 1

            match = re.search(r'DocFragment(?:\[(\d+)])?', xpath_str)
            if not match:
                return None

            book_path = self.resolve_book_path(filename)
            full_text, spine_map = self.extract_text_and_map(book_path)
            if raise_on_error and not full_text:
                raise ValueError("Unable to extract EPUB text")
            if match.group(1) is None:
                if len(spine_map) != 1:
                    return None
                spine_index = spine_map[0]["spine_index"]
                relative_path = xpath_str.split("DocFragment", 1)[-1]
            else:
                spine_index = int(match.group(1))
                relative_path = xpath_str.split(f"DocFragment[{spine_index}]")[-1]

            clean_xpath, target_text_index, target_offset = self._split_xpath_text_node_offset(relative_path)

            # A locator naming only the DocFragment (Kavita's default ``DocFragment[1].0``) is that chapter's start.
            if not clean_xpath and not target_offset:
                for item in spine_map:
                    if item['spine_index'] == spine_index:
                        return item['start']

            if clean_xpath.startswith('/'):
                clean_xpath = '.' + clean_xpath

            target_item, tree, target_node = self._resolve_xpath_target_node(
                filename,
                spine_map,
                spine_index,
                clean_xpath,
            )
            if target_item is None or target_node is None:
                return None
            bs4_chapter_text = full_text[target_item['start']:target_item['end']].replace(self.INLINE_TEXT_JOINER, " ")

            elements = []
            try:
                elements = tree.xpath(clean_xpath)
            except Exception as e:
                logger.debug(f"XPath query failed: {e}")

            if not elements and clean_xpath.startswith('./'):
                try:
                    elements = tree.xpath(clean_xpath[2:])
                except Exception:
                    pass

            if not elements:
                id_match = re.search(r"@id='([^']+)'", clean_xpath)
                if id_match:
                    try:
                        elements = tree.xpath(f"//*[@id='{id_match.group(1)}']")
                    except Exception:
                        pass

            if not elements:
                simple_path = re.sub(r'\[\d+]', '', clean_xpath)
                try:
                    elements = tree.xpath(simple_path)
                except Exception:
                    pass

            if not elements:
                logger.warning(f"Could not resolve XPath in {filename}: {clean_xpath}")
                return None

            target_node = elements[0]

            node_text = self._canonical_text_of_subtree(target_node)
            clean_anchor = self._normalize_ascii_whitespace(node_text)
            # An empty element-node locator such as ``p[1].0`` still identifies
            # a structural text boundary. Let zero-offset boundaries reach the
            # existing LXML positional fallback; non-zero offsets on a textless
            # node cannot be mapped safely. Additionally, text-anchoring is what
            # validates a drifted DocFragment match, so an empty anchor -- which
            # has no text to validate against -- must only be trusted when the
            # resolver stayed on the reported fragment.
            if not clean_anchor and (
                target_offset > 0 or target_item['spine_index'] != spine_index
            ):
                return None
            within_elem_offset = self._canonical_offset_within_element_for_text_node(
                target_node, target_text_index, target_offset
            )
            chapter_len = max(0, target_item['end'] - target_item['start'])
            chapter_base = target_item['start']
            full_len = len(full_text)

            # Tier: exact unique match in BS4 coordinate space.
            if clean_anchor:
                exact_candidates = [node_text] if node_text else []
                if clean_anchor not in exact_candidates:
                    exact_candidates.append(clean_anchor)
                local_start_index = None
                match_count = 0
                matched_anchor = clean_anchor
                for candidate in exact_candidates:
                    local_start_index, match_count = _find_unique_index(bs4_chapter_text, candidate)
                    if local_start_index is not None:
                        matched_anchor = candidate
                        break
                    if match_count > 1:
                        break
                if local_start_index is not None:
                    safe_offset = min(max(within_elem_offset, 0), len(matched_anchor))
                    local_offset = min(local_start_index + safe_offset, chapter_len)
                    global_offset = min(full_len, chapter_base + local_offset)
                    logger.debug(
                        "XPath->index BS4 fallback tier=exact_unique local_start=%s safe_offset=%s local_offset=%s global_offset=%s",
                        local_start_index,
                        safe_offset,
                        local_offset,
                        global_offset,
                    )
                    return global_offset
                if match_count > 1:
                    logger.debug("XPath->index exact anchor is ambiguous in BS4 chapter text")
                else:
                    logger.debug("XPath->index exact anchor not found in BS4 chapter text")
            else:
                logger.debug("XPath->index clean anchor empty after extraction")

            # Tier: deterministic unique prefix match in BS4 coordinate space.
            if clean_anchor:
                prefix_sources = [node_text] if node_text else []
                if clean_anchor not in prefix_sources:
                    prefix_sources.append(clean_anchor)
                prefix_lengths = [100, 80, 60, 50, 40, 30]
                for source in prefix_sources:
                    for prefix_len in prefix_lengths:
                        if len(source) < prefix_len:
                            continue
                        prefix = source[:prefix_len].strip(' \t\r\n\f\v')
                        if not prefix:
                            continue
                        local_start_index, match_count = _find_unique_index(bs4_chapter_text, prefix)
                        if local_start_index is None:
                            if match_count > 1:
                                logger.debug(
                                    "XPath->index prefix len=%s ambiguous in BS4 chapter text",
                                    prefix_len,
                                )
                            continue

                        safe_offset = min(max(within_elem_offset, 0), len(source))
                        local_offset = min(local_start_index + safe_offset, chapter_len)
                        global_offset = min(full_len, chapter_base + local_offset)
                        logger.debug(
                            "XPath->index BS4 fallback tier=substring_prefix_unique "
                            "prefix_len=%s local_offset=%s global_offset=%s",
                            prefix_len,
                            local_offset,
                            global_offset,
                        )
                        return global_offset

            # Tier: deterministic unique normalized match with normalized->raw map.
            if clean_anchor:
                normalized_chapter_text, norm_to_raw = self._normalize_with_map(bs4_chapter_text)
                anchor_for_norm = node_text or clean_anchor
                normalized_anchor = self._normalize(anchor_for_norm)
                normalized_candidates = [normalized_anchor]
                for prefix_len in [100, 80, 60, 50, 40, 30]:
                    if len(normalized_anchor) >= prefix_len:
                        normalized_candidates.append(normalized_anchor[:prefix_len])

                seen_candidates = set()
                for candidate in normalized_candidates:
                    if not candidate or candidate in seen_candidates:
                        continue
                    seen_candidates.add(candidate)

                    norm_index, match_count = _find_unique_index(normalized_chapter_text, candidate)
                    if norm_index is None:
                        if match_count > 1:
                            logger.debug(
                                "XPath->index normalized candidate len=%s ambiguous in normalized chapter text",
                                len(candidate),
                            )
                        continue
                    if norm_index >= len(norm_to_raw):
                        continue

                    leading_non_alnum = next((i for i, ch in enumerate(anchor_for_norm) if ch.isalnum()), 0)
                    safe_offset = min(max(within_elem_offset, 0), len(anchor_for_norm))
                    local_offset = min(max(0, norm_to_raw[norm_index] - leading_non_alnum) + safe_offset, chapter_len)
                    global_offset = min(full_len, chapter_base + local_offset)
                    logger.debug(
                        "XPath->index BS4 fallback tier=normalized_unique candidate_len=%s norm_index=%s local_offset=%s global_offset=%s",
                        len(candidate),
                        norm_index,
                        local_offset,
                        global_offset,
                    )
                    return global_offset

            # Tier: LXML-based position fallback (last resort when text-matching fails).
            # Mirrors the fallback in resolve_xpath(). Less precise than text-anchoring
            # but still produces an "xpath"-sourced offset, which is high-confidence.
            offset_target = self._nearest_non_excluded_ancestor(target_node)
            elem_start = self._canonical_offset_of_element(tree, offset_target) if offset_target is not None else None
            if elem_start is not None:
                safe_offset = min(max(within_elem_offset, 0), len(node_text))
                local_offset = min(elem_start + safe_offset, chapter_len)
                global_offset = min(full_len, chapter_base + local_offset)
                logger.debug(
                    "XPath->index tier=lxml_position_fallback local_offset=%s global_offset=%s",
                    local_offset,
                    global_offset,
                )
                return global_offset

            logger.debug("XPath->index BS4 fallback failed deterministically; returning None")
            return None

        except Exception as e:
            logger.error(f"Error resolving XPath->index '{xpath_str}': {e}", exc_info=True)
            if raise_on_error:
                raise
            return None

    def _parse_cfi_components(self, cfi):
        """
        Parse CFI into (spine_step, element_steps, char_offset).
        Falls back for minimal CFIs like `epubcfi(/6/26!/:0)` that the library rejects.
        """
        try:
            parsed_cfi = epubcfi.parse(cfi)
            # epubcfi.parse() may return:
            # - Path (point CFI): has .steps/.offset
            # - PathRange (range CFI): has .parent/.start/.end
            # We normalize both to a "combined" start-path step list.
            if hasattr(parsed_cfi, "steps"):
                combined_steps = list(parsed_cfi.steps)
                parsed_offset = parsed_cfi.offset.value if getattr(parsed_cfi, "offset", None) else 0
            elif hasattr(parsed_cfi, "parent") and hasattr(parsed_cfi, "start"):
                parent_steps = list(getattr(parsed_cfi.parent, "steps", []) or [])
                start_steps = list(getattr(parsed_cfi.start, "steps", []) or [])
                combined_steps = parent_steps + start_steps
                start_offset = getattr(parsed_cfi.start, "offset", None)
                parsed_offset = start_offset.value if start_offset else 0
            else:
                raise ValueError(f"Unsupported parsed CFI type: {type(parsed_cfi).__name__}")

            spine_step = None
            element_steps = []

            redirect_idx = next(
                (i for i, step in enumerate(combined_steps) if step.__class__.__name__ == "Redirect"),
                None
            )

            if redirect_idx is not None:
                package_steps = [step for step in combined_steps[:redirect_idx] if hasattr(step, "index")]
                # The package marker is the leading `/6` (spine container); the spine item
                # is the last package step before the redirect. Identify it positionally so
                # CFIs whose spine step is literally 6 (e.g. `/6/6!/...`) parse correctly.
                if package_steps:
                    spine_step = int(package_steps[-1].index)
                element_steps = [step for step in combined_steps[redirect_idx + 1:] if hasattr(step, "index")]
            else:
                indexed_steps = [step for step in combined_steps if hasattr(step, "index")]
                # No redirect: skip a single leading `/6` package marker (by position, not
                # value-loop) so a spine item that is itself 6 is not discarded.
                if indexed_steps and indexed_steps[0].index == 6 and len(indexed_steps) >= 2:
                    spine_step = int(indexed_steps[1].index)
                    element_steps = list(indexed_steps[2:])
                elif indexed_steps:
                    spine_step = int(indexed_steps[0].index)
                    element_steps = list(indexed_steps[1:])

            char_offset = int(parsed_offset or 0)
            return spine_step, element_steps, char_offset
        except Exception as parse_err:
            fallback = re.match(
                r'^\s*epubcfi\(\s*/6/(\d+)(?:\[[^\]]*\])?!(?:/[^:)]*)?(?::(\d+))?\s*\)\s*$',
                str(cfi or "")
            )
            if not fallback:
                raise parse_err
            spine_step = int(fallback.group(1))
            char_offset = int(fallback.group(2) or 0)
            logger.debug(f"CFI fallback parser engaged for '{cfi}' (spine_step={spine_step}, offset={char_offset})")
            return spine_step, [], char_offset

    def get_text_around_cfi(self, filename, cfi, context=50):
        """
        Returns a text fragment of length 2*context centered on the position indicated by the CFI.

        Locates the position via the canonical ``resolve_cfi_to_index`` offset
        resolver (document-order placement via ``_canonical_offset_of_element``
        when the element's anchor text is missing from the BS4 chapter text or
        repeated), then slices the centered window out of the same canonical
        ``full_text``. Falls back to the raw CFI-walk-and-search below only when
        ``resolve_cfi_to_index`` can't resolve a position.

        Example supported CFI: epubcfi(/6/16[chapter_6]!/4/2[book-columns]/2[book-inner]/268/4/2[kobo.134.3]/1:11)
        """
        if not is_epub_cfi(cfi):
            logger.debug("Skipping CFI text lookup for non-CFI locator: %.120s", str(cfi))
            return None
        try:
            index = self.resolve_cfi_to_index(filename, cfi)
            if index is not None:
                book_path = self.resolve_book_path(filename)
                full_text, _ = self.extract_text_and_map(book_path)
                start_pos = max(0, index - context)
                end_pos = min(len(full_text), index + context)
                snippet = strip_inline_joiner(full_text[start_pos:end_pos])
                logger.info(f"Snippet extracted: {snippet[:30]}...")
                return snippet

            spine_step, element_steps, char_offset = self._parse_cfi_components(cfi)

            if not spine_step:
                logger.error(f"❌ Could not extract spine step from CFI: '{cfi}'")
                return None

            # Load the EPUB and find the spine item
            book_path = self.resolve_book_path(filename)
            full_text, spine_map = self.extract_text_and_map(book_path)

            # Calculate spine index (CFI spine steps are 2x the actual index)
            cfi_spine_index = spine_step // 2
            spine_index = cfi_spine_index
            item = next((sp for sp in spine_map if sp.get('spine_index') == cfi_spine_index), None)
            if not item:
                logger.error(f"❌ Spine index {spine_index} out of range for CFI '{cfi}'")
                return None


            # Parse the HTML content with lxml for precise navigation
            tree = html.fromstring(item['content'])

            # Follow the CFI path precisely through the DOM
            logger.debug(f"Following CFI path with {len(element_steps)} steps")

            current_element, text_step_index = self._walk_cfi_steps(tree, element_steps)
            local_offset = self._canonical_offset_in_element(
                tree, current_element, text_step_index, char_offset
            )
            if local_offset is None:
                local_offset = char_offset

            chapter_len = max(0, item['end'] - item['start']) if 'end' in item else len(self._canonical_text_of_subtree(tree))
            local_offset = min(max(0, local_offset), chapter_len)

            # Calculate global position
            global_offset = item['start'] + local_offset

            # Extract context
            start_pos = max(0, global_offset - context)
            end_pos = min(len(full_text), global_offset + context)

            snippet = strip_inline_joiner(full_text[start_pos:end_pos])
            logger.info(f"Snippet extracted: {snippet[:30]}...")
            return snippet

        except Exception as e:
            logger.error(f"❌ Error using epubcfi library for '{cfi}': {e}", exc_info=True)
            return None

    _CANONICAL_EXCLUDED_TAGS = frozenset({"script", "style", "template", "head", "rt", "rp", "rtc"})

    def _canonical_offset_of_element(self, root, target) -> Optional[int]:
        """Local offset in a spine item's canonical text where ``target``'s
        text begins, or ``None`` if ``target`` is not under ``root``.

        Walks the lxml tree in document order with ``extract_text_and_map``'s
        rules: each text node stripped and dropped if empty, one space between
        survivors, and no text from comments, processing instructions or
        ``<script>``/``<style>``/``<template>``/``<head>``/``<rt>``/``<rp>`` (the same
        exclusions ``ebook_dom_map.content_string_nodes`` applies).
        """
        count = 0
        seen_text = False

        def add(value: Optional[str]) -> None:
            nonlocal count, seen_text
            stripped = (value or "").strip()
            if stripped:
                if seen_text:
                    count += 1
                count += len(stripped)
                seen_text = True

        def walk(element) -> bool:
            if element is target:
                return True
            if isinstance(element.tag, str) and self._local_tag_name(element) not in self._CANONICAL_EXCLUDED_TAGS:
                add(element.text)
                for child in element:
                    if walk(child):
                        return True
                    add(child.tail)
            return False

        if not walk(root):
            return None
        return count + 1 if seen_text else 0

    @staticmethod
    def _extract_cfi_assertion_id(assertion: Optional[str]) -> Optional[str]:
        """Extract the bare XML ID from an EPUB CFI 1.1 assertion, stripping ``;param=val`` and unescaping ``^``."""
        if not assertion:
            return None
        chars = []
        i = 0
        n = len(assertion)
        while i < n:
            ch = assertion[i]
            if ch == '^' and i + 1 < n:
                chars.append(assertion[i + 1])
                i += 2
                continue
            if ch == ';':
                break
            chars.append(ch)
            i += 1
        result = "".join(chars)
        return result or None

    def _canonical_text_of_subtree(self, root) -> str:
        """Extract canonical text from an lxml subtree using extract_text_and_map exclusions."""
        if self._has_excluded_ancestor_or_self(root):
            return ""
        parts = []

        def walk(element) -> None:
            if not isinstance(element.tag, str) or self._local_tag_name(element) in self._CANONICAL_EXCLUDED_TAGS:
                return
            if element.text and element.text.strip():
                parts.append(element.text.strip())
            for child in element:
                walk(child)
                if child.tail and child.tail.strip():
                    parts.append(child.tail.strip())

        walk(root)
        return " ".join(parts)

    def _walk_cfi_steps(self, tree, element_steps):
        """Walk EPUB CFI element steps on an lxml tree using exact @id assertions."""
        current_element = tree
        text_step_index = None

        for step in element_steps:
            if not hasattr(step, 'index'):
                continue
            step_index = step.index
            assertion_id = self._extract_cfi_assertion_id(getattr(step, 'assertion', None))

            if step_index % 2 == 0:
                element_index = (step_index // 2) - 1
                children = [child for child in current_element if isinstance(child.tag, str)]
                chosen = children[element_index] if 0 <= element_index < len(children) else None

                if assertion_id:
                    if chosen is not None and chosen.get('id') == assertion_id:
                        current_element = chosen
                        continue
                    direct_matches = current_element.xpath("./*[@id = $aid]", aid=assertion_id)
                    if direct_matches:
                        current_element = direct_matches[0]
                        continue
                    exact_matches = current_element.xpath(".//*[@id = $aid]", aid=assertion_id)
                    if exact_matches:
                        current_element = exact_matches[0]
                        continue

                if chosen is not None:
                    current_element = chosen
                else:
                    break
            else:
                text_step_index = step_index
                break

        return current_element, text_step_index

    def _canonical_offset_in_element(
        self,
        root,
        target,
        text_step_index: Optional[int],
        utf16_offset: int,
    ) -> Optional[int]:
        """Local canonical offset for a CFI landing on ``target`` (optionally at
        odd ``text_step_index`` and UTF-16 ``utf16_offset``)."""
        if target is None:
            return None

        count = 0
        seen_text = False

        def add(value: Optional[str]) -> None:
            nonlocal count, seen_text
            stripped = (value or "").strip()
            if stripped:
                if seen_text:
                    count += 1
                count += len(stripped)
                seen_text = True

        def walk_until(element) -> bool:
            if element is target:
                return True
            if isinstance(element.tag, str) and self._local_tag_name(element) not in self._CANONICAL_EXCLUDED_TAGS:
                add(element.text)
                for child in element:
                    if walk_until(child):
                        return True
                    add(child.tail)
            return False

        if not walk_until(root):
            return None

        if text_step_index is None:
            base = count + 1 if seen_text else 0
            if utf16_offset <= 0:
                return base
            raw_text = target.text or ""
            if raw_text.strip():
                py_off = self._utf16_offset_to_py_index(raw_text, utf16_offset)
                leading_ws = len(raw_text) - len(raw_text.lstrip())
                return base + max(0, min(py_off - leading_ws, len(raw_text.strip())))
            return base + utf16_offset

        # Odd step: slot 0 is before the 1st element child, slot k is after the k-th element child.
        slot = text_step_index // 2
        if not isinstance(target.tag, str) or self._local_tag_name(target) in self._CANONICAL_EXCLUDED_TAGS:
            return count

        def walk_full(element) -> None:
            if not isinstance(element.tag, str) or self._local_tag_name(element) in self._CANONICAL_EXCLUDED_TAGS:
                return
            add(element.text)
            for c in element:
                walk_full(c)
                add(c.tail)

        # Partition target's direct children into logical text slots while preserving
        # comment/PI-separated sub-chunks so canonical offset matches extract_text_and_map().
        chunks = []
        current_chunk = [target.text] if target.text else []
        elem_children = []
        for child in target:
            if isinstance(child.tag, str):
                chunks.append(current_chunk)
                elem_children.append(child)
                current_chunk = [child.tail] if child.tail else []
            else:
                if child.tail:
                    current_chunk.append(child.tail)
        chunks.append(current_chunk)

        if slot < 0 or slot >= len(chunks):
            return count + 1 if seen_text else 0

        # Accumulate everything strictly before the target chunk slot.
        for k in range(slot):
            for sub in chunks[k]:
                add(sub)
            walk_full(elem_children[k])

        slot_subs = chunks[slot]
        if not slot_subs:
            return count + 1 if seen_text else 0

        remaining_utf16 = max(0, int(utf16_offset))
        for idx, sub in enumerate(slot_subs):
            sub_utf16_len = len(sub.encode('utf-16-le')) // 2
            is_last = idx == len(slot_subs) - 1
            if remaining_utf16 < sub_utf16_len or is_last:
                stripped_sub = sub.strip()
                if not stripped_sub:
                    add(sub)
                    return count + 1 if seen_text else 0
                py_off = self._utf16_offset_to_py_index(sub, remaining_utf16)
                leading_ws = len(sub) - len(sub.lstrip())
                local_in_stripped = max(0, min(py_off - leading_ws, len(stripped_sub)))
                return (count + 1 if seen_text else 0) + local_in_stripped
            add(sub)
            remaining_utf16 -= sub_utf16_len

        return count + 1 if seen_text else 0

    def resolve_cfi_to_index(self, filename, cfi) -> Optional[int]:
        """
        Resolve CFI to canonical global character offset using exact DOM walking,
        odd text-node steps, UTF-16 code-unit conversion, and leading-whitespace adjustment.
        """
        if not is_epub_cfi(cfi):
            # A reader that stores a Readium JSON locator (or anything else) in the
            # same field used to reach the CFI parser and log an ERROR every cycle.
            logger.debug("Skipping CFI->index for non-CFI locator: %.120s", str(cfi))
            return None
        try:
            spine_step, element_steps, char_offset = self._parse_cfi_components(cfi)
            if not spine_step:
                logger.error(f"Could not extract spine step from CFI: '{cfi}'")
                return None

            book_path = self.resolve_book_path(filename)
            _, spine_map = self.extract_text_and_map(book_path)

            cfi_spine_index = spine_step // 2
            item = next((sp for sp in spine_map if sp.get('spine_index') == cfi_spine_index), None)
            if not item:
                logger.error(f"Spine index {cfi_spine_index} out of range for CFI '{cfi}'")
                return None

            tree = html.fromstring(item['content'])
            current_element, text_step_index = self._walk_cfi_steps(tree, element_steps)
            local_offset = self._canonical_offset_in_element(
                tree, current_element, text_step_index, char_offset
            )
            if local_offset is None:
                local_offset = char_offset

            chapter_len = max(0, item['end'] - item['start']) if 'end' in item else len(self._canonical_text_of_subtree(tree))
            local_offset = min(max(0, local_offset), chapter_len)
            return item['start'] + local_offset

        except Exception as e:
            logger.error(f"Error resolving CFI->index '{cfi}': {e}", exc_info=True)
            return None


def is_epub_cfi(value) -> bool:
    """Whether a stored position string is an EPUB CFI rather than some other locator."""
    return str(value or "").strip().startswith("epubcfi(")


def parse_readium_locator(raw) -> Optional[dict]:
    """Parse a Readium locator into the fields the sync pipeline understands.

    Readium-based readers (the Audiobookshelf mobile apps among them) store a JSON
    locator where CFI-based readers store an ``epubcfi(...)`` string — the same
    field carries either shape. Feeding the JSON to the CFI parser produced a
    per-cycle ``Error resolving CFI->index`` and dropped position resolution to a
    plain percentage.

    Returns ``{'href', 'chapter_progress', 'position', 'cfi', 'total_progression',
    'fragment'}`` with absent fields omitted, or ``None`` when *raw* is not a JSON
    locator (a plain CFI, empty, or anything else).
    """
    if isinstance(raw, dict):
        payload = raw
    else:
        text = str(raw or "").strip()
        if not text.startswith("{"):
            return None
        try:
            payload = json.loads(text)
        except (ValueError, TypeError):
            return None
        if not isinstance(payload, dict):
            return None

    locations = payload.get("locations")
    if not isinstance(locations, dict):
        locations = {}

    def _as_float(value):
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    def _as_int(value):
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    href = str(payload.get("href") or "").strip()
    # Readium calls the in-chapter fraction "progression" and the whole-book one
    # "totalProgression"; the bridge's normalization reads chapter_progress.
    chapter_progress = _as_float(locations.get("progression"))
    total_progression = _as_float(locations.get("totalProgression"))
    position = _as_int(locations.get("position"))
    cfi = str(locations.get("partialCfi") or locations.get("cfi") or "").strip()

    fragment = None
    fragments = locations.get("fragments")
    if isinstance(fragments, list) and fragments:
        first = fragments[0]
        if isinstance(first, str):
            stripped = first.strip()
            if stripped:
                fragment = stripped

    locator = {}
    if href:
        locator["href"] = href
    if chapter_progress is not None:
        locator["chapter_progress"] = chapter_progress
    if total_progression is not None:
        locator["total_progression"] = total_progression
    if position is not None:
        locator["position"] = position
    if is_epub_cfi(cfi):
        locator["cfi"] = cfi
    if fragment is not None:
        locator["fragment"] = fragment

    return locator or None


def build_readium_locator(locator, total_progression=None) -> Optional[str]:
    """Render a locator as a Readium JSON string, or None when it can't be.

    The inverse of :func:`parse_readium_locator`. A Readium-based reader stores
    and restores this shape; handing it an ``epubcfi(...)`` string in the same
    field leaves it with nothing it can resolve. Requires an href — without one
    there is no anchor and the caller should fall back to a CFI.
    """
    href = str(getattr(locator, "href", "") or "").strip()
    if not href:
        return None

    locations = {}

    chapter_progress = getattr(locator, "chapter_progress", None)
    if chapter_progress is not None:
        try:
            locations["progression"] = max(0.0, min(float(chapter_progress), 1.0))
        except (TypeError, ValueError):
            pass

    if total_progression is None:
        total_progression = getattr(locator, "percentage", None)
    if total_progression is not None:
        try:
            locations["totalProgression"] = max(0.0, min(float(total_progression), 1.0))
        except (TypeError, ValueError):
            pass

    css_selector = getattr(locator, "css_selector", None)
    if css_selector:
        locations["cssSelector"] = css_selector

    # Keep the CFI alongside as partialCfi: harmless to Readium, and it means a
    # CFI-capable reader can still resolve the same position.
    cfi = getattr(locator, "cfi", None)
    if is_epub_cfi(cfi):
        locations["partialCfi"] = cfi

    if not locations:
        return None

    # Readium drops the whole locator when href is not a valid URL (#726). The spine
    # href is a decoded path, so "#", "?" and "%" are file-name characters here.
    encoded_href = urllib.parse.quote(href, safe="/!$&'()*+,=@")
    payload = {"href": encoded_href, "type": "application/xhtml+xml", "locations": locations}

    fragment = getattr(locator, "fragment", None)
    if fragment:
        payload["locations"]["fragments"] = [fragment]

    return json.dumps(payload, separators=(",", ":"))


def resolve_ebook_identifiers(
    ebook_parser,
    book,
    booklore_client=None,
    bookorbit_client=None,
    kavita_client=None,
) -> dict:
    """Best-effort {title, author, isbn, asin} for a mapping's ebook.

    Reads the local EPUB first; when no usable identifier or author is found and
    the ebook is library-hosted (BookOrbit/Grimmory/Kavita), downloads the bytes from the
    source and reads the embedded Dublin Core fields. This lets tracker auto-match
    use the book's real ISBN/author even when the file isn't on the bridge's disk
    (the common case for BookOrbit/KOReader ebook-only and ABS-linked mappings).
    Never raises.
    """
    meta = {"title": "", "author": "", "isbn": "", "asin": ""}
    if ebook_parser is None:
        return meta

    filename = getattr(book, "ebook_filename", None)
    if filename:
        try:
            meta = ebook_parser.get_book_metadata(filename) or meta
        except Exception as exc:
            logger.warning("Local EPUB metadata read failed for '%s': %s", filename, exc, exc_info=True)

    # A precise identifier (ISBN/ASIN) from the local read is enough — skip the
    # network round-trip. An author alone is NOT precise: fall through to the
    # library download to fetch the real ISBN, the exact precise-match path this
    # resolver was built for. Auto-match runs once per book so the fetch is bounded,
    # and non-library-hosted books still short-circuit at the source check below.
    if meta.get("isbn") or meta.get("asin"):
        return meta

    source = (getattr(book, "ebook_source", None) or "").strip().lower()
    source_id = getattr(book, "ebook_source_id", None)
    if source == "bookorbit":
        client = bookorbit_client
    elif source == "booklore":
        client = booklore_client
    elif source == "kavita":
        client = kavita_client
    else:
        client = None

    if not client or not source_id or not hasattr(client, "download_book"):
        return meta
    if hasattr(client, "is_configured") and not client.is_configured():
        return meta

    try:
        from src.utils.provider_ebook_files import mapped_ebook_selection
        selection = mapped_ebook_selection(book) if source in {"bookorbit", "booklore", "grimmory"} else {}
        if source == "bookorbit":
            # A read-along primary can exceed the in-memory cap; the local read above already ran (#11376).
            selection["quiet_oversize"] = True
        content = client.download_book(source_id, **selection)
    except Exception as exc:
        logger.warning("Library download for ebook metadata failed (%s/%s): %s", source, source_id, exc, exc_info=True)
        return meta
    if not content:
        return meta

    try:
        byte_meta = ebook_parser.get_book_metadata_from_bytes(filename or "", content)
    except Exception as exc:
        logger.warning("EPUB metadata-from-bytes failed for '%s': %s", filename, exc, exc_info=True)
        return meta

    # Prefer the byte-derived fields, but keep any local title the bytes lacked.
    for key in ("title", "author", "isbn", "asin"):
        if byte_meta.get(key):
            meta[key] = byte_meta[key]
    return meta
