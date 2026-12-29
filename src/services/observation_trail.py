"""
Observation trail — a short, per-client history of externally originated positions.

A single backward position report is ambiguous. It can be a deliberate rewind (the
user went back to where they fell asleep), a stale client replaying an old position,
BookBridge's own write-back echoing, or a locator that collapsed to start-of-book
(#420). Leader selection cannot tell them apart from one sample, so today it guesses:
it demotes a text client that moves backward (issue #215) and obeys an audio client
that does the same (the ABS -> KoSync case in the same thread).

What separates them is what happens NEXT. A reader who genuinely rewound keeps
reading from the new point, so that client emits a SEQUENCE of positions advancing
from the rewind anchor. A stale or echoed report is a single anomalous sample that
does not advance.

This module records that sequence. It stores only observations that came from
OUTSIDE BookBridge — a device PUT, a poll that saw real movement, a socket event —
never our own write-back, which is what keeps a write-back from corroborating itself
(#413/#416).

It is a pure recorder: nothing here decides anything. `SyncManager` reads the trail
to judge whether a backward mover is corroborated.

Sources: 'put' (KoSync device PUT), 'poll' (ClientPoller fingerprint change),
'socket' (ABS Socket.IO progress event), 'cycle' (a backward move only the sync
cycle saw, for a client none of the others watches).
"""

import logging
import os
import threading
import time
from dataclasses import dataclass, replace
from typing import List, Optional

logger = logging.getLogger(__name__)

# (client, abs_id, user) -> list of Observation, oldest first.
_trails: dict[str, List["Observation"]] = {}
_trails_lock = threading.Lock()

# How long an observation stays usable as corroboration. Matched to the existing
# KoSync recent-external-PUT horizon so the two agree about what "recent" means.
_DEFAULT_TRAIL_TTL_SECONDS = 600

# Hard cap per key. A trail only ever answers "did this client keep moving", so a
# handful of points is plenty and the bound keeps a chatty poller from growing it
# without limit.
_MAX_TRAIL_ENTRIES = 12

# GC horizon, deliberately longer than the TTL so a reader enforcing its own window
# is never starved by cleanup (same discipline as write_tracker's retention).
_MAX_RETENTION_SECONDS = 3600

# A smaller step is the app rounding the same place differently, not reading: several
# keep four decimals, and the bridge's own conversion of an unmoved place varies a little.
_MIN_ADVANCE_PCT = 5e-5
_MIN_ADVANCE_SECONDS = 2.0


@dataclass(frozen=True)
class Observation:
    """One externally originated position report."""
    timestamp: float
    pct: Optional[float]
    source: str
    device: str = ""
    normalized_ts: Optional[float] = None
    # Kept at least this long, for a recorder whose reports are further apart than the TTL.
    keep_seconds: float = 0
    # Where the furthest other client stood on the audio timeline when a sync first saw this rewind.
    peer_ts: Optional[float] = None
    # Already led to an approved rewind: it proves that one, never the next.
    used: bool = False


def trail_ttl_seconds() -> int:
    """Read per call so the settings UI applies without a restart."""
    try:
        return max(0, int(os.environ.get("SYNC_OBSERVATION_TRAIL_SECONDS", "600") or _DEFAULT_TRAIL_TTL_SECONDS))
    except (TypeError, ValueError):
        return _DEFAULT_TRAIL_TTL_SECONDS


def _resolve_uid(user_id):
    """Key on the ambient sync user when a caller deep in a client cannot thread one
    through, so one user's reading never corroborates another's."""
    if user_id is not None:
        return user_id
    try:
        from src.utils.user_context import get_current_user_id
        return get_current_user_id()
    except Exception:
        return None


def _key(client_name: str, abs_id: str, user_id=None) -> str:
    return f"{_resolve_uid(user_id)}::{client_name}::{abs_id}"


def _cleanup_stale_locked(now: float) -> None:
    stale = [
        key for key, entries in _trails.items()
        if not entries or now - entries[-1].timestamp > _MAX_RETENTION_SECONDS
    ]
    for key in stale:
        del _trails[key]


