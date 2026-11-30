"""Story so far + characters on the book page (``services/story_recap.py``).

The recap must never use text past the reader's furthest position, and it is built
once per book text and reused.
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
    furthest_fraction,
    merge_characters,
    plan_sections,
    text_key,
    sections_read,
)
from tests.test_ui_new_foundation import TestUiModeRoutes


def _book_text(parts: int = 4, size: int = 1000) -> tuple[str, list[dict]]:
    chapters = [(f"Chapter {i} " + "word " * (size // 5)).strip() for i in range(parts)]
    text, spine, pos = "", [], 0
    for chapter in chapters:
        spine.append({"start": pos, "end": pos + len(chapter)})
        text += chapter + " "
        pos += len(chapter) + 1
    return text, spine


class _Parser:
    def __init__(self, text, spine):
        self.text, self.spine = text, spine

    def resolve_book_path(self, name):
        return name

    def extract_text_and_map(self, path):
        return self.text, self.spine


class _Llm:
    def __init__(self, book_type="fiction"):
        self.prompts = []
        self.book_type = book_type

    def recap_json(self, prompt, model):
        self.prompts.append(prompt)
        if prompt.startswith("Below are summaries"):
            return {"recap": "Everything so far."}
        part = len([p for p in self.prompts if not p.startswith("Below are")])
        return {"book_type": self.book_type, "summary": f"Part {part} happened.",
                "characters": [{"name": "Ada Vale", "role": "Protagonist", "description": f"note {part}"}]}


def _join_builds():
    for name in ("story-recap-check", "story-recap"):
        for thread in threading.enumerate():
            if thread.name == name:
                thread.join(timeout=10)


@pytest.fixture
def database(tmp_path):
    service = DatabaseService(str(tmp_path / "recap.db"))
    yield service
    service.db_manager.close()


def test_sections_cover_the_text_and_end_on_chapter_breaks():
    text, spine = _book_text(parts=6, size=1000)
    sections = plan_sections(text, spine, size=2500)
    assert sections[0][0] == 0 and sections[-1][1] == len(text)
    assert all(a[1] == b[0] for a, b in zip(sections, sections[1:])), "contiguous, no gaps"
    assert all(end - start <= 2500 for start, end in sections)
    chapter_starts = {s["start"] for s in spine}
    assert all(end in chapter_starts for _start, end in sections[:-1]), sections


def test_an_unbroken_text_is_cut_at_whitespace():
    text = "word " * 2000
    sections = plan_sections(text, [], size=1000)
    assert all(text[end - 1] != " " or text[end] == " " for _s, end in sections[:-1])
    assert all(end - start <= 1000 for start, end in sections)


def test_only_fully_read_sections_count():
    sections = [(0, 100), (100, 200), (200, 300)]
    assert sections_read(sections, 300, None) == 0
    assert sections_read(sections, 300, 0.5) == 1, "the half-read second part would spoil"
    assert sections_read(sections, 300, 2 / 3) == 2
    assert sections_read(sections, 300, 1.0) == 3


def test_furthest_position_across_services():
    states = [SimpleNamespace(percentage=0.2), SimpleNamespace(percentage=0.45),
              SimpleNamespace(percentage=None), SimpleNamespace(percentage=7)]
    assert furthest_fraction(states) == 0.45
    assert furthest_fraction([]) is None


def test_characters_merge_by_name_and_keep_the_latest_description():
    merged = merge_characters([
        {"characters": [{"name": "Ada Vale", "role": "Supporting", "description": "a pilot"},
                        {"name": "Bo", "description": "her dog"}]},
        {"characters": [{"name": "ada  vale", "role": "Protagonist", "description": "now a captain",
                         "connections": ["Bo (her dog)"]}, {"name": "", "description": "x"}]},
    ])
    assert merged[0] == {"name": "Ada Vale", "aliases": [], "role": "Protagonist", "description": "now a captain",
                         "connections": ["Bo (her dog)"], "first": 1, "appearances": 2}
    assert [m["name"] for m in merged] == ["Ada Vale", "Bo"]


def test_a_labelled_narrator_takes_their_name_once_the_book_gives_it():
    merged = merge_characters([
        {"characters": [{"name": "The narrator", "role": "Protagonist", "description": "a boy on the island"}]},
        {"characters": [{"name": "Jamie", "aliases": ["The narrator", "Jim"], "description": "leads the boys"}]},
        {"characters": [{"name": "Jim", "description": "now wary of Peter"}]},
    ])
    assert len(merged) == 1
    assert merged[0]["name"] == "Jamie" and merged[0]["aliases"] == ["The narrator", "Jim"]
    assert merged[0]["description"] == "now wary of Peter" and merged[0]["role"] == "Protagonist"


def test_a_label_name_gives_way_to_a_real_alias_and_pairs_are_dropped():
    merged = merge_characters([
        {"characters": [{"name": "Narrator", "role": "Protagonist", "description": "a boy"}]},
        {"characters": [{"name": "Narrator", "aliases": ["Jamie", "the narrator"], "description": "older now"},
                        {"name": "Nod and Fog", "description": "twins"}, {"name": "Nod", "description": "a twin"}]},
    ])
    assert [(m["name"], m["aliases"]) for m in merged] == [("Jamie", ["Narrator"]), ("Nod", [])]


def test_names_match_without_a_leading_article():
    merged = merge_characters([
        {"characters": [{"name": "Narrator", "role": "Protagonist", "description": "a boy"}]},
        {"characters": [{"name": "Jamie", "aliases": ["the narrator"], "description": "older now"}]},
        {"characters": [{"name": "The Narrator", "description": "worried"}]},
    ])
    assert [(m["name"], m["aliases"], m["description"]) for m in merged] == [("Jamie", ["Narrator"], "worried")]


def test_a_first_name_folds_into_the_one_full_name_that_starts_with_it():
    merged = merge_characters([
        {"characters": [{"name": "Noah", "role": "Protagonist", "description": "a student"},
                        {"name": "Alex", "description": "a friend"}, {"name": "Ashe", "description": "his father"}]},
        {"characters": [{"name": "Noah Ashe", "role": "Protagonist", "description": "a warlock now"},
                        {"name": "Alex Reed", "description": "x"}, {"name": "Alex Moore", "description": "y"}]},
    ])
    noah = next(m for m in merged if m["name"] == "Noah Ashe")
    assert noah["aliases"] == ["Noah"] and noah["first"] == 1 and noah["appearances"] == 2
    assert noah["description"] == "a warlock now"
    assert sorted(m["name"] for m in merged) == ["Alex", "Alex Moore", "Alex Reed", "Ashe", "Noah Ashe"], \
        "a shared first name and a bare surname stay apart"


def test_a_bare_string_alias_is_not_split_into_letters():
    merged = merge_characters([
        {"characters": [{"name": "Jim", "aliases": "Jim Hawkins", "connections": "Long John (friend)"}]},
        {"characters": [{"name": "J", "description": "someone else"}]},
    ])
    assert [(m["name"], m["aliases"], m["connections"]) for m in merged] == [("Jim", [], []), ("J", [], [])]


def test_later_parts_get_the_known_characters_and_the_book_type(database):
    text, spine = _book_text(parts=8, size=4000)
    llm = _Llm(book_type="non-fiction")
    service = StoryRecapService(database, _Parser(text, spine), llm)
    book = Book(abs_id="b4", abs_title="Example", ebook_filename="example.epub")
    sections = plan_sections(text, spine)
    service.ensure_built(book, sections[2][1] / len(text))
    _join_builds()
    first, second, third, rollup = llm.prompts
    assert '"book_type"' in first and "Known so far" not in first
    assert "This book is non-fiction" in second and "the ground THIS part covers" in second
    assert "- Ada Vale [Protagonist]: note 1" in second
    assert "- Ada Vale [Protagonist]: note 2" in third
    assert "non-fiction book" in rollup and "Main people: Ada Vale (Protagonist)" in rollup


def test_a_new_prompt_version_rebuilds_instead_of_reusing_old_parts():
    with patch("src.services.story_recap.PROMPT_VERSION", 1):
        old = text_key("same text")
    assert text_key("same text") != old and len(text_key("same text")) == 64


def test_build_stops_at_the_readers_position_and_is_reused(database):
    text, spine = _book_text(parts=8, size=4000)
    sections = plan_sections(text, spine)
    llm = _Llm()
    service = StoryRecapService(database, _Parser(text, spine), llm)
    book = Book(abs_id="b1", abs_title="Example", ebook_filename="example.epub")
    position = sections[1][1] / len(text) + 0.001  # two parts fully read, the third started

    assert service.view(book, position)["state"] == "building"
    assert service.ensure_built(book, position) is True
    _join_builds()

    view = service.view(book, position)
    assert view["state"] == "ready" and view["done"] == 2 and view["total"] == 2
    assert view["recap"] == "Everything so far."
    assert [p["summary"] for p in view["parts"]] == ["Part 1 happened.", "Part 2 happened."]
    assert view["characters"][0]["description"] == "note 2"
    unread = text[sections[2][0]:sections[2][1]]
    assert all(unread not in prompt for prompt in llm.prompts), "never sends text past the reader"

    calls = len(llm.prompts)
    assert service.ensure_built(book, position) is False
    assert len(llm.prompts) == calls, "a ready recap is not rebuilt"


def test_a_failed_part_keeps_what_was_built(database):
    text, spine = _book_text(parts=8, size=4000)
    llm = _Llm()
    llm.recap_json = lambda prompt, model: None
    service = StoryRecapService(database, _Parser(text, spine), llm)
    book = Book(abs_id="b2", abs_title="Example", ebook_filename="example.epub")
    service.ensure_built(book, 1.0)
    _join_builds()
    assert service.view(book, 1.0)["done"] == 0
    assert not StoryRecapService._building, "a failed build frees its slot"
    calls = []
    llm.recap_json = lambda prompt, model: calls.append(prompt)
    assert service.ensure_built(book, 1.0) is False, "no retry straight away: the page polls every 20 s"
    StoryRecapService._failed_at.clear()
    assert service.ensure_built(book, 1.0) is True, "retried once the back-off has passed"
    _join_builds()
    StoryRecapService._failed_at.clear()


def test_audiobook_only_book_has_no_recap(database):
    service = StoryRecapService(database, _Parser("", []), _Llm())
    assert service.view(Book(abs_id="b3", abs_title="Audio"), 0.5) == {"state": "unavailable"}


class TestRecapRoute(unittest.TestCase):
    setUp = TestUiModeRoutes.setUp
    tearDown = TestUiModeRoutes.tearDown
    _login = TestUiModeRoutes._login

    def _ready(self):
        self.service.save_book(Book(abs_id="rc-owned", abs_title="Example", ebook_filename="rc.epub", status="active"))
        self.service.link_user_book(self.reader.id, "rc-owned")
        self.service.set_user_credential(self.reader.id, "UI_MODE", "new")
        self._login("ui-reader")

    def _with_setting(self, value):
        prior = os.environ.get("STORY_RECAP_ENABLED")
        os.environ["STORY_RECAP_ENABLED"] = value
        self.addCleanup(lambda: os.environ.pop("STORY_RECAP_ENABLED", None) if prior is None
                        else os.environ.__setitem__("STORY_RECAP_ENABLED", prior))

    def test_off_by_default_and_hidden_on_the_page(self):
        self._ready()
        os.environ.pop("STORY_RECAP_ENABLED", None)
        self.assertEqual(self.client.get("/api/book/rc-owned/recap").status_code, 404)
        self.assertNotIn("data-book-recap", self.client.get("/book/rc-owned").get_data(as_text=True))

    def test_enabled_with_true_or_on(self):
        for value in ("true", "on"):
            with self.subTest(value=value):
                self._ready()
                self._with_setting(value)
                with patch("src.web.routes.book.StoryRecapService.view", return_value={"state": "not_started"}):
                    response = self.client.get("/api/book/rc-owned/recap")
                self.assertEqual((response.status_code, response.json), (200, {"state": "not_started"}))
                self.assertIn("data-book-recap", self.client.get("/book/rc-owned").get_data(as_text=True))

    def test_another_readers_book_is_404(self):
        self._ready()
        self._with_setting("true")
        self.service.save_book(Book(abs_id="rc-other", abs_title="Secret", ebook_filename="s.epub"))
        self.service.link_user_book(self.admin.id, "rc-other")
        with patch("src.web.routes.book.StoryRecapService.view", side_effect=AssertionError("leak")):
            self.assertEqual(self.client.get("/api/book/rc-other/recap").status_code, 404)

    def test_missing_parts_start_a_build(self):
        self._ready()
        self._with_setting("true")
        with patch("src.web.routes.book.StoryRecapService.view",
                   return_value={"state": "building", "building": False, "done": 0, "total": 3}), \
             patch("src.web.routes.book.StoryRecapService.ensure_built", return_value=True) as build:
            body = self.client.get("/api/book/rc-owned/recap").json
        build.assert_called_once()
        self.assertTrue(body["building"])


def test_recap_paragraphs_come_back_separated():
    from src.services.story_recap import _recap_text, _rollup_prompt

    assert _recap_text({"recap": [" One. ", "", "Two.", 3]}) == "One.\n\nTwo."
    assert _recap_text({"recap": "Plain text."}) == "Plain text."
    assert _recap_text(None) == ""
    prompt = _rollup_prompt([{"summary": "A.", "characters": [
        {"name": "Jamie", "aliases": ["The narrator"], "role": "Protagonist"}]}])
    assert "Jamie (Protagonist; also called The narrator)" in prompt


def test_one_part_ahead_means_crossing_into_the_next_part_needs_no_wait(database):
    text, spine = _book_text(parts=8, size=4000)
    sections = plan_sections(text, spine)
    llm = _Llm()
    service = StoryRecapService(database, _Parser(text, spine), llm)
    book = Book(abs_id="b5", abs_title="Example", ebook_filename="example.epub")
    in_part_two = sections[0][1] / len(text) + 0.001
    assert service.ensure_built(book, in_part_two, ahead=1) is True
    _join_builds()

    view = service.view(book, in_part_two)
    assert view["state"] == "ready" and view["done"] == 1
    assert [p["summary"] for p in view["parts"]] == ["Part 1 happened."], "the prebuilt part stays hidden"
    assert view["characters"][0]["description"] == "note 1"
    unread = text[sections[2][0]:sections[2][1]]
    assert all(unread not in prompt for prompt in llm.prompts), "never reads past the part the reader is in"

    calls = len(llm.prompts)
    in_part_three = sections[1][1] / len(text) + 0.001
    assert service.view(book, in_part_three)["state"] == "ready"
    assert len(llm.prompts) == calls, "the next part and its recap were already there"


def test_prefetch_waits_for_one_percent(database):
    text, spine = _book_text(parts=8, size=4000)
    llm = _Llm()
    service = StoryRecapService(database, _Parser(text, spine), llm)
    book = Book(abs_id="b6", abs_title="Example", ebook_filename="example.epub")
    assert service.ensure_built(book, 0.005, ahead=1) is False and llm.prompts == []
    assert service.ensure_built(book, 0.02, ahead=1) is True
    _join_builds()
    assert len(llm.prompts) == 2, "part 1 and its recap"
    assert service.view(book, 0.02)["state"] == "not_started", "nothing is shown before part 1 is finished"


def test_after_a_sync_the_furthest_reader_sets_the_build_and_each_reader_sees_their_own(database):
    text, spine = _book_text(parts=16, size=4000)
    sections = plan_sections(text, spine)
    llm = _Llm()
    parser = _Parser(text, spine)
    database.save_book(Book(abs_id="b7", abs_title="Example", ebook_filename="example.epub", status="active"))
    ahead_reader = database.create_user("ahead", "pw", role="user")
    behind_reader = database.create_user("behind", "pw", role="user")
    prefetcher = StoryRecapPrefetcher(database, lambda: parser, lambda: llm)
    behind = sections[0][1] / len(text) + 0.001
    ahead = sections[2][1] / len(text) + 0.001
    database.save_state(State(abs_id="b7", client_name="kosync", percentage=behind, last_updated=1.0,
                              user_id=behind_reader.id))
    database.save_state(State(abs_id="b7", client_name="abs", percentage=ahead, last_updated=1.0,
                              user_id=ahead_reader.id))
    with patch.dict(os.environ, {"STORY_RECAP_ENABLED": "true"}):
        prefetcher()
        _join_builds()

    service = StoryRecapService(database, parser, llm)
    book = database.get_book("b7")
    assert len(database.get_story_recap_sections(text_key(text), 10)) == 4, "three read by the furthest + one"
    assert service.view(book, behind)["done"] == 1
    assert service.view(book, ahead)["done"] == 3
    calls = len(llm.prompts)
    with patch.dict(os.environ, {"STORY_RECAP_ENABLED": "true"}):
        prefetcher()
        _join_builds()
    assert len(llm.prompts) == calls, "nothing moved since, so nothing is looked at"


def test_prefetch_is_off_with_the_setting(database):
    text, spine = _book_text(parts=8, size=4000)
    llm = _Llm()
    database.save_book(Book(abs_id="b8", abs_title="Example", ebook_filename="example.epub", status="active"))
    prefetcher = StoryRecapPrefetcher(database, lambda: _Parser(text, spine), lambda: llm)
    database.save_state(State(abs_id="b8", client_name="kosync", percentage=0.5, last_updated=1.0))
    with patch.dict(os.environ, {"STORY_RECAP_ENABLED": "false"}):
        prefetcher()
        _join_builds()
    assert llm.prompts == []


def test_progress_log_lists_books_written_after_a_point(database):
    database.save_book(Book(abs_id="b9", abs_title="Example", status="active"))
    seq = database.progress_write_seq()
    database.save_state(State(abs_id="b9", client_name="kosync", percentage=0.3, last_updated=1.0))
    books, now = database.progress_written_after(seq)
    assert books == ["b9"] and now > seq
    assert database.progress_written_after(now) == ([], now)
