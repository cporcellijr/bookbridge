"""Alignment maps are stored compressed, and deleted books leave no maps behind.

On one install 162 maps took 574 MB and 60 maps of deleted books another 300 MB;
the copy-of-live rehearsal of this migration took the file from 1013 MB to 197 MB.
"""

import json
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest.mock import patch

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config

from src.db.database_service import DatabaseService
from src.db.models import Book, BookAlignment, BookAlignmentBackup

ROOT = Path(__file__).resolve().parents[1]
HEAD = "a9d4c7e2b6f1"
PREVIOUS = "d2a6f1c8e3b4"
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


@pytest.mark.real_database_migrations
class TestCompressAlignmentMapsMigration(unittest.TestCase):
    """Real alembic runs: the conversion and VACUUM use the migration-managed transaction."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.path = Path(self.temp_dir) / "m.db"
        self.cfg = Config(str(ROOT / "alembic.ini"))
        self.cfg.set_main_option("script_location", str(ROOT / "alembic"))
        self.cfg.set_main_option("sqlalchemy.url", f"sqlite:///{self.path.as_posix()}")
        self.engine = sa.create_engine(f"sqlite:///{self.path.as_posix()}")
        command.upgrade(self.cfg, PREVIOUS)
        with self.engine.begin() as conn:
            for abs_id in ("kept", "kept2"):
                conn.execute(sa.text("INSERT INTO books (abs_id, abs_title, status) VALUES (:id, 'Book', 'active')"),
                             {"id": abs_id})
            for table in ("book_alignments", "book_alignment_backups"):
                for abs_id in ("kept", "kept2", "gone"):
                    conn.execute(sa.text(f"INSERT INTO {table} (abs_id, alignment_map_json) VALUES (:id, :m)"),
                                 {"id": abs_id, "m": _MAP})

    def tearDown(self):
        self.engine.dispose()
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def _rows(self, table):
        with self.engine.connect() as conn:
            return conn.execute(sa.text(
                f"SELECT abs_id, typeof(alignment_map_json), alignment_map_json FROM {table} ORDER BY abs_id")).all()

    def test_upgrade_drops_orphans_compresses_and_compacts(self):
        command.upgrade(self.cfg, "head")
        for table in ("book_alignments", "book_alignment_backups"):
            rows = self._rows(table)
            self.assertEqual([(r[0], r[1]) for r in rows], [("kept", "blob"), ("kept2", "blob")])
            self.assertEqual(zlib.decompress(rows[0][2]).decode(), _MAP)
        with self.engine.connect() as conn:
            self.assertEqual(conn.execute(sa.text("PRAGMA freelist_count")).scalar(), 0)  # VACUUM ran

    def test_a_failure_while_compressing_keeps_startup_and_readable_maps(self):
        real = zlib.compress
        calls = []

        def compress(data, level=-1):
            calls.append(1)
            if len(calls) > 1:
                raise sqlite3.OperationalError("database or disk is full")
            return real(data, level)

        with patch("zlib.compress", side_effect=compress):
            command.upgrade(self.cfg, "head")
        with self.engine.connect() as conn:
            self.assertEqual(conn.execute(sa.text("SELECT version_num FROM alembic_version")).scalar(), HEAD)
        rows = self._rows("book_alignments")
        self.assertEqual([r[1] for r in rows], ["blob", "text"])
        self.assertEqual([r[0] for r in rows], ["kept", "kept2"])
        db = DatabaseService(str(self.path))
        try:
            with db.get_session() as session:
                for abs_id in ("kept", "kept2"):
                    self.assertEqual(session.get(BookAlignment, abs_id).alignment_map_json, _MAP)
        finally:
            db.db_manager.close()

    def test_a_failure_while_removing_orphans_keeps_startup_and_compresses_the_rest(self):
        # A full disk during the orphan DELETE used to fail the migration, and start.sh refused to start.
        with self.engine.begin() as conn:
            conn.execute(sa.text("CREATE TRIGGER no_delete BEFORE DELETE ON book_alignment_backups "
                                 "BEGIN SELECT RAISE(FAIL, 'database or disk is full'); END"))
        command.upgrade(self.cfg, "head")
        with self.engine.connect() as conn:
            self.assertEqual(conn.execute(sa.text("SELECT version_num FROM alembic_version")).scalar(), HEAD)
        self.assertEqual([(r[0], r[1]) for r in self._rows("book_alignments")],
                         [("kept", "blob"), ("kept2", "blob")])
        self.assertEqual([(r[0], r[1]) for r in self._rows("book_alignment_backups")],
                         [("gone", "blob"), ("kept", "blob"), ("kept2", "blob")])

    def test_the_start_sh_run_shows_what_the_migration_did(self):
        # start.sh runs alembic in a fresh process with no logging set up; its lines were discarded.
        self.engine.dispose()
        script = ("import sys\nfrom alembic import command\nfrom alembic.config import Config\n"
                  "cfg = Config(sys.argv[1])\ncfg.set_main_option('script_location', sys.argv[2])\n"
                  "cfg.set_main_option('sqlalchemy.url', sys.argv[3])\ncommand.upgrade(cfg, 'head')\n")
        result = subprocess.run(
            [sys.executable, "-c", script, str(ROOT / "alembic.ini"), str(ROOT / "alembic"),
             f"sqlite:///{self.path.as_posix()}"],
            cwd=ROOT, capture_output=True, text=True, encoding="utf-8", timeout=120)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Alignment maps: book_alignments removed 1 without a book", result.stderr)
        self.assertIn("Alignment maps: book_alignments compressed 2", result.stderr)

    def test_downgrade_restores_plain_text_and_upgrade_again_is_clean(self):
        command.upgrade(self.cfg, "head")
        command.downgrade(self.cfg, PREVIOUS)
        for table in ("book_alignments", "book_alignment_backups"):
            self.assertEqual([(r[0], r[1], r[2]) for r in self._rows(table)],
                             [("kept", "text", _MAP), ("kept2", "text", _MAP)])
        command.upgrade(self.cfg, "head")
        self.assertEqual([r[1] for r in self._rows("book_alignments")], ["blob", "blob"])


def test_the_healthcheck_waits_out_a_long_first_start():
    # The map migration took ~3 min on a 1 GB database; a restart mid-VACUUM starts it over.
    period = re.search(r"--start-period=(\d+)([sm])", (ROOT / "Dockerfile").read_text(encoding="utf-8"))
    seconds = int(period.group(1)) * (60 if period.group(2) == "m" else 1)
    assert seconds >= 15 * 60


if __name__ == "__main__":
    unittest.main()
