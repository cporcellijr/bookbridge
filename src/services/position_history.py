"""Position history: turn a finished sync into a history entry, and move a book back to one.

The caller (``SyncManager``) holds the sync lock and has bound the reader's own clients;
see docs/PLAN_POSITION_HISTORY.md for the behaviour.
"""

import json
import logging
import math
import time
from typing import Optional

from src.services import observation_trail
from src.sync_clients.sync_client_interface import LocatorResult, ServiceState, UpdateProgressRequest
from src.utils.fixed_page_progress import coerce_page, is_cbz_book
from src.utils.logging_utils import sanitize_log_data
from src.utils.progress_metadata import extract_locator_json, get_kosync_synced_pct, state_metadata_kwargs

logger = logging.getLogger(__name__)

# State client names whose ``timestamp`` is a place in the audiobook. Others store a clock time there.
_AUDIO_STATES = frozenset({"abs", "bookloreaudio", "bookorbitaudio"})
_TRACKER_STATES = frozenset({"storygraph", "hardcover", "goodreads", "fable"})
# Sync bookkeeping kept beside a State's locator; it describes that sync, not the place.
_BOOKKEEPING_KEYS = ("synced_pct", "kosync_approved_rewind_at", "kindle_sent")
# How far Audiobookshelf may read back from the time, or the share of the ebook, it was sent.
_ABS_READ_BACK_SECONDS = 5.0
_ABS_READ_BACK_PCT = 0.001
# Apps known to be at the restored place once a restore moved them: both sides of Audiobookshelf
# are read back, and the KoSync server is the bridge's own.
_CONFIRMED = frozenset({"ABS", "ABSEbook", "KoSync"})


class RestoreError(Exception):
    """A restore that changed nothing. ``code`` tells the page what to say."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _finite(value) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def position_of(client_name: str, current: dict) -> dict:
    """An app's place as plain data: its percentage, audio time and own locator."""
    position = json.loads(extract_locator_json(current) or "{}")
    for key in _BOOKKEEPING_KEYS:
        position.pop(key, None)
    position["pct"] = _finite(current.get("pct"))
    if client_name.lower() in _AUDIO_STATES:
        position["ts"] = _finite(current.get("ts"))
    return position


def _baseline(prev_states: dict, leader: str, here: Optional[float] = None) -> Optional[dict]:
    """Where the book was before this sync, from the States saved by the one before it.

    Another app's State is preferred: a KoSync PUT has already overwritten KoSync's own. One at
    the start of the book counts only when no app was any further. ``here`` is where the leader is
    now: its own State saying the same is that report, not a place before it.
    """
    others = [
        state for name, state in prev_states.items()
        if name != leader and name not in _TRACKER_STATES and _finite(state.percentage) is not None
    ]
    own = prev_states.get(leader)
    own_pct = _finite(get_kosync_synced_pct(own) if leader == "kosync" else getattr(own, "percentage", None))
    if own_pct is not None and here is not None and abs(own_pct - here) < 1e-4:
        own_pct = None
    candidates = [state for state in others if state.percentage] or (others if not own_pct else [])
    if candidates:
        state = max(candidates, key=lambda s: (s.last_updated or 0, s.client_name in _AUDIO_STATES))
        current = {**json.loads(state.locator_json or "{}"), "pct": state.percentage, "ts": state.timestamp,
                   "xpath": state.xpath, "cfi": state.cfi}
    elif own_pct is None:
        return None
    else:
        state = own
        current = {"pct": own_pct, "ts": state.timestamp}
    position = position_of(state.client_name, current)
    return {
        "leader_client": state.client_name, "percentage": position["pct"], "audio_ts": position.get("ts"),
        "positions": {state.client_name: position}, "recorded_at": state.last_updated,
    }


def record_sync(database_service, book, leader: str, leader_state, applied: dict, prev_states: dict,
                audio_ts: Optional[float], now: float) -> None:
    """Record where a sync cycle left the book.

    ``applied`` holds the results of followers that really took the position, by client name.
    ``audio_ts`` is the leader's place on the audio timeline when the cycle knew it.
    """
    positions = {leader.lower(): position_of(leader, leader_state.current)}
    for name, result in applied.items():
        positions[name.lower()] = position_of(name, result.updated_state or {"pct": result.location})
    if _finite(audio_ts) is None:
        audio_ts = next((positions[name]["ts"] for name in sorted(_AUDIO_STATES & positions.keys())
                         if positions[name].get("ts") is not None), None)
    database_service.record_position(
        book.abs_id, kind="sync", leader_client=leader.lower(), percentage=leader_state.current.get("pct"),
        audio_ts=_finite(audio_ts), positions=positions, duration=_finite(getattr(book, "duration", None)),
        baseline=_baseline(prev_states, leader.lower(), _finite(leader_state.current.get("pct"))), recorded_at=now,
    )


