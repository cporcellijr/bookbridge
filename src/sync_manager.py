import glob
import logging
import math
import os
import tempfile
import threading
import time
import traceback
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Optional
import re


def _extract_series_from_abs_item(item_details: dict) -> tuple:
    """Return (series_name, series_sequence) from an ABS get_item_details response."""
    if not isinstance(item_details, dict):
        return None, None
    metadata = item_details.get("media", {}).get("metadata", {}) or {}
    series_list = metadata.get("series") or []
    if isinstance(series_list, list) and series_list:
        first = series_list[0]
        name = (first.get("name") if isinstance(first, dict) else str(first)).strip() or None
        raw_seq = first.get("sequence") if isinstance(first, dict) else None
    else:
        name = (metadata.get("seriesName") or "").strip() or None
        raw_seq = None
    sequence = None
    if raw_seq is not None:
        try:
            sequence = float(raw_seq)
        except (TypeError, ValueError):
            pass
    return name, sequence

import json
from src.api.storyteller_api import StorytellerAPIClient
from src.db.models import Job, JOB_KIND_ALIGNMENT
from src.db.models import State, Book, PendingSuggestion
from src.sync_clients.sync_client_interface import UpdateProgressRequest, LocatorResult, ServiceState, SyncResult, SyncClient, ABS_ITEM_NOT_FOUND
from src.utils.user_context import (
    get_current_user_id,
    set_current_user_id, reset_current_user_id,
    set_current_user_credentials, reset_current_user_credentials,
)
from src.utils.config_loader import env_truthy
from src.utils.time_utils import utcnow
from src.utils.user_config import (
    BOOKORBIT_CLEAR_STATE, bookorbit_reset_mode, user_preference_enabled, user_setting,
)
from src.utils.storyteller_transcript import StorytellerTranscript
# Logging utilities (placed at top to ensure availability during sync)
from src.utils.cache_paths import safe_cache_path, is_plain_basename
from src.services.audio_cache_ownership import owned_cache_names, remove_book_cache_dirs
from src.utils.transcription_cancel import (
    CancellationToken,
    is_cancelled,
    register_worker,
    request_cancel,
    unregister_worker,
)
from src.utils.transcriber import TranscriptionCancelled
from src.utils.transcription_providers import ebook_language_hint
from src.utils.source_fingerprint import AcquiredPaths, SourceAudioChanged, verify_unchanged
from src.utils.logging_utils import sanitize_log_data, get_persistent_condition_logger, redact_url_secrets
from src.utils.progress_metadata import state_metadata_kwargs
from src.utils.ebook_utils import LINKABLE_EBOOK_EXTENSIONS, find_spine_item, is_in_hidden_folder, is_linkable_ebook_filename
from src.utils.epub_readalong import audio_matches_single_embedded_track, embedded_audio
from src.utils.fixed_page_progress import coerce_page, is_cbz_book, is_cbz_filename
from src.utils.ebook_sources import (
    is_grimmory_source,
    is_storyteller_filename,
    local_ebook_filename,
    normalize_ebook_source,
)

# Service imports
from src.services.alignment_service import AlignmentService, ContentMatchRejected, ingest_storyteller_transcripts
from src.services.audio_source_adapters import ABSAudioSourceAdapter, BookLoreAudioSourceAdapter, BookOrbitAudioSourceAdapter
from src.services.library_service import EbookInputError, LibraryService
from src.services.map_quality import find_slips
from src.services import observation_trail, position_history
from src.services.bookorbit_shared_links import adopt_shared_bookorbit_links
from src.services.transcription_preflight import record_preflight
from src.services.readalong_delivery import is_generated_readalong_epub
from src.services.migration_service import MigrationService
from src.services.reading_session_aggregator import (
    IDLE_CLOSE_PATIENCE,
    MAX_SESSION_SECONDS,
    effective_session_gap_seconds,
    movement_seconds,
    uncovered_fraction,
)

# Silence noisy third-party loggers
for noisy in ('urllib3', 'requests', 'schedule', 'chardet', 'multipart', 'faster_whisper'):
    logging.getLogger(noisy).setLevel(logging.WARNING)

# Only call basicConfig if logging hasn't been configured already (by memory_logger)
root_logger = logging.getLogger()
if not hasattr(root_logger, '_configured') or not root_logger._configured:
    logging.basicConfig(
        level=getattr(logging, os.getenv('LOG_LEVEL', 'INFO').upper(), logging.INFO),
        format='%(asctime)s - %(levelname)s - %(message)s', datefmt='%Y-%m-%d %H:%M:%S'
    )
logger = logging.getLogger(__name__)

_STATE_FETCH_SLOW_SECONDS = 15.0
# How long a restore waits for a running sync before asking the reader to try again.
_RESTORE_LOCK_SECONDS = 15

# Clients that must not receive completion propagation writes.
# StoryGraph, Hardcover, Goodreads and Fable are write-only trackers driven by the
# trailing-edge idle-cooldown handlers (_handle_tracker_cooldown), which bypass
# their cooldown and post immediately at completion. Writing to them here would
# be a layering violation and redundant.
# ABSEbook must also be skipped: its update_progress rejects a locator whose
# cfi is None (which a percentage-only LocatorResult produces), so it can only
# ever log a warning and fail — and the ABS branch's mark_finished already
# marks the whole ABS library item finished, which covers the ebook side.
# Floor below which position is not evidence that a book is being read. Reuses
# the 1% suggestion-eligibility floor the tracker posts already apply, so
# "opened it for ten seconds" does not become 'reading' on every device.
_KOREADER_READING_MIN_PCT: float = 0.01
# Idle cycles that re-push a position after a follower write failed, before giving up.
_MAX_WRITE_RETRIES: int = 5

_COMPLETION_PROPAGATION_EXCLUDED_CLIENTS: frozenset[str] = frozenset({
    "StoryGraph",
    "Hardcover",
    "Goodreads",
    "Fable",
    "ABSEbook",
    # A Kindle position is a passage in the document; there is no verified "end" to write.
    "Kindle",
})

# A write-only tracker post that fails (no match, no usable edition, book missing
# from the account, service outage) is retried on an exponential backoff rather
# than on every sync cycle, which burned tracker API quota while idle (#468).
_TRACKER_RETRY_BASE_SECONDS: float = 15 * 60
_TRACKER_RETRY_MAX_SECONDS: float = 6 * 3600

# How far behind its peers a client must fall, on the normalized audio timeline,
# before a lone backward move is treated as a rollback rather than ordinary drift.
# Module-level because both the single-delta guard and the zero-delta discrepancy
# path judge against it (issue #215).
MATERIAL_ROLLBACK_SECONDS: float = 30.0

# A proven rewind counts only where the app still stands: up to this far before the last
# report that proved it (two ways of measuring one place), or read on this far past it.
_REWIND_PLACE_SLACK: float = 0.002
_REWIND_READ_ON: float = 0.02

# Normalization sources that resolved a real locator (xpath/CFI/href) rather than
# falling back to `pct * total_len`. `_normalize_for_cross_format_comparison`
# records the source per client; leader selection and the deadband already refuse
# to act on a `_normalized_ts` derived from the percentage fallback.
_HIGH_CONFIDENCE_NORMALIZATION_SOURCES: frozenset[str] = frozenset({
    "xpath",
    "cfi",
    "href_frag",
    "href_progression",
    "shared_audio_clock",
})

# How long a follower fill that did not complete waits before it is attempted again.
_FOLLOWER_INIT_COOLDOWN_SECONDS = 6 * 3600
# Below this the book is unstarted: a reader opening it starts there anyway, so a
# fill would only cost a parse and a write per newly matched book.
_FOLLOWER_FILL_MIN_PCT = 0.001

# Clients that navigate by locator rather than by percentage. ABSEbook rejects a
# locator whose cfi is None outright; BookOrbit, Grimmory and CWA all back a Kobo
# reading state, and a Kobo moves only when it is handed a KoboSpan — which those
# services derive from the CFI we send them. Handed a bare percentage they store a
# number the device ignores, so it reopens at its own bookmark and pushes it back
# (#364). These clients get the CFI-hydrated locator when one can be resolved.
_CFI_DEPENDENT_CLIENTS: frozenset[str] = frozenset({
    "ABSEbook",
    "BookOrbit",
    "BookLore",
    "CWA",
})

# How BookBridge behaves when BookOrbit's own read-along sync (v3.0.0+) already
# mirrors a book's position between the two formats of a single BookOrbit entry.
# 'defer'    — BookBridge writes the ebook side only and lets BookOrbit fan out
# 'takeover' — BookBridge disables BookOrbit's sync for that entry and drives both
# 'ignore'   — pre-v3 behaviour; both sides written, echoes unguarded
_BOOKORBIT_READALONG_POLICIES: frozenset[str] = frozenset({"defer", "takeover", "ignore"})

# Multi-user: per-cycle override of the active sync-client bundle. Set by
# sync_cycle when running for a specific user; None => use the global clients.
import contextvars as _contextvars
_sync_clients_override: "_contextvars.ContextVar" = _contextvars.ContextVar(
    "sync_clients_override", default=None
)
_client_bundle_override: "_contextvars.ContextVar" = _contextvars.ContextVar(
    "client_bundle_override", default=None
)
_library_service_override: "_contextvars.ContextVar" = _contextvars.ContextVar(
    "library_service_override", default=None
)

# Maps an audio_source name (see _get_audio_source_name) to the UserClients
# bundle attribute holding the client responsible for that source's audio.
_AUDIO_SOURCE_CLIENT_ATTR = {
    "ABS": "abs_client",
    "BookOrbit": "bookorbit_client",
    "Storyteller": "storyteller_client",
    "BookLore": "booklore_client",
}


AUDIO_AUTOLINK_ABS_THROTTLE = timedelta(hours=24)


class SyncManager:
    def __init__(self,
                 abs_client=None,
                 booklore_client=None,
                 bookfusion_client=None,
                 bookorbit_client=None,
                 kavita_client=None,
                 hardcover_client=None,
                 transcriber=None,
                 ebook_parser=None,
                 database_service=None,
                 storyteller_client: StorytellerAPIClient=None,
                 sync_clients: dict[str, SyncClient]=None,
                 alignment_service: AlignmentService = None,
                 library_service: LibraryService = None,
                 migration_service: MigrationService = None,
                 shelf_watch_service=None,
                 shelf_watch_services=None,
                 acquisition_service=None,
                 audio_source_adapters: dict | None = None,
                 epub_cache_dir=None,
                 data_dir=None,
                 books_dir=None,
                 user_client_registry=None,
                 defer_network_startup_checks: bool = False):

        logger.info("=== Sync Manager Starting ===")
        # Multi-user: builds per-user client bundles for per-user sync cycles.
        self.user_client_registry = user_client_registry
        # Use dependency injection
        self.abs_client = abs_client
        self.booklore_client = booklore_client
        self.bookfusion_client = bookfusion_client
        self.bookorbit_client = bookorbit_client
        self.kavita_client = kavita_client
        self.hardcover_client = hardcover_client
        self.transcriber = transcriber
        self.ebook_parser = ebook_parser
        self.database_service = database_service
        self.storyteller_client = storyteller_client
        
        # Services
        self.alignment_service = alignment_service
        self.library_service = library_service
        self.migration_service = migration_service
        self.shelf_watch_service = shelf_watch_service
        # Support multiple shelf watchers (Grimmory + BookOrbit). Fall back to the
        # single legacy service when a list isn't provided (older tests / callers).
        self.shelf_watch_services = list(shelf_watch_services) if shelf_watch_services else (
            [shelf_watch_service] if shelf_watch_service else []
        )
        self.acquisition_service = acquisition_service
        self.audio_source_adapters = audio_source_adapters or {}
        # Injected by web_server.create_app (ForgeService.generate_readalong_if_requested),
        # like the Forge read-along callbacks, so this module never imports web_server.
        self.readalong_intent_dispatcher = None

        self.data_dir = data_dir
        self.books_dir = books_dir

        try:
            val = float(os.getenv("SYNC_DELTA_BETWEEN_CLIENTS_PERCENT", 1))
        except (ValueError, TypeError):
            logger.warning("⚠️ Invalid SYNC_DELTA_BETWEEN_CLIENTS_PERCENT value, defaulting to 1", exc_info=True)
            val = 1.0
        self.sync_delta_between_clients = val / 100.0
        self.delta_chars_thresh = 2000  # ~400 words
        self.cross_format_deadband_seconds = float(os.getenv("CROSSFORMAT_DEADBAND_SECONDS", 2.0))
        self.epub_cache_dir = epub_cache_dir or (self.data_dir / "epub_cache" if self.data_dir else Path("/data/epub_cache"))

        self._job_queue = []
        self._job_lock = threading.Lock()
        self._sync_lock = threading.Lock()
        self._bookorbit_stats_lock = threading.Lock()
        self._bookorbit_stats_running = set()
        # (user_id, abs_id) -> {"spent": forced retries, "leader": client whose write failed to reach a follower}.
        # Only touched inside the sync cycle, i.e. under _sync_lock.
        self._write_retries: dict[tuple, dict] = {}
        self._pending_sync_lock = threading.Lock()
        self._pending_sync_books: set[tuple[int | None, str]] = set()
        self._replay_worker_running = False
        self._job_thread = None
        self._last_library_sync = 0
        self._suggestion_in_flight: set[str] = set()
        self._suggestion_lock = threading.Lock()
        self._sync_cycle_ebook_cache: dict[str, tuple[str, int]] = {}
        self._sync_cycle_local_epub_cache: dict[str, Path | None] = {}
        # Storyteller UUIDs whose slim ReadAloud EPUB materialization was already
        # attempted this cycle (avoids re-downloading on every resolver call).
        self._storyteller_epub_ensure_attempted: set[str] = set()
        self._post_cycle_callbacks: list = []
        # StoryGraph idle-cooldown tracker: {(user_id, abs_id): progress record}.
        # In-memory only; a restart reseeds it on the next observed movement.
        self._storygraph_cooldown: dict[tuple[int | None, str], dict] = {}
        self._storygraph_cooldown_lock = threading.Lock()
        # Hardcover idle-cooldown tracker (same trailing-edge scheme as StoryGraph).
        self._hardcover_cooldown: dict[tuple[int | None, str], dict] = {}
        self._hardcover_cooldown_lock = threading.Lock()
        self._goodreads_cooldown: dict[tuple[int | None, str], dict] = {}
        self._goodreads_cooldown_lock = threading.Lock()
        self._fable_cooldown: dict[tuple[int | None, str], dict] = {}
        self._fable_cooldown_lock = threading.Lock()
        # (user_id, abs_id) -> monotonic time of the last attempt to fill a KoSync
        # follower; an attempt that never completes is not retried for the cooldown.
        self._follower_init_attempts: dict[tuple[int | None, str], float] = {}
        self._follower_init_marks: dict[tuple[int | None, str], dict[str, str]] = {}
        self._follower_init_lock = threading.Lock()
        # One follow-up timer per user/book; both trackers are evaluated by the
        # targeted cycle, so matching deadlines must not launch duplicate cycles.
        self._tracker_cooldown_timers: dict[tuple[int | None, str], dict] = {}
        self._tracker_cooldown_timers_lock = threading.Lock()

        self._setup_sync_clients(sync_clients)
        if not defer_network_startup_checks:
            self.startup_checks()
        if self.migration_service:
            logger.info("🔄 Checking for legacy data to migrate...")
            self.migration_service.migrate_legacy_data()
        self.cleanup_stale_jobs()

    def _same_timeline_position(self, config: dict, first: str, second: str) -> bool:
        """Whether two clients sit at one audio-timeline position, within the cross-format deadband."""
        positions = []
        for name in (first, second):
            state = config.get(name)
            current = state.current if state is not None else {}
            position = current.get("_normalized_ts")
            client = self.sync_clients.get(name)
            if position is None and client is not None and "audiobook" in client.get_supported_sync_types():
                position = current.get("ts")
            positions.append(position)
        if None in positions:
            return False
        return abs(float(positions[0]) - float(positions[1])) <= getattr(self, "cross_format_deadband_seconds", 2.0)

    def _write_retry_state(self) -> dict:
        """Pending follower-write retries; tolerant of managers built without __init__."""
        if not hasattr(self, "_write_retries"):
            self._write_retries = {}
        return self._write_retries

    def _note_audio_caught_up(self, book: Book, leader: str, config: dict[str, ServiceState],
                              results: dict[str, SyncResult], kept: set[str]) -> None:
        """Remember the audio position the other apps were just brought to, for `hold_audio_step`.

        ``kept``: the apps this sync left alone because they were used after the listening.
        """
        if not hasattr(self, "_audio_caught_up"):
            self._audio_caught_up = {}
        key = (get_current_user_id(), book.abs_id)
        if leader != "BookOrbitAudio" or not all(self._sync_result_was_applied(result) for result in results.values()):
            self._audio_caught_up.pop(key, None)
            return
        audio = config[leader].current
        places = {name: state.current for name, state in config.items() if name != leader}
        for name, result in results.items():
            places[name] = {**places.get(name, {}), **(result.updated_state or {"pct": result.location})}
        self._audio_caught_up[key] = {
            "audio_id": audio.get("_audio_id"), "doc": book.kosync_doc_id, "ts": audio["ts"],
            "places": places, "held": False, "seq": self.database_service.progress_write_seq(),
            # Apps used since the audiobook last moved, and where it stood when a sync last looked.
            "newer": dict.fromkeys(kept, 0.0), "seen_ts": audio["ts"],
        }

    def hold_audio_step(self, user_id: int | None, book: Book, state: ServiceState) -> bool:
        """Hold the step of a playing BookOrbit audiobook that moved too little for a sync since the last one.

        True only while it is ahead of the place that sync gave every other app by less than the
        thresholds a sync applies itself, and nothing was written for the book since. The step is
        measured from that sync, not from the last look, so small steps add up. A step back or one
        near the end of the book is never held. The next sync of the book finishes a held step.
        """
        synced = getattr(self, "_audio_caught_up", {}).get((user_id, book.abs_id))
        if (not synced or synced["audio_id"] != state.current["_audio_id"]
                or state.current["pct"] >= min(0.99, self._completion_threshold())):
            return False
        # Percentages of text and audio differ at the same place, so apps are compared on the audio timeline.
        limit = min(state.threshold, self.sync_delta_between_clients * (book.duration or 0))
        ts = state.current["ts"]
        if (not 0 <= ts - synced["ts"] < limit
                or self.database_service.progress_written_since(book.abs_id, synced["seq"])):
            return False
        synced["held"] = ts > synced["ts"]  # at the synced place itself nothing is left to finish
        return True

    def _place_change(self, name: str, before: dict, now: dict, book: Book) -> float:
        """How far an app moved between two looks, 0-1; 0 for rounding."""
        if name == "KoSync" and now.get("xpath") and now["xpath"] == before.get("xpath"):
            return 0.0  # a device that opens the book saves the place it was given under its own percentage
        change = (now.get("pct") or 0.0) - (before.get("pct") or 0.0)
        # These two return a saved place unrounded; others, like Grimmory, up to 20 s off.
        moved = abs(change) >= 1e-5 if name in ("BookOrbit", "KoSync") else self._is_significant_pct_delta(abs(change), book)
        return change if moved else 0.0

    def _held_audio_step(self, book: Book, config: dict[str, ServiceState]) -> tuple[float, set[str]]:
        """(seconds of listening this sync has to bring to the others, apps the audiobook must leave alone).

        An app used after the audiobook last moved is where the reader is now, however small the
        move. Until the audiobook plays on, it is not overwritten and a held step does not count as
        movement; ``config`` gets the audiobook's state without it. An app that went far back is left
        to the usual rewind rules.
        """
        key = (get_current_user_id(), book.abs_id)
        synced = getattr(self, "_audio_caught_up", {}).get(key)
        audio = config.get("BookOrbitAudio") if synced else None
        if audio is None:
            return 0.0, set()
        places, ts = synced["places"], audio.current["ts"]
        others = {name: state.current for name, state in config.items() if name != "BookOrbitAudio"}
        if (synced["audio_id"] != audio.current["_audio_id"] or synced["doc"] != book.kosync_doc_id
                or any(name not in places or places[name].get("file_id") != current.get("file_id")
                       for name, current in others.items())):
            # Another audiobook or ebook was linked, or an app joined: what was remembered is not about it.
            del self._audio_caught_up[key]
            return 0.0, set()
        changes = {name: self._place_change(name, places[name], current, book) for name, current in others.items()}
        if any(changes.values()):
            synced["newer"].update((name, change) for name, change in changes.items() if change)
            places.update(others)
        elif ts != synced["seen_ts"]:
            synced["newer"].clear()
        synced["seen_ts"] = ts
        seconds = ts - synced["ts"]
        synced["held"] = synced["held"] and seconds > 0
        if seconds < 0 or (seconds >= audio.threshold and not synced["held"]):
            return 0.0, set()  # a step back or a jump
        if not synced["newer"]:
            return (seconds if synced["held"] else 0.0), set()
        config["BookOrbitAudio"] = replace(audio, previous_pct=audio.current.get("pct"), delta=0.0)
        far = -MATERIAL_ROLLBACK_SECONDS / (book.duration or 1)
        kept = {name for name, change in synced["newer"].items() if change >= far}
        return (seconds if kept else 0.0), kept

    def _get_cached_ebook_text(self, ebook_filename: str):
        """Return (full_text, total_len) cached for current sync cycle."""
        if not hasattr(self, "_sync_cycle_ebook_cache"):
            self._sync_cycle_ebook_cache = {}
        if not ebook_filename:
            return None, 0
        if is_cbz_filename(ebook_filename):
            return None, 0
        if not is_linkable_ebook_filename(ebook_filename):
            get_persistent_condition_logger().warn(
                logger, f"unsupported_sync_ebook:{ebook_filename}",
                "Skipping unsupported ebook for text parsing: '%s' (EPUB required)",
                sanitize_log_data(ebook_filename),
            )
            return None, 0

        cached = self._sync_cycle_ebook_cache.get(ebook_filename)
        if cached is not None:
            return cached

        book_path = self._get_local_epub(ebook_filename)
        if not book_path:
            raise FileNotFoundError(f"Could not locate or download: {ebook_filename}")
        full_text, _ = self.ebook_parser.extract_text_and_map(book_path)
        result = (full_text or "", len(full_text or ""))
        self._sync_cycle_ebook_cache[ebook_filename] = result
        return result

    def _get_non_story_ebook_filename(self, book: Book | None) -> str | None:
        """Preferred EPUB for KoSync/Grimmory/ABS ebook operations."""
        if not book:
            return None
        original = getattr(book, "original_ebook_filename", None)
        current = getattr(book, "ebook_filename", None)
        if original and self._get_local_epub(original):
            return original
        if current and current != original and self._get_local_epub(current):
            return current
        return original or current

    def _repair_storyteller_epub(self, filename: str) -> None:
        """Re-strip a cached ReadAloud artifact that still carries narration audio.

        Installs that matched a book before #414 have a full multi-GB EPUB sitting at
        the cache path, and ``extract_text_and_map`` loads the whole archive -- which
        is what OOM-killed the container. The download-time guard cannot reach those:
        every resolver short-circuits on the file already existing, so the repair has
        to happen where a fat artifact is *found*, not where one is missing.

        At most one attempt per artifact per cycle; on an already-slim file the check
        is a zip central-directory read and nothing is rewritten.
        """
        client = getattr(self, "storyteller_client", None)
        if not filename or not client:
            return
        if filename in self._storyteller_epub_ensure_attempted:
            return
        self._storyteller_epub_ensure_attempted.add(filename)
        path = self._get_local_epub(filename)
        if not path:
            return
        try:
            client.strip_cached_audio_in_place(path)
        except Exception as e:
            logger.debug(f"Storyteller cached EPUB repair skipped for '{filename}': {e}")

    def _get_storyteller_ebook_filename(self, book: Book | None) -> str | None:
        """Preferred EPUB for Storyteller href/fragment operations."""
        if not book:
            return None

        current = getattr(book, "ebook_filename", None)
        if current and str(current).startswith("storyteller_") and self._get_local_epub(current):
            self._repair_storyteller_epub(current)
            return current

        storyteller_uuid = getattr(book, "storyteller_uuid", None)
        if storyteller_uuid:
            candidate = f"storyteller_{storyteller_uuid}.epub"
            if self._get_local_epub(candidate):
                self._repair_storyteller_epub(candidate)
                return candidate

            # Materialize a slim (audio-stripped) ReadAloud EPUB so Storyteller
            # locator fragments resolve against the media-overlay (SMIL) ids even
            # when STORYTELLER_NO_EPUB_CACHE (a Forge-only setting) is enabled.
            # Attempt at most once per cycle per book to avoid repeat downloads.
            if (
                self.storyteller_client
                and storyteller_uuid not in self._storyteller_epub_ensure_attempted
            ):
                self._storyteller_epub_ensure_attempted.add(storyteller_uuid)
                if self.storyteller_client.ensure_readaloud_epub_cached(
                    storyteller_uuid, self.epub_cache_dir
                ):
                    # Drop the negative result cached by the miss above.
                    self._sync_cycle_local_epub_cache.pop(candidate, None)
                    if self._get_local_epub(candidate):
                        return candidate

        return current

    def _completion_propagation_enabled(self) -> bool:
        return user_preference_enabled('SYNC_COMPLETION_PROPAGATION')

    def _completion_threshold(self) -> float:
        try:
            value = float(os.environ.get('SYNC_COMPLETION_THRESHOLD', '99'))
        except (TypeError, ValueError):
            value = 99.0
        return max(0.0, min(value, 100.0)) / 100.0

    def _mark_koreader_complete(
        self,
        book,
        abs_id: str,
        title_snip: str,
        leader: str,
    ) -> None:
        """Record 'complete' for the KOReader devices when a book reaches the end.

        The bridge already decides a book is finished during the ordinary cycle, off
        whichever client led it -- BookOrbit, ABS, Grimmory, CWA, Storyteller. That
        decision is the natural source for the devices' reading status, so no service
        needs polling for a status field of its own.

        Position is untouched here; only the status the file browser shows.
        """
        if not user_preference_enabled('KOREADER_STATUS_SYNC_ENABLED', 'true', self.database_service):
            return
        try:
            written = self.database_service.record_koreader_status_for_book(
                abs_id,
                status='complete',
                device_key='bridge',
                user_id=get_current_user_id(),
            )
            if written:
                logger.info(
                    f"🏁 '{abs_id}' '{title_snip}' marked finished for KOReader "
                    f"({written} document hash(es), leader '{leader}')"
                )
        except Exception as e:
            logger.warning(
                f"⚠️ Could not mark '{sanitize_log_data(abs_id)}' finished for KOReader: {e}",
                exc_info=True,
            )

    def _maybe_mark_koreader_reading_from_config(
        self,
        book,
        config: dict,
        abs_id: str,
        title_snip: str,
    ) -> None:
        """Apply the 'reading' gap-fill using the highest position any client reports.

        Used on the no-change path, where no leader is chosen. The furthest
        position across clients is the same figure the dashboard calls the book's
        progress, so the two agree on what "in progress" means.
        """
        pcts = [
            cfg.current.get('pct')
            for cfg in config.values()
            if cfg and cfg.current.get('pct') is not None
        ]
        if not pcts:
            return
        current_pct = max(pcts)
        if current_pct > _KOREADER_READING_MIN_PCT and current_pct < self._completion_threshold():
            self._mark_koreader_reading(book, abs_id, title_snip, current_pct)

    def _mark_koreader_reading(
        self,
        book,
        abs_id: str,
        title_snip: str,
        leader_pct: float,
    ) -> None:
        """Give a part-read book a 'reading' status for the devices, if it has none.

        The dashboard calls a book in progress on POSITION (0 < pct < 100), while
        KOReader's 'reading' is a separate flag it only writes through its own
        book-status UI. A book you opened briefly has position and no status, so
        it shows as in progress on the bridge and as untouched on every reader.
        This closes that gap from the position the cycle already knows.

        Strictly gap-filling: a book that already has a status from anywhere keeps
        it. Position says a book was opened, which is weaker evidence than a
        reader explicitly marking it finished or abandoned, and must never
        overrule one.
        """
        if not user_preference_enabled('KOREADER_STATUS_SYNC_ENABLED', 'true', self.database_service):
            return
        try:
            written = self.database_service.record_koreader_status_for_book(
                abs_id,
                status='reading',
                device_key='bridge',
                user_id=get_current_user_id(),
                only_if_absent=True,
            )
            if written:
                logger.info(
                    f"📖 '{abs_id}' '{title_snip}' marked reading for KOReader "
                    f"({written} document hash(es), position {leader_pct:.1%})"
                )
        except Exception as e:
            logger.warning(
                f"⚠️ Could not mark '{sanitize_log_data(abs_id)}' reading for KOReader: {e}",
                exc_info=True,
            )

    def _propagate_completion(
        self,
        book: Book | None,
        active_clients: dict,
        leader: str,
        abs_id: str,
        title_snip: str,
        current_states: dict | None = None,
    ) -> dict[str, SyncResult]:
        """Mark a book finished on non-leader clients once the leader crosses
        the configured completion threshold.

        Trackers (StoryGraph, Hardcover, Goodreads, Fable) and ABSEbook are excluded: trackers
        are driven by trailing-edge idle-cooldown handlers, and ABSEbook rejects
        a percentage-only locator. ABS uses mark_finished instead of
        update_progress.

        Returns the failed non-ABS writes, which replaced the cycle's ordinary
        follower write and so must register a write retry in its place.
        """
        current_time = time.time()
        failed: dict[str, SyncResult] = {}
        current_states = current_states or {}
        def is_mirror(target) -> bool:
            return bool((getattr(current_states.get(target[0]), 'current', None) or {}).get('_readalong_mirror'))

        # BookOrbit's read-along sync does not finish its audio from a bare 100% ebook write
        # (live 2026-11-30), so the mirror is written too, and first: its end can pull the
        # ebook back to the narrated end, and the ebook's 100% must land last.
        targets = sorted(self._iter_update_targets(active_clients, leader), key=lambda t: not is_mirror(t))
        for client_name, client in targets:
            if client_name in _COMPLETION_PROPAGATION_EXCLUDED_CLIENTS:
                continue
            try:
                if client_name.lower() == 'abs':
                    # A companion ABS copy has its own item id, not the book's.
                    item_id = getattr(client, '_audio_item_id', lambda _book: abs_id)(book)
                    item_id = item_id if isinstance(item_id, str) else abs_id
                    success = client.abs_client.mark_finished(item_id)
                    if success:
                        try:
                            from src.services.write_tracker import record_write
                            record_write('ABS', item_id, pct=1.0)
                        except ImportError:
                            pass
                        abs_done_state = {'pct': 1.0}
                        dur = getattr(book, 'duration', None)
                        if dur is not None and dur > 0:
                            abs_done_state['ts'] = float(dur)
                        self._persist_state_snapshot(book, client_name, abs_done_state, current_time)
                        logger.info(f"🏁 '{abs_id}' '{title_snip}' completion propagated to '{client_name}'")
                    else:
                        logger.warning(f"⚠️ Completion propagation failed for '{client_name}': mark_finished returned False")
                        failed[client_name] = SyncResult(None, False)
                else:
                    request = UpdateProgressRequest(
                        LocatorResult(percentage=1.0), "Book finished", previous_location=None,
                        current_state=current_states.get(client_name),
                    )
                    result = client.update_progress(book, request)
                    self._record_bridge_write(client_name, abs_id, result)
                    if self._sync_result_was_applied(result):
                        # Genuinely applied write: persist the snapshot and log
                        self._persist_state_snapshot(book, client_name, {'pct': 1.0}, current_time)
                        logger.info(f"🏁 '{abs_id}' '{title_snip}' completion propagated to '{client_name}'")
                    elif getattr(result, 'success', False) and getattr(result, 'skipped', False):
                        # Deliberate policy skip: successful but not applied.
                        # Persist NOTHING — the {'pct': 1.0} value is a fabricated constant,
                        # not an observation. Persisting it would assert a completion that
                        # never happened. Log at INFO so the skip appears in diagnostics.
                        logger.info(f"🏁 '{abs_id}' '{title_snip}' completion propagation skipped for '{client_name}' by client policy; no write performed")
                    else:
                        # Real failure: keep the existing warning line
                        logger.warning(f"⚠️ Completion propagation failed for '{client_name}': client reported unsuccessful write")
                        failed[client_name] = SyncResult(None, False)
            except Exception as e:
                logger.warning(f"⚠️ Completion propagation failed for '{client_name}': {e}", exc_info=True)
                failed[client_name] = SyncResult(None, False)
        return failed

    def _follow_when_linked_behind(
        self, book: Book, config: dict, prev_states_by_client: dict, abs_id: str, title_snip: str,
    ) -> None:
        """Make a newly linked BookOrbit follow when its old position is behind the book's.

        BookOrbit reports 0% for an unstarted book, so a position it already has on its first
        sync dates from before the link. Measured against no saved state it looks like
        movement, and as the only mover it would pull every other app back (#725).
        """
        known = [name for name, state in config.items()
                 if name.lower() in prev_states_by_client and not state.follower_only
                 and self.sync_clients[name].can_be_leader() and state.current.get('pct') is not None]
        for name in ('BookOrbit', 'BookOrbitAudio'):
            state = config.get(name)
            if not known or state is None or name.lower() in prev_states_by_client or not state.current.get('pct'):
                continue
            positions = self._normalize_for_cross_format_comparison(book, config) or {}
            if positions.get(name) is None or not any(positions.get(peer) is not None for peer in known):
                positions = {peer: config[peer].current['pct'] for peer in (name, *known)}
            furthest = max((peer for peer in known if positions.get(peer) is not None), key=positions.get)
            if positions[name] >= positions[furthest]:
                continue
            state.follower_only = True
            get_persistent_condition_logger().warn(
                logger, f"linked-behind:{get_current_user_id()}:{abs_id}:{name}",
                "🔗 '%s' '%s' '%s' was linked with an older position (%.2f%%) behind '%s' (%.2f%%); it follows until its first sync",
                abs_id, title_snip, name, state.current['pct'] * 100, furthest, config[furthest].current['pct'] * 100,
                level=logging.INFO,
            )

    def _should_initialize_followers(self, config: dict, abs_id: str, title_snip: str) -> bool:
        """True when a follower_only client should be filled now.

        Each attempt is recorded up front and cleared only by a completed write, so
        a failure or an attempt that cannot produce a position (no locator, no
        text, an unresolvable XPath) waits out the cooldown instead of repeating
        every cycle. A follower that is new or whose own placeholder changed since the
        attempt is retried; one missing from this cycle changes nothing.
        """
        if not any(state.follower_only for state in config.values()):
            return False
        if max((state.current.get('pct') or 0 for state in config.values() if not state.follower_only),
               default=0) < _FOLLOWER_FILL_MIN_PCT:
            return False
        key = (get_current_user_id(), abs_id)
        now = time.monotonic()
        marks = {name: repr(sorted((k, repr(v)) for k, v in state.current.items()))
                 for name, state in config.items() if state.follower_only}
        with self._follower_init_lock:
            last = self._follower_init_attempts.get(key)
            seen = self._follower_init_marks.get(key)
            changed = seen is not None and any(seen.get(name) != mark for name, mark in marks.items())
            if last is not None and now - last < _FOLLOWER_INIT_COOLDOWN_SECONDS and not changed:
                get_persistent_condition_logger().warn(
                    logger, f"follower-init:{key[0]}:{abs_id}",
                    "'%s' '%s' A previous attempt to fill a client with no position did not complete; "
                    "not retrying for %d hours unless a client moves",
                    abs_id, title_snip, _FOLLOWER_INIT_COOLDOWN_SECONDS // 3600,
                )
                return False
            self._follower_init_attempts[key] = now
            self._follower_init_marks[key] = {**(seen or {}), **marks}
        return True

    def _finish_follower_init(self, book: Book, results: dict, abs_id: str, title_snip: str) -> None:
        """Persist follower writes that landed and clear their attempt record."""
        key = (get_current_user_id(), abs_id)
        current_time = time.time()
        written = False
        for client_name, result in results.items():
            if not result.success or result.skipped:
                logger.info(f"'{abs_id}' '{title_snip}' Could not fill '{client_name}' with a starting position")
                continue
            state_data = result.updated_state or {'pct': result.location}
            self.database_service.save_state(State(
                abs_id=book.abs_id,
                client_name=client_name.lower(),
                last_updated=current_time,
                percentage=state_data.get('pct'),
                timestamp=state_data.get('ts'),
                xpath=state_data.get('xpath'),
                cfi=state_data.get('cfi'),
                **state_metadata_kwargs(state_data),
            ))
            written = True
            logger.info(f"💾 '{abs_id}' '{title_snip}' Filled '{client_name}' with the synced position")
        if written:
            with self._follower_init_lock:
                self._follower_init_attempts.pop(key, None)
                self._follower_init_marks.pop(key, None)
            get_persistent_condition_logger().resolve(
                logger, f"follower-init:{key[0]}:{abs_id}",
                f"'{abs_id}' '{title_snip}' Client with no position filled",
            )

    def _iter_update_targets(self, active_clients: dict, leader_name: str | None):
        """Yield non-leader clients with KoSync updated last."""
        ordered = [
            (client_name, client)
            for client_name, client in active_clients.items()
            if client_name != leader_name
        ]
        ordered.sort(key=lambda item: item[0] == "KoSync")
        return ordered

    def _get_epub_for_client(self, book: Book | None, client_name: str | None) -> str | None:
        if client_name == "Storyteller":
            return self._get_storyteller_ebook_filename(book)
        return self._get_non_story_ebook_filename(book)

    @staticmethod
    def _trust_corroborated_rewind_enabled() -> bool:
        """Whether a corroborated rewind may keep the lead (#215).

        Deliberately NOT `KOSYNC_FURTHEST_WINS`. That flag means "protect me from
        another device regressing my position", and `kosync_server` already allows a
        rewind from the SAME device while it is on — so reusing it would force a user
        to give up cross-device protection to have their own rewinds honored. These
        are two different questions and get two different switches.

        Read per call so the settings UI applies without a restart.
        """
        return env_truthy('SYNC_TRUST_CORROBORATED_REWIND', 'true')

    @staticmethod
    def _backward_hold_seconds() -> float:
        """How long a backward jump may be held while waiting for corroboration.

        Bounded on purpose. An indefinite hold would be unanswerable: "rewound and
        then stopped" and "reported a stale position and then stopped" look
        identical forever, and nothing the bridge can observe separates them. So
        the hold only buys time for evidence that may be seconds away, and on
        expiry the old behavior resumes rather than the book being stuck.
        """
        try:
            return float(os.environ.get("SYNC_REWIND_HOLD_SECONDS", "300") or 300)
        except (TypeError, ValueError):
            return 300.0

    def _should_hold_backward_leader(
        self, abs_id: str, title_snip: str, config: dict, client_name: str,
        leader_pct, echo_clients=None, primary_audio_client: str | None = None,
    ) -> bool:
        """Whether to defer acting on a lone client's backward jump (#215).

        The mirror of the demotion guard. `material_rollback` is gated on
        `changed_client != primary_audio_client`, so an audio client that moves
        backward never reaches it and leads unopposed — its position is propagated
        to everyone, which is right for a deliberate rewind and wrong for the stale
        update Kyomorie reported. (The same is true of ANY lone backward mover that
        reaches this branch, including a text client whose book has no usable
        normalization — a third path neither reporter has described.)

        Corroboration cannot settle this on its own: a reader who rewound and
        stopped emits exactly what a stale client emits — one backward report and
        then silence. What corroboration CAN do is separate them whenever the user
        carries on, which is the common case in both reports. So this holds only
        briefly:

          - corroborated  -> do not hold; it leads now and the rewind propagates.
          - uncorroborated and the report is recent -> hold, propagate nothing, and
            overwrite nothing. A stale blip is superseded by the next real report
            inside this window; a genuine rewind is delayed by a cycle.
          - uncorroborated and the report has gone quiet -> stop holding and accept
            it, exactly as before this existed.

        The trail's own timestamps supply the expiry, so there is no pending-hold
        record to keep, reconcile, or leak.
        """
        if not self._trust_corroborated_rewind_enabled():
            return False
        state = config.get(client_name) if config else None
        previous_pct = getattr(state, "previous_pct", None)
        if previous_pct is None or leader_pct is None:
            return False
        if leader_pct >= previous_pct - 1e-9:
            return False                      # not a backward move
        if len(config) < 2:
            return False                      # nobody to protect the position from

        trusted, evidence = self._rewind_trust(
            abs_id, config, client_name, echo_clients, primary_audio_client
        )
        if trusted:
            return False

        trail = observation_trail.get_trail(client_name, abs_id)
        if not trail:
            # No evidence the report is even fresh. Fail open to today's behavior
            # rather than hold on an assumption.
            return False

        age = time.time() - trail[-1].timestamp
        window = self._backward_hold_seconds()
        if age > window:
            logger.info(
                f"⌛ '{abs_id}' '{title_snip}' Accepting '{client_name}' backward move "
                f"{previous_pct:.4%} -> {leader_pct:.4%}: uncorroborated but quiet for "
                f"{age:.0f}s (> {window:.0f}s) — treating it as where the reader meant to be"
            )
            return False

        logger.info(
            f"⏳ '{abs_id}' '{title_snip}' Holding '{client_name}' backward move "
            f"{previous_pct:.4%} -> {leader_pct:.4%} for up to {window - age:.0f}s more: "
            f"{evidence} — not propagating it and not overwriting it until it is "
            f"corroborated or goes quiet"
        )
        return True

    def _record_cycle_rewind(self, abs_id: str, client_name: str, pct: float | None, ts: float,
                             peer_ts: float) -> None:
        """Record a backward move that only this sync cycle saw.

        Nothing else reports the ABS ebook reader, or a client polled only by the global
        cycle, so its trail stayed empty and reading on could never prove the rewind (#719).
        `ts` is the move on the audio timeline and `peer_ts` where the furthest other client stands.
        """
        if client_name == "KoSync":
            return
        trail = observation_trail.get_trail(client_name, abs_id)
        if not trail or trail[-1].source == "cycle":
            observation_trail.record_observation(
                client_name, abs_id, pct, source="cycle", normalized_ts=ts,
                keep_seconds=self._own_writeback_window_seconds(),
            )
        self._anchor_rewind(abs_id, client_name, peer_ts)

    @staticmethod
    def _anchor_rewind(abs_id: str, client_name: str, peer_ts: float) -> None:
        """Void a rewind's earlier reports once the reader has gone on in another client (#721).

        KoSync is left out: it proves a rewind per device, from its own PUTs."""
        if client_name != "KoSync":
            observation_trail.anchor_to_peer(client_name, abs_id, peer_ts, MATERIAL_ROLLBACK_SECONDS)

    def _rewind_trust(self, abs_id: str, config: dict, client_name: str, echo_clients=None,
                      primary_audio_client: str | None = None):
        """Judge whether `client_name`'s backward move is a deliberate rewind.

        Returns `(trusted, detail)`. This is the single evaluator behind both the
        live gate and the shadow log, so the two cannot drift apart — a shadow that
        described a different rule than the one that ships would be worse than no
        shadow at all.

        A backward report is trusted only when ALL of:
          - the trail shows sustained independent movement advancing from the new
            anchor (`observation_trail.evaluate`) — a reader who genuinely went back
            keeps reading; a stale or echoed report never advances — and that movement
            ends where the client stands now, and has not already led to a rewind;
          - the position resolved through a real locator, not `pct * total_len`
            (a collapsed or percent-derived offset is #420's signature);
          - the locator did not collapse to start-of-book;
          - the client is not one of this cycle's own write-back echoes (#413/#416).
        """
        state = config.get(client_name) if config else None
        current = state.current if state is not None else {}
        corroboration = observation_trail.evaluate(client_name, abs_id, unused_only=True)
        pct, last_pct = current.get("pct"), corroboration.last_pct
        elsewhere = (pct is not None and last_pct is not None
                     and not -_REWIND_PLACE_SLACK <= pct - last_pct <= _REWIND_READ_ON)

        # Locator quality is an EBOOK concept. `_normalize_for_cross_format_comparison`
        # only resolves a locator for ebook clients — the primary audio client's
        # position is already a timestamp on the audio timeline, so it never carries
        # a `_normalization_source` and has no locator that could collapse. Applying
        # those checks to it would reject every audio rewind, corroborated or not.
        is_audio_client = bool(primary_audio_client) and client_name == primary_audio_client
        if is_audio_client:
            source = "audio_timeline"
            high_confidence = True
            collapsed = False
        else:
            source = current.get("_normalization_source")
            high_confidence = source in _HIGH_CONFIDENCE_NORMALIZATION_SOURCES
            collapsed = False
            try:
                locator_pct = current.get("_locator_pct")
                anchor_pct = current.get("pct")
                if locator_pct is not None and anchor_pct is not None:
                    collapsed = self._locator_collapsed_to_start(
                        LocatorResult(percentage=locator_pct), anchor_pct
                    )
            except Exception:
                collapsed = False

        is_echo = bool(echo_clients) and client_name in echo_clients
        trusted = bool(
            corroboration.corroborated and high_confidence and not collapsed and not is_echo
            and not elsewhere
        )
        detail = (
            f"{corroboration.describe()}; source={source} high_conf={high_confidence} "
            f"collapsed={collapsed} echo={is_echo} elsewhere={elsewhere}"
        )
        return trusted, detail

    def _shadow_evaluate_rewind(
        self, abs_id: str, title_snip: str, config: dict, client_name: str,
        situation: str, detail: str, echo_clients=None,
        primary_audio_client: str | None = None,
    ) -> None:
        """Log what the corroboration rule WOULD have decided. Decides nothing (#215).

        Leader selection cannot tell a deliberate rewind from a stale client, an
        echo, or a collapsed locator, so today it guesses — and guesses in opposite
        directions depending on whether the backward mover is a text client
        (demoted, so the rewind is overwritten) or the audio client (obeyed, so a
        stale position is propagated). Both reporters on #215 are describing that
        one gap from opposite sides.

        The proposed signal is corroboration: a reader who genuinely rewound keeps
        reading, so the client emits a SEQUENCE of positions advancing from the new
        anchor, while a stale or echoed report is one sample that never advances.

        This runs in the hot path of `_determine_leader`, which must not change
        behavior in phase 0, so every failure here is swallowed.
        """
        try:
            trusted, evidence = self._rewind_trust(
                abs_id, config, client_name, echo_clients, primary_audio_client
            )
            outcome = (
                "corroborated — kept as leader"
                if trusted else
                "not corroborated — demoted, furthest-wins hands it to a peer"
            )

            logger.info(
                f"🧪 '{abs_id}' '{title_snip}' Rewind shadow [{situation}]: '{client_name}' {detail}; "
                f"{evidence} -> {outcome}"
            )
        except Exception as shadow_err:
            logger.debug(f"'{abs_id}' Rewind shadow evaluation failed: {shadow_err}", exc_info=True)

    def _get_alignment_epub_filename(self, book: Book | None) -> str | None:
        """The EPUB whose character space this book's alignment map speaks.

        A map is fitted against `book.ebook_filename` at forge time, but that
        field moves afterwards — a Storyteller artifact replaces the original
        when a readalong is matched, and `original_ebook_filename` preserves what
        was there before. So a book can carry two EPUBs whose text differs, and
        the map may be anchored to either one depending on which was current when
        it was forged. Measured here: of 29 such books, 18 are decidable and they
        split BOTH ways.

        An offset resolved in the wrong one of those two files and then looked up
        in the map is silently wrong by the difference between them — up to 5,683
        characters (338s of audio) on this library.

        Returns None when the answer is not certain, in which case callers keep
        their existing EPUB choice rather than guess. Books with a single EPUB —
        the overwhelming majority — return it without touching the map.
        """
        if not book:
            return None
        current = getattr(book, "ebook_filename", None)
        original = getattr(book, "original_ebook_filename", None)
        candidates = [name for name in (current, original) if name]
        # Dedupe while preserving order; the forge used `ebook_filename`, so it
        # goes first and wins any tie.
        seen: set[str] = set()
        candidates = [n for n in candidates if not (n in seen or seen.add(n))]
        if len(candidates) <= 1:
            return candidates[0] if candidates else None

        if not self.alignment_service:
            return None
        try:
            terminal = self.alignment_service.get_map_terminal_char(book.abs_id)
        except Exception as e:
            logger.debug(f"'{book.abs_id}' Could not read alignment map terminal char: {e}", exc_info=True)
            return None
        if not terminal:
            return None

        for name in candidates:
            try:
                _text, length = self._get_cached_ebook_text(name)
            except Exception:
                continue
            if length and int(length) == int(terminal):
                return name
        return None

    def _translate_char_offset_between_epubs(
        self, from_epub: str | None, to_epub: str | None, offset: int
    ) -> Optional[int]:
        """Express `offset` from `from_epub`'s character space in `to_epub`'s.

        Two builds of the same book differ by front matter, a foreword, or a
        publisher's boilerplate, which shifts every offset after it by a constant.
        The shift is not knowable in the abstract, so this anchors on the text
        itself: take a window at `offset` and find where that window lives in the
        other file.

        Returns None when the window cannot be located — a genuinely different
        edition — so callers fall back to using the offset unchanged rather than
        inventing a position.
        """
        if not from_epub or not to_epub or from_epub == to_epub:
            return offset
        try:
            from_text, from_len = self._get_cached_ebook_text(from_epub)
            to_text, to_len = self._get_cached_ebook_text(to_epub)
        except Exception as e:
            logger.debug(f"Could not load text to translate offset between EPUBs: {e}", exc_info=True)
            return None
        if not from_len or not to_len:
            return None

        offset = max(0, min(int(offset), from_len - 1))
        probe_len = 240
        start = offset
        if start + probe_len > from_len:
            start = max(0, from_len - probe_len)
        probe = from_text[start:start + probe_len]
        if len(probe) < 40:
            return None
        lead = offset - start

        # Search near the naive position first. The two files are near-identical,
        # so the true match is close by, and a local hit cannot be a repeat of the
        # same passage from elsewhere in the book.
        window = 60000
        near_from = max(0, offset - window)
        idx = to_text.find(probe, near_from, min(to_len, offset + window + probe_len))
        if idx < 0:
            idx = to_text.find(probe)
        if idx < 0:
            return None
        return max(0, min(idx + lead, to_len - 1))

    def _get_locator_target_epub(self, book: Book | None, leader_name: str | None) -> str | None:
        """
        Locator generation target EPUB used for cross-client updates.
        Prefer non-Storyteller EPUB so KoSync/Grimmory/ABS locators stay stable,
        but fall back to Storyteller artifact when that's all we have.
        """
        return self._get_non_story_ebook_filename(book) or self._get_storyteller_ebook_filename(book)

    def _get_audio_source_name(self, book: Book | None) -> str | None:
        if not book:
            return None
        source = getattr(book, "audio_source", None)
        if source:
            return source
        if getattr(book, "sync_mode", "audiobook") == "ebook_only":
            return None
        return "ABS"

    def _get_primary_audio_client_name(self, book: Book | None) -> str | None:
        source = self._get_audio_source_name(book)
        if source == "BookLore":
            return "BookLoreAudio"
        if source == "BookOrbit":
            return "BookOrbitAudio"
        if source == "ABS":
            return "ABS"
        return None

    def _get_audio_source_adapter(self, book: Book | None):
        source = self._get_audio_source_name(book)
        if not source:
            return None
        return self.active_audio_source_adapters.get(source)

    def _smil_timings_trusted(self, abs_id, transcript, book_text, spine_chapters) -> bool:
        """Whether a read-along's own timings can be the map without a CTC pass.

        The check runs on a map built in memory: when it fails, the stored map is
        left as it was, since a CTC pass takes its chunk boundaries from it.
        """
        try:
            alignment_map = self.alignment_service.preview_alignment_map(
                transcript, book_text, abs_id=abs_id, spine_chapters=spine_chapters)
            # Finding no slips means something only when matched words span the audio.
            checkable = bool(AlignmentService._ctc_matched_anchors(alignment_map))
            slips = find_slips(alignment_map) if checkable else []
        except Exception as e:
            logger.warning(f"Could not check the read-along timings for '{abs_id}': {e}", exc_info=True)
            return False
        if not checkable:
            logger.info(f"⚠️ Read-along timings for '{abs_id}' match too little of the text to check; "
                        "aligning with CTC")
            return False
        if not slips:
            logger.info(f"✅ Read-along timings for '{abs_id}' have no slips; using them without CTC")
            return True
        described = ", ".join(f"{lo / 3600:.2f}h to {hi / 3600:.2f}h" for lo, hi in slips[:3])
        logger.info(f"⚠️ Read-along timings for '{abs_id}' slip at {described}"
                    + (f" and {len(slips) - 3} more" if len(slips) > 3 else "") + "; aligning with CTC")
        return False

    def _ctc_local_audio_paths(self, audio_adapter, audio_source_id, abs_id):
        """Local audio file paths for CTC, or None unless every part is local.

        CTC decodes files with ffmpeg, so it needs on-disk parts. get_audio_files
        downloads/caches them (and re-downloads if a prior part was pruned).
        """
        if not audio_adapter:
            return None
        files = audio_adapter.get_audio_files(audio_source_id, bridge_key=abs_id)
        paths = [f.get("local_path") for f in (files or []) if f.get("local_path")]
        if files and len(paths) == len(files):
            return AcquiredPaths(paths, {
                f["local_path"]: tuple(f["source_fingerprint"])
                for f in files if f.get("source_fingerprint")
            })
        return None

    def _dispatch_readalong_intent(self, book) -> None:
        """Hand a freshly aligned book to read-along generation.

        The Storyteller-free Match All path records "Also generate a read-along
        EPUB" as an intent on the book; this background job is where its alignment
        completes, so this is where the intent is consumed. The dispatcher consumes
        it exactly once and does nothing for a book without one. A failure here
        must never mark the alignment job itself as failed.
        """
        dispatcher = getattr(self, "readalong_intent_dispatcher", None)
        if dispatcher is None:
            return
        try:
            dispatcher(book)
        except Exception as e:
            logger.warning(
                "Read-along EPUB: post-alignment dispatch failed for '%s': %s",
                getattr(book, "abs_id", None), e, exc_info=True,
            )

    def _try_ctc_alignment(self, abs_id: str, audio_paths: list, book_text: str,
                           spine_chapters: Optional[list], abs_title: str,
                           audio_duration: Optional[float], source_label: str,
                           progress_callback=None) -> bool:
        """Run one CTC forced-alignment attempt and log its outcome (issue #426).

        `_run_background_job` calls `AlignmentService.align_forced_and_store` from
        two places -- the pre-transcription attempt and the post-transcript upgrade
        -- that are otherwise near-duplicate try/except/log blocks. This is their
        single shared implementation: it re-raises `TranscriptionCancelled` and
        catches/logs any other exception exactly as both call sites did before,
        returning whether a CTC map was stored.

        `source_label` is ``"attempt"`` for the pre-transcription call site and
        ``"upgrade"`` for the post-transcript one; it selects each site's existing,
        byte-identical success and failure log text (the two sites word their
        failure log differently, so this is not just a success-message suffix).

        `progress_callback`, when given, receives the model pass's 0.0-1.0 progress.
        """
        is_upgrade = source_label == "upgrade"
        ctc_kwargs = {"spine_chapters": spine_chapters, "audio_duration": audio_duration}
        fingerprints = getattr(audio_paths, "fingerprints", None)
        if fingerprints:
            ctc_kwargs["source_check"] = lambda seam: verify_unchanged(abs_id, fingerprints, seam)
        if progress_callback is not None:
            ctc_kwargs["progress_callback"] = progress_callback
        try:
            stored = self.alignment_service.align_forced_and_store(
                abs_id, audio_paths, book_text, **ctc_kwargs,
            )
        except (TranscriptionCancelled, SourceAudioChanged):
            raise
        except Exception as ctc_err:
            verify_unchanged(abs_id, fingerprints, "falling back after a CTC failure")
            if is_upgrade:
                logger.warning(f"CTC upgrade failed for '{abs_id}': {ctc_err}", exc_info=True)
            else:
                logger.warning(f"CTC alignment failed for '{abs_id}': {ctc_err}", exc_info=True)
            return False
        if stored:
            if is_upgrade:
                logger.info(
                    "CTC forced-alignment map generated for "
                    f"'{sanitize_log_data(abs_title)}' (from transcript boundaries)"
                )
            else:
                logger.info(f"CTC forced-alignment map generated for '{sanitize_log_data(abs_title)}'")
        return stored

    @staticmethod
    def _freshness_guards_enabled() -> bool:
        """Kill switch for the Phase 2 freshness guards (staleness suppression +
        rollback veto). Read per call so the settings UI applies immediately."""
        return os.environ.get("SYNC_FRESHNESS_GUARDS", "true").strip().lower() in ("true", "1", "yes", "on")

    @staticmethod
    def _rollback_veto_tolerance_seconds() -> float:
        """How much newer a peer's service timestamp must be before a behind
        candidate is vetoed. Generous by default to absorb clock skew between
        services — this is a veto threshold, not an arbitration signal."""
        try:
            return float(os.environ.get("SYNC_ROLLBACK_VETO_SECONDS", "600") or 600)
        except (TypeError, ValueError):
            return 600.0

    @staticmethod
    def _locator_roundtrip_seconds_tolerance() -> float:
        """How far apart two offsets may be on the audio timeline before a
        character-close locator is refused as seam-crossing. Read per call so
        the settings UI applies immediately.

        The `or` and the except are not defensive padding: clearing this field
        in the settings UI stores an empty string (`web_server`'s POST /settings
        keeps cleared keys as ""), and `load_settings` mirrors that straight
        into `os.environ` because DB values always win. A bare `float("")` would
        raise, and both callers of this value sit inside a broad `except
        Exception`, so the failure would present as the alignment-direct locator
        path silently switching itself off for every book."""
        try:
            return float(os.environ.get("LOCATOR_ROUNDTRIP_TOLERANCE_SECONDS", "30") or 30)
        except (TypeError, ValueError):
            return 30.0

    @staticmethod
    def _own_writeback_window_seconds() -> int:
        """How long a recorded own-write stays usable as evidence that a peer's
        position is BookBridge's own echo.

        A follower write is only observed on the NEXT cycle, so the tracker's 60s
        default is far too short at any realistic cadence. Sized from the sync
        period with slack, and capped at the tracker's own 3600s retention horizon
        beyond which no marker survives anyway. The percentage match, not this
        window, is what keeps the exclusion honest: a peer the user actually moved
        no longer matches the value we wrote."""
        try:
            period_mins = float(os.environ.get("SYNC_PERIOD_MINS", "5") or 5)
        except (TypeError, ValueError):
            period_mins = 5.0
        window = period_mins * 120.0 + 60.0
        return int(max(600.0, min(window, 3600.0)))

    def _peer_position_is_own_writeback(
        self, abs_id: str, client_name: str, observed_pct: float, margin: float,
        observed_marker: object = None, title_snip: str = "",
        external_write_age: Optional[float] = None,
    ) -> bool:
        """Whether a peer's current position is the echo of BookBridge's own write.

        The rollback veto reads a peer's fresh service timestamp as evidence the
        user is active there. That inference fails for a client BookBridge itself
        writes to every cycle: the service restamps on write, so the peer we just
        pushed to always looks newest and vetoes a genuine rewind forever (#413).
        A peer stops counting as evidence only when a recorded own-write — scoped
        to this user, or to the unscoped namespace a globally-triggered sync
        records under — still matches the value the service now reports. A missing,
        expired, percentage-less, mismatched or wrong-user marker leaves the veto
        exactly as it was.

        When the client supplies a position marker (an opaque, service-stored
        provenance token the service returns verbatim until someone else writes
        to it — #447), that identity match takes precedence over the percentage
        match: a user read landing within `margin` of our last write is no longer
        mistaken for our own echo, and a marker that has moved on is never
        mistaken for an echo just because the percentage still happens to be
        close.

        `external_write_age` is how long ago a device wrote the observed value, as
        the built-in KoSync server saw it. A device write newer than ours is user
        movement however close the percentages land."""
        try:
            from src.services.write_tracker import GLOBAL_USER, get_recent_write, marker_echo_verdict
        except ImportError:
            return False

        window = self._own_writeback_window_seconds()
        recent = get_recent_write(client_name, abs_id, suppression_window=window)
        if recent is None:
            recent = get_recent_write(
                client_name, abs_id, suppression_window=window, user_id=GLOBAL_USER
            )
        if not recent:
            return False

        # Same process clock (the built-in server); read slightly earlier, so any skew errs toward echo.
        if isinstance(external_write_age, (int, float)) and external_write_age < recent['age']:
            logger.info(
                f"🪞 '{abs_id}' '{title_snip}' '{client_name}' ({observed_pct:.2%}) was written by a "
                f"device {external_write_age:.0f}s ago, after BookBridge's own write-back "
                f"{recent['age']:.0f}s ago - treating it as user movement"
            )
            return False

        verdict = marker_echo_verdict(recent, observed_marker)
        if verdict is not None:
            if verdict is False:
                written_pct = recent.get('pct')
                try:
                    margin_matched = (
                        written_pct is not None
                        and observed_pct is not None
                        and abs(float(written_pct) - float(observed_pct)) <= margin
                    )
                except (TypeError, ValueError):
                    margin_matched = False
                if margin_matched:
                    logger.info(
                        f"🪞 '{abs_id}' '{title_snip}' '{client_name}' ({observed_pct:.2%}) is within "
                        f"{margin:.2%} of BookBridge's own write-back ({written_pct:.2%}), but the "
                        f"service's position marker changed since that write - treating it as user movement"
                    )
            return verdict

        written_pct = recent.get('pct')
        if written_pct is None or observed_pct is None:
            return False
        try:
            return abs(float(written_pct) - float(observed_pct)) <= margin
        except (TypeError, ValueError):
            return False

    @staticmethod
    def _bookorbit_readalong_policy() -> str:
        """'defer' | 'takeover' | 'ignore' — read per call so Settings applies live."""
        raw = (os.environ.get('BOOKORBIT_READALONG_POLICY', 'defer') or 'defer').strip().lower()
        if raw not in _BOOKORBIT_READALONG_POLICIES:
            logger.warning(
                f"⚠️ BOOKORBIT_READALONG_POLICY={sanitize_log_data(raw)} is not one of "
                f"{'/'.join(sorted(_BOOKORBIT_READALONG_POLICIES))} — using 'defer'"
            )
            return 'defer'
        return raw

    def _mark_bookorbit_readalong_mirror(self, book, config, abs_id: str, title_snip: str) -> None:
        """Flag the BookOrbit audio state as BookOrbit's own mirror of our writes.

        BookOrbit v3.0.0 keeps one book entry's audiobook and media-overlay EPUB
        positions in step, and it does so from the very endpoints BookBridge
        writes to: a push to `POST /books/files/{id}/progress` moves that entry's
        audio position, and a push to `PATCH /books/{id}/audio-progress` moves its
        EPUB. When the bridge maps BOTH of a book's formats onto that ONE entry,
        every write it makes is answered by a second, BookOrbit-authored write to
        the other format.

        That second write is invisible to the echo guards: `record_write` recorded
        'BookOrbit', the movement surfaces under 'BookOrbitAudio', and
        `_peer_position_is_own_writeback` matches by value — which BookOrbit's own
        SMIL mapping of our position will not reproduce. So the next cycle reads
        it as user movement and round-trips a text position through the audio
        timeline.

        Rather than weaken a value-matched guard, stop creating the second writer:
        mark the audio side as a mirror, which excludes it from leading and from
        being written. BookBridge drives the ebook side (a CFI and an xpointer,
        against the audio side's single scalar) and BookOrbit fans it out.

        Only fires when both formats resolve to the same BookOrbit entry AND
        BookOrbit itself reports `readAloudSync.state == 'enabled'` for it — a
        pre-v3 server, a disabled entry, a missing media overlay or mismatched
        durations all leave the cycle exactly as it was.
        """
        audio_state = config.get('BookOrbitAudio')
        if audio_state is None or 'BookOrbit' not in config:
            return

        policy = self._bookorbit_readalong_policy()
        if policy == 'ignore':
            return

        ebook_client = self.sync_clients.get('BookOrbit')
        audio_client = self.sync_clients.get('BookOrbitAudio')
        if ebook_client is None or audio_client is None:
            return

        try:
            ebook_entry = ebook_client.resolve_bookorbit_book_id(book)
            audio_entry = audio_client.resolve_bookorbit_book_id(book)
        except Exception as e:
            logger.debug(f"'{abs_id}' BookOrbit read-along entry resolution failed: {e}", exc_info=True)
            return

        if ebook_entry is None or audio_entry is None:
            return
        if str(ebook_entry) != str(audio_entry):
            # The common shape: audio and text are separate BookOrbit entries, and
            # BookOrbit's sync never spans entries. Nothing to defer to.
            return

        key = f"bookorbit_readalong:{abs_id}"
        try:
            sync = ebook_client.client.get_read_aloud_sync(audio_entry)
        except Exception as e:
            logger.debug(f"'{abs_id}' BookOrbit readAloudSync lookup failed: {e}", exc_info=True)
            return

        if not ebook_client.client.read_aloud_sync_is_active(sync):
            get_persistent_condition_logger().resolve(
                logger, key,
                f"🔗 '{abs_id}' '{title_snip}' BookOrbit read-along sync is no longer "
                f"active on entry {audio_entry} — BookBridge drives both formats again",
            )
            return

        if policy == 'takeover':
            if ebook_client.client.set_read_aloud_sync_mode(audio_entry, 'disabled'):
                logger.info(
                    f"🔗 '{abs_id}' '{title_snip}' BOOKORBIT_READALONG_POLICY=takeover — "
                    f"disabled BookOrbit's read-along sync on entry {audio_entry}; "
                    f"BookBridge now drives both formats"
                )
                return
            logger.warning(
                f"⚠️ '{abs_id}' '{title_snip}' Could not disable BookOrbit's read-along sync "
                f"on entry {audio_entry} — deferring to it for this cycle instead"
            )

        audio_state.current['_readalong_mirror'] = True
        if audio_state.current.get('pct') != audio_state.previous_pct:
            # Nothing writes the mirror, so record what it reports here, before any
            # no-write exit: the row would otherwise stay at its pre-mirror value, shown
            # in the UI and re-detected as a change on every poll.
            self._persist_state_snapshot(book, 'BookOrbitAudio', audio_state.current, time.time())
        get_persistent_condition_logger().warn(
            logger, key,
            f"🔗 '{abs_id}' '{title_snip}' BookOrbit read-along sync is active on entry "
            f"{audio_entry} — writing the ebook side only; the audio position is "
            f"BookOrbit's mirror of that write, so it cannot lead or be written",
            level=logging.INFO,
        )

    def _build_text_anchors(self, full_text: str, char_offset: int):
        if not full_text:
            return "", "", ""

        text_len = len(full_text)
        idx = max(0, min(int(char_offset), text_len - 1))
        prefix_anchor = full_text[max(0, idx - 60):idx][-60:]
        suffix_anchor = full_text[idx:min(text_len, idx + 60)][:60]
        context_window = full_text[max(0, idx - 120):min(text_len, idx + 120)]
        return prefix_anchor, suffix_anchor, context_window

    def _resolve_href_to_char_offset(self, ebook_filename: str, href: str, chapter_progress: float | None = None, pct: float | None = None, total_text_len: int | None = None):
        """Map an href (and optional chapter progression) to a global character offset."""
        if not ebook_filename or not href:
            return None, None

        try:
            book_path = self.ebook_parser.resolve_book_path(ebook_filename)
            _full_text, spine_map = self.ebook_parser.extract_text_and_map(book_path)
            if not spine_map:
                return None, None

            target_item = find_spine_item(spine_map, href)
            if not target_item:
                return None, None

            start = int(target_item.get("start", 0))
            end = int(target_item.get("end", start))
            # A finish outranks the chapter hint: Kobo files its 100% bookmark on the
            # (often empty) title page, with in-chapter progress 0 (#537).
            if pct is not None and total_text_len and pct >= self._completion_threshold():
                return int(pct * total_text_len), "href_pct"
            if end <= start:
                return max(0, start), "href_only"

            if chapter_progress is not None:
                try:
                    progress = max(0.0, min(float(chapter_progress), 1.0))
                except (TypeError, ValueError):
                    progress = None
                if progress is not None:
                    return start + int((end - start) * progress), "href_progression"

            if chapter_progress is None and pct is not None and total_text_len:
                pct_offset = int(pct * total_text_len)
                if start <= pct_offset < end:
                    return pct_offset, "href_pct"

            return start, "href_only"
        except Exception:
            return None, None

    def _roundtrip_time_error(self, abs_id: str, offset_a: int, offset_b: int) -> Optional[float]:
        """Absolute audio-time difference (seconds) between two char offsets.

        The authoritative replacement for a character-distance round-trip check
        whenever `abs_id` has an alignment map: a segmented map (out-of-order
        narration, issue #426) makes the char->time function discontinuous at
        segment seams, so two char offsets that are close together can sit on
        opposite sides of a seam and be hours apart in audio time — and,
        symmetrically, two char offsets that are far apart can land within the
        same segment and be seconds apart in audio time.

        Returns None — "cannot judge in time" — when there is no alignment
        service, no stored alignment map, or either offset fails to resolve to
        a timestamp. Never raises: any lookup exception is treated the same as
        "cannot judge in time" so callers can fall back to the character
        comparison unconditionally.
        """
        try:
            alignment_service = getattr(self, "alignment_service", None)
            if not alignment_service:
                return None
            time_a = alignment_service.get_time_for_char(abs_id, int(offset_a))
            time_b = alignment_service.get_time_for_char(abs_id, int(offset_b))
            if time_a is None or time_b is None:
                return None
            return abs(float(time_a) - float(time_b))
        except Exception as exc:
            logger.debug(f"'{abs_id}' Round-trip time-error lookup failed: {exc}", exc_info=True)
            return None

    def _validate_and_stabilize_locator(
        self,
        book: Book,
        target_offset: int,
        locator: LocatorResult,
        ebook_filename: str | None = None,
    ):
        """Round-trip validate locator fields and deterministically degrade to safer fields.

        Characters are the wrong unit whenever `abs_id` has an alignment map: a
        segmented map (out-of-order narration, issue #426) makes the char->time
        function discontinuous at segment seams, so a tiny char round-trip error
        can sit on the far side of a seam and be hours off in audio time, while a
        large char error on the near side of the same seam is negligible in time.
        Each round-trip check below is therefore judged in audio-time via
        `_roundtrip_time_error` whenever that is possible (an alignment map
        exists and both offsets resolve to a timestamp); it falls back to the
        original character-distance comparison unchanged when it is not.
        """
        target_epub = ebook_filename or self._get_non_story_ebook_filename(book) or getattr(book, "ebook_filename", None)
        if not locator or not target_epub:
            return locator

        tolerance = int(os.getenv("CROSSFORMAT_ROUNDTRIP_TOLERANCE_CHARS", self.ebook_parser.locator_roundtrip_tolerance))
        roundtrip_seconds_tolerance = self._locator_roundtrip_seconds_tolerance()
        safe_locator = LocatorResult(**vars(locator))
        fallback = []

        def _within_tolerance(offset, char_error, label: str) -> bool:
            """True when `offset` round-trips close enough to `target_offset`.

            This locator has TWO kinds of consumer, which is what makes the
            asymmetry below the right one. It is written to ebook clients (xpath
            to KoSync, CFI to Grimmory/BookOrbit), and it is also the thing
            BookLoreAudio and BookOrbitAudio re-derive a timestamp from, via
            `match_index` and `get_time_for_text`.

            Characters decide ACCEPTANCE, because the reader's eye lands at a
            text position — unchanged. Audio time is a VETO only, never a
            licence. A segmented map (out-of-order narration, #426) makes
            char->time discontinuous at segment seams: two offsets a couple of
            characters apart can be hours apart in audio, and an audio follower
            re-deriving from that locator would be stranded there. So a
            character-close locator is still rejected when it lands across a
            seam. The converse is deliberately NOT allowed — a locator thousands
            of characters away is wrong for the reader no matter how close it
            happens to be in audio time.

            Refusing is cheap on both sides, which is why a veto here is safe:
            xpath falls back to percent-only and KoSync is a percentage protocol
            anyway, while CFI falls back to regeneration from `target_offset`,
            which is character-exact by construction.

            Contrast `_hydrate_cfi_locator`, which is character-judged with no
            time veto at all: its output reaches only `_CFI_DEPENDENT_CLIENTS`,
            no audio follower ever sees it, and its only fallback is the bare
            percentage a Kobo-backed device ignores (#364).
            """
            if offset is None:
                return False
            if char_error is None or char_error > tolerance:
                return False
            time_error = self._roundtrip_time_error(book.abs_id, int(offset), int(target_offset))
            if time_error is not None and time_error > roundtrip_seconds_tolerance:
                logger.info(
                    f"🚧 '{book.abs_id}' Locator round-trip rejected ({label}): offsets "
                    f"{offset}->{target_offset} differ by {time_error:.1f}s on the audio "
                    f"timeline (> {roundtrip_seconds_tolerance:.0f}s) — a segment seam or a "
                    f"bad anchor; keeping the safer locator"
                )
                return False
            return True

        ko_offset = None
        if safe_locator.perfect_ko_xpath:
            ko_offset = self.ebook_parser.resolve_xpath_to_index(target_epub, safe_locator.perfect_ko_xpath)
        if ko_offset is None and safe_locator.xpath:
            ko_offset = self.ebook_parser.resolve_xpath_to_index(target_epub, safe_locator.xpath)
        if ko_offset is None:
            # XPath unresolvable — set error above tolerance to trigger fallback
            # instead of pretending it resolved with zero error.
            ko_error = tolerance + 1
            ko_within_tolerance = False
        else:
            ko_error = abs(int(ko_offset) - int(target_offset))
            ko_within_tolerance = _within_tolerance(ko_offset, ko_error, "xpath")
        if not ko_within_tolerance:
            sentence_xpath = self.ebook_parser.get_sentence_level_ko_xpath(target_epub, safe_locator.percentage)
            sentence_offset = self.ebook_parser.resolve_xpath_to_index(target_epub, sentence_xpath) if sentence_xpath else None
            sentence_error = abs(int(sentence_offset) - int(target_offset)) if sentence_offset is not None else None
            if sentence_xpath and _within_tolerance(sentence_offset, sentence_error, "sentence_xpath"):
                safe_locator.xpath = sentence_xpath
                safe_locator.perfect_ko_xpath = sentence_xpath
                fallback.append("ko=sentence_xpath")
            else:
                safe_locator.xpath = None
                safe_locator.perfect_ko_xpath = None
                fallback.append("ko=percent_only")

        cfi_offset = self.ebook_parser.resolve_cfi_to_index(target_epub, safe_locator.cfi) if safe_locator.cfi else None
        cfi_error = abs(int(cfi_offset) - int(target_offset)) if cfi_offset is not None else None
        cfi_within_tolerance = _within_tolerance(cfi_offset, cfi_error, "cfi")
        if not cfi_within_tolerance:
            regenerated_cfi = None
            regenerated_offset = None
            regenerated_error = None

            # Prefer a fresh CFI derived from the canonical target offset instead of
            # dropping to percent-only Grimmory writes.
            try:
                regenerated_locator = self.ebook_parser.get_locator_from_char_offset(target_epub, int(target_offset))
                candidate_cfi = getattr(regenerated_locator, "cfi", None)
                if isinstance(candidate_cfi, str) and candidate_cfi:
                    regenerated_cfi = candidate_cfi
                    regenerated_offset = self.ebook_parser.resolve_cfi_to_index(target_epub, regenerated_cfi)
                    if regenerated_offset is not None:
                        regenerated_error = abs(int(regenerated_offset) - int(target_offset))
            except Exception as regen_err:
                logger.debug(f"'{book.abs_id}' Failed to regenerate CFI for Grimmory fallback: {regen_err}")

            if regenerated_cfi and _within_tolerance(regenerated_offset, regenerated_error, "regenerated_cfi"):
                safe_locator.cfi = regenerated_cfi
                cfi_offset = regenerated_offset
                cfi_error = regenerated_error
                fallback.append("booklore=regenerated_cfi")
            elif regenerated_cfi:
                # Regenerated CFI failed round-trip — sending it risks collapsed
                # positions on Grimmory/BookOrbit. Discard entirely.
                safe_locator.cfi = None
                fallback.append("booklore=regenerated_cfi_rejected")
            elif safe_locator.cfi:
                fallback.append("booklore=keep_unstable_cfi")
            else:
                fallback.append("booklore=no_cfi_available")

        logger.debug(
            f"'{book.abs_id}' time->ebook locator roundtrip: ts_target_offset={int(target_offset)} "
            f"ko_offset={ko_offset} ko_error={ko_error} cfi_offset={cfi_offset} cfi_error={cfi_error} "
            f"fallback={','.join(fallback) if fallback else 'none'}"
        )
        return safe_locator


    @property
    def sync_clients(self) -> dict:
        """Active sync clients for the current operation.

        Multi-user: a per-user cycle sets an override (its own configured client
        bundle) via `_sync_clients_override`; everything else uses the global
        clients built from the shared/admin config. Reading this property inside
        a cycle thread therefore transparently yields the right user's clients.
        """
        override = _sync_clients_override.get()
        return override if override is not None else self._global_sync_clients

    @sync_clients.setter
    def sync_clients(self, value):
        # Direct assignment sets the global bundle (used by tests and any
        # caller that swaps the client set); per-cycle overrides go through the
        # contextvar, not this attribute.
        self._global_sync_clients = value

    @property
    def active_client_bundle(self):
        """Full per-user client bundle for the current operation, if any."""
        return _client_bundle_override.get()

    def _active_bundle_attr(self, attr_name: str, fallback_name: str = None):
        bundle = self.active_client_bundle
        if bundle is not None:
            return getattr(bundle, attr_name, None)
        return getattr(self, fallback_name or attr_name, None)

    def _client_bundle_for_book_claimant(self, book):
        """Return a claimant's per-user client bundle for catalog background work."""
        if self.active_client_bundle is not None:
            return self.active_client_bundle

        registry = getattr(self, "user_client_registry", None)
        db = getattr(self, "database_service", None)
        abs_id = getattr(book, "abs_id", None)
        if registry is None or db is None or not abs_id or not hasattr(db, "get_book_user_ids"):
            return None

        try:
            user_ids = db.get_book_user_ids(abs_id)
        except Exception as exc:
            logger.warning("Could not resolve claimant for pending job '%s': %s", abs_id, exc, exc_info=True)
            return None

        # Prefer the book's designated owner when it is among the claimants so a
        # background job runs under a deterministic user's credentials instead of
        # an arbitrary (DB-order) claimant's tokens.
        ordered_ids = list(user_ids or [])
        owner_id = getattr(book, "user_id", None)
        if owner_id is not None and owner_id in ordered_ids:
            ordered_ids = [owner_id] + [u for u in ordered_ids if u != owner_id]

        # For a shared/multi-claimant book, the preferred (e.g. owner) claimant
        # may simply not have a personal credential configured for this book's
        # audio source (per-user keys like ABS_KEY don't fall back to the global
        # admin key). Skip to the next claimant in that case rather than handing
        # back a bundle that will silently fail every ABS call; only fall back to
        # an unconfigured bundle when no claimant is configured at all, which
        # keeps single-claimant behavior identical to before.
        audio_source = self._get_audio_source_name(book)
        client_attr = _AUDIO_SOURCE_CLIENT_ATTR.get(audio_source)

        fallback_bundle = None
        for user_id in ordered_ids:
            try:
                bundle = registry.get_clients(user_id)
            except Exception as exc:
                logger.warning(
                    "Could not build claimant client bundle for pending job '%s' user_id=%s: %s",
                    abs_id,
                    user_id,
                    exc,
                    exc_info=True,
                )
                continue

            logger.debug(
                "Claimant bundle for '%s': user_id=%s (source: %s)",
                abs_id, user_id,
                "owner" if user_id == owner_id else "claimant",
            )
            if fallback_bundle is None:
                fallback_bundle = bundle

            client = getattr(bundle, client_attr, None) if client_attr else None
            is_configured = getattr(client, "is_configured", None)
            if client is None or is_configured is None or is_configured():
                return bundle

            if len(ordered_ids) > 1:
                logger.info(
                    "Claimant user_id=%s for '%s' has an unconfigured %s client; trying next claimant",
                    user_id, abs_id, audio_source,
                )

        return fallback_bundle

    @property
    def active_abs_client(self):
        return self._active_bundle_attr("abs_client")

    @property
    def active_booklore_client(self):
        return self._active_bundle_attr("booklore_client")

    @property
    def active_bookorbit_client(self):
        return self._active_bundle_attr("bookorbit_client")

    @property
    def active_kavita_client(self):
        return self._active_bundle_attr("kavita_client")

    @property
    def active_storyteller_client(self):
        return self._active_bundle_attr("storyteller_client")

    @property
    def active_library_service(self):
        """LibraryService for the current operation, scoped to the active user."""
        override = _library_service_override.get()
        if override is not None:
            return override
        bundle = self.active_client_bundle
        if bundle is not None:
            return getattr(bundle, "library_service", None)
        return getattr(self, "library_service", None)

    @property
    def active_audio_source_adapters(self):
        bookorbit_audio_on = env_truthy("BOOKORBIT_AUDIO_ENABLED", "true")
        bundle = self.active_client_bundle
        if bundle is None:
            adapters = dict(getattr(self, "audio_source_adapters", {}) or {})
            if not bookorbit_audio_on:
                adapters.pop("BookOrbit", None)
            return adapters

        adapters = {}
        abs_client = getattr(bundle, "abs_client", None)
        if abs_client is not None:
            adapters["ABS"] = ABSAudioSourceAdapter(abs_client, self.data_dir or Path("/data"))

        booklore_client = getattr(bundle, "booklore_client", None)
        if booklore_client is not None:
            adapters["BookLore"] = BookLoreAudioSourceAdapter(
                booklore_client,
                self.data_dir or Path("/data"),
            )

        bookorbit_client = getattr(bundle, "bookorbit_client", None)
        if bookorbit_client is not None and bookorbit_audio_on:
            adapters["BookOrbit"] = BookOrbitAudioSourceAdapter(
                bookorbit_client,
                self.data_dir or Path("/data"),
            )
        return adapters

    def _setup_sync_clients(self, clients: dict[str, SyncClient]):
        self._global_sync_clients = {}
        for name, client in clients.items():
            if client.is_configured():
                self._global_sync_clients[name] = client
                logger.info(f"🚀 Sync client enabled: '{name}'")
            else:
                logger.debug(f"Sync client disabled/unconfigured: '{name}'")

    def _primary_admin(self):
        """The first active admin, or None. Used only to pick whose clients to check."""
        if self.database_service is None:
            return None
        try:
            return next(
                (
                    user for user in self.database_service.list_users()
                    if getattr(user, "role", "") == "admin" and getattr(user, "active", 0)
                ),
                None,
            )
        except Exception as exc:
            logger.debug("Could not resolve a primary admin for startup checks: %s", exc)
            return None

    def _startup_check_targets(self):
        """Return the (name, client) pairs whose connections to verify at startup.

        The global clients are built from ``os.environ``, which on a multi-user
        install still holds the pre-migration copy of every per-user credential.
        Those copies have no Settings UI, so they cannot be corrected and are free
        to drift the moment a user rotates a token — at which point the global
        client reports a connection failure for a credential nothing actually syncs
        with. Prefer the primary admin's own clients, which are what their syncs
        really use; fall back to the global ones when there is no admin or no
        registry (single-user, or a test harness).
        """
        global_clients = dict(self.sync_clients or {})
        if self.user_client_registry is None:
            return list(global_clients.items())

        admin = self._primary_admin()
        if admin is None:
            return list(global_clients.items())

        try:
            bundle = self.user_client_registry.get_clients(admin.id)
            per_user = dict(getattr(bundle, "sync_clients", None) or {})
        except Exception as exc:
            logger.debug(
                "Falling back to global clients for startup checks: %s", exc, exc_info=True
            )
            return list(global_clients.items())

        return [(name, per_user.get(name, client)) for name, client in global_clients.items()]

    def startup_checks(self) -> None:
        """Verify configured service connections without blocking app setup."""
        # Check configured sync clients
        for client_name, client in self._startup_check_targets():
            try:
                # An unconfigured client has nothing to verify. Reporting it as a
                # connection *failure* is misleading — it is how a service the
                # operator does not use looks.
                if not client.is_configured():
                    logger.debug("Startup check skipped: '%s' is not configured", client_name)
                    continue
                # Most clients report failure (e.g. a 401) by returning False, not raising.
                if client.check_connection() is False:
                    logger.warning(f"⚠️ '{client_name}' connection failed: the connection check returned False")
                    continue
                logger.info(f"✅ '{client_name}' connection verified")
            except Exception as e:
                logger.warning(f"⚠️ '{client_name}' connection failed: {e}", exc_info=True)
        
        # Check CWA integration status.
        if self.library_service and self.library_service.cwa_client:
            cwa = self.library_service.cwa_client
            if (
                self.user_client_registry is not None
                and not getattr(cwa, "username", None)
                and not getattr(cwa, "password", None)
            ):
                logger.debug("CWA global startup check skipped; per-user credentials are available through registry")
                cwa = None
            if cwa is None:
                pass
            elif cwa.is_configured():
                # check_connection() logs its own Success/Fail messages and verifies Authentication
                if cwa.check_connection():
                    # If connected, ensure search template is cached
                    template = cwa._get_search_template()
                    if template:
                        logger.info(f"   📚 CWA search template: {template}")
            else:
                logger.debug("CWA not configured (disabled or missing server URL)")
        else:
            logger.debug("CWA not available (library_service or cwa_client missing)")
        
        # Check ABS ebook search capability.
        if self.abs_client:
            try:
                # Just verify methods exist (don't actually search during startup)
                if hasattr(self.abs_client, 'get_ebook_files') and hasattr(self.abs_client, 'search_ebooks'):
                    logger.info("✅ ABS ebook methods available (get_ebook_files, search_ebooks)")
                else:
                    logger.warning("⚠️ ABS ebook methods missing - ebook search may not work")
            except Exception as e:
                logger.warning(f"⚠️ ABS ebook check failed: {e}", exc_info=True)

        # Clean up orphaned cache files.
        # DISABLED: Current logic is too aggressive (deletes original_ebook_filename for linked books).
        # We rely on delete_mapping in web_server.py to handle explicit deletions.

    def cleanup_stale_jobs(self):
        """Reset jobs that were interrupted mid-process on restart."""
        try:
            sentinel = Path(os.environ.get("DATA_DIR", "/data")) / ".last_exit_code"
            restart_error = "Interrupted by restart"
            if sentinel.exists():
                try:
                    code = sentinel.read_text().strip()
                    sentinel.unlink(missing_ok=True)
                    if code == "137":
                        restart_error = "OOM killed (exit 137)"
                except Exception:
                    pass

            # Get books with crashed status and reset them to active
            crashed_books = self.database_service.get_books_by_status('crashed')
            for book in crashed_books:
                book.status = 'active'
                self.database_service.save_book(book)
                logger.info(f"✅ Reset crashed book status: {sanitize_log_data(book.abs_title)}")

            # Get books with processing status and mark them for retry
            # Get books with processing status OR failed_retry_later and check if they actually finished
            # This covers cases where a job finished but status failed to update, or previous restart marked it failed
            candidates = self.database_service.get_books_by_status('processing') + \
                         self.database_service.get_books_by_status('failed_retry_later')
            
            for book in candidates:
                # A remote alignment worker's book was not interrupted by this
                # restart. Its lease decides: heartbeats keep it, and an expired
                # lease puts it back in the queue (check_pending_jobs).
                if book.status == 'processing':
                    worker = self.database_service.alignment_lease_owner(book.abs_id)
                    if worker is not None:
                        logger.info(
                            "⏳ Leaving '%s' with alignment worker '%s'",
                            sanitize_log_data(book.abs_title), sanitize_log_data(worker),
                        )
                        continue
                # Check if alignment actually exists (job finished but status update failed)
                original_status = book.status
                has_alignment = self._promote_alignment_backed_book(book)
                
                if has_alignment:
                    # Only log if we are CHANGING status (active is goal)
                    if original_status != 'active':
                        logger.info(f"✅ Found orphan alignment for '{original_status}' book: {sanitize_log_data(book.abs_title)} — Marking ACTIVE")
                elif book.status == 'processing':
                     # Only mark processing checks as failed (failed are already failed)
                    logger.info(f"⚡ Recovering interrupted job: {sanitize_log_data(book.abs_title)}")
                    interrupted_job = self.database_service.get_latest_job(
                        book.abs_id, kind=JOB_KIND_ALIGNMENT
                    )
                    stage = getattr(interrupted_job, "stage", None)
                    existing_retries = (getattr(interrupted_job, "retry_count", 0) or 0)
                    recovery_marker = stage in {
                        "ebook_input_recovery", "ebook_input_recovery_manual",
                    }
                    retries = existing_retries if recovery_marker else 0
                    max_retries = int(os.getenv("JOB_MAX_RETRIES", 5))
                    recovery_interrupted = stage == "ebook_input_recovery"
                    if recovery_interrupted:
                        retries += 1
                    manual_recovery = (
                        stage == "ebook_input_recovery_manual"
                        or (recovery_interrupted and retries >= max_retries)
                    )
                    book.status = 'failed_permanent' if manual_recovery else 'failed_retry_later'
                    self.database_service.save_book(book)

                    # Also update the job record with error info
                    job = Job(
                        abs_id=book.abs_id,
                        last_attempt=time.time(),
                        retry_count=retries,
                        last_error=(
                            f"{restart_error}; recovery needs manual review"
                            if manual_recovery else restart_error
                        ),
                        progress=getattr(interrupted_job, "progress", 0.0) or 0.0,
                        kind=JOB_KIND_ALIGNMENT,
                        stage=(
                            "ebook_input_recovery_manual" if manual_recovery
                            else stage
                        ),
                        recovery_identity=(
                            getattr(interrupted_job, "recovery_identity", None)
                            if recovery_marker else None
                        ),
                    )
                    self.database_service.save_job(job)

        except Exception as e:
            logger.error(f"❌ Error cleaning up stale jobs: {e}", exc_info=True)

    @staticmethod
    def _dir_size_bytes(directory: Path) -> int:
        total = 0
        try:
            for root, _dirs, files in os.walk(directory):
                for fname in files:
                    fpath = Path(root) / fname
                    try:
                        if not fpath.is_symlink():
                            total += fpath.stat().st_size
                    except OSError:
                        pass
        except OSError:
            pass
        return total

    def cleanup_cache(self):
        """Delete files from ebook cache and audio cache that are not referenced in the DB."""
        epub_exists = bool(getattr(self, "epub_cache_dir", None) and self.epub_cache_dir.exists())
        audio_cache_dir = Path(self.data_dir) / "audio_cache" if getattr(self, "data_dir", None) else None
        audio_exists = bool(audio_cache_dir and audio_cache_dir.exists())
        if not epub_exists and not audio_exists:
            return

        logger.info("🧹 Starting ebook cache cleanup...")
        
        try:
            deleted_count = 0
            reclaimed_bytes = 0

            if epub_exists:
                # 1. Collect all valid filenames from DB
                valid_filenames = set()

                # From Active Books
                books = self.database_service.get_all_books()
                for book in books:
                    if book.ebook_filename:
                        valid_filenames.add(book.ebook_filename)
                    if book.original_ebook_filename:
                        valid_filenames.add(book.original_ebook_filename)

                # From Pending Suggestions (covers auto-discovery matches)
                suggestions = self.database_service.get_all_pending_suggestions(all_users=True)
                for suggestion in suggestions:
                    # matches property automatically parses the JSON
                    for match in suggestion.matches:
                        if match.get('filename'):
                            valid_filenames.add(match['filename'])

                # 2. Iterate cache and delete orphans
                for file_path in self.epub_cache_dir.iterdir():
                    # Only check files, and ensure we don't delete if it's in our valid list
                    if file_path.is_file() and file_path.name not in valid_filenames:
                        try:
                            st = file_path.stat()
                            if (
                                file_path.name.startswith(".tmp_epub_")
                                and file_path.name.endswith(".tmp")
                                and (time.time() - st.st_mtime) < 3600
                            ):
                                continue
                            # An ABS download is not named after the book until its job stores it.
                            if (
                                file_path.name.endswith(("_direct.epub", "_abs_search.epub"))
                                and (time.time() - st.st_mtime) < 86400
                            ):
                                continue
                            size = st.st_size
                            file_path.unlink()
                            deleted_count += 1
                            reclaimed_bytes += size
                            logger.debug(f"   🗑️ Deleted orphaned cache file: {file_path.name}")
                        except Exception as e:
                            logger.warning(f"   ⚠️ Failed to delete {file_path.name}: {e}", exc_info=True)

            # 3. Also prune audio_cache source_tracks for already-aligned books and orphaned book dirs
            if audio_exists:
                from src.services.audio_cache_ownership import (
                    TOMBSTONE_PREFIX,
                    book_cache_in_use,
                    cache_dir_spellings,
                    remove_owned,
                )
                # Refresh books/jobs right before audio_cache sweep to narrow TOCTOU window
                fresh_books = self.database_service.get_all_books()
                books_by_spelling = {}
                for b in fresh_books:
                    for spelling in cache_dir_spellings(b.abs_id):
                        books_by_spelling.setdefault(spelling, []).append(b)
                pending_job_spellings = set()
                jobs_loaded = True
                if hasattr(self.database_service, "get_all_jobs"):
                    try:
                        for job in self.database_service.get_all_jobs() or []:
                            if not getattr(job, "abs_id", None):
                                continue
                            progress = getattr(job, "progress", 0.0)
                            lease_id = getattr(job, "lease_id", None)
                            try:
                                is_incomplete = progress is None or float(progress) < 1.0
                            except (TypeError, ValueError):
                                is_incomplete = True
                            if lease_id or is_incomplete:
                                pending_job_spellings.update(cache_dir_spellings(job.abs_id))
                    except Exception as e:
                        jobs_loaded = False
                        logger.warning(f"   ⚠️ Skipping audio_cache cleanup: failed to load pending jobs ({e})", exc_info=True)
                if jobs_loaded:
                    for entry in audio_cache_dir.iterdir():
                        if not entry.is_dir() or entry.is_symlink():
                            continue
                        if entry.name.startswith(TOMBSTONE_PREFIX):
                            continue
                        matched_books = books_by_spelling.get(entry.name) or []
                        if len(matched_books) > 1:
                            # Ambiguous normalized spelling shared by multiple books — never delete
                            continue
                        book_obj = matched_books[0] if len(matched_books) == 1 else None
                        if book_obj is None:
                            if entry.name in pending_job_spellings or book_cache_in_use(entry.name):
                                continue
                            # Re-check DB right before deleting an unowned directory
                            if hasattr(self.database_service, "get_book"):
                                try:
                                    live_book = self.database_service.get_book(entry.name)
                                    if live_book is not None and isinstance(getattr(live_book, "abs_id", None), str):
                                        continue
                                except Exception:
                                    continue
                            try:
                                dir_bytes = self._dir_size_bytes(entry)
                                if remove_owned(entry, audio_cache_dir, direct_child=True, book_id=entry.name):
                                    deleted_count += 1
                                    reclaimed_bytes += dir_bytes
                                    logger.debug(f"   🗑️ Deleted orphaned audio_cache dir: {entry.name}")
                            except Exception as e:
                                logger.warning(f"   ⚠️ Failed to delete orphaned audio_cache dir {entry.name}: {e}", exc_info=True)
                        elif getattr(book_obj, "status", None) == "active":
                            if book_cache_in_use(book_obj.abs_id) or entry.name in pending_job_spellings:
                                continue
                            src_tracks = entry / "source_tracks"
                            if src_tracks.is_dir() and not src_tracks.is_symlink():
                                try:
                                    dir_bytes = self._dir_size_bytes(src_tracks)
                                    if remove_owned(src_tracks, audio_cache_dir, book_id=book_obj.abs_id):
                                        deleted_count += 1
                                        reclaimed_bytes += dir_bytes
                                        logger.debug(f"   🗑️ Pruned source_tracks for active book: {entry.name}")
                                except Exception as e:
                                    logger.warning(f"   ⚠️ Failed to prune source_tracks for {entry.name}: {e}", exc_info=True)

            if deleted_count > 0:
                mb = reclaimed_bytes / (1024 * 1024)
                logger.info(f"✨ Cache cleanup complete: Removed {deleted_count} item(s) ({mb:.2f} MB)")
            else:
                logger.info("✨ Cache is clean (no orphaned files found)")
                
        except Exception as e:
            logger.error(f"❌ Error during cache cleanup: {e}", exc_info=True)

    def get_abs_title(self, ab):
        media = ab.get('media', {})
        metadata = media.get('metadata', {})
        return metadata.get('title') or ab.get('name', 'Unknown')

    def get_duration(self, ab):
        """Extract duration from audiobook media data."""
        media = ab.get('media', {})
        return media.get('duration', 0)

    def _normalize_for_cross_format_comparison(self, book, config):
        """Normalize ebook locators to audiobook timeline with deterministic anchors."""
        primary_audio_client = self._get_primary_audio_client_name(book)
        has_primary_audio = bool(primary_audio_client and primary_audio_client in config)
        ebook_clients = [
            k for k in config.keys()
            if k != primary_audio_client
            and 'ebook' in self.sync_clients.get(k).get_supported_sync_types()
        ]

        companions = {name: config[name] for name in ('ABS', 'BookOrbitAudio', 'BookLoreAudio')
                      if name != primary_audio_client and name in config}
        if not companions and (not has_primary_audio or not ebook_clients):
            return None

        if not book.transcript_file:
            logger.debug(f"'{book.abs_id}' No transcript available for cross-format normalization")
            return None

        normalized = {}
        # The key is present with an explicit None for an unstarted audiobook, so the
        # `0` default never fires; leader selection subtracts these values downstream.
        if has_primary_audio:
            abs_ts = config[primary_audio_client].current.get('ts')
            normalized[primary_audio_client] = 0 if abs_ts is None else abs_ts
        for companion, companion_state in companions.items():
            if companion_state.current.get('_readalong_mirror'):
                continue
            companion_ts = companion_state.current.get('ts')
            if isinstance(companion_ts, (int, float)) and math.isfinite(companion_ts) and companion_ts >= 0:
                normalized[companion] = companion_ts
                companion_state.current.update(_normalized_ts=companion_ts,
                                               _normalization_source='shared_audio_clock',
                                               _normalization_confidence='high')

        for client_name in ebook_clients:
            if client_name not in self.sync_clients:
                continue

            client_epub = self._get_epub_for_client(book, client_name)
            if not client_epub:
                logger.debug(f"'{book.abs_id}' Missing epub filename for normalization client '{client_name}'")
                continue

            try:
                full_text, total_text_len = self._get_cached_ebook_text(client_epub)
                if total_text_len <= 0:
                    logger.debug(
                        f"'{book.abs_id}' Empty ebook text during normalization "
                        f"for '{client_name}' epub='{sanitize_log_data(client_epub)}'"
                    )
                    continue
            except Exception as e:
                # A missing EPUB stays missing every change event; warn once per book+client.
                get_persistent_condition_logger().warn(
                    logger, f"normalization-text:{book.abs_id}:{client_name}",
                    f"⚠️ '{book.abs_id}' Failed to load ebook text for normalization "
                    f"client '{client_name}' epub='{sanitize_log_data(client_epub)}': {e}",
                    exc_info=True
                )
                continue
            get_persistent_condition_logger().resolve(
                logger, f"normalization-text:{book.abs_id}:{client_name}",
                f"'{book.abs_id}' Ebook text for normalization client '{client_name}' loaded again")

            client_state = config[client_name]
            client_pct = client_state.current.get('pct', 0)
            client_xpath = client_state.current.get('xpath')
            client_cfi = client_state.current.get('cfi')
            client_href = client_state.current.get('href')
            client_frag = client_state.current.get('frag')
            client_chapter_progress = client_state.current.get("chapter_progress")
            normalization_source = "percent_fallback"

            try:
                char_offset = None
                if client_xpath:
                    char_offset = self.ebook_parser.resolve_xpath_to_index(client_epub, client_xpath)
                    if char_offset is not None:
                        normalization_source = "xpath"

                if char_offset is None and client_cfi:
                    char_offset = self.ebook_parser.resolve_cfi_to_index(client_epub, client_cfi)
                    if char_offset is not None:
                        normalization_source = "cfi"

                if char_offset is None and client_href and client_frag:
                    txt_at_loc = self.ebook_parser.resolve_locator_id(client_epub, client_href, client_frag)
                    if txt_at_loc:
                        idx = full_text.find(txt_at_loc[:120])
                        if idx >= 0:
                            char_offset = idx
                            normalization_source = "href_frag"
                    else:
                        logger.debug(
                            f"'{book.abs_id}' Could not resolve href+fragment for '{client_name}' "
                            f"(href='{sanitize_log_data(client_href)}', frag='{sanitize_log_data(client_frag)}')"
                        )

                if char_offset is None and client_href:
                    char_offset, href_source = self._resolve_href_to_char_offset(
                        client_epub, client_href, client_chapter_progress,
                        pct=client_pct, total_text_len=total_text_len,
                    )
                    if char_offset is not None:
                        normalization_source = href_source

                if char_offset is None:
                    char_offset = int(client_pct * total_text_len)

                char_offset = max(0, min(int(char_offset), total_text_len - 1))
                client_state.current["_normalization_source"] = normalization_source
                if normalization_source in ("xpath", "cfi", "href_frag", "href_progression"):
                    client_state.current["_locator_pct"] = char_offset / float(total_text_len)
                else:
                    client_state.current.pop("_locator_pct", None)

                prefix_anchor, suffix_anchor, window_txt = self._build_text_anchors(full_text, char_offset)
                if not window_txt:
                    continue

                # `char_offset` is in THIS CLIENT's EPUB. The alignment map may be
                # anchored to the book's other EPUB (a Storyteller artifact and the
                # original differ by their front matter), and looking an offset up
                # in the wrong space is silently wrong by the difference between
                # the two files. Translate first; `map_offset is char_offset`
                # whenever the book has one EPUB, which is nearly every book.
                map_offset = char_offset
                alignment_epub = self._get_alignment_epub_filename(book)
                if alignment_epub and alignment_epub != client_epub:
                    translated = self._translate_char_offset_between_epubs(
                        client_epub, alignment_epub, char_offset
                    )
                    if translated is None:
                        logger.debug(
                            f"'{book.abs_id}' Could not translate '{client_name}' offset {char_offset} from "
                            f"'{sanitize_log_data(client_epub)}' into the alignment map's "
                            f"'{sanitize_log_data(alignment_epub)}'; using it unchanged"
                        )
                    else:
                        if translated != char_offset:
                            logger.debug(
                                f"'{book.abs_id}' Translated '{client_name}' offset {char_offset} -> {translated} "
                                f"into the alignment map's EPUB '{sanitize_log_data(alignment_epub)}' "
                                f"(shift {translated - char_offset:+d})"
                            )
                        map_offset = translated

                ts_for_text = None
                if self.alignment_service:
                    ts_for_text = self.alignment_service.get_time_for_text(
                        book.abs_id,
                        window_txt,
                        char_offset_hint=map_offset,
                    )

                if ts_for_text is None:
                    logger.debug(f"'{book.abs_id}' Could not find timestamp for '{client_name}' text")
                    continue

                normalized[client_name] = ts_for_text
                client_state.current["_normalized_ts"] = ts_for_text
                high_conf_sources = {"xpath", "cfi", "href_frag", "href_progression"}
                client_state.current["_normalization_confidence"] = (
                    "high" if normalization_source in high_conf_sources else "low"
                )
                logger.debug(
                    f"'{book.abs_id}' ebook->time normalized client={client_name} source={normalization_source} "
                    f"offset={char_offset} prefix_len={len(prefix_anchor)} suffix_len={len(suffix_anchor)} "
                    f"window_len={len(window_txt)} confidence={client_state.current['_normalization_confidence']} "
                    f"ts={ts_for_text:.2f}s"
                )
            except Exception as e:
                logger.warning(f"⚠️ '{book.abs_id}' Cross-format normalization failed for '{client_name}': {e}", exc_info=True)

        return normalized if len(normalized) > 1 else None


    def _persist_corrected_duration(self, book, state) -> None:
        """Persist a duration a client reported as materially different from ours.

        ``Book.duration`` divides every audio seconds->percentage conversion, so a
        stale value silently skews positions rather than looking wrong. The client
        has already applied the correction in memory for this cycle; write it back
        so the next cycle (and the dashboard) start from the right number.
        """
        corrected = state.current.get('service_duration') if state and state.current else None
        if not corrected:
            return
        try:
            book.duration = float(corrected)
            self.database_service.update_book_if_exists(book)
        except Exception as e:
            logger.warning(
                "Could not persist corrected duration for '%s': %s",
                getattr(book, 'abs_id', '?'), e, exc_info=True,
            )

    def _fetch_states_parallel(self, book, prev_states_by_client, title_snip, bulk_states_per_client=None, clients_to_use=None,
                               executor=None, failed_reads=None):
        """Fetch states from specified clients (or all if not specified) in parallel.

        `executor` is the sync cycle's shared pool; without it, one is created for this call.
        """
        clients_to_use = clients_to_use or self.sync_clients
        config = {}
        bulk_states_per_client = bulk_states_per_client or {}

        if not clients_to_use:
            return config

        pool = nullcontext(executor) if executor is not None else ThreadPoolExecutor(max_workers=len(clients_to_use))
        with pool as executor:
            futures = {}
            submitted_at = {}
            for client_name, client in clients_to_use.items():
                prev_state = prev_states_by_client.get(client_name.lower())

                # Get bulk context from the unified dict
                bulk_ctx = bulk_states_per_client.get(client_name)

                future = executor.submit(
                    client.get_service_state, book, prev_state, title_snip, bulk_ctx
                )
                futures[future] = client_name
                submitted_at[future] = time.monotonic()

            for future in as_completed(futures):
                client_name = futures[future]
                elapsed = time.monotonic() - submitted_at[future]
                if elapsed > _STATE_FETCH_SLOW_SECONDS:
                    logger.warning(
                        "⚠️ '%s' state fetch was slow (%.1fs)",
                        client_name,
                        elapsed,
                    )
                try:
                    state = future.result()
                    prev_state = prev_states_by_client.get(client_name.lower())
                    if state is not None:
                        # Stamp the previously persisted service timestamp so the
                        # freshness guards can ask "does the service itself say the
                        # position changed since we last saved it?" — a same-clock
                        # comparison, immune to cross-service clock skew. Private
                        # key: excluded from locator_json persistence.
                        state.current['_service_prev_updated_at'] = getattr(
                            prev_state, 'service_updated_at', None
                        )
                        self._persist_corrected_duration(book, state)
                        config[client_name] = state
                    elif (
                        failed_reads is not None
                        and prev_state is not None
                        and prev_state.percentage is not None
                        and float(prev_state.percentage) > 0.0
                    ):
                        # Previously synced client returned None (e.g. HTTP 5xx/timeout) —
                        # distinguish from genuinely unstarted books (no prior progress).
                        failed_reads.add(client_name)
                except Exception as e:
                    if failed_reads is not None:
                        failed_reads.add(client_name)
                    logger.warning(f"⚠️ '{client_name}' state fetch failed: {e}", exc_info=True)

        return config





    def _download_epub_by_source_id(
        self, ebook_filename: str, cached_path: Path, mapped_book: Book | None = None
    ) -> Path | None:
        """
        Try to download an EPUB using the stored library mapping (ebook_source + ebook_source_id).

        This runs after local filesystem and cache checks, before falling back to
        filename-based search. It avoids the fragile metadata search when we already
        know the exact library book ID.
        """
        # 1. Skip Storyteller artifacts — they have their own materialization path
        #    and caching the library bytes under a Storyteller filename would be wrong.
        if is_storyteller_filename(ebook_filename):
            return None

        # 2. Look up the mapping row by ebook_filename (matches current or original).
        book = mapped_book
        if book is None:
            try:
                book = self.database_service.get_book_by_ebook_filename(ebook_filename)
            except Exception as e:
                logger.debug(
                    "Database lookup failed for '%s': %s",
                    sanitize_log_data(ebook_filename),
                    e,
                )
                return None

        if not book:
            return None

        ebook_source = getattr(book, "ebook_source", None)
        ebook_source_id = getattr(book, "ebook_source_id", None)
        if not ebook_source or not ebook_source_id:
            return None

        # 3. Map source to the appropriate client and download by ID.
        client = None
        normalized_source = normalize_ebook_source(ebook_source)
        if normalized_source == "BookOrbit":
            client = self.active_bookorbit_client
        elif normalized_source == "Booklore":
            client = self.active_booklore_client
        elif normalized_source == "Kavita":
            client = self.active_kavita_client
        else:
            return None

        if not client or not hasattr(client, "is_configured") or not client.is_configured():
            return None

        logger.info(
            "⚡ Downloading EPUB from %s by mapped id '%s': %s",
            ebook_source,
            ebook_source_id,
            sanitize_log_data(ebook_filename),
        )

        try:
            from src.utils.provider_ebook_files import mapped_ebook_selection
            selection = mapped_ebook_selection(book)
            if selection and normalized_source in {"BookOrbit", "Booklore"}:
                return cached_path if client.download_ebook_to_path(ebook_source_id, output_path=cached_path, **selection) else None
            if normalized_source == "BookOrbit":
                content = None
                if client.download_ebook_to_path(ebook_source_id, None, cached_path):
                    logger.info(f"✅ Downloaded EPUB to cache: '{cached_path}'")
                    return cached_path
            else:
                content = client.download_book(ebook_source_id)
        except Exception as e:
            logger.warning(
                "⚠️ %s by-id download failed for '%s': %s",
                ebook_source,
                sanitize_log_data(ebook_filename),
                e,
                exc_info=True,
            )
            return None

        if not content:
            logger.warning(
                "⚠️ %s by-id download returned empty content for '%s'",
                ebook_source,
                sanitize_log_data(ebook_filename),
            )
            return None

        try:
            self._write_bytes_atomic(cached_path, content)
        except Exception as e:
            logger.warning(
                "⚠️ Failed to write cached EPUB for '%s': %s",
                sanitize_log_data(ebook_filename),
                e,
                exc_info=True,
            )
            return None

        logger.info(f"✅ Downloaded EPUB to cache: '{cached_path}'")
        return cached_path

    @staticmethod
    def _write_bytes_atomic(target_path, content: bytes) -> None:
        """Write bytes to a sibling temporary file and atomically replace target_path."""
        target = os.fspath(target_path)
        target_dir = os.path.dirname(os.path.abspath(target))
        os.makedirs(target_dir, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(dir=target_dir, prefix=".tmp_epub_", suffix=".tmp")
        try:
            f = os.fdopen(fd, "wb")
            fd = None
            with f:
                f.write(content)
                f.flush()
            os.chmod(tmp_path, 0o644)
            os.replace(tmp_path, target)
        except BaseException:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise

    def _resolve_local_epub_uncached(self, ebook_filename):
        """
        Get local path to EPUB file, downloading from Grimmory if necessary.
        """
        # Resolve the original cache name once. Looking that name up as another
        # mapping could switch to a different book whose remote filename matches it.
        try:
            mapped_book = self.database_service.get_book_by_ebook_filename(ebook_filename)
        except Exception:
            mapped_book = None
        stable_local_filename = local_ebook_filename(mapped_book) if mapped_book else None
        if stable_local_filename:
            ebook_filename = stable_local_filename

        # 1. Try the parser's resolve_book_path first. It has a path-resolution
        #    cache (instant repeat lookups), managed-cache bypass for BookFusion/
        #    Storyteller files, and the same filesystem + cache-dir search.
        #    This avoids redundant glob/rglob scans that add 6-7s each.
        parser = getattr(self, 'ebook_parser', None)
        if parser is not None:
            try:
                parser_path = parser.resolve_book_path(ebook_filename)
                if parser_path is not None:
                    logger.info(f"🔍 Found EPUB via parser resolver: {parser_path}")
                    return parser_path
            except (FileNotFoundError, OSError):
                pass

        # 2. Fallback: try filesystem glob directly (preserved for edge cases
        #    where parser search_dirs may differ from books_dir).
        books_search_dir = self.books_dir or Path("/books")
        if is_plain_basename(ebook_filename):
            escaped_filename = glob.escape(ebook_filename)
            try:
                # Stops at the first match, so a folder vanishing later in the scan cannot lose it.
                filesystem_match = next(books_search_dir.glob(f"**/{escaped_filename}"), None)
            except OSError as e:
                # A folder renamed or removed mid-scan must not end this book's sync.
                logger.warning("Could not finish searching the books folder for '%s': %s",
                               sanitize_log_data(ebook_filename), e, exc_info=True)
                filesystem_match = None
        else:
            # The parser already looked a folder name up inside the roots; a glob would follow its "..".
            filesystem_match = None
        if filesystem_match:
            logger.info(f"🔍 Found EPUB on filesystem: {filesystem_match}")
            return filesystem_match
        
        # Check persistent EPUB cache
        self.epub_cache_dir.mkdir(parents=True, exist_ok=True)
        cached_path = safe_cache_path(self.epub_cache_dir, ebook_filename)
        if cached_path is None:
            logger.warning("Refusing unsafe EPUB cache filename '%s'", sanitize_log_data(ebook_filename))
            return None
        if cached_path.exists():
            logger.info(f"🔍 Found EPUB in cache: '{cached_path}'")
            return cached_path

        # 3. Try to download using the stored library mapping (ebook_source + ebook_source_id)
        #    before falling back to filename-based search.
        by_id_result = self._download_epub_by_source_id(
            ebook_filename, cached_path, mapped_book=mapped_book
        )
        if by_id_result is not None:
            return by_id_result
        from src.utils.provider_ebook_files import mapped_ebook_selection
        if (mapped_book and (is_grimmory_source(getattr(mapped_book, "ebook_source", None)) or mapped_ebook_selection(mapped_book))
                and getattr(mapped_book, "ebook_source_id", None)):
            return None
        # A Storyteller artifact name is never in a library; searching for one only logs errors.
        if is_storyteller_filename(ebook_filename):
            return None

        # Try to download from Grimmory API
        # Note: We use hasattr to prevent crashes if BookloreClient wasn't updated with these methods yet
        booklore_client = self.active_booklore_client
        if hasattr(booklore_client, 'is_configured') and booklore_client.is_configured():
            try:
                book = booklore_client.find_book_by_filename(ebook_filename)
                if book:
                    logger.info(f"⚡ Downloading EPUB from Grimmory: {sanitize_log_data(ebook_filename)}")
                    if hasattr(booklore_client, 'download_book'):
                        content = booklore_client.download_book(book['id'])
                        if content:
                            self._write_bytes_atomic(cached_path, content)
                            logger.info(f"✅ Downloaded EPUB to cache: '{cached_path}'")
                            return cached_path
                        else:
                            logger.error(f"❌ Failed to download EPUB content from Grimmory")
                else:
                    logger.error(f"❌ EPUB not found in Grimmory: {sanitize_log_data(ebook_filename)}")
            except Exception as e:
                logger.warning(f"⚠️ Grimmory EPUB download failed: {e}", exc_info=True)

        # Try to download from BookOrbit API (library-hosted; mirrors Grimmory).
        # Lets a BookOrbit-sourced book hydrate when the shared /books volume
        # isn't mounted. Resolve the book id by filename search.
        bookorbit_client = self.active_bookorbit_client
        if hasattr(bookorbit_client, 'is_configured') and bookorbit_client.is_configured():
            try:
                bo_book = bookorbit_client.find_book_by_filename(ebook_filename)
                mapped_bookorbit_id = (getattr(mapped_book, "ebook_source_id", None)
                                       if mapped_book and normalize_ebook_source(getattr(mapped_book, "ebook_source", None)) == "BookOrbit"
                                       else None)
                if bo_book and mapped_bookorbit_id is not None and str(bo_book.get('id')) == str(mapped_bookorbit_id):
                    # The by-id download of this same book just failed; a second try only repeats it.
                    logger.debug("BookOrbit filename match is the mapped id '%s' that already failed", mapped_bookorbit_id)
                elif bo_book:
                    logger.info(f"⚡ Downloading EPUB from BookOrbit: {sanitize_log_data(ebook_filename)}")
                    if bookorbit_client.download_ebook_to_path(bo_book.get('id'), None, cached_path):
                        logger.info(f"✅ Downloaded EPUB to cache: '{cached_path}'")
                        return cached_path
                    logger.error("❌ Failed to download EPUB content from BookOrbit")
                else:
                    logger.error(f"❌ EPUB not found in BookOrbit: {sanitize_log_data(ebook_filename)}")
            except Exception as e:
                logger.warning(f"⚠️ BookOrbit EPUB download failed: {e}", exc_info=True)

        # Explicit Kavita mappings normally use the by-id branch above. This
        # filename fallback keeps legacy mappings and shared mounted files
        # working when their source metadata was not persisted.
        kavita_client = self.active_kavita_client
        if hasattr(kavita_client, 'is_configured') and kavita_client.is_configured():
            try:
                kavita_book = kavita_client.find_book_by_filename(ebook_filename)
                if kavita_book:
                    logger.info("Downloading EPUB from Kavita: %s", sanitize_log_data(ebook_filename))
                    content = kavita_client.download_book(kavita_book.get('id'))
                    if content:
                        self._write_bytes_atomic(cached_path, content)
                        logger.info("Downloaded Kavita EPUB to cache: '%s'", cached_path)
                        return cached_path
            except Exception as e:
                logger.warning("Kavita EPUB download failed: %s", e, exc_info=True)

        return None

    def _get_local_epub(self, ebook_filename):
        """Resolve an EPUB or CBZ path once per sync cycle."""
        if not ebook_filename or not is_linkable_ebook_filename(ebook_filename):
            return None
        if not hasattr(self, "_sync_cycle_local_epub_cache"):
            self._sync_cycle_local_epub_cache = {}
        if ebook_filename in self._sync_cycle_local_epub_cache:
            return self._sync_cycle_local_epub_cache[ebook_filename]

        resolved = self._resolve_local_epub_uncached(ebook_filename)
        if isinstance(resolved, (str, os.PathLike)) and not is_linkable_ebook_filename(Path(resolved).name):
            logger.warning(
                "Resolved ebook has unsupported format; refusing EPUB parser input: '%s'",
                sanitize_log_data(resolved),
            )
            resolved = None
        self._sync_cycle_local_epub_cache[ebook_filename] = resolved
        return resolved

    def _get_storyteller_manifest_path(self, book: Book) -> Path | None:
        if not book:
            return None
        candidates = []
        transcript_file = getattr(book, "transcript_file", None)
        if transcript_file and transcript_file != "DB_MANAGED":
            candidates.append(Path(transcript_file))
        if self.data_dir:
            candidates.append(Path(self.data_dir) / "transcripts" / "storyteller" / book.abs_id / "manifest.json")
        for candidate in candidates:
            if candidate and candidate.exists():
                return candidate
        return None

    def _promote_alignment_backed_book(self, book: Book | None, alignment_snapshot=None) -> bool:
        """Repair books whose alignment is stored but whose metadata never finalized.

        The job-completion write below is scoped to `kind=JOB_KIND_ALIGNMENT`
        deliberately: this repair is about the alignment-build job, and other
        job kinds sharing the `jobs` table (read-along EPUB generation) must
        never be touched here -- an unrelated in-flight job being newer than
        the real alignment job used to make this method mark it "done"
        (progress=1.0, error cleared) even though its own worker never ran.

        `alignment_snapshot` is the sync cycle's (aligned book ids, latest
        alignment job per book), read once for all books.
        """
        if not book or not self.alignment_service:
            return False

        if alignment_snapshot is not None:
            aligned_ids, latest_jobs = alignment_snapshot
            if book.abs_id not in aligned_ids:
                return False
            latest_job = latest_jobs.get(book.abs_id)
        else:
            # Steady-state sync must not load every map and churn the parsed-map cache.
            if not self.database_service.has_alignment(book.abs_id):
                return False
            latest_job = self.database_service.get_latest_job(book.abs_id, kind=JOB_KIND_ALIGNMENT)

        # Recovery replaces a verified-bad source input while keeping the old
        # alignment until the new timed transcript has produced a usable map.
        if getattr(latest_job, "stage", None) in {
            "ebook_input_recovery", "ebook_input_recovery_manual",
        }:
            return False

        repair_job = latest_job and (
            (latest_job.progress or 0.0) < 1.0
            or latest_job.retry_count
            or latest_job.last_error
        )
        if (getattr(book, "transcript_file", None) != "DB_MANAGED"
                or getattr(book, "status", None) != "active" or repair_job):
            if alignment_snapshot is not None:
                # Something may need writing: decide it on the current rows.
                return self._promote_alignment_backed_book(book)
            # A row alone cannot prove that an unfinished job produced a usable map.
            try:
                if not self.alignment_service._get_alignment(book.abs_id):
                    return False
            except (ValueError, TypeError):
                logger.warning("Cannot repair '%s': stored alignment map is unreadable", book.abs_id, exc_info=True)
                return False

        changed = False
        if getattr(book, "transcript_file", None) != "DB_MANAGED":
            book.transcript_file = "DB_MANAGED"
            changed = True
        if getattr(book, "status", None) != "active":
            book.status = "active"
            changed = True

        if changed:
            self.database_service.save_book(book)

        if repair_job:
            self.database_service.update_latest_job(
                book.abs_id,
                kind=JOB_KIND_ALIGNMENT,
                progress=1.0,
                retry_count=0,
                last_error=None,
            )

        return True

    def _queue_pending_sync(self, abs_id: str | None, user_id=None) -> None:
        if not abs_id:
            return
        with self._pending_sync_lock:
            self._pending_sync_books.add((user_id, abs_id))

    def register_post_cycle_callback(self, fn) -> None:
        """Register a callable to be invoked after every sync cycle completes."""
        self._post_cycle_callbacks.append(fn)

    def _dispatch_pending_syncs(self) -> None:
        with self._pending_sync_lock:
            if self._replay_worker_running or not self._pending_sync_books:
                return
            self._replay_worker_running = True
            initial = sorted(
                self._pending_sync_books,
                key=lambda t: (t[1], t[0] is not None),
            )
            self._pending_sync_books.clear()

        def _replay_worker():
            try:
                pending = initial
                while True:
                    if len(pending) > 1:
                        logger.info(
                            "⚡ Replaying %d queued instant sync(s) deferred during the busy cycle",
                            len(pending),
                        )
                    for user_id, abs_id in pending:
                        logger.info("⚡ Replaying queued instant sync for '%s'", abs_id)
                        kwargs = {'target_abs_id': abs_id}
                        if user_id is not None:
                            kwargs['user_id'] = user_id
                        try:
                            self.sync_cycle(**kwargs)
                        except Exception as exc:
                            logger.error(
                                "❌ Queued instant sync failed for '%s': %s",
                                abs_id,
                                exc,
                                exc_info=True,
                            )
                    with self._pending_sync_lock:
                        pending = sorted(
                            self._pending_sync_books,
                            key=lambda t: (t[1], t[0] is not None),
                        )
                        self._pending_sync_books.clear()
                        if not pending:
                            self._replay_worker_running = False
                            return
            except Exception as worker_exc:
                logger.error("❌ Replay worker exited with error: %s", worker_exc, exc_info=True)
                with self._pending_sync_lock:
                    self._replay_worker_running = False

        threading.Thread(target=_replay_worker, daemon=True).start()

    def _resolve_storyteller_locator_from_abs_timestamp(self, book: Book, abs_timestamp: float):
        """
        Storyteller-only direct mapping:
        ABS timestamp -> storyteller chapter/UTF-16 offset -> EPUB locator.
        """
        if (
            not book
            or getattr(book, "transcript_source", None) != "storyteller"
            or abs_timestamp is None
        ):
            return None, None

        story_epub = self._get_storyteller_ebook_filename(book)
        if not story_epub:
            return None, None

        manifest_path = self._get_storyteller_manifest_path(book)
        if not manifest_path:
            return None, None

        try:
            storyteller_transcript = StorytellerTranscript(manifest_path)
            story_pos = storyteller_transcript.timestamp_to_story_position(float(abs_timestamp))
            if not story_pos:
                return None, None

            global_offset_py = int(story_pos["global_offset_py"])
            locator = self.ebook_parser.get_locator_from_char_offset(story_epub, global_offset_py)
            if not locator:
                return None, None

            context_txt = storyteller_transcript.get_text_at_character_offset(
                int(story_pos["offset_utf16"]), int(story_pos["chapter"])
            ) or ""
            logger.debug(
                f"'{book.abs_id}' Storyteller direct locator resolved via chapter={story_pos['chapter']} "
                f"offset_utf16={story_pos['offset_utf16']} epub='{sanitize_log_data(story_epub)}'"
            )
            return locator, context_txt
        except Exception as e:
            logger.warning(f"⚠️ '{book.abs_id}' Storyteller direct locator resolution failed: {e}", exc_info=True)
            return None, None

    def _resolve_alignment_locator_from_abs_timestamp(self, book: Book, abs_timestamp: float):
        """Preferred ABS direct mapping: timestamp -> char -> roundtrip-safe locator."""
        if (
            not book
            or abs_timestamp is None
            or not self.alignment_service
            or getattr(book, "transcript_file", None) != "DB_MANAGED"
        ):
            return None, None

        target_epub = self._get_non_story_ebook_filename(book) or self._get_storyteller_ebook_filename(book)
        if not target_epub:
            return None, None

        try:
            char_offset = self.alignment_service.get_char_for_time(book.abs_id, float(abs_timestamp))
            if char_offset is None:
                return None, None

            # `char_offset` comes out of the map, so it is in the map's EPUB. The
            # locator is built for the clients, so it must be in theirs. These are
            # the same file for nearly every book; when a Storyteller artifact and
            # the original disagree, building the locator from the raw map offset
            # lands it off by the difference between the two files.
            alignment_epub = self._get_alignment_epub_filename(book)
            target_offset = char_offset
            if alignment_epub and alignment_epub != target_epub:
                translated = self._translate_char_offset_between_epubs(
                    alignment_epub, target_epub, int(char_offset)
                )
                if translated is None:
                    logger.debug(
                        f"'{book.abs_id}' Could not translate map offset {char_offset} from "
                        f"'{sanitize_log_data(alignment_epub)}' into locator target "
                        f"'{sanitize_log_data(target_epub)}'; using it unchanged"
                    )
                else:
                    if translated != char_offset:
                        logger.debug(
                            f"'{book.abs_id}' Translated map offset {char_offset} -> {translated} into locator "
                            f"target '{sanitize_log_data(target_epub)}' (shift {translated - int(char_offset):+d})"
                        )
                    target_offset = translated

            locator = self.ebook_parser.get_locator_from_char_offset(target_epub, int(target_offset))
            if not locator:
                return None, None
            locator = self._validate_and_stabilize_locator(book, int(target_offset), locator, ebook_filename=target_epub)

            full_text, _ = self._get_cached_ebook_text(target_epub)
            context_txt = ""
            if full_text:
                # The text is already parsed and cached here, so its length is free.
                # Maps stored before the ebook-length column exists otherwise stay
                # broken until someone re-aligns the book. Strictly best-effort: it
                # sits inside the same try as locator resolution, so anything raised
                # here would silently return "no locator" and break the actual job of
                # this method.
                backfill = getattr(
                    self.alignment_service, "record_total_chars_if_missing", None
                )
                # Only ever record a length measured on the map's OWN EPUB. When a
                # book carries two files that disagree, stamping the map with the
                # target EPUB's length takes a number from a text the map was not
                # fitted to: it misreports every percentage derived from the map and
                # destroys the one fingerprint that says which file it speaks.
                # `_get_alignment_epub_filename` returns the sole candidate when a
                # book has only one EPUB, so this is an equality, not a special case.
                if backfill is not None and alignment_epub == target_epub:
                    try:
                        backfill(book.abs_id, len(full_text))
                    except Exception as e:
                        logger.warning(
                            f"⚠️ '{book.abs_id}' alignment-length backfill failed: {e}",
                            exc_info=True,
                        )
                start = max(0, int(char_offset) - 400)
                end = min(len(full_text), int(char_offset) + 400)
                context_txt = full_text[start:end]

            logger.debug(
                f"'{book.abs_id}' time->ebook mapping ts={float(abs_timestamp):.2f}s offset0={int(char_offset)} "
                f"locator_xpath={'yes' if locator.xpath else 'no'} locator_cfi={'yes' if locator.cfi else 'no'} "
                f"epub='{sanitize_log_data(target_epub)}'"
            )
            return locator, context_txt
        except Exception as e:
            logger.warning(f"⚠️ '{book.abs_id}' Alignment direct locator resolution failed: {e}", exc_info=True)
            return None, None

    # Suggestion Logic
    def queue_suggestion(self, abs_id: str, user_id=None) -> None:
        """Schedule ebook-discovery for an unmapped ABS book seen via Socket.IO.

        No-ops if suggestions are disabled, the book is already mapped, a
        suggestion already exists, or the book is >70% complete.
        Uses an in-flight set to prevent duplicate discovery threads.
        """
        bundle_token = None
        library_token = None
        user_token = None
        credentials_token = None
        if user_id is not None and self.user_client_registry is not None:
            try:
                bundle = self.user_client_registry.get_clients(user_id)
                bundle_token = _client_bundle_override.set(bundle)
                library_token = _library_service_override.set(getattr(bundle, "library_service", None))
                user_token = set_current_user_id(user_id)
                credentials_token = set_current_user_credentials(getattr(bundle, "credentials", None))
            except Exception as exc:
                logger.warning("Suggestion discovery could not scope clients for user %s: %s", user_id, exc, exc_info=True)
                return

        try:
            auto_link = str(user_setting("AUDIO_AUTOLINK_ENABLED", "false")).strip().lower() in ("true", "1", "yes", "on")
            if not auto_link and not env_truthy("SUGGESTIONS_ENABLED", "true"):
                return
            in_flight_key = (user_id, abs_id) if auto_link else abs_id
            with self._suggestion_lock:
                if in_flight_key in self._suggestion_in_flight:
                    return
                if self.database_service.suggestion_exists(abs_id, user_id=user_id):
                    return
                all_books = self.database_service.get_all_books()
                if any(b.abs_id == abs_id for b in all_books):
                    if not auto_link or self.database_service.is_user_linked(user_id, abs_id):
                        return
                self._suggestion_in_flight.add(in_flight_key)

            try:
                # Skip books that are mostly finished
                abs_client = self.active_abs_client
                progress_data = None
                if abs_client:
                    progress_data = abs_client.get_progress(abs_id)
                    if progress_data:
                        pct = progress_data.get('progress', 0)
                        if pct > 0.70 or progress_data.get('isFinished'):
                            logger.debug(f"Skipping suggestion for {abs_id}: progress {pct:.1%} > 70% or finished")
                            return

                logger.info(
                    f"ABS Socket.IO: Queuing suggestion discovery for unknown book '{abs_id[:12]}...'"
                )
                if auto_link:
                    if not progress_data or not self.database_service.audio_autolink_allowed(
                        user_id, "ABS", abs_id, progress_data.get("progress", 0),
                    ):
                        return
                    if self._abs_autolink_throttled(abs_id, user_id):
                        return
                self._create_suggestion(abs_id, progress_data if auto_link else None, user_id=user_id)
            finally:
                with self._suggestion_lock:
                    self._suggestion_in_flight.discard(in_flight_key)
        finally:
            if credentials_token is not None:
                reset_current_user_credentials(credentials_token)
            if user_token is not None:
                reset_current_user_id(user_token)
            if library_token is not None:
                _library_service_override.reset(library_token)
            if bundle_token is not None:
                _client_bundle_override.reset(bundle_token)

    @staticmethod
    def _abs_autolink_throttle_key(abs_id: str) -> str:
        """Throttle-table key for ABS auto-link; cannot collide with ShelfWatchService's bare or source-prefixed keys."""
        return f"audio-autolink:abs:{abs_id}"

    def _abs_autolink_throttled(self, abs_id: str, user_id) -> bool:
        """True when a recent auto-link attempt for this item ended for a reason that will not change soon."""
        scan = self.database_service.get_shelf_watch_scan(self._abs_autolink_throttle_key(abs_id), user_id=user_id)
        last = getattr(scan, "last_scan_at", None)
        return bool(last) and (utcnow() - last) < AUDIO_AUTOLINK_ABS_THROTTLE

    def _abs_autolink_throttle(self, abs_id: str, title, user_id, status: str) -> None:
        """Remember that auto-link gave up on this item so the next cycles skip it."""
        self.database_service.upsert_shelf_watch_scan(
            self._abs_autolink_throttle_key(abs_id), title or abs_id, top_score=None, status=status, user_id=user_id,
        )

    def check_for_suggestions(self, abs_progress_map, active_books):
        """Check for unmapped books with progress and create suggestions."""
        suggestions_enabled_val = os.environ.get("SUGGESTIONS_ENABLED", "true")
        logger.debug(f"SUGGESTIONS_ENABLED env var is: '{suggestions_enabled_val}'")
        
        auto_link = str(user_setting("AUDIO_AUTOLINK_ENABLED", "false")).strip().lower() in ("true", "1", "yes", "on")
        if not auto_link and not env_truthy("SUGGESTIONS_ENABLED", "true"):
            return

        try:
            owner_id = get_current_user_id()
            # optimization: get all mapped IDs to avoid suggesting existing books (even if inactive)
            all_books = self.database_service.get_all_books()
            mapped_ids = {b.abs_id for b in all_books}

            # Dismiss existing pending suggestions for books now >70% complete
            existing_suggestions = self.database_service.get_all_pending_suggestions(user_id=owner_id)
            for suggestion in existing_suggestions:
                if getattr(suggestion, 'origin', None) in ('shelf_watch', 'reading_watch'):
                    continue
                item_data = abs_progress_map.get(suggestion.source_id)
                if not item_data:
                    continue
                # ABS may report `duration`/`currentTime` as an explicit JSON null
                # (e.g. finished books). `dict.get(key, 0)` only applies the default
                # when the key is absent, so coerce falsy values to 0 to avoid a
                # `NoneType > int` TypeError that would abort the whole scan.
                duration = item_data.get('duration') or 0
                current_time = item_data.get('currentTime') or 0
                is_finished = bool(item_data.get('isFinished'))
                pct = (current_time / duration) if duration > 0 else 0
                if is_finished or pct > 0.70:
                    logger.info(f"🧹 Dismissing suggestion for '{suggestion.title}': progress {pct:.1%} (finished={is_finished})")
                    self.database_service.dismiss_suggestion(suggestion.source_id, user_id=owner_id)

            logger.debug(f"Checking for suggestions: {len(abs_progress_map)} books with progress, {len(mapped_ids)} already mapped")

            for abs_id, item_data in abs_progress_map.items():
                if auto_link:
                    if abs_id in mapped_ids and self.database_service.is_user_linked(owner_id, abs_id):
                        continue
                    if item_data.get("isFinished"):
                        continue
                    duration = item_data.get("duration") or 0
                    current_time = item_data.get("currentTime") or 0
                    pct = item_data.get("progress")
                    if pct is None:
                        pct = current_time / duration if duration > 0 else 0
                    if (self.database_service.audio_autolink_allowed(owner_id, "ABS", abs_id, pct)
                            and not self._abs_autolink_throttled(abs_id, owner_id)):
                        self._create_suggestion(abs_id, item_data, user_id=owner_id)
                    continue
                if abs_id in mapped_ids:
                    logger.debug(f"Skipping {abs_id}: already mapped")
                    continue

                # Coerce null duration/currentTime (see dismissal loop above).
                duration = item_data.get('duration') or 0
                current_time = item_data.get('currentTime') or 0

                if duration > 0:
                    pct = current_time / duration
                    if pct > 0.01:
                        # Check if a suggestion already exists (pending, dismissed, or ignored)
                        if self.database_service.suggestion_exists(abs_id, user_id=owner_id):
                            logger.debug(f"Skipping {abs_id}: suggestion already exists/dismissed")
                            continue

                        # Check if book is already mostly finished (>70%)
                        # If a user has listened to >70% elsewhere, they probably don't need a suggestion
                        if pct > 0.70:
                             logger.debug(f"Skipping {abs_id}: progress {pct:.1%} > 70% threshold")
                             continue

                        logger.debug(f"Creating suggestion for {abs_id} (progress: {pct:.1%})")
                        self._create_suggestion(abs_id, item_data, user_id=owner_id)
                    else:
                        logger.debug(f"Skipping {abs_id}: progress {pct:.1%} below 1% threshold")
                else:
                    logger.debug(f"Skipping {abs_id}: no duration")
        except Exception as e:
            logger.error(f"❌ Error checking suggestions: {e}", exc_info=True)

    @staticmethod
    def _screen_suggestion_matches(title: str, author: str, matches: list) -> list:
        """Score search hits with the shelf-watch title/author rules.

        A hit by a different credited author under a different title, or with another
        volume number, is dropped; only a near-certain hit stays "high". The ebook
        attached to the audiobook's own item is kept as found.
        """
        from src.services.suggestions_service import SuggestionsService

        kept = []
        for match in matches:
            if match.get('source') == 'abs_direct' or not title:
                kept.append(match)
                continue
            ebook_title, ebook_author = match.get('title'), match.get('author')
            if isinstance(ebook_author, list):
                ebook_author = ', '.join(str(name) for name in ebook_author if name)
            if not ebook_title:
                ebook_title, ebook_author = SuggestionsService._split_title_author_stem(
                    Path(match.get('filename') or '').stem)
            score = SuggestionsService._ebook_audio_pair_score(
                ebook_title or '', SuggestionsService._author_names(ebook_author or ''), title, author or '')
            if score is None:
                continue
            match['confidence'] = 'high' if score >= 95 else 'medium'
            kept.append(match)
        if len(kept) < len(matches):
            logger.debug(f"Suggestion for '{title}': dropped {len(matches) - len(kept)} hit(s) by another author or volume")
        return kept

    def _reader_sync_clients(self, user_id: Optional[int]) -> dict:
        """The reader's own sync clients (the global ones without multi-user); {} when they can't be resolved."""
        if user_id is None or self.user_client_registry is None:
            return dict(self.sync_clients or {})
        try:
            return dict(self.user_client_registry.get_clients(user_id).sync_clients or {})
        except Exception as exc:
            logger.warning("Audio auto-link: could not load trackers for user %s: %s", user_id, exc, exc_info=True)
            return {}

    def _create_suggestion(self, abs_id, progress_data, user_id=None):
        """Create a new suggestion for an unmapped book."""
        logger.info(f"🔍 Found potential new book for suggestion: '{abs_id}'")
        
        try:
            abs_client = self.active_abs_client
            booklore_client = self.active_booklore_client
            library_service = self.active_library_service

            # 1. Get Details from ABS
            if not abs_client:
                logger.debug(f"Suggestion failed: ABS client unavailable for {abs_id}")
                return

            item = abs_client.get_item_details(abs_id)
            if not item:
                logger.debug(f"Suggestion failed: Could not get details for {abs_id}")
                return

            media = item.get('media', {})
            metadata = media.get('metadata', {})
            auto_link = str(user_setting("AUDIO_AUTOLINK_ENABLED", "false")).strip().lower() in ("true", "1", "yes", "on")
            if auto_link:
                from src.services.book_mapping_service import BookMappingService

                progress_data = progress_data or {}
                duration = progress_data.get("duration") or 0
                pct = progress_data.get("progress")
                if pct is None:
                    pct = (progress_data.get("currentTime") or 0) / duration if duration > 0 else 0
                if progress_data.get("isFinished") or not self.database_service.audio_autolink_allowed(
                    user_id, "ABS", abs_id, pct,
                ):
                    return
                library_id = user_setting("ABS_LIBRARY_ID", "")
                if library_id and str(item.get("libraryId") or "") != str(library_id):
                    self._abs_autolink_throttle(abs_id, metadata.get("title"), user_id, "outside_library")
                    return
                if not (media.get("duration") or media.get("audioFiles")):
                    self._abs_autolink_throttle(abs_id, metadata.get("title"), user_id, "no_audio")
                    return
                if BookMappingService.auto_link_audio(
                    self.database_service, user_id=user_id, audio_source="ABS",
                    audio_source_id=abs_id, title=metadata.get("title") or abs_id, create=False,
                    sync_clients=self._reader_sync_clients(user_id),
                ) is not None:
                    return
            title = metadata.get('title')
            author = metadata.get('authorName')
            # Use local proxy for cover image to ensure accessibility
            cover = f"/api/cover-proxy/{abs_id}"
            
            # Clean title for better matching (remove text in parens/brackets)
            search_title = title
            if title:
                # Remove (Unabridged), [Dramatized Adaptation], etc.
                search_title = re.sub(r'\s*[\(\[].*?[\)\]]', '', title).strip()
                if search_title != title:
                     logger.debug(f"cleaned title for search: '{title}' -> '{search_title}'")

            logger.debug(f"Checking suggestions for '{title}' (Search: '{search_title}', Author: {author})")
            
            matches = []
            search_failed = False
            
            found_filenames = set()
            
            # 2a. Search Grimmory
            if booklore_client and booklore_client.is_configured():
                try:
                    bl_results = booklore_client.search_books(search_title)
                    logger.debug(f"Grimmory returned {len(bl_results)} results for '{search_title}'")
                    for b in bl_results:
                         # Filter for linkable ebooks (EPUB + comics)
                         fname = b.get('fileName', '')
                         if is_linkable_ebook_filename(fname):
                             found_filenames.add(fname)
                             matches.append({
                                 "source": "booklore",
                                 "title": b.get('title'),
                                 "author": b.get('authors'),
                                 "filename": fname, # Important for auto-linking
                                 "id": str(b.get('id')),
                                 "confidence": "high" if search_title.lower() in b.get('title', '').lower() else "medium"
                             })
                except Exception as e:
                    search_failed = True
                    logger.warning(f"⚠️ Grimmory search failed during suggestion: {e}", exc_info=True)

            # 2b. Search Local Filesystem
            if self.books_dir and self.books_dir.exists():
                try:
                    clean_title = search_title.lower()
                    fs_matches = 0
                    for epub in self.books_dir.rglob('*'):
                        if epub.suffix.lower() not in LINKABLE_EBOOK_EXTENSIONS or not epub.is_file():
                            continue
                        if epub.name in found_filenames or is_generated_readalong_epub(epub.name):
                            continue
                        if is_in_hidden_folder(epub, self.books_dir):
                            continue
                        if clean_title in epub.name.lower():
                            fs_matches += 1
                            matches.append({
                                "source": "filesystem",
                                "filename": epub.name,
                                "path": str(epub),
                                "confidence": "high"
                            })
                    logger.debug(f"Filesystem found {fs_matches} matches")
                except Exception as e:
                    search_failed = True
                    logger.warning(f"⚠️ Filesystem search failed during suggestion: {e}", exc_info=True)
            
            # 2c. ABS Direct Match (check if audiobook item has ebook files)
            if abs_client:
                try:
                    ebook_files = abs_client.get_ebook_files(abs_id)
                    if ebook_files:
                        logger.debug(f"ABS Direct: Found {len(ebook_files)} ebook file(s) in audiobook item")
                        for ef in ebook_files:
                            matches.append({
                                "source": "abs_direct",
                                "title": title,
                                "author": author,
                                "filename": f"{abs_id}_direct.{ef['ext']}",
                                "stream_url": ef['stream_url'],
                                "ext": ef['ext'],
                                "confidence": "high"
                            })
                except Exception as e:
                    search_failed = True
                    logger.warning(f"⚠️ ABS Direct search failed during suggestion: {e}", exc_info=True)
            
            # 2d. CWA Search (Calibre-Web Automated via OPDS)
            if library_service and library_service.cwa_client and library_service.cwa_client.is_configured():
                try:
                    query = f"{search_title}"
                    if author:
                        query += f" {author}"
                    cwa_results = library_service.cwa_client.search_ebooks(query)
                    if cwa_results:
                        logger.debug(f"CWA: Found {len(cwa_results)} result(s) for '{search_title}'")
                        for cr in cwa_results:
                            matches.append({
                                "source": "cwa",
                                "title": cr.get('title'),
                                "author": cr.get('author'),
                                "filename": f"{abs_id}_cwa.{cr.get('ext', 'epub')}",
                                "download_url": cr.get('download_url'),
                                "ext": cr.get('ext', 'epub'),
                                "confidence": "high" if search_title.lower() in cr.get('title', '').lower() else "medium"
                            })
                except Exception as e:
                    search_failed = True
                    logger.warning(f"⚠️ CWA search failed during suggestion: {e}", exc_info=True)

            # 2e. ABS Search (search other libraries for matching ebook)
            if abs_client:
                try:
                    abs_results = abs_client.search_ebooks(search_title)
                    if abs_results:
                        logger.debug(f"ABS Search: Found {len(abs_results)} result(s) for '{search_title}'")
                        for ar in abs_results:
                            # Check if this result has ebook files
                            result_ebooks = abs_client.get_ebook_files(ar['id'])
                            if result_ebooks:
                                ef = result_ebooks[0]
                                matches.append({
                                    "source": "abs_search",
                                    "title": ar.get('title'),
                                    "author": ar.get('author'),
                                    "filename": f"{abs_id}_abs_search.{ef['ext']}",
                                    "stream_url": ef['stream_url'],
                                    "ext": ef['ext'],
                                    "confidence": "medium"
                                })
                except Exception as e:
                    search_failed = True
                    logger.warning(f"⚠️ ABS Search failed during suggestion: {e}", exc_info=True)
            
            matches = self._screen_suggestion_matches(title, author, matches)

            # 3. Save to DB
            if not matches:
                logger.debug(f"No matches found for '{title}', skipping suggestion creation")
                if auto_link and not search_failed and self.database_service.audio_autolink_allowed(
                    user_id, "ABS", abs_id, pct,
                ):
                    BookMappingService.auto_link_audio(
                        self.database_service, user_id=user_id, audio_source="ABS",
                        audio_source_id=abs_id, title=title or abs_id,
                        audio_duration=media.get("duration") or duration or None,
                        sync_clients=self._reader_sync_clients(user_id),
                    )
                return

            if auto_link and not env_truthy("SUGGESTIONS_ENABLED", "true"):
                self._abs_autolink_throttle(abs_id, title, user_id, "suggestions_off")
                return

            suggestion = PendingSuggestion(
                source_id=abs_id,
                title=title,
                author=author,
                cover_url=cover,
                matches_json=json.dumps(matches)
            )
            self.database_service.save_pending_suggestion(suggestion, user_id=user_id)
            match_count = len(matches)
            logger.info(f"✅ Created suggestion for '{title}' with {match_count} matches")

        except Exception as e:
            logger.error(f"❌ Failed to create suggestion for '{abs_id}': {e}", exc_info=True)
            logger.debug(traceback.format_exc())

    def _ebook_input_recovery_candidates(self) -> list[dict]:
        """Load the narrow, cheap DB candidate set used by recovery and sync gating."""
        getter = getattr(self.database_service, "get_ebook_input_recovery_candidates", None)
        if not callable(getter):
            return []
        candidates = getter()
        return candidates if isinstance(candidates, list) else []

    def _is_ebook_input_recovery_stage(self, abs_id: str) -> bool:
        getter = getattr(self.database_service, "get_latest_job", None)
        if not callable(getter):
            return False
        job = getter(abs_id, kind=JOB_KIND_ALIGNMENT)
        return getattr(job, "stage", None) in {
            "ebook_input_recovery", "ebook_input_recovery_manual",
        }

    def _cached_recovery_evidence(self, candidate: dict) -> tuple[Path, str, str | None] | None:
        """Return the retained EPUB, its hash, and a proven bad PDF hash."""
        book = candidate.get("book") if isinstance(candidate, dict) else None
        if not book or not self.ebook_parser or not self.alignment_service:
            return None
        if (
            str(getattr(book, "ebook_source", "") or "").lower() != "cwa"
            or not str(getattr(book, "ebook_source_id", "") or "").strip().isdigit()
            or getattr(book, "sync_mode", "audiobook") != "audiobook"
        ):
            return None

        current_name = str(getattr(book, "ebook_filename", "") or "")
        total_chars = candidate.get("alignment_total_chars")
        pdf_candidate = current_name.lower().endswith(".pdf")
        zero_map_candidate = total_chars == 0
        if not pdf_candidate and not zero_map_candidate:
            return None

        original_name = str(getattr(book, "original_ebook_filename", "") or "").strip()
        if not original_name or Path(original_name).name != original_name:
            return None
        original_path = safe_cache_path(self.epub_cache_dir, original_name)
        if (
            not original_path or not original_path.is_file()
            or original_path.suffix.lower() != ".epub"
            or not LibraryService._is_epub_file(str(original_path))
        ):
            return None
        try:
            ebook_text, _chapters = self.ebook_parser.extract_text_and_map(original_path)
        except Exception:
            return None
        if not ebook_text or not ebook_text.strip():
            return None

        duration = getattr(book, "audio_duration", None) or getattr(book, "duration", None)
        cached_transcript = getattr(self.transcriber, "get_cached_word_timed_transcript", None)
        if not callable(cached_transcript):
            return None
        transcript = cached_transcript(book.abs_id, duration)
        if not transcript:
            return None
        transcript_text = " ".join(
            str(segment.get("text") or " ".join(
                str(word.get("word") or "") for word in segment.get("words", [])
            ))
            for segment in transcript if isinstance(segment, dict)
        )
        from src.services import map_quality
        diagnostics = {}
        overlap = map_quality.cjk_aware_text_overlap(
            transcript_text, ebook_text, diagnostics=diagnostics,
        )
        if diagnostics.get("sampled", 0) <= 0 or overlap < 0.25:
            return None

        try:
            original_hash = self.ebook_parser.get_kosync_id(original_path)
        except Exception:
            return None
        if not original_hash:
            return None

        bad_hash = None
        if pdf_candidate:
            pdf_path = safe_cache_path(self.epub_cache_dir, f"{book.abs_id}_direct.pdf")
            if not pdf_path or not pdf_path.is_file():
                return None
            try:
                with pdf_path.open("rb") as source:
                    if source.read(5) != b"%PDF-":
                        return None
                pdf_hash = self.ebook_parser.get_kosync_id(pdf_path)
            except Exception:
                return None
            if not pdf_hash or getattr(book, "kosync_doc_id", None) != pdf_hash:
                return None
            bad_hash = pdf_hash

        if zero_map_candidate and not pdf_candidate:
            current_hash = getattr(book, "kosync_doc_id", None)
            if current_hash not in (None, "", original_hash):
                return None
            try:
                alignment, map_updated, _current_total_chars = (
                    self.database_service.get_ebook_input_recovery_alignment(book.abs_id)
                )
                if map_updated != candidate.get("alignment_last_updated"):
                    return None
                if not isinstance(alignment, list) or not alignment:
                    return None
                anchors = []
                for point in alignment:
                    if not isinstance(point, dict):
                        return None
                    value = point.get("global_char", point.get("char"))
                    if (
                        isinstance(value, bool) or not isinstance(value, (int, float))
                        or not math.isfinite(value) or value < 0
                    ):
                        return None
                    anchors.append(value)
                if not anchors or any(value != 0 for value in anchors):
                    return None
            except (ValueError, TypeError, KeyError):
                return None

        return original_path, original_hash, bad_hash

    def _recover_ebook_input_candidates(self) -> None:
        """Queue only proof-backed CWA EPUB input repairs; ambiguous rows stay flagged."""
        flag_manual = getattr(self.database_service, "flag_ebook_input_recovery_manual", None)
        repair = getattr(self.database_service, "repair_ebook_input_recovery", None)
        if not callable(flag_manual) or not callable(repair):
            return
        for candidate in self._ebook_input_recovery_candidates():
            if not isinstance(candidate, dict):
                continue
            book = candidate.get("book")
            if not book or self._is_ebook_input_recovery_stage(book.abs_id):
                continue
            proof = self._cached_recovery_evidence(candidate)
            if proof is None:
                explicit_pdf = str(getattr(book, "ebook_filename", "") or "").lower().endswith(".pdf")
                zero_map = candidate.get("alignment_total_chars") == 0
                if explicit_pdf or zero_map:
                    flag_manual(
                        book.abs_id, book, candidate.get("job"),
                        candidate.get("alignment_last_updated"),
                        "Recovery proof incomplete: retained EPUB, timed transcript, content match, and bad-input identity must all be verified.",
                    )
                continue
            original_path, original_hash, bad_hash = proof
            try:
                repair(
                    book.abs_id, book, candidate.get("job"),
                    candidate.get("alignment_last_updated"),
                    original_path.name, original_hash, bad_kosync_doc_id=bad_hash,
                )
            except Exception:
                logger.warning("Could not queue ebook input recovery for %s", book.abs_id, exc_info=True)

    def check_pending_jobs(self):
        """
        Check for pending jobs and run them in a BACKGROUND thread
        so we don't block the sync cycle.
        """
        max_retries = int(os.getenv("JOB_MAX_RETRIES", 5))
        retry_delay_mins = int(os.getenv("JOB_RETRY_DELAY_MINS", 15))

        # Remote alignment workers' expired leases go back to the queue every
        # tick, even while the local thread is busy (no-op without workers).
        self._expire_alignment_leases(max_retries)

        # 1. If a job is already running, let it finish.
        if self._job_thread and self._job_thread.is_alive():
            return

        self._recover_ebook_input_candidates()

        # Get books with pending status
        pending_books = self.database_service.get_pending_alignment_queue()
        had_pending = bool(pending_books)

        # Audio-only mappings have no EPUB/transcript work to prepare. They are
        # normally saved active, but this also repairs legacy/pending rows without
        # sending them through the text-processing worker. Drain ALL of them in
        # this invocation instead of activating one at a time.
        remaining_pending = []
        for book in pending_books:
            if getattr(book, "sync_mode", "audiobook") == "audiobook_only":
                book.status = "active"
                self.database_service.save_book(book)
                self.database_service.save_job(
                    Job(
                        abs_id=book.abs_id,
                        last_attempt=time.time(),
                        retry_count=0,
                        last_error=None,
                        progress=1.0,
                    )
                )
                logger.info(
                    "✅ Activated audio-only mapping without text processing: %s",
                    sanitize_log_data(book.abs_title),
                )
            else:
                remaining_pending.append(book)
        pending_books = remaining_pending

        # Ebook-only pending books have no transcription work either; drain all
        # of them in a single background batch instead of one-per-tick.
        ebook_only_books = [
            book for book in pending_books
            if getattr(book, "sync_mode", "audiobook") == "ebook_only"
        ]
        full_pipeline_books = [book for book in pending_books if book not in ebook_only_books]

        if ebook_only_books:
            abs_ids = [book.abs_id for book in ebook_only_books]
            logger.info(f"⚡ Draining {len(abs_ids)} ebook-only pending book(s) in one background batch")
            self._job_thread = threading.Thread(
                target=self._run_ebook_only_batch,
                args=(abs_ids,),
                daemon=True
            )
            self._job_thread.start()
            return

        # 2. Find ONE pending book/job to start using database service
        target_book = None
        retry_job = None
        eligible_books = list(full_pipeline_books)
        leave_to_workers = self._leave_to_workers_filter()
        for book in full_pipeline_books:
            if not target_book and not (leave_to_workers and leave_to_workers(book, None)):
                target_book = book

        # Get books that failed but are eligible for retry. Only consulted when
        # there were no pending books at all this tick (matches today's gate:
        # any pending book, even one drained above as audio/ebook-only, means
        # the retry queue is not consulted this cycle).
        if not target_book and not had_pending:
            failed_books = self.database_service.get_books_by_status('failed_retry_later')
            for book in failed_books:
                # This loop drives alignment-worker retry eligibility.
                job = self.database_service.get_latest_job(book.abs_id, kind=JOB_KIND_ALIGNMENT)
                if job:
                    if getattr(job, "stage", None) == "ebook_input_recovery_manual":
                        continue
                    retry_count = job.retry_count or 0
                    last_attempt = job.last_attempt or 0

                    # Skip if max retries exceeded
                    if retry_count >= max_retries:
                        continue

                    if leave_to_workers and leave_to_workers(book, job):
                        continue

                    # Check if enough time has passed since last attempt
                    if time.time() - last_attempt > retry_delay_mins * 60:
                        eligible_books.append(book)
                        if not target_book:
                            target_book = book
                            retry_job = job

        if not target_book:
            return

        # Audio-only mappings have no EPUB/transcript work to prepare. They are
        # normally saved active, but this also repairs legacy/pending rows without
        # sending them through the text-processing worker. (Only reachable here
        # for a retry-selected book from failed_retry_later.)
        if getattr(target_book, "sync_mode", "audiobook") == "audiobook_only":
            target_book.status = "active"
            self.database_service.save_book(target_book)
            self.database_service.save_job(
                Job(
                    abs_id=target_book.abs_id,
                    last_attempt=time.time(),
                    retry_count=0,
                    last_error=None,
                    progress=1.0,
                )
            )
            logger.info(
                "✅ Activated audio-only mapping without text processing: %s",
                sanitize_log_data(target_book.abs_title),
            )
            return

        total_jobs = len(eligible_books)
        job_idx = (eligible_books.index(target_book) + 1) if total_jobs else 1

        # 3. Mark book as 'processing' (only if it is still where we found it, so
        # no other claimant can be handed the same book) and create/update job record
        expected_status = 'failed_retry_later' if retry_job else 'pending'
        if not self.database_service.claim_alignment_book(target_book.abs_id, expected_status):
            logger.info(
                "📋 Alignment queue: '%s' is no longer %s; trying again next tick",
                sanitize_log_data(target_book.abs_title), expected_status,
            )
            return
        target_book.status = 'processing'
        target_book.alignment_queue_position = None
        if not retry_job:
            logger.info(
                "📋 Alignment queue: starting '%s' (1 of %s waiting)",
                sanitize_log_data(target_book.abs_title), len(full_pipeline_books),
            )
        logger.info(f"⚡ [{job_idx}/{total_jobs}] Starting background transcription: {sanitize_log_data(target_book.abs_title)}")

        # Create or update job record
        prior_job = retry_job
        candidate_job = None
        if not prior_job:
            get_latest_job = getattr(self.database_service, "get_latest_job", None)
            if callable(get_latest_job):
                try:
                    candidate_job = get_latest_job(
                        target_book.abs_id, kind=JOB_KIND_ALIGNMENT
                    )
                except TypeError:
                    candidate_job = None
                if getattr(candidate_job, "stage", None) in {
                    "ebook_input_recovery", "ebook_input_recovery_manual",
                }:
                    prior_job = candidate_job
        prior_stage = getattr(prior_job, "stage", None)
        prior_retry_count = (prior_job.retry_count or 0) if retry_job else 0
        if prior_stage == "ebook_input_recovery_manual":
            # Reaching pending is the explicit Remap/retry path. Let the user's
            # selected source run through the ordinary pipeline again.
            prior_stage = None
            prior_retry_count = 0
        elif prior_stage != "ebook_input_recovery":
            prior_stage = None
        if not retry_job and getattr(candidate_job, "stage", None) == "lease_expired":
            # A remote worker's lease expired on this book: that attempt counts,
            # so a book that kills every worker it lands on still runs out of retries.
            prior_retry_count = candidate_job.retry_count or 0
        job = Job(
            abs_id=target_book.abs_id,
            last_attempt=time.time(),
            retry_count=prior_retry_count,
            last_error=None,
            progress=0.0,
            stage=prior_stage,
            recovery_identity=(
                getattr(prior_job, "recovery_identity", None)
                if prior_stage == "ebook_input_recovery" else None
            ),
        )
        self.database_service.save_job(job)

        # 4. Launch the heavy work in a separate thread
        client_bundle, library_service = self._claimant_for_book(target_book)
        bundle_user_id = getattr(client_bundle, 'user_id', None) if client_bundle else None
        logger.info(
            "Background job claimant for '%s': user_id=%s",
            sanitize_log_data(target_book.abs_title),
            bundle_user_id,
        )
        cancellation_token = register_worker(target_book.abs_id)
        self._job_thread = threading.Thread(
            target=self._run_background_job,
            args=(target_book, job_idx, total_jobs, library_service, client_bundle, cancellation_token),
            daemon=True
        )
        try:
            self._job_thread.start()
        except Exception:
            unregister_worker(target_book.abs_id, cancellation_token)
            raise

    def _expire_alignment_leases(self, max_retries: int) -> None:
        """Return books whose remote worker stopped heartbeating to the queue."""
        expire = getattr(self.database_service, "expire_alignment_leases", None)
        if not callable(expire):
            return
        try:
            for abs_id, owner in expire(max_retries):
                logger.warning(
                    "⏱️ Alignment worker '%s' stopped reporting on '%s'; returned it to the queue",
                    sanitize_log_data(owner), abs_id,
                )
        except Exception as e:
            logger.error(f"❌ Could not expire alignment worker leases: {e}", exc_info=True)

    def _leave_to_workers_filter(self):
        """None, or ``(book, latest_job) -> bool``: books the local job leaves to
        remote workers. Only with ALIGNMENT_LOCAL_WORKER=false and the worker API
        enabled; the local job still takes the books workers are never given."""
        from src.services import alignment_workers

        if alignment_workers.local_worker_enabled():
            return None

        def leave(book, job):
            if job is None:
                job = self.database_service.get_latest_job(book.abs_id, kind=JOB_KIND_ALIGNMENT)
            return alignment_workers.remote_eligible(book, job)
        return leave

    def cancel_background_job(self, abs_id: str) -> bool:
        """Request cancellation only when this manager has an active worker."""
        return request_cancel(abs_id)

    def _run_cached_ebook_input_recovery(
        self, book: Book, ensure_active, update_progress,
    ) -> None:
        """Rebuild a proven bad input mapping from retained EPUB and timed transcript caches."""
        queued_job = self.database_service.get_latest_job(book.abs_id, kind=JOB_KIND_ALIGNMENT)
        if (
            not queued_job or not queued_job.recovery_identity
            or queued_job.recovery_identity != self.database_service.ebook_input_recovery_identity(book)
        ):
            raise EbookInputError("Recovery pairing proof is missing or changed; recovery needs manual review.")
        _, alignment_updated, _ = self.database_service.get_ebook_input_recovery_alignment(book.abs_id)
        original_name = str(getattr(book, "original_ebook_filename", "") or "").strip()
        if not original_name or book.ebook_filename != original_name:
            raise EbookInputError("Recovery input identity changed; choose the retained EPUB and retry.")
        epub_path = safe_cache_path(self.epub_cache_dir, original_name)
        if (
            not epub_path or not epub_path.is_file()
            or epub_path.suffix.lower() != ".epub"
            or not LibraryService._is_epub_file(str(epub_path))
        ):
            raise EbookInputError("Recovery EPUB cache is missing or invalid; restore the retained EPUB and retry.")

        ensure_active()
        try:
            ebook_text, spine_chapters = self.ebook_parser.extract_text_and_map(epub_path)
        except Exception as exc:
            raise EbookInputError("Recovery EPUB is no longer readable; restore a valid cached EPUB and retry.") from exc
        if not ebook_text or not ebook_text.strip():
            raise EbookInputError("Recovery EPUB has no readable text; restore a valid cached EPUB and retry.")
        try:
            retained_hash = self.ebook_parser.get_kosync_id(epub_path)
        except Exception as exc:
            raise EbookInputError("Recovery EPUB identity could not be verified; recovery needs manual review.") from exc
        if not retained_hash or retained_hash != getattr(book, "kosync_doc_id", None):
            raise EbookInputError("Recovery EPUB hash no longer matches the repaired mapping; recovery needs manual review.")
        current_book = self.database_service.get_book(book.abs_id)
        if not self._ebook_recovery_book_matches(book, current_book):
            raise TranscriptionCancelled(book.abs_id)

        duration = getattr(book, "audio_duration", None) or getattr(book, "duration", None)
        transcript_getter = getattr(self.transcriber, "get_cached_word_timed_transcript", None)
        transcript = transcript_getter(book.abs_id, duration) if callable(transcript_getter) else None
        if not transcript:
            raise EbookInputError("Completed word-timed transcript cache is missing or incomplete; recovery needs manual review.")

        update_progress(0.5, 3)
        ensure_active()
        current_job = self.database_service.get_latest_job(book.abs_id, kind=JOB_KIND_ALIGNMENT)
        if (
            not current_job or current_job.id != queued_job.id
            or current_job.stage != "ebook_input_recovery"
            or current_job.recovery_identity != queued_job.recovery_identity
        ):
            raise TranscriptionCancelled(book.abs_id)
        if not self.alignment_service.align_and_store(
            book.abs_id, transcript, ebook_text, spine_chapters,
            preserve_backup=True, require_recovery_content_match=True,
            recovery_snapshot=(book, current_job, alignment_updated),
        ):
            raise EbookInputError("Cached transcript did not produce a usable recovery alignment; recovery needs manual review.")
        self._dispatch_readalong_intent(book)

    @staticmethod
    def _ebook_recovery_book_matches(expected: Book, current: Book | None) -> bool:
        """Whether the shared catalog still has the proof-backed recovery identity."""
        return bool(current) and all(
            getattr(current, field, None) == getattr(expected, field, None)
            for field in (
                "status", "audio_source", "audio_source_id", "audio_duration",
                "duration", "ebook_source", "ebook_source_id", "ebook_source_file_id", "ebook_filename",
                "original_ebook_filename", "kosync_doc_id", "sync_mode",
            )
        )

    def _run_ebook_only_batch(self, abs_ids: list[str]) -> None:
        """
        Drain a batch of ebook-only pending books on the single background
        worker thread, one after another, instead of one per scheduler tick.
        """
        total = len(abs_ids)
        for idx, abs_id in enumerate(abs_ids, start=1):
            try:
                book = self.database_service.get_book(abs_id)
                if book is None:
                    logger.debug(f"Skipping ebook-only batch entry '{abs_id}': book no longer exists")
                    continue
                if getattr(book, "status", None) != "pending":
                    logger.debug(
                        f"Skipping ebook-only batch entry '{abs_id}': status is now '{getattr(book, 'status', None)}'"
                    )
                    continue
                if getattr(book, "sync_mode", "audiobook") != "ebook_only":
                    logger.debug(f"Skipping ebook-only batch entry '{abs_id}': sync_mode changed")
                    continue

                book.status = 'processing'
                self.database_service.save_book(book)

                self.database_service.save_job(
                    Job(
                        abs_id=book.abs_id,
                        last_attempt=time.time(),
                        retry_count=0,
                        last_error=None,
                        progress=0.0,
                    )
                )

                client_bundle, library_service = self._claimant_for_book(book)
                cancellation_token = register_worker(abs_id)
                try:
                    self._run_background_job(
                        book, idx, total, library_service, client_bundle, cancellation_token
                    )
                finally:
                    unregister_worker(abs_id, cancellation_token)
            except Exception as e:
                logger.error(
                    f"❌ Unexpected error processing ebook-only batch entry '{abs_id}': {e}",
                    exc_info=True,
                )

    @staticmethod
    @contextmanager
    def _claimant_context(client_bundle=None, library_service=None):
        """Run a book's background work as its claimant: their clients, user id,
        credentials and library service, reset on exit (threads are reused)."""
        bundle_token = library_token = user_token = creds_token = None
        if client_bundle is not None:
            bundle_token = _client_bundle_override.set(client_bundle)
            bundle_user_id = getattr(client_bundle, "user_id", None)
            if bundle_user_id is not None:
                user_token = set_current_user_id(bundle_user_id)
            bundle_credentials = getattr(client_bundle, "credentials", None)
            if bundle_credentials is not None:
                creds_token = set_current_user_credentials(bundle_credentials)
        if library_service is not None:
            library_token = _library_service_override.set(library_service)
        try:
            yield
        finally:
            if library_token is not None:
                _library_service_override.reset(library_token)
            if creds_token is not None:
                reset_current_user_credentials(creds_token)
            if user_token is not None:
                reset_current_user_id(user_token)
            if bundle_token is not None:
                _client_bundle_override.reset(bundle_token)

    def _claimant_for_book(self, book: Book):
        """(client_bundle, library_service) a background job for this book runs as."""
        client_bundle = self._client_bundle_for_book_claimant(book)
        library_service = (
            getattr(client_bundle, "library_service", None)
            if client_bundle is not None
            else self.active_library_service
        )
        return client_bundle, library_service

    def _backfill_series_from_item(self, book: Book, item_details, persist_book) -> None:
        """Fill a book's missing series from its ABS item (best effort)."""
        if not item_details or getattr(book, "series_name", None):
            return
        try:
            _sname, _sseq = _extract_series_from_abs_item(item_details)
            if _sname:
                book.series_name = _sname
                book.series_sequence = _sseq
                persist_book()
                logger.debug(f"Backfilled series '{_sname}' for '{sanitize_log_data(book.abs_title or 'Unknown')}'")
        except TranscriptionCancelled:
            raise
        except Exception as _se:
            logger.debug(f"Could not backfill series metadata: {_se}")

    def _resolve_alignment_epub(self, book: Book, item_details, library_service=None) -> Path | None:
        """The ebook a book aligns against: the library's priority chain, then local files."""
        epub_path = None
        library_service = library_service or self.active_library_service
        if library_service:
            # Try Priority Chain (Explicit mapping -> ABS Direct -> Grimmory -> CWA
            # -> ABS Search). Priority 0 needs no ABS item, so this runs even when
            # the item lookup was skipped (ebook-only / non-ABS audio sources).
            epub_path = library_service.acquire_ebook(item_details, book)

        # Fallback to legacy logic (Local Filesystem / Cache / Grimmory Classic)
        if (not epub_path and book.sync_mode == "ebook_only" and getattr(book, "ebook_source_file_id", None) is not None
                and normalize_ebook_source(book.ebook_source) == "ABS"):
            return None
        if not epub_path:
            epub_path = self._get_local_epub(book.ebook_filename)

        # LibraryService returns a string, so normalize epub_path to Path.
        return Path(epub_path) if epub_path else None

    def _lock_kosync_id(self, book: Book, epub_path: Path, persist_book) -> None:
        """Eagerly calculate and lock the KoSync hash from the original file.

        This ensures we match what the user has on their device (KoReader)
        regardless of what Storyteller does later.
        """
        try:
            if not book.kosync_doc_id:
                logger.info(f"🔒 Locking KOSync ID from original EPUB: {epub_path.name}")
                computed_hash = self.ebook_parser.get_kosync_id(epub_path)
                if computed_hash:
                    book.kosync_doc_id = computed_hash
                    # Also ensure original filename is saved
                    if not book.original_ebook_filename:
                        book.original_ebook_filename = book.ebook_filename
                    persist_book()
                    logger.info(f"✅ Locked KOSync ID: {computed_hash}")
        except TranscriptionCancelled:
            raise
        except Exception as e:
            logger.warning(f"⚠️ Failed to eager-lock KOSync ID: {e}", exc_info=True)

    def _finish_alignment_success(self, book: Book, epub_path: Path | None,
                                  transcript_source: str | None, persist_book) -> None:
        """Persist a book whose map is stored: mark it active, reset its job, and
        hand it to read-along generation. Shared by local and remote alignment."""
        # Update book with transcript path (Now just a marker or None, as data is in book_alignments)
        book.transcript_file = "DB_MANAGED"
        if transcript_source:
            book.transcript_source = transcript_source
        # Save the filename so cache cleanup knows this file belongs to a book.
        if epub_path:
            new_filename = epub_path.name

            # Check if this is a Storyteller artifact (Tri-Link)
            if "storyteller_" in new_filename and book.ebook_filename and "storyteller_" not in book.ebook_filename:
                # We are switching TO a Storyteller artifact from a standard EPUB.
                # Save the OLD filename as the original if it's not already set.
                if not book.original_ebook_filename:
                    book.original_ebook_filename = book.ebook_filename
                    logger.info(f"   ⚡ Preserving original filename: '{book.original_ebook_filename}'")

            # A source-side rename changes remote metadata, not the local cache
            # identity. Do not oscillate ebook_filename back to the original
            # cache basename after reconciliation.
            stable_local = local_ebook_filename(book)
            mapped_remote_identity = bool(
                getattr(book, "ebook_source", None)
                and getattr(book, "ebook_source_id", None)
                and stable_local
                and new_filename == stable_local
                and not is_storyteller_filename(new_filename)
            )
            if not mapped_remote_identity:
                book.ebook_filename = new_filename

        # Guard against a delete that landed after transcription finished but
        # before we persist (e.g. via SMIL/Storyteller paths that don't hit the
        # chunk-boundary cancel check). Re-inserting a just-deleted book would
        # resurrect it as a ghost row, so bail out cleanly instead.
        book.status = 'active'
        persist_book()

        # Update the alignment job record to reset retry count and mark 100%.
        job = self.database_service.get_latest_job(book.abs_id, kind=JOB_KIND_ALIGNMENT)
        if job:
            job.retry_count = 0
            job.last_error = None
            job.progress = 1.0
            self.database_service.save_job(job)

        logger.info(f"✅ Completed: {sanitize_log_data(book.abs_title or 'Unknown')}")
        self._dispatch_readalong_intent(book)

    def _record_alignment_failure(self, book: Book, error: Exception, client_bundle=None,
                                  cancellation_token=None) -> None:
        """Record a failed alignment attempt: bump the job's retry count and mark the
        book failed_retry_later, or failed_permanent for a refused pairing or input,
        or once JOB_MAX_RETRIES is reached. Shared by local and remote alignment."""
        abs_id = book.abs_id
        abs_title = book.abs_title or 'Unknown'
        max_retries = int(os.getenv("JOB_MAX_RETRIES", 5))
        e = error

        # --- Failure Update using database service ---
        # Get the current alignment job to increment its retry count.
        job = self.database_service.get_latest_job(abs_id, kind=JOB_KIND_ALIGNMENT)
        current_retry_count = job.retry_count if job else 0
        new_retry_count = current_retry_count + 1
        recovery_mode = getattr(job, "stage", None) == "ebook_input_recovery"
        if recovery_mode and not self._ebook_recovery_book_matches(
            book, self.database_service.get_book(abs_id)
        ):
            logger.info(
                "🛑 Skipping recovery failure save for %s: mapping identity changed",
                abs_id,
            )
            return
        recovery_manual = recovery_mode and (
            isinstance(e, (ContentMatchRejected, EbookInputError))
            or new_retry_count >= max_retries
        )

        # Update job record
        updated_job = Job(
            abs_id=abs_id,
            last_attempt=time.time(),
            retry_count=new_retry_count,
            last_error=redact_url_secrets(str(e)),
            progress=job.progress if job else 0.0,
            stage=(
                "ebook_input_recovery_manual" if recovery_manual
                else "ebook_input_recovery" if recovery_mode
                else getattr(job, "stage", None)
            ),
            recovery_identity=getattr(job, "recovery_identity", None) if recovery_mode else None,
        )
        self.database_service.save_job(updated_job)

        # Update book status based on retry count
        if isinstance(e, (ContentMatchRejected, EbookInputError)) or new_retry_count >= max_retries:
            book.status = 'failed_permanent'
            if isinstance(e, ContentMatchRejected):
                logger.warning(f"⚠️ {sanitize_log_data(abs_title)}: Alignment refused; awaiting corrected pairing")
            elif isinstance(e, EbookInputError):
                logger.warning(f"⚠️ {sanitize_log_data(abs_title)}: Ebook input refused; awaiting corrected file")
            else:
                logger.warning(f"⚠️ {sanitize_log_data(abs_title)}: Max retries exceeded", exc_info=True)

            # Keep the completed transcript so correcting the pairing does not repeat Whisper.
            if self.data_dir and not recovery_mode:
                audio_cache_root = Path(self.data_dir) / "audio_cache"
                try:
                    from src.utils.transcriber import AudioTranscriber
                    try:
                        known_ids = [b.abs_id for b in self.database_service.get_all_books()]
                    except Exception:
                        known_ids = None
                    pruned = False
                    for cache_name in owned_cache_names(abs_id, known_ids):
                        if (audio_cache_root / cache_name).exists():
                            pruned = AudioTranscriber._prune_audio_cache(
                                audio_cache_root / cache_name, remove_directories=True,
                                cache_root=audio_cache_root, own_token=cancellation_token) or pruned
                    if pruned:
                        logger.info(f"✅ Cleaned up audio cache for {sanitize_log_data(abs_title)}")
                except Exception as cleanup_err:
                    logger.warning(f"⚠️ Failed to clean audio cache: {cleanup_err}", exc_info=True)
        else:
            book.status = 'failed_retry_later'
            # Log which claimant was used so cross-user identity mismatches
            # are diagnosable (shared Book row, wrong claimant's credentials).
            bundle_user = getattr(client_bundle, 'user_id', None) if client_bundle else None
            logger.info(
                "Background job %s marked failed_retry_later (claimant user_id=%s, "
                "error=%s)",
                abs_id, bundle_user, str(e)[:200],
            )

        if self.database_service.update_book_if_exists(book) is None:
            logger.info(f"🛑 Skipping failure save for {sanitize_log_data(abs_title)}: mapping was deleted")

    def _run_background_job(
        self,
        book: Book,
        job_idx=1,
        job_total=1,
        library_service=None,
        client_bundle=None,
        cancellation_token: CancellationToken = None,
        raise_failures: bool = False,
    ):
        """
        Threaded worker that handles transcription without blocking the main loop.

        ``raise_failures`` re-raises a failure instead of recording it, for a
        remote alignment worker, whose main instance records it.
        """
        claimant = ExitStack()
        claimant.enter_context(self._claimant_context(client_bundle, library_service))

        abs_id = book.abs_id
        abs_title = book.abs_title or 'Unknown'
        ebook_filename = book.ebook_filename
        if cancellation_token is None:
            cancellation_token = register_worker(abs_id)

        def ensure_active() -> None:
            """Stop this generation once cancelled or its mapping is deleted."""
            if is_cancelled(abs_id, cancellation_token):
                raise TranscriptionCancelled(abs_id)
            if self.database_service.get_book(abs_id) is None:
                cancellation_token.cancel()
                raise TranscriptionCancelled(abs_id)

        def persist_book() -> None:
            """Update the worker's mapping without recreating a deleted row."""
            ensure_active()
            if self.database_service.update_book_if_exists(book) is None:
                cancellation_token.cancel()
                raise TranscriptionCancelled(abs_id)

        # Milestone log for background job
        logger.info(f"⚡ [{job_idx}/{job_total}] Processing '{sanitize_log_data(abs_title)}'")

        try:
            ensure_active()
            ebook_only_mode = bool(
                hasattr(book, "sync_mode") and getattr(book, "sync_mode", "audiobook") == "ebook_only"
            )
            audio_adapter = self._get_audio_source_adapter(book)
            audio_source = self._get_audio_source_name(book)
            audio_source_id = getattr(book, "audio_source_id", None) or abs_id
            abs_client = self.active_abs_client

            def update_progress(local_pct, phase, check_active=True):
                """
                Map local phase progress to global 0-100% progress.
                Phase 1: 0-10%
                Phase 2: 10-90%
                Phase 3: 90-100%

                CTC passes ``check_active=False``: its progress is reported from inside
                the aligner, whose catch-all error handling would log a cancellation as
                a failed pass. Cancellation is still checked around the CTC calls.
                """
                if check_active:
                    ensure_active()
                elif is_cancelled(abs_id, cancellation_token):
                    # Called inside the CTC aligner: do not raise cancellation
                    # into its fallback handler, but never write stale progress.
                    return
                global_pct = 0.0
                if phase == 1:
                    global_pct = 0.0 + (local_pct * 0.1)
                elif phase == 2:
                    global_pct = 0.1 + (local_pct * 0.8)
                elif phase == 3:
                    global_pct = 0.9 + (local_pct * 0.1)

                # Bind progress to this worker's job generation, never to a
                # replacement created for the same book while CTC is running.
                options = {"progress": global_pct}
                job_id = getattr(current_alignment_job, "id", None)
                if isinstance(job_id, int):
                    options["expected_job_id"] = job_id
                self.database_service.update_latest_job(
                    abs_id, kind=JOB_KIND_ALIGNMENT, **options
                )

            current_alignment_job = self.database_service.get_latest_job(
                abs_id, kind=JOB_KIND_ALIGNMENT
            )
            if getattr(current_alignment_job, "stage", None) == "ebook_input_recovery":
                self._run_cached_ebook_input_recovery(book, ensure_active, update_progress)
                logger.info("✅ Completed cached ebook input recovery: %s", sanitize_log_data(abs_title))
                return

            # --- Heavy Lifting (Blocks this thread, but not the Main thread) ---
            # Step 1: Get EPUB file
            update_progress(0.0, 1)

            # Fetch item details for acquisition context
            item_details = None
            if not ebook_only_mode and audio_source == "ABS" and abs_client:
                item_details = abs_client.get_item_details(abs_id)
            elif not ebook_only_mode:
                logger.info(
                    f"Background prep: skipping ABS item lookup for non-ABS audio source '{sanitize_log_data(audio_source or 'unknown')}'"
                )
            else:
                logger.info(
                    f"Ebook-only background prep: skipping ABS item lookup for '{sanitize_log_data(abs_title)}'"
                )
            
            self._backfill_series_from_item(book, item_details, persist_book)

            epub_path = self._resolve_alignment_epub(book, item_details, library_service)
            update_progress(1.0, 1) # Done with step 1
            if not epub_path:
                raise FileNotFoundError(f"Could not locate or download: {ebook_filename}")

            book_text, spine_chapters = '', []
            if not (ebook_only_mode and is_cbz_filename(epub_path.name)):
                if epub_path.suffix.lower() != '.epub':
                    raise EbookInputError(f"Ebook input refused: {epub_path.name} is not an EPUB. Choose the correct ebook and retry.")
                book_text, spine_chapters = self.ebook_parser.extract_text_and_map(epub_path)
                if not book_text.strip():
                    raise EbookInputError(f"Ebook input refused: {epub_path.name} has no readable EPUB text. Replace the file and retry.")
            
            self._lock_kosync_id(book, epub_path, persist_book)

            if ebook_only_mode:
                logger.info(
                    f"Ebook-only background prep: skipping Storyteller/SMIL/Whisper transcript generation for '{sanitize_log_data(abs_title)}'"
                )
                # Reflowable ebooks benefit from a warm text/locator cache. CBZ is
                # fixed-page and must never be handed to ebooklib's EPUB parser.
                if is_cbz_filename(epub_path.name):
                    logger.info(
                        f"Ebook-only background prep: skipping EPUB parser warmup for CBZ '{sanitize_log_data(epub_path.name)}'"
                    )
                update_progress(1.0, 3)
                book.status = 'active'
                persist_book()

                job = self.database_service.get_latest_job(abs_id, kind=JOB_KIND_ALIGNMENT)
                if job:
                    job.retry_count = 0
                    job.last_error = None
                    job.progress = 1.0
                    self.database_service.save_job(job)

                logger.info(f"✅ Completed (ebook-only): {sanitize_log_data(abs_title)}")
                return

            raw_transcript = None
            transcript_source = None
            # A direct alignment map (Storyteller or CTC) was already stored — when
            # set, transcription (SMIL/Whisper) and lexical anchoring are skipped.
            direct_aligned = False
            # Local audio paths for CTC, resolved once and reused for the post-transcript
            # CTC upgrade (new long books have no prior map to chunk against up front).
            ctc_local_paths = None
            whisper_fingerprints = {}

            # [MOVED UP] Fetch item details to get chapters (for time alignment) and for Ebook Acquisition
            # item_details = self.abs_client.get_item_details(abs_id) # Already fetched above
            if audio_adapter and not ebook_only_mode:
                chapters = audio_adapter.get_chapters(audio_source_id)
            else:
                chapters = item_details.get('media', {}).get('chapters', []) if item_details else []
            
            if (
                self.alignment_service
                and (
                    getattr(book, 'transcript_source', None) == 'storyteller'
                    or getattr(book, 'storyteller_uuid', None)
                )
            ):
                storyteller_manifest = self._get_storyteller_manifest_path(book)
                if not storyteller_manifest:
                    try:
                        storyteller_title = None
                        if getattr(book, "storyteller_uuid", None):
                            try:
                                storyteller_client = self.active_storyteller_client
                                if storyteller_client:
                                    storyteller_title = storyteller_client.get_book_title_by_uuid(book.storyteller_uuid)
                            except Exception as storyteller_title_err:
                                logger.debug(
                                    "Unable to resolve Storyteller title for '%s' (%s): %s",
                                    abs_id,
                                    book.storyteller_uuid,
                                    storyteller_title_err,
                                )

                        ingested_manifest = ingest_storyteller_transcripts(
                            abs_id,
                            abs_title,
                            chapters,
                            storyteller_title=storyteller_title,
                        )
                        if ingested_manifest:
                            storyteller_manifest = self._get_storyteller_manifest_path(book) or Path(ingested_manifest)
                    except Exception as storyteller_ingest_err:
                        logger.warning(f"Storyteller ingest retry failed for '{abs_id}': {storyteller_ingest_err}", exc_info=True)

                if storyteller_manifest:
                    try:
                        storyteller_transcript = StorytellerTranscript(storyteller_manifest)
                        direct_aligned = self.alignment_service.align_storyteller_and_store(
                            abs_id, storyteller_transcript, ebook_text=book_text
                        )
                        if direct_aligned:
                            transcript_source = "storyteller"
                            update_progress(1.0, 2)
                            logger.info(f"Storyteller alignment map generated for '{sanitize_log_data(abs_title)}'")
                    except TranscriptionCancelled:
                        raise
                    except Exception as storyteller_err:
                        logger.warning(f"Storyteller alignment failed for '{abs_id}': {storyteller_err}", exc_info=True)
                else:
                    logger.info(f"Storyteller manifest unavailable for '{abs_id}', falling back to SMIL/Whisper")

            # A single byte-identical embedded track already gives us the
            # selected audiobook's clock. Do not re-align the recording with CTC
            # or infer chapter offsets in this case. Still validate the overlays
            # and build the character map used by the sync clients.
            verified_smil_clock = False
            if not direct_aligned and self.alignment_service and len(embedded_audio(epub_path)) == 1:
                try:
                    ensure_active()
                    ctc_local_paths = self._ctc_local_audio_paths(audio_adapter, audio_source_id, abs_id)
                    verified_smil_clock = bool(
                        ctc_local_paths and len(ctc_local_paths) == 1
                        and audio_matches_single_embedded_track(epub_path, ctc_local_paths[0])
                    )
                    if verified_smil_clock:
                        overlay_segments = self.transcriber.transcribe_from_smil(
                            abs_id, epub_path, chapters, full_book_text=book_text,
                            verified_single_track=True,
                        )
                        ensure_active()
                        verify_unchanged(abs_id, getattr(ctc_local_paths, "fingerprints", None), "using embedded audio clock")
                        if overlay_segments and self.alignment_service.align_and_store(
                            abs_id, overlay_segments, book_text, spine_chapters
                        ):
                            direct_aligned = True
                            transcript_source = "smil"
                            update_progress(1.0, 2)
                except (TranscriptionCancelled, SourceAudioChanged):
                    raise
                except Exception:
                    logger.debug("Could not use verified EPUB audio clock for '%s'", abs_id, exc_info=True)

            # A read-along EPUB (Storyteller, storyalign) already carries SMIL timings for
            # this text. With SMIL_SKIP_CTC on, timings with no slips are the map, so
            # neither CTC pass runs; CTC would spend hours of CPU deriving the same timings.
            # It only chooses between the SMIL timings and CTC, so without CTC it changes nothing.
            ctc_text_ok = True
            if not direct_aligned and self.alignment_service and AlignmentService.ctc_enabled():
                ctc_text_ok = bool(self.alignment_service.ctc_supports_text(book_text))
                if not ctc_text_ok:
                    logger.info(
                        "⚙️ CTC: skipping CTC pre-pass for '%s' — selected model (%s) does not support this book's script",
                        abs_id, AlignmentService.ctc_model(),
                    )
            smil_first = AlignmentService.ctc_enabled() and ctc_text_ok and AlignmentService.smil_skip_ctc_enabled()
            smil_trusted = False
            if smil_first and not verified_smil_clock and not direct_aligned and hasattr(self.transcriber, 'transcribe_from_smil'):
                raw_transcript = self.transcriber.transcribe_from_smil(
                    abs_id, epub_path, chapters,
                    full_book_text=book_text,
                    progress_callback=lambda p: update_progress(p, 2)
                )
                if raw_transcript:
                    transcript_source = "smil"
                    ensure_active()
                    smil_trusted = self._smil_timings_trusted(abs_id, raw_transcript, book_text, spine_chapters)

            # CTC forced alignment (issue #426): align the audio directly against the
            # ebook text — no transcript. Preferred when enabled; falls back to
            # SMIL/Whisper on any failure, or when the audio is not fully local (CTC
            # needs local files to decode).
            if not direct_aligned and not smil_trusted and AlignmentService.ctc_enabled() and ctc_text_ok:
                try:
                    ctc_local_paths = ctc_local_paths or self._ctc_local_audio_paths(audio_adapter, audio_source_id, abs_id)
                    if ctc_local_paths:
                        # First pass: succeeds directly for short books, and for a Remap
                        # (existing map -> chunk boundaries). A new long book has no prior
                        # map yet, so this falls back and CTC is applied after transcription.
                        ensure_active()
                        if self._try_ctc_alignment(
                            abs_id, ctc_local_paths, book_text, spine_chapters, abs_title,
                            getattr(book, "audio_duration", None) or getattr(book, "duration", None),
                            source_label="attempt",
                            progress_callback=lambda p: update_progress(p, 2, check_active=False),
                        ):
                            direct_aligned = True
                            transcript_source = "ctc"
                            update_progress(1.0, 2)
                    else:
                        logger.info(f"CTC enabled but audio for '{abs_id}' is not fully local; using SMIL/Whisper")
                except (TranscriptionCancelled, SourceAudioChanged):
                    raise
                except Exception as ctc_err:
                    verify_unchanged(abs_id, getattr(ctc_local_paths, "fingerprints", None),
                                     "falling back after a CTC failure")
                    logger.warning(f"CTC alignment failed for '{abs_id}': {ctc_err}", exc_info=True)

            # Attempt SMIL extraction
            if not verified_smil_clock and not smil_first and not direct_aligned and hasattr(self.transcriber, 'transcribe_from_smil'):
                  raw_transcript = self.transcriber.transcribe_from_smil(
                      abs_id, epub_path, chapters,
                      full_book_text=book_text,
                       progress_callback=lambda p: update_progress(p, 2)
                  )
                  if raw_transcript:
                      transcript_source = "smil"

            # Step 3: Fallback to Whisper (Slow Path) - Only runs if SMIL failed
            if not direct_aligned and not raw_transcript:
                # Read-only length evidence before acquiring audio for full Whisper.
                # Uncalibrated measurements never reject a pairing or gate a worker.
                try:
                    advisory = record_preflight(
                        self.database_service, book, book_text, item_details,
                    )
                    logger.info(
                        "Transcription pre-flight for '%s': %s EPUB tokens, %s tokens/audio-hour (%s)",
                        sanitize_log_data(abs_title), advisory["token_count"],
                        advisory["epub_tokens_per_audio_hour"], advisory["assessment"],
                    )
                except Exception:
                    logger.warning("Transcription pre-flight evidence could not be recorded", exc_info=True)
                logger.info("🔄 SMIL extraction skipped/failed, falling back to Whisper transcription")
                
                if not audio_adapter:
                    raise RuntimeError(f"No audio source adapter configured for '{audio_source}'")
                audio_files = audio_adapter.get_audio_files(audio_source_id, bridge_key=abs_id)
                whisper_fingerprints = {
                    f["local_path"]: tuple(f["source_fingerprint"])
                    for f in (audio_files or []) if f.get("source_fingerprint")
                }
                raw_transcript = self.transcriber.process_audio(
                    abs_id, audio_files,
                    full_book_text=book_text, # Passed for context/alignment inside transcriber if old logic used
                    progress_callback=lambda p: update_progress(p, 2),
                    cancellation_token=cancellation_token,
                    expected_duration=(
                        getattr(book, "audio_duration", None) or getattr(book, "duration", None)
                    ),
                    language=ebook_language_hint(epub_path),
                )
                if raw_transcript:
                    transcript_source = "whisper"
            elif not direct_aligned:
                # If SMIL worked, it's already done with transcribing phase
                update_progress(1.0, 2)

            if not direct_aligned and not raw_transcript:
                raise Exception("Failed to generate transcript from both SMIL and Whisper.")

            # Step 4: Parse EPUB - ebook_parser caches result, so repeating is cheap.

            
            # Align and store using AlignmentService.
            # This is where we commit the result to the DB
            if not direct_aligned:
                logger.info(f"🧠 Aligning transcript ({transcript_source}) using Anchored Alignment...")
            
            # Update progress to show we are working on alignment (Start of Phase 3 = 90%)
            update_progress(0.1, 3) # 91%
            
            if direct_aligned:
                success = True
            else:
                ensure_active()
                try:
                    verify_unchanged(abs_id, whisper_fingerprints, "storing the transcript alignment")
                except SourceAudioChanged:
                    self.transcriber.invalidate_transcript_cache(abs_id)
                    raise
                success = self.alignment_service.align_and_store(
                    abs_id, raw_transcript, book_text, spine_chapters
                )
                # A new book has no prior map, so the CTC attempt above could not chunk a
                # long book. Now that transcription built a lexical map, reuse it as chunk
                # boundaries to upgrade to CTC (issue #426) — new long books get CTC on
                # first mapping (not only via a manual Remap), regardless of Storyteller.
                if success and not smil_trusted and AlignmentService.ctc_enabled() and ctc_text_ok:
                    upgrade_paths = ctc_local_paths
                    if not (upgrade_paths and all(os.path.exists(p) for p in upgrade_paths)):
                        upgrade_paths = self._ctc_local_audio_paths(audio_adapter, audio_source_id, abs_id)
                    if upgrade_paths:
                        try:
                            ensure_active()
                            if self._try_ctc_alignment(
                                abs_id, upgrade_paths, book_text, spine_chapters, abs_title,
                                getattr(book, "audio_duration", None) or getattr(book, "duration", None),
                                source_label="upgrade",
                                # Fills the 91% -> 95% step that follows.
                                progress_callback=lambda p: update_progress(
                                    0.1 + 0.4 * p, 3, check_active=False),
                            ):
                                transcript_source = "ctc"
                        except (TranscriptionCancelled, SourceAudioChanged):
                            raise
                        except Exception as ctc_err:
                            verify_unchanged(abs_id, getattr(upgrade_paths, "fingerprints", None),
                                             "falling back after a CTC failure")
                            logger.warning(f"CTC upgrade failed for '{abs_id}': {ctc_err}", exc_info=True)

            # Alignment done
            update_progress(0.5, 3) # 95%
            
            if not success:
                raise Exception("Alignment failed to generate valid map.")


            # Step 4: Parse EPUB
            self.ebook_parser.extract_text_and_map(
                epub_path,
                progress_callback=lambda p: update_progress(p, 3)
            )

            # --- Success Update using database service ---
            self._finish_alignment_success(book, epub_path, transcript_source, persist_book)

        except TranscriptionCancelled:
            # Mapping deleted mid-transcription. The worker stopped cleanly; do not
            # touch the DB (the book row is gone) or mark the job failed.
            logger.info(f"🛑 Transcription cancelled for {sanitize_log_data(abs_title)}: mapping deleted")

        except Exception as e:
            if is_cancelled(abs_id, cancellation_token) or self.database_service.get_book(abs_id) is None:
                logger.info(f"🛑 Background work cancelled for {sanitize_log_data(abs_title)}: mapping deleted")
                return
            if raise_failures:
                raise
            logger.error(f"❌ {sanitize_log_data(abs_title)}: {e}", exc_info=True)
            self._record_alignment_failure(book, e, client_bundle, cancellation_token)

        finally:
            if is_cancelled(abs_id, cancellation_token) and self.data_dir:
                try:
                    try:
                        other_ids = [b.abs_id for b in self.database_service.get_all_books()]
                    except Exception:
                        other_ids = None
                    delete_errors = []
                    removed_dirs = remove_book_cache_dirs(Path(self.data_dir) / "audio_cache", abs_id,
                                                          other_ids=other_ids, own_token=cancellation_token,
                                                          errors=delete_errors)
                    for delete_error in delete_errors:
                        logger.warning(f"⚠️ Failed to clean cancelled transcription cache: {delete_error}", exc_info=delete_error)
                    if removed_dirs:
                        logger.info(f"✅ Cleaned cancelled transcription cache for {sanitize_log_data(abs_title)}")
                except Exception as cleanup_err:
                    logger.warning(f"⚠️ Failed to clean cancelled transcription cache: {cleanup_err}", exc_info=True)
            unregister_worker(abs_id, cancellation_token)
            claimant.close()

    def _has_significant_delta(self, client_name, config, book):
        """
        Check if a client has a significant delta using hybrid time/percentage logic.
        
        Returns True if:
        - Percentage delta > 0.05% (catches large jumps)
        - OR absolute time delta > 30 seconds (catches small but real progress)
        
        This prevents:
        - API noise on short books (0.3s changes don't count)
        - API noise on long books (Grimmory's 20s rounding errors filtered)
        - Missing real progress on all books (30s+ changes do count)
        """
        if self._has_fixed_page_delta(client_name, config[client_name], book):
            return True
        delta_pct = self._state_percentage_delta(config[client_name])
        return self._is_significant_pct_delta(delta_pct, book)

    def _has_fixed_page_delta(self, client_name, client_state, book) -> bool:
        if not is_cbz_book(book):
            return False
        client = self.sync_clients.get(client_name)
        try:
            if not client or client.supports_fixed_page_progress() is not True:
                return False
        except (AttributeError, TypeError):
            return False
        current_page = coerce_page(client_state.current.get("page"))
        previous_page = coerce_page(client_state.current.get("_previous_page"))
        return (
            not client_state.current.get("_page_is_estimated", False)
            and current_page is not None
            and previous_page is not None
            and abs(current_page - previous_page) >= 1
        )

    @staticmethod
    def _state_percentage_delta(client_state) -> float:
        """Return a service-independent 0-1 progress delta."""
        try:
            current_pct = client_state.current.get('pct')
            previous_pct = client_state.previous_pct
            if current_pct is None or previous_pct is None:
                return 0.0
            return abs(float(current_pct) - float(previous_pct))
        except (AttributeError, TypeError, ValueError):
            return 0.0

    def _is_significant_pct_delta(self, delta_pct, book):
        # Quick check: percentage threshold
        MIN_PCT_THRESHOLD = 0.0005  # 0.05%
        if delta_pct > MIN_PCT_THRESHOLD:
            return True
        
        # Time-based check (if we have duration info)
        if hasattr(book, 'duration') and book.duration:
            delta_seconds = delta_pct * book.duration
            MIN_TIME_THRESHOLD = 30  # seconds
            if delta_seconds > MIN_TIME_THRESHOLD:
                return True
                
        return False

    def _should_skip_deadband_rollback(
        self,
        book,
        leader: str,
        leader_state,
        client_name: str,
        client_state,
        abs_id: str,
        title_snip: str,
    ) -> bool:
        """Avoid pushing a slightly older audio leader onto richer ebook locators."""
        primary_audio_client = self._get_primary_audio_client_name(book)
        if leader != primary_audio_client or client_name == primary_audio_client:
            return False

        client_source = client_state.current.get("_normalization_source")
        if client_source not in {"xpath", "cfi", "href_frag", "href_progression"}:
            return False

        leader_ts = leader_state.current.get("ts")
        client_ts = client_state.current.get("_normalized_ts")
        if leader_ts is None or client_ts is None:
            return False

        try:
            ts_delta = float(client_ts) - float(leader_ts)
        except (TypeError, ValueError):
            return False

        if 0 < ts_delta <= self.cross_format_deadband_seconds:
            logger.info(
                f"🔒 '{abs_id}' '{title_snip}' Skipping rollback to '{client_name}' "
                f"(leader={leader} ts={float(leader_ts):.1f}s, client_ts={float(client_ts):.1f}s, "
                f"delta={ts_delta:.2f}s, source={client_source})"
            )
            return True

        return False

    def _keeps_finished_follower(
        self,
        leader: str,
        leader_pct: float | None,
        client_name: str,
        client_state,
        threshold: float,
        abs_id: str,
        title_snip: str,
        is_primary_audio: bool = False,
        target_audio_ts: float | None = None,
        target_pct: float | None = None,
    ) -> bool:
        """True when a finished follower must not take a finished leader's mapped position.

        An ebook's end and its audiobook's end rarely map onto each other: back
        matter is never narrated and credits have no text. Mapping one finished
        position onto the other lands a few percent short and un-finishes the
        book on the follower (#609, #610); BookOrbit then shows it as re-reading.
        The primary audio client still takes a write that moves both its
        timestamp and its percentage forward, which is how it gets finished.
        """
        follower_pct = client_state.current.get('pct')
        if leader_pct is None or follower_pct is None:
            return False
        if leader_pct < threshold or follower_pct < threshold:
            return False
        follower_ts = client_state.current.get('ts')
        # The audio write also carries the locator's ebook percentage, which must not lower it either.
        if (is_primary_audio and target_audio_ts is not None and follower_ts is not None
                and target_audio_ts >= follower_ts and target_pct is not None and target_pct >= follower_pct):
            return False
        logger.info(
            f"🏁 '{abs_id}' '{title_snip}' Keeping '{client_name}' finished at {follower_pct:.2%}: "
            f"leader '{leader}' is finished too, so its mapped position is not written back"
        )
        return True

    def _handle_storygraph_cooldown(
        self, book, config, now: float, schedule_followup: bool = True
    ) -> None:
        """Post StoryGraph progress on a trailing-edge idle cooldown."""
        self._handle_tracker_cooldown(
            book, config, now,
            client_key='StoryGraph',
            state_name='storygraph',
            cooldown_env='STORYGRAPH_UPDATE_COOLDOWN_MINS',
            cooldown_store_attr='_storygraph_cooldown',
            cooldown_lock_attr='_storygraph_cooldown_lock',
            schedule_followup=schedule_followup,
        )

    def _handle_goodreads_cooldown(
        self, book, config, now: float, schedule_followup: bool = True
    ) -> None:
        """Post Goodreads progress on the shared trailing-edge idle cooldown."""
        self._handle_tracker_cooldown(
            book, config, now,
            client_key='Goodreads',
            state_name='goodreads',
            cooldown_env='GOODREADS_UPDATE_COOLDOWN_MINS',
            cooldown_store_attr='_goodreads_cooldown',
            cooldown_lock_attr='_goodreads_cooldown_lock',
            schedule_followup=schedule_followup,
            allow_reset=True,
        )

    def _handle_fable_cooldown(
        self, book, config, now: float, schedule_followup: bool = True
    ) -> None:
        """Post Fable progress on the shared trailing-edge idle cooldown."""
        self._handle_tracker_cooldown(
            book, config, now,
            client_key='Fable',
            state_name='fable',
            cooldown_env='FABLE_UPDATE_COOLDOWN_MINS',
            cooldown_store_attr='_fable_cooldown',
            cooldown_lock_attr='_fable_cooldown_lock',
            schedule_followup=schedule_followup,
        )

    def _handle_hardcover_cooldown(
        self, book, config, now: float, schedule_followup: bool = True
    ) -> None:
        """Post Hardcover progress on the same trailing-edge idle cooldown as StoryGraph."""
        self._handle_tracker_cooldown(
            book, config, now,
            client_key='Hardcover',
            state_name='hardcover',
            cooldown_env='HARDCOVER_UPDATE_COOLDOWN_MINS',
            cooldown_store_attr='_hardcover_cooldown',
            cooldown_lock_attr='_hardcover_cooldown_lock',
            schedule_followup=schedule_followup,
        )

    def _schedule_tracker_cooldown_check(
        self, abs_id: str, user_id: int | None, current_pct: float, delay: float
    ) -> bool:
        """Schedule the earliest pending tracker check for one user's book."""
        key = (user_id, abs_id)
        deadline = time.monotonic() + delay
        token = object()
        with self._tracker_cooldown_timers_lock:
            existing = self._tracker_cooldown_timers.get(key)
            if (existing
                    and abs(existing['pct'] - current_pct) <= 1e-4
                    and existing['deadline'] <= deadline + 0.1):
                return False
            if existing:
                existing['timer'].cancel()
            timer = threading.Timer(
                delay,
                self._run_tracker_cooldown_check,
                args=(key, token, abs_id, user_id),
            )
            timer.daemon = True
            self._tracker_cooldown_timers[key] = {
                'pct': current_pct,
                'deadline': deadline,
                'timer': timer,
                'token': token,
            }
            timer.start()
        return True

    def _run_tracker_cooldown_check(
        self, key: tuple[int | None, str], token: object,
        abs_id: str, user_id: int | None,
    ) -> None:
        """Run a scheduled check unless newer progress replaced its timer."""
        with self._tracker_cooldown_timers_lock:
            current = self._tracker_cooldown_timers.get(key)
            if not current or current['token'] is not token:
                return
            del self._tracker_cooldown_timers[key]
        self.sync_cycle(target_abs_id=abs_id, user_id=user_id)

    @staticmethod
    def _defer_tracker_retry(rec: dict, lock: threading.Lock, now: float, abs_id: str,
                             client_key: str, current_pct: float) -> None:
        """Push a failed tracker post's next attempt out on an exponential backoff.

        ``rec`` is the book's cooldown record; it is replaced when progress moves,
        so the backoff only ever holds back re-posting the same position (#468).
        """
        with lock:
            failures = rec.get('failures', 0) + 1
            delay = min(
                _TRACKER_RETRY_BASE_SECONDS * 2 ** min(failures - 1, 16),
                _TRACKER_RETRY_MAX_SECONDS,
            )
            rec['failures'] = failures
            rec['retry_at'] = now + delay
        logger.info(
            f"⏸️ '{abs_id}' {client_key} post failed at {current_pct * 100:.1f}%; "
            f"retrying in {delay / 60:.0f}m (attempt {failures})"
        )

    def _handle_tracker_cooldown(self, book, config, now: float, *, client_key: str,
                                 state_name: str, cooldown_env: str,
                                 cooldown_store_attr: str, cooldown_lock_attr: str,
                                 schedule_followup: bool, allow_reset: bool = False) -> None:
        """Post a write-only tracker's progress on a trailing-edge idle cooldown.

        The tracker is intentionally excluded from the normal
        per-cycle dispatch and driven here instead. While a book keeps progressing the
        timer resets and no write happens; once the book has been idle (no new progress)
        for ``<cooldown_env>`` minutes we post the latest position. Completion (~100%)
        bypasses the cooldown and posts at once. Near-zero progress is never posted
        unless ``allow_reset`` is set, in which case a previously posted position is
        reset to the start. A failed post backs off exponentially instead of being
        retried every cycle; new progress starts a fresh cooldown and attempt.
        """
        EPS = 1e-4
        COMPLETION_THRESHOLD = 0.99
        try:
            client = self.sync_clients.get(client_key)
            if not client or not client.is_configured():
                return

            try:
                cooldown_mins = int(os.environ.get(cooldown_env, '60'))
            except (TypeError, ValueError):
                cooldown_mins = 60

            pcts = [
                cfg.current.get('pct')
                for cfg in config.values()
                if cfg and cfg.current.get('pct') is not None
            ]
            if not pcts:
                return
            current_pct = max(pcts)

            is_completion = current_pct >= COMPLETION_THRESHOLD
            near_zero = not is_completion and current_pct <= 0.01
            if near_zero and not allow_reset:
                return

            abs_id = book.abs_id
            posted = self.database_service.get_state(abs_id, state_name)
            posted_pct = posted.percentage if posted else None
            # An untouched book stays unposted; only a prior post can be reset.
            if near_zero and (posted_pct is None or posted_pct <= 0.01):
                return

            user_id = get_current_user_id()
            cooldown_key = (user_id, abs_id)
            # Resolved lazily (only once the tracker is configured and progress is real)
            # so callers without cooldown state still no-op cleanly.
            cooldown_store = getattr(self, cooldown_store_attr)
            cooldown_lock = getattr(self, cooldown_lock_attr)
            with cooldown_lock:
                rec = cooldown_store.get(cooldown_key)
                if rec is None or abs(current_pct - rec['pct']) > EPS:
                    # Progress moved (or first observation) → (re)start the cooldown.
                    rec = {'pct': current_pct, 'changed_at': now}
                    cooldown_store[cooldown_key] = rec
                changed_at = rec['changed_at']
                retry_at = rec.get('retry_at')

            if posted_pct is not None and abs(current_pct - posted_pct) <= EPS:
                return  # Already in sync with the tracker.
            if (posted_pct is not None and current_pct < posted_pct
                    and self.database_service.get_latest_position_kind(abs_id) == 'restore'):
                return  # Going back in the history is not reading; follow once the reader reads on.

            settled = cooldown_mins <= 0 or (now - changed_at) >= cooldown_mins * 60
            if not (is_completion or settled):
                if schedule_followup:
                    delay = max(0, changed_at + cooldown_mins * 60 - now)
                    if self._schedule_tracker_cooldown_check(
                        abs_id, user_id, current_pct, delay
                    ):
                        logger.debug(
                            f"⏱️ '{abs_id}' {client_key} cooldown check scheduled "
                            f"in {delay:.0f}s"
                        )
                return

            if retry_at is not None and now < retry_at:
                logger.debug(
                    f"⏸️ '{abs_id}' {client_key} post deferred after a failed attempt; "
                    f"retry in {retry_at - now:.0f}s"
                )
                return

            request = UpdateProgressRequest(LocatorResult(percentage=current_pct))
            try:
                result = client.update_progress(book, request)
            except Exception:
                self._defer_tracker_retry(rec, cooldown_lock, now, abs_id, client_key, current_pct)
                raise
            if not (result and result.success):
                self._defer_tracker_retry(rec, cooldown_lock, now, abs_id, client_key, current_pct)
                return
            if getattr(result, 'skipped', False) is True:
                # Nothing was posted, so nothing is recorded: a changed choice posts on a later look.
                with cooldown_lock:
                    rec['retry_at'] = now + _TRACKER_RETRY_BASE_SECONDS
                return

            # Persist the client's metadata too: Hardcover's re-read candidate lives in
            # locator_json and must survive to the next post to ever be confirmed.
            self.database_service.save_state(State(
                abs_id=abs_id,
                client_name=state_name,
                last_updated=now,
                percentage=current_pct,
                **state_metadata_kwargs(result.updated_state),
            ))
            reason = 'completion' if is_completion else f'idle≥{cooldown_mins}m'
            logger.info(
                f"📈 '{abs_id}' {client_key} cooldown post: {current_pct * 100:.1f}% ({reason})"
            )
        except Exception as e:
            logger.warning(f"⚠️ '{getattr(book, 'abs_id', '?')}' {client_key} cooldown handler failed: {e}", exc_info=True)

    def _determine_leader(self, config, book, abs_id, title_snip, *, allow_echo_fallback=False):
        """
        Determines which client should be the leader based on:
        1. Most recent change (delta > threshold)
        2. Furthest progress (fallback)
        3. Cross-format normalization (if needed)
        
        Returns:
            tuple: (leader_client_name, leader_percentage) or (None, None)
        """
        # Build vals from config - only include clients that can be leaders
        vals = {}
        for k, v in config.items():
            client = self.sync_clients[k]
            # A client another service keeps in step with a position BookBridge
            # itself wrote holds no independent evidence of where the reader is —
            # letting it lead would elect our own write-back (see
            # _mark_bookorbit_readalong_mirror). Shrinks the candidate set only.
            if v.current.get('_readalong_mirror'):
                continue
            # No record on that service: its position is a placeholder.
            if v.follower_only:
                continue
            if client.can_be_leader():
                pct = v.current.get('pct')
                if pct is not None:
                    vals[k] = pct

        # Ensure we have at least one potential leader
        if not vals:
            logger.warning(f"⚠️ '{abs_id}' '{title_snip}' No clients available to be leader")
            return None, None

        # Check which clients have changed (delta > minimum threshold)
        # "Most recent change wins" - if only one client changed, it becomes the leader
        # Use hybrid time/percentage logic to filter out phantom API noise
        normalized_positions = self._normalize_for_cross_format_comparison(book, config)
        # Clients whose current position is still the echo of BookBridge's own write.
        # Populated by Guard 3 below; empty when the freshness guards are disabled.
        echo_clients: set[str] = set()
        primary_audio_client = self._get_primary_audio_client_name(book)
        clients_with_delta = {k: v for k, v in vals.items() if self._has_significant_delta(k, config, book)}

        # Suppress raw pct delta when locator-derived position shows no movement from previous state.
        for client_name in list(clients_with_delta.keys()):
            state = config[client_name]
            locator_pct = state.current.get("_locator_pct")
            raw_pct = vals.get(client_name)
            if locator_pct is None or raw_pct is None:
                continue
            if abs(locator_pct - raw_pct) <= 0.01:
                continue

            effective_delta = abs(locator_pct - state.previous_pct)
            if not self._is_significant_pct_delta(effective_delta, book):
                logger.info(
                    f"'{abs_id}' '{title_snip}' Ignoring stale pct delta for '{client_name}' "
                    f"(raw={raw_pct:.4%}, locator={locator_pct:.4%}, prev={state.previous_pct:.4%})"
                )
                vals[client_name] = locator_pct
                clients_with_delta.pop(client_name, None)

        # Freshness guards (rich progress metadata, Phase 2). Both only shrink
        # the candidate set — a guarded client still participates as a follower
        # and in furthest-wins fallbacks — and both no-op without timestamps.
        if self._freshness_guards_enabled():
            # Guard 1 — staleness suppression: the service's own clock says this
            # position hasn't changed since we last persisted it, so the "delta"
            # is a stale value re-surfacing (e.g. a static sibling-hash reading),
            # not fresh movement. Same-clock comparison; skew-free.
            for client_name in list(clients_with_delta.keys()):
                current = config[client_name].current
                fresh_ts = current.get('service_updated_at')
                prev_ts = current.get('_service_prev_updated_at')
                if fresh_ts is None or prev_ts is None:
                    continue
                if fresh_ts <= prev_ts:
                    logger.info(
                        f"⏸️ '{abs_id}' '{title_snip}' Suppressing '{client_name}' delta: "
                        f"service reports no position change since last sync "
                        f"(service_updated_at unchanged at {fresh_ts:.0f})"
                    )
                    clients_with_delta.pop(client_name, None)

            # Guard 2 — rollback veto: a candidate sitting materially BEHIND a
            # peer whose position the service stamped materially NEWER cannot
            # lead (it would roll the true position back). The generous time
            # tolerance absorbs cross-service clock skew; a genuine re-read has
            # a fresh timestamp and passes. Forward movement is never vetoed.
            veto_tolerance = self._rollback_veto_tolerance_seconds()
            regression_margin = getattr(self, "sync_delta_between_clients", 0.005)
            for client_name in list(clients_with_delta.keys()):
                candidate_pct = vals.get(client_name)
                candidate_ts = config[client_name].current.get('service_updated_at')
                if candidate_pct is None or candidate_ts is None:
                    continue
                for other_name, other_pct in vals.items():
                    if other_name == client_name or other_pct is None:
                        continue
                    other_ts = config[other_name].current.get('service_updated_at')
                    if other_ts is None:
                        continue
                    if (other_pct > candidate_pct + regression_margin
                            and (other_ts - candidate_ts) > veto_tolerance):
                        if self._peer_position_is_own_writeback(
                            abs_id, other_name, other_pct, regression_margin,
                            observed_marker=config[other_name].current.get('_position_marker'),
                            title_snip=title_snip,
                            external_write_age=config[other_name].current.get('_kosync_last_put_age_seconds'),
                        ):
                            logger.info(
                                f"🪞 '{abs_id}' '{title_snip}' Rollback veto skipped: "
                                f"'{other_name}' ({other_pct:.2%}) holds BookBridge's own "
                                f"write-back, not user movement — it cannot veto "
                                f"'{client_name}' ({candidate_pct:.2%})"
                            )
                            continue
                        logger.info(
                            f"🛑 '{abs_id}' '{title_snip}' Rollback veto: '{client_name}' "
                            f"({candidate_pct:.2%}) is behind '{other_name}' ({other_pct:.2%}) "
                            f"whose position is {other_ts - candidate_ts:.0f}s newer "
                            f"(> {veto_tolerance:.0f}s tolerance) — not eligible to lead"
                        )
                        clients_with_delta.pop(client_name, None)
                        break

            # Guard 3 - own write-back provenance: BookBridge writes the leader's
            # position to every follower each cycle, so a follower we just wrote to
            # reports our own echo back. That echo is not evidence the user moved, so
            # it may neither be the reason a sync runs nor the source it runs from
            # (#416). The rollback veto already consults this provenance; leader
            # selection did not, and in the same cycle would let the very value it had
            # just dismissed as our write-back go on to lead. Same-value match only:
            # a peer the user actually moved no longer matches what we wrote.
            # A client that reports a position marker (#447) is judged by identity
            # instead: the service's stored marker either still equals the one we
            # wrote (echo) or it doesn't (someone else wrote after us), regardless
            # of how close the two percentages land.
            echo_margin = getattr(self, "sync_delta_between_clients", 0.005)
            for client_name, observed_pct in vals.items():
                client_echo_margin = (
                    1e-9 if self._has_fixed_page_delta(client_name, config[client_name], book)
                    else echo_margin
                )
                if self._peer_position_is_own_writeback(
                    abs_id, client_name, observed_pct, client_echo_margin,
                    observed_marker=config[client_name].current.get('_position_marker'),
                    title_snip=title_snip,
                    external_write_age=config[client_name].current.get('_kosync_last_put_age_seconds'),
                ):
                    echo_clients.add(client_name)
            for client_name in sorted(echo_clients):
                if client_name in clients_with_delta:
                    logger.info(
                        f"🪞 '{abs_id}' '{title_snip}' Ignoring '{client_name}' delta "
                        f"({vals[client_name]:.2%}): it holds BookBridge's own write-back, "
                        f"not user movement"
                    )
                    clients_with_delta.pop(client_name, None)

            # Guard 4 - cross-format scale artifact: an audio timeline and a book-level
            # text percentage express the SAME physical position in different
            # denominators, so their raw percentage spread is permanently non-zero.
            # That standing spread reads as a discrepancy and keeps re-triggering
            # resolution on a book nobody is reading, which is what round-tripped a
            # text position through the audio timeline and rewound the reader (#416).
            # When nothing has genuinely moved and every candidate lands on the same
            # point of the normalized timeline, there is no disagreement to resolve.
            if (not allow_echo_fallback and not clients_with_delta
                    and normalized_positions and len(normalized_positions) > 1):
                candidate_ts = [
                    ts for name, ts in normalized_positions.items()
                    if name in vals and ts is not None
                ]
                if len(candidate_ts) > 1:
                    spread = max(candidate_ts) - min(candidate_ts)
                    deadband = getattr(self, "cross_format_deadband_seconds", 2.0)
                    if spread <= deadband:
                        logger.info(
                            f"🪞 '{abs_id}' '{title_snip}' No leader: no client moved and all "
                            f"positions agree within {spread:.1f}s on the normalized timeline "
                            f"(deadband {deadband:.1f}s) - the raw percentage spread is a "
                            f"cross-format scale artifact, not a discrepancy"
                        )
                        return None, None

        leader = None
        leader_pct = None

        single_delta_low_conf = False
        low_conf_single_delta_client = None
        if len(clients_with_delta) == 1:
            changed_client = list(clients_with_delta.keys())[0]
            changed_source = config[changed_client].current.get("_normalization_source")

            if (
                normalized_positions
                and len(normalized_positions) > 1
                and changed_client != primary_audio_client
            ):
                changed_ts = normalized_positions.get(changed_client)
                other_ts = [
                    ts for name, ts in normalized_positions.items()
                    if name != changed_client and name in vals
                ]

                recent_external_kosync_put = (
                    changed_client.lower() == "kosync"
                    and bool(config[changed_client].current.get("_kosync_recent_external_put"))
                )
                # Recency trusts a PUT that moved on, not one materially behind its peers:
                # a device left open at an old page replays that page after the book was
                # finished elsewhere. Such a rewind falls through to the demotion below and
                # leads only if corroborated, as on the zero-delta path.
                high_conf_peer_ts = [
                    ts for name, ts in normalized_positions.items()
                    if name != changed_client and name in vals and ts is not None
                    and (
                        name == primary_audio_client
                        or config[name].current.get("_normalization_source") != "percent_fallback"
                    )
                ]
                if (
                    recent_external_kosync_put
                    and changed_source == "percent_fallback"
                    and changed_ts is not None
                    and high_conf_peer_ts
                    and changed_ts < max(high_conf_peer_ts) - MATERIAL_ROLLBACK_SECONDS
                ):
                    device = config[changed_client].current.get("_kosync_last_put_device") or "unknown"
                    logger.info(
                        f"🛑 '{abs_id}' '{title_snip}' Not trusting recent external KoSync PUT from "
                        f"'{device}' (source=percent_fallback): uncorroborated rewind "
                        f"{max(high_conf_peer_ts) - changed_ts:.1f}s behind its max peer "
                        f"({changed_ts:.1f}s vs {max(high_conf_peer_ts):.1f}s)"
                    )
                    recent_external_kosync_put = False
                if changed_source == "percent_fallback" and primary_audio_client in vals and recent_external_kosync_put:
                    device = config[changed_client].current.get("_kosync_last_put_device") or "unknown"
                    age = config[changed_client].current.get("_kosync_last_put_age_seconds")
                    age_msg = f", age={age:.1f}s" if isinstance(age, (int, float)) else ""
                    logger.info(
                        f"🔄 '{abs_id}' '{title_snip}' Trusting recent external KoSync PUT from "
                        f"'{device}' despite source=percent_fallback{age_msg}"
                    )
                elif changed_source == "percent_fallback" and primary_audio_client in vals:
                    # Bounded forward-progress backstop. A lone percent_fallback mover is
                    # normally demoted, which lets a stationary audio leader win and roll the
                    # reader's position backward. Keep it as leader only when it is a genuine
                    # forward move that already sits ahead of every peer on the normalized
                    # timeline by more than the deadband. This can never move progress
                    # backward (the mover is already the furthest point); a stale percent that
                    # maps behind/ambiguous still demotes via the else branch.
                    deadband = getattr(self, "cross_format_deadband_seconds", 2.0)
                    moved_forward = vals[changed_client] > config[changed_client].previous_pct
                    ahead_of_peers = (
                        changed_ts is not None
                        and other_ts
                        and changed_ts > max(other_ts) + deadband
                    )
                    if moved_forward and ahead_of_peers:
                        logger.info(
                            f"🛟 '{abs_id}' '{title_snip}' Keeping '{changed_client}' as leader: "
                            f"genuine forward move ahead of stationary peer "
                            f"(source=percent_fallback, {changed_ts:.1f}s vs max peer {max(other_ts):.1f}s)"
                        )
                    else:
                        single_delta_low_conf = True
                        low_conf_single_delta_client = changed_client
                        logger.info(
                            f"🔄 '{abs_id}' '{title_snip}' Ignoring single-client delta from "
                            f"'{changed_client}' (low-confidence source=percent_fallback); evaluating all candidates"
                        )
                elif changed_ts is not None and other_ts:
                    max_other_ts = max(other_ts)
                    NORMALIZED_LEAD_EPSILON_SECONDS = 2.0
                    changed_raw_pct = vals.get(changed_client)
                    changed_locator_pct = config[changed_client].current.get("_locator_pct")
                    has_locator_mismatch = (
                        changed_raw_pct is not None
                        and changed_locator_pct is not None
                        and abs(changed_locator_pct - changed_raw_pct) > 0.01
                    )

                    material_rollback = changed_ts < (max_other_ts - MATERIAL_ROLLBACK_SECONDS)
                    mismatch_not_ahead = has_locator_mismatch and changed_ts <= (max_other_ts + NORMALIZED_LEAD_EPSILON_SECONDS)
                    if material_rollback:
                        self._record_cycle_rewind(abs_id, changed_client, changed_raw_pct, changed_ts, max_other_ts)
                    if material_rollback or mismatch_not_ahead:
                        # A deliberate rewind is indistinguishable from a stale read in
                        # a single sample, so this guard demotes both and furthest-wins
                        # then overwrites the reader's position — issue #215. The trail
                        # supplies the missing evidence: a reader who genuinely went
                        # back keeps reading FROM the new point, so the client emits a
                        # sequence advancing from it, while a stale or echoed report is
                        # one sample that never advances.
                        #
                        # Scoped to `material_rollback` only. `mismatch_not_ahead` is a
                        # raw/locator disagreement, not a claim about the reader having
                        # moved, so corroboration says nothing about it.
                        rewind_trusted = False
                        rewind_evidence = ""
                        if (
                            material_rollback
                            and not mismatch_not_ahead
                            and self._trust_corroborated_rewind_enabled()
                        ):
                            try:
                                rewind_trusted, rewind_evidence = self._rewind_trust(
                                    abs_id, config, changed_client, echo_clients,
                                    primary_audio_client,
                                )
                            except Exception as trust_err:
                                logger.debug(
                                    f"'{abs_id}' Rewind trust evaluation failed: {trust_err}",
                                    exc_info=True,
                                )
                                rewind_trusted = False

                        if rewind_trusted:
                            # Audio clients refuse a backward write unless told this
                            # rewind was approved; the dispatch loop reads it back.
                            config[changed_client].current["_approved_rewind"] = True
                            logger.info(
                                f"↩️ '{abs_id}' '{title_snip}' Keeping '{changed_client}' as leader: "
                                f"corroborated rewind {max_other_ts - changed_ts:.1f}s behind its max peer "
                                f"({changed_ts:.1f}s vs {max_other_ts:.1f}s) — {rewind_evidence}"
                            )
                        else:
                            single_delta_low_conf = True
                            if material_rollback:
                                reason = f"material rollback on normalized timeline (> {MATERIAL_ROLLBACK_SECONDS:.0f}s behind)"
                            else:
                                reason = "raw/locator mismatch and not ahead on normalized timeline"
                            logger.info(
                                f"🔄 '{abs_id}' '{title_snip}' Ignoring single-client delta from "
                                f"'{changed_client}' ({reason}: "
                                f"{changed_ts:.1f}s vs max peer {max_other_ts:.1f}s); evaluating all candidates"
                            )
                            self._shadow_evaluate_rewind(
                                abs_id, title_snip, config, changed_client, "demoted",
                                f"is {max_other_ts - changed_ts:.1f}s behind its max peer "
                                f"({changed_ts:.1f}s vs {max_other_ts:.1f}s)",
                                echo_clients=echo_clients,
                                primary_audio_client=primary_audio_client,
                            )

        if len(clients_with_delta) == 1 and not single_delta_low_conf:
            # Only one client changed - that client is the leader (most recent change wins)
            leader = list(clients_with_delta.keys())[0]
            leader_pct = vals[leader]
            # The mirror image of the demotion above, and the reason it is a HOLD
            # rather than a demotion: unlike the text-client path, this position is
            # not being overwritten by a peer today — it is winning. Demoting it
            # would introduce the exact complaint #215 was opened about, on a path
            # where it does not currently occur. So an uncorroborated backward jump
            # is deferred, never reversed. Evaluated before the "leads at" log so a
            # held cycle never announces a leader it then discards.
            try:
                if self._should_hold_backward_leader(
                    abs_id, title_snip, config, leader, leader_pct, echo_clients,
                    primary_audio_client,
                ):
                    return None, None
            except Exception as hold_err:
                logger.debug(f"'{abs_id}' Backward-leader hold check failed: {hold_err}", exc_info=True)
            logger.info(f"🔄 '{abs_id}' '{title_snip}' {leader} leads at {config[leader].value_formatter(leader_pct)} (only client with change)")
        else:
            # Multiple clients changed or this is a discrepancy resolution
            # Use "furthest wins" logic among changed clients (or all if none changed)
            candidates = vals if single_delta_low_conf else (clients_with_delta if clients_with_delta else vals)

            # Furthest-wins reaches for every client when nothing moved, which is
            # exactly when our own write-back is the furthest value in the system.
            # Drop echoes from the running; if that leaves nobody, nothing in the
            # system has moved since our last write and there is nothing to sync -
            # writing anyway is the rewind (#416).
            if echo_clients:
                genuine_candidates = {
                    name: pct for name, pct in candidates.items() if name not in echo_clients
                }
                if genuine_candidates:
                    if len(genuine_candidates) != len(candidates):
                        excluded = sorted(set(candidates) - set(genuine_candidates))
                        logger.info(
                            f"🪞 '{abs_id}' '{title_snip}' Excluding own write-back "
                            f"candidate(s) {excluded} from leader selection"
                        )
                    candidates = genuine_candidates
                else:
                    if not allow_echo_fallback:
                        logger.info(
                            f"🪞 '{abs_id}' '{title_snip}' No leader: every candidate holds "
                            f"BookBridge's own write-back, not user movement - nothing to sync"
                        )
                        return None, None
                    logger.info(
                        f"🪞 '{abs_id}' '{title_snip}' Using an echoed peer only to initialize the sent Kindle"
                    )
            
            # For cross-format sync (audiobook vs ebook), use normalized timestamps
            if normalized_positions and len(normalized_positions) > 1:
                # Filter normalized positions to only include candidates
                normalized_candidates = {k: v for k, v in normalized_positions.items() if k in candidates}
                if normalized_candidates:
                    recent_external_kosync = next(
                        (
                            name for name in normalized_candidates
                            if name.lower() == "kosync"
                            and bool(config[name].current.get("_kosync_recent_external_put"))
                        ),
                        None,
                    )
                    # A KoSync-originated rewind never reaches the single-delta guard
                    # above: the PUT handler writes State before the cycle runs, so the
                    # client arrives with delta=0 ("the triggering read already wrote
                    # State") and lands here instead, where furthest-on-the-timeline
                    # wins and drags the reader forward again. Observed live on #215.
                    # So the same corroboration test is applied here: a candidate that
                    # is materially behind its peers but whose trail shows the reader
                    # moving on from that point is the leader, not the overtaker.
                    corroborated_rewind = None
                    if self._trust_corroborated_rewind_enabled() and len(normalized_candidates) > 1:
                        for candidate_name, candidate_ts in normalized_candidates.items():
                            peer_ts = [
                                ts for name, ts in normalized_candidates.items()
                                if name != candidate_name and ts is not None
                            ]
                            if candidate_ts is None or not peer_ts:
                                continue
                            if candidate_ts >= max(peer_ts) - MATERIAL_ROLLBACK_SECONDS:
                                continue
                            try:
                                self._anchor_rewind(abs_id, candidate_name, max(
                                    ts for name, ts in normalized_positions.items()
                                    if name != candidate_name and name in vals and ts is not None))
                                trusted, evidence = self._rewind_trust(
                                    abs_id, config, candidate_name, echo_clients,
                                    primary_audio_client,
                                )
                            except Exception as trust_err:
                                logger.debug(
                                    f"'{abs_id}' Rewind trust evaluation failed for "
                                    f"'{candidate_name}': {trust_err}", exc_info=True
                                )
                                continue
                            if trusted:
                                corroborated_rewind = (candidate_name, candidate_ts, max(peer_ts), evidence)
                                break

                    high_conf_normalized_candidates = {}
                    for candidate_name, candidate_ts in normalized_candidates.items():
                        candidate_source = config[candidate_name].current.get("_normalization_source")
                        if candidate_name == primary_audio_client or candidate_source != "percent_fallback":
                            high_conf_normalized_candidates[candidate_name] = candidate_ts
                    # The hatch is for a reader that moved on. A PUT materially behind its
                    # peers is a rewind, and a rewind leads only when corroborated (above):
                    # trusted on recency alone, a device replaying an old position
                    # un-finished a finished book.
                    if recent_external_kosync and not corroborated_rewind:
                        kosync_ts = normalized_candidates[recent_external_kosync]
                        peer_ts = [
                            ts for name, ts in high_conf_normalized_candidates.items()
                            if name != recent_external_kosync and ts is not None
                        ]
                        if kosync_ts is not None and peer_ts and kosync_ts < max(peer_ts) - MATERIAL_ROLLBACK_SECONDS:
                            device = (
                                config[recent_external_kosync].current.get("_kosync_last_put_device")
                                or "unknown"
                            )
                            logger.info(
                                f"🛑 '{abs_id}' '{title_snip}' Not trusting recent external KoSync PUT from "
                                f"'{device}': uncorroborated rewind {max(peer_ts) - kosync_ts:.1f}s behind its "
                                f"max peer ({kosync_ts:.1f}s vs {max(peer_ts):.1f}s) during zero-delta "
                                f"discrepancy resolution — a rewind leads only once the reader moves on from it"
                            )
                            recent_external_kosync = None
                    if corroborated_rewind:
                        rewind_name, rewind_ts, rewind_peer_ts, rewind_evidence = corroborated_rewind
                        selected_normalized_candidates = {rewind_name: rewind_ts}
                        config[rewind_name].current["_approved_rewind"] = True
                        logger.info(
                            f"↩️ '{abs_id}' '{title_snip}' Keeping '{rewind_name}' as leader: "
                            f"corroborated rewind {rewind_peer_ts - rewind_ts:.1f}s behind its max peer "
                            f"({rewind_ts:.1f}s vs {rewind_peer_ts:.1f}s) during zero-delta "
                            f"discrepancy resolution — {rewind_evidence}"
                        )
                    elif recent_external_kosync:
                        selected_normalized_candidates = {
                            recent_external_kosync: normalized_candidates[recent_external_kosync]
                        }
                        device = (
                            config[recent_external_kosync].current.get("_kosync_last_put_device")
                            or "unknown"
                        )
                        logger.info(
                            f"🔄 '{abs_id}' '{title_snip}' Trusting recent external KoSync PUT from "
                            f"'{device}' during zero-delta discrepancy resolution"
                        )
                    else:
                        selected_normalized_candidates = (
                            high_conf_normalized_candidates
                            if high_conf_normalized_candidates
                            else normalized_candidates
                        )
                        if (
                            high_conf_normalized_candidates
                            and len(high_conf_normalized_candidates) != len(normalized_candidates)
                        ):
                            logger.debug(
                                f"'{abs_id}' '{title_snip}' Demoting percent_fallback candidates during normalized leader selection"
                            )

                    leader = max(selected_normalized_candidates, key=selected_normalized_candidates.get)
                    leader_ts = selected_normalized_candidates[leader]
                    if leader != primary_audio_client and primary_audio_client in selected_normalized_candidates:
                        abs_ts = selected_normalized_candidates[primary_audio_client]
                        ts_delta = leader_ts - abs_ts
                        if ts_delta <= getattr(self, "cross_format_deadband_seconds", 2.0):
                            logger.debug(
                                f"'{abs_id}' '{title_snip}' Deadband prevents cross-format switch: "
                                f"candidate={leader} ts={leader_ts:.1f}s abs_ts={abs_ts:.1f}s delta={ts_delta:.2f}s"
                            )
                            leader = primary_audio_client
                            leader_ts = abs_ts

                    # Guardrail: avoid destructive 0% resets on first-progress bootstrap.
                    # If primary audio is still at/near 0 but we have a non-zero single-client
                    # low-confidence update, prefer that non-zero candidate over forcing a reset.
                    if (
                        low_conf_single_delta_client
                        and leader == primary_audio_client
                        and primary_audio_client in vals
                    ):
                        primary_pct = float(vals.get(primary_audio_client) or 0.0)
                        candidate_pct = float(vals.get(low_conf_single_delta_client) or 0.0)
                        candidate_ts = normalized_positions.get(low_conf_single_delta_client)
                        if primary_pct <= 0.001 and candidate_pct >= 0.005:
                            deadband_s = getattr(self, "cross_format_deadband_seconds", 2.0)
                            if candidate_ts is None or candidate_ts > deadband_s:
                                leader = low_conf_single_delta_client
                                leader_ts = normalized_positions.get(leader, leader_ts)
                                logger.warning(
                                    f"⚠️ '{abs_id}' '{title_snip}' Guardrail: promoting "
                                    f"'{low_conf_single_delta_client}' ({candidate_pct:.2%}, source=percent_fallback) "
                                    f"over primary audio 0% to prevent destructive reset"
                                )

                    leader_pct = vals[leader]
                    locator_pct = config[leader].current.get("_locator_pct")
                    if locator_pct is not None and abs(locator_pct - leader_pct) > 0.01:
                        logger.debug(
                            f"'{abs_id}' '{title_snip}' Adjusting {leader} pct from {leader_pct:.4%} "
                            f"to locator-derived {locator_pct:.4%} for sync consistency"
                        )
                        leader_pct = locator_pct
                        config[leader].current['pct'] = leader_pct
                    leader_source = config[leader].current.get(
                        "_normalization_source",
                        primary_audio_client.lower() if primary_audio_client else "audio",
                    )
                    logger.info(
                        f"🔄 '{abs_id}' '{title_snip}' {leader} leads at "
                        f"{config[leader].value_formatter(leader_pct)} "
                        f"(normalized: {leader_ts:.1f}s, source={leader_source})"
                    )
                else:
                    # Fallback to percentage-based comparison among candidates
                    leader = max(candidates, key=candidates.get)
                    leader_pct = vals[leader]
                    logger.info(f"🔄 '{abs_id}' '{title_snip}' {leader} leads at {config[leader].value_formatter(leader_pct)} (furthest progress, no normalized candidates)")
            else:
                # Same-format sync or normalization failed - use raw percentages
                leader = max(candidates, key=candidates.get)
                leader_pct = vals[leader]
                logger.info(f"🔄 '{abs_id}' '{title_snip}' {leader} leads at {config[leader].value_formatter(leader_pct)} (furthest progress, same-format comparison)")
                
        return leader, leader_pct

    @staticmethod
    def _locator_collapsed_to_start(locator, leader_pct, epsilon: float = 0.005) -> bool:
        """True when a resolved locator points at the very start of the book (0%)
        even though the leader is materially ahead — i.e. the locator/XPath
        resolution failed and silently fell through to char 0 (a no-longer-resolving
        KoSync XPath, or an out-of-range alignment timestamp mapping back to the
        start). Pushing that 0% to the other clients would wipe real progress, so
        the caller should skip the cross-client write. A genuine "reset to start"
        keeps leader_pct near 0 and returns False."""
        if locator is None or leader_pct is None:
            return False
        pct = locator.percentage
        if pct is None:
            return False
        return pct <= epsilon < leader_pct

    @staticmethod
    def _locator_collapsed_to_end(locator, leader_pct, epsilon: float = 0.005,
                                  min_gap: float = 0.05) -> bool:
        """True when a resolved locator points at the very end of the book (100%)
        even though the leader is materially behind — the mirror of
        ``_locator_collapsed_to_start``. An alignment map that runs off the end of
        the text, or a text match that lands in the trailing matter, resolves to
        ~100% and silently marks every other client finished (issue #358).

        ``min_gap`` keeps a genuine finish working: a leader at/near completion is
        expected to resolve to ~100%, and ABS's own ``isFinished`` flag reports
        leader_pct 1.0, so only a materially-behind leader trips the guard."""
        if locator is None or leader_pct is None:
            return False
        pct = locator.percentage
        if pct is None:
            return False
        return pct >= 1.0 - epsilon and leader_pct < pct - min_gap

    def _hydrate_cfi_locator(self, locator: LocatorResult, epub, abs_id, title_snip,
                             leader: str, leader_pct, leader_formatter) -> Optional[LocatorResult]:
        """Re-express a percentage-only locator as a real position in the target EPUB.

        Text matching is the primary path; when it misses, the cross-client locator
        falls back to a bare percentage that carries no cfi/href/chapter_progress.
        Locator-driven clients cannot act on that: ABSEbook rejects it outright, and
        BookOrbit/Grimmory/CWA all back a Kobo reading state, where a position only
        moves the device if it arrives as a KoboSpan — which those services derive
        from the CFI we send them. Handed a percentage alone they store a number the
        device ignores, so it reopens at its own bookmark and pushes it back (#364).

        This does not make the position more accurate; it is the same percentage
        expressed in a form the receiver can act on instead of discarded structure.

        Returns the hydrated locator, or None when the offset cannot be round-tripped
        to within tolerance of its target or the resolution collapsed to start-of-book.

        The round trip is judged in CHARACTERS here, deliberately, unlike
        `_validate_and_stabilize_locator`. This locator reaches only
        `_CFI_DEPENDENT_CLIENTS` — every one of them an ebook reader that navigates
        by text position and none of them re-deriving an audio timestamp from it —
        so audio time has no standing to refuse it, and the only fallback on refusal
        is the bare percentage the device ignores (#364). Audio-time vetoes belong on
        the path where audio followers actually consume the locator.
        """
        if is_cbz_filename(epub):
            return None

        if not epub or str(epub).startswith("storyteller_") or locator.percentage is None:
            return None
        try:
            _full_text, total_len = self._get_cached_ebook_text(epub)
            if not total_len:
                return None

            target_offset = locator.match_index
            if target_offset is None:
                target_offset = int(locator.percentage * total_len)
            target_offset = max(0, min(int(target_offset), total_len - 1))

            hydrated = self.ebook_parser.get_locator_from_char_offset(epub, target_offset)
            if not hydrated or not hydrated.cfi:
                return None
            hydrated.percentage = locator.percentage

            # Round-trip the derived CFI back to an offset: a locator that does not
            # resolve to where it was built from is worse than no locator at all.
            cfi_offset = self.ebook_parser.resolve_cfi_to_index(epub, hydrated.cfi)
            if cfi_offset is None or abs(int(cfi_offset) - target_offset) / total_len > 0.01:
                return None

            if self._locator_collapsed_to_start(
                LocatorResult(percentage=cfi_offset / total_len), locator.percentage
            ):
                logger.info(
                    f"🕳️ '{abs_id}' '{title_snip}' Collapse guard: blocked hydrated "
                    f"CFI for leader '{leader}' at {leader_formatter(leader_pct)} — roundtrip "
                    f"resolution collapsed to start-of-book (~0%); keeping percentage-based locator"
                )
                return None

            logger.debug(
                f"'{abs_id}' '{title_snip}' Hydrated missing CFI for leader '{leader}' "
                f"at offset {target_offset} (roundtrip={cfi_offset})"
            )
            return hydrated
        except Exception as exc:
            logger.debug(
                f"'{abs_id}' '{title_snip}' CFI hydration failed: {exc}", exc_info=True
            )
            return None

    @staticmethod
    def _fixed_page_locator_from_state(client, state, percentage) -> LocatorResult:
        """Build a first-class page locator only for clients that support it."""
        try:
            supports_pages = client.supports_fixed_page_progress() is True
        except (AttributeError, TypeError):
            supports_pages = False
        page = coerce_page(state.current.get("page")) if supports_pages else None
        return LocatorResult(percentage=percentage, page=page)

    @staticmethod
    def _sync_result_was_applied(result) -> bool:
        """Return True only when a successful result represents a real remote write.

        This answers the question: "Did a real remote write happen?" — it governs
        whether we may stamp own-write provenance and whether we may claim a
        completion was propagated. A skip answers NO.

        This is NOT the right question to ask before persisting an observed state.
        """
        if not result or not getattr(result, 'success', False):
            return False
        # Identity comparison against True is deliberate:
        # - Real SyncResult objects always have a real bool 'skipped' field.
        # - unittest.mock.Mock auto-creates a truthy child Mock for any attribute
        #   access; 'skipped' would be a Mock, not the boolean True. An identity
        #   check (is True) correctly rejects that, preserving the pre-existing
        #   behavior where a bare Mock is treated as applied (not skipped).
        return getattr(result, 'skipped', False) is not True

    def _record_bridge_write(self, client_name: str, abs_id: str, result) -> None:
        """Record that BookBridge itself produced this client's current position.

        A later cycle reads this client back and sees a freshly stamped position;
        the write-tracker entry (client, book, written percentage, and — when the
        client supplies one — its opaque position marker, #447) is how it tells
        the echo of our own write from genuine user movement. The percentage
        comes from the client's own axis via SyncResult.updated_state['pct'], so
        audio and ebook clients each record a value comparable with what they
        will report next. The position marker comes from
        SyncResult.updated_state['_position_marker'] and is None when the client
        did not supply one."""
        try:
            if not self._sync_result_was_applied(result):
                return
            updated_state = getattr(result, 'updated_state', None)
            pct = updated_state.get('pct') if isinstance(updated_state, dict) else None
            if isinstance(pct, bool) or not isinstance(pct, (int, float)):
                pct = None
            marker = updated_state.get('_position_marker') if isinstance(updated_state, dict) else None
            from src.services.write_tracker import record_write
            record_write(client_name, abs_id, pct, marker=marker)
        except Exception as e:
            logger.debug(
                f"Could not record own-write marker for '{client_name}'/'{abs_id}': {e}",
                exc_info=True,
            )

    def _persist_state_snapshot(self, book, client_name: str, state_current: dict, current_time: float) -> None:
        """Save a single client's current position to the DB without running a
        cross-client sync. Used to record a leader's own (unchanged) value so a
        static/stale source — e.g. a manual-link sibling-hash resolution that never
        receives a new PUT — is not re-detected as a fresh change every cycle."""
        try:
            self.database_service.save_state(State(
                abs_id=book.abs_id,
                client_name=client_name.lower(),
                last_updated=current_time,
                percentage=state_current.get('pct'),
                timestamp=state_current.get('ts'),
                xpath=state_current.get('xpath'),
                cfi=state_current.get('cfi'),
                **state_metadata_kwargs(state_current),
            ))
        except Exception as e:
            logger.debug(f"Could not persist state snapshot for '{client_name}': {e}")

    def _user_may_sync(self, user_id: int) -> bool:
        """False for a disabled or deleted account; a failed lookup lets the cycle run."""
        try:
            user = self.database_service.get_user(user_id)
        except Exception as e:
            logger.debug("Could not check account %s before syncing: %s", user_id, e, exc_info=True)
            return True
        if user is not None and getattr(user, "active", 1):
            return True
        logger.info("⏸️ Skipping sync for user %s: account is disabled or deleted", user_id)
        return False

    def sync_cycle(self, target_abs_id=None, user_id=None, sessions_only: bool = False, wait_for_lock: bool = False):
        """
        Run a sync cycle.

        Args:
            target_abs_id: If provided, only sync this specific book (Instant Sync trigger).
                           Otherwise, sync all active books using bulk-poll optimization.
            user_id: Multi-user — run the cycle for this user, using their own
                     client bundle and scoping state/progress to them. When None,
                     runs as the default (single-user/admin) exactly as before.
            sessions_only: Deliver buffered sessions using the same user context and lock.
        """
        if user_id is not None and not self._user_may_sync(user_id):
            return

        # Per-user context: only when an explicit user + a registry are present,
        # so the default cycle is byte-for-byte unchanged.
        clients_token = None
        bundle_token = None
        library_token = None
        user_token = None
        creds_token = None
        if user_id is not None and self.user_client_registry is not None:
            try:
                bundle = self.user_client_registry.get_clients(user_id)
                configured = {
                    name: client for name, client in bundle.sync_clients.items()
                    if client.is_configured()
                }
                clients_token = _sync_clients_override.set(configured)
                bundle_token = _client_bundle_override.set(bundle)
                library_token = _library_service_override.set(getattr(bundle, "library_service", None))
                user_token = set_current_user_id(user_id)
                creds_token = set_current_user_credentials(bundle.credentials)
                logger.debug("🔄 Sync cycle scoped to user_id=%s (%d clients)", user_id, len(configured))
            except Exception as e:
                logger.error("Failed to set up per-user sync context for user %s: %s", user_id, e, exc_info=True)
                return

        try:
            # Prevent race condition: If daemon is running, skip. If Instant Sync, wait.
            acquired = False
            if target_abs_id or wait_for_lock:
                 # Instant Sync waits up to 10s (a timeout is queued); a reconnect catch-up has
                 # no queue entry, so it waits out a long cycle instead of being dropped.
                 lock_wait_t0 = time.monotonic()
                 acquired = self._sync_lock.acquire(timeout=10 if target_abs_id else 900)
                 lock_wait = time.monotonic() - lock_wait_t0
                 if not acquired:
                     if target_abs_id:
                         self._queue_pending_sync(target_abs_id, user_id=user_id)
                         logger.warning(f"⚠️ Sync lock timeout for '{target_abs_id}' after {lock_wait:.1f}s - queued follow-up sync")
                     else:
                         logger.warning(f"⚠️ Sync lock timeout for catch-up sync after {lock_wait:.1f}s")
                     return
                 if lock_wait > 1.0:
                     label = f"Instant sync for '{target_abs_id}'" if target_abs_id else "Catch-up sync"
                     logger.info(f"⏳ {label} waited {lock_wait:.1f}s for the sync lock")
            else:
                 # Daemon: Non-blocking attempt
                 acquired = self._sync_lock.acquire(blocking=False)
                 if not acquired:
                     logger.debug("Sync cycle skipped - another cycle is running")
                     return

            try:
                if sessions_only:
                    self._flush_reading_sessions()
                else:
                    self._sync_cycle_internal(target_abs_id)
            except Exception as e:
                logger.error(f"❌ Sync cycle internal error: {e}", exc_info=True)
            finally:
                self._sync_lock.release()
                self._dispatch_pending_syncs()
                for cb in self._post_cycle_callbacks:
                    try:
                        cb()
                    except Exception as cb_err:
                        logger.debug("Post-cycle callback error: %s", cb_err)
        finally:
            if clients_token is not None:
                _sync_clients_override.reset(clients_token)
            if bundle_token is not None:
                _client_bundle_override.reset(bundle_token)
            if library_token is not None:
                _library_service_override.reset(library_token)
            if user_token is not None:
                reset_current_user_id(user_token)
            if creds_token is not None:
                reset_current_user_credentials(creds_token)

    def flush_reading_sessions_for_all_users(self) -> None:
        """Scheduler maintenance; close locally for all owners, deliver as active users."""
        if not self._sync_lock.acquire(blocking=False):
            return
        try:
            now = time.time()
            self.database_service.close_reading_sessions(
                now, effective_session_gap_seconds(), all_users=True,
            )
            self.database_service.purge_delivered_reading_sessions(now)
            users = self.database_service.list_users()
            get_persistent_condition_logger().resolve(
                logger, "reading-session-maintenance", "Reading session maintenance resumed",
            )
        except Exception as exc:
            get_persistent_condition_logger().warn(
                logger, "reading-session-maintenance", "Reading session maintenance failed: %s", exc, exc_info=True,
            )
            return
        finally:
            self._sync_lock.release()
        # Never turn the storage-only sentinel 0 into a registry lookup. Once
        # accounts exist, orphan/default-scope remote rows remain pending.
        if not users:
            self.sync_cycle(sessions_only=True)
        elif self.user_client_registry is not None:
            for user in users:
                if user.active:
                    self.sync_cycle(user_id=user.id, sessions_only=True)

    def _active_sync_users(self):
        """Active users that have at least one configured client. Returns [] when
        multi-user isn't wired (registry/db missing) so callers fall back to the
        single default cycle, and None when listing users failed so callers skip
        the cycle instead of widening it to the global scope."""
        registry = self.user_client_registry
        db = self.database_service
        if registry is None or db is None or not hasattr(db, "list_users"):
            return []
        try:
            users = [u for u in db.list_users() if getattr(u, "active", 1)]
        except Exception as e:
            logger.warning("Could not list users for multi-user sync: %s", e, exc_info=True)
            return None
        eligible = []
        for user in users:
            try:
                bundle = registry.get_clients(user.id)
                has_sync = any(c.is_configured() for c in bundle.sync_clients.values())
                acquisition = getattr(self, 'acquisition_service', None)
                if has_sync or (acquisition is not None and acquisition.has_work(user.id)):
                    eligible.append(user)
            except Exception as e:
                logger.warning("Skipping user %s (client build failed): %s", getattr(user, "id", None), e, exc_info=True)
        return eligible

    def run_sync_for_all_users(self, target_abs_id=None, wait_for_lock: bool = False):
        """Run a sync cycle for every eligible user (shared catalog, per-user
        progress/clients). Falls back to one default cycle when multi-user isn't
        available, preserving single-user behavior."""
        users = self._active_sync_users()
        if users is None:
            return
        if not users:
            self.sync_cycle(target_abs_id=target_abs_id, wait_for_lock=wait_for_lock)
            return
        for user in users:
            try:
                self.sync_cycle(target_abs_id=target_abs_id, user_id=user.id, wait_for_lock=wait_for_lock)
            except Exception as e:
                logger.error("Sync cycle failed for user %s: %s", getattr(user, "id", None), e, exc_info=True)

    def _refresh_acquisition_requests(self, user_id: int, force: bool = False) -> None:
        """Check one user's BookOrbit and Shelfmark book requests with their own clients; never raises.

        Makes no HTTP call unless the database shows a request that needs checking or
        the reader has opted in to adopting their BookOrbit requests and a scan is due.
        ``force`` skips the per-request 30 s spacing (BookOrbit announced a change).
        """
        acquisition = getattr(self, 'acquisition_service', None)
        registry = getattr(self, 'user_client_registry', None)
        if acquisition is None or registry is None:
            return
        user_token = credentials_token = None
        try:
            if not acquisition.has_work(user_id, force=force):
                return
            bundle = registry.get_clients(user_id)
            client, shelfmark = (
                found if found is not None and found.is_configured() else None
                for found in (getattr(bundle, 'bookorbit_client', None), getattr(bundle, 'shelfmark_client', None))
            )
            # Durable jobs with already-owned halves can pair without either
            # acquisition provider, using the reader's ordinary library clients.
            if client is None and shelfmark is None and not acquisition.has_work(user_id, force=force):
                return
            user_token = set_current_user_id(user_id)
            credentials_token = set_current_user_credentials(getattr(bundle, 'credentials', None))
            acquisition.refresh_user(user_id, client, shelfmark, library_clients=bundle, force=force)
        except Exception:
            logger.warning("Acquisition check failed for user %s", user_id, exc_info=True)
        finally:
            if credentials_token is not None:
                reset_current_user_credentials(credentials_token)
            if user_token is not None:
                reset_current_user_id(user_token)

    def _filter_books_for_current_user(self, books, bulk_states_per_client=None):
        """Limit a per-user cycle to the books this user has matched/claimed.

        The catalog is shared and the admin's ABS token can SEE other users'
        libraries, so ABS access alone is NOT isolation — the user↔book link is.
        Requiring the link here is what stops one user's reading (or a state that
        got mis-attributed to the wrong account, e.g. a device authenticating as
        the admin) from being pushed to another user's ABS / StoryGraph /
        Hardcover. A state row without a link is treated as mis-attribution and
        skipped. ABS audiobooks are additionally checked against the user's token.
        """
        user_id = get_current_user_id()
        if user_id is None:
            return list(books or [])

        abs_sync_client = (self.sync_clients or {}).get("ABS")
        abs_client = getattr(abs_sync_client, "abs_client", None)
        abs_configured = bool(
            abs_client and getattr(abs_client, "is_configured", lambda: False)()
        )
        # This cycle's GET /api/me showed the user can access every library item
        abs_bulk = (bulk_states_per_client or {}).get("ABS")
        abs_sees_all = abs_bulk is not None and getattr(abs_bulk, "can_access_all_items", False) is True
        abs_bulk = abs_bulk or {}
        abs_item_ids = None
        abs_bulk_ids = set(abs_bulk.keys()) if isinstance(abs_bulk, dict) else set()

        # Primary ownership gate: only the books this user claimed (linked).
        try:
            linked_abs_ids = self.database_service.get_linked_abs_ids(user_id)
        except Exception as exc:
            logger.warning(
                "Skipping all books for user_id=%s: ownership check failed: %s",
                user_id,
                exc,
                exc_info=True,
            )
            for book in books or []:
                logger.warning(
                    "Skipping '%s' for user_id=%s: ownership check failed: %s",
                    getattr(book, "abs_id", None),
                    user_id,
                    exc,
                    exc_info=True,
                )
            linked_abs_ids = set()

        visible = []
        for book in books or []:
            abs_id = getattr(book, "abs_id", None)

            if abs_id not in linked_abs_ids:
                logger.debug(
                    "Skipping '%s' for user_id=%s: not linked to this user", abs_id, user_id
                )
                continue

            uses_abs_audio = (
                getattr(book, "sync_mode", "audiobook") != "ebook_only"
                and self._get_audio_source_name(book) == "ABS"
            )
            if not uses_abs_audio:
                visible.append(book)
                continue

            if not abs_configured:
                visible.append(book)
                continue

            if abs_id in abs_bulk_ids:
                visible.append(book)
                continue

            # With access to every item, a listed item is accessible (one cached listing, not a request per
            # book); a miss may be a new item, so it is checked on its own below.
            missing_key = f"abs-item-not-listed:{user_id}:{abs_id}"
            if abs_sees_all and abs_item_ids is None:
                abs_item_ids = abs_client.get_all_item_ids()
                abs_sees_all = abs_item_ids is not None  # listing failed: check each book
            if abs_sees_all and abs_id in abs_item_ids:
                get_persistent_condition_logger().resolve(
                    logger, missing_key, "✅ ABS: Item '%s' is back in the library listing", abs_id
                )
                visible.append(book)
                continue

            try:
                if abs_client.get_item_details(abs_id):
                    get_persistent_condition_logger().resolve(
                        logger, missing_key, "✅ ABS: Item '%s' is back in the library listing", abs_id
                    )
                    visible.append(book)
                elif abs_sees_all:
                    get_persistent_condition_logger().warn(
                        logger, missing_key,
                        "⚠️ ABS: Skipping item '%s' for user_id=%s: not in the library listing", abs_id, user_id,
                    )
                else:
                    logger.debug(
                        "Skipping ABS item '%s' for user_id=%s: item is not accessible to this ABS token",
                        abs_id,
                        user_id,
                    )
            except Exception as exc:
                # Transient ABS error (timeout/5xx) — the ownership link already
                # passed, so keep the book rather than silently dropping a real
                # update the user just made. Fail-open is isolation-safe here
                # because the user↔book link, not the token check, is the gate.
                logger.debug(
                    "Keeping ABS item '%s' for user_id=%s despite access-check error: %s",
                    abs_id,
                    user_id,
                    exc,
                )
                visible.append(book)

        return visible

    def _sync_cycle_internal(self, target_abs_id=None):
        # One state-fetch pool per cycle, sized so each book still fetches all its clients at once.
        state_fetch_pool = ThreadPoolExecutor(max_workers=max(1, len(self.sync_clients)))
        try:
            self._run_sync_cycle(target_abs_id, state_fetch_pool)
        finally:
            state_fetch_pool.shutdown()

    def _run_sync_cycle(self, target_abs_id, state_fetch_pool: ThreadPoolExecutor) -> None:
        self._flush_reading_sessions()
        # Clear caches at start of cycle
        self._sync_cycle_ebook_cache.clear()
        self._sync_cycle_local_epub_cache.clear()
        clear_fixed_page_cache = getattr(
            getattr(self, "ebook_parser", None), "clear_fixed_page_count_cache", None
        )
        if callable(clear_fixed_page_cache):
            clear_fixed_page_cache()
        self._storyteller_epub_ensure_attempted.clear()
        storyteller_client = self.sync_clients.get('Storyteller')
        if storyteller_client and hasattr(storyteller_client, 'storyteller_client'):
            if hasattr(storyteller_client.storyteller_client, 'clear_cache'):
                storyteller_client.storyteller_client.clear_cache()
                
        # Refresh Library Metadata (Grimmory) — throttle to once per 15 minutes
        library_service = self.active_library_service
        if library_service and (time.time() - self._last_library_sync > 900):
            library_service.sync_library_books()
            self._last_library_sync = time.time()

        # "Up Next" shelf watch (Grimmory + BookOrbit) — runs only in global poll
        # mode and only on full cycles (not Instant Sync). Custom mode runs the
        # check from ClientPoller instead so we don't double-fire.
        # getattr handles older tests that build SyncManager via __new__ and skip __init__.
        shelf_watchers = getattr(self, 'shelf_watch_services', None)
        if shelf_watchers is None:
            legacy = getattr(self, 'shelf_watch_service', None)
            shelf_watchers = [legacy] if legacy else []
        if not target_abs_id:
            # Per-user shelf-watch: use the current cycle's user context when
            # available, so each user's shelves/clients are used and their
            # BookOrbit links are stored.  When no ambient user context exists
            # and a registry is available, iterate once per active user so each
            # user's library is processed independently.
            shelf_user_id = None
            try:
                from src.utils.user_context import get_current_user_id as _get_uid
                shelf_user_id = _get_uid()
            except Exception:
                pass

            registry = getattr(self, 'user_client_registry', None)
            db = getattr(self, 'database_service', None)
            if shelf_user_id is not None:
                # Caller already scoped — one pass with the ambient user.
                user_ids_to_watch = [shelf_user_id]
            elif registry is not None and hasattr(db, 'list_users'):
                try:
                    user_ids_to_watch = [u.id for u in db.list_users()
                                         if getattr(u, 'active', 1)]
                except Exception:
                    user_ids_to_watch = []
                else:
                    if not user_ids_to_watch:
                        user_ids_to_watch = [None]
            else:
                # Legacy single-user / no-registry mode.
                user_ids_to_watch = [None]

            for shelf_user in user_ids_to_watch:
                for shelf_watch in shelf_watchers:
                    try:
                        # Each watcher gates on its own source's poll mode.
                        runs_global = getattr(shelf_watch, 'runs_in_global_cycle', None)
                        if runs_global is not None and not runs_global():
                            continue
                        if runs_global is None and os.environ.get('BOOKLORE_POLL_MODE', 'global').lower() != 'global':
                            continue
                        shelf_watch.process_watch_shelf(user_id=shelf_user)
                    except Exception as e:
                        logger.warning(f"Shelf-watch run failed: {e}", exc_info=True)

            for acquisition_user in user_ids_to_watch:
                if acquisition_user is not None:
                    self._refresh_acquisition_requests(acquisition_user)

        # Optimization: Pre-fetch bulk data from all clients that support it
        # Only do this if we are in a full cycle (target_abs_id is None)
        bulk_states_per_client = {}
        # Taken before the bulk reads: a book written after this point is re-read
        # individually, since every cycle-start read is minutes old by its turn.
        snapshot_seq = None if target_abs_id else self.database_service.progress_write_seq()

        if not target_abs_id:
            for client_name, client in self.sync_clients.items():
                bulk_key = f"bulk-fetch:{get_current_user_id()}:{client_name}"
                try:
                    bulk_data = client.fetch_bulk_state()
                except Exception as exc:
                    get_persistent_condition_logger().warn(
                        logger, bulk_key,
                        "⚠️ Bulk state fetch failed for '%s'; reading its books individually this cycle: %s",
                        client_name, exc, exc_info=True,
                    )
                    bulk_data = None
                else:
                    get_persistent_condition_logger().resolve(
                        logger, bulk_key, "Bulk state fetch for '%s' recovered", client_name,
                    )
                # None = the read failed; any dict, even an empty one, is a successful read
                if bulk_data is not None:
                    bulk_states_per_client[client_name] = bulk_data
                    logger.debug(f"📊 Pre-fetched bulk state for {client_name}")

        # Get active books directly from database service, then apply the
        # per-user access filter after bulk prefetch gives us cheap ABS hints.
        active_books = []
        if target_abs_id:
            logger.info(f"⚡ Instant Sync triggered for '{target_abs_id}'")
            book = self.database_service.get_book(target_abs_id)
            if book and book.status == 'active':
                active_books = [book]
        else:
            active_books = self.database_service.get_books_by_status('active')

        active_books = self._filter_books_for_current_user(active_books, bulk_states_per_client)

        orbit_client = getattr(self.sync_clients.get('BookOrbit'), 'client', None)
        if orbit_client is not None and get_current_user_id() is not None:
            try:
                adopt_shared_bookorbit_links(self.database_service, orbit_client, get_current_user_id(), active_books)
            except Exception:
                logger.warning("BookOrbit shared-link check failed", exc_info=True)

        blocked_recovery_ids = set()
        for candidate in self._ebook_input_recovery_candidates():
            if not isinstance(candidate, dict):
                continue
            candidate_book = candidate.get("book")
            if not candidate_book:
                continue
            stage = getattr(candidate.get("job"), "stage", None)
            if (
                str(getattr(candidate_book, "ebook_filename", "") or "").lower().endswith(".pdf")
                or candidate.get("alignment_total_chars") == 0
                or stage in {"ebook_input_recovery", "ebook_input_recovery_manual"}
            ):
                blocked_recovery_ids.add(candidate_book.abs_id)
        if blocked_recovery_ids:
            active_books = [book for book in active_books if book.abs_id not in blocked_recovery_ids]
            if target_abs_id in blocked_recovery_ids:
                logger.info("⏸️ Skipping sync for '%s' until ebook input recovery is resolved", target_abs_id)

        if not active_books:
            return

        if not target_abs_id:
            logger.debug(f"🔄 Sync cycle starting - {len(active_books)} active book(s)")
            
            # Check for suggestions
            if bulk_states_per_client.get('ABS'):
                self.check_for_suggestions(bulk_states_per_client['ABS'], active_books)
                
        # Main sync loop - process each active book
        cycle_t0 = time.monotonic()
        book_durations = []

        # Full cycles read every book's saved states and alignment rows once
        # here; Instant Sync (one book) keeps the per-book reads.
        states_by_book = alignment_snapshot = None
        if not target_abs_id:
            try:
                states_by_book = {}
                for state in self.database_service.get_all_states(
                    user_id=self.database_service._resolve_uid(None),
                    abs_ids=[b.abs_id for b in active_books],
                ):
                    states_by_book.setdefault(state.abs_id, []).append(state)
                if self.alignment_service:
                    alignment_snapshot = (
                        self.database_service.get_aligned_book_ids(),
                        self.database_service.get_latest_jobs(kind=JOB_KIND_ALIGNMENT),
                    )
            except Exception as e:
                logger.warning("Cycle snapshot read failed, reading per book instead: %s", e, exc_info=True)
                states_by_book = alignment_snapshot = None

        # Apps a reader's restore could not move, by book.
        try:
            restore_holds = self.database_service.get_restore_holds()
        except Exception as e:
            # Without them an app still at its old place would undo the reader's restore.
            logger.warning("Could not read restore holds, leaving this sync to the next one: %s", e, exc_info=True)
            return
        if not isinstance(restore_holds, dict):
            restore_holds = {}

        for book in active_books:
            book_t0 = time.monotonic()
            abs_id = book.abs_id
            logger.info(f"🔄 '{abs_id}' Syncing '{sanitize_log_data(book.abs_title or 'Unknown')}'")
            title_snip = sanitize_log_data(book.abs_title or 'Unknown')

            try:
                # -----------------------------------------------------------------
                # MIGRATION UPGRADE
                # -----------------------------------------------------------------
                had_db_managed_alignment = getattr(book, 'transcript_file', None) == 'DB_MANAGED'
                if self._promote_alignment_backed_book(book, alignment_snapshot):
                    if not had_db_managed_alignment and getattr(book, 'transcript_file', None) == 'DB_MANAGED':
                        logger.info(f"   🔄 Upgrading '{title_snip}' to DB_MANAGED unified architecture")

                # A write since the snapshot (web route, KoSync PUT) makes both the saved states
                # and the cycle-start "KoSync would 404" map stale for this book.
                written_since_snapshot = (
                    states_by_book is not None
                    and self.database_service.progress_written_since(abs_id, snapshot_seq) is True
                )
                book_bulk_states = bulk_states_per_client
                if written_since_snapshot:
                    book_bulk_states = {k: v for k, v in bulk_states_per_client.items() if k != "KoSync"}

                # Get previous state for this book from database
                if states_by_book is not None and not written_since_snapshot:
                    previous_states = states_by_book.get(abs_id, [])
                else:
                    previous_states = self.database_service.get_states_for_book(abs_id)

                # Create a mapping of client names to their previous states
                prev_states_by_client = {}
                last_updated = 0
                for state in previous_states:
                    prev_states_by_client[state.client_name] = state
                    if state.last_updated and state.last_updated > last_updated:
                        last_updated = state.last_updated

                # Determine active clients based on sync_mode using interface method
                sync_type = 'ebook' if (hasattr(book, 'sync_mode') and book.sync_mode == 'ebook_only') else 'audiobook'
                active_clients = {
                    name: client for name, client in self.sync_clients.items()
                    if sync_type in client.get_supported_sync_types() and client.supports_book(book)
                }
                if sync_type == 'ebook':
                    logger.debug(f"'{abs_id}' '{title_snip}' Ebook-only mode - using clients: {list(active_clients.keys())}")

                # Build config using active_clients - parallel fetch
                failed_reads: set[str] = set()
                config = self._fetch_states_parallel(
                    book, prev_states_by_client, title_snip, book_bulk_states, active_clients,
                    executor=state_fetch_pool, failed_reads=failed_reads,
                )

                # Filtered config now only contains non-None states
                if not config:
                    continue  # No valid states to process

                # BookOrbit v3 may already be mirroring this book's position between
                # its own two formats. Decide before leader selection reads the
                # candidate set or the dispatch loop picks write targets.
                try:
                    self._mark_bookorbit_readalong_mirror(book, config, abs_id, title_snip)
                except Exception as e:
                    logger.warning(
                        f"⚠️ '{abs_id}' '{title_snip}' BookOrbit read-along check failed: {e}",
                        exc_info=True,
                    )

                # An app a restore could not move must not lead from its old place.
                restore_hold = restore_holds.get(abs_id) or {}
                held_clients = self._hold_unrestored_clients(abs_id, config, restore_hold)
                if not config:
                    continue

                self._follow_when_linked_behind(book, config, prev_states_by_client, abs_id, title_snip)

                # A follower_only state (a service with no record of this book) carries a
                # placeholder position: it receives writes but takes no part in change
                # detection, trackers or leader selection.
                decision_config = {k: v for k, v in config.items() if not v.follower_only}
                if not decision_config:
                    continue
                sent_kindle_waiting = any(
                    name == 'Kindle' and state.follower_only and state.current.get('kindle_sent')
                    for name, state in config.items()
                )
                init_followers_only = False
                kindle_fill_only = False

                # The primary may be offline while companions or ebook readers are available.
                if not (hasattr(book, 'sync_mode') and book.sync_mode == 'ebook_only'):
                    primary_audio_client = self._get_primary_audio_client_name(book)
                    audio_state = decision_config.get(primary_audio_client) if primary_audio_client else None
                    if audio_state is None:
                        if decision_config:
                             logger.info(f"'{abs_id}' '{title_snip}' Primary audio source not found/offline, continuing with {list(decision_config)}")
                        else:
                             logger.debug(f"'{abs_id}' '{title_snip}' Primary audio source offline and no other clients, skipping")
                             continue



                held_seconds, kept = self._held_audio_step(book, decision_config)

                # Check for sync delta threshold between clients
                progress_values = [cfg.current.get('pct', 0) for cfg in decision_config.values() if cfg.current.get('pct') is not None]
                significant_diff = False

                if len(progress_values) >= 2:
                    max_progress = max(progress_values)
                    min_progress = min(progress_values)
                    progress_diff = max_progress - min_progress

                    if progress_diff >= self.sync_delta_between_clients:
                        significant_diff = True
                        # If we have a significant diff, we verify it's not just noise
                        # by checking if we have at least one valid state
                        logger.debug(f"'{abs_id}' '{title_snip}' Detected discrepancies between clients ({progress_diff:.2%}), forcing sync check even if deltas are 0")
                        logger.debug(f"'{abs_id}' '{title_snip}' Client discrepancy detected: {min_progress:.1%} to {max_progress:.1%}")
                    else:
                        logger.debug(f"'{abs_id}' '{title_snip}' Progress difference {progress_diff:.2%} below threshold {self.sync_delta_between_clients:.2%} - skipping sync")
                        # Do not continue here, let the consolidated check handle it
                        # An EPUB's and its audiobook's percentages are different scales (front and
                        # back matter), so equal numbers can be different places. For the book a read
                        # event just triggered, compare the positions on the audio timeline as well, but
                        # only while no client moved by its own measure (a mover is handled as before).
                        duration = getattr(book, 'duration', None)
                        quiet = not any(self._has_significant_delta(k, decision_config, book) for k in decision_config)
                        # Every client at its own start is one unstarted book, however the
                        # alignment places ebook 0% (out-of-order narration maps it mid-audio).
                        at_start = all(pct == 0 for pct in progress_values)
                        if target_abs_id and duration and quiet and at_start:
                            logger.info(f"'{abs_id}' '{title_snip}' Skipping the audio-timeline comparison: every client is at its start")
                        normalized = (self._normalize_for_cross_format_comparison(book, decision_config)
                                      if target_abs_id and duration and quiet and not at_start else None)
                        positions = [ts for k, ts in (normalized or {}).items()
                                     if not decision_config[k].current.get('_readalong_mirror')]
                        if len(positions) >= 2:
                            gap = max(positions) - min(positions)
                            if gap / duration >= self.sync_delta_between_clients:
                                significant_diff = True
                                logger.info(f"'{abs_id}' '{title_snip}' Positions differ by {gap:.1f}s on the audio timeline although the percentages agree ({progress_diff:.2%})")

                # Check for Character Delta Threshold (Fix 2B)
                # Loop through ebook clients (KoSync, Storyteller, Grimmory, ABS_Ebook)
                # If state.delta > 0 and book has epub, get total chars via extract_text_and_map
                # Calculate char_delta = int(state.delta * total_chars)
                # If char_delta >= self.delta_chars_thresh, log it and set significant_diff = True
                char_delta_triggered = False  # Track if character delta triggered significance
                page_delta_triggered = any(
                    self._has_fixed_page_delta(name, state, book)
                    for name, state in decision_config.items()
                )
                if page_delta_triggered:
                    significant_diff = True
                    logger.info(
                        f"'{abs_id}' '{title_snip}' Significant fixed-page change detected"
                    )
                fixed_page_book = is_cbz_book(book)
                if (not significant_diff and hasattr(book, 'ebook_filename') and book.ebook_filename
                        and not fixed_page_book):
                    for client_name_key, client_state in decision_config.items():
                         percentage_delta = self._state_percentage_delta(client_state)
                         # The no-change skip below rounds the same way; float noise must not cost a parse.
                         if percentage_delta > 0 and round(client_state.delta, 4) != 0:
                             try:
                                 # Ensure file is available locally (download if needed)
                                 epub_path = self._get_local_epub(book.original_ebook_filename or book.ebook_filename)
                                 if not epub_path:
                                     logger.warning(f"⚠️ Could not locate or download EPUB for '{book.ebook_filename}'")
                                     continue

                                 total_chars = self.ebook_parser.get_text_length(epub_path)
                                 if total_chars:
                                     char_delta = int(percentage_delta * total_chars)

                                     if char_delta >= self.delta_chars_thresh:
                                         logger.info(f"'{abs_id}' '{title_snip}' Significant character change detected for '{client_name_key}': {char_delta} chars (Threshold: {self.delta_chars_thresh})")
                                         significant_diff = True
                                         char_delta_triggered = True  # Mark that this came from char delta
                                         break
                             except Exception as e:
                                 logger.warning(f"⚠️ Failed to check char delta for '{client_name_key}': {e}", exc_info=True)

                # Holding a step only puts it off: the percentages may hide it from the checks above.
                only_held = held_seconds > 0 and not significant_diff
                if only_held:
                    significant_diff = True
                    logger.info(f"'{abs_id}' '{title_snip}' Finishing {held_seconds:.1f}s of listening that was held for this sync")

                # Check if all 'delta' fields in config are zero
                # We typically skip if nothing changed, BUT if there is a significant discrepancy
                # between clients (e.g. from a fresh push to DB), we must proceed to sync them.
                deltas_zero = all(round(cfg.delta, 4) == 0 for cfg in decision_config.values())
                
                # Check if any client has a significant delta (using time-based threshold)
                any_significant_delta = any(
                    self._has_significant_delta(k, decision_config, book) 
                    for k in decision_config.keys()
                )
                kindle_fill_only = (
                    sent_kindle_waiting and not any_significant_delta
                    and not page_delta_triggered and not char_delta_triggered
                )
                if kindle_fill_only and not self._should_initialize_followers(config, abs_id, title_snip):
                    # The first open is not reader movement: it must not resolve other apps' discrepancies.
                    logger.debug(f"'{abs_id}' '{title_snip}' Kindle first-open fill not due yet; nothing else synced")
                    continue
                init_followers_only = kindle_fill_only

                # Write-only trackers are driven by an idle cooldown rather than the
                # per-cycle dispatch. Evaluate them for every active book each cycle
                # except the fill-only Kindle bootstrap, which must not fan out writes.
                if not kindle_fill_only:
                    tracker_followup = bool(target_abs_id) or any(
                        self._state_percentage_delta(state) > 0
                        for state in decision_config.values()
                    )
                    self._handle_storygraph_cooldown(
                        book, decision_config, time.time(), schedule_followup=tracker_followup
                    )
                    self._handle_hardcover_cooldown(
                        book, decision_config, time.time(), schedule_followup=tracker_followup
                    )
                    self._handle_goodreads_cooldown(
                        book, decision_config, time.time(), schedule_followup=tracker_followup
                    )
                    self._handle_fable_cooldown(
                        book, decision_config, time.time(), schedule_followup=tracker_followup
                    )

                # If nothing changed AND clients are effectively in sync, skip
                if deltas_zero and not significant_diff:
                    # ...but a settled part-read book still needs its 'reading'
                    # status, and settled is its normal condition: a book you are
                    # part way through and not reading right now never produces a
                    # delta, so gating this on movement would mean it only ever
                    # got a status the next time you happened to open it.
                    # only_if_absent makes this a one-time fill, not per-cycle work.
                    if not kindle_fill_only:
                        self._maybe_mark_koreader_reading_from_config(book, decision_config, abs_id, title_snip)
                    if not init_followers_only and not self._should_initialize_followers(config, abs_id, title_snip):
                        logger.debug(f"'{abs_id}' '{title_snip}' No changes and clients in sync, skipping")
                        continue
                    init_followers_only = True
                    logger.info(f"🔄 '{abs_id}' '{title_snip}' Clients in sync; filling follower(s) with no position: {[k for k in config if k not in decision_config]}")
                
                # If there's a discrepancy but no client actually changed, skip
                # (discrepancy will resolve next time someone reads)
                # Exception: if character delta triggered, we have a real change
                # Exception: if a client just appeared for the first time (no prior
                #   saved state), its appearance IS the activity — e.g. Storyteller
                #   book exists at 0% but was never in config before.
                # Exception: a targeted instant sync was triggered BY a read event
                #   (a KoSync PUT or ABS socket update). The KoSync PUT already
                #   persists the new position into State before the debounced sync
                #   runs, so the per-client delta is 0 — but the read genuinely
                #   happened, so we must resolve the discrepancy instead of waiting
                #   for a "new" read that will never look new.
                new_client_in_config = any(
                    client_name.lower() not in prev_states_by_client
                    for client_name in decision_config.keys()
                )
                is_instant_target = bool(target_abs_id)
                # A follower write that failed leaves delta 0 everywhere next cycle,
                # so without this the book would wait for a read that never looks new.
                retry_key = (get_current_user_id(), abs_id)
                force_write_retry = False
                if (significant_diff and not any_significant_delta and not char_delta_triggered and not page_delta_triggered
                        and not new_client_in_config and not is_instant_target
                        and not kindle_fill_only
                        and retry_key in self._write_retry_state()):
                    spent = self._write_retry_state()[retry_key]["spent"]
                    if spent < _MAX_WRITE_RETRIES:
                        self._write_retry_state()[retry_key]["spent"] = spent + 1
                        force_write_retry = True
                        logger.info(f"🔁 '{abs_id}' '{title_snip}' Retrying after a failed write to a follower (attempt {spent + 1}/{_MAX_WRITE_RETRIES})")
                    else:
                        get_persistent_condition_logger().warn(
                            logger, f"write-retry:{retry_key[0]}:{abs_id}",
                            "⚠️ '%s' '%s' Follower write still failing after %d retries; waiting for a new read event instead; failing: %s",
                            abs_id, title_snip, _MAX_WRITE_RETRIES,
                            self._write_retry_state()[retry_key].get("failed") or "unknown",
                        )
                if (significant_diff and not any_significant_delta and not char_delta_triggered and not page_delta_triggered
                        and not new_client_in_config and not is_instant_target and not held_seconds and not force_write_retry
                        and not kindle_fill_only and not init_followers_only):
                    logger.debug(f"'{abs_id}' '{title_snip}' Discrepancy exists ({max_progress*100:.1f}% vs {min_progress*100:.1f}%) but no recent client activity detected. Waiting for a new read event to determine true leader")
                    continue
                if (is_instant_target and significant_diff and not any_significant_delta
                        and not char_delta_triggered and not page_delta_triggered and not new_client_in_config):
                    logger.info(f"'{abs_id}' '{title_snip}' Instant-sync target: resolving discrepancy ({max_progress*100:.1f}% vs {min_progress*100:.1f}%) — the triggering read already wrote State (delta=0)")

                if significant_diff:
                    logger.debug(f"'{abs_id}' '{title_snip}' Proceeding due to client discrepancy")

                # Small changes (below thresholds) should be noisy-reduced
                small_changes = []
                for key, cfg in decision_config.items():
                    delta = cfg.delta
                    threshold = cfg.threshold

                    # Debug logging for potential None values
                    if delta is None or threshold is None:
                         logger.debug(f"'{title_snip}' '{key}' delta={delta}, threshold={threshold}")

                    if delta is not None and threshold is not None and 0 < delta < threshold:
                        label, fmt = cfg.display
                        delta_str = cfg.value_seconds_formatter(delta) if cfg.value_seconds_formatter else cfg.value_formatter(delta)
                        small_changes.append(f"✋ [{abs_id}] [{title_snip}] {label} delta {delta_str} (Below threshold)")

                if (small_changes and not any(cfg.delta >= cfg.threshold for cfg in decision_config.values())
                        and not init_followers_only):
                    # If we have significant discrepancies between clients, we MUST NOT skip,
                    # even if individual deltas are small (e.g. from DB pre-update).
                    if significant_diff:
                        logger.debug(f"'{abs_id}' '{title_snip}' Proceeding with sync despite small deltas due to client discrepancies")
                    else:
                        for s in small_changes:
                            logger.info(s)
                        # No further action for only-small changes
                        continue

                # At this point we have a significant change to act on
                logger.info(f"🔄 '{abs_id}' '{title_snip}' Change detected")


                # Status block - show only changed lines
                status_lines = []
                for key, cfg in decision_config.items():
                    if cfg.delta > 0:
                        prev = cfg.previous_pct
                        curr = cfg.current.get('pct')
                        label, fmt = cfg.display
                        status_lines.append(f"📊 {label}: {fmt.format(prev=prev, curr=curr)}")

                for line in status_lines:
                    logger.info(line)

                # Determine leader
                leader, leader_pct = self._determine_leader(
                    decision_config, book, abs_id, title_snip, allow_echo_fallback=kindle_fill_only
                )
                if not leader:
                    continue
                if leader != "BookOrbitAudio":
                    if kept and only_held:
                        continue  # a page this small moves nobody else, and it is all this sync found
                    kept = set()
                if kept:
                    logger.info(f"'{abs_id}' '{title_snip}' '{leader}' leaves {sorted(kept)} alone: used after its last listening")
                    if not held_seconds:
                        continue
                retry_leader = (self._write_retry_state().get(retry_key, {}).get("leader")
                                if force_write_retry and not kindle_fill_only else None)
                if (retry_leader and leader != retry_leader
                        and not self._same_timeline_position(decision_config, leader, retry_leader)):
                    # Idle cycles fall back to furthest-wins; re-pushing from another client
                    # could undo a deliberate rewind whose propagation failed. A leader at the
                    # recorded leader's own position (a follower that did take the write) is safe.
                    logger.info(f"🔁 '{abs_id}' '{title_snip}' Write retry dropped: '{leader}' would lead now, not '{retry_leader}'")
                    self._write_retry_state().pop(retry_key, None)
                    continue

                leader_formatter = config[leader].value_formatter

                leader_client = self.sync_clients[leader]
                leader_state = config[leader]

                epub = self._get_locator_target_epub(book, leader)
                txt = None
                locator = None
                locator_source = None
                audio_only_mode = getattr(book, "sync_mode", "audiobook") == "audiobook_only"

                primary_audio_client = self._get_primary_audio_client_name(book)
                if fixed_page_book:
                    locator = self._fixed_page_locator_from_state(
                        leader_client, leader_state, leader_pct
                    )
                    locator_source = "fixed_page"
                elif leader == primary_audio_client:
                    abs_timestamp = leader_state.current.get('ts')
                    locator, txt = self._resolve_alignment_locator_from_abs_timestamp(book, abs_timestamp)
                    if locator:
                        locator_source = "alignment_direct"
                        logger.debug(f"'{abs_id}' '{title_snip}' Using alignment direct timestamp->locator path")

                    if not locator and getattr(book, 'transcript_source', None) == 'storyteller':
                        locator, txt = self._resolve_storyteller_locator_from_abs_timestamp(
                            book, abs_timestamp
                        )
                        if locator:
                            locator_source = "storyteller_direct"
                            logger.debug(f"'{abs_id}' '{title_snip}' Using storyteller direct timestamp->locator path")
                else:
                    normalized_ts = leader_state.current.get("_normalized_ts")
                    if normalized_ts is not None:
                        locator, txt = self._resolve_alignment_locator_from_abs_timestamp(book, normalized_ts)
                        if locator:
                            locator_source = "alignment_from_normalized_ts"
                            logger.debug(
                                f"'{abs_id}' '{title_snip}' Using normalized timestamp->locator path "
                                f"for leader '{leader}' (ts={float(normalized_ts):.2f}s)"
                            )

                if not locator:
                    if audio_only_mode:
                        locator = LocatorResult(percentage=leader_pct)
                        locator_source = "audio_only_percent"
                    else:
                        if not epub:
                            logger.warning(
                                f"⚠️ '{abs_id}' '{title_snip}' Missing locator target EPUB; cannot derive cross-client locator"
                            )
                            continue
                        if not self._get_local_epub(epub):
                            logger.warning(
                                f"⚠️ '{abs_id}' '{title_snip}' Could not locate or download locator target EPUB '{sanitize_log_data(epub)}'"
                            )
                            continue
                        # Followers on other files (e.g. Storyteller) still need the text.
                        txt = leader_client.get_text_from_current_state(book, leader_state)
                        # Re-finding the text can land on a later anchor (#523), so when the
                        # leader's own XPath/CFI refers to this very EPUB, keep its position.
                        exact_locator = leader_client.get_exact_locator(book, leader_state, epub)
                        if exact_locator is not None:
                            locator = exact_locator
                            locator_source = "exact_locator"
                            logger.debug(
                                f"'{abs_id}' '{title_snip}' Keeping leader '{leader}' exact position "
                                f"(index={exact_locator.match_index})"
                            )
                        else:
                            if not txt:
                                logger.warning(f"⚠️ '{abs_id}' '{title_snip}' Could not get text from leader '{leader}'")
                                continue

                            locator = leader_client.get_locator_from_text(txt, epub, leader_pct)
                            if locator:
                                locator_source = "fuzzy_text"
                            if not locator:
                                if getattr(self.ebook_parser, 'useXpathSegmentFallback', False):
                                    fallback_txt = leader_client.get_fallback_text(book, leader_state)
                                    if fallback_txt and fallback_txt != txt:
                                        logger.info(f"🔄 '{abs_id}' '{title_snip}' Primary text match failed. Trying previous segment fallback...")
                                        locator = leader_client.get_locator_from_text(fallback_txt, epub, leader_pct)
                                        if locator:
                                            logger.info(f"✅ '{abs_id}' '{title_snip}' Fallback successful!")
                                            locator_source = "fuzzy_text_previous_segment"


                if not locator:
                    logger.warning(f"⚠️ '{abs_id}' '{title_snip}' Could not resolve locator from text for leader '{leader}', falling back to percentage of leader")
                    locator = LocatorResult(percentage=leader_pct)
                    locator_source = "percent_fallback"
                if txt is None and not fixed_page_book:
                    txt = ""

                # Locator-driven clients need a real position, not a bare percentage
                # (see _hydrate_cfi_locator and #364). Resolve one once per cycle and
                # hand it to whichever of them are in play.
                hydrated_locator = None
                if (not fixed_page_book and not locator.cfi
                        and any(name in config or name in held_clients for name in _CFI_DEPENDENT_CLIENTS)):
                    hydrated_locator = self._hydrate_cfi_locator(
                        locator, epub, abs_id, title_snip, leader, leader_pct, leader_formatter
                    )
                    if hydrated_locator is not None and locator_source == "percent_fallback":
                        locator_source = "percent_derived"

                logger.debug(
                    f"'{abs_id}' '{title_snip}' Locator resolved via source={locator_source or 'unknown'} "
                    f"epub='{sanitize_log_data(epub)}' "
                    f"original_epub='{sanitize_log_data(getattr(book, 'original_ebook_filename', None))}'"
                )

                # Guard: never write a start-of-book (0%) reset that came from a
                # FAILED locator resolution. When the leader is materially ahead but
                # the resolved locator collapsed to ~0% — e.g. a KoSync XPath that no
                # longer resolves in this EPUB, or an out-of-range alignment timestamp
                # mapping back to char 0 — pushing that 0% to ABS/the other clients
                # silently wipes real progress (issue #290 follow-up). A genuine reset
                # keeps leader_pct ~0 and is unaffected. An exact locator (#523) with
                # the leader itself near the start is not screened: its share of the
                # text can sit far below the reader's share of pages (image-only front
                # matter). Further on, the resolver's fallbacks can still land at a
                # chapter start, so the guard applies.
                exact_near_start = (locator_source == "exact_locator"
                                    and leader_pct is not None and leader_pct < 0.05)
                if not exact_near_start and self._locator_collapsed_to_start(locator, leader_pct):
                    logger.warning(
                        f"⚠️ '{abs_id}' '{title_snip}' Resolved locator collapsed to "
                        f"start-of-book (0%) while leader '{leader}' is at "
                        f"{leader_formatter(leader_pct)} (source={locator_source or 'unknown'}) "
                        f"— treating as a failed locator resolution; skipping cross-client "
                        f"write to preserve existing progress"
                    )
                    # Record the leader's own (static) value so this unchanged
                    # position is not re-detected as a fresh change every cycle —
                    # a stale sibling-hash resolution must not perpetually re-trigger.
                    self._persist_state_snapshot(book, leader, leader_state.current, time.time())
                    continue

                # Guard: never write an end-of-book (100%) completion that came from
                # a FAILED locator resolution. The mirror of the 0% guard above — an
                # alignment map that runs off the end of the text resolves a
                # mid-book leader to ~100%, which marks KoSync/Grimmory/the trackers
                # finished and re-asserts itself after every progress reset (#358).
                # A genuine finish keeps leader_pct near 100% and is unaffected.
                if self._locator_collapsed_to_end(locator, leader_pct):
                    logger.warning(
                        f"⚠️ '{abs_id}' '{title_snip}' Resolved locator collapsed to "
                        f"end-of-book (100%) while leader '{leader}' is at "
                        f"{leader_formatter(leader_pct)} (source={locator_source or 'unknown'}) "
                        f"— treating as a failed locator resolution; skipping cross-client "
                        f"write to avoid marking the book finished"
                    )
                    self._persist_state_snapshot(book, leader, leader_state.current, time.time())
                    continue

                # Update all other clients and store results.
                # When an audiobook companion (Storyteller) is the leader, its forward
                # advance is treated as listening, so the ABS push credits it as
                # listening time instead of zero (STORYTELLER_LISTENING_SESSIONS).
                primary_audio_client = self._get_primary_audio_client_name(book)
                listening_seconds = (
                    self._companion_listening_seconds(
                        book, leader_state, prev_states_by_client.get(leader.lower()), time.time(),
                    )
                    if leader == "Storyteller"
                    and user_preference_enabled("STORYTELLER_LISTENING_SESSIONS", "true")
                    else 0.0
                )
                # The leader's position already resolved onto the audio timeline by
                # _normalize_for_cross_format_comparison (the same number leader
                # selection and the rollback veto compare against). None whenever the
                # leader IS the primary audio client (nothing to normalize — it's
                # already on the audio timeline) or normalization didn't resolve one.
                #
                # Two further gates, because writing this number straight to an audio
                # client skips screening the locator path used to apply:
                #
                # - The normalization must have resolved a real locator. On the
                #   `percent_fallback` path the offset is just `pct * total_len`, and
                #   the rest of the pipeline already refuses to act on that:
                #   `_should_skip_deadband_rollback` ignores a `_normalized_ts` whose
                #   source is not one of these, and `_determine_leader` demotes such
                #   candidates twice. Handing it to ABS unscreened would have been the
                #   one place a low-confidence normalization got written verbatim.
                # - The locator this cycle actually built must be the one derived from
                #   this number. When `_resolve_alignment_locator_from_abs_timestamp`
                #   declines, the code falls through to `fuzzy_text`, which resolves
                #   the leader's text independently and lands somewhere else. Writing
                #   `_normalized_ts` anyway would put the ebook clients at one position
                #   and the audio clients at another — the very split this change
                #   exists to close.
                leader_normalized_ts = (
                    leader_state.current.get("_normalized_ts")
                    if leader != primary_audio_client
                    and leader_state.current.get("_normalization_source") in _HIGH_CONFIDENCE_NORMALIZATION_SOURCES
                    and locator_source == "alignment_from_normalized_ts"
                    else None
                )
                threshold = self._completion_threshold()
                previous_leader_pct = getattr(leader_state, 'previous_pct', None)
                crossed_completion = (
                    leader_pct is not None
                    and leader_pct >= threshold
                    and (previous_leader_pct is None or previous_leader_pct < threshold
                         or (force_write_retry and self._write_retry_state().get(retry_key, {}).get("completion")))
                )
                propagating_completion = (
                    crossed_completion
                    and not init_followers_only
                    and self._completion_propagation_enabled()
                )
                results: dict[str, SyncResult] = {}
                for client_name, client in self._iter_update_targets(active_clients, leader):
                    try:
                        if client_name in ('StoryGraph', 'Hardcover', 'Goodreads', 'Fable'):
                            # Driven by the idle-cooldown handlers, not the dispatch loop.
                            continue
                        client_state = config.get(client_name)
                        is_follower = bool(client_state and client_state.follower_only)
                        # A held app still hands its read to the write; the guards below, which keep
                        # an app where it is, are not for one the reader asked to move.
                        read_state = client_state or held_clients.get(client_name)
                        kosync_read_started_at = getattr(read_state, "kosync_read_started_at", None)
                        kosync_synced_pct = (
                            getattr(read_state, "previous_pct", None)
                            if client_name == "KoSync" else None
                        )
                        if kindle_fill_only and client_name != "Kindle":
                            continue
                        if init_followers_only and not is_follower:
                            continue
                        if client_name in failed_reads:
                            logger.warning(
                                f"⚠️ '{abs_id}' '{title_snip}' Skipping '{client_name}' write — "
                                f"state read failed this cycle (avoiding blind overwrite without CAS/completion guard)"
                            )
                            results[client_name] = SyncResult(None, False, error_code="state_read_failed")
                            continue
                        if is_follower:
                            # Its state is a placeholder, not a prior read to reuse.
                            client_state = read_state = None
                        if (
                            propagating_completion
                            and client_name.lower() != 'abs'
                            and client_name not in _COMPLETION_PROPAGATION_EXCLUDED_CLIENTS
                        ):
                            # _propagate_completion writes 100% to it below. The mapped
                            # position would land first and its state row would replace
                            # the 100% snapshot (#609). ABS keeps the position write:
                            # mark_finished does not move its playhead.
                            continue
                        if client_state and self._keeps_finished_follower(
                            leader, leader_pct, client_name, client_state, threshold, abs_id, title_snip,
                            is_primary_audio=client_name == primary_audio_client,
                            target_audio_ts=leader_normalized_ts,
                            target_pct=getattr(locator, 'percentage', None),
                        ):
                            # Record what it reports so the unchanged finish is not
                            # re-detected as a fresh change every cycle.
                            self._persist_state_snapshot(book, client_name, client_state.current, time.time())
                            continue
                        if client_name in kept:
                            continue
                        if client_state and client_state.current.get('_readalong_mirror'):
                            # BookOrbit mirrors this format from the one we do write;
                            # writing it too would race its own derived position.
                            logger.debug(
                                f"'{abs_id}' '{title_snip}' Skipping '{client_name}' write — "
                                f"BookOrbit's read-along sync mirrors it from the ebook side"
                            )
                            continue
                        if client_state and self._should_skip_deadband_rollback(
                            book, leader, leader_state, client_name, client_state, abs_id, title_snip
                        ):
                            continue

                        target_locator = (
                            hydrated_locator
                            if hydrated_locator and client_name in _CFI_DEPENDENT_CLIENTS
                            else locator
                        )
                        # Audio-only clients (get_supported_sync_types() == {'audiobook'};
                        # the combined audiobook+ebook clients write a locator/percentage,
                        # not a timestamp, so they're excluded) get the leader's own
                        # normalized timestamp instead of re-deriving one from the locator
                        # this cycle just built — the re-derivation is a pure conversion
                        # loss, never a gain (issue #434).
                        target_audio_ts = (
                            leader_normalized_ts
                            if leader_normalized_ts is not None
                            and client.get_supported_sync_types() == {'audiobook'}
                            else None
                        )
                        if (locator_source == 'alignment_direct' and client_state and
                            client_state.current.get('_normalization_source') == 'shared_audio_clock'):
                            target_audio_ts = leader_state.current.get('ts')
                        if target_audio_ts is not None:
                            logger.info(
                                f"🎯 '{abs_id}' '{title_snip}' Writing '{client_name}' at the leader's "
                                f"normalized timestamp {target_audio_ts:.2f}s (leader '{leader}') instead "
                                f"of re-deriving it from the locator"
                            )
                        request = UpdateProgressRequest(
                            target_locator,
                            txt,
                            previous_location=read_state.previous_pct if read_state else None,
                            listening_seconds=(
                                listening_seconds if client_name == primary_audio_client else 0.0
                            ),
                            # This cycle already read this client; handing the read back
                            # lets it skip re-fetching state it just had.
                            current_state=read_state,
                            kosync_read_started_at=kosync_read_started_at,
                            kosync_synced_pct=kosync_synced_pct,
                            target_audio_ts=target_audio_ts,
                            # Set by `_determine_leader` only on the corroborated
                            # rewind paths. Without it an audio client drops the
                            # write and the reader is left split: ebook moved back,
                            # audio still ahead, and the next cycle drags them
                            # forward again (issue #215 / #391).
                            # An app a restore could not move is still ahead of it, and the
                            # reader asked for that app to go back too.
                            allow_rewind=bool(leader_state.current.get("_approved_rewind")) or client_name in held_clients,
                            fill_if_absent=is_follower,
                            # A page turned since this cycle read KOReader is newer than the restore.
                            keep_newer_report=client_name == "KoSync" and client_name in held_clients,
                        )
                        result = client.update_progress(book, request)
                        results[client_name] = result
                        self._record_bridge_write(client_name, abs_id, result)
                    except Exception as e:
                        logger.warning(f"⚠️ Failed to update '{client_name}': {e}", exc_info=True)
                        results[client_name] = SyncResult(None, False)

                if init_followers_only:
                    self._finish_follower_init(book, results, abs_id, title_snip)
                    continue

                # A write that failed because the Audiobookshelf library item no
                # longer exists means the mapping itself is stale (ABS re-ingested a
                # moved/renamed file as a new item). Retrying every cycle can never
                # succeed, so surface it on the dashboard instead of failing silently.
                stale_abs_clients = [
                    name for name, result in results.items()
                    if getattr(result, 'error_code', None) == ABS_ITEM_NOT_FOUND
                ]
                if stale_abs_clients:
                    # Book.status is a property of the SHARED catalog row, but this
                    # probe only proves the item is gone from THIS user's
                    # Audiobookshelf. Marking a book others still claim would stop
                    # syncing it for all of them over one user's stale mapping, so
                    # only a single-claimant book is demoted; otherwise say so and
                    # leave the catalog alone.
                    try:
                        claimants = self.database_service.get_book_user_ids(abs_id) or []
                    except Exception as exc:
                        # Unknown is not the same as "nobody else claims it". Falling
                        # through here would demote the shared row on a transient DB
                        # error, which is the very outcome this guard exists to
                        # prevent — and it matches the probe's own rule that only a
                        # definitive answer may mark a book broken.
                        logger.error(
                            f"🛑 '{abs_id}' '{title_snip}' Audiobookshelf library item no longer exists "
                            f"(reported by {', '.join(sorted(stale_abs_clients))}), but its claimants "
                            f"could not be resolved ({exc}) — leaving the book active rather than "
                            f"risking other users' sync. It will be re-checked next cycle",
                            exc_info=True,
                        )
                        continue
                    if len(claimants) > 1:
                        logger.error(
                            f"🛑 '{abs_id}' '{title_snip}' Audiobookshelf library item no longer exists "
                            f"for user {get_current_user_id()} (reported by "
                            f"{', '.join(sorted(stale_abs_clients))}) — {len(claimants)} users claim this "
                            f"book, so it stays active for the others. Re-match it for this user to resume syncing"
                        )
                        continue
                    self.database_service.set_book_status(abs_id, 'error')
                    logger.error(
                        f"🛑 '{abs_id}' '{title_snip}' Audiobookshelf library item no longer exists "
                        f"(reported by {', '.join(sorted(stale_abs_clients))}) — marking book as 'error'. "
                        f"Re-match it in the dashboard to resume syncing"
                    )
                    continue

                abs_completion_persisted = False
                if propagating_completion:
                    # A failed 100% write replaced the follower's ordinary write, so it retries like one.
                    completion_clients = {
                        k: v for k, v in active_clients.items() if k not in failed_reads
                    }
                    completion_failed = self._propagate_completion(
                        book, completion_clients, leader, abs_id, title_snip, config,
                    )
                    results.update(completion_failed)
                    # _propagate_completion already persisted ABS pct=1.0 on success; skip
                    # overwriting it in the post-sync save loop while keeping results intact
                    # for retry cleanup and sync-marker recording.
                    abs_completion_persisted = (
                        "ABS" in completion_clients
                        and "ABS" not in completion_failed
                        and leader != "ABS"
                    )

                # Genuine failures only: a policy no-write is success=True, skipped=True.
                retry_key = (get_current_user_id(), abs_id)
                if any(not result.success for result in results.values()):
                    entry = self._write_retry_state().setdefault(retry_key, {"spent": 0})
                    entry["leader"] = leader
                    entry["completion"] = bool(propagating_completion)
                    entry["failed"] = ", ".join(sorted(
                        f"{name} ({result.error_code})" if result.error_code else name
                        for name, result in results.items() if not result.success
                    ))
                elif (results or propagating_completion) and self._write_retry_state().pop(retry_key, None) is not None:
                    get_persistent_condition_logger().resolve(
                        logger, f"write-retry:{retry_key[0]}:{abs_id}",
                        "'%s' Follower writes succeeded again", abs_id,
                    )

                # Deliberately NOT gated on SYNC_COMPLETION_PROPAGATION: telling the
                # reader devices a book is finished is a different decision from
                # pushing 100% into every other service, and wanting the first should
                # not require accepting the second.
                if crossed_completion:
                    self._mark_koreader_complete(book, abs_id, title_snip, leader)
                elif (
                    leader_pct is not None
                    and leader_pct > _KOREADER_READING_MIN_PCT
                    and leader_pct < threshold
                ):
                    self._mark_koreader_reading(book, abs_id, title_snip, leader_pct)

                # Save states directly to database service using State models
                current_time = time.time()

                # Save leader state
                leader_state_data = leader_state.current
                if leader == "KoSync" and leader_state_data.get("_approved_rewind"):
                    leader_state_data["kosync_approved_rewind_at"] = current_time

                leader_state_model = State(
                    abs_id=book.abs_id,
                    client_name=leader.lower(),
                    last_updated=current_time,
                    percentage=leader_state_data.get('pct'),
                    timestamp=leader_state_data.get('ts'),
                    xpath=leader_state_data.get('xpath'),
                    cfi=leader_state_data.get('cfi'),
                    **state_metadata_kwargs(leader_state_data),
                )
                self.database_service.save_state(leader_state_model)
                if leader_state_data.get("_approved_rewind") and all(result.success for result in results.values()):
                    observation_trail.mark_used(leader, abs_id)

                # Save sync results from other clients
                for client_name, result in results.items():
                    if (result.success and getattr(result, 'skipped', False) is True
                            and result.location is None and not result.updated_state):
                        # Skipped with nothing read: the stored state (e.g. a Kindle placeholder) stays.
                        continue
                    if abs_completion_persisted and client_name == "ABS":
                        continue
                    if result.success:
                        # The position in a skipped result is a genuine fresh read of the
                        # service (from a live get_progress() call inside update_progress()).
                        # This loop is the only place follower state is persisted, so dropping
                        # it would leave the ABS State row stale. But it is still not a write,
                        # so no provenance marker is stamped (that gate is in
                        # _record_bridge_write a few lines earlier, which still uses
                        # _sync_result_was_applied).
                        # Use updated_state if provided, otherwise fall back to basic state
                        state_data = result.updated_state if result.updated_state else {'pct': result.location}
                        logger.info(f"'{abs_id}' '{title_snip}' Updated state data for '{client_name}': {state_data}")
                        client_state_model = State(
                            abs_id=book.abs_id,
                            client_name=client_name.lower(),
                            last_updated=current_time,
                            percentage=state_data.get('pct'),
                            timestamp=state_data.get('ts'),
                            xpath=state_data.get('xpath'),
                            cfi=state_data.get('cfi'),
                            **state_metadata_kwargs(state_data),
                        )
                        self.database_service.save_state(client_state_model)

                logger.info(f"💾 '{abs_id}' '{title_snip}' States saved to database")

                applied = {name: result for name, result in results.items() if self._sync_result_was_applied(result)}
                try:
                    position_history.record_sync(
                        self.database_service, book, leader, leader_state, applied, prev_states_by_client,
                        leader_state.current.get('ts') if leader == primary_audio_client else leader_normalized_ts,
                        current_time,
                    )
                except Exception as exc:
                    get_persistent_condition_logger().warn(
                        logger, f"position-history:{get_current_user_id()}:{book.abs_id}",
                        "Position history was not recorded for '%s': %s", book.abs_id, exc, exc_info=True,
                    )

                # One movement feeds local/Grimmory history independently of progress writes.
                if leader_pct != leader_state.previous_pct:
                    try:
                        self._record_reading_movement(
                            book, leader, leader_state, prev_states_by_client, current_time
                        )
                    except Exception as exc:
                        get_persistent_condition_logger().warn(
                            logger, f"reading-session-ingest:{get_current_user_id()}:{book.abs_id}",
                            "Reading session accumulation failed for '%s': %s", book.abs_id, exc, exc_info=True,
                        )

                # The card glow names the leader only once a follower really took the position.
                if any(self._sync_result_was_applied(result) for result in results.values()):
                    self.database_service.record_sync_marker(book.abs_id, leader, current_time)

                self._note_audio_caught_up(book, leader, config, results, kept)

                # Debugging crash: Flush logs to ensure we see this before any potential hard crash
                for handler in logger.handlers:
                    handler.flush()
                if hasattr(root_logger, 'handlers'):
                    for handler in root_logger.handlers:
                        handler.flush()

            except Exception as e:
                logger.error(f"❌ Sync error: {e}", exc_info=True)
            finally:
                book_durations.append((time.monotonic() - book_t0, title_snip))

        cycle_elapsed = time.monotonic() - cycle_t0
        n_books = len(book_durations)
        if n_books:
            slowest_dur, slowest_title = max(book_durations)
            avg_ms = (cycle_elapsed / n_books) * 1000
            summary = (
                f"⏱️ Sync cycle finished: {n_books} book(s) in {cycle_elapsed:.1f}s "
                f"(avg {avg_ms:.0f}ms/book, slowest {slowest_dur:.1f}s '{slowest_title}')"
            )
            if target_abs_id:
                logger.debug(summary)
            else:
                logger.info(summary)
        logger.debug("End of sync cycle for active books")

    @staticmethod
    def _leader_movement_seconds(book, leader_state, previous, audio: bool) -> float:
        """How far the leader moved since its saved State, in audio seconds."""
        current = leader_state.current
        previous_ts = getattr(previous, "timestamp", None)
        if audio and current.get("ts") is not None and previous_ts is not None:
            return current["ts"] - previous_ts
        duration = getattr(book, "duration", None) or getattr(book, "audio_duration", None) or 36000
        return ((current.get("pct") or 0.0) - (leader_state.previous_pct or 0.0)) * duration

    def _companion_listening_seconds(self, book, leader_state, previous, now: float) -> float:
        """Listening time an audiobook companion's advance may credit to ABS.

        Measured like local history. With no earlier State, nothing shows when the
        listening happened, and ABS dates any credit today.
        """
        previous_at = getattr(previous, "last_updated", None)
        if previous_at is None:
            return 0.0
        movement = self._leader_movement_seconds(book, leader_state, previous, audio=False)
        return movement_seconds(movement, now, previous_at, effective_session_gap_seconds())

    def _record_reading_movement(
        self, book, leader: str, leader_state, prev_states_by_client: dict, current_time: float,
    ) -> None:
        """Accumulate one progress observation for local history and Grimmory."""
        if leader.lower() == "kosync":
            return
        if leader.lower() == 'bookorbit':
            # BookOrbit records its own activity. Mirrored progress is not a new
            # measurement, and native session import is intentionally disabled.
            return
        current = leader_state.current
        previous_pct = leader_state.previous_pct or 0.0
        current_pct = current.get("pct") or 0.0
        previous = prev_states_by_client.get(leader.lower())
        audio = leader == self._get_primary_audio_client_name(book)
        if audio:
            session_type = "AUDIOBOOK"
        else:
            extension = Path(getattr(book, "ebook_filename", "") or "").suffix.lower()
            session_type = {".epub": "EPUB", ".pdf": "PDF"}.get(extension, "EBOOK")

        delta = self._leader_movement_seconds(book, leader_state, previous, audio)

        grimmory_id = None
        client = self.active_booklore_client
        if env_truthy("GRIMMORY_READING_SESSIONS", "true") and client and client.is_configured():
            if audio and getattr(book, "audio_source", None) == "BookLore":
                grimmory_id = (getattr(book, "audio_provider_book_id", None)
                               or getattr(book, "audio_source_id", None))
            if not grimmory_id:
                grimmory_id = self._resolve_grimmory_ebook_id(book)
            try:
                grimmory_id = int(grimmory_id) if grimmory_id is not None else None
            except (TypeError, ValueError):
                grimmory_id = None

        bookorbit_id, bookorbit_candidates = self._resolve_bookorbit_session_ids(book, audio)

        self.database_service.extend_reading_session(
            abs_id=book.abs_id, session_type=session_type, leader_client=leader,
            now=current_time, previous_at=getattr(previous, "last_updated", None),
            position_delta=delta, start_progress=previous_pct, end_progress=current_pct,
            gap_seconds=effective_session_gap_seconds(), grimmory_book_id=grimmory_id,
            bookorbit_book_id=bookorbit_id, bookorbit_candidate_ids=bookorbit_candidates,
            end_location=current.get("cfi") if not audio else None,
            complete=current_pct >= self._completion_threshold(),
        )
        get_persistent_condition_logger().resolve(
            logger, f"reading-session-ingest:{get_current_user_id()}:{book.abs_id}",
            "Reading session accumulation resumed for '%s'", book.abs_id,
        )

    # Buffered sessions fan out to these at close, each with its own book id,
    # setting and delivery status, so one destination being unreachable never
    # holds up or duplicates the other.
    _SESSION_DESTINATIONS = (
        ("grimmory", "Grimmory", "GRIMMORY_READING_SESSIONS"),
        ("bookorbit", "BookOrbit", "BOOKORBIT_READING_SESSIONS"),
    )

    def _reading_session_client(self, destination: str):
        """Return this user's client for one reading-session destination."""
        if destination == "grimmory":
            return self.active_booklore_client
        return self.active_bookorbit_client

    def _resolve_bookorbit_session_ids(self, book, audio: bool) -> tuple[int | None, list[int]]:
        """Return the BookOrbit book id to post a session against, plus every id
        for the same work.

        Audio-leader sessions go against the BookOrbit audiobook when the audio is
        BookOrbit-hosted, falling back to the ebook. The candidate list spans both
        formats because a stretch consumed in either is the same reading (#424).
        """
        client = self.active_bookorbit_client
        if not env_truthy("BOOKORBIT_READING_SESSIONS", "true") or not client or not client.is_configured():
            return None, []

        audio_id = None
        if getattr(book, "audio_source", None) == "BookOrbit":
            audio_id = (getattr(book, "audio_provider_book_id", None)
                        or getattr(book, "audio_source_id", None))
        ebook_id = None
        if getattr(book, "ebook_source", None) == "BookOrbit":
            ebook_id = getattr(book, "ebook_source_id", None)

        def _as_int(value):
            try:
                return int(value) if value is not None else None
            except (TypeError, ValueError):
                return None

        # An audio session falls back to the ebook, but an ebook session is never
        # logged against the audiobook — that would invent listening that did not
        # happen. Unchanged from the per-sync path this replaced.
        book_id = _as_int(audio_id) if audio else None
        if book_id is None:
            book_id = _as_int(ebook_id)
        candidates = [i for i in (book_id, _as_int(audio_id), _as_int(ebook_id)) if i is not None]
        return book_id, list(dict.fromkeys(candidates))

    def _bookorbit_session_scale(self, row, duration: int) -> float:
        """Fraction of a buffered session BookOrbit has not already logged itself.

        BookOrbit's own reader records sessions as the user reads, so posting ours
        on top double-counts it (#424). An aggregated session spans much more of a
        book than the per-observation sessions this replaced, so a sliver of
        overlap must not suppress the whole thing — credit only the uncovered part.
        """
        client = self.active_bookorbit_client
        candidates = []
        if row.bookorbit_candidate_ids:
            try:
                candidates = [int(i) for i in json.loads(row.bookorbit_candidate_ids)]
            except (TypeError, ValueError):
                candidates = []
        if not candidates:
            candidates = [row.bookorbit_book_id]

        try:
            existing = client.find_covering_sessions(
                book_ids=[i for i in candidates if i],
                start_progress=row.start_progress,
                end_progress=row.end_progress,
                end_time=row.last_event_at,
            )
        except Exception as e:
            logger.warning(
                "BookOrbit session dedupe check failed for '%s': %s",
                row.abs_id, e, exc_info=True,
            )
            raise

        spans = []
        for session in existing or ():
            try:
                end_pct = float(session.get("endProgress") or 0)
                spans.append((end_pct - float(session.get("progressDelta") or 0), end_pct))
            except (TypeError, ValueError):
                continue
        if not spans:
            return 1.0

        fraction = uncovered_fraction(row.start_progress * 100, row.end_progress * 100, spans)
        if fraction <= 0.1:
            logger.info(
                "⏸️ Skipping BookOrbit reading session for '%s': BookOrbit already logged "
                "%.0f%% of %.2f%%->%.2f%% (leader '%s')",
                row.abs_id, (1 - fraction) * 100,
                row.start_progress * 100, row.end_progress * 100, row.leader_client,
            )
            return 0.0
        if fraction < 1.0:
            logger.info(
                "✂️ Trimming BookOrbit reading session for '%s' to %.0f%% of %ds: "
                "BookOrbit already logged the rest of %.2f%%->%.2f%%",
                row.abs_id, fraction * 100, duration,
                row.start_progress * 100, row.end_progress * 100,
            )
        return fraction

    def _deliver_reading_session(self, row, destination: str, duration: int) -> bool:
        """Post one buffered session to one destination. False means retry later."""
        client = self._reading_session_client(destination)
        if destination == "bookorbit":
            from src.services.bookorbit_session_service import BookOrbitSessionService
            leader = row.leader_client.lower()
            if (leader in {'bookorbit', 'kosync', 'bridgesync_plugin'}
                    or leader.startswith('kosync:')):
                self.database_service.mark_reading_session_delivered(row.id, destination, 'disabled')
                return True
            service = BookOrbitSessionService(self.database_service, client)
            identity = ['buffer', row.abs_id, row.id, row.last_event_at, row.start_progress, row.end_progress]
            event_id = service._key('export', row.bookorbit_book_id, identity)
            if service.exists(event_id):
                return service.deliver(event_id)
            try:
                scale = self._bookorbit_session_scale(row, duration)
            except Exception:
                return False  # Keep delivery pending; absence was not established.
            if scale <= 0:
                self.database_service.mark_reading_session_delivered(row.id, destination, "disabled")
                return True
            duration = max(1, int(duration * scale))
            payload = service.payload(row.last_event_at - duration, row.last_event_at, duration,
                                      row.start_progress, row.end_progress, row.session_type)
            book = self.database_service.get_book(row.abs_id) or row
            service.enqueue(book, row.bookorbit_book_id, payload, identity=identity)
            return service.deliver(event_id)
        # At-least-once delivery: a lost POST response may cause a duplicate.
        # Retain the row on any failure; local history was committed at close.
        return bool(client.create_reading_session(
            book_id=getattr(row, f"{destination}_book_id"),
            start_time=row.last_event_at - duration,
            end_time=row.last_event_at, start_progress=row.start_progress,
            end_progress=row.end_progress, book_type=row.session_type,
            end_location=row.end_location,
        ))

    def _flush_reading_sessions(self) -> None:
        """Close and deliver this user's sessions, only while the sync lock is held."""
        try:
            now = time.time()
            self._flush_bookorbit_sessions()
            self.database_service.close_reading_sessions(now, effective_session_gap_seconds())
            abs_client = self.active_abs_client
            if abs_client is not None and hasattr(abs_client, "close_idle_listening_sessions"):
                abs_client.close_idle_listening_sessions(effective_session_gap_seconds() * IDLE_CLOSE_PATIENCE)
            rows = self.database_service.get_pending_reading_sessions()
            for row in rows:
                duration = int(min(row.accumulated_seconds,
                                   max(0, row.last_event_at - row.started_at), MAX_SESSION_SECONDS))
                book_present = self.database_service.get_book(row.abs_id) is not None
                retry_later = False
                for destination, display, setting in self._SESSION_DESTINATIONS:
                    if getattr(row, f"{destination}_status") != "pending":
                        continue
                    delivery_key = f"reading-session-post:{destination}:{row.id}"
                    if (not env_truthy(setting, "true") or duration <= 0 or not book_present
                            or getattr(row, f"{destination}_book_id") is None):
                        self.database_service.mark_reading_session_delivered(
                            row.id, destination, "disabled")
                        continue
                    client = self._reading_session_client(destination)
                    if not client or not client.is_configured():
                        retry_later = True
                        continue
                    if self._deliver_reading_session(row, destination, duration):
                        self.database_service.mark_reading_session_delivered(
                            row.id, destination, "delivered")
                        get_persistent_condition_logger().resolve(
                            logger, delivery_key, "%s session delivery resumed for '%s'",
                            display, row.abs_id,
                        )
                    else:
                        retry_later = True
                        get_persistent_condition_logger().warn(
                            logger, delivery_key, "%s session delivery pending for '%s'; will retry",
                            display, row.abs_id,
                        )
                if retry_later:
                    self.database_service.record_reading_session_delivery_failure(row.id, now)
            get_persistent_condition_logger().resolve(
                logger, f"reading-session-flush:{get_current_user_id()}", "Reading session delivery resumed",
            )
        except Exception as exc:
            get_persistent_condition_logger().warn(
                logger, f"reading-session-flush:{get_current_user_id()}",
                "Reading session delivery failed: %s", exc, exc_info=True,
            )

    def _flush_bookorbit_sessions(self):
        """Schedule outbound statistics without importing BookOrbit sessions."""
        client = self.active_bookorbit_client
        if not env_truthy('BOOKORBIT_READING_SESSIONS', 'true') or not client or not client.is_configured():
            return
        uid = get_current_user_id()
        with self._bookorbit_stats_lock:
            if uid in self._bookorbit_stats_running:
                return
            self._bookorbit_stats_running.add(uid)
        context = _contextvars.copy_context()

        def run():
            try:
                self._replicate_bookorbit_sessions(client)
            except Exception:
                logger.warning('BookOrbit session replication failed for user %s; will retry', uid, exc_info=True)
            finally:
                with self._bookorbit_stats_lock:
                    self._bookorbit_stats_running.discard(uid)

        threading.Thread(target=context.run, args=(run,), daemon=True,
                         name=f'bookorbit-stats-{uid}').start()

    def _replicate_bookorbit_sessions(self, client):
        """Stats-only worker; isolated user context, no progress writers."""
        from src.services.bookorbit_session_service import BookOrbitSessionService
        from src.services.bookorbit_page_stat_service import BookOrbitPageStatService
        if env_truthy('BOOKORBIT_READING_SESSIONS', 'true'):
            BookOrbitSessionService(self.database_service, client).flush()
            BookOrbitPageStatService(self.database_service, client).flush()

    def _resolve_grimmory_ebook_id(self, book):
        """Resolve the Grimmory book ID for a book's ebook. Returns int or None."""
        # Fast path: book explicitly sourced from Grimmory
        if is_grimmory_source(getattr(book, 'ebook_source', None)) and getattr(book, 'ebook_source_id', None):
            try:
                return int(book.ebook_source_id)
            except (TypeError, ValueError):
                pass

        # Slow path: filename lookup (no cache refresh to avoid blocking sync)
        epub = getattr(book, 'original_ebook_filename', None) or getattr(book, 'ebook_filename', None)
        if not epub:
            return None

        booklore_client = self.active_booklore_client
        if not booklore_client:
            return None

        bl_book = booklore_client.find_book_by_filename(epub, allow_refresh=False)
        if bl_book and bl_book.get('id'):
            try:
                return int(bl_book['id'])
            except (TypeError, ValueError):
                pass

        return None

    @staticmethod
    def _reset_bookorbit_entries(book: Book, applicable_clients: dict) -> dict[str, bool]:
        """Put the book's BookOrbit entries back to unread and never-opened.

        The 0% write that runs before this stays as the fallback when the reset fails.
        The ebook and audio sides can share one entry, which is then reset once.
        """
        entries = {}
        results = {}
        for name in ('BookOrbit', 'BookOrbitAudio'):
            client = applicable_clients.get(name)
            if client is None:
                continue
            try:
                entry_id = client.resolve_bookorbit_book_id(book)
            except Exception as e:
                logger.warning(f"⚠️ Could not resolve the BookOrbit entry for '{name}': {e}", exc_info=True)
                results[name] = False
                continue
            if entry_id is not None:
                entries.setdefault(str(entry_id), client.client)
            else:
                results[name] = False
        for entry_id, bookorbit_client in entries.items():
            try:
                results[entry_id] = bool(bookorbit_client.reset_reading_state(entry_id))
                if results[entry_id]:
                    logger.info(
                        f"🧽 BookOrbit entry {entry_id} reset to unread for "
                        f"'{sanitize_log_data(book.abs_title)}'"
                    )
            except Exception as e:
                results[entry_id] = False
                logger.warning(f"⚠️ Error resetting BookOrbit entry {entry_id}: {e}", exc_info=True)
        return results

    def _linked_bookorbit_reset_sides(self, book: Book, user_id: int | None) -> dict[str, str]:
        """Identify the reader's resolved BookOrbit entries even without active clients."""
        sides = {}
        sync_mode = getattr(book, 'sync_mode', 'audiobook')
        ebook_source = (getattr(book, 'ebook_source', None) or '').lower()
        if sync_mode != 'audiobook_only' and ebook_source in ('', 'bookorbit'):
            ebook_id = self.database_service.resolve_bookorbit_ebook_id(user_id, book)
            if ebook_id:
                sides['BookOrbit'] = str(ebook_id)

        if sync_mode != 'ebook_only':
            if getattr(book, 'audio_source', None) == 'BookOrbit':
                audio_id = self.database_service.resolve_bookorbit_audio_id(user_id, book)
                if audio_id:
                    sides['BookOrbitAudio'] = str(audio_id)
            elif user_id is not None:
                companion_id = self.database_service.resolve_companion_audio(user_id, book, 'BookOrbit')
                if companion_id:
                    sides['BookOrbitAudio'] = str(companion_id)
        return sides

    def _hold_unrestored_clients(self, abs_id: str, config: dict, hold: dict) -> dict[str, ServiceState]:
        """Take the apps still at the place a restore left behind out of ``config``, and return them.

        Without this, an app that was unreachable during the restore would pull every
        other one forward again. One seen anywhere else has taken a position since, or is
        reading, and takes part as usual; that it accepted a write proves neither.
        One that could not be read then is judged from where it is first seen: that is where
        it was, not something the reader did since.
        """
        held = {}
        for client_name in [name for name in config if name.lower() in hold]:
            position = hold[client_name.lower()]
            current, no_record = config[client_name].current, config[client_name].follower_only
            # An app whose server does not answer can report 0%: that says nothing about its place.
            unclear = not no_record and not current.get("pct")
            if not position and not unclear:
                if no_record:
                    continue
                position = position_history.position_of(client_name, current)
                self.database_service.set_restore_hold(abs_id, client_name.lower(), position)
            if unclear or position_history.still_at(position, current):
                held[client_name] = config.pop(client_name)
                logger.info(f"↩️ '{abs_id}' '{client_name}' is still where it was before the restore; not following it")
            else:
                self.database_service.release_restore_hold(abs_id, client_name.lower())
        return held

    def restore_position(self, abs_id: str, entry_id: int, user_id: int | None = None, bundle=None,
                         shown_at: float | None = None) -> dict:
        """Move a book's linked apps back to one of the reader's history entries.

        ``shown_at`` is the entry's time as the reader saw it. ``bundle`` is the reader's own
        client bundle; without it the global clients are used. Raises position_history.RestoreError when nothing could be restored.
        """
        clients = bundle.sync_clients if bundle is not None else self.sync_clients
        tokens = []
        if bundle is not None:
            configured = {name: client for name, client in clients.items() if client.is_configured()}
            tokens = [
                (_sync_clients_override, _sync_clients_override.set(configured)),
                (_client_bundle_override, _client_bundle_override.set(bundle)),
                (_library_service_override, _library_service_override.set(getattr(bundle, "library_service", None))),
            ]
        user_token = set_current_user_id(user_id) if user_id is not None else None
        creds_token = set_current_user_credentials(bundle.credentials) if bundle is not None else None
        try:
            if not self._sync_lock.acquire(timeout=_RESTORE_LOCK_SECONDS):
                raise position_history.RestoreError("busy")
            try:
                return position_history.restore(self, abs_id, entry_id, user_id, clients, shown_at)
            finally:
                self._sync_lock.release()
                self._dispatch_pending_syncs()
        finally:
            for variable, token in tokens:
                variable.reset(token)
            if user_token is not None:
                reset_current_user_id(user_token)
            if creds_token is not None:
                reset_current_user_credentials(creds_token)

    @staticmethod
    def _reset_applicable_clients(book: Book, clients: dict) -> dict:
        """The clients a reset of ``book`` writes to: configured, right sync type, book supported."""
        def _client_is_configured(client) -> bool:
            is_configured = getattr(client, "is_configured", None)
            if not callable(is_configured):
                return True
            try:
                return bool(is_configured())
            except Exception as e:
                logger.debug("Skipping progress reset for client with failed configuration check: %s", e, exc_info=True)
                return False

        sync_type = 'ebook' if getattr(book, 'sync_mode', 'audiobook') == 'ebook_only' else 'audiobook'
        return {
            name: client for name, client in clients.items()
            if (
                _client_is_configured(client)
                and sync_type in client.get_supported_sync_types()
                and client.supports_book(book)
            )
        }

    def bookorbit_reset_applies(self, book: Book, user_id: int | None, sync_clients: dict) -> bool:
        """Whether this reader's reset would reach BookOrbit, by the same test clear_progress uses."""
        if self._linked_bookorbit_reset_sides(book, user_id):
            return True
        bookorbit = {name: client for name, client in (sync_clients or {}).items()
                     if name in ('BookOrbit', 'BookOrbitAudio')}
        return bool(self._reset_applicable_clients(book, bookorbit))

    def clear_progress(self, abs_id: str, user_id: int | None = None,
                       sync_clients: dict | None = None,
                       confirmed_bookorbit_mode: str | None = None,
                       personal_clients_available: bool = True) -> dict:
        """
        Clear progress data for a specific book and reset sync clients to 0%.

        Args:
            abs_id: The book ID to clear progress for
            user_id: When given, scope the state deletion to that user and leave
                the shared KOSync document (which other users may share) intact.
            sync_clients: When given, reset progress through this bundle (the
                acting user's clients) instead of the global/admin clients.
            confirmed_bookorbit_mode: The mode described to the reader, not
                an override. A mismatch aborts a BookOrbit-linked reset before writes.
            personal_clients_available: False when the route fell back to global
                clients; such clients must never perform a native state reset.

        Returns:
            dict: Summary of cleared data
        """
        try:
            logger.info(f"🧹 Clearing progress for book {sanitize_log_data(abs_id)}...")
            clients = sync_clients if sync_clients is not None else self.sync_clients

            # Acquire lock to prevent race conditions with active sync cycles
            with self._sync_lock:
                # Get the book first
                book = self.database_service.get_book(abs_id)
                if not book:
                    raise ValueError(f"Book not found: {abs_id}")

                applicable_clients = self._reset_applicable_clients(book, clients)
                linked_sides = self._linked_bookorbit_reset_sides(book, user_id)
                bookorbit_involved = bool(linked_sides or
                                          {'BookOrbit', 'BookOrbitAudio'}.intersection(applicable_clients))
                mode = None
                if bookorbit_involved:
                    mode = bookorbit_reset_mode(self.database_service, user_id)
                    if confirmed_bookorbit_mode is not None and confirmed_bookorbit_mode != mode:
                        return {'confirmation_required': True}
                    # Never apply a reader's destructive preference to global clients.
                    if mode == BOOKORBIT_CLEAR_STATE and (sync_clients is None or not personal_clients_available):
                        return {'personal_clients_unavailable': True}

                # Keep the place being cleared, so the reader can go back to it.
                try:
                    position_history.record_reader_action(self.database_service, book, "clear", 0.0, user_id)
                except Exception as e:
                    logger.warning("Position history was not recorded for '%s': %s", sanitize_log_data(abs_id), e, exc_info=True)

                # Clear states for this book (scoped to the user when given)
                cleared_count = self.database_service.delete_states_for_book(abs_id, user_id=user_id)
                logger.info(f"💾 Cleared {cleared_count} state records from database")

                # Tell the reader devices to forget this book's status too, so a
                # cleared book reads as never opened rather than keeping the
                # 'complete' that prompted the clear (the usual reason for one is
                # about to re-read it). This runs BEFORE the KosyncDocument delete
                # below, which is what resolves the book's document hashes.
                if user_preference_enabled('KOREADER_STATUS_SYNC_ENABLED', 'true', self.database_service):
                    try:
                        cleared_hashes = self.database_service.record_koreader_status_for_book(
                            abs_id,
                            status=self.database_service.KOREADER_STATUS_CLEARED,
                            device_key='bridge',
                            user_id=user_id,
                        )
                        if cleared_hashes:
                            logger.info(
                                f"🧽 KOReader status cleared for {cleared_hashes} document hash(es) "
                                f"of '{sanitize_log_data(abs_id)}'"
                            )
                    except Exception as e:
                        logger.warning(
                            f"⚠️ Could not clear KOReader status for '{sanitize_log_data(abs_id)}': {e}",
                            exc_info=True,
                        )

                # Delete the shared KOSync document only for an unscoped/global clear
                # (a per-user clear must not wipe a document other users may share).
                if book.kosync_doc_id and user_id is None:
                    deleted = self.database_service.delete_kosync_document(book.kosync_doc_id)
                    if deleted:
                        logger.info(f"🗑️ Deleted KOSync document record: {book.kosync_doc_id}")

                # Reset all sync clients to 0% progress
                reset_results = {}
                locator = LocatorResult(percentage=0.0)
                request = UpdateProgressRequest(locator_result=locator, txt="", previous_location=None)

                for client_name, client in applicable_clients.items():
                    if client_name == 'ABS' and book.sync_mode == 'ebook_only':
                        logger.debug(f"'{book.abs_title}' Ebook-only mode - skipping ABS progress reset")
                        continue
                    try:
                        result = client.update_progress(book, request)
                        self._record_bridge_write(client_name, book.abs_id, result)
                        if client_name in ('Hardcover', 'StoryGraph') and getattr(result, 'skipped', False) is True:
                            logger.info(f"⏭️ '{client_name}' left alone: this book is not posted there")
                            continue
                        reset_results[client_name] = {
                            'success': result.success,
                            'message': 'Reset to 0%' if result.success else 'Failed to reset'
                        }
                        if result.success:
                            logger.info(f"✅ Reset '{client_name}' to 0%")
                        else:
                            logger.warning(f"⚠️ Failed to reset '{client_name}'")
                    except Exception as e:
                        reset_results[client_name] = {
                            'success': False,
                            'message': str(e)
                        }
                        logger.warning(f"⚠️ Error resetting '{client_name}': {e}", exc_info=True)

                bookorbit_reset_results = {}
                bookorbit_reset_skipped = []
                if mode == BOOKORBIT_CLEAR_STATE:
                    bookorbit_reset_results = self._reset_bookorbit_entries(book, applicable_clients)
                    # A disabled side sharing an entry already attempted through
                    # the other side does not represent an additional native reset.
                    bookorbit_reset_skipped = [
                        name for name, entry_id in linked_sides.items()
                        if name not in applicable_clients and entry_id not in bookorbit_reset_results
                    ]
                    if bookorbit_reset_skipped:
                        logger.warning("BookOrbit reading-state reset skipped for '%s': %s",
                                       sanitize_log_data(abs_id), ", ".join(bookorbit_reset_skipped))

                reset_time = time.time()
                reset_snapshots_saved = 0
                for client_name, result_info in reset_results.items():
                    if not result_info.get('success'):
                        continue
                    state_data = {'pct': 0.0, 'service_updated_at': reset_time}
                    try:
                        self.database_service.save_state(State(
                            abs_id=book.abs_id,
                            client_name=client_name.lower(),
                            last_updated=reset_time,
                            percentage=0.0,
                            timestamp=0.0,
                            xpath="",
                            cfi="",
                            user_id=user_id,
                            **state_metadata_kwargs(state_data),
                        ))
                        reset_snapshots_saved += 1
                    except Exception as e:
                        logger.debug(f"Could not persist reset snapshot for '{client_name}': {e}")

                kosync_progress_rows_reset = 0
                reset_user_kosync_progress = getattr(
                    self.database_service, "reset_user_kosync_progress_for_book", None
                )
                if callable(reset_user_kosync_progress):
                    try:
                        kosync_progress_rows_reset = reset_user_kosync_progress(abs_id, user_id=user_id)
                        if not isinstance(kosync_progress_rows_reset, (int, float)):
                            kosync_progress_rows_reset = 0
                        if kosync_progress_rows_reset:
                            logger.info(
                                f"Reset {kosync_progress_rows_reset} user-scoped KoSync progress row(s)"
                            )
                    except Exception as e:
                        logger.debug(f"Could not reset user-scoped KoSync progress rows: {e}")

                summary = {
                    'book_id': abs_id,
                    'book_title': book.abs_title,
                    'database_states_cleared': cleared_count,
                    'database_reset_snapshots_saved': reset_snapshots_saved,
                    'kosync_progress_rows_reset': kosync_progress_rows_reset,
                    'client_reset_results': reset_results,
                    'bookorbit_reset_results': bookorbit_reset_results,
                    'bookorbit_reset_skipped': bookorbit_reset_skipped,
                    'successful_resets': sum(1 for r in reset_results.values() if r['success']),
                    'total_clients': len(reset_results)
                }

                # [CHANGED LOGIC] Handle book status update based on alignment presence and user setting
                smart_reset = env_truthy('REPROCESS_ON_CLEAR_IF_NO_ALIGNMENT', 'true')

                if getattr(book, 'sync_mode', 'audiobook') == 'audiobook_only':
                    # Audio-only mappings never need alignment or EPUB recovery.
                    book.status = 'active'
                    self.database_service.save_book(book)
                    logger.info("   ✅ Audio-only mapping remains active after progress reset")
                elif smart_reset:
                    # Check if we already have a valid alignment map in the DB
                    has_alignment = False
                    if self.alignment_service:
                        has_alignment = bool(self.alignment_service._get_alignment(abs_id))

                    if has_alignment:
                        # If we have an alignment, just ensure the book is active.
                        # DO NOT set to 'pending' - this prevents re-transcription.
                        if book.status != 'active':
                            book.status = 'active'
                            self.database_service.save_book(book)
                        logger.info("   ✅ Alignment map exists — Reset progress to 0% without triggering re-transcription")
                    else:
                        # Only trigger a full re-process if we lack alignment data
                        book.status = 'pending'
                        self.database_service.save_book(book)
                        logger.info("   ⚡ Book marked as 'pending' to trigger alignment check")
                else:
                    # Legacy or explicit "just clear 0" behavior
                    # If smart reset is disabled, we still want to ensure it's at least active
                    if book.status != 'active':
                        book.status = 'active'
                        self.database_service.save_book(book)
                    logger.info("   ✅ Reset progress to 0% (Smart re-process disabled)")

                if not bookorbit_reset_skipped:
                    logger.info(f"✅ Progress clearing completed for '{sanitize_log_data(book.abs_title)}'")
                logger.info(f"   Database states cleared: {cleared_count}")
                logger.info(f"   Client resets: {summary['successful_resets']}/{summary['total_clients']} successful")

                return summary

        except Exception as e:
            error_msg = f"Error clearing progress for {abs_id}: {e}"
            logger.error(error_msg, exc_info=True)
            raise RuntimeError(error_msg) from e
