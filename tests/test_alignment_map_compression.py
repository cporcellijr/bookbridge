"""Alignment maps are stored compressed, and deleted books leave no maps behind.

On one install 162 maps took 574 MB and 60 maps of deleted books another 300 MB;
the copy-of-live rehearsal of this migration took the file from 1013 MB to 197 MB.
"""

import importlib.util
import json
import shutil
import tempfile
import unittest
import zlib
from pathlib import Path

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from src.db.database_service import DatabaseService
from src.db.models import Book, BookAlignment, BookAlignmentBackup

_MAP = json.dumps([{"char": i * 40, "ts": i * 1.5} for i in range(5000)])


class TestCompressedAlignmentStorage(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db = DatabaseService(str(Path(self.temp_dir) / "maps.db"))
        self.db.save_book(Book(abs_id="b1", abs_title="Book", status="active"))

    def tearDown(self):
        self.db.db_manager.close()
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def _raw(self, table):
        with self.db.db_manager.engine.connect() as conn:
            return conn.execute(sa.text(
                f"SELECT typeof(alignment_map_json), length(alignment_map_json) FROM {table}")).one()

    def test_maps_are_written_compressed_and_read_back_unchanged(self):
        with self.db.get_session() as session:
            session.add(BookAlignment(abs_id="b1", alignment_map_json=_MAP))
            session.add(BookAlignmentBackup(abs_id="b1", alignment_map_json=_MAP))
        for table in ("book_alignments", "book_alignment_backups"):
            kind, size = self._raw(table)
            self.assertEqual(kind, "blob")
            self.assertLess(size, len(_MAP) / 3)
        with self.db.get_session() as session:
            self.assertEqual(session.get(BookAlignment, "b1").alignment_map_json, _MAP)
            self.assertEqual(session.get(BookAlignmentBackup, "b1").alignment_map_json, _MAP)

    def test_a_map_stored_before_compression_still_reads(self):
        with self.db.db_manager.engine.begin() as conn:
            conn.execute(sa.text("INSERT INTO book_alignments (abs_id, alignment_map_json) VALUES ('b1', :m)"),
                         {"m": _MAP})
        with self.db.get_session() as session:
            self.assertEqual(session.get(BookAlignment, "b1").alignment_map_json, _MAP)

    def test_deleting_a_book_removes_its_backup_map(self):
        with self.db.get_session() as session:
            session.add(BookAlignment(abs_id="b1", alignment_map_json=_MAP))
            session.add(BookAlignmentBackup(abs_id="b1", alignment_map_json=_MAP))
        self.assertTrue(self.db.delete_book("b1"))
        with self.db.get_session() as session:
            self.assertIsNone(session.get(BookAlignment, "b1"))
            self.assertIsNone(session.get(BookAlignmentBackup, "b1"))


class TestCompressAlignmentMapsMigration(unittest.TestCase):
    def setUp(self):
        path = Path(__file__).resolve().parents[1] / "alembic/versions/e5b9c3a7d1f8_compress_alignment_maps.py"
        spec = importlib.util.spec_from_file_location("compress_maps_migration", path)
        self.mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.mod)
        self.temp_dir = tempfile.mkdtemp()
        self.engine = sa.create_engine(f"sqlite:///{Path(self.temp_dir) / 'm.db'}")
        with self.engine.begin() as conn:
            conn.execute(sa.text("CREATE TABLE books (abs_id VARCHAR(255) PRIMARY KEY)"))
            for table in ("book_alignments", "book_alignment_backups"):
                conn.execute(sa.text(f"CREATE TABLE {table} (abs_id VARCHAR(255) PRIMARY KEY, "
                                     "alignment_map_json TEXT NOT NULL)"))
                conn.execute(sa.text(f"INSERT INTO {table} VALUES ('kept', :m), ('gone', :m)"), {"m": _MAP})
            conn.execute(sa.text("INSERT INTO books VALUES ('kept')"))

    def tearDown(self):
        self.engine.dispose()
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def _run(self, fn):
        with self.engine.begin() as conn:
            old_op = self.mod.op
            try:
                self.mod.op = Operations(MigrationContext.configure(conn))
                fn()
            finally:
                self.mod.op = old_op

    def _rows(self, table):
        with self.engine.connect() as conn:
            return conn.execute(sa.text(f"SELECT abs_id, alignment_map_json FROM {table}")).all()

    def test_upgrade_drops_maps_of_deleted_books_and_compresses_the_rest(self):
        self._run(self.mod.upgrade)
        for table in ("book_alignments", "book_alignment_backups"):
            rows = self._rows(table)
            self.assertEqual([r[0] for r in rows], ["kept"])
            self.assertIsInstance(rows[0][1], bytes)
            self.assertEqual(zlib.decompress(rows[0][1]).decode(), _MAP)

    def test_upgrade_twice_and_downgrade_restore_plain_text(self):
        self._run(self.mod.upgrade)
        self._run(self.mod.upgrade)
        self._run(self.mod.downgrade)
        for table in ("book_alignments", "book_alignment_backups"):
            self.assertEqual(self._rows(table), [("kept", _MAP)])


if __name__ == "__main__":
    unittest.main()
