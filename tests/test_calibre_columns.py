"""Tests for reading Calibre custom-column values as collection names."""
import os
import shutil
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from src.services import calibre_columns
from src.services.calibre_columns import calibre_book_uuids, calibre_column_memberships


def build_library(path: Path) -> Path:
    """Create a minimal Calibre metadata.db: #readinglist (tags), #mood (single text),
    #done (bool), #combo (composite). Books 1 and 2 carry values; book 3 has none."""
    db = path / "metadata.db"
    with closing(sqlite3.connect(db)) as conn:
        conn.executescript("""
            CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT, uuid TEXT);
            CREATE TABLE custom_columns (id INTEGER PRIMARY KEY, label TEXT, name TEXT,
                datatype TEXT, is_multiple TEXT, normalized INTEGER);
            INSERT INTO books (id, title, uuid) VALUES
                (1, 'One', 'UUID-ONE'), (2, 'Two', 'Uuid-Two'), (3, 'Three', 'uuid-three');
            INSERT INTO custom_columns VALUES
                (1, 'readinglist', 'Reading list', 'text', '{}', 1),
                (2, 'mood', 'Mood', 'text', NULL, 1),
                (3, 'done', 'Done', 'bool', NULL, 0),
                (4, 'combo', 'Combo', 'composite', NULL, 0);
            CREATE TABLE custom_column_1 (id INTEGER PRIMARY KEY, value TEXT);
            CREATE TABLE books_custom_column_1_link (id INTEGER PRIMARY KEY, book INTEGER, value INTEGER);
            INSERT INTO custom_column_1 VALUES (1, 'Next'), (2, 'Favourites');
            INSERT INTO books_custom_column_1_link (book, value) VALUES (1, 2), (1, 1), (2, 1);
            CREATE TABLE custom_column_2 (id INTEGER PRIMARY KEY, value TEXT);
            CREATE TABLE books_custom_column_2_link (id INTEGER PRIMARY KEY, book INTEGER, value INTEGER);
            INSERT INTO custom_column_2 VALUES (1, 'Next'), (2, 'Cozy');
            INSERT INTO books_custom_column_2_link (book, value) VALUES (2, 2), (1, 1);
            CREATE TABLE custom_column_3 (id INTEGER PRIMARY KEY, book INTEGER, value BOOL);
            INSERT INTO custom_column_3 (book, value) VALUES (1, 1);
        """)
        conn.commit()
    return db