def record_observation(
    client_name: str,
    abs_id: str,
    pct: Optional[float],
    source: str,
    user_id=None,
    device: str = "",
    normalized_ts: Optional[float] = None,
    keep_seconds: float = 0,
) -> None:
    """Append one externally originated observation.

    Callers must already have excluded BookBridge's own writes
    (`write_tracker.is_own_write`) — this records whatever it is given.
    """
    if not client_name or not abs_id:
        return
    now = time.time()
    observation = Observation(
        timestamp=now,
        pct=None if pct is None else float(pct),
        source=source,
        device=device or "",
        normalized_ts=normalized_ts,
        keep_seconds=keep_seconds,
    )
    with _trails_lock:
        _cleanup_stale_locked(now)
        entries = _trails.setdefault(_key(client_name, abs_id, user_id), [])
        if source != "cycle":
            # The cycle and this recorder can both see one move, a rounding apart.
            entries[:] = [entry for entry in entries if entry.source != "cycle"]
        # A client re-reporting the identical position is not new evidence that the
        # reader is moving, so collapse it onto the existing point. Only ever collapse
        # onto the SAME device: two devices sitting at the same percentage are two
        # separate readers agreeing, and folding one onto the other would delete a
        # point from the first device's own sequence.
        if entries and entries[-1].pct is not None and observation.pct is not None:
            if (
                abs(entries[-1].pct - observation.pct) < 1e-9
                and entries[-1].device == observation.device
            ):
                entries[-1] = replace(observation, peer_ts=entries[-1].peer_ts)
                return
        entries.append(observation)
        if len(entries) > _MAX_TRAIL_ENTRIES:
            del entries[:-_MAX_TRAIL_ENTRIES]


def get_trail(client_name: str, abs_id: str, user_id=None, ttl_seconds: Optional[int] = None) -> List[Observation]:
    """Observations still inside the TTL, oldest first."""
    if not client_name or not abs_id:
        return []
    ttl = trail_ttl_seconds() if ttl_seconds is None else ttl_seconds
    if ttl <= 0:
        return []
    now = time.time()
    with _trails_lock:
        entries = list(_trails.get(_key(client_name, abs_id, user_id), ()))
    return [entry for entry in entries if entry.timestamp >= now - max(ttl, entry.keep_seconds)]


def clear(client_name: str = None, abs_id: str = None, user_id=None) -> None:
    """Drop one trail, or all of them when called with no arguments (tests)."""
    with _trails_lock:
        if client_name and abs_id:
            _trails.pop(_key(client_name, abs_id, user_id), None)
        elif client_name is None and abs_id is None:
            _trails.clear()


def mark_used(client_name: str, abs_id: str, user_id=None) -> None:
    """Keep a trail from proving another rewind once the one it proved has been carried out."""
    with _trails_lock:
        entries = _trails.get(_key(client_name, abs_id, user_id), [])
        entries[:] = [replace(entry, used=True) for entry in entries]


def anchor_to_peer(client_name: str, abs_id: str, peer_ts: float, max_move: float, user_id=None) -> None:
    """Tie a client's reports of a rewind to where the furthest other client stood when a sync first saw them.

    Later reports get the place of the first one. Once the other client has moved further than
    `max_move` in all, however slowly, the reader went on there: only the newest report, and any
    other no sync had seen yet, still count.
    """
    with _trails_lock:
        entries = _trails.get(_key(client_name, abs_id, user_id), [])
        began = next((entry.peer_ts for entry in entries if not entry.used and entry.peer_ts is not None), peer_ts)
        if abs(peer_ts - began) > max_move:
            entries[-1] = replace(entries[-1], peer_ts=None)
            entries[:] = [entry if entry.peer_ts is None else replace(entry, used=True) for entry in entries]
            began = peer_ts
        entries[:] = [entry if entry.peer_ts is not None else replace(entry, peer_ts=began) for entry in entries]


@dataclass(frozen=True)
class Corroboration:
    """Whether a client's recent trail shows it genuinely moving on its own."""
    observations: int
    advancing: int
    sources: tuple
    span_seconds: float
    corroborated: bool
    reason: str
    # Which device's own sequence was judged, when the trail carried more than one
    # (KoSync PUTs are the only source that names a device). Empty otherwise.
    device: str = ""
    # Where that sequence ends.
    last_pct: Optional[float] = None

    def describe(self) -> str:
        device_note = f", device={self.device}" if self.device else ""
        return (
            f"trail={self.observations} obs over {self.span_seconds:.0f}s "
            f"({','.join(self.sources) or 'none'}){device_note}, advancing={self.advancing}, "
            f"corroborated={self.corroborated} ({self.reason})"
        )


def required_observations() -> int:
    """How many independent advancing observations count as corroboration."""
    try:
        return max(2, int(os.environ.get("SYNC_REWIND_CORROBORATION_COUNT", "2") or 2))
    except (TypeError, ValueError):
        return 2


