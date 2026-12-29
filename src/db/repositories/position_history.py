import json
import time
from typing import List, Optional

from ..models import KosyncDeviceReport, KosyncDocument, PositionHistory

# Newest entries kept per reader and book.
POSITION_HISTORY_LIMIT = 200
# Small forward moves by one app join its entry for this long after it opened.
_MERGE_SECONDS = 600
# A bigger move, or any move back, opens its own entry so the place before it is kept.
_JUMP_FRACTION = 0.02
# The kind of a restore that has not finished: not a place the book is known to have been.
_RESTORING = "restoring"
# Rounding between a write and its read-back, not movement.
_SAME_PCT = 0.0005
_SAME_AUDIO_SECONDS = 2.0


def _movement(entry: PositionHistory, percentage: float, audio_ts: Optional[float],
              duration: Optional[float]) -> float:
    """Signed fraction of the book moved since ``entry``; 0.0 when it is the same place."""
    if entry.audio_ts is not None and audio_ts is not None and duration:
        seconds = float(audio_ts) - entry.audio_ts
        return 0.0 if abs(seconds) < _SAME_AUDIO_SECONDS else seconds / float(duration)
    delta = float(percentage) - entry.percentage
    return 0.0 if abs(delta) < _SAME_PCT else delta


class PositionHistoryMixin:
    """Database operations for the places a reader's book has been."""

    @staticmethod
    def _position_history_query(session, user_id: int, abs_id: str):
        return session.query(PositionHistory).filter(
            PositionHistory.user_id == user_id, PositionHistory.abs_id == abs_id, PositionHistory.kind != _RESTORING,
        ).order_by(PositionHistory.recorded_at.desc(), PositionHistory.id.desc())

    @staticmethod
    def _restore_hold_row(session, user_id: int, abs_id: str) -> Optional[PositionHistory]:
        """The last restore, finished or not, that an app may still be waiting for."""
        return session.query(PositionHistory).filter(
            PositionHistory.user_id == user_id, PositionHistory.abs_id == abs_id, PositionHistory.hold_json.isnot(None),
        ).order_by(PositionHistory.recorded_at.desc(), PositionHistory.id.desc()).first()

    def record_position(self, abs_id: str, *, kind: str, leader_client: Optional[str], percentage: float,
                        audio_ts: Optional[float] = None, positions: Optional[dict] = None,
                        duration: Optional[float] = None, baseline: Optional[dict] = None,
                        hold: Optional[dict] = None, recorded_at: Optional[float] = None,
                        user_id: Optional[int] = None, pending: bool = False) -> Optional[int]:
        """Add where the book is now to its history, or merge it into the newest entry.

        ``baseline`` (leader_client, percentage, audio_ts, positions, recorded_at) is where
        the book was before; it is added first when the book has no history yet. ``pending``
        is a restore about to move the apps: it is not in the history, and an earlier restore's
        hold stays, until ``finish_restore``. Returns the id of a newly added entry.
        """
        uid = self._resolve_uid(user_id)
        if uid is None or percentage is None:
            return None
        now = time.time() if recorded_at is None else float(recorded_at)
        with self.get_session() as session:
            latest = self._position_history_query(session, uid, abs_id).first()
            before = None
            if latest is None and baseline:
                at = min(float(baseline.get("recorded_at") or now), now - 1)
                before = PositionHistory(
                    user_id=uid, abs_id=abs_id, kind="sync", leader_client=baseline["leader_client"],
                    started_at=at, recorded_at=at, percentage=float(baseline["percentage"]),
                    audio_ts=baseline.get("audio_ts"),
                    positions_json=json.dumps(baseline.get("positions") or {}),
                )
                # A book's first report is already in the State the baseline was read from. That is
                # this place, with less detail, not one before it.
                if _movement(before, percentage, audio_ts, duration) != 0.0:
                    session.add(before)
                    session.flush()
            if kind == "sync" and latest is not None:
                moved = _movement(latest, percentage, audio_ts, duration)
                if moved == 0.0:
                    return None
                if (latest.kind == "sync" and latest.leader_client == leader_client
                        and 0 < moved <= _JUMP_FRACTION and now - latest.started_at <= _MERGE_SECONDS):
                    latest.recorded_at = now
                    latest.percentage = float(percentage)
                    latest.audio_ts = audio_ts
                    latest.positions_json = json.dumps(positions or {})
                    return None
            if kind != "sync" and not pending:
                # The reader chose this place, so what an earlier restore was waiting for is void.
                session.query(PositionHistory).filter(
                    PositionHistory.user_id == uid, PositionHistory.abs_id == abs_id,
                    PositionHistory.hold_json.isnot(None),
                ).update({PositionHistory.hold_json: None}, synchronize_session=False)
            entry = PositionHistory(
                user_id=uid, abs_id=abs_id, kind=_RESTORING if pending else kind, leader_client=leader_client,
                started_at=now, recorded_at=now, percentage=float(percentage), audio_ts=audio_ts,
                positions_json=json.dumps(positions or {}), hold_json=json.dumps(hold) if hold else None,
            )
            session.add(entry)
            session.flush()
            stale = [row.id for row in self._position_history_query(session, uid, abs_id).filter(
                PositionHistory.hold_json.is_(None),  # an app may still be waiting for that one
            ).with_entities(PositionHistory.id).offset(POSITION_HISTORY_LIMIT)]
            if stale:
                session.query(PositionHistory).filter(PositionHistory.id.in_(stale)).delete(
                    synchronize_session=False)
            return entry.id

    def finish_restore(self, entry_id: int, clients: dict) -> None:
        """Add the restore to the history, and wait only for ``clients``, not for what an earlier one left behind."""
        with self.get_session() as session:
            entry = session.get(PositionHistory, entry_id)
            if entry is None:
                return
            session.query(PositionHistory).filter(
                PositionHistory.user_id == entry.user_id, PositionHistory.abs_id == entry.abs_id,
                PositionHistory.id != entry_id, PositionHistory.hold_json.isnot(None),
            ).update({PositionHistory.hold_json: None}, synchronize_session=False)
            entry.kind = "restore"
            if entry.hold_json:  # gone when the reader chose another place meanwhile
                entry.hold_json = json.dumps({**json.loads(entry.hold_json), "clients": clients})

    def cancel_restore(self, entry_id: int) -> None:
        """Forget a restore that moved nothing."""
        with self.get_session() as session:
            session.query(PositionHistory).filter(PositionHistory.id == entry_id).delete(synchronize_session=False)

    def get_position_history(self, abs_id: str, user_id: int = None) -> List[PositionHistory]:
        """One reader's history of a book, newest first."""
        uid = self._resolve_uid(user_id)
        with self.get_session() as session:
            rows = self._position_history_query(session, uid, abs_id).limit(POSITION_HISTORY_LIMIT).all()
            for row in rows:
                session.expunge(row)
            return rows

    def get_position_history_entry(self, entry_id: int, abs_id: str, user_id: int = None) -> Optional[PositionHistory]:
        """One entry, only when it belongs to this reader and this book."""
        uid = self._resolve_uid(user_id)
        with self.get_session() as session:
            row = self._position_history_query(session, uid, abs_id).filter(PositionHistory.id == entry_id).first()
            if row:
                session.expunge(row)
            return row

    def get_latest_position_kind(self, abs_id: str, user_id: int = None) -> Optional[str]:
        """The kind of a book's newest history entry, or None without history."""
        uid = self._resolve_uid(user_id)
        with self.get_session() as session:
            row = self._position_history_query(session, uid, abs_id).with_entities(PositionHistory.kind).first()
            return row[0] if row else None

    def get_restore_holds(self, user_id: int = None) -> dict:
        """{abs_id: {State client name: position}} of the apps the last restore could not move.

        An empty position is an app that could not even be read then."""
        uid = self._resolve_uid(user_id)
        with self.get_session() as session:
            rows = session.query(PositionHistory.abs_id, PositionHistory.hold_json).filter(
                PositionHistory.user_id == uid, PositionHistory.hold_json.isnot(None),
            ).order_by(PositionHistory.recorded_at, PositionHistory.id).all()
        holds = {abs_id: json.loads(raw).get("clients") or {} for abs_id, raw in rows}
        return {abs_id: clients for abs_id, clients in holds.items() if clients}

    def release_restore_hold(self, abs_id: str, client_name: str, user_id: int = None) -> None:
        """Stop waiting for one app: it moved, or it took the position after all."""
        self.set_restore_hold(abs_id, client_name, None, user_id)

    def set_restore_hold(self, abs_id: str, client_name: str, position: Optional[dict], user_id: int = None) -> None:
        """Note where an app the restore could not read turned out to be; None stops waiting for it."""
        uid = self._resolve_uid(user_id)
        with self.get_session() as session:
            row = self._restore_hold_row(session, uid, abs_id)
            if row is None:
                return
            hold = json.loads(row.hold_json)
            clients = hold.get("clients") or {}
            if client_name not in clients:
                return
            clients.pop(client_name)
            if position is not None:
                clients[client_name] = position
            row.hold_json = json.dumps(hold)

    def get_kosync_reports_before_restore(self, abs_id: str, user_id: int = None) -> dict:
        """{"hash|device_id": [progress, percentage]} as reported before the last restore."""
        uid = self._resolve_uid(user_id)
        with self.get_session() as session:
            row = self._restore_hold_row(session, uid, abs_id)
            return (json.loads(row.hold_json).get("reports") or {}) if row else {}

    def get_kosync_device_reports_for_book(self, abs_id: str, user_id: int = None) -> dict:
        """{"hash|device_id": [progress, percentage]}: each device's last report on any of the book's hashes."""
        uid = self._resolve_uid(user_id)
        with self.get_session() as session:
            rows = session.query(KosyncDeviceReport).join(
                KosyncDocument, KosyncDocument.document_hash == KosyncDeviceReport.document_hash,
            ).filter(KosyncDocument.linked_abs_id == abs_id, KosyncDeviceReport.user_id == uid).all()
            return {f"{row.document_hash}|{row.device_id}": [row.progress, row.percentage] for row in rows}

    def delete_position_history(self, abs_id: str, user_id: int) -> None:
        """Forget one reader's history of a book."""
        with self.get_session() as session:
            session.query(PositionHistory).filter(
                PositionHistory.user_id == user_id, PositionHistory.abs_id == abs_id,
            ).delete(synchronize_session=False)