class TestCalibreColumnMemberships(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="calibre_cols_"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.db = build_library(self.dir)
        patcher = patch.dict(os.environ, {"CALIBRE_LIBRARY_PATH": str(self.dir)})
        patcher.start()
        self.addCleanup(patcher.stop)
        calibre_columns._cache.clear()
        self.addCleanup(calibre_columns._cache.clear)
        calibre_columns._uuid_cache.clear()
        self.addCleanup(calibre_columns._uuid_cache.clear)

    def test_tag_like_column_keeps_link_order(self):
        result = calibre_column_memberships(["readinglist"])
        self.assertEqual(result, {"1": ["Favourites", "Next"], "2": ["Next"]})

    def test_single_value_text_column(self):
        self.assertEqual(calibre_column_memberships(["mood"]), {"1": ["Next"], "2": ["Cozy"]})

    def test_two_columns_merge_and_dedupe(self):
        result = calibre_column_memberships(["readinglist", "mood"])
        self.assertEqual(result["1"], ["Favourites", "Next"])
        self.assertEqual(result["2"], ["Next", "Cozy"])

    def test_label_with_hash_and_uppercase(self):
        self.assertEqual(calibre_column_memberships(["#ReadingList"]),
                         calibre_column_memberships(["readinglist"]))

    def test_unknown_and_unsupported_columns_are_skipped(self):
        result = calibre_column_memberships(["nope", "done", "combo", "mood"])
        self.assertEqual(result, {"1": ["Next"], "2": ["Cozy"]})

    def test_missing_db_returns_none(self):
        self.db.unlink()
        self.assertIsNone(calibre_column_memberships(["mood"]))

    def test_cache_reused_when_unchanged_and_refreshed_after_edit(self):
        first = calibre_column_memberships(["mood"])
        with patch.object(calibre_columns, "_read_memberships") as reader:
            self.assertIs(calibre_column_memberships(["mood"]), first)
            reader.assert_not_called()
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("INSERT INTO books_custom_column_2_link (book, value) VALUES (3, 2)")
            conn.commit()
        stat = self.db.stat()
        os.utime(self.db, ns=(stat.st_atime_ns, stat.st_mtime_ns + 5_000_000_000))
        self.assertEqual(calibre_column_memberships(["mood"])["3"], ["Cozy"])

    def test_enumeration_and_series_columns(self):
        with closing(sqlite3.connect(self.db)) as conn:
            conn.executescript("""
                INSERT INTO custom_columns VALUES (5, 'shelf', 'Shelf', 'enumeration', NULL, 1),
                                                  (6, 'arc', 'Arc', 'series', NULL, 1);
                CREATE TABLE custom_column_5 (id INTEGER PRIMARY KEY, value TEXT);
                CREATE TABLE books_custom_column_5_link (id INTEGER PRIMARY KEY, book INTEGER, value INTEGER);
                INSERT INTO custom_column_5 VALUES (1, 'Owned');
                INSERT INTO books_custom_column_5_link (book, value) VALUES (3, 1);
                CREATE TABLE custom_column_6 (id INTEGER PRIMARY KEY, value TEXT);
                CREATE TABLE books_custom_column_6_link (id INTEGER PRIMARY KEY, book INTEGER, value INTEGER, extra REAL);
                INSERT INTO custom_column_6 VALUES (1, 'First Arc');
                INSERT INTO books_custom_column_6_link (book, value, extra) VALUES (3, 1, 1.0);
            """)
            conn.commit()
        self.assertEqual(calibre_column_memberships(["shelf", "arc"]), {"3": ["Owned", "First Arc"]})

    def test_library_path_with_hash_sign(self):
        hashed = self.dir / "Library #2"
        hashed.mkdir()
        build_library(hashed)
        with patch.dict(os.environ, {"CALIBRE_LIBRARY_PATH": str(hashed)}):
            self.assertEqual(calibre_column_memberships(["mood"]), {"1": ["Next"], "2": ["Cozy"]})

    def test_outage_serves_last_good_read(self):
        first = calibre_column_memberships(["mood"])
        with patch.object(calibre_columns, "_read_memberships", side_effect=sqlite3.OperationalError("locked")):
            os.utime(self.db, ns=(0, self.db.stat().st_mtime_ns + 5_000_000_000))
            self.assertEqual(calibre_column_memberships(["mood"]), first)
        with patch.object(calibre_columns, "_library_state", side_effect=FileNotFoundError("wal gone")):
            self.assertEqual(calibre_column_memberships(["mood"]), first)
        self.db.unlink()
        self.assertEqual(calibre_column_memberships(["mood"]), first)

    def test_first_read_failure_returns_none(self):
        with patch.object(calibre_columns, "_read_memberships", side_effect=sqlite3.DatabaseError("corrupt")):
            self.assertIsNone(calibre_column_memberships(["mood"]))


    def test_uuids_lower_cased_by_book_id(self):
        self.assertEqual(calibre_book_uuids(), {"1": "uuid-one", "2": "uuid-two", "3": "uuid-three"})

    def test_null_and_blank_uuids_skipped(self):
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("UPDATE books SET uuid = NULL WHERE id = 1")
            conn.execute("UPDATE books SET uuid = '  ' WHERE id = 2")
            conn.commit()
        self.assertEqual(calibre_book_uuids(), {"3": "uuid-three"})

    def test_last_good_read_served_when_library_disappears(self):
        first = calibre_book_uuids()
        self.db.unlink()
        self.assertEqual(calibre_book_uuids(), first)

    def test_none_without_library_or_cache(self):
        self.db.unlink()
        self.assertIsNone(calibre_book_uuids())


if __name__ == "__main__":
    unittest.main()
