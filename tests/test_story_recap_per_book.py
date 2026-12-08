"""Story so far, book by book: each book's switch and the default for books nobody has switched.

``books.story_recap`` is True (on), False (off) or NULL (follows STORY_RECAP_ALL_BOOKS,
on unless turned off). Off, a book sends nothing to the AI and shows no recap.
"""

import os
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from src.db.database_service import DatabaseService
from src.db.models import Book, State
from src.services.story_recap import (
    StoryRecapPrefetcher,
    StoryRecapService,
    recap_available,
    recap_on_for_book,
)
from tests.test_story_recap import _Llm, _Parser, _book_text, _join_builds
from tests.test_ui_new_foundation import TestUiModeRoutes

_ON = {"STORY_RECAP_ENABLED": "true", "OLLAMA_ENABLED": "true"}


@pytest.fixture
def database(tmp_path):
    service = DatabaseService(str(tmp_path / "recap-per-book.db"))
    yield service
    service.db_manager.close()


@pytest.mark.parametrize("default, choice, expected", [
    ("true", None, True),
    ("false", None, False),
    ("false", True, True),
    ("true", False, False),
    ("on", None, True),
])
def test_a_books_choice_wins_and_unchosen_books_follow_the_default(default, choice, expected):
    with patch.dict(os.environ, {"STORY_RECAP_ALL_BOOKS": default}):
        assert recap_on_for_book(SimpleNamespace(story_recap=choice)) is expected


def test_books_start_on_when_the_default_is_not_set():
    env = {k: v for k, v in os.environ.items() if k != "STORY_RECAP_ALL_BOOKS"}
    with patch.dict(os.environ, env, clear=True):
        assert recap_on_for_book(SimpleNamespace(story_recap=None))


def test_a_book_needs_the_feature_its_switch_and_an_epub():
    epub_on = SimpleNamespace(story_recap=True, ebook_filename="a.epub", original_ebook_filename=None)
    with patch.dict(os.environ, _ON):
        assert recap_available(epub_on)
        assert not recap_available(SimpleNamespace(story_recap=False, ebook_filename="a.epub",
                                                   original_ebook_filename=None))
        assert not recap_available(SimpleNamespace(story_recap=True, ebook_filename="a.pdf",
                                                   original_ebook_filename=None))
    with patch.dict(os.environ, {"STORY_RECAP_ENABLED": "false", "OLLAMA_ENABLED": "true"}):
        assert not recap_available(epub_on)


def test_the_switch_is_stored_and_save_book_leaves_it_alone(database):
    database.save_book(Book(abs_id="pb1", abs_title="Example", ebook_filename="e.epub", status="active"))
    assert database.get_book("pb1").story_recap is None
    assert database.set_story_recap("pb1", True)
    database.save_book(Book(abs_id="pb1", abs_title="Renamed", ebook_filename="e.epub", status="active"))
    assert database.get_book("pb1").story_recap is True, "an unrelated save keeps the reader's choice"
    assert database.set_story_recap("pb1", False)
    assert database.get_book("pb1").story_recap is False
    assert database.set_story_recap("pb1", None)
    assert database.get_book("pb1").story_recap is None
    assert not database.set_story_recap("missing", True)


def test_merging_a_book_into_a_new_mapping_keeps_its_switch(database):
    database.save_book(Book(abs_id="pb-old", abs_title="Example", ebook_filename="e.epub", status="active"))
    database.save_book(Book(abs_id="pb-new", abs_title="Example", ebook_filename="e.epub", status="active"))
    database.set_story_recap("pb-old", False)
    database.migrate_book_data("pb-old", "pb-new")
    assert database.get_book("pb-new").story_recap is False, "a book turned off stays off after the merge"

    database.save_book(Book(abs_id="pb-old2", abs_title="Example", ebook_filename="e.epub", status="active"))
    database.set_story_recap("pb-old2", False)
    database.set_story_recap("pb-new", True)
    database.migrate_book_data("pb-old2", "pb-new")
    assert database.get_book("pb-new").story_recap is True, "the new mapping's own choice wins"


def _sync(database, llm, text, spine, pct=0.5):
    """A sync moves the reader's position; the prefetcher then looks at that book."""
    prefetcher = StoryRecapPrefetcher(database, lambda: _Parser(text, spine), lambda: llm)
    database.save_state(State(abs_id="pb2", client_name="kosync", percentage=pct, last_updated=pct))
    prefetcher()
    _join_builds()


def test_prefetch_skips_a_book_that_is_off(database):
    text, spine = _book_text(parts=8, size=4000)
    llm = _Llm()
    database.save_book(Book(abs_id="pb2", abs_title="Example", ebook_filename="e.epub", status="active"))
    database.set_story_recap("pb2", False)
    with patch.dict(os.environ, {**_ON, "STORY_RECAP_ALL_BOOKS": "true"}):
        _sync(database, llm, text, spine)
    assert llm.prompts == []
    with patch.dict(os.environ, {**_ON, "STORY_RECAP_ALL_BOOKS": "true"}):
        database.set_story_recap("pb2", None)
        _sync(database, llm, text, spine, pct=0.55)
    assert llm.prompts, "the same sync reads the book once it follows the default again"


