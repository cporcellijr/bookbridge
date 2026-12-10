import json
import logging
import re
from contextlib import contextmanager
from contextvars import ContextVar
from threading import RLock
from typing import List, Optional

from sqlalchemy import or_

from ..models import (
    Book,
    KosyncDocument,
    PendingSuggestion,
    ShelfWatchScan,
)
from src.utils.ebook_sources import WATCH_SUGGESTION_ORIGINS, watch_suggestion_key
from src.utils.time_utils import utcnow

logger = logging.getLogger('src.db.database_service')
_watch_write_lock = RLock()
_watch_approval_active: ContextVar[bool] = ContextVar('watch_approval_active', default=False)


def _ordinary_suggestion():
    return or_(PendingSuggestion.origin.is_(None), PendingSuggestion.origin.notin_(WATCH_SUGGESTION_ORIGINS))


def _watch_priority(row: PendingSuggestion) -> tuple:
    return (row.status == 'pending', row.origin != 'shelf_watch', row.id)

class SuggestionsMixin:
    """Database operations for suggestions."""

    def _suggestion_owner_clause(self, uid: Optional[int]):
        """Owner filter for pending suggestions; NULL-owner rows belong to the default user."""
        if uid is not None and uid == self._default_user_id():
            return or_(PendingSuggestion.user_id == uid, PendingSuggestion.user_id.is_(None))
        return PendingSuggestion.user_id == uid

    def get_pending_suggestion(self, source_id: str, user_id: Optional[int] = None) -> Optional[PendingSuggestion]:
        """Get a user's pending suggestion by source ID (e.g. ABS ID). Only returns pending, not dismissed."""
        uid = self._resolve_uid(user_id)
        with self.get_session() as session:
            suggestion = session.query(PendingSuggestion).filter(
                PendingSuggestion.source_id == source_id,
                PendingSuggestion.status == 'pending',
                _ordinary_suggestion(),
                self._suggestion_owner_clause(uid),
            ).first()
            if suggestion:
                session.expunge(suggestion)
            return suggestion

    def _watch_rows(self, session, uid: int | None):
        return session.query(PendingSuggestion).filter(
            PendingSuggestion.origin.in_(WATCH_SUGGESTION_ORIGINS),
            self._suggestion_owner_clause(uid),
        ).all()

    def _watch_row(self, session, uid: int | None, key: str) -> PendingSuggestion | None:
        rows = self._watch_rows(session, uid)
        identities = {row.watch_key for row in rows if row.source_id == key and row.watch_key}
        if key.startswith('watch:'):
            identities = {key}
        if len(identities) != 1:
            return None
        identity = identities.pop()
        return min((row for row in rows if row.watch_key == identity), key=_watch_priority, default=None)

    def get_watch_suggestion(self, key: str, user_id: int | None = None) -> PendingSuggestion | None:
        """Find the reader's watch record by canonical key or an unambiguous legacy ID."""
        uid = self._resolve_uid(user_id)
        with self.get_session() as session:
            row = self._watch_row(session, uid, key)
            if row:
                session.expunge(row)
            return row

    def save_watch_suggestion(self, suggestion: PendingSuggestion, user_id: int | None = None) -> bool:
        """Keep the original snapshot and state, adding shelf and acquisition provenance."""
        uid = self._resolve_uid(user_id)
        with _watch_write_lock, self.get_session() as session:
            existing = self._watch_row(session, uid, suggestion.source_id)
            if existing is None:
                suggestion.user_id = uid
                session.add(suggestion)
                return True
            if existing.approval_consumed:
                # A consumed record blocks only while a mapping still holds the watched ebook.
                watched_id = str(existing.origin_metadata.get('grimmory_id') or '')
                if any(watch_suggestion_key(book.ebook_source, book.ebook_source_id) == existing.watch_key
                       for book in session.query(Book).filter(Book.ebook_source_id == watched_id)):
                    return False
                session.delete(existing)
                session.flush()
                suggestion.user_id = uid
                session.add(suggestion)
                return True
            if existing.status != 'pending':
                return False
            metadata = existing.origin_metadata
            incoming = suggestion.origin_metadata
            if suggestion.origin == 'shelf_watch' and existing.origin != 'shelf_watch':
                existing.origin = 'shelf_watch'
                for field in ('watch_shelf', 'destination_shelf'):
                    if incoming.get(field):
                        metadata[field] = incoming[field]
            request_id = incoming.get('acquisition_request_id')
            if request_id is not None:
                def audio_key(match):
                    return match.get('bridge_key') or match.get('audio_source_id')

                saved_matches = existing.matches
                saved_keys = [audio_key(match) for match in saved_matches]
                original_keys = list(saved_keys)
                # An arrival missing from the saved snapshot joins it, after the saved
                # candidates, tagged with the request that delivered it.
                arrived = [dict(match, acquisition_request_id=request_id) for match in suggestion.matches
                           if audio_key(match) and audio_key(match) not in saved_keys]
                if arrived:
                    existing.matches_json = json.dumps(saved_matches + arrived)
                    saved_keys += [audio_key(match) for match in arrived]
                offered_keys = {audio_key(match) for match in suggestion.matches}
                allowed = [key for key in saved_keys if key and key in offered_keys]
                if not allowed:
                    return False
                requests = metadata.setdefault('acquisition_review_audio', {})
                old_request = metadata.get('acquisition_request_id')
                if old_request is not None:
                    requests.setdefault(str(old_request), original_keys)
                else:
                    metadata['acquisition_request_id'] = request_id
                requests.setdefault(str(request_id), allowed)
            existing.origin_metadata_json = json.dumps(metadata)
            return True

    def promote_watch_suggestion(self, key: str, watch_shelf: str, destination_shelf: str,
                                 user_id: int | None = None) -> bool:
        """Record shelf membership even when Continue Reading already scanned the book."""
        uid = self._resolve_uid(user_id)
        with _watch_write_lock, self.get_session() as session:
            row = self._watch_row(session, uid, key)
            if row is None or row.approval_consumed:
                return False
            if row.status == 'pending' and row.origin == 'reading_watch':
                row.origin = 'shelf_watch'
                metadata = row.origin_metadata
                metadata.update(watch_shelf=watch_shelf, destination_shelf=destination_shelf)
                row.origin_metadata_json = json.dumps(metadata)
            return True

    def set_watch_suggestion_status(self, key: str, status: str, user_id: int | None = None,
                                    *, approved: dict | None = None, expect_id: int | None = None) -> bool:
        """Transition a pending watch record once, optionally recording its exact approval.

        ``expect_id`` refuses a different row than the one the caller validated.
        """
        uid = self._resolve_uid(user_id)
        with _watch_write_lock, self.get_session() as session:
            row = self._watch_row(session, uid, key)
            if not row or row.status != 'pending' or (expect_id is not None and row.id != expect_id):
                return False
            row.status = status
            if approved:
                metadata = row.origin_metadata
                metadata['watch_approval'] = approved
                row.origin_metadata_json = json.dumps(metadata)
            return True

    def record_watch_forge(self, key: str, item: dict, user_id: int | None = None) -> bool:
        """Keep Forge & Match's approval attached to the original suggestion across restarts."""
        uid = self._resolve_uid(user_id)
        with _watch_write_lock, self.get_session() as session:
            row = self._watch_row(session, uid, key)
            if (not row or row.status != 'pending' or row.id != item.get('watch_review_id')
                    or row.action_source_id != key or not isinstance(item.get('watch_job_id'), int)):
                return False
            if row.user_id is None:
                row.user_id = uid
            metadata = row.origin_metadata
            metadata['watch_forge'] = {field: item.get(field) for field in (
                'watch_review_id', 'watch_review_source_id', 'watch_job_id',
                'bridge_key', 'audio_source', 'audio_source_id', 'audio_provider_book_id',
                'audio_provider_file_id', 'ebook_source', 'ebook_source_id',
                'ebook_source_file_id', 'ebook_filename')}
            row.origin_metadata_json = json.dumps(metadata)
            return True

    def get_watch_forge_suggestions(self, abs_id: str) -> list[PendingSuggestion]:
        """Find persisted watch approvals for this Forge mapping, including canceled ones."""
        with self.get_session() as session:
            rows = session.query(PendingSuggestion).filter(
                PendingSuggestion.origin.in_(WATCH_SUGGESTION_ORIGINS),
                PendingSuggestion.origin_metadata_json.contains('"watch_forge"'),
            ).all()
            found = []
            for row in rows:
                metadata = row.origin_metadata
                item = metadata.get('watch_forge') if isinstance(metadata, dict) else None
                if isinstance(item, dict) and item.get('bridge_key') == abs_id:
                    session.expunge(row)
                    found.append(row)
            return found

    def get_acquisition_review_suggestions(self, user_id: int, request_id: int) -> List[PendingSuggestion]:
        """Return a user's completed BookOrbit review records for one acquisition request."""
        uid = self._resolve_uid(user_id)
        with self.get_session() as session:
            rows = session.query(PendingSuggestion).filter(
                PendingSuggestion.status == 'dismissed',
                self._suggestion_owner_clause(uid),
            ).all()
            reviewed = []
            for row in rows:
                metadata = row.origin_metadata
                if (row.origin in WATCH_SUGGESTION_ORIGINS and isinstance(metadata, dict)
                        and (metadata.get('acquisition_request_id') == request_id
                             or str(request_id) in (metadata.get('acquisition_review_audio') or {}))):
                    session.expunge(row)
                    reviewed.append(row)
            return reviewed

    def suggestion_exists(self, source_id: str, user_id: Optional[int] = None) -> bool:
        """Check if any suggestion exists for source_id and user (pending or dismissed)."""
        uid = self._resolve_uid(user_id)
        with self.get_session() as session:
            return session.query(PendingSuggestion).filter(
                PendingSuggestion.source_id == source_id,
                self._suggestion_owner_clause(uid),
                _ordinary_suggestion(),
            ).first() is not None

    def save_pending_suggestion(self, suggestion: PendingSuggestion, user_id: Optional[int] = None) -> PendingSuggestion:
        """Save or update a pending suggestion, upserting by (owner, source_id)."""
        uid = self._resolve_uid(user_id if user_id is not None else suggestion.user_id)
        with self.get_session() as session:
            existing = session.query(PendingSuggestion).filter(
                PendingSuggestion.source_id == suggestion.source_id,
                self._suggestion_owner_clause(uid),
                PendingSuggestion.origin.in_(WATCH_SUGGESTION_ORIGINS)
                if suggestion.origin in WATCH_SUGGESTION_ORIGINS else _ordinary_suggestion(),
            ).first()

            if existing:
                for attr in ['source', 'title', 'author', 'cover_url', 'matches_json',
                             'status', 'origin', 'origin_metadata_json']:
                    if hasattr(suggestion, attr):
                        setattr(existing, attr, getattr(suggestion, attr))
                if existing.user_id is None:
                    existing.user_id = uid
                session.flush()
                session.refresh(existing)
                session.expunge(existing)
                return existing
            else:
                suggestion.user_id = uid
                session.add(suggestion)
                session.flush()
                session.refresh(suggestion)
                session.expunge(suggestion)
                return suggestion

    def is_hash_linked_to_device(self, doc_hash: str) -> bool:
        """Check if a document hash is actively linked to a device document."""
        if not doc_hash:
            return False
            
        with self.get_session() as session:
            return session.query(KosyncDocument).filter(
                KosyncDocument.document_hash == doc_hash
            ).count() > 0

    def get_all_pending_suggestions(self, user_id: Optional[int] = None,
                                    all_users: bool = False) -> List[PendingSuggestion]:
        """Get a user's pending suggestions (every user's when ``all_users``, e.g. cache cleanup)."""
        uid = None if all_users else self._resolve_uid(user_id)
        with self.get_session() as session:
            query = session.query(PendingSuggestion).filter(
                or_(PendingSuggestion.status == 'pending', PendingSuggestion.origin.in_(WATCH_SUGGESTION_ORIGINS))
            )
            if not all_users:
                query = query.filter(self._suggestion_owner_clause(uid))
            rows = query.order_by(PendingSuggestion.created_at.desc()).all()
            watch_rows = {}
            for row in rows:
                if row.watch_key:
                    key = ((row.user_id or self._default_user_id()) if all_users else uid, row.watch_key)
                    current = watch_rows.get(key)
                    if current is None or _watch_priority(row) < _watch_priority(current):
                        watch_rows[key] = row
            superseded = {row.id for row in rows if row.watch_key} - {row.id for row in watch_rows.values()}
            suggestions = [row for row in rows if row.status == 'pending' and row.id not in superseded]
            for s in suggestions:
                session.expunge(s)
            return suggestions

    def get_ignored_suggestion_source_ids(self, user_id: Optional[int] = None) -> List[str]:
        """Get source IDs the user never wants suggested again."""
        uid = self._resolve_uid(user_id)
        with self.get_session() as session:
            rows = session.query(PendingSuggestion.source_id).filter(
                PendingSuggestion.status == 'ignored',
                self._suggestion_owner_clause(uid),
                _ordinary_suggestion(),
            ).all()
            return [row[0] for row in rows if row and row[0]]

    def dismiss_suggestion(self, source_id: str, user_id: Optional[int] = None) -> bool:
        """Mark a user's suggestion as dismissed."""
        uid = self._resolve_uid(user_id)
        with self.get_session() as session:
            suggestion = session.query(PendingSuggestion).filter(
                PendingSuggestion.source_id == source_id,
                self._suggestion_owner_clause(uid),
                _ordinary_suggestion(),
            ).first()
            self._retire_watch_for_mapping(session, source_id, uid)
            if suggestion:
                suggestion.status = 'dismissed'
                # The context manager does commit on exit.
                return True
            return False

    def _retire_watch_for_mapping(self, session, abs_id: str, uid: int | None) -> None:
        """Retire the reader's pending watch row for the exact ebook a saved mapping holds."""
        if _watch_approval_active.get():
            return
        book = session.query(Book).filter(Book.abs_id == abs_id).first()
        key = watch_suggestion_key(book.ebook_source, book.ebook_source_id) if book else None
        if not key:
            return
        for row in self._watch_rows(session, uid):
            metadata = row.origin_metadata
            file_id = metadata.get('ebook_file_id')
            if (row.watch_key != key or row.status != 'pending'
                    or (file_id is not None and str(file_id) != str(book.ebook_source_file_id or ''))):
                continue
            row.status = 'dismissed'
            metadata['watch_approval'] = {
                'bridge_key': book.abs_id, 'audio_source': book.audio_source,
                'audio_source_id': book.audio_source_id,
                'audio_provider_book_id': book.audio_provider_book_id or book.audio_source_id,
                'audio_provider_file_id': book.audio_provider_file_id,
                'ebook_source': book.ebook_source, 'ebook_source_id': book.ebook_source_id,
                'ebook_source_file_id': book.ebook_source_file_id,
                'ebook_filename': book.original_ebook_filename or book.ebook_filename,
            }
            row.origin_metadata_json = json.dumps(metadata)
            logger.info("Watch suggestion %s retired: its ebook was paired through an ordinary mapping (%s)",
                        row.watch_key, abs_id)

    def ignore_suggestion(self, source_id: str, user_id: Optional[int] = None) -> bool:
        """Mark a user's suggestion as never ask."""
        uid = self._resolve_uid(user_id)
        with self.get_session() as session:
            suggestion = session.query(PendingSuggestion).filter(
                PendingSuggestion.source_id == source_id,
                self._suggestion_owner_clause(uid),
                _ordinary_suggestion(),
            ).first()
            if suggestion:
                suggestion.status = 'ignored'
                return True
            return False

    def watch_approval_lock(self) -> RLock:
        """Serialize watch approval against concurrent dismissal and watch updates."""
        return _watch_write_lock

    @contextmanager
    def watch_approval_scope(self):
        """Mark this thread's mapping saves as a watch approval, which finishes its own row."""
        token = _watch_approval_active.set(True)
        try:
            yield
        finally:
            _watch_approval_active.reset(token)

    def _reader_scan_key(self, book_key: str, user_id: int | None) -> str:
        uid = self._resolve_uid(user_id)
        return f'reader:{uid}:{book_key}' if uid is not None else str(book_key)

    def get_shelf_watch_scan(self, grimmory_book_id: str, user_id: int | None = None) -> Optional[ShelfWatchScan]:
        """Look up the most recent shelf-watch scan record for a Grimmory book."""
        with self.get_session() as session:
            row = session.query(ShelfWatchScan).filter(
                ShelfWatchScan.grimmory_book_id == self._reader_scan_key(grimmory_book_id, user_id)
            ).first()
            if row:
                session.expunge(row)
            return row

    def upsert_shelf_watch_scan(self, grimmory_book_id: str, grimmory_filename: str,
                                top_score: Optional[float], status: str, user_id: int | None = None) -> ShelfWatchScan:
        """Insert or update the throttle row for a Grimmory book. Sets last_scan_at = utcnow."""
        gid = self._reader_scan_key(grimmory_book_id, user_id)
        with self.get_session() as session:
            existing = session.query(ShelfWatchScan).filter(
                ShelfWatchScan.grimmory_book_id == gid
            ).first()
            now = utcnow()
            if existing:
                existing.grimmory_filename = grimmory_filename
                existing.last_scan_at = now
                existing.last_top_score = top_score
                existing.last_status = status
                session.flush()
                session.refresh(existing)
                session.expunge(existing)
                return existing
            row = ShelfWatchScan(
                grimmory_book_id=gid,
                grimmory_filename=grimmory_filename,
                last_scan_at=now,
                last_top_score=top_score,
                last_status=status,
            )
            session.add(row)
            session.flush()
            session.refresh(row)
            session.expunge(row)
            return row

    def delete_shelf_watch_scan(self, grimmory_book_id: str, user_id: int | None = None) -> bool:
        """Delete the shelf-watch throttle row for a Grimmory book.

        Without ``user_id`` every reader's row for the book goes (a mapping delete
        resets the book for all of them). Returns True if at least one row was
        deleted, False otherwise (including when the id is falsy/empty).
        """
        if not grimmory_book_id:
            return False
        key = str(grimmory_book_id)
        with self.get_session() as session:
            if user_id is not None:
                gid = self._reader_scan_key(key, user_id)
                return session.query(ShelfWatchScan).filter(
                    ShelfWatchScan.grimmory_book_id == gid
                ).delete(synchronize_session=False) > 0
            reader_row = re.compile(rf'reader:\d+:{re.escape(key)}')
            ids = [row.grimmory_book_id for row in session.query(ShelfWatchScan).filter(
                or_(ShelfWatchScan.grimmory_book_id == key, ShelfWatchScan.grimmory_book_id.like('reader:%'))
            ).all() if row.grimmory_book_id == key or reader_row.fullmatch(row.grimmory_book_id)]
            if not ids:
                return False
            session.query(ShelfWatchScan).filter(ShelfWatchScan.grimmory_book_id.in_(ids)).delete(synchronize_session=False)
            return True

    def clear_stale_suggestions(self, user_id: Optional[int] = None) -> int:
        """
        Delete a user's pending suggestions that are not for books in our bridge.
        A suggestion is 'stale' if its source_id (ABS ID) is not in our books table.
        Ignored ("Never") and dismissed (reviewed) rows are the user's records and are kept.
        """
        uid = self._resolve_uid(user_id)
        with self.get_session() as session:
            from sqlalchemy import not_

            stale_query = session.query(PendingSuggestion).filter(
                self._suggestion_owner_clause(uid),
                PendingSuggestion.status == 'pending',
                _ordinary_suggestion(),
                not_(PendingSuggestion.source_id.in_(
                    session.query(Book.abs_id)
                ))
            )

            count = stale_query.count()
            stale_query.delete(synchronize_session=False)

            return count
