"""Story so far + characters on the book page (``services/story_recap.py``).

The recap must never use text past the reader's furthest position, and it is built
once per book text and reused.
"""

import os
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from src.db.database_service import DatabaseService
from src.api.ollama_client import OllamaClient
from src.api.openai_compatible_client import OpenAICompatibleClient
from src.db.models import Book, BookAlignment, State
from src.services.story_recap import (
    StoryRecapPrefetcher,
    StoryRecapService,
    furthest_fraction,
    recap_enabled,
    has_recap_text,
    merge_characters,
    plan_sections,
    recap_model,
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
    chat_model = "provider-chat"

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


def test_a_part_stays_hidden_until_its_exact_boundary():
    assert sections_read([(0, 100), (100, 300)], 300, 99.5 / 300) == 0


def test_recap_model_falls_back_to_the_providers_chat_model():
    with patch.dict(os.environ, {"STORY_RECAP_MODEL": ""}):
        assert recap_model(_Llm()) == "provider-chat"
    with patch.dict(os.environ, {"STORY_RECAP_MODEL": "recap:14b"}):
        assert recap_model(_Llm()) == "recap:14b"


def test_recaps_need_the_ai_switch_too():
    with patch.dict(os.environ, {"STORY_RECAP_ENABLED": "true", "OLLAMA_ENABLED": "false"}):
        assert not recap_enabled()
    with patch.dict(os.environ, {"STORY_RECAP_ENABLED": "on", "OLLAMA_ENABLED": "on"}):
        assert recap_enabled()


def _openai_response(content, finish_reason="stop", status=200):
    response = Mock(status_code=status)
    response.json.return_value = {"choices": [{"finish_reason": finish_reason, "message": {"content": content}}]}
    return response


def test_openai_compatible_recap_sends_a_long_json_request():
    with patch.dict(os.environ, {"LLM_BASE_URL": "http://llm:8080/v1", "LLM_EMBED_MODEL": "",
                                 "OLLAMA_ENABLED": "false"}):
        client = OpenAICompatibleClient(provider="openai_compatible")
        with patch.object(client, "_request", return_value=_openai_response('{"summary": "Ada left."}')) as post:
            assert client.recap_json("One part of the book.", "recap:14b") == {"summary": "Ada left."}
    payload = post.call_args.kwargs["json"]
    assert post.call_args.args[1] == "http://llm:8080/v1/chat/completions"
    assert post.call_args.kwargs["timeout"] == 900
    assert (payload["model"], payload["max_tokens"], payload["response_format"]) == (
        "recap:14b", 2000, {"type": "json_object"})


def test_openai_compatible_recap_rejects_a_truncated_answer_and_retries_without_json_mode():
    with patch.dict(os.environ, {"LLM_BASE_URL": "http://llm:8080/v1"}):
        client = OpenAICompatibleClient(provider="openai_compatible")
        with patch.object(client, "_request", return_value=_openai_response('{"summary":"Part', "length")):
            assert client.recap_json("One part of the book.", "recap:14b") is None
        replies = [_openai_response("", status=400), _openai_response('{"recap": "So far."}')]
        with patch.object(client, "_request", side_effect=replies) as post:
            assert client.recap_json("Below are summaries", "recap:14b") == {"recap": "So far."}
    assert "response_format" not in post.call_args.kwargs["json"]


def test_openai_json_mode_fallbacks_log_their_original_lines(caplog):
    with patch.dict(os.environ, {"LLM_BASE_URL": "http://llm:8080/v1"}):
        client = OpenAICompatibleClient(provider="openai_compatible")
        replies = [_openai_response("", status=400), _openai_response("", status=400),
                   _openai_response("{}")]
        with caplog.at_level("INFO"), patch.object(client, "_post_chat", side_effect=[
                (r, 100) for r in replies]):
            client._post_chat_with_json_fallback(
                "prompt", {"type": "object"}, base_url="http://llm:8080/v1", headers={}, model="m-fallback")
    assert "OpenAI-compatible server rejected JSON schema; falling back to JSON object mode" in caplog.text
    assert "OpenAI-compatible server rejected JSON object mode; falling back to prompt-only JSON" in caplog.text


def _openai_error(param, message):
    response = Mock(status_code=400)
    response.json.return_value = {"error": {"message": message, "type": "invalid_request_error",
                                            "param": param, "code": "unsupported_parameter"}}
    return response


def test_openai_reasoning_model_recap_adapts_to_rejected_parameters(caplog):
    """#639: a reasoning model 400s on max_tokens, then on temperature; JSON mode is not the cause."""
    replies = [
        _openai_error("max_tokens", "Unsupported parameter: 'max_tokens' is not supported with this model. "
                                    "Use 'max_completion_tokens' instead."),
        _openai_error("temperature", "Unsupported value: 'temperature' does not support 0.2 with this model. "
                                     "Only the default (1) value is supported."),
        _openai_response('{"summary": "Ada left."}'),
    ]
    with patch.dict(os.environ, {"OPENAI_BASE_URL": "https://api.openai.com/v1"}):
        client = OpenAICompatibleClient(provider="openai")
        with caplog.at_level("INFO"), patch.object(client, "_request", side_effect=replies) as post:
            assert client.recap_json("One part of the book.", "gpt-6-luna") == {"summary": "Ada left."}
        payload = post.call_args.kwargs["json"]
        assert "max_tokens" not in payload and "temperature" not in payload
        assert payload["max_completion_tokens"] >= 2000
        assert payload["response_format"] == {"type": "json_object"}
        assert "rejected JSON object mode" not in caplog.text
        assert "returned 400" not in caplog.text
        other = client._chat_payload("Same book?", None, True, model="gpt-4o-mini")
        assert (other["max_tokens"], other["temperature"]) == (200, 0), "other models keep their parameters"


def test_openai_compatible_recap_retries_when_reasoning_used_the_whole_budget(caplog):
    """A model that thinks anyway can spend all 2000 recap tokens reasoning and return no answer."""
    thought_too_long = Mock(status_code=200)
    thought_too_long.json.return_value = {
        "choices": [{"finish_reason": "length", "message": {"content": None}}],
        "usage": {"completion_tokens": 2000, "completion_tokens_details": {"reasoning_tokens": 2000}},
    }
    replies = [thought_too_long, _openai_response('{"summary": "Ada left."}')]
    with patch.dict(os.environ, {"LLM_BASE_URL": "http://llm:8080/v1"}):
        client = OpenAICompatibleClient(provider="openai_compatible")
        with caplog.at_level("INFO"), patch.object(client, "_request", side_effect=replies) as post:
            assert client.recap_json("One part of the book.", "thinker") == {"summary": "Ada left."}
    first, second = (call.kwargs["json"] for call in post.call_args_list)
    assert first["reasoning_effort"] == "none"
    assert (first["max_tokens"], second["max_tokens"]) == (2000, 8192)
    assert second["response_format"] == {"type": "json_object"}
    assert "used its response length on reasoning" in caplog.text
    assert "reached its response length limit" not in caplog.text


def test_openai_compatible_model_quirks_outlive_the_client_that_learned_them():
    """Story so far makes a new client per build, so what one build learns must reach the next."""
    rejected = _openai_error(None, "litellm.UnsupportedParamsError: does not support parameters: "
                                   "['reasoning_effort'], for model=gemma.")
    thought_too_long = Mock(status_code=200)
    thought_too_long.json.return_value = {
        "choices": [{"finish_reason": "length", "message": {"content": None, "reasoning": "Hmm"}}]}
    with patch.dict(os.environ, {"LLM_BASE_URL": "http://llm:8080/v1"}):
        first_build = OpenAICompatibleClient(provider="openai_compatible")
        replies = [rejected, thought_too_long, _openai_response('{"summary": "Ada left."}')]
        with patch.object(first_build, "_request", side_effect=replies) as post:
            assert first_build.recap_json("One part of the book.", "bookbridge-chat") == {"summary": "Ada left."}
        assert post.call_count == 3

        next_build = OpenAICompatibleClient(provider="openai_compatible")
        with patch.object(next_build, "_request",
                          return_value=_openai_response('{"summary": "Bo came."}')) as post:
            assert next_build.recap_json("Next part.", "bookbridge-chat") == {"summary": "Bo came."}
        assert post.call_count == 1, "no repeat of the rejected request or the short budget"
        payload = post.call_args.kwargs["json"]
        assert "reasoning_effort" not in payload and payload["max_tokens"] == 8192

    with patch.dict(os.environ, {"LLM_BASE_URL": "http://other:8080/v1"}):
        other_server = OpenAICompatibleClient(provider="openai_compatible")
        payload = other_server._chat_payload("Part.", None, True, model="bookbridge-chat", max_tokens=2000)
    assert (payload["reasoning_effort"], payload["max_tokens"]) == ("none", 2000), "quirks are per server"


def test_openai_compatible_400_logs_the_servers_reason(caplog):
    with patch.dict(os.environ, {"LLM_BASE_URL": "http://llm:8080/v1"}):
        client = OpenAICompatibleClient(provider="openai_compatible")
        with caplog.at_level("INFO"), patch.object(
                client, "_request", return_value=_openai_error("model", "The model 'nope' does not exist")):
            assert client.recap_json("One part of the book.", "nope") is None
    assert "OpenAI-compatible recap /chat/completions returned 400: The model 'nope' does not exist" in caplog.text


def test_ollama_recap_rejects_a_truncated_answer_without_overriding_model_context():
    client = OllamaClient()
    response = Mock(status_code=200)
    response.json.return_value = {"done_reason": "length", "message": {"content": '{"summary":"Partial."}'}}
    with patch.object(client, "_post", return_value=response) as post:
        assert client.recap_json("One part of the book.", "local:14b") is None
    options = post.call_args.args[1]
    assert options["truncate"] is False
    assert "num_ctx" not in options["options"]


def test_furthest_position_across_services():
    states = [SimpleNamespace(percentage=0.2), SimpleNamespace(percentage=0.45),
              SimpleNamespace(percentage=None), SimpleNamespace(percentage=7)]
    assert furthest_fraction(states) == 0.45
    assert furthest_fraction([]) is None


def test_audio_time_cannot_unlock_text_beyond_the_aligned_position(database):
    text, spine = _book_text(parts=8, size=4000)
    database.save_book(Book(abs_id="audio-recap", abs_title="Example", ebook_filename="audio.epub",
                            audio_source="ABS", status="active"))
    book = database.get_book("audio-recap")
    with database.get_session() as session:
        session.add(BookAlignment(abs_id=book.abs_id, alignment_map_json="[]", total_chars=len(text),
                                  align_method="lexical_timed"))
    alignment = Mock()
    alignment.get_char_for_time.return_value = int(len(text) * 0.25)
    alignment.get_time_for_char.return_value = 750
    service = StoryRecapService(database, _Parser(text, spine), _Llm(), alignment)
    states = [State(book.abs_id, "abs", percentage=0.75, timestamp=750),
              State(book.abs_id, "kosync", percentage=0.15)]
    assert service.reader_fraction(book, states) == pytest.approx(0.25, abs=1 / len(text))
    alignment.get_char_for_time.assert_called_once_with(book.abs_id, 750)
    states[0].timestamp = 740
    assert service.reader_fraction(book, states) == 0.15
    with database.get_session() as session:
        session.query(BookAlignment).filter_by(abs_id=book.abs_id).update({"segments_json": "[{}]"})
    assert service.reader_fraction(book, states) == 0.15
    with database.get_session() as session:
        session.query(BookAlignment).filter_by(abs_id=book.abs_id).delete()
    assert service.reader_fraction(book, states) == 0.15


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


def test_any_narrator_label_is_one_name_and_gives_way_to_the_real_one():
    merged = merge_characters([
        {"characters": [{"name": "Nameless Narrator", "role": "Protagonist", "description": "a boy"}]},
        {"characters": [{"name": "Jamie", "aliases": ["The Narrator"], "role": "Protagonist", "description": "x"}]},
        {"characters": [{"name": "the first-person narrator", "description": "older now"}]},
    ])
    assert [(m["name"], m["aliases"], m["description"]) for m in merged] == [
        ("Jamie", ["Nameless Narrator"], "older now")]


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


def test_opening_prompt_uses_the_nonfiction_classification_in_part_one():
    from src.services.story_recap import _section_prompt

    prompt = _section_prompt("A history of flight.", [])
    assert "If non-fiction:" in prompt and "ground THIS part covers" in prompt
    assert "Non-fiction:" in prompt and "real person or group" in prompt


def test_a_new_prompt_version_rebuilds_instead_of_reusing_old_parts():
    sections = [(0, 9)]
    with patch("src.services.story_recap.PROMPT_VERSION", 1):
        old = text_key("same text", sections)
    assert text_key("same text", sections) != old and len(text_key("same text", sections)) == 64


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


def test_builds_waiting_for_the_model_are_capped(database):
    """Each build thread holds a whole book's text, so books past the cap wait (by id) for a free slot."""
    text, spine = _book_text(parts=8, size=4000)
    service = StoryRecapService(database, _Parser(text, spine), _Llm())
    book = Book(abs_id="b-cap", abs_title="Example", ebook_filename="example.epub")
    database.save_book(book)
    pending = {f"other-{n}": {"wanted": 1, "rollups": {1}, "title": "Other"} for n in range(3)}
    with patch.object(StoryRecapService, "_building", dict(pending)), \
         patch.object(StoryRecapService, "_waiting", {}), \
         patch("src.services.story_recap.threading.Thread") as thread:
        assert service.ensure_built(book, 1.0) is True, "a book over the cap waits, it is not dropped"
        thread.assert_not_called()
        assert len(StoryRecapService._building) == 3, "a waiting book takes no slot"
        assert service.view(book, 1.0)["building"] is True, "the page keeps polling while it waits"
        service._start_waiting()
        thread.assert_not_called()
        StoryRecapService._building.pop("other-0")
        service._start_waiting()
        thread.assert_called_once()
        assert not StoryRecapService._waiting and len(StoryRecapService._building) == 3


def test_a_finished_build_starts_a_waiting_book(database):
    text, spine = _book_text(parts=8, size=4000)
    llm = _Llm()
    llm.recap_json = lambda prompt, model: None
    service = StoryRecapService(database, _Parser(text, spine), llm)
    build = {"wanted": 1, "rollups": {1}, "title": "Example"}
    with patch.object(StoryRecapService, "_building", {"k-done": build}), \
         patch.object(StoryRecapService, "_start_waiting") as start:
        service._build("k-done", text, plan_sections(text, spine), build)
        start.assert_called_once()
    StoryRecapService._failed_at.clear()


def test_only_an_epub_can_have_a_recap():
    assert has_recap_text(Book(abs_id="e", ebook_filename="Book.EPUB"))
    assert has_recap_text(Book(abs_id="o", original_ebook_filename="orig.epub", ebook_filename="x.pdf"))
    assert not has_recap_text(Book(abs_id="p", ebook_filename="demo.pdf"))
    assert not has_recap_text(Book(abs_id="a", abs_title="Audio"))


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

    def _with_setting(self, value, ai="true"):
        env = patch.dict(os.environ, {"STORY_RECAP_ENABLED": value, "OLLAMA_ENABLED": ai})
        env.start()
        self.addCleanup(env.stop)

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

    def test_off_with_the_ai_switch_off(self):
        self._ready()
        self._with_setting("true", ai="false")
        self.assertEqual(self.client.get("/api/book/rc-owned/recap").status_code, 404)
        self.assertNotIn("data-book-recap", self.client.get("/book/rc-owned").get_data(as_text=True))

    def test_uses_the_configured_provider(self):
        self._ready()
        self._with_setting("true")
        clients = []

        def view(service, *args, **kwargs):
            clients.append(service.llm)
            return {"state": "not_started"}

        provider = OpenAICompatibleClient(provider="openai_compatible")
        with patch("src.web.routes.book.create_llm_client", return_value=provider),              patch.object(StoryRecapService, "view", autospec=True, side_effect=view):
            self.assertEqual(self.client.get("/api/book/rc-owned/recap").status_code, 200)
        self.assertIs(clients[0], provider)

    def test_a_pdf_book_shows_no_recap_on_the_page(self):
        self._ready()
        self._with_setting("true")
        self.service.save_book(Book(abs_id="rc-pdf", abs_title="Scan", ebook_filename="scan.pdf", status="active"))
        self.service.link_user_book(self.reader.id, "rc-pdf")
        self.assertIn("data-book-recap", self.client.get("/book/rc-owned").get_data(as_text=True))
        self.assertNotIn("data-book-recap", self.client.get("/book/rc-pdf").get_data(as_text=True))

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

    def test_opening_page_requests_its_depth_even_with_an_existing_build(self):
        self._ready()
        self._with_setting("true")
        self.service.save_state(State("rc-owned", "kosync", percentage=0.4, user_id=self.reader.id))
        with patch("src.web.routes.book.StoryRecapService.view",
                   return_value={"state": "building", "building": True, "done": 1, "total": 3}), \
             patch("src.web.routes.book.StoryRecapService.ensure_built", return_value=True) as build:
            response = self.client.get("/api/book/rc-owned/recap")
        build.assert_called_once()
        self.assertEqual(build.call_args.args[1:], (0.4,))
        self.assertEqual(build.call_args.kwargs, {"ahead": 1})
        self.assertEqual(response.headers["Cache-Control"], "private, no-store")

    def test_opening_page_at_one_percent_requests_the_first_part(self):
        self._ready()
        self._with_setting("true")
        self.service.save_state(State("rc-owned", "kosync", percentage=0.01, user_id=self.reader.id))
        with patch("src.web.routes.book.StoryRecapService.view", return_value={"state": "not_started"}), \
             patch("src.web.routes.book.StoryRecapService.ensure_built", return_value=True) as build:
            response = self.client.get("/api/book/rc-owned/recap")
        build.assert_called_once()
        self.assertEqual(response.json, {"state": "not_started"})


def test_recap_paragraphs_come_back_separated():
    from src.services.story_recap import _recap_text, _rollup_prompt

    assert _recap_text({"recap": [" One. ", "", "Two.", 3]}) == "One.\n\nTwo."
    assert _recap_text({"recap": "Plain text."}) == "Plain text."
    assert _recap_text(None) == ""
    prompt = _rollup_prompt([{"summary": "A.", "characters": [
        {"name": "Jamie", "aliases": ["The narrator"], "role": "Protagonist"}]}])
    assert "Jamie (Protagonist; also called The narrator)" in prompt


def test_same_text_with_a_different_section_plan_cannot_reuse_unread_text(database):
    text = "old chapter " * 1000 + "REVEAL " + "later " * 4000
    long_plan = [{"start": 15000}]
    short_plan = [{"start": 10000}]
    book = Book(abs_id="same-text", abs_title="Example", ebook_filename="same-text.epub")
    long_edition = StoryRecapService(database, _Parser(text, long_plan), _Llm())
    assert long_edition.ensure_built(book, 15000 / len(text))
    _join_builds()
    assert long_edition.view(book, 15000 / len(text))["state"] == "ready"

    short_llm = _Llm()
    short_edition = StoryRecapService(database, _Parser(text, short_plan), short_llm)
    assert short_edition.view(book, 10000 / len(text))["parts"] == []
    assert short_edition.ensure_built(book, 10000 / len(text))
    _join_builds()
    assert short_edition.view(book, 10000 / len(text))["state"] == "ready"
    assert all("REVEAL" not in prompt for prompt in short_llm.prompts)


def test_completed_rollup_is_saved_before_a_lookahead_failure(database):
    text, spine = _book_text(parts=9, size=4000)
    end = plan_sections(text, spine)[0][1]
    llm = _Llm()
    generate = llm.recap_json

    def fail_on_next_part(prompt, model):
        if prompt.startswith("You are helping") and "Known so far" in prompt:
            return None
        return generate(prompt, model)

    llm.recap_json = fail_on_next_part
    service = StoryRecapService(database, _Parser(text, spine), llm)
    book = Book(abs_id="lookahead-failed", abs_title="Example", ebook_filename="lookahead.epub")
    with patch.object(StoryRecapService, "_failed_at", {}):
        assert service.ensure_built(book, end / len(text), ahead=1)
        _join_builds()
        assert service.view(book, end / len(text))["state"] == "ready"


def test_finished_worker_cannot_remove_a_followup_build(database):
    text, spine = _book_text(parts=11, size=4000)
    ends = [end / len(text) for _start, end in plan_sections(text, spine)]
    service = StoryRecapService(database, _Parser(text, spine), _Llm())
    book = Book(abs_id="followup", abs_title="Example", ebook_filename="followup.epub")

    class BetweenWorkers:
        first = None
        queued = None

        def __enter__(self):
            if self.first is None:
                self.first = threading.current_thread()
            else:
                self.first.join(timeout=5)

        def __exit__(self, *args):
            if threading.current_thread() is self.first:
                self.queued = service.ensure_built(book, ends[1])

    gate = BetweenWorkers()
    with patch.object(StoryRecapService, "_gpu_lock", gate), patch.object(StoryRecapService, "_failed_at", {}):
        assert service.ensure_built(book, ends[0])
        _join_builds()
        _join_builds()
        assert gate.queued is True
        assert service.view(book, ends[1])["state"] == "ready"


def test_first_name_uses_the_latest_profile_without_mutating_cached_people():
    part1 = {"characters": [{"name": "Ada Vale", "role": "Supporting", "description": "a pilot",
                             "connections": ["Bo (colleague)"]}]}
    part2 = {"characters": [{"name": "Ada", "role": "Protagonist", "description": "now captain",
                             "connections": ["Bo (partner)"]}]}
    guide = merge_characters([part1, part2])
    assert len(guide) == 1
    assert guide[0]["name"] == "Ada Vale"
    assert guide[0]["role"] == "Protagonist" and guide[0]["description"] == "now captain"
    assert guide[0]["connections"] == ["Bo (partner)"]
    assert part1["characters"][0]["connections"] == ["Bo (colleague)"]

    part3 = {"characters": [{"name": "Ada Shaw"}, {"name": "Magistra"}]}
    assert {p["name"] for p in merge_characters([part1, part2, part3])} == {
        "Ada Vale", "Ada", "Ada Shaw", "Magistra",
    }


def test_prefetch_continues_past_an_unexpected_book_failure(database):
    text, spine = _book_text(parts=8, size=3000)
    parser = _Parser(text, spine)
    parser.resolve_book_path = Mock(side_effect=[RuntimeError("bad EPUB"), "next.epub"])
    for abs_id in ("broken", "intact"):
        database.save_book(Book(abs_id=abs_id, abs_title=abs_id, ebook_filename=f"{abs_id}.epub", status="active"))
        database.save_state(State(abs_id, "kosync", percentage=0.5))
    llm = _Llm()
    StoryRecapPrefetcher(database, lambda: parser, lambda: llm).prefetch(["broken", "intact"])
    _join_builds()
    assert parser.resolve_book_path.call_count == 2 and llm.prompts


def test_unreadable_original_uses_current_epub_and_backs_off(database):
    text, spine = _book_text(parts=8, size=4000)
    parser = _Parser(text, spine)
    parser.extract_text_and_map = Mock(side_effect=lambda name: ("   ", []) if name == "broken-original.epub"
                                                  else (text, spine))
    service = StoryRecapService(database, parser, _Llm())
    book = Book(abs_id="fallback-epub", original_ebook_filename="broken-original.epub",
                ebook_filename="working-current.epub")
    assert service.ensure_built(book, 0.5)
    _join_builds()
    assert service.view(book, 0.5)["state"] == "ready"
    assert [c.args[0] for c in parser.extract_text_and_map.call_args_list] == [
        "broken-original.epub", "working-current.epub", "working-current.epub",
    ]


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
    database.save_state(State(abs_id="b7", client_name="bookorbit", percentage=ahead, last_updated=1.0,
                              user_id=ahead_reader.id))
    with patch.dict(os.environ, {"STORY_RECAP_ENABLED": "true", "OLLAMA_ENABLED": "true"}):
        prefetcher()
        _join_builds()

    service = StoryRecapService(database, parser, llm)
    book = database.get_book("b7")
    assert len(database.get_story_recap_sections(text_key(text, sections), 10)) == 4, "three read by the furthest + one"
    assert service.view(book, behind)["done"] == 1
    assert service.view(book, ahead)["done"] == 3
    calls = len(llm.prompts)
    with patch.dict(os.environ, {"STORY_RECAP_ENABLED": "true", "OLLAMA_ENABLED": "true"}):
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