def test_with_the_default_off_only_books_turned_on_are_read(database):
    text, spine = _book_text(parts=8, size=4000)
    with patch.dict(os.environ, {**_ON, "STORY_RECAP_ALL_BOOKS": "false"}):
        llm = _Llm()
        database.save_book(Book(abs_id="pb2", abs_title="Example", ebook_filename="e.epub", status="active"))
        _sync(database, llm, text, spine)
        assert llm.prompts == [], "a book nobody turned on is not read"
        database.set_story_recap("pb2", True)
        _sync(database, llm, text, spine, pct=0.55)
    assert llm.prompts, "a book turned on is read"


class TestRecapSwitchRoute(unittest.TestCase):
    setUp = TestUiModeRoutes.setUp
    tearDown = TestUiModeRoutes.tearDown
    _login = TestUiModeRoutes._login

    def _ready(self, default="true"):
        env = patch.dict(os.environ, {**_ON, "STORY_RECAP_ALL_BOOKS": default})
        env.start()
        self.addCleanup(env.stop)
        self.service.save_book(Book(abs_id="pb-owned", abs_title="Example", ebook_filename="pb.epub",
                                    status="active"))
        self.service.link_user_book(self.reader.id, "pb-owned")
        self.service.set_user_credential(self.reader.id, "UI_MODE", "new")
        self._login("ui-reader")

    def _switch(self, abs_id, payload):
        return self.client.post(f"/api/book/{abs_id}/recap/switch", json=payload)

    def test_turning_a_book_off_hides_its_recap_and_on_brings_it_back(self):
        self._ready()
        response = self._switch("pb-owned", {"enabled": False})
        self.assertEqual((response.status_code, response.json), (200, {"enabled": False, "choice": False}))
        self.assertIs(self.service.get_book("pb-owned").story_recap, False)
        with patch("src.web.routes.book.StoryRecapService.view", side_effect=AssertionError("built")):
            self.assertEqual(self.client.get("/api/book/pb-owned/recap").status_code, 404)
        page = self.client.get("/book/pb-owned").get_data(as_text=True)
        self.assertIn("data-recap-switch", page, "the switch stays so the book can be turned back on")
        self.assertIn('aria-checked="false"', page)

        response = self._switch("pb-owned", {"enabled": True})
        self.assertEqual(response.json, {"enabled": True, "choice": True})
        with patch("src.web.routes.book.StoryRecapService.view", return_value={"state": "not_started"}):
            self.assertEqual(self.client.get("/api/book/pb-owned/recap").status_code, 200)

    def test_with_the_default_off_a_book_shows_its_switch_off(self):
        self._ready(default="false")
        page = self.client.get("/book/pb-owned").get_data(as_text=True)
        self.assertIn("data-recap-switch", page)
        self.assertIn('aria-checked="false"', page)
        self.assertEqual(self.client.get("/api/book/pb-owned/recap").status_code, 404)
        self.assertEqual(self._switch("pb-owned", {"enabled": True}).json, {"enabled": True, "choice": True})
        self.assertIn('aria-checked="true"', self.client.get("/book/pb-owned").get_data(as_text=True))

    def test_null_goes_back_to_the_default(self):
        self._ready(default="false")
        self._switch("pb-owned", {"enabled": True})
        response = self._switch("pb-owned", {"enabled": None})
        self.assertEqual(response.json, {"enabled": False, "choice": None})
        self.assertIsNone(self.service.get_book("pb-owned").story_recap)

    def test_only_true_false_or_null_are_accepted(self):
        self._ready()
        for payload in ({}, {"enabled": "yes"}, {"enabled": 1}, ["enabled"]):
            with self.subTest(payload=payload):
                self.assertEqual(self._switch("pb-owned", payload).status_code, 400)
        self.assertIsNone(self.service.get_book("pb-owned").story_recap)

    def test_another_readers_book_cannot_be_switched(self):
        self._ready()
        self.service.save_book(Book(abs_id="pb-other", abs_title="Secret", ebook_filename="s.epub"))
        self.service.link_user_book(self.admin.id, "pb-other")
        self.assertEqual(self._switch("pb-other", {"enabled": False}).status_code, 404)
        self.assertIsNone(self.service.get_book("pb-other").story_recap)

    def test_no_switch_without_the_feature(self):
        self._ready()
        os.environ["STORY_RECAP_ENABLED"] = "false"
        self.assertNotIn("data-recap-switch", self.client.get("/book/pb-owned").get_data(as_text=True))
