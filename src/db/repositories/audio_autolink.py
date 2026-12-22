"""Reader-scoped removal markers for audio auto-link."""

import math

from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Session

from src.db.models import AudioAutolinkRemoval, Book, UserBook
from src.utils.time_utils import utcnow


class AudioAutolinkMixin:
    """Persist intentional removals and guard automatic audiobook discovery."""

    def record_audio_autolink_removal(
        self, user_id: int, audio_source: str, audio_source_id: str,
        progress_fraction: float | None,
    ) -> None:
        """Remember a removal without consulting the remote audio provider."""
        if progress_fraction is not None and not (
            math.isfinite(progress_fraction) and 0 <= progress_fraction <= 1
        ):
            progress_fraction = None
        with self.get_session() as session:
            stmt = insert(AudioAutolinkRemoval).values(
                user_id=user_id, audio_source=audio_source,
                audio_source_id=audio_source_id,
                progress_fraction_at_removal=progress_fraction, removed_at=utcnow(),
            )
            session.execute(stmt.on_conflict_do_update(
                index_elements=["user_id", "audio_source", "audio_source_id"],
                set_={"progress_fraction_at_removal": progress_fraction, "removed_at": stmt.excluded.removed_at},
            ))

    def get_audio_autolink_removal(
        self, user_id: int, audio_source: str, audio_source_id: str,
    ) -> AudioAutolinkRemoval | None:
        """Return this reader's marker, if any."""
        with self.get_session() as session:
            row = session.get(AudioAutolinkRemoval, (user_id, audio_source, audio_source_id))
            if row is not None:
                session.expunge(row)
            return row

    def clear_audio_autolink_removal(
        self, user_id: int, audio_source: str, audio_source_id: str,
    ) -> None:
        """Clear a marker when this reader explicitly or automatically maps the item."""
        with self.get_session() as session:
            self._clear_audio_autolink_removal_in_session(session, user_id, audio_source, audio_source_id)

    @staticmethod
    def _clear_audio_autolink_removal_in_session(
        session: Session, user_id: int, audio_source: str, audio_source_id: str,
    ) -> None:
        if user_id is not None and audio_source and audio_source_id:
            session.query(AudioAutolinkRemoval).filter_by(
                user_id=user_id, audio_source=audio_source, audio_source_id=audio_source_id,
            ).delete(synchronize_session=False)

    def _clear_mapped_audio_removal_in_session(
        self, session: Session, user_id: int, book: Book,
    ) -> None:
        if user_id is None or not session.query(UserBook).filter_by(
            user_id=user_id, abs_id=book.abs_id,
        ).first():
            return
        source = book.audio_source
        source_id = book.audio_source_id
        if not source and book.sync_mode != "ebook_only" and not book.abs_id.startswith("ebook-"):
            source, source_id = "ABS", book.abs_id
        if source == "ABS" and not source_id:
            source_id = book.abs_id
        if source == "BookOrbit":
            source_id = self._resolve_bookorbit_audio_id_in_session(session, user_id, book)
        if source in ("ABS", "BookOrbit"):
            self._clear_audio_autolink_removal_in_session(session, user_id, source, source_id)

    def audio_autolink_allowed(
        self, user_id: int, source: str, source_id: str, progress_fraction: float,
    ) -> bool:
        """Accept only a new, non-dismissed listening event in the allowed range."""
        if user_id is None or not isinstance(progress_fraction, (int, float)) or not 0.01 <= progress_fraction <= 0.70:
            return False
        suggestion_id = source_id if source == "ABS" else f"{source.lower()}:{source_id}"
        if self.suggestion_exists(suggestion_id, user_id=user_id):
            return False
        marker = self.get_audio_autolink_removal(user_id, source, source_id)
        if marker is None:
            return True
        previous = marker.progress_fraction_at_removal
        # Without a stored observation there is no evidence of a one-point advance.
        return previous is not None and progress_fraction - previous >= 0.01 - 1e-12