def record_reader_action(database_service, book, kind: str, percentage: float, user_id: Optional[int]) -> None:
    """Record Clear position or Mark Complete, called before it overwrites the saved States."""
    states = {state.client_name: state for state in database_service.get_states_for_book(book.abs_id, user_id=user_id)}
    duration = _finite(getattr(book, "duration", None))
    database_service.record_position(
        book.abs_id, kind=kind, leader_client=None, percentage=percentage,
        audio_ts=0.0 if percentage <= 0 else duration, duration=duration,
        baseline=_baseline(states, ""), user_id=user_id,
    )


def still_at(position: dict, current: dict) -> bool:
    """Whether an app still reports exactly the place ``position`` recorded."""
    then_ts, now_ts = _finite(position.get("ts")), _finite(current.get("ts"))
    if then_ts is not None and now_ts is not None:
        return abs(then_ts - now_ts) < 1.0
    then_pct, now_pct = _finite(position.get("pct")), _finite(current.get("pct"))
    return then_pct is not None and now_pct is not None and abs(then_pct - now_pct) < 1e-4


def _resolve_place(manager, book, entry, positions: dict, clients: dict) -> tuple[LocatorResult, str]:
    """The entry's place in the ebook, from the most exact record that still resolves.

    Falls back to the bare percentage, which every app can take."""
    pct = entry.percentage
    if is_cbz_book(book):
        page = next((page for page in (coerce_page(p.get("page")) for p in positions.values()) if page), None)
        return LocatorResult(percentage=pct, page=page), ""
    if pct <= 0.0 or pct >= 1.0 or getattr(book, "sync_mode", "audiobook") == "audiobook_only":
        return LocatorResult(percentage=min(max(pct, 0.0), 1.0)), ""

    epub = manager._get_locator_target_epub(book, None)
    if not epub or not manager._get_local_epub(epub):
        return LocatorResult(percentage=pct), ""

    leader = entry.leader_client
    readers = []  # the app that led first: its locator is the one the sync followed
    for name in sorted(clients, key=lambda n: n.lower() != leader):
        position = positions.get(name.lower())
        if position and position.get("pct") is not None and name.lower() not in _AUDIO_STATES:
            state = ServiceState(current=dict(position), previous_pct=position["pct"], delta=0, threshold=0,
                                 is_configured=True, display=(name, ""), value_formatter=str)
            readers.append((clients[name], state))

    def exact():
        for client, state in readers:
            locator = client.get_exact_locator(book, state, epub)
            if locator:
                yield locator, client.get_text_from_current_state(book, state)

    def from_audio():
        if entry.audio_ts is None:
            return
        yield manager._resolve_alignment_locator_from_abs_timestamp(book, entry.audio_ts)
        if getattr(book, "transcript_source", None) == "storyteller":
            yield manager._resolve_storyteller_locator_from_abs_timestamp(book, entry.audio_ts)

    def from_text():
        for client, state in readers:
            text = client.get_text_from_current_state(book, state)
            if text:
                yield client.get_locator_from_text(text, epub, state.current["pct"]), text

    ways = (from_audio, exact, from_text) if leader in _AUDIO_STATES else (exact, from_audio, from_text)
    for way in ways:
        try:
            for locator, text in way():
                # A locator that no longer resolves lands on the first or last page; try the next one.
                if (locator and not manager._locator_collapsed_to_start(locator, pct)
                        and not manager._locator_collapsed_to_end(locator, pct)):
                    return locator, text or ""
        except Exception as exc:
            logger.warning("Restore of '%s': %s could not be used: %s", sanitize_log_data(book.abs_id),
                           way.__name__, exc, exc_info=True)
    return LocatorResult(percentage=pct), ""


