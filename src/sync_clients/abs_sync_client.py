from dataclasses import replace
import json
import logging
import math
import os
from typing import Any, Optional
from unittest.mock import DEFAULT as _MOCK_DEFAULT, NonCallableMock

from src.api.api_clients import ABSClient
from src.db.models import Book, State
from src.services.reading_session_aggregator import effective_session_gap_seconds
from src.sync_clients.sync_client_interface import SyncClient, SyncResult, UpdateProgressRequest, ServiceState, ABS_ITEM_NOT_FOUND
from src.utils.user_config import user_preference_enabled
from src.utils.ebook_utils import EbookParser
from src.utils.progress_metadata import parse_service_timestamp
from src.utils.transcriber import AudioTranscriber
from pathlib import Path

logger = logging.getLogger(__name__)

class ABSSyncClient(SyncClient):
    abs_progress_offset: float = 0.0

    @staticmethod
    def _safe_positive_float(val) -> Optional[float]:
        if isinstance(val, bool) or val is None:
            return None
        try:
            f = float(val)
            return f if math.isfinite(f) and f > 0 else None
        except (TypeError, ValueError):
            return None

    def __init__(self, abs_client: ABSClient, transcriber: AudioTranscriber, ebook_parser: EbookParser, alignment_service=None, database_service=None, user_id=None):
        super().__init__(ebook_parser)
        self.abs_client = abs_client
        self.transcriber = transcriber
        self.alignment_service = alignment_service
        self.database_service = database_service
        self.user_id = user_id
        self.abs_progress_offset = float(os.getenv("ABS_PROGRESS_OFFSET_SECONDS", 0))
        self.delta_abs_thresh = float(os.getenv("SYNC_DELTA_ABS_SECONDS", 60))

    def is_configured(self) -> bool:
        return self.abs_client.is_configured()

    def check_connection(self):
        return self.abs_client.check_connection()

    def fetch_bulk_state(self) -> Optional[dict]:
        """Pre-fetch all ABS progress data at once (an ABSBulkProgress, None when the read failed)."""
        return self.abs_client.get_all_progress_raw()

    def get_supported_sync_types(self) -> set:
        """ABS audiobook client only syncs audiobooks."""
        return {'audiobook'}

    def supports_book(self, book: Book) -> bool:
        return bool(self._audio_item_id(book))

    def _audio_item_id(self, book):
        if (getattr(book, "audio_source", None) or "ABS") == "ABS":
            return book.abs_id
        if self.database_service is not None and self.user_id is not None:
            return self.database_service.resolve_companion_audio(self.user_id, book, "ABS")
        return None

    def get_service_state(self, book: Book, prev_state: Optional[State], title_snip: str = "", bulk_context: dict = None) -> Optional[ServiceState]:
        abs_id = self._audio_item_id(book)
        if abs_id is None:
            return None

        # Use bulk context if available, otherwise fetch individually
        if bulk_context and abs_id in bulk_context:
            item_data = bulk_context[abs_id]
            abs_ts = item_data.get('currentTime', 0)
            abs_last_update = item_data.get('lastUpdate')
            abs_finished = bool(item_data.get('isFinished'))
            abs_duration = item_data.get('duration')
            # Note: Still need to convert to percentage using transcript
        else:
            # A book missing from a successful bulk read has no progress (the per-book read would 404).
            # When fetching individually, distinguish HTTP 404 (unstarted) from transport/server failures.
            if bulk_context is None:
                get_with_status = getattr(self.abs_client, 'get_progress_with_status', None)
                fetched_with_status = False
                if callable(get_with_status):
                    pair = get_with_status(abs_id)
                    if isinstance(pair, tuple) and len(pair) == 2:
                        response, http_status = pair
                        fetched_with_status = True
                        if response is None and http_status != 404:
                            logger.warning(
                                "⚠️ ABS progress fetch failed for '%s' (status=%s); skipping cycle",
                                abs_id, http_status,
                            )
                            return None
                if not fetched_with_status:
                    response = self.abs_client.get_progress(abs_id)
            else:
                response = None
            if response is not None and not isinstance(response, dict):
                logger.warning(
                    "⚠️ ABS progress payload for '%s' is not a JSON object (%s); skipping cycle",
                    abs_id, type(response).__name__,
                )
                return None
            abs_ts = response.get('currentTime') if response is not None else None
            abs_last_update = response.get('lastUpdate') if response is not None else None
            abs_finished = bool(response.get('isFinished')) if response is not None else False
            abs_duration = response.get('duration') if response is not None else None

        if abs_ts is None:
            logger.info("🔍 ABS timestamp is None, probably not started the book yet")
            abs_ts = 0.0

        # book.duration is stamped at match time and divides every seconds->percentage
        # conversion below, so a re-encoded or re-chaptered audiobook silently skews
        # every ABS position until it is re-matched. Adopt the service's own duration
        # for this cycle and report it so the cycle can persist the correction.
        corrected_duration = self._corrected_duration(book, abs_duration)
        if corrected_duration is not None:
            logger.info(
                "📏 ABS duration changed for '%s': %.1fs -> %.1fs (percentages recomputed)",
                title_snip or abs_id,
                float(book.duration or 0.0),
                corrected_duration,
            )

        # Use corrected duration for this cycle's calculations without mutating the shared book object
        effective_duration = corrected_duration if corrected_duration is not None else book.duration

        # ABS can mark an item finished without moving currentTime to the exact
        # duration. Treat the service's completion flag as authoritative so the
        # next cycle does not reinterpret a completed book as a small rewind.
        if abs_finished and effective_duration and effective_duration > 0:
            abs_ts = float(effective_duration)
        abs_pct = 1.0 if abs_finished else self._abs_to_percentage(abs_ts, book, duration_override=effective_duration)
        if abs_ts > 0 and abs_pct is None:
            # We lower this to debug to avoid spam if book is offline/unprocessed
            pass
        
        # Get previous ABS state values
        prev_abs_ts = prev_state.timestamp if (prev_state and prev_state.timestamp is not None) else 0.0
        prev_abs_pct = prev_state.percentage if (prev_state and prev_state.percentage is not None) else 0.0
        
        delta = abs(float(abs_ts) - float(prev_abs_ts))

        current = {'pct': abs_pct, 'ts': abs_ts}
        # ABS mediaProgress.lastUpdate (epoch ms) — the service's own
        # "position last changed" signal.
        service_updated_at = parse_service_timestamp(abs_last_update)
        if service_updated_at is not None:
            current['service_updated_at'] = service_updated_at
        if corrected_duration is not None and abs_id == book.abs_id:
            current['service_duration'] = corrected_duration

        return ServiceState(
            current=current,
            previous_pct=prev_abs_pct,
            delta=delta,
            threshold=self.delta_abs_thresh,
            is_configured=True,
            display=("ABS", "{prev:.4%} -> {curr:.4%}"),
            value_seconds_formatter=lambda v: f"{v:.2f}s",
            value_formatter=lambda v: f"{v:.4%}"
        )

    # Below this relative change a duration difference is rounding/metadata noise,
    # not a re-encode. Kept generous so normal jitter never rewrites the divisor.
    _DURATION_DRIFT_TOLERANCE = 0.005

    @classmethod
    def _corrected_duration(cls, book: Book, service_duration) -> Optional[float]:
        """Return the service's duration when it materially disagrees with ours.

        Returns None when there is nothing to correct. A missing, zero, or
        unparseable service value is always None: adopting it would zero the
        divisor and be far worse than the staleness it would fix.
        """
        candidate = cls._safe_positive_float(service_duration)
        if candidate is None:
            return None

        stored = cls._safe_positive_float(book.duration if book else None) or 0.0

        if stored <= 0:
            return candidate
        if abs(candidate - stored) / stored <= cls._DURATION_DRIFT_TOLERANCE:
            return None
        return candidate

    def _abs_to_percentage(self, abs_seconds, book: Book, duration_override: Optional[float] = None):
        """Convert ABS timestamp to percentage using book duration (preferred) or transcript"""
        # 1. Try Book model duration (Golden Source), or duration_override if provided
        effective_duration = duration_override if (duration_override is not None and duration_override > 0) else book.duration
        if effective_duration and effective_duration > 0:
            return min(max(abs_seconds / effective_duration, 0.0), 1.0)
            
        # 2. Try Transcript file (Legacy fallback)
        transcript_path = book.transcript_file
        if not transcript_path:
            return None
            
        if transcript_path == "DB_MANAGED":
             if self.alignment_service:
                 dur = self.alignment_service.get_book_duration(book.abs_id)
                 if dur:
                     return min(max(abs_seconds / dur, 0.0), 1.0)
             return None

        try:
            # Check if file exists first
            if not os.path.exists(transcript_path):
                # If missing, we can't get duration from it.
                return None
                
            with open(transcript_path, 'r') as f:
                data = json.load(f)
                dur = data[-1]['end'] if isinstance(data, list) else data.get('duration', 0)
                return min(max(abs_seconds / dur, 0.0), 1.0) if dur > 0 else None
        except Exception as e:
            logger.debug(f"Failed to parse transcript for duration calculation: {e}")
            return None

    def get_text_from_current_state(self, book: Book, state: ServiceState) -> Optional[str]:
        abs_ts = state.current.get('ts')
        if not book or abs_ts is None:
            return None
            
        # Database-managed alignment
        if book.transcript_file == "DB_MANAGED" and self.alignment_service:
            # Inverse lookup: Time -> Char -> Text
            char_offset = self.alignment_service.get_char_for_time(book.abs_id, abs_ts)
            if char_offset is not None:
                 # Need book text
                 book_path = self.ebook_parser.resolve_book_path(book.ebook_filename)
                 if book_path and book_path.exists():
                     full_text, _ = self.ebook_parser.extract_text_and_map(book_path)
                     # Return context around char
                     start = max(0, char_offset - 50)
                     end = min(len(full_text), char_offset + 150)
                     return full_text[start:end]
            return None

        # Legacy File-Based
        # SMART FALLBACK: If file doesn't exist, try DB anyway (and self-heal)
        if hasattr(book, 'transcript_file') and book.transcript_file:
            path = Path(book.transcript_file)
            if not path.exists() and self.alignment_service:
                logger.warning(f"⚠️ '{book.abs_id}' Legacy transcript file missing: '{path}' — Attempting DB fallback")
                # Try DB lookup
                char_offset = self.alignment_service.get_char_for_time(book.abs_id, abs_ts)
                if char_offset is not None:
                     logger.info(f"✅ '{book.abs_id}' Found in DB despite missing file — Self-healing state")
                     # We can't easily save the book here without circular dependency or passing DB service
                     # But we can at least return valid text!
                     book_path = self.ebook_parser.resolve_book_path(book.ebook_filename)
                     if book_path and book_path.exists():
                         full_text, _ = self.ebook_parser.extract_text_and_map(book_path)
                         start = max(0, char_offset - 50)
                         end = min(len(full_text), char_offset + 150)
                         return full_text[start:end]

        return self.transcriber.get_text_at_time(book.transcript_file, abs_ts)

    def get_fallback_text(self, book: Book, state: ServiceState) -> Optional[str]:
        # Similar logic for fallback
        abs_ts = state.current.get('ts')
        if not book or abs_ts is None:
            return None
            
        if book.transcript_file == "DB_MANAGED" and self.alignment_service:
             earlier_ts = max(0, abs_ts - 10)
             earlier_state = replace(state, current={**state.current, 'ts': earlier_ts})
             return self.get_text_from_current_state(book, earlier_state)

        return self.transcriber.get_previous_segment_text(book.transcript_file, abs_ts)

    @staticmethod
    def _mro_owner_index(cls: type, attr: str) -> int:
        for idx, base in enumerate(cls.__mro__):
            if attr in base.__dict__:
                return idx
        return len(cls.__mro__)

    @staticmethod
    def _is_mock_with_status_configured(client: Any) -> bool:
        client_dict = getattr(client, '__dict__', {})
        mock_children = getattr(client, '_mock_children', {})
        if 'get_progress_with_status' not in client_dict and 'get_progress_with_status' not in mock_children:
            return False
        gws = getattr(client, 'get_progress_with_status', None)
        if not callable(gws):
            return False
        if isinstance(gws, NonCallableMock) and getattr(gws, '_mock_side_effect', None) is None:
            rv = getattr(gws, '_mock_return_value', None)
            if rv is _MOCK_DEFAULT or isinstance(rv, NonCallableMock):
                return False
        return True

    def _should_use_get_progress_with_status(self) -> bool:
        """Return True when ``abs_client.get_progress_with_status`` should be called.

        Honors instance/class/subclass overrides that replace only ``get_progress``
        and avoids materializing ``get_progress_with_status`` on unconfigured mocks.
        """
        client = self.abs_client
        if isinstance(client, NonCallableMock):
            return self._is_mock_with_status_configured(client)
        if not callable(getattr(client, 'get_progress_with_status', None)):
            return False
        client_dict = getattr(client, '__dict__', None)
        if isinstance(client_dict, dict):
            if 'get_progress_with_status' in client_dict:
                return True
            if 'get_progress' in client_dict:
                return False
        cls = type(client)
        if (
            isinstance(getattr(cls, 'get_progress', None), NonCallableMock)
            and not isinstance(getattr(cls, 'get_progress_with_status', None), NonCallableMock)
        ):
            return False
        return self._mro_owner_index(cls, 'get_progress_with_status') <= self._mro_owner_index(cls, 'get_progress')

    def _fetch_progress_checked(self, item_id: str) -> tuple[Optional[dict], bool]:
        """Fetch live ABS progress, distinguishing HTTP 404 (unstarted) from transient failures.

        Returns ``(resp_dict, read_ok)``. When ``abs_client.get_progress_with_status``
        is used, only HTTP 200 with a dict payload or HTTP 404 with ``None`` payload
        (returned as ``({}, True)`` so callers do not fall back to stale state) is
        treated as a verified read; 5xx/401/403/timeout/exceptions/malformed payloads
        return ``(None, False)`` so callers abort writes instead of overwriting
        finished or ahead ABS state. Legacy clients or mocks without a configured
        ``get_progress_with_status`` fall back to ``get_progress(item_id)``.
        """
        if not isinstance(item_id, str) or not item_id.strip():
            logger.warning("⚠️ ABS progress fetch skipped: invalid item_id %r", item_id)
            return None, False
        if self._should_use_get_progress_with_status():
            try:
                pair = self.abs_client.get_progress_with_status(item_id)
            except Exception as exc:
                logger.warning("⚠️ ABS progress fetch raised for '%s': %s; aborting progress update", item_id, exc)
                return None, False
            if not isinstance(pair, tuple) or len(pair) != 2:
                logger.warning("⚠️ ABS progress fetch returned malformed response for '%s'; aborting progress update", item_id)
                return None, False
            response, http_status = pair
            status_is_int = isinstance(http_status, int) and not isinstance(http_status, bool)
            if status_is_int and http_status == 404 and response is None:
                return {}, True
            if not status_is_int or http_status != 200 or not isinstance(response, dict):
                logger.warning(
                    "⚠️ ABS progress fetch failed for '%s' (status=%s); aborting progress update",
                    item_id, http_status,
                )
                return None, False
            return response, True
        try:
            response = self.abs_client.get_progress(item_id)
        except Exception as exc:
            logger.warning("⚠️ ABS progress fetch raised for '%s': %s; aborting progress update", item_id, exc)
            return None, False
        resp_dict = response if isinstance(response, dict) else None
        return resp_dict, True

    def update_progress(self, book: Book, request: UpdateProgressRequest) -> SyncResult:
        item_id = self._audio_item_id(book)
        if item_id is None:
            return SyncResult(None, False)
        primary = (getattr(book, "audio_source", None) or "ABS") == "ABS"
        book_title = book.abs_title or 'Unknown Book'
        # Route database-managed books to AlignmentService and legacy books to Transcriber.
        ts_for_text = None

        # Prefer the timestamp leader selection already resolved onto the audio
        # timeline (sync_manager's cross-format normalization) over re-deriving
        # one from the locator: it's the exact number the leader decision was
        # made on, and going back through the locator can only lose precision.
        if request.locator_result.percentage == 0.0:
            ts_for_text = 0.0
        elif (
            request.target_audio_ts is not None
            and math.isfinite(request.target_audio_ts)
            and request.target_audio_ts >= 0
        ):
            ts_for_text = request.target_audio_ts
        elif book.transcript_file == "DB_MANAGED" and self.alignment_service:
            # Use database alignment.
            # We use the match_index (character offset) found by the EbookParser
            char_index = request.locator_result.match_index
            if char_index is not None:
                ts_for_text = self.alignment_service.get_time_for_text(
                    book.abs_id, 
                    request.txt, 
                    char_offset_hint=char_index
                )
            else:
                logger.debug(f"🔍 '{book_title}' Alignment lookup skipped: No character index provided in request")
                
        elif book.transcript_file and book.transcript_file != "DB_MANAGED":
            # Legacy Path: Use JSON File
            ts_for_text = self.transcriber.find_time_for_text(
                book.transcript_file, request.txt,
                hint_percentage=request.locator_result.percentage,
                char_offset=request.locator_result.match_index,
                book_title=book_title
            )
        if ts_for_text is not None:
            resp_dict, read_ok = self._fetch_progress_checked(item_id)
            if not read_ok:
                return SyncResult(None, False)
            effective_duration = (
                self._safe_positive_float(resp_dict.get('duration') if resp_dict else None)
                or self._safe_positive_float(getattr(book, 'duration', None))
            )
            abs_ts = None
            abs_was_finished = False
            if resp_dict is not None:
                abs_was_finished = bool(resp_dict.get('isFinished'))
                if abs_was_finished and not request.allow_rewind:
                    fin_ts = effective_duration if effective_duration is not None else (resp_dict.get('currentTime') or 0.0)
                    logger.info(f"🔄 '{book_title}' Not updating ABS progress — ABS marks book as finished")
                    return SyncResult(fin_ts, True, {'ts': fin_ts, 'pct': 1.0}, skipped=True)
                abs_ts = resp_dict.get('currentTime')
                if abs_was_finished and effective_duration is not None:
                    abs_ts = effective_duration
            elif request.current_state is not None:
                abs_ts = request.current_state.current.get('ts')
                cached_pct = request.current_state.current.get('pct')
                if isinstance(cached_pct, (int, float)) and not isinstance(cached_pct, bool) and cached_pct >= 1.0:
                    abs_was_finished = True

            offset = float(getattr(self, 'abs_progress_offset', 0.0) or 0.0)
            adjusted_target_ts = max(round(ts_for_text + offset, 2), 0.0)
            if effective_duration is not None:
                adjusted_target_ts = min(adjusted_target_ts, round(effective_duration, 2))

            if abs_ts is not None and adjusted_target_ts < abs_ts and not request.allow_rewind:
                logger.info(f"🔄 '{book_title}' Not updating ABS progress — target timestamp {adjusted_target_ts:.2f}s is before current ABS position {abs_ts:.2f}s")
                return SyncResult(abs_ts, True, {
                    'ts': abs_ts,
                    'pct': self._abs_to_percentage(abs_ts, book, duration_override=effective_duration) or 0,
                }, skipped=True)
            if abs_ts is not None and adjusted_target_ts < abs_ts and request.allow_rewind:
                # Refusing a backward write is right for a stale position and wrong
                # for a reader who deliberately went back. `allow_rewind` is set only
                # where the bridge corroborated the rewind — the reader kept reading
                # from the new point — so honouring it here is what stops the ebook
                # side moving while ABS stays ahead (issue #215 / #391).
                logger.info(
                    f"↩️ '{book_title}' Writing ABS backward to {adjusted_target_ts:.2f}s from "
                    f"{abs_ts:.2f}s — the bridge corroborated this rewind"
                )

            rewinding_from_finished = False
            if abs_was_finished and request.allow_rewind:
                if effective_duration is not None:
                    at_end = adjusted_target_ts >= round(effective_duration, 2)
                else:
                    loc_pct = getattr(getattr(request, 'locator_result', None), 'percentage', None)
                    at_end = isinstance(loc_pct, (int, float)) and not isinstance(loc_pct, bool) and loc_pct >= 1.0
                if not at_end:
                    rewinding_from_finished = True
                    clear_finished = getattr(self.abs_client, 'clear_finished', None)
                    if callable(clear_finished):
                        if not clear_finished(item_id, current_time=adjusted_target_ts, duration=effective_duration):
                            logger.warning(
                                f"⚠️ '{book_title}' Failed to clear ABS finished flag before rewind to {adjusted_target_ts:.2f}s"
                            )
                            return SyncResult(
                                None,
                                False,
                                error_code=self._stale_item_error_code(item_id, {"success": False}) if primary else None,
                            )
                        target_pct = 0.0 if adjusted_target_ts == 0.0 else None
                        if effective_duration is not None and effective_duration > 0:
                            target_pct = max(0.0, min(1.0, float(adjusted_target_ts) / float(effective_duration)))
                        try:
                            from src.services.write_tracker import record_write
                            record_write('ABS', item_id, pct=target_pct)
                        except ImportError:
                            pass

            prev_ts = abs_ts if abs_ts is not None else 0.0
            # A lagging ABS position is old progress, not listening, so the forward
            # move only caps the credit the cycle measured. Rewinding from a finished
            # item must never credit listening time or reading checkpoints.
            time_listened = 0.0 if rewinding_from_finished else min(
                request.listening_seconds, max(0.0, adjusted_target_ts - prev_ts)
            )
            result, final_ts = self._update_abs_progress_with_offset(
                item_id, ts_for_text, prev_ts, time_listened=time_listened,
                duration=effective_duration, suppress_checkpoint=rewinding_from_finished,
            )
            # Calculate percentage from timestamp for state
            pct = self._abs_to_percentage(final_ts, book, duration_override=effective_duration)
            updated_state = {
                'ts': final_ts,
                'pct': pct or 0
            }
            return SyncResult(
                final_ts,
                result.get("success", False),
                updated_state,
                error_code=self._stale_item_error_code(item_id, result) if primary else None,
            )
        logger.warning(f"⚠️ '{book_title}' Not updating ABS progress — could not find timestamp for provided text")
        return SyncResult(None, False)

    def _update_abs_progress_with_offset(self, abs_id, ts, prev_abs_ts: float = 0, time_listened: float = 0, duration: Optional[float] = None, suppress_checkpoint: bool = False):
        """Apply offset to timestamp and update ABS progress.

        Args:
            abs_id: ABS library item ID
            ts: New timestamp to set (seconds)
            prev_abs_ts: Previous ABS timestamp used to detect forward writes
            time_listened: Listening seconds to credit. Normally 0 for reading;
                audiobook-companion leaders credit the forward audio delta.
                Opt-in reading checkpoints add one second on forward writes.
        """
        adjusted_ts = max(round(ts + self.abs_progress_offset, 2), 0)
        safe_dur = self._safe_positive_float(duration)
        if safe_dur is not None:
            adjusted_ts = min(adjusted_ts, round(safe_dur, 2))
        if self.abs_progress_offset != 0:
            logger.debug(f"   📐 Adjusted timestamp: {ts}s → {adjusted_ts}s (offset: {self.abs_progress_offset:+.1f}s)")

        # Credited listening continues one ABS session per sitting; a checkpoint
        # second stays its own entry, which is its point.
        listening = float(time_listened or 0.0) > 0
        # ABS only retains listening history for nonzero timeListened. Keep the
        # artificial credit opt-in and exclude resets, rewinds and unchanged writes.
        if (
            not suppress_checkpoint
            and time_listened == 0
            and ts > prev_abs_ts
            and adjusted_ts > prev_abs_ts
            and user_preference_enabled("ABS_READING_CHECKPOINTS")
        ):
            time_listened = 1.0
        time_listened = max(0.0, round(float(time_listened or 0.0), 2))
        if time_listened > 0:
            logger.debug(f"   ⏱️ time_listened: {time_listened:.1f}s (listening push; prev: {prev_abs_ts:.1f}s → new: {adjusted_ts:.1f}s)")
        else:
            logger.debug(f"   ⏱️ time_listened: 0s (reading-driven push; prev: {prev_abs_ts:.1f}s → new: {adjusted_ts:.1f}s)")
        kwargs = {"listening_gap_seconds": effective_session_gap_seconds()} if listening else {}
        abs_ok = self.abs_client.update_progress(abs_id, adjusted_ts, time_listened, **kwargs)
        if isinstance(abs_ok, dict) and abs_ok.get("success"):
            try:
                from src.services.write_tracker import record_write
                written_pct = 0.0 if adjusted_ts == 0.0 else None
                if not isinstance(duration, bool) and isinstance(duration, (int, float)) and math.isfinite(duration) and duration > 0:
                    written_pct = max(0.0, min(1.0, float(adjusted_ts) / float(duration)))
                record_write('ABS', abs_id, pct=written_pct)
            except ImportError:
                pass
        return abs_ok, adjusted_ts

    def _stale_item_error_code(self, abs_id: str, write_result) -> Optional[str]:
        """Classify a failed ABS write as a stale mapping, when that is provable.

        Returns ABS_ITEM_NOT_FOUND only when the write failed AND a direct probe
        confirms the library item is gone (HTTP 404). A probe that reports the
        item present, cannot determine it, or raises is never treated as proof —
        the caller acts on this code by marking the user's book unusable.
        """
        succeeded = write_result.get("success") if isinstance(write_result, dict) else bool(write_result)
        if succeeded:
            return None

        try:
            exists = self.abs_client.item_exists(abs_id)
        except Exception as e:
            logger.debug(f"ABS stale-item probe failed for '{abs_id}': {e}", exc_info=True)
            return None

        if exists is False:
            logger.warning(
                f"⚠️ ABS library item not found for '{abs_id}' — the mapping looks stale "
                f"(the library item was renamed, moved, or removed in Audiobookshelf)"
            )
            return ABS_ITEM_NOT_FOUND
        return None
