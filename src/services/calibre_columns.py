"""Read Calibre custom-column values per book, for KOReader collections.

Only normalized text/enumeration/series columns carry named values worth turning
into collection names; other datatypes are skipped with a persistent warning.
"""
import logging
import sqlite3
import threading
from contextlib import closing
from pathlib import Path
from typing import Iterable, Optional

from src.services.cwa_checksum_resolver import _metadata_db_path
from src.utils.local_ebook_metadata import _library_state
from src.utils.logging_utils import get_persistent_condition_logger

logger = logging.getLogger(__name__)

_SUPPORTED_DATATYPES = {"text", "enumeration", "series"}

_cache_lock = threading.Lock()
# labels -> (db path, db state, memberships). The last good read is also served while the
# library can't be read, so an outage doesn't change the manifest and empty the reader's collections.
_cache: dict[tuple, tuple] = {}


def _normalize_labels(labels: Iterable[str]) -> tuple[str, ...]:
    """Lower-case labels without '#', de-duplicated, order kept."""
    seen: dict[str, None] = {}
    for label in labels:
        clean = str(label or "").strip().lstrip("#").strip().lower()
        if clean:
            seen.setdefault(clean)
    return tuple(seen)


def _read_memberships(db_path: Path, labels: tuple[str, ...]) -> dict[str, list[str]]:
    """Query metadata.db read-only for the book id -> value names of the labels."""
    memberships: dict[str, list[str]] = {}
    with closing(sqlite3.connect(f"{db_path.absolute().as_uri()}?mode=ro", uri=True, timeout=5)) as conn:
        columns = {
            row[0]: row[1:]
            for row in conn.execute("SELECT label, id, datatype, normalized FROM custom_columns")
        }
        for label in labels:
            key = f"calibre_column_skipped:{label}"
            column = columns.get(label)
            if column is None:
                get_persistent_condition_logger().warn(
                    logger, key, "Calibre collections: no custom column with label '%s'", label)
                continue
            column_id, datatype, normalized = column
            if datatype not in _SUPPORTED_DATATYPES or not normalized:
                get_persistent_condition_logger().warn(
                    logger, key,
                    "Calibre collections: column '%s' has datatype '%s' which cannot name collections; skipped",
                    label, datatype)
                continue
            get_persistent_condition_logger().resolve(
                logger, key, "Calibre collections: column '%s' is usable again", label)
            rows = conn.execute(
                f"SELECT l.book, v.value FROM books_custom_column_{int(column_id)}_link l "
                f"JOIN custom_column_{int(column_id)} v ON v.id = l.value ORDER BY l.book, l.id"
            )
            for book_id, value in rows:
                names = memberships.setdefault(str(book_id), [])
                name = str(value or "").strip()
                if name and name not in names:
                    names.append(name)
    return memberships


def calibre_column_memberships(
    labels: Iterable[str], library_dirs: Iterable[Path] = (),
) -> Optional[dict[str, list[str]]]:
    """Map Calibre book id -> ordered, de-duplicated values across the labelled columns.

    Labels may carry a leading '#' and any case. When metadata.db is missing or
    unreadable, returns the last good read for these labels, or None if there is none.
    """
    wanted = _normalize_labels(labels)
    conditions = get_persistent_condition_logger()
    with _cache_lock:
        cached = _cache.get(wanted)
    db_path = _metadata_db_path(library_dirs)
    if db_path is None:
        conditions.warn(logger, "calibre_columns_library", "Calibre collections: no Calibre metadata.db found")
        return cached[2] if cached else None
    try:
        state = _library_state(db_path)
        if cached and state is not None and cached[:2] == (str(db_path), state):
            return cached[2]
        result = _read_memberships(db_path, wanted)
    except (sqlite3.Error, OSError) as e:
        conditions.warn(logger, "calibre_columns_library",
                        "Calibre collections: could not read %s: %s", db_path, e, exc_info=True)
        return cached[2] if cached else None
    conditions.resolve(logger, "calibre_columns_library", "Calibre collections: %s is readable again", db_path)
    with _cache_lock:
        _cache[wanted] = (str(db_path), state, result)
    return result


_uuid_cache: dict[str, tuple] = {}  # "uuids" -> (db path, db state, {calibre id: uuid}); last good read, like _cache


def calibre_book_uuids(library_dirs: Iterable[Path] = ()) -> Optional[dict[str, str]]:
    """Map Calibre book id -> lower-cased uuid, or the last good read when metadata.db is unreadable."""
    with _cache_lock:
        cached = _uuid_cache.get("uuids")
    db_path = _metadata_db_path(library_dirs)
    if db_path is None:
        return cached[2] if cached else None
    try:
        state = _library_state(db_path)
        if cached and state is not None and cached[:2] == (str(db_path), state):
            return cached[2]
        with closing(sqlite3.connect(f"{db_path.absolute().as_uri()}?mode=ro", uri=True, timeout=5)) as conn:
            result = {
                str(book_id): str(uuid).strip().lower()
                for book_id, uuid in conn.execute("SELECT id, uuid FROM books")
                if uuid and str(uuid).strip()
            }
    except (sqlite3.Error, OSError) as e:
        logger.warning("Calibre collections: could not read book uuids from %s: %s", db_path, e, exc_info=True)
        return cached[2] if cached else None
    with _cache_lock:
        _uuid_cache["uuids"] = (str(db_path), state, result)
    return result