def _audio_target(client_name: str, client, entry, positions: dict) -> Optional[float]:
    """The time to send an audio app, or None to let it work one out from the text."""
    own = (positions.get(client_name.lower()) or {}).get("ts")
    if own is None:
        return entry.audio_ts
    # The ABS client adds this offset to every write; the recorded time already includes it.
    offset = _finite(getattr(client, "abs_progress_offset", None)) if client_name == "ABS" else None
    return max(own - (offset or 0.0), 0.0)


def _abs_took_it(name: str, client, book, state: dict) -> bool:
    """Read Audiobookshelf back: a player still running can have put its own position over ours."""
    if name == "ABSEbook":
        progress = client.abs_client.get_progress(client._resolve_target_id(book), strict=True) or {}
        actual, sent = _finite(progress.get("ebookProgress")), _finite(state.get("pct"))
        return actual is not None and sent is not None and abs(actual - sent) <= _ABS_READ_BACK_PCT
    progress = client.abs_client.get_progress(client._audio_item_id(book), strict=True) or {}
    if progress.get("isFinished") and (_finite(state.get("pct")) or 0) >= 0.99:
        return True
    actual, sent = _finite(progress.get("currentTime")), _finite(state.get("ts"))
    return actual is not None and sent is not None and abs(actual - sent) <= _ABS_READ_BACK_SECONDS


