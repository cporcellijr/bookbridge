"""Audio bookmark -> ebook highlight link tracking (annotation hub copies)."""

import logging
from datetime import datetime, timedelta, timezone
from typing import Optional
from sqlalchemy import func

from src.utils.audio_bookmark_sources import AUDIO_BOOKMARK_SOURCES
from ..models import AudioBookmarkLink, KoreaderAnnotation, State
from src.utils.time_utils import utcnow

logger = logging.getLogger('src.db.database_service')

_MAX_KEY_RETRIES = 5
_DT_FORMAT = "%Y-%m-%d %H:%M:%S"


def _link_dict(link: AudioBookmarkLink, hub_deleted: bool) -> dict:
    return {
        "id": link.id, "remote_bookmark_id": link.remote_bookmark_id, "state": link.state,
        "title": link.title, "note": link.note, "position_ms": link.position_ms,
        "doc_md5": link.doc_md5, "ann_key": link.ann_key, "hub_deleted": hub_deleted,
        "provider": link.provider, "remote_book_id": link.remote_book_id,
    }


class AudioBookmarksMixin:
    """Database operations for audio bookmark links and their hub rows."""

    @staticmethod
    def _link_hub_row(session, link: AudioBookmarkLink) -> Optional[KoreaderAnnotation]:
        return (
            session.query(KoreaderAnnotation)
            .filter(
                KoreaderAnnotation.md5 == link.doc_md5,
                KoreaderAnnotation.user_id == link.user_id,
                KoreaderAnnotation.ann_key == link.ann_key,
            )
            .first()
        )

    def get_latest_state_activity_epochs(self, user_id: int, abs_ids: list[str],
                                        since_epoch: float) -> dict[str, float]:
        """Latest recent state activity per claimed book, across all clients."""
        if not abs_ids:
            return {}
        with self.get_session() as session:
            rows = (
                session.query(State.abs_id, func.max(State.last_updated))
                .filter(State.user_id == user_id, State.abs_id.in_(abs_ids),
                        State.last_updated >= since_epoch)
                .group_by(State.abs_id)
                .all()
            )
            return {abs_id: float(updated or 0) for abs_id, updated in rows}

    def list_audio_bookmark_links(self, user_id: int, provider: str, remote_book_id: str,
                                  direction: str = "audio_to_ebook") -> list[dict]:
        """Every link (any state) for one remote book, with whether its hub row is gone."""
        with self.get_session() as session:
            links = (
                session.query(AudioBookmarkLink)
                .filter(
                    AudioBookmarkLink.user_id == user_id,
                    AudioBookmarkLink.provider == provider,
                    AudioBookmarkLink.direction == direction,
                    AudioBookmarkLink.remote_book_id == str(remote_book_id),
                )
                .all()
            )
            out = []
            for link in links:
                row = self._link_hub_row(session, link) if link.state == "active" else None
                out.append(_link_dict(link, hub_deleted=(row is None or bool(row.deleted))
                                      if link.state == "active" else False))
            return out

    def create_audio_bookmark_highlight(self, user_id: int, link_fields: dict, row_fields: dict) -> Optional[dict]:
        """Create the hub row and its link in one transaction.

        ``row_fields`` carries md5, datetime, pos0, pos1, drawer, color, text, note,
        chapter, source_device. Hub timestamps are unique per reader and document;
        ann_key collisions also advance the timestamp. Returns the link dict, or
        None if no free key was found.
        """
        with self.get_session() as session:
            dt = datetime.strptime(row_fields["datetime"], _DT_FORMAT)
            for _ in range(_MAX_KEY_RETRIES + 1):
                dt_str = dt.strftime(_DT_FORMAT)
                ann_key = self.compute_annotation_key(dt_str, row_fields["pos0"])
                taken = (
                    session.query(KoreaderAnnotation.id)
                    .filter(
                        KoreaderAnnotation.md5 == row_fields["md5"],
                        KoreaderAnnotation.user_id == user_id,
                        (KoreaderAnnotation.ann_key == ann_key)
                        | (KoreaderAnnotation.datetime == dt_str),
                    )
                    .first()
                )
                if taken is None:
                    break
                dt += timedelta(seconds=1)
            else:
                return None
            fields = {k: v for k, v in row_fields.items() if k not in ("md5", "datetime")}
            session.add(KoreaderAnnotation(
                md5=row_fields["md5"], user_id=user_id, ann_key=ann_key, datetime=dt_str, **fields,
            ))
            link = (
                session.query(AudioBookmarkLink)
                .filter_by(user_id=user_id, provider=link_fields["provider"],
                           direction=link_fields["direction"],
                           remote_bookmark_id=link_fields["remote_bookmark_id"])
                .first()
            )
            if link is None:
                link = AudioBookmarkLink(user_id=user_id, ann_key=ann_key,
                                         doc_md5=row_fields["md5"], state="active", **link_fields)
                session.add(link)
            else:
                if link.state != "retired":
                    return None
                for key, value in link_fields.items():
                    setattr(link, key, value)
                link.ann_key = ann_key
                link.doc_md5 = row_fields["md5"]
                link.state = "active"
            session.commit()
            return _link_dict(link, hub_deleted=False)

    def has_reader_highlight_at(self, user_id: int, doc_md5: str, pos0: str, text: str) -> bool:
        """Whether a live highlight of the reader's own covers this anchor and text.

        KOReader stores one highlight per anchor and text, so a generated copy there would replace it.
        """
        anchor = self._normalize_xpointer_for_key(pos0)
        wanted = " ".join(str(text or "").split())
        with self.get_session() as session:
            rows = session.query(KoreaderAnnotation).filter(
                KoreaderAnnotation.md5 == doc_md5, KoreaderAnnotation.user_id == user_id,
                KoreaderAnnotation.deleted == False,  # noqa: E712
                KoreaderAnnotation.pos1.isnot(None)).all()
            return any(r.source_device not in AUDIO_BOOKMARK_SOURCES
                       and self._normalize_xpointer_for_key(r.pos0) == anchor
                       and " ".join(str(r.text or "").split()) == wanted for r in rows)

    def update_audio_bookmark_highlight(self, link_id: int, title: Optional[str], note: Optional[str],
                                        hub_note: str) -> None:
        """Rewrite the hub row's note (version bump) and the link's remembered title/note."""
        with self.get_session() as session:
            link = session.get(AudioBookmarkLink, link_id)
            if link is None:
                return
            row = self._link_hub_row(session, link)
            if row is not None and not row.deleted and row.note != hub_note:
                row.note = hub_note
                row.version = int(row.version or 1) + 1
                row.updated_at = utcnow()
                now = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)
                prior = max(
                    (datetime.strptime(value, _DT_FORMAT) for value in
                     (row.datetime, row.datetime_updated) if value),
                    default=now - timedelta(seconds=1),
                )
                row.datetime_updated = max(now, prior + timedelta(seconds=1)).strftime(_DT_FORMAT)
            link.title = title
            link.note = note
            session.commit()

    def retire_audio_bookmark_highlight(self, link_id: int) -> bool:
        """Tombstone the hub row (devices and spokes see the delete) and retire the link."""
        with self.get_session() as session:
            link = session.get(AudioBookmarkLink, link_id)
            if link is None:
                return False
            row = self._link_hub_row(session, link)
            if row is None or row.deleted:
                link.state = "dismissed"
                session.commit()
                return False
            row.deleted = True
            row.deleted_at = utcnow()
            row.version = int(row.version or 1) + 1
            row.updated_at = utcnow()
            link.state = "retired"
            session.commit()
            return True

    def dismiss_audio_bookmark_link(self, link_id: int) -> None:
        """Mark a link whose highlight the reader deleted; it is never recreated."""
        with self.get_session() as session:
            link = session.get(AudioBookmarkLink, link_id)
            if link is not None:
                link.state = "dismissed"
                session.commit()

    def list_reverse_link_ids(self, user_id: int, provider: str) -> set[str]:
        """Remote bookmark ids this reader's highlights created at ``provider`` (any state)."""
        with self.get_session() as session:
            rows = (
                session.query(AudioBookmarkLink.remote_bookmark_id)
                .filter(AudioBookmarkLink.user_id == user_id, AudioBookmarkLink.provider == provider,
                        AudioBookmarkLink.direction == "ebook_to_audio")
                .all()
            )
            return {remote_id for (remote_id,) in rows}

    def list_reverse_links(self, user_id: int, doc_md5: str, provider: str) -> list[dict]:
        """Highlight -> bookmark links of one document (any state) with the hub row's current text and note."""
        with self.get_session() as session:
            links = (
                session.query(AudioBookmarkLink)
                .filter(AudioBookmarkLink.user_id == user_id, AudioBookmarkLink.provider == provider,
                        AudioBookmarkLink.direction == "ebook_to_audio",
                        AudioBookmarkLink.doc_md5 == doc_md5)
                .all()
            )
            out = []
            for link in links:
                row = self._link_hub_row(session, link)
                entry = _link_dict(link, hub_deleted=row is None or bool(row.deleted))
                entry["hub_text"] = row.text if row is not None else None
                entry["hub_note"] = row.note if row is not None else None
                entry["hub_point"] = row is not None and row.pos1 is None
                out.append(entry)
            return out

    def list_exportable_highlights(self, user_id: int, doc_md5: str, since: datetime) -> list[dict]:
        """Live reader highlights and page bookmarks created since ``since`` (generated audio copies excluded).

        ``point`` is True for a page bookmark (dog-ear): it has a position but no range or quote.
        """
        with self.get_session() as session:
            rows = (
                session.query(KoreaderAnnotation)
                .filter(
                    KoreaderAnnotation.md5 == doc_md5, KoreaderAnnotation.user_id == user_id,
                    KoreaderAnnotation.deleted == False,  # noqa: E712
                    KoreaderAnnotation.pos0 != None,  # noqa: E711
                    ((KoreaderAnnotation.pos1 != None) & (KoreaderAnnotation.text != None))  # noqa: E711
                    | ((KoreaderAnnotation.pos1 == None) & (KoreaderAnnotation.drawer == None)),  # noqa: E711
                    KoreaderAnnotation.created_at >= since,
                    (KoreaderAnnotation.source_device.is_(None))
                    | (KoreaderAnnotation.source_device.notin_(AUDIO_BOOKMARK_SOURCES)),
                )
                .order_by(KoreaderAnnotation.created_at)
                .all()
            )
            return [{"ann_key": r.ann_key, "pos0": r.pos0, "text": r.text, "note": r.note,
                     "point": r.pos1 is None} for r in rows]

    def create_reverse_audio_link(self, user_id: int, fields: dict) -> Optional[dict]:
        """Record a highlight -> bookmark link, reusing an inactive link that held the same remote id.

        None when another highlight's active link already owns that remote bookmark.
        """
        with self.get_session() as session:
            link = (
                session.query(AudioBookmarkLink)
                .filter_by(user_id=user_id, provider=fields["provider"], direction="ebook_to_audio",
                           remote_bookmark_id=fields["remote_bookmark_id"])
                .first()
            )
            if link is None:
                link = AudioBookmarkLink(user_id=user_id, state="active", **fields)
                session.add(link)
            elif link.state == "active" and link.ann_key != fields["ann_key"]:
                return None
            else:
                for key, value in fields.items():
                    setattr(link, key, value)
                link.state = "active"
            session.commit()
            return _link_dict(link, hub_deleted=False)

    def update_audio_bookmark_link(self, link_id: int, title: Optional[str] = None,
                                   note: Optional[str] = None, state: Optional[str] = None) -> None:
        """Change a link's remembered title/note or state (active|retired|dismissed)."""
        with self.get_session() as session:
            link = session.get(AudioBookmarkLink, link_id)
            if link is None:
                return
            if title is not None:
                link.title = title
                link.note = note
            if state is not None:
                link.state = state
            session.commit()
