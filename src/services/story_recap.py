"""Story so far and characters for a book, never past what the reader has read.

The ebook's text is cut into sections of about ``SECTION_CHARS`` characters, on
chapter boundaries where possible. The configured LLM summarises each section once and
lists the characters in it; readers share results when both the extracted text
and section boundaries match. A reader sees only the sections that end at or
before their furthest ebook or aligned audio position, plus one short "story so far"
written from those section summaries.

Building runs in the background and resumes from cached sections. Prefetch can
prepare the current part for the furthest reader. Display still uses the
requesting reader's own position.

The part prompt's character rules (known-character list, new or changed entries
only, full names with aliases, a named first-person narrator, no front/back
matter) are adapted from X-Ray for KOReader, github.com/ultimatejimmy/xray.koplugin,
Copyright (c) 2026 Jimmy Pautz, MIT License.
"""

import hashlib
import logging
import math
import os
import re
import threading
import time
from typing import Any, Optional

from src.api.llm_settings import llm_setting_truthy
from src.utils.config_loader import env_truthy
from src.utils.ebook_utils import LRUCache

logger = logging.getLogger(__name__)

SECTION_CHARS = 16000
PROMPT_VERSION = 4
_RETRY_AFTER_SECONDS = 600
_PREFETCH_FROM = 0.01
# Each running build holds its book's whole text; more books wait by id and start as builds finish.
_MAX_PENDING_BUILDS = 3
_AUDIO_CLIENTS = {"ABS": "abs", "BookLore": "bookloreaudio", "BookOrbit": "bookorbitaudio"}
_MAX_CHARACTERS = 40
_MANIFEST_CHARACTERS = 25
_MANIFEST_DESCRIPTION_CHARS = 240
_ROLE_ORDER = {"protagonist": 0, "antagonist": 1, "supporting": 2, "minor": 3}
_PLACEHOLDER_NAME = re.compile(r"^(the )?(narrator|protagonist|main character|unnamed\b.*|i|me)$", re.IGNORECASE)
_NARRATOR_LABEL_WORDS = {"the", "a", "an", "nameless", "unnamed", "unknown", "first", "person", "our", "main",
                         "narrator"}
_GROUP_NAME = re.compile(r"\s(and|&)\s", re.IGNORECASE)

_PEOPLE = {
    "fiction": (
        "2. List the characters for a reader's character guide: every named character who first appears in this "
        "part, plus any KNOWN character whose situation changes in a lasting way here (a new identity or secret "
        "revealed, a new allegiance or relationship, hurt, captured, dead). Do not list a known character only "
        "because they appear or talk. One person per entry: list twins or a pair as separate people.\n"
        "   - name: the full name as the book gives it. Never a pronoun, \"the narrator\" or \"the boy\": in a "
        "first-person story, give the narrator's name once the text has given it, and put any earlier label you "
        "used for them in aliases.\n"
        "   - aliases: other names, nicknames or titles used for the same person (not a surname shared with "
        "family members).\n"
        "   - role: Protagonist, Antagonist, Supporting or Minor.\n"
        "   - description: 1-3 sentences on who they are and where they stand at the end of this part: "
        "personality, situation, what they want, ties to others. Not a list of what they did in this part. "
        "For a known character, rewrite the whole description with the change folded in.\n"
        "   - connections: other characters they are tied to, as \"Name (relationship)\".\n"
    ),
    "non_fiction": (
        "2. List the people for a reader's guide: every real person or group the author discusses who first "
        "appears in this part, plus any known one whose part in the book changes here. Not people only "
        "mentioned in passing.\n"
        "   - name: their full name.\n"
        "   - aliases: other names used for them.\n"
        "   - role: their part in the book (e.g. Subject, Author, Source, Critic, Historical figure).\n"
        "   - description: 1-3 sentences on who they are and why they matter to the book so far.\n"
        "   - connections: other people they are tied to, as \"Name (relationship)\".\n"
    ),
}

_SECTION_PROMPT = (
    "You are helping a reader keep track of a book. Below is {which} part of it{context}.\n"
    "{book_type}"
    "{known}"
    "1. {summary_task}\n"
    "{people}"
    "Ignore people named only in front or back matter (title page, copyright, dedication, acknowledgements, "
    "\"also by\" lists, notes about the author).\n"
    "Use only this text and the list above; do not use anything you may know about the book or what happens "
    "later in it.\n"
    'Answer as JSON: {{{type_field}"summary": "...", "characters": [{{"name": "...", "aliases": ["..."], '
    '"role": "...", "description": "...", "connections": ["Name (relationship)"]}}]}}\n\n'
    "TEXT:\n{text}"
)

