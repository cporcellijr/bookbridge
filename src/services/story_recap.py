"""Story so far and characters for a book, never past what the reader has read.

The ebook's text is cut into sections of about ``SECTION_CHARS`` characters, on
chapter boundaries where possible. The local LLM summarises each section once and
lists the characters in it; the results are cached per book text, so every reader
of the same EPUB shares them. A reader sees only the sections that end at or
before their furthest position (ebook or audio), plus one short "story so far"
written from those section summaries.

Building is slow on a home GPU (about 40 s per section, 30-40 sections in a
novel), so it runs in one background worker, only as far as someone has read,
and resumes where it stopped.
"""

import hashlib
import logging
import os
import re
import threading
import time
from typing import Any, Optional

from src.utils.config_loader import env_truthy

logger = logging.getLogger(__name__)

SECTION_CHARS = 16000
_RETRY_AFTER_SECONDS = 600
_MAX_CHARACTERS = 40

_SECTION_PROMPT = (
    "You are helping a reader keep track of a novel. Below is one part of the book{context}.\n"
    "1. Summarise what happens in THIS part in 4-6 plain sentences.\n"
    "2. List the named characters who appear in it, each with a one-line note on who they are and what they "
    "do in this part. Use each character's full name as the book gives it.\n"
    "Only use what is in the text; do not guess at what happens later.\n"
    'Answer as JSON: {{"summary": "...", "characters": [{{"name": "...", "note": "..."}}]}}\n\n'
    "TEXT:\n{text}"
)

_ROLLUP_PROMPT = (
    "Here are summaries of consecutive parts of a novel, in order, covering everything the reader has read "
    "so far. Write a 'story so far' recap for a reader coming back to the book: 2-4 short paragraphs, "
    "past tense, the main threads and where things stand at the end. Mention nothing beyond these parts.\n"
    'Answer as JSON: {{"recap": "..."}}\n\nPARTS:\n{parts}'
)


def recap_enabled() -> bool:
    """Whether story recaps are switched on (read per call)."""
    return env_truthy("STORY_RECAP_ENABLED", "false")


def recap_model() -> str:
    """The Ollama model recaps use; falls back to the general chat model."""
    from src.api.llm_settings import llm_setting_value

    return (os.environ.get("STORY_RECAP_MODEL") or "").strip() or llm_setting_value("OLLAMA_CHAT_MODEL", "qwen2.5:14b")


def text_key(text: str) -> str:
    """Identity of a book's text: recaps are shared by every reader of the same EPUB."""
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()


