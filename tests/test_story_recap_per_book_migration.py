"""Migration for books.story_recap (Story so far, book by book) on temporary SQLite."""

import tempfile
import unittest
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory

pytestmark = pytest.mark.real_database_migrations
ROOT = Path(__file__).resolve().parents[1]
HEAD = "a9d4c7e2b6f1"
PREVIOUS = "a8d4e2f6c1b9"


class TestStoryRecapPerBookMigration(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "migration.db"
        self.cfg = Config(str(ROOT / "alembic.ini"))
        self.cfg.set_main_option("script_location", str(ROOT / "alembic"))
        self.cfg.set_main_option("sqlalchemy.url", f"sqlite:///{self.path.as_posix()}")
        self.engine = sa.create_engine(f"sqlite:///{self.path.as_posix()}")
        self.addCleanup(self.engine.dispose)

    def _columns(self):
        return {col["name"]: col for col in sa.inspect(self.engine).get_columns("books")}

    def test_existing_books_follow_the_default_after_upgrade(self):
        command.upgrade(self.cfg, PREVIOUS)
        values = {"abs_id": "old-book"}
        for col in sa.inspect(self.engine).get_columns("books"):
            if not col["nullable"] and col.get("default") is None and col["name"] not in values:
                values[col["name"]] = 0 if isinstance(col["type"], (sa.Integer, sa.Float, sa.Boolean)) else "x"
        with self.engine.begin() as conn:
            conn.execute(sa.text(
                "INSERT INTO books (" + ", ".join(values) + ") VALUES (" + ", ".join(":" + k for k in values) + ")"
            ), values)
        command.upgrade(self.cfg, "head")
        self.assertTrue(self._columns()["story_recap"]["nullable"])
        with self.engine.connect() as conn:
            value = conn.execute(sa.text("SELECT story_recap FROM books WHERE abs_id='old-book'")).scalar_one()
        self.assertIsNone(value, "no choice made, so the book follows STORY_RECAP_ALL_BOOKS")
        self.assertEqual(ScriptDirectory.from_config(self.cfg).get_heads(), [HEAD])

    def test_downgrade_then_upgrade_is_repeatable(self):
        command.upgrade(self.cfg, "head")
        command.downgrade(self.cfg, PREVIOUS)
        self.assertNotIn("story_recap", self._columns())
        command.upgrade(self.cfg, "head")
        self.assertIn("story_recap", self._columns())