_SUMMARY_TASK = {
    "fiction": "Summarise what happens in THIS part in 4-6 plain sentences, in order, naming who is involved "
               "(a first-person narrator by their name once the book has given it).",
    "non_fiction": "Summarise the ground THIS part covers in 4-6 plain sentences: its main points and evidence.",
}

_ROLLUP_PROMPT = (
    "Below are summaries of consecutive parts of a {kind}, in order, covering everything the reader has read "
    "so far.{cast} The reader is coming back to the book after a break. Write a recap that gets them back "
    "into it:\n{shape}"
    "Write 3-5 short paragraphs, one item per paragraph, in the past tense. Call each person by name, never "
    "\"the narrator\". Mention nothing beyond these "
    "parts.\n"
    'Answer as JSON: {{"recap": ["first paragraph", "second paragraph", "..."]}}\n\nPARTS:\n{parts}'
)

_ROLLUP_SHAPE = {
    "fiction": (
        "- Open with the situation the story is in, in a sentence or two.\n"
        "- Go through the earlier parts briefly, keeping only what still matters: consequences, not every scene.\n"
        "- Give the most detail to the last two parts.\n"
        "- Name the conflicts, mysteries and goals still open.\n"
        "- End with the scene where the last part stops.\n"
    ),
    "non_fiction": (
        "- Open with what the book is about and the author's main argument, in a sentence or two.\n"
        "- Go through the ground covered so far briefly, keeping the points later chapters build on.\n"
        "- Give the most detail to the last two parts.\n"
        "- End with the question or topic the last part leaves the reader on.\n"
    ),
}

def recap_enabled() -> bool:
    """Whether story recaps are on: the AI switch and their own (read per call)."""
    return llm_setting_truthy("OLLAMA_ENABLED", "false") and env_truthy("STORY_RECAP_ENABLED", "false")


def recap_on_for_book(book: Any) -> bool:
    """Whether Story so far is on for this book, by its own switch or the default.

    A book's switch is ``books.story_recap``: True or False is the reader's
    choice; NULL follows STORY_RECAP_ALL_BOOKS (on unless turned off).
    """
    choice = getattr(book, "story_recap", None)
    if choice is not None:
        return bool(choice)
    return env_truthy("STORY_RECAP_ALL_BOOKS", "true")


def recap_available(book: Any) -> bool:
    """Whether this book shows a recap now: the feature, its switch, and an EPUB to read."""
    return recap_enabled() and recap_on_for_book(book) and has_recap_text(book)


def _recap_filenames(book: Any) -> list[str]:
    """The book's EPUB files a recap can be read from, original first."""
    names = (getattr(book, "original_ebook_filename", None), getattr(book, "ebook_filename", None))
    return [name for name in names if name and str(name).lower().endswith(".epub")]


def has_recap_text(book: Any) -> bool:
    """Whether the book has an EPUB a recap can be written from."""
    return bool(_recap_filenames(book))


def recap_model(llm: Any) -> str:
    """The model recaps use; falls back to the provider's chat model."""
    return os.environ.get("STORY_RECAP_MODEL", "").strip() or llm.chat_model


def text_key(text: str, sections: list[tuple[int, int]]) -> str:
    """Cache identity of the text, its section boundaries and the prompt version."""
    ends = ",".join(str(end) for _start, end in sections)
    return hashlib.sha256(f"recap-v{PROMPT_VERSION}:{ends}\n{text}".encode("utf-8", "replace")).hexdigest()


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
    return sum(1 for _start, end in sections if end / length <= fraction)


def furthest_fraction(states: list[Any]) -> Optional[float]:
    """The reader's furthest position across every service, as a 0-1 fraction."""
    values = (getattr(state, "percentage", None) for state in states or [])
    return max((v for v in values if isinstance(v, (int, float)) and 0 <= v <= 1), default=None)