def _last_backward_index(trail: List["Observation"]) -> int:
    """Index of the most recent backward step, or 0 when the trail only advances."""
    for index in range(len(trail) - 1, 0, -1):
        if trail[index].pct < trail[index - 1].pct - 1e-9:
            return index
    return 0


def _device_under_judgement(trail: List["Observation"]) -> Optional[str]:
    """Which device's own sequence to judge, or None to judge the trail whole.

    KoSync device PUTs are the only source that names a device, so a trail from a
    single device — or from the poll/socket paths, which name none — returns None
    and is evaluated exactly as before.

    Two devices reading one book interleave into one trail, and the combined
    sequence is nobody's story: a higher number arriving from the OTHER device
    looks like an advancing step but is a different position, not this reader
    carrying on. The jump under judgement belongs to whichever device reported it,
    so that device is the one that has to show it kept reading.
    """
    devices = {entry.device for entry in trail}
    if len(devices) <= 1:
        return None
    anchor_index = _last_backward_index(trail)
    if anchor_index:
        return trail[anchor_index].device
    return trail[-1].device


def _advanced(earlier: "Observation", later: "Observation") -> bool:
    """Whether the reader read on between two reports."""
    if later.pct - earlier.pct <= _MIN_ADVANCE_PCT:
        return False
    if earlier.normalized_ts is None or later.normalized_ts is None:
        return True
    return later.normalized_ts - earlier.normalized_ts > _MIN_ADVANCE_SECONDS


def evaluate(client_name: str, abs_id: str, user_id=None, device: Optional[str] = None,
             unused_only: bool = False) -> Corroboration:
    """Judge whether `client_name`'s trail shows the reader moving on from a jump.

    The anchor is derived from the trail, never supplied by the caller. The obvious
    choice — the client's currently reported position — is wrong: by the time a
    cycle runs, that is wherever they have read TO, so nothing in the trail can
    advance from it and a genuine rewind never corroborates.

    The anchor is the LAST backward step in the trail, which is the jump itself,
    and only observations at or after it count. That distinction is the whole
    point: a trail like [0.50, 0.31, 0.315, 0.32] is someone who went back and
    kept reading, while [0.48, 0.49, 0.50, 0.31] is someone who read forward and
    then jumped — identical advancing-step counts, opposite meanings. With no
    backward step in the window, the oldest observation is the anchor.

    When the trail holds more than one device, only the device that reported the
    jump is judged (see `_device_under_judgement`) — otherwise a second KOReader
    device reporting where it already sits reads as this reader advancing.

    Pass `device` to ask about one named device instead of letting the trail choose:
    the device arbiter asks that question of each device in turn.

    `unused_only` leaves out reports that already led to an approved rewind.
    """
    trail = [
        entry for entry in get_trail(client_name, abs_id, user_id=user_id)
        if entry.pct is not None and not (unused_only and entry.used)
    ]
    needed = required_observations()

    judged_device = device if device is not None else _device_under_judgement(trail)
    if judged_device is not None:
        trail = [entry for entry in trail if entry.device == judged_device]

    anchor_index = _last_backward_index(trail)

    # Everything reported here describes the window SINCE the jump, so that the
    # counts and the source list in the log line cannot disagree with each other.
    since_anchor = trail[anchor_index:]
    sources = tuple(entry.source for entry in since_anchor)
    span = (since_anchor[-1].timestamp - since_anchor[0].timestamp) if len(since_anchor) > 1 else 0.0
    last_pct = since_anchor[-1].pct if since_anchor else None

    if len(since_anchor) < needed:
        return Corroboration(
            observations=len(since_anchor), advancing=0, sources=sources, span_seconds=span,
            corroborated=False, device=judged_device or "",
            reason=f"only {len(since_anchor)} observation(s) since the jump, need {needed}", last_pct=last_pct,
        )

    # Each step counts from the last one that did, so slow reading reported often adds up.
    advancing, step_from = 0, since_anchor[0]
    for entry in since_anchor[1:]:
        if _advanced(step_from, entry):
            advancing, step_from = advancing + 1, entry
    corroborated = advancing >= needed - 1
    return Corroboration(
        observations=len(since_anchor), advancing=advancing, sources=sources, span_seconds=span,
        corroborated=corroborated, device=judged_device or "",
        reason=(
            f"{advancing} advancing step(s) since the jump" if corroborated
            else f"only {advancing} advancing step(s) since the jump"
        ), last_pct=last_pct,
    )
