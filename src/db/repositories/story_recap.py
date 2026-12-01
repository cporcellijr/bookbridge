import json
from typing import Optional

from ..models import BookAlignment, StoryRecapEntry
from src.utils.time_utils import utcnow


class StoryRecapMixin:
    """Cached LLM story recaps, keyed by a book text's hash (shared by every reader)."""

    def get_story_recap_alignment_length(self, abs_id: str) -> Optional[int]:
        """Text length of a measured alignment whose narration follows ebook order."""
        with self.get_session() as session:
            return session.query(BookAlignment.total_chars).filter(
                BookAlignment.abs_id == abs_id,
                BookAlignment.total_chars > 0,
                BookAlignment.align_method.in_(("ctc", "lexical", "lexical_timed")),
                BookAlignment.segments_json.is_(None),
            ).scalar()

    def get_story_recap_sections(self, text_key: str, limit: int) -> list[dict]:
        """The cached section results ``0..limit-1`` that exist without a gap, in order."""
        with self.get_session() as session:
            rows = session.query(StoryRecapEntry.idx, StoryRecapEntry.payload).filter(
                StoryRecapEntry.text_key == text_key,
                StoryRecapEntry.kind == "section",
                StoryRecapEntry.idx < int(limit),
            ).order_by(StoryRecapEntry.idx).all()
        sections = []
        for idx, payload in rows:
            if idx != len(sections):
                break
            sections.append(json.loads(payload))
        return sections

    def save_story_recap_section(self, text_key: str, idx: int, start: int, end: int,
                                 model: str, payload: dict) -> None:
        """Store one section's summary and characters."""
        self._save_story_recap(text_key, "section", idx, start, end, model, payload)

    def get_story_recap_rollup(self, text_key: str, through: int) -> Optional[str]:
        """The 'story so far' written from sections ``0..through-1``, or None."""
        with self.get_session() as session:
            payload = session.query(StoryRecapEntry.payload).filter(
                StoryRecapEntry.text_key == text_key,
                StoryRecapEntry.kind == "rollup",
                StoryRecapEntry.idx == int(through),
            ).scalar()
        return json.loads(payload).get("recap") if payload else None

    def save_story_recap_rollup(self, text_key: str, through: int, model: str, recap: str) -> None:
        """Store the 'story so far' for the first ``through`` sections."""
        self._save_story_recap(text_key, "rollup", through, None, None, model, {"recap": recap})

    def _save_story_recap(self, text_key, kind, idx, start, end, model, payload) -> None:
        from sqlalchemy.dialects.sqlite import insert as sqlite_insert

        values = {
            "text_key": text_key, "kind": kind, "idx": int(idx), "start_char": start, "end_char": end,
            "model": model, "payload": json.dumps(payload, ensure_ascii=False), "created_at": utcnow(),
        }
        with self.get_session() as session:
            stmt = sqlite_insert(StoryRecapEntry).values(values)
            session.execute(stmt.on_conflict_do_update(
                index_elements=["text_key", "kind", "idx"],
                set_={k: stmt.excluded[k] for k in ("start_char", "end_char", "model", "payload", "created_at")},
            ))