def _clean_name(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def _match_key(name: str) -> str:
    """How names are compared: case-blind, without a leading article ("The Narrator" == "narrator").

    Every narrator label ("Nameless Narrator", "the first-person narrator") is one name.
    """
    key = re.sub(r"^(the|a|an)\s+", "", name.casefold())
    words = key.replace("-", " ").split()
    if "narrator" in words and set(words) <= _NARRATOR_LABEL_WORDS:
        return "narrator"
    return key


def _is_placeholder(name: str) -> bool:
    return bool(_PLACEHOLDER_NAME.match(name)) or _match_key(name) == "narrator"


def _string_list(value: Any) -> list[str]:
    """Non-empty strings from a JSON list; anything else (a bare string included) gives none."""
    if not isinstance(value, list):
        return []
    return [c for c in (_clean_name(v) for v in value if isinstance(v, str)) if c]


def merge_characters(sections: list[dict]) -> list[dict]:
    """One entry per person across sections, matched by name or alias; the latest description wins.

    When a later part names someone first listed under a label (an alias now, such as
    "The narrator"), the entry takes the real name.
    """
    entries: list[dict] = []
    index: dict[str, dict] = {}
    for number, section in enumerate(sections, 1):
        for person in section.get("characters") or []:
            if not isinstance(person, dict):
                continue
            name = _clean_name(person.get("name"))
            if not name or len(name) > 80 or _GROUP_NAME.search(name):
                continue
            aliases = [a for a in _string_list(person.get("aliases")) if len(a) <= 80]
            keys = [_match_key(k) for k in [name, *aliases]]
            entry = next((index[k] for k in keys if k in index), None)
            if entry is None:
                entry = {"name": name, "aliases": [], "role": "", "description": "", "connections": [],
                         "first": number, "appearances": 0, "_profile_parts": {}}
                entries.append(entry)
            elif _match_key(entry["name"]) in keys[1:] and _match_key(entry["name"]) != keys[0]:
                entry["aliases"].insert(0, entry["name"])
                entry["name"] = name
            entry["appearances"] += 1
            for alias in aliases:
                known = {_match_key(a) for a in entry["aliases"]} | {_match_key(entry["name"])}
                if _match_key(alias) not in known:
                    entry["aliases"].append(alias)
            role = _clean_name(person.get("role"))[:40]
            description = str(person.get("description") or "").strip()
            connections = [c[:120] for c in _string_list(person.get("connections"))]
            for field, value in (("role", role), ("description", description), ("connections", connections[:8])):
                if value:
                    entry[field] = value
                    entry["_profile_parts"][field] = number
            if _is_placeholder(entry["name"]):
                real = next((a for a in entry["aliases"] if not _is_placeholder(a)), None)
                if real:
                    entry["aliases"].remove(real)
                    entry["aliases"].insert(0, entry["name"])
                    entry["name"] = real
            for key in keys + [_match_key(entry["name"])]:
                index.setdefault(key, entry)
    entries = _fold_first_names(entries)
    for entry in entries:
        del entry["_profile_parts"]
    ranked = sorted(entries, key=lambda e: (_ROLE_ORDER.get(e["role"].casefold(), 4), -e["appearances"],
                                            e["first"], e["name"].casefold()))
    return ranked[:_MAX_CHARACTERS]


def _fold_first_names(entries: list[dict]) -> list[dict]:
    """Fold a one-word entry into the only full name that starts with it ("Noah" into "Noah Ashe").

    A surname alone is left apart (it may be a relative), and so is a first name
    two full names share.
    """
    full = [e for e in entries if " " in e["name"]]
    kept = []
    for entry in entries:
        matches = [] if " " in entry["name"] else [
            e for e in full if _match_key(e["name"]).split()[0] == _match_key(entry["name"])]
        if len(matches) != 1:
            kept.append(entry)
            continue
        target = matches[0]
        for alias in [entry["name"], *entry["aliases"]]:
            if _match_key(alias) not in {_match_key(a) for a in target["aliases"]} | {_match_key(target["name"])}:
                target["aliases"].append(alias)
        target["appearances"] += entry["appearances"]
        target["first"] = min(target["first"], entry["first"])
        for field, part in entry["_profile_parts"].items():
            if part > target["_profile_parts"].get(field, 0):
                target[field] = entry[field]
                target["_profile_parts"][field] = part
    return kept


def book_type(sections: list[dict]) -> str:
    """'fiction' or 'non_fiction', as the first part's answer said; fiction when unsure."""
    value = re.sub(r"[\s-]+", "_", str((sections[0] if sections else {}).get("book_type") or "").strip().lower())
    return "non_fiction" if value in ("non_fiction", "nonfiction") else "fiction"


def _known_people(characters: list[dict]) -> str:
    lines = []
    for person in characters[:_MANIFEST_CHARACTERS]:
        aka = f" (also {', '.join(person['aliases'][:3])})" if person["aliases"] else ""
        role = f" [{person['role']}]" if person["role"] else ""
        lines.append(f"- {person['name']}{aka}{role}: {person['description'][:_MANIFEST_DESCRIPTION_CHARS]}")
    if not lines:
        return ""
    return "Known so far (list one again only when it changes):\n" + "\n".join(lines) + "\n"


def _section_prompt(text: str, cached: list[dict]) -> str:
    previous = cached[-1].get("summary") if cached else None
    context = f" (what happened just before it: {previous})" if previous else ""
    if cached:
        kind = book_type(cached)
        type_line, type_field = f"This book is {kind.replace('_', '-')}.\n", ""
        summary_task, people = _SUMMARY_TASK[kind], _PEOPLE[kind]
    else:
        type_line = 'First decide whether the book is fiction or non-fiction and give it as "book_type".\n'
        type_field = '"book_type": "fiction or non_fiction", '
        summary_task = f"If fiction: {_SUMMARY_TASK['fiction']} If non-fiction: {_SUMMARY_TASK['non_fiction']}"
        people = "Use the corresponding guide:\nFiction:\n" + _PEOPLE["fiction"] + "Non-fiction:\n" + _PEOPLE["non_fiction"]
    return _SECTION_PROMPT.format(
        which="the next" if cached else "the opening", context=context, book_type=type_line, known=_known_people(merge_characters(cached)),
        summary_task=summary_task, people=people, type_field=type_field, text=text,
    )


def _recap_text(result: Any) -> str:
    """The rollup answer as text: paragraphs joined by blank lines (a plain string is accepted too)."""
    value = result.get("recap") if isinstance(result, dict) else None
    if isinstance(value, list):
        return "\n\n".join(p.strip() for p in value if isinstance(p, str) and p.strip())
    return str(value or "").strip()


def _rollup_prompt(cached: list[dict]) -> str:
    kind = book_type(cached)
    cast = []
    for person in merge_characters(cached)[:12]:
        notes = ([person["role"]] if person["role"] else []) + [f"also called {a}" for a in person["aliases"][:2]]
        cast.append(f"{person['name']} ({'; '.join(notes)})" if notes else person["name"])
    parts = "\n".join(f"{i}. {c.get('summary', '')}" for i, c in enumerate(cached, 1))
    return _ROLLUP_PROMPT.format(
        kind="novel" if kind == "fiction" else "non-fiction book",
        cast=f" Main people: {', '.join(cast)}." if cast else "",
        shape=_ROLLUP_SHAPE[kind], parts=parts,
    )


class StoryRecapService:
    """Builds and serves cached section summaries for one book text at a time."""

    _build_lock = threading.Lock()
    _building: dict[str, dict] = {}
    _waiting: dict[str, tuple[str, Optional[float], int]] = {}
    _failed_at: dict[str, float] = {}
    _unreadable = LRUCache(capacity=256)

    def __init__(self, database_service: Any, ebook_parser: Any, llm: Any, alignment: Any = None) -> None:
        self.db = database_service
        self.parser = ebook_parser
        self.llm = llm
        self.alignment = alignment

    def _book_text(self, book: Any) -> Optional[tuple[str, list[dict]]]:
        for filename in _recap_filenames(book):
            retry_after = self._unreadable.get(filename)
            if retry_after is not None and time.monotonic() < retry_after:
                continue
            try:
                text, spine_map = self.parser.extract_text_and_map(self.parser.resolve_book_path(filename))
            except FileNotFoundError:
                text = ""
            if text and not text.isspace():
                self._unreadable.delete(filename)
                return text, spine_map
            self._unreadable.put(filename, time.monotonic() + _RETRY_AFTER_SECONDS)
        return None

    def reader_fraction(self, book: Any, states: list[Any]) -> Optional[float]:
        """Return the furthest available position on the recap EPUB's text axis."""
        audio_clients = _AUDIO_CLIENTS.values()
        ebook = furthest_fraction([s for s in states if s.client_name not in audio_clients])
        primary = _AUDIO_CLIENTS.get(getattr(book, "audio_source", None) or "ABS")
        timestamps = (s.timestamp for s in states if s.client_name == primary)
        latest = max((ts for ts in timestamps if isinstance(ts, (int, float)) and 0 < ts < math.inf), default=0)
        if self.alignment is None or not latest:
            return ebook
        length = self.db.get_story_recap_alignment_length(book.abs_id)
        loaded = self._book_text(book) if length else None
        if loaded is None or len(loaded[0]) != length:
            return ebook
        char = self.alignment.get_char_for_time(book.abs_id, latest)
        if char is None or not 0 <= char <= length:
            return ebook
        # Reverse lookup clamps to the first anchor, which can still be ahead
        # of a listener whose audiobook starts before the matched text.
        matched_at = self.alignment.get_time_for_char(book.abs_id, char)
        if matched_at is None or matched_at > latest:
            return ebook
        return max(ebook or 0, char / length)

    def view(self, book: Any, fraction: Optional[float]) -> dict:
        """What the reader may see now, and whether more is being prepared."""
        loaded = self._book_text(book)
        if loaded is None:
            return {"state": "unavailable"}
        text, spine_map = loaded
        sections = plan_sections(text, spine_map)
        key = text_key(text, sections)
        wanted = sections_read(sections, len(text), fraction)
        if wanted == 0:
            return {"state": "not_started"}
        cached = self.db.get_story_recap_sections(key, wanted)
        done = len(cached)
        rollup = self.db.get_story_recap_rollup(key, done) if done else None
        through = sections[done - 1][1] / len(text) if done else 0.0
        ready = done == wanted and bool(rollup)
        with self._build_lock:
            building = key in self._building or key in self._waiting
        return {
            "state": "ready" if ready else "building",
            "recap": rollup,
            "parts": [{"summary": s.get("summary", "")} for s in cached],
            "characters": merge_characters(cached),
            "through": round(through, 4),
            "done": done,
            "total": wanted,
            "building": building and not ready,
        }

    def reader_view(self, book: Any, states: list[Any]) -> dict:
        """The view for this reader's furthest position, starting the build (one part ahead) when parts are missing."""
        fraction = self.reader_fraction(book, states)
        view = self.view(book, fraction)
        state = view.get("state")
        if state == "building" or (state in ("not_started", "ready") and fraction):
            requested = self.ensure_built(book, fraction, ahead=1)
            if state == "building":
                if requested:
                    view["building"] = True
                else:
                    view = self.view(book, fraction)
        return view

    def ensure_built(self, book: Any, fraction: Optional[float], ahead: int = 0) -> bool:
        """Start building this book in the background; False when nothing to do.

        Builds every part that ends before ``fraction`` plus ``ahead`` more, with the
        recap for both the reader's count and the prebuilt count, so crossing into the
        next part needs no wait. Prefetching (``ahead``) starts once the reader is past
        ``_PREFETCH_FROM``.
        """
        loaded = self._book_text(book)
        if loaded is None:
            return False
        text, spine_map = loaded
        sections = plan_sections(text, spine_map)
        key = text_key(text, sections)
        read = sections_read(sections, len(text), fraction)
        if ahead and (fraction or 0) < _PREFETCH_FROM:
            ahead = 0
        wanted = min(read + ahead, len(sections))
        if wanted == 0:
            return False
        rollups = {n for n in (read, wanted) if n}
        done = len(self.db.get_story_recap_sections(key, wanted))
        if done == wanted and all(self.db.get_story_recap_rollup(key, n) for n in rollups):
            return False
        with self._build_lock:
            failed_at = self._failed_at.get(key)
            if failed_at is not None and time.monotonic() - failed_at < _RETRY_AFTER_SECONDS:
                return False
            if key in self._building:
                self._building[key]["wanted"] = max(self._building[key]["wanted"], wanted)
                self._building[key]["rollups"] |= rollups
                return True
            if len(self._building) >= _MAX_PENDING_BUILDS:
                abs_id = getattr(book, "abs_id", None)
                if not abs_id:
                    return False
                queued = self._waiting.get(key)
                if queued is None:
                    logger.info("📖 Story recap: '%s' waits, %d books already being written",
                                getattr(book, "abs_title", ""), len(self._building))
                else:
                    fraction = max(fraction or 0, queued[1] or 0)
                    ahead = max(ahead, queued[2])
                self._waiting[key] = (abs_id, fraction, ahead)
                return True
            self._waiting.pop(key, None)
            self._failed_at.pop(key, None)
            build = {"wanted": wanted, "rollups": rollups, "title": getattr(book, "abs_title", "")}
            self._building[key] = build
            try:
                threading.Thread(
                    target=self._build, args=(key, text, sections, build), daemon=True, name="story-recap",
                ).start()
            except Exception:
                self._building.pop(key)
                raise
        return True

    _gpu_lock = threading.Lock()

    def _build(self, key: str, text: str, sections: list[tuple[int, int]], build: dict) -> None:
        title = build["title"]
        try:
            with self._gpu_lock:
                while True:
                    with self._build_lock:
                        wanted = build["wanted"]
                        rollups = set(build["rollups"])
                    cached = self.db.get_story_recap_sections(key, wanted)
                    through = next((n for n in sorted(rollups)
                                    if n <= len(cached) and not self.db.get_story_recap_rollup(key, n)), None)
                    if through is not None:
                        model = recap_model(self.llm)
                        recap = _recap_text(self.llm.recap_json(_rollup_prompt(cached[:through]), model=model))
                        if not recap:
                            logger.warning("📖 Story recap: summary through part %d of '%s' failed", through, title)
                            return
                        self.db.save_story_recap_rollup(key, through, model, recap)
                        continue
                    if len(cached) < wanted:
                        index = len(cached)
                        start, end = sections[index]
                        model = recap_model(self.llm)
                        result = self.llm.recap_json(_section_prompt(text[start:end], cached), model=model)
                        if not isinstance(result, dict) or not str(result.get("summary") or "").strip():
                            logger.warning("📖 Story recap: section %d of '%s' failed; stopping for now",
                                           index + 1, title)
                            return
                        payload = {
                            "summary": str(result["summary"]).strip(),
                            "characters": result.get("characters") if isinstance(result.get("characters"), list) else [],
                        }
                        if index == 0:
                            payload["book_type"] = book_type([result])
                        self.db.save_story_recap_section(key, index, start, end, model, payload)
                        continue
                    with self._build_lock:
                        if build["wanted"] != wanted or not build["rollups"] <= rollups:
                            continue
                        self._building.pop(key)
                    logger.info("📖 Story recap: '%s' ready through part %d", title, wanted)
                    return
        except Exception as e:
            logger.error("📖 Story recap build failed: %s", e, exc_info=True)
        finally:
            with self._build_lock:
                if self._building.get(key) is build:
                    self._failed_at[key] = time.monotonic()
                    self._building.pop(key)
            self._start_waiting()

    def _start_waiting(self) -> None:
        """Start books that waited for a free build slot, oldest first, until the slots are full again."""
        while True:
            with self._build_lock:
                if not self._waiting or len(self._building) >= _MAX_PENDING_BUILDS:
                    return
                key = next(iter(self._waiting))
                abs_id, fraction, ahead = self._waiting.pop(key)
            try:
                book = self.db.get_book(abs_id)
                if book is not None and recap_on_for_book(book):
                    self.ensure_built(book, fraction, ahead=ahead)
            except Exception as e:
                logger.warning("📖 Story recap: waiting book %s could not start: %s", abs_id, e, exc_info=True)


class StoryRecapPrefetcher:
    """Post-sync-cycle hook: keeps every recap one part ahead of its furthest reader.

    Uses the progress-write log, so it only looks at books whose progress moved
    since the last cycle. Parts are shared, so the furthest reader of a book sets
    how far it is built; what each reader sees stays gated by their own position.
    """

    def __init__(self, database_service: Any, parser_factory: Any, llm_factory: Any, alignment: Any = None) -> None:
        self.db = database_service
        self.parser_factory = parser_factory
        self.llm_factory = llm_factory
        self.alignment = alignment
        self._seq = database_service.progress_write_seq()
        self._lock = threading.Lock()

    def __call__(self) -> None:
        with self._lock:
            abs_ids, self._seq = self.db.progress_written_after(self._seq)
        if abs_ids and recap_enabled():
            threading.Thread(target=self.prefetch, args=(abs_ids,), daemon=True, name="story-recap-check").start()

    def prefetch(self, abs_ids: list[str]) -> None:
        """Ask for one part past the furthest reader of each of these books."""
        furthest: dict[str, list] = {}
        try:
            for state in self.db.get_all_states(abs_ids=abs_ids):
                furthest.setdefault(state.abs_id, []).append(state)
            service = StoryRecapService(self.db, self.parser_factory(), self.llm_factory(), self.alignment)
        except Exception as e:
            logger.warning("📖 Story recap: prefetch failed: %s", e, exc_info=True)
            return
        for abs_id, states in furthest.items():
            try:
                book = self.db.get_book(abs_id)
                if book is not None and recap_on_for_book(book):
                    fraction = service.reader_fraction(book, states)
                    if fraction:
                        service.ensure_built(book, fraction, ahead=1)
            except Exception as e:
                logger.warning("📖 Story recap: prefetch failed: %s (book %s)", e, abs_id, exc_info=True)
