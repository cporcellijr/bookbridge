"""
ABS Socket.IO Listener — real-time progress sync via Audiobookshelf websocket.

Connects to ABS as a Socket.IO client, listens for `user_item_progress_updated`
events, and triggers instant sync with debounce to avoid hammering downstream
services during active playback.
"""

import base64
import json
import logging
import math
import os
import threading
import time
from urllib.parse import urlparse

import requests
import socketio

from src.services import observation_trail
from src.services.playback_service import get_playback_service
from src.services.write_tracker import get_recent_write, is_own_write
from src.utils.logging_utils import get_persistent_condition_logger

logger = logging.getLogger(__name__)

_DEFAULT_DEBOUNCE_SECONDS = 30
_SELF_WRITE_SLACK_SECONDS = 60

def _get_debounce_window() -> int:
    """Return the current ABS Socket.IO debounce interval in seconds."""
    try:
        value = int(
            os.environ.get(
                "ABS_SOCKET_DEBOUNCE_SECONDS",
                str(_DEFAULT_DEBOUNCE_SECONDS),
            )
        )
        return max(0, value)
    except ValueError:
        return _DEFAULT_DEBOUNCE_SECONDS


class ABSSocketListener:
    """Persistent Socket.IO connection to Audiobookshelf for real-time sync."""

    _CATCH_UP_COOLDOWN_SECONDS = 30.0

    def __init__(
        self,
        abs_server_url: str,
        abs_api_token: str,
        database_service,
        sync_manager,
        user_id=None,
        catch_up_on_init: bool = False,
    ):
        self._server_url = abs_server_url.rstrip("/")
        if self._server_url.endswith("/api"):
            self._server_url = self._server_url[:-4]
        raw_tok = str(abs_api_token or "").strip()
        if raw_tok.lower().startswith("bearer "):
            raw_tok = raw_tok[7:].strip()
        self._api_token = raw_tok
        self._unknown_item_checked: dict[str, float] = {}
        self._suggestion_sem = threading.Semaphore(4)
        self._socket_token: str | None = None
        self._db = database_service
        self._sync_manager = sync_manager
        # Multi-user: when set, this listener is authenticated as a specific
        # user's ABS account and triggers that user's scoped sync cycle. When
        # None it is the global/admin listener (single-user behavior unchanged).
        self._user_id = user_id
        self._scope_suffix = f" [user {user_id}]" if user_id is not None else ""

        # {abs_id: last_event_timestamp}
        self._pending: dict[str, float] = {}
        # Last progress fraction reported per book, for the observation trail
        # (issue #215). Read at debounce-fire time, where the event body is gone.
        self._last_progress: dict[str, float] = {}
        # Track which abs_ids already had a sync fired for the current event
        self._fired: set[str] = set()
        # Snapshot of authenticated user's mediaProgress entries from init / user_updated
        # so user_updated only triggers sync for actual audio-progress deltas.
        self._user_progress_snapshots: dict[str, tuple] = {}
        self._snapshots_seeded: bool = False
        self._abs_user_id: str | None = None
        self._lock = threading.Lock()
        self._debounce_stop_event = threading.Event()
        self._auth_failed_event = threading.Event()
        self._auth_ok_event = threading.Event()
        self._had_initial_auth = False
        self._was_disconnected = False
        self._catch_up_on_init = bool(catch_up_on_init)
        self._catch_up_in_flight = False
        self._last_catch_up_ts = None

        self._sio = socketio.Client(
            reconnection=True,
            logger=False,
            engineio_logger=False,
        )
        self._register_handlers()

    # ------------------------------------------------------------------
    # Token acquisition
    # ------------------------------------------------------------------

    @staticmethod
    def _describe_token(token: str) -> str:
        """Return a safe diagnostic string for a token (type + masked preview)."""
        if not token:
            return "<empty>"
        kind = "JWT" if token.startswith("eyJ") else "legacy"
        if len(token) > 12:
            preview = f"{token[:6]}...{token[-4:]}"
        else:
            preview = "***"
        return f"{kind} len={len(token)} [{preview}]"

    @staticmethod
    def _decode_jwt_payload(token: str) -> dict | None:
        """Decode JWT payload without verification (for diagnostics only)."""
        if not token or not token.startswith("eyJ"):
            return None
        try:
            parts = token.split(".")
            if len(parts) != 3:
                return None
            payload_b64 = parts[1]
            padding = 4 - len(payload_b64) % 4
            if padding != 4:
                payload_b64 += "=" * padding
            return json.loads(base64.urlsafe_b64decode(payload_b64))
        except Exception:
            return None

    def _acquire_socket_token(self) -> str | None:
        """
        Exchange the API Key for a socket-compatible user token.

        ABS v2.26.0+ API Keys (JWT with type:"api") work for REST API calls
        but are not accepted by the Socket.IO auth handler. The user's legacy
        token (stored in the user object) IS accepted.

        Returns None if the exchange fails after all retries.
        """
        logger.debug(
            f"ABS Socket.IO: API token is {self._describe_token(self._api_token)}"
        )
        max_retries = 3
        for attempt in range(1, max_retries + 1):
            try:
                url = f"{self._server_url}/api/me"
                resp = requests.get(
                    url,
                    headers={"Authorization": f"Bearer {self._api_token}"},
                    timeout=15,
                )
                if resp.status_code == 200:
                    user_data = resp.json()
                    # ABS 2.x init carries no mediaProgress; without this baseline the first change is dropped.
                    self._seed_user_progress_snapshots(user_data)
                    username = user_data.get("username", "unknown")
                    abs_type = user_data.get("type", "unknown")
                    legacy_token = user_data.get("token")
                    logger.debug(
                        f"ABS Socket.IO: /api/me returned user='{username}' "
                        f"type='{abs_type}' "
                        f"token={self._describe_token(legacy_token) if legacy_token else '<missing>'}"
                    )
                    if legacy_token and legacy_token != self._api_token:
                        logger.info("🔌 ABS Socket.IO: Acquired user token for socket auth")
                        # Probe /api/authorize for a fresher token; non-fatal if unavailable
                        try:
                            auth_resp = requests.post(
                                f"{self._server_url}/api/authorize",
                                headers={"Authorization": f"Bearer {self._api_token}"},
                                timeout=10,
                            )
                            if auth_resp.status_code == 200:
                                authorized_token = auth_resp.json().get("user", {}).get("token")
                                if authorized_token and authorized_token != legacy_token:
                                    logger.debug(
                                        f"ABS Socket.IO: /api/authorize returned fresher token "
                                        f"{self._describe_token(authorized_token)}"
                                    )
                                    legacy_token = authorized_token
                        except Exception as _e:
                            logger.debug(f"ABS Socket.IO: /api/authorize probe failed (non-fatal) — {_e}")
                        _payload = self._decode_jwt_payload(legacy_token)
                        if _payload:
                            logger.debug(
                                f"ABS Socket.IO: Token payload — type={_payload.get('type', '?')} "
                                f"userId={str(_payload.get('userId', '?'))[:8]} "
                                f"iat={_payload.get('iat', '?')} exp={_payload.get('exp', '?')}"
                            )
                        return legacy_token
                    logger.info("🔌 ABS Socket.IO: Using API token directly (same as user token)")
                    _payload = self._decode_jwt_payload(self._api_token)
                    if _payload:
                        logger.debug(
                            f"ABS Socket.IO: Token payload — type={_payload.get('type', '?')} "
                            f"userId={str(_payload.get('userId', '?'))[:8]} "
                            f"iat={_payload.get('iat', '?')} exp={_payload.get('exp', '?')}"
                        )
                    return self._api_token
                else:
                    logger.warning(f"⚠️ ABS Socket.IO: /api/me returned {resp.status_code}")
            except Exception as e:
                logger.warning(f"⚠️ ABS Socket.IO: Token exchange attempt {attempt}/{max_retries} failed — {e}", exc_info=True)
            if attempt < max_retries:
                if self._debounce_stop_event.is_set():
                    return None
                time.sleep(5 * attempt)
                if self._debounce_stop_event.is_set():
                    return None

        logger.error("❌ ABS Socket.IO: Could not acquire socket token after retries — listener will not start")
        return None

    def _build_token_strategies(self) -> list[str]:
        """Return ordered list of tokens to try for socket auth (deduped).

        Strategy 0: user token from /api/me (preferred — type "user" accepted by all ABS versions)
        Strategy 1: API key directly (fallback if user token is rejected)
        """
        primary = self._acquire_socket_token()
        if not primary:
            return []
        strategies: list[str] = [primary]
        if self._api_token and self._api_token != primary:
            strategies.append(self._api_token)
        return strategies

    # ------------------------------------------------------------------
    # Event handlers
    # ------------------------------------------------------------------

    def _register_handlers(self) -> None:
        sio = self._sio

        @sio.event
        def connect():
            logger.info(
                f"🔌 ABS Socket.IO: Connected — sending auth "
                f"({self._describe_token(self._socket_token)})"
            )
            sio.emit("auth", self._socket_token)

        @sio.event
        def disconnect():
            with self._lock:
                self._was_disconnected = True
            logger.warning("⚠️ ABS Socket.IO: Disconnected (will auto-reconnect)")

        @sio.on("init")
        def on_init(data):
            username = "unknown"
            user_obj = None
            if isinstance(data, dict):
                user = data.get("user", {})
                if isinstance(user, dict):
                    username = user.get("username") or data.get("username") or "unknown"
                    # ABS 2.x sends only userId/username at the top level, without mediaProgress.
                    user_obj = user or {"id": data.get("userId")}
            self._seed_user_progress_snapshots(user_obj)
            # Devices following the narration read live playback through this account.
            get_playback_service().register_source(self._user_id, self._fetch_item_progress)
            logger.info(f"🔌 ABS Socket.IO: Authenticated as '{username}'")
            get_persistent_condition_logger().resolve(
                logger,
                f"abs_socket:{self._user_id}",
                f"🔌 ABS Socket.IO: Connection recovered — authenticated as '{username}'{self._scope_suffix}",
            )
            self._auth_ok_event.set()
            with self._lock:
                now_mono = time.monotonic()
                cooldown_ok = (
                    self._last_catch_up_ts is None
                    or (now_mono - self._last_catch_up_ts) >= self._CATCH_UP_COOLDOWN_SECONDS
                )
                is_reconnect = (self._had_initial_auth and self._was_disconnected) or self._catch_up_on_init
                should_catch_up = (
                    is_reconnect
                    and not self._debounce_stop_event.is_set()
                    and self._sync_manager is not None
                    and not self._catch_up_in_flight
                    and cooldown_ok
                )
                self._had_initial_auth = True
                self._was_disconnected = False
                self._catch_up_on_init = False
                if should_catch_up:
                    self._catch_up_in_flight = True
                    self._last_catch_up_ts = now_mono
            if should_catch_up:
                logger.info(
                    f"🔄 ABS Socket.IO: Reconnected after disconnect{self._scope_suffix} — triggering catch-up sync"
                )

                def _run_catch_up():
                    try:
                        if self._debounce_stop_event.is_set() or self._sync_manager is None:
                            return
                        if self._user_id is None:
                            target = getattr(
                                self._sync_manager, "run_sync_for_all_users", self._sync_manager.sync_cycle
                            )
                            target(wait_for_lock=True)
                        else:
                            self._sync_manager.sync_cycle(user_id=self._user_id, wait_for_lock=True)
                    except Exception as err:
                        logger.warning(f"⚠️ ABS Socket.IO: Catch-up sync failed{self._scope_suffix}: {err}", exc_info=True)
                    finally:
                        with self._lock:
                            self._catch_up_in_flight = False

                try:
                    threading.Thread(target=_run_catch_up, daemon=True).start()
                except Exception as err:
                    with self._lock:
                        self._catch_up_in_flight = False
                    logger.warning(f"⚠️ ABS Socket.IO: Failed to start catch-up sync thread{self._scope_suffix}: {err}", exc_info=True)

        @sio.on("auth_failed")
        def on_auth_failed(*args):
            logger.warning(
                f"⚠️ ABS Socket.IO: Auth failed — token "
                f"{self._describe_token(self._socket_token)} was rejected."
            )
            self._auth_failed_event.set()
            sio.disconnect()

        @sio.on("connect_error")
        def on_connect_error(data=None):
            logger.debug("ABS Socket.IO: Connection error (auto-reconnect will handle it)")

        @sio.on("user_item_progress_updated")
        def on_progress_updated(data):
            self._handle_progress_event(data)

        @sio.on("user_updated")
        def on_user_updated(data):
            self._handle_user_updated_event(data)

    _MAX_PROGRESS_SNAPSHOTS = 5000

    @staticmethod
    def _progress_entry_signature(entry: dict) -> tuple:
        # Deliberately omit lastUpdate so ebook-only PATCHes (which bump lastUpdate
        # without changing audio progress/currentTime/isFinished) do not trigger
        # spurious audio sync cycles.
        return (
            entry.get("progress"),
            entry.get("currentTime"),
            bool(entry.get("isFinished")),
        )

    def _seed_user_progress_snapshots(self, user_obj: dict | None) -> None:
        """Seed baseline mediaProgress state on initial Socket.IO init, or diff offline deltas on reconnect."""
        if not isinstance(user_obj, dict):
            return
        user_id_raw = user_obj.get("id")
        media_progress = user_obj.get("mediaProgress")
        with self._lock:
            if user_id_raw is not None and str(user_id_raw).strip():
                self._abs_user_id = str(user_id_raw).strip()
            already_seeded = self._snapshots_seeded
            if not already_seeded and isinstance(media_progress, list):
                snapshots: dict[str, tuple] = {}
                for entry in media_progress:
                    if not isinstance(entry, dict) or entry.get("episodeId"):
                        continue
                    item_id = entry.get("libraryItemId") or entry.get("mediaItemId")
                    if item_id:
                        snapshots[str(item_id)] = self._progress_entry_signature(entry)
                        if len(snapshots) >= self._MAX_PROGRESS_SNAPSHOTS:
                            break
                self._user_progress_snapshots = snapshots
                self._snapshots_seeded = True
        if already_seeded and isinstance(media_progress, list):
            self._handle_user_updated_event(user_obj)

    def _handle_user_updated_event(self, data: dict) -> None:
        """Forward changed active-book audio progress entries from ABS user_updated events."""
        if not isinstance(data, dict):
            return
        user_payload = data
        if "mediaProgress" not in user_payload and isinstance(user_payload.get("user"), dict):
            user_payload = user_payload["user"]
        media_progress = user_payload.get("mediaProgress")
        if not isinstance(media_progress, list):
            return

        payload_user_id = user_payload.get("id")
        changed_entries: list[tuple[str, dict]] = []
        with self._lock:
            if (
                self._abs_user_id is not None
                and payload_user_id is not None
                and str(payload_user_id).strip() != self._abs_user_id
            ):
                # Ignore user_updated broadcasts for other users on admin sockets.
                return

            was_seeded = self._snapshots_seeded
            new_snapshots: dict[str, tuple] = {}
            for entry in media_progress:
                if not isinstance(entry, dict) or entry.get("episodeId"):
                    continue
                item_id = entry.get("libraryItemId") or entry.get("mediaItemId")
                if not item_id:
                    continue
                item_key = str(item_id)
                if item_key not in new_snapshots and len(new_snapshots) >= self._MAX_PROGRESS_SNAPSHOTS:
                    break
                sig = self._progress_entry_signature(entry)
                prev = self._user_progress_snapshots.get(item_key)
                new_snapshots[item_key] = sig
                if was_seeded:
                    if prev is None or sig != prev:
                        changed_entries.append((item_key, entry))
            self._user_progress_snapshots = new_snapshots
            self._snapshots_seeded = True

        for item_key, entry in changed_entries:
            try:
                book, _ = self._resolve_progress_book(item_key)
            except Exception as e:
                logger.debug(f"ABS Socket.IO: Failed resolving book '{item_key[:12]}...' on user_updated: {e}")
                continue
            if book and getattr(book, "status", None) == "active":
                self._record_active_progress(book, item_key, entry.get("progress"))

    def _record_active_progress(self, book, library_item_id: str, event_progress) -> None:
        with self._lock:
            self._pending[library_item_id] = time.time()
            if event_progress is not None:
                try:
                    self._last_progress[library_item_id] = float(event_progress)
                except (TypeError, ValueError):
                    self._last_progress.pop(library_item_id, None)
            else:
                self._last_progress.pop(library_item_id, None)
            self._fired.discard(library_item_id)

        logger.debug(f"ABS Socket.IO: Progress event recorded for '{book.abs_title}'")

    def _handle_progress_event(self, data: dict) -> None:
        """Record a progress event in the debounce dict if it belongs to an active book."""
        if not isinstance(data, dict):
            return

        # ABS event structure: {id, sessionId, deviceDescription, data: {libraryItemId, ...}}
        # The `id` at top level is the mediaProgress record ID (not useful).
        # The actual book ID (`libraryItemId`) is inside the nested `data` dict.
        library_item_id = None

        # Check nested `data` dict first (modern ABS format)
        inner = data.get("data", {})
        if isinstance(inner, dict):
            library_item_id = inner.get("libraryItemId") or inner.get("mediaItemId")

        # Fallback to top-level fields (older ABS format)
        if not library_item_id:
            library_item_id = data.get("libraryItemId") or data.get("mediaItemId")

        if not library_item_id:
            logger.debug("ABS Socket.IO: Progress event missing libraryItemId — ignoring")
            return

        # Check if this is an active book in our database
        book, _ = self._resolve_progress_book(library_item_id)
        if not book:
            now_ts = time.time()
            with self._lock:
                last_checked = self._unknown_item_checked.get(library_item_id)
                if last_checked is not None and (now_ts - last_checked) < 300.0:
                    return
                self._unknown_item_checked[library_item_id] = now_ts
                if len(self._unknown_item_checked) > 500:
                    cutoff = now_ts - 300.0
                    self._unknown_item_checked = {
                        k: v for k, v in self._unknown_item_checked.items() if v >= cutoff
                    }
                    # Hard cap even under burst flood within 300s
                    while len(self._unknown_item_checked) > 500:
                        self._unknown_item_checked.pop(next(iter(self._unknown_item_checked)))
            if not self._suggestion_sem.acquire(blocking=False):
                # No worker slot: the check never ran, so the next event may try again.
                with self._lock:
                    self._unknown_item_checked.pop(library_item_id, None)
                return
            logger.debug(
                f"ABS Socket.IO: Progress event for '{library_item_id[:12]}...' "
                f"— unknown book, queuing suggestion check"
            )
            def _run_suggestion(item_id: str = library_item_id) -> None:
                try:
                    self._sync_manager.queue_suggestion(abs_id=item_id, user_id=self._user_id)
                finally:
                    self._suggestion_sem.release()
            try:
                threading.Thread(target=_run_suggestion, daemon=True).start()
            except Exception:
                self._suggestion_sem.release()
                raise
            return

        if book.status != "active":
            logger.debug(
                f"ABS Socket.IO: Progress event for '{library_item_id[:12]}...' "
                f"— not an active book, ignoring"
            )
            return

        # The fire point only carries an abs_id, but the observation trail needs the
        # POSITION to tell sustained reading from a single anomalous report, so keep
        # the last reported fraction alongside the debounce entry (issue #215).
        event_progress = None
        if isinstance(inner, dict):
            event_progress = inner.get("progress")
        if event_progress is None:
            event_progress = data.get("progress")

        snapshot_source = inner if isinstance(inner, dict) and (
            "progress" in inner or "currentTime" in inner or "isFinished" in inner
        ) else data
        if (
            isinstance(snapshot_source, dict)
            and not snapshot_source.get("episodeId")
            and ("progress" in snapshot_source or "currentTime" in snapshot_source or "isFinished" in snapshot_source)
        ):
            with self._lock:
                snapshots = self.__dict__.setdefault("_user_progress_snapshots", {})
                if len(snapshots) < self._MAX_PROGRESS_SNAPSHOTS or str(library_item_id) in snapshots:
                    snapshots[str(library_item_id)] = self._progress_entry_signature(snapshot_source)

        self._feed_playback(book, library_item_id, data, snapshot_source)
        self._record_active_progress(book, library_item_id, event_progress)

    def _feed_playback(self, book, library_item_id: str, data: dict, progress: dict) -> None:
        """Pass the reported audio position on for devices that follow the narration."""
        if not isinstance(progress, dict) or progress.get("episodeId") or "currentTime" not in progress:
            return
        # A position BookBridge wrote itself comes back here like any other; it is named.
        own_write = "bookbridge" in str(data.get("deviceDescription") or "").lower()
        try:
            # Not every write of ours is named (ebook progress, the finished flag), and
            # those leave the audio position where it was. The write tracker knows.
            users = [self._user_id] if self._user_id is not None else self._resolve_claimant_user_ids(book)
            recent_own_write = any(is_own_write("ABS", book.abs_id, user_id=uid) for uid in users)
            get_playback_service().on_progress_event(
                self._user_id, book.abs_id, library_item_id, progress.get("currentTime"), own_write,
                recent_own_write=recent_own_write,
            )
        except Exception as e:
            logger.debug(f"ABS Socket.IO: Playback feed failed: {e}")

    def _fetch_item_progress(self, library_item_id: str):
        """(currentTime, lastUpdate in epoch seconds) of one item's stored progress, or None."""
        session = self.__dict__.get("_playback_http")
        if session is None:
            session = self.__dict__["_playback_http"] = requests.Session()
        resp = session.get(
            f"{self._server_url}/api/me/progress/{library_item_id}",
            headers={"Authorization": f"Bearer {self._api_token}"},
            timeout=5,
        )
        if resp.status_code != 200:
            return None
        body = resp.json()
        return float(body.get("currentTime") or 0.0), float(body.get("lastUpdate") or 0.0) / 1000.0

    # ------------------------------------------------------------------
    # Debounce loop
    # ------------------------------------------------------------------

    def _debounce_loop(self) -> None:
        """Check pending events every 10s and fire sync after debounce window."""
        logger.debug("ABS Socket.IO: Debounce loop started")
        while not self._debounce_stop_event.wait(10):
            try:
                self._check_and_fire()
            except Exception as e:
                logger.debug(f"ABS Socket.IO: Debounce loop error: {e}")

    def _check_and_fire(self) -> None:
        """Fire sync for any books whose debounce window has elapsed."""
        now = time.time()
        debounce_window = _get_debounce_window()
        to_fire: list[tuple[str, float | None]] = []

        with self._lock:
            for abs_id, last_event in list(self._pending.items()):
                if abs_id in self._fired:
                    continue
                if now - last_event > debounce_window:
                    to_fire.append((abs_id, self._last_progress.get(abs_id)))

            for abs_id, _ in to_fire:
                self._fired.add(abs_id)
                del self._pending[abs_id]

        for abs_id, snapshotted_pct in to_fire:
            book, companion_owner = self._resolve_progress_book(abs_id)
            if not book or book.status != 'active':
                continue
            bridge_id = book.abs_id if companion_owner is not None else abs_id
            title = book.abs_title if book else abs_id[:12]
            # Resolve the user(s) this event belongs to. A per-user listener
            # already knows its user. The global listener (user_id=None) must fan
            # out to EVERY user who claimed the book — a book shared by several
            # users on the global ABS token would otherwise instant-sync only the
            # single owner column, leaving the other claimants on the slow poll.
            # Each push records write-suppression under that user's namespace (the
            # same one the per-user poller reads) so our own ebook pushes don't
            # echo back as "external" changes (a feedback loop). A legacy/admin
            # book with no ownership rows stays [None] — unchanged.
            if companion_owner is not None:
                target_user_ids = [companion_owner]
            elif self._user_id is not None:
                target_user_ids = [self._user_id]
            else:
                target_user_ids = self._resolve_claimant_user_ids(book)

            for target_user_id in target_user_ids:
                self_write_window = max(
                    debounce_window + _SELF_WRITE_SLACK_SECONDS,
                    _SELF_WRITE_SLACK_SECONDS,
                )
                recent_write = get_recent_write(
                    "ABS",
                    abs_id,
                    suppression_window=self_write_window,
                    user_id=target_user_id,
                )
                if recent_write is not None:
                    written_pct = recent_write.get("pct")
                    current_pct = snapshotted_pct
                    self_write_pct_threshold = 0.01
                    for attr in ("audio_duration", "duration"):
                        raw_duration = getattr(book, attr, None)
                        if (
                            isinstance(raw_duration, (int, float))
                            and not isinstance(raw_duration, bool)
                            and math.isfinite(raw_duration)
                            and raw_duration > 0
                        ):
                            self_write_pct_threshold = min(0.01, 60.0 / float(raw_duration))
                            break
                    if (
                        written_pct is not None
                        and current_pct is not None
                        and abs(float(current_pct) - float(written_pct)) > self_write_pct_threshold
                    ):
                        logger.debug(
                            f"ABS Socket.IO: Allowing user movement for '{title}'{self._scope_suffix} "
                            f"within self-write window ({written_pct:.2%} -> {current_pct:.2%})"
                        )
                    else:
                        logger.debug(f"ABS Socket.IO: Ignoring self-triggered event for '{title}'{self._scope_suffix}")
                        continue
                # Past the own-write check, so this is the user actually listening.
                # Instrumentation only (issue #215 phase 0).
                try:
                    observation_trail.record_observation(
                        "ABS", bridge_id, snapshotted_pct, source="socket", user_id=target_user_id,
                    )
                except Exception as trail_err:
                    logger.debug(f"Could not record ABS observation: {trail_err}", exc_info=True)
                logger.info(f"⚡ Socket.IO: ABS progress changed for '{title}'{self._scope_suffix} — triggering sync")
                threading.Thread(
                    target=self._sync_manager.sync_cycle,
                    kwargs={"target_abs_id": bridge_id, "user_id": target_user_id},
                    daemon=True,
                ).start()

    def _resolve_progress_book(self, item_id):
        book = self._db.get_book(item_id)
        if book:
            return book, None
        owner = self._user_id if self._user_id is not None else self._db._default_user_id()
        if isinstance(owner, int):
            book = self._db.find_book_by_companion_audio(owner, 'ABS', item_id)
            if book:
                return book, owner
        return None, None

    def _resolve_claimant_user_ids(self, book) -> list:
        """User ids to instant-sync for a global-listener event.

        Returns every user that claimed the book (the ``user_books`` link table,
        which is also the isolation gate the sync cycle enforces, so firing for a
        non-claimant is a harmless no-op). Falls back to the book's owner column,
        then to ``[None]`` for a legacy/admin book with no ownership rows —
        preserving single-user/global behavior.
        """
        abs_id = getattr(book, "abs_id", None) if book is not None else None
        ids = []
        if abs_id and hasattr(self._db, "get_book_user_ids"):
            try:
                ids = list(self._db.get_book_user_ids(abs_id) or [])
            except Exception as exc:
                logger.debug(f"ABS Socket.IO: claimant resolve failed for '{abs_id}': {exc}")
                ids = []
        if ids:
            return ids
        owner = getattr(book, "user_id", None) if book is not None else None
        return [owner]

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def start(self) -> None:
        """Connect and block. Call from a daemon thread."""
        logger.info(f"🔌 ABS Socket.IO: Connecting to {self._server_url}{self._scope_suffix}")

        strategies = self._build_token_strategies()
        if not strategies:
            logger.error("❌ ABS Socket.IO: No valid token — listener will not start")
            return

        if self._debounce_stop_event.is_set():
            return

        # Debounce loop does not reference self._sio; safe to start once before strategy loop.
        with self._lock:
            sio = self._sio
        sio.start_background_task(self._debounce_loop)

        for strategy_idx, token in enumerate(strategies):
            if self._debounce_stop_event.is_set():
                break
            self._socket_token = token
            self._auth_failed_event.clear()
            self._auth_ok_event.clear()

            logger.info(
                f"🔌 ABS Socket.IO: Attempting connection "
                f"(strategy {strategy_idx + 1}/{len(strategies)}, "
                f"token {self._describe_token(token)})"
            )
            try:
                parsed = urlparse(self._server_url)
                ws_scheme = "wss" if parsed.scheme == "https" else "ws"
                connect_url = (
                    f"{ws_scheme}://{parsed.netloc}"
                    if parsed.netloc
                    else self._server_url.replace("https://", "wss://", 1).replace("http://", "ws://", 1)
                )
                subpath = (parsed.path or "").strip("/")
                connect_kwargs = {"transports": ["websocket"], "auth": {"token": token}}
                if subpath:
                    connect_kwargs["socketio_path"] = f"{subpath}/socket.io"
                with self._lock:
                    if self._debounce_stop_event.is_set():
                        break
                    sio = self._sio
                sio.connect(connect_url, **connect_kwargs)
                if self._debounce_stop_event.is_set():
                    try:
                        sio.disconnect()
                    except Exception:
                        pass
                    break
                sio.wait()
            except Exception as e:
                logger.error(f"❌ ABS Socket.IO: Connection error — {e}", exc_info=True)
                break

            if self._debounce_stop_event.is_set():
                break
            if self._auth_ok_event.is_set():
                logger.info("ABS Socket.IO: Session ended after successful auth")
                break
            elif self._auth_failed_event.is_set():
                remaining = len(strategies) - strategy_idx - 1
                if remaining > 0:
                    logger.warning(
                        f"⚠️ ABS Socket.IO: Strategy {strategy_idx + 1} failed — "
                        f"trying {remaining} more strategy(s)"
                    )
                    # Reconstruct client to avoid reconnection state-machine races across auth retries.
                    with self._lock:
                        if self._debounce_stop_event.is_set():
                            break
                        self._sio = socketio.Client(
                            reconnection=True,
                            logger=False,
                            engineio_logger=False,
                        )
                        self._register_handlers()
                    continue
                else:
                    logger.error(
                        "❌ ABS Socket.IO: All auth strategies exhausted — "
                        "real-time sync disabled (falling back to standard polling). "
                        "To fix: check your ABS_KEY or restart ABS."
                    )
            break

    def stop(self) -> None:
        """Disconnect cleanly and abort any background reconnect loop."""
        self._debounce_stop_event.set()
        get_playback_service().unregister_source(self._user_id, self._fetch_item_progress)
        with self._lock:
            sio = self._sio
        try:
            if hasattr(sio, "shutdown"):
                sio.shutdown()
                logger.info("🔌 ABS Socket.IO: Shut down")
            elif sio.connected:
                sio.disconnect()
                logger.info("🔌 ABS Socket.IO: Disconnected")
        except Exception as e:
            logger.debug(f"ABS Socket.IO: Error during disconnect: {e}")