def plan_sections(text: str, spine_map: list[dict], size: int = SECTION_CHARS) -> list[tuple[int, int]]:
    """Cut ``text`` into ``(start, end)`` ranges of at most ``size`` characters.

    A range ends on the last chapter (spine item) start inside its second half when
    there is one, else on the last whitespace, so summaries follow the book's own
    breaks where they can.
    """
    length = len(text)
    boundaries = sorted({int(item["start"]) for item in spine_map or [] if 0 < int(item.get("start", 0)) < length})
    sections: list[tuple[int, int]] = []
    start = 0
    while start < length:
        end = min(start + size, length)
        if end < length:
            chapter_breaks = [b for b in boundaries if start + size // 2 < b <= end]
            if chapter_breaks:
                end = chapter_breaks[-1]
            else:
                space = text.rfind(" ", start + size // 2, end)
                if space > start:
                    end = space
        sections.append((start, end))
        start = end
    return sections


def sections_read(sections: list[tuple[int, int]], length: int, fraction: Optional[float]) -> int:
    """How many leading sections end at or before the reader's position."""
    if not fraction or fraction <= 0 or length <= 0:
        return 0
    position = min(float(fraction), 1.0) * length
    return sum(1 for _start, end in sections if end <= position + 1)


def furthest_fraction(states: list[Any]) -> Optional[float]:
    """The reader's furthest position across every service, as a 0-1 fraction."""
    values = [float(s.percentage) for s in states or [] if getattr(s, "percentage", None) is not None]
    values = [v for v in values if 0 <= v <= 1]
    return max(values) if values else None


def merge_characters(sections: list[dict]) -> list[dict]:
    """One entry per character across sections: first part seen, latest note, parts appeared in."""
    merged: dict[str, dict] = {}
    for index, section in enumerate(sections):
        for person in section.get("characters") or []:
            if not isinstance(person, dict):
                continue
            name = re.sub(r"\s+", " ", str(person.get("name") or "")).strip()
            if not name or len(name) > 80:
                continue
            key = name.casefold()
            entry = merged.setdefault(key, {"name": name, "first": index + 1, "appearances": 0, "note": ""})
            entry["appearances"] += 1
            note = str(person.get("note") or "").strip()
            if note:
                entry["note"] = note
    ranked = sorted(merged.values(), key=lambda e: (-e["appearances"], e["first"], e["name"].casefold()))
    return ranked[:_MAX_CHARACTERS]


def _section_prompt(text: str, previous_summary: Optional[str]) -> str:
    context = f" (what happened just before: {previous_summary})" if previous_summary else ""
    return _SECTION_PROMPT.format(context=context, text=text)


def _rollup_prompt(summaries: list[str]) -> str:
    parts = "\n".join(f"{i}. {s}" for i, s in enumerate(summaries, 1))
    return _ROLLUP_PROMPT.format(parts=parts)


class StoryRecapService:
    """Builds and serves cached section summaries for one book text at a time."""

    _build_lock = threading.Lock()
    _building: dict[str, dict] = {}
    _failed_at: dict[str, float] = {}

    def __init__(self, database_service: Any, ebook_parser: Any, llm: Any) -> None:
        self.db = database_service
        self.parser = ebook_parser
        self.llm = llm

    def _book_text(self, book: Any) -> Optional[tuple[str, list[dict]]]:
        filename = getattr(book, "original_ebook_filename", None) or getattr(book, "ebook_filename", None)
        if not filename or not str(filename).lower().endswith(".epub"):
            return None
        try:
            text, spine_map = self.parser.extract_text_and_map(self.parser.resolve_book_path(filename))
        except FileNotFoundError:
            return None
        return (text, spine_map) if text else None

    def view(self, book: Any, fraction: Optional[float]) -> dict:
        """What the reader may see now, and whether more is being prepared."""
        loaded = self._book_text(book)
        if loaded is None:
            return {"state": "unavailable"}
        text, spine_map = loaded
        key = text_key(text)
        sections = plan_sections(text, spine_map)
        wanted = sections_read(sections, len(text), fraction)
        if wanted == 0:
            return {"state": "not_started"}
        cached = self.db.get_story_recap_sections(key, wanted)
        done = len(cached)
        rollup = self.db.get_story_recap_rollup(key, done) if done else None
        through = sections[done - 1][1] / len(text) if done else 0.0
        progress = self._building.get(key)
        return {
            "state": "ready" if done == wanted and rollup else "building",
            "recap": rollup,
            "parts": [{"summary": s.get("summary", "")} for s in cached],
            "characters": merge_characters(cached),
            "through": round(through, 4),
            "done": done,
            "total": wanted,
            "building": bool(progress),
        }

    def ensure_built(self, book: Any, fraction: Optional[float]) -> bool:
        """Start building this book up to ``fraction`` in the background; False when nothing to do."""
        loaded = self._book_text(book)
        if loaded is None:
            return False
        text, spine_map = loaded
        key = text_key(text)
        sections = plan_sections(text, spine_map)
        wanted = sections_read(sections, len(text), fraction)
        if wanted == 0:
            return False
        done = len(self.db.get_story_recap_sections(key, wanted))
        if done == wanted and self.db.get_story_recap_rollup(key, done):
            return False
        if time.time() - self._failed_at.get(key, 0.0) < _RETRY_AFTER_SECONDS:
            return False
        with self._build_lock:
            if key in self._building:
                self._building[key]["wanted"] = max(self._building[key]["wanted"], wanted)
                return True
            self._building[key] = {"wanted": wanted, "title": getattr(book, "abs_title", "")}
        threading.Thread(
            target=self._build, args=(key, text, sections), daemon=True, name="story-recap",
        ).start()
        return True

    _gpu_lock = threading.Lock()

    def _build(self, key: str, text: str, sections: list[tuple[int, int]]) -> None:
        try:
            with self._gpu_lock:
                while True:
                    wanted = self._building[key]["wanted"]
                    cached = self.db.get_story_recap_sections(key, wanted)
                    if len(cached) < wanted:
                        index = len(cached)
                        previous = cached[-1].get("summary") if cached else None
                        start, end = sections[index]
                        result = self.llm.recap_json(_section_prompt(text[start:end], previous), model=recap_model())
                        if not isinstance(result, dict) or not str(result.get("summary") or "").strip():
                            logger.warning("📖 Story recap: section %d of '%s' failed; stopping for now",
                                           index + 1, self._building[key]["title"])
                            self._failed_at[key] = time.time()
                            return
                        self.db.save_story_recap_section(key, index, start, end, recap_model(), {
                            "summary": str(result["summary"]).strip(),
                            "characters": result.get("characters") if isinstance(result.get("characters"), list) else [],
                        })
                        continue
                    if not self.db.get_story_recap_rollup(key, wanted):
                        result = self.llm.recap_json(_rollup_prompt([c["summary"] for c in cached]), model=recap_model())
                        recap = str((result or {}).get("recap") or "").strip() if isinstance(result, dict) else ""
                        if not recap:
                            logger.warning("📖 Story recap: summary through part %d of '%s' failed",
                                           wanted, self._building[key]["title"])
                            self._failed_at[key] = time.time()
                            return
                        self.db.save_story_recap_rollup(key, wanted, recap_model(), recap)
                    if wanted == self._building[key]["wanted"]:
                        logger.info("📖 Story recap: '%s' ready through part %d",
                                    self._building[key]["title"], wanted)
                        return
        except Exception as e:
            logger.error("📖 Story recap build failed: %s", e, exc_info=True)
            self._failed_at[key] = time.time()
        finally:
            with self._build_lock:
                self._building.pop(key, None)
