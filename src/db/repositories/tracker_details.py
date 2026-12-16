from typing import List, Optional
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Session
from ..models import HardcoverDetails, StorygraphDetails, TrackerMatchMiss
import logging

logger = logging.getLogger('src.db.database_service')

class TrackerDetailsMixin:
    """Database operations for tracker details."""

    def get_tracker_match_miss(self, tracker: str, abs_id: str) -> Optional[TrackerMatchMiss]:
        """Read a catalog-level miss."""
        with self.get_session() as session:
            miss = session.get(TrackerMatchMiss, (tracker, abs_id))
            if miss is not None:
                session.expunge(miss)
            return miss

    def record_tracker_match_miss(self, tracker: str, abs_id: str, fingerprint: str, missed_at: float) -> None:
        """Atomically upsert a miss and increment the attempt count."""
        with self.get_session() as session:
            stmt = insert(TrackerMatchMiss).values(
                tracker=tracker, abs_id=abs_id, fingerprint=fingerprint,
                missed_at=missed_at, attempts=1,
            )
            session.execute(stmt.on_conflict_do_update(
                index_elements=["tracker", "abs_id"],
                set_={"fingerprint": stmt.excluded.fingerprint, "missed_at": stmt.excluded.missed_at,
                      "attempts": TrackerMatchMiss.attempts + 1},
            ))

    def clear_tracker_match_miss(self, tracker: str, abs_id: str) -> None:
        """Clear a negative match."""
        with self.get_session() as session:
            self._clear_tracker_match_miss_in_session(session, tracker, abs_id)

    @staticmethod
    def _clear_tracker_match_miss_in_session(session: Session, tracker: str, abs_id: str) -> None:
        session.query(TrackerMatchMiss).filter_by(tracker=tracker, abs_id=abs_id).delete()

    def get_hardcover_details(self, abs_id: str) -> Optional[HardcoverDetails]:
        """Get hardcover details for a book."""
        with self.get_session() as session:
            details = session.query(HardcoverDetails).filter(HardcoverDetails.abs_id == abs_id).first()
            if details:
                session.expunge(details)
            return details

    def save_hardcover_details(self, details: HardcoverDetails) -> HardcoverDetails:
        """Save or update hardcover details."""
        with self.get_session() as session:
            self._clear_tracker_match_miss_in_session(session, "hardcover", details.abs_id)
            existing = session.query(HardcoverDetails).filter(HardcoverDetails.abs_id == details.abs_id).first()

            if existing:
                # Update existing details
                for attr in ['hardcover_book_id', 'hardcover_slug', 'hardcover_edition_id', 'hardcover_pages',
                           'hardcover_audio_seconds', 'isbn', 'asin', 'matched_by']:
                    if hasattr(details, attr):
                        new_value = getattr(details, attr)
                        if new_value is None and getattr(existing, attr) is not None:
                            continue
                        setattr(existing, attr, new_value)
                session.flush()
                session.refresh(existing)
                session.expunge(existing)
                return existing
            else:
                # Create new details
                session.add(details)
                session.flush()
                session.refresh(details)
                session.expunge(details)
                return details

    def delete_hardcover_details(self, abs_id: str) -> bool:
        """Delete hardcover details for a book."""
        with self.get_session() as session:
            details = session.query(HardcoverDetails).filter(HardcoverDetails.abs_id == abs_id).first()
            if details:
                session.delete(details)
                return True
            return False

    def get_all_hardcover_details(self) -> List[HardcoverDetails]:
        """Get all hardcover details."""
        with self.get_session() as session:
            details = session.query(HardcoverDetails).all()
            for detail in details:
                session.expunge(detail)
            return details

    def get_storygraph_details(self, abs_id: str) -> Optional[StorygraphDetails]:
        """Get StoryGraph details for a book."""
        with self.get_session() as session:
            details = session.query(StorygraphDetails).filter(StorygraphDetails.abs_id == abs_id).first()
            if details:
                session.expunge(details)
            return details

    def save_storygraph_details(self, details: StorygraphDetails) -> StorygraphDetails:
        """Save or update StoryGraph details."""
        with self.get_session() as session:
            self._clear_tracker_match_miss_in_session(session, "storygraph", details.abs_id)
            existing = session.query(StorygraphDetails).filter(StorygraphDetails.abs_id == details.abs_id).first()

            if existing:
                for attr in [
                    'storygraph_book_id',
                    'storygraph_url',
                    'storygraph_edition_id',
                    'storygraph_pages',
                    'storygraph_rating',
                    'storygraph_review_count',
                    'storygraph_rating_updated_at',
                    'isbn',
                    'asin',
                    'matched_by',
                ]:
                    if hasattr(details, attr):
                        new_value = getattr(details, attr)
                        if new_value is None and getattr(existing, attr) is not None:
                            continue
                        setattr(existing, attr, new_value)
                session.flush()
                session.refresh(existing)
                session.expunge(existing)
                return existing

            session.add(details)
            session.flush()
            session.refresh(details)
            session.expunge(details)
            return details

    def delete_storygraph_details(self, abs_id: str) -> bool:
        """Delete StoryGraph details for a book."""
        with self.get_session() as session:
            details = session.query(StorygraphDetails).filter(StorygraphDetails.abs_id == abs_id).first()
            if details:
                session.delete(details)
                return True
            return False

    def get_all_storygraph_details(self) -> List[StorygraphDetails]:
        """Get all StoryGraph details."""
        with self.get_session() as session:
            details = session.query(StorygraphDetails).all()
            for detail in details:
                session.expunge(detail)
            return details