def restore(manager, abs_id: str, entry_id: int, user_id: Optional[int], clients: dict,
            shown_at: Optional[float] = None) -> dict:
    """Move every linked app back to a history entry.

    ``shown_at`` is the entry's time on the page the reader chose it from: a sync since may have
    moved the entry on, and then it is no longer the place they chose.

    The new entry is written before any app moves. Each app's old place in it keeps that app from
    leading from there, whatever happens on the way.

    Returns {"percentage", "audio_ts", "moved": [client], "failed": [client known to have the book]}; raises
    RestoreError when there is nothing to restore, or no app could be moved.
    """
    import src.sync_manager as sync_manager
    from src.db.models import State

    db = manager.database_service
    book = db.get_book(abs_id)
    entry = db.get_position_history_entry(entry_id, abs_id, user_id) if book else None
    if entry is None or (shown_at is not None and abs(entry.recorded_at - shown_at) > 0.001):
        raise RestoreError("not_found")
    positions = json.loads(entry.positions_json or "{}")
    title = sanitize_log_data(book.abs_title or abs_id)

    targets = {
        name: client for name, client in manager._reset_applicable_clients(book, clients).items()
        if name.lower() not in _TRACKER_STATES and not (name == "ABS" and book.sync_mode == "ebook_only")
    }
    if not targets:
        raise RestoreError("nothing_moved")
    previous = {state.client_name: state for state in db.get_states_for_book(abs_id, user_id=user_id)}
    unreadable: set[str] = set()
    started = time.time()
    before = manager._fetch_states_parallel(book, previous, title, None, targets, failed_reads=unreadable)
    try:
        manager._mark_bookorbit_readalong_mirror(book, before, abs_id, title)
    except Exception as exc:
        logger.warning("Restore of '%s': BookOrbit read-along check failed: %s", title, exc, exc_info=True)

    locator, text = _resolve_place(manager, book, entry, positions, targets)
    hydrated = None
    if not locator.cfi and 0.0 < entry.percentage < 1.0 and not is_cbz_book(book):
        hydrated = manager._hydrate_cfi_locator(
            locator, manager._get_locator_target_epub(book, None), abs_id, title, "history",
            entry.percentage, "{:.1%}".format)

    left, has_book = {}, set(unreadable) | {manager._get_primary_audio_client_name(book)}
    for name in targets:
        state = before.get(name)
        if state and state.current.get("_readalong_mirror"):
            continue
        # No answer, or 0% where the app has a record of the book, can also be a read that failed.
        known = state and (state.follower_only or state.current.get("pct"))
        left[name.lower()] = position_of(name, state.current) if known else {}
        if state:
            has_book.add(name)
    latest = db.get_latest_position_kind(abs_id, user_id)
    pending = db.record_position(
        abs_id, kind="restore", leader_client=entry.leader_client, percentage=entry.percentage,
        audio_ts=entry.audio_ts, positions=positions, user_id=user_id, pending=True,
        hold={"clients": left, "reports": db.get_kosync_device_reports_for_book(abs_id, user_id)},
    )

    logger.info("↩️ Restoring '%s' to %.1f%%", title, entry.percentage * 100)
    moved, failed, saved, unsure = [], [], {}, False
    for name, client in manager._iter_update_targets(targets, None):
        state = before.get(name)
        if state and state.current.get("_readalong_mirror"):
            continue  # BookOrbit moves this side itself, from its ebook.
        taken = None
        try:
            if name not in unreadable:
                audio_only = client.get_supported_sync_types() == {"audiobook"}
                result = client.update_progress(book, UpdateProgressRequest(
                    hydrated if hydrated and name in sync_manager._CFI_DEPENDENT_CLIENTS else locator, text,
                    previous_location=state.previous_pct if state else None,
                    current_state=state if state and not state.follower_only else None,
                    # A page turned on a KOReader meanwhile is newer than the reader's choice here.
                    kosync_read_started_at=started if name == "KoSync" else None,
                    keep_newer_report=name == "KoSync",
                    target_audio_ts=_audio_target(name, client, entry, positions) if audio_only else None,
                    allow_rewind=True,
                ))
                manager._record_bridge_write(name, abs_id, result)
                if manager._sync_result_was_applied(result):
                    taken = result.updated_state or {"pct": result.location}
                    if name in ("ABS", "ABSEbook") and not _abs_took_it(name, client, book, taken):
                        logger.warning("⚠️ Restore of '%s': Audiobookshelf is not at the restored position", title)
                        taken = None
        except Exception as exc:
            logger.warning("⚠️ Restore of '%s': '%s' could not be moved: %s", title, name, exc, exc_info=True)
            unsure = unsure or taken is not None  # it took the position, but could not be read back
            taken = None
        if taken is not None:
            moved.append(name)
            saved[name] = taken
        elif name in has_book:
            failed.append(name)
    if not moved and not unsure:
        db.cancel_restore(pending)
        raise RestoreError("nothing_moved")

    # An app that only said it took the position is let go once a sync sees it somewhere else.
    settled = {
        name.lower() for name, current in saved.items()
        if name in _CONFIRMED or still_at(left[name.lower()], current)
    }
    waiting = {name: position for name, position in left.items() if name not in settled}
    try:
        now = time.time()
        # KoSync first: its saved position is what a KOReader is told.
        for name, current in sorted(saved.items(), key=lambda item: item[0] != "KoSync"):
            db.save_state(State(
                abs_id=abs_id, client_name=name.lower(), last_updated=now, percentage=current.get("pct"),
                timestamp=current.get("ts"), xpath=current.get("xpath"), cfi=current.get("cfi"), user_id=user_id,
                **state_metadata_kwargs(current),
            ))
        db.finish_restore(pending, waiting)
    except Exception as exc:
        logger.error("❌ Restore of '%s': the apps moved, but saving that failed; until they are seen at the "
                     "restored position none of them is followed: %s", title, exc, exc_info=True)
    # What the apps did before the reader chose a place proves no rewind from here.
    for name in targets:
        observation_trail.clear(name, abs_id, user_id)
    # A retry of an older failed write would put the position it was carrying back.
    manager._write_retry_state().pop((sync_manager.get_current_user_id(), abs_id), None)
    finished = entry.percentage >= manager._completion_threshold()
    if latest == "complete" and not finished:
        _set_koreader_status(manager, abs_id, user_id, "reading")
    elif latest == "clear" and entry.percentage > 0:
        _set_koreader_status(manager, abs_id, user_id, "complete" if finished else "reading")
    logger.info("↩️ Restored '%s': moved %s; not moved %s", title, moved, failed or "none")
    return {"percentage": entry.percentage, "audio_ts": entry.audio_ts, "moved": moved, "failed": failed}


def _set_koreader_status(manager, abs_id: str, user_id: Optional[int], status: str) -> None:
    """Undo the status Mark Complete ('complete') or Clear position ('unread') gave the reader's devices."""
    from src.utils.user_config import user_preference_enabled

    db = manager.database_service
    try:
        if user_preference_enabled("KOREADER_STATUS_SYNC_ENABLED", "true", db):
            db.record_koreader_status_for_book(abs_id, status=status, device_key="bridge", user_id=user_id)
    except Exception as exc:
        logger.warning("Could not mark '%s' as %s for KOReader: %s", sanitize_log_data(abs_id), status, exc,
                       exc_info=True)
