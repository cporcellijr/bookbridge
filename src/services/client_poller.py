"""
Per-client polling service — lightweight background poller that checks configured
clients for progress changes without running the full sync pipeline.

When a position change is detected, it triggers sync_manager.sync_cycle() for that
book only. Clients in 'global' poll mode are excluded — they are covered by the
normal global sync cycle.
"""

import logging
import os
import threading
import time
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING

from src.services import observation_trail
from src.utils.config_loader import env_truthy
from src.utils.fixed_page_progress import coerce_page, is_cbz_book
from src.utils.logging_utils import get_persistent_condition_logger

if TYPE_CHECKING:
    from src.sync_clients.kindle_sync_client import KindleSyncClient

logger = logging.getLogger(__name__)


class ClientPoller:
    """Background service that polls configured clients at per-client intervals."""

    # Keys match the container.sync_clients dict
    _POLLABLE = [
        ('Storyteller', 'STORYTELLER'),
        ('BookLore', 'BOOKLORE'),
        ('BookFusion', 'BOOKFUSION'),
        ('BookLoreAudio', 'BOOKLORE_AUDIO'),
        ('BookOrbit', 'BOOKORBIT'),
        ('BookOrbitAudio', 'BOOKORBIT_AUDIO'),
        ('Kavita', 'KAVITA'),
        ('CWA', 'CWA_SYNC'),
        ('Kindle', 'KINDLE'),
    ]

    def __init__(self, database_service, sync_manager, sync_clients_dict: dict,
                 shelf_watch_service=None, shelf_watch_services: dict = None,
                 user_client_registry=None):
        self._db = database_service
        self._sync_manager = sync_manager
        self._sync_clients = sync_clients_dict
        # Multi-user: when present, poll each user's own clients and trigger
        # their sync_cycle. When absent, fall back to the global client dict.
        self._registry = user_client_registry
        self._shelf_watch_service = shelf_watch_service
        # Map poll-client name -> shelf-watch service so each source's watch shelf
        # fires on that source's custom poll tick. Falls back to the legacy single
        # service mapped to 'BookLore'.
        if shelf_watch_services:
            self._shelf_watch_services = dict(shelf_watch_services)
        elif shelf_watch_service:
            self._shelf_watch_services = {'BookLore': shelf_watch_service}
        else:
            self._shelf_watch_services = {}
        self._last_known: dict[tuple, object] = {}  # {(user_id, client_name, abs_id): state fingerprint}
        self._last_poll: dict[str, float] = {}     # {client_name: last_poll_timestamp}
        # Deferred syncs for clients with {PREFIX}_POLL_WAIT_FOR_SETTLE enabled:
        # a detected change is held until a later poll shows no further movement
        # (the reader paused/stopped), then the sync cycle runs once.
        self._pending_sync: dict[tuple, float] = {}  # {(client_name, abs_id): pct at detection}
        # BookOrbit recently-read list as last seen: {user_id: [(bookorbit_id, signature), ...]}
        self._recent_snapshot: dict = {}
        # Books whose read failed after their row changed: {(user_id, client_name): {abs_id: tries}}
        self._recent_retry: dict = {}
        # Last list or confirmed detail movement for each book: {(user_id, abs_id): time}
        self._recent_moved_at: dict = {}
        # When each reader's list was last asked for: {user_id: time}
        self._recent_read_at: dict = {}
        # What BookOrbit announced and no check has looked at yet. Written by socket threads.
        self._announced_lock = threading.Lock()
        self._announced_due: dict = {}    # {user_id: when to check}
        self._announced_books: dict = {}  # {user_id: {bookorbit_id, ...}}
        self._kindle_last_check: dict[int, float] = {}
        self.kindle_annotation_trigger = None
        self._running = False
        # Allow real user jumps through even inside self-write suppression windows.
        self._echo_tolerance = float(
            os.environ.get("CLIENT_POLLER_SELF_WRITE_ECHO_PERCENT", "1.0")
        ) / 100.0

    _STATE_FINGERPRINT_KEYS = (
        "ts",
        "service_updated_at",
        "href",
        "frag",
        "fragment",
        "fragments",
        "chapter_progress",
        "css_selector",
        "position",
        "match_index",
        "cfi",
        "kindle_offset",
        "kindle_doc",
    )

    @classmethod
    def _freeze_state_value(cls, value):
        if isinstance(value, Mapping):
            return tuple(sorted((str(k), cls._freeze_state_value(v)) for k, v in value.items()))
        if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
            return tuple(cls._freeze_state_value(v) for v in value)
        return value

    @classmethod
    def _state_fingerprint(cls, current: dict) -> tuple:
        """Small stable snapshot used to detect position changes during polling.

        Storyteller can advance a locator/timestamp without changing the rounded
        book percentage enough to cross the old poll threshold. Manual sync sees
        those richer fields; the poller must watch them too.
        """
        if not isinstance(current, dict):
            return ()
        details = tuple(
            (key, cls._freeze_state_value(current.get(key)))
            for key in cls._STATE_FINGERPRINT_KEYS
            if current.get(key) is not None
        )
        return ("state", current.get("pct"), details)

    @staticmethod
    def _cached_pct(cached, fallback=None):
        if isinstance(cached, tuple):
            if len(cached) == 3 and cached[0] == "state":
                return cached[1]
            for key, value in cached:
                if key == "pct":
                    return value
            return fallback
        return cached if cached is not None else fallback

    @staticmethod
    def _state_changed(last_marker, current_marker, last_pct, current_pct, pct_threshold=0.001) -> bool:
        if not isinstance(last_marker, tuple):
            return abs(current_pct - last_pct) > pct_threshold
        if abs(current_pct - last_pct) > pct_threshold:
            return True
        if (
            len(current_marker) == 3
            and len(last_marker) == 3
            and current_marker[0] == last_marker[0] == "state"
        ):
            return current_marker[2] != last_marker[2]
        return current_marker != last_marker

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def start(self) -> None:
        """Start the polling loop. Call from a daemon thread."""
        self._running = True
        logger.info(f"📡 Per-client poller started ({self._format_config_summary()})")
        while self._running:
            try:
                self._poll_cycle()
            except Exception as e:
                logger.debug(f"ClientPoller: cycle error: {e}")
            try:
                self._watch_bookorbit_recent()
            except Exception as e:
                logger.debug(f"ClientPoller: BookOrbit recently-read check error: {e}")
            try:
                self._watch_kindle_account()
            except Exception as e:
                logger.debug(f"ClientPoller: Kindle account check error: {e}", exc_info=True)
            next_tick = time.monotonic() + 10
            while self._running and time.monotonic() < next_tick:
                time.sleep(1)
                # Let the scheduled watch consume announcements due on the tick
                # boundary. Checking them here first would read the list twice.
                if not self._running or time.monotonic() >= next_tick:
                    break
                try:
                    self._check_announced()
                except Exception as e:
                    logger.debug(f"ClientPoller: BookOrbit announced-change check error: {e}", exc_info=True)

    def stop(self) -> None:
        self._running = False

    # ------------------------------------------------------------------
    # Internal
    # ------------------------------------------------------------------

    def _format_config_summary(self) -> str:
        parts = []
        for client_name, env_prefix in self._POLLABLE:
            mode = os.environ.get(f'{env_prefix}_POLL_MODE', 'global').lower()
            if mode == 'custom':
                interval = self._get_interval(env_prefix)
                parts.append(f"{client_name}: {interval}s")
            else:
                parts.append(f"{client_name}: global")
        return ', '.join(parts) if parts else 'none'

    def _get_interval(self, env_prefix: str, default: int = 300) -> int:
        try:
            interval = int(os.environ.get(f'{env_prefix}_POLL_SECONDS', str(default)))
        except ValueError:
            return default
        # Amazon's sidecar endpoint: never more than once a minute per linked book.
        return max(interval, 60) if env_prefix == 'KINDLE' else interval

    def _is_settle_wait_enabled(self, client_name: str) -> bool:
        env_prefix = dict(self._POLLABLE).get(client_name)
        if not env_prefix:
            return False
        raw = os.environ.get(f'{env_prefix}_POLL_WAIT_FOR_SETTLE', 'false')
        return str(raw).strip().lower() in ('true', '1', 'yes', 'on')

    def _trigger_or_defer_sync(self, client_name: str, book, last_pct: float, current_pct: float,
                               wait_for_settle: bool, during_suppression: bool = False,
                               user_id=None, small_step: bool = False) -> None:
        """Run the sync cycle for a detected change, or hold it until the
        position stops moving when settle-wait is enabled for this client or
        the change is a ``small_step`` of a playing audiobook."""
        jump_note = (
            " during suppression window; treating as external jump"
            if during_suppression else ""
        )
        # Both callers of this method have already ruled out our own write-back, so
        # everything reaching here is movement the user actually made. Recording it
        # is instrumentation only -- nothing reads the trail to make a decision yet
        # (issue #215 phase 0).
        try:
            observation_trail.record_observation(
                client_name, book.abs_id, current_pct, source="poll", user_id=user_id,
            )
        except Exception as trail_err:
            logger.debug(f"Could not record observation for '{client_name}': {trail_err}", exc_info=True)
        if wait_for_settle or small_step:
            held = (user_id, client_name, book.abs_id) in self._pending_sync
            self._pending_sync[(user_id, client_name, book.abs_id)] = current_pct
            if client_name in self._RECENT_WATCH_CLIENTS:
                self._recent_moved_at[(user_id, book.abs_id)] = time.time()
            if small_step:
                logger.log(
                    logging.DEBUG if held else logging.INFO,
                    f"📡 {client_name} poll: '{book.abs_title}' moved "
                    f"{last_pct:.2%} → {current_pct:.2%}{jump_note}; too little for a sync yet"
                )
                return
            logger.info(
                f"📡 {client_name} poll: '{book.abs_title}' moved "
                f"{last_pct:.1%} → {current_pct:.1%}{jump_note}; waiting for position to settle"
            )
            return
        self._pending_sync.pop((user_id, client_name, book.abs_id), None)
        logger.info(
            f"📡 {client_name} poll: '{book.abs_title}' moved "
            f"{last_pct:.1%} → {current_pct:.1%}{jump_note}"
            f"{' and' if during_suppression else ' —'} triggering sync"
        )
        threading.Thread(
            target=self._sync_manager.sync_cycle,
            kwargs={'target_abs_id': book.abs_id, 'user_id': user_id},
            daemon=True,
        ).start()

    def _poll_targets(self, client_name: str):
        """Return [(user_id, sync_client)] to poll for this client.

        Multi-user: each active user's own configured client. Falls back to the
        global client (user_id=None) when no registry/users are available."""
        registry = self._registry
        if registry is None or not hasattr(self._db, 'list_users'):
            client = self._sync_clients.get(client_name)
            return [(None, client)] if client else []
        try:
            users = [u for u in self._db.list_users() if getattr(u, 'active', 1)]
        except Exception as e:
            logger.debug(f"ClientPoller: could not list users: {e}")
            return []
        if not users:
            client = self._sync_clients.get(client_name)
            return [(None, client)] if client else []
        targets = []
        for user in users:
            try:
                bundle = registry.get_clients(user.id)
                client = bundle.sync_clients.get(client_name)
                if client and client.is_configured():
                    targets.append((user.id, client))
            except Exception as e:
                logger.debug(f"ClientPoller: user {getattr(user,'id',None)} bundle failed: {e}")
        return targets

    def _poll_cycle(self) -> None:
        """Check each configured client if it is due for a poll."""
        now = time.time()
        for client_name, env_prefix in self._POLLABLE:
            mode = os.environ.get(f'{env_prefix}_POLL_MODE', 'global').lower()
            if mode != 'custom':
                continue

            interval = self._get_interval(env_prefix)
            last = self._last_poll.get(client_name, 0)
            if now - last < interval:
                continue

            self._last_poll[client_name] = now
            # "Up Next" shelf-watch runs on the same cadence as its source's poll
            # when {SOURCE}_POLL_MODE=custom. In global mode the check is invoked
            # from sync_manager._sync_cycle_internal instead.
            # Per-user: run shelf-watch once per active user so each user's
            # shelves, clients, and BookOrbit links are processed independently.
            watch_svc = self._shelf_watch_services.get(client_name)
            if watch_svc:
                user_targets = [None]
                if self._registry and hasattr(self._db, 'list_users'):
                    try:
                        user_targets = [u.id for u in self._db.list_users()
                                        if getattr(u, 'active', 1)] or [None]
                    except Exception:
                        user_targets = []  # fail closed: never widen to the global scope
                for uid in user_targets:
                    self._run_shelf_watch_for_user(watch_svc, client_name, uid)
            self._poll_client(client_name)

    def _run_shelf_watch_for_user(self, watch_svc, client_name, user_id):
        """Run shelf-watch for one user; process_watch_shelf binds the user context."""
        try:
            watch_svc.process_watch_shelf(user_id=user_id)
        except Exception as e:
            logger.debug(f"ClientPoller: shelf-watch run failed for user {user_id}: {e}")

    _RECENT_WATCH_CLIENTS = ('BookOrbit', 'BookOrbitAudio')
    _RECENT_WATCH_SIZE = 20
    _RECENT_RETRY_TICKS = 3
    _RECENT_SETTLE_SECONDS = 90
    # An audiobook is playing, and its small steps may wait, while each check finds it moved again.
    # A held step is synced at the first regular check that finds playback stopped.
    _PLAYING_GAP_SECONDS = 15
    _SMALL_STEP_SETTLE_SECONDS = 9
    # An announced change waits this long, so a burst is one check and our own write is on record.
    _ANNOUNCED_DELAY_SECONDS = 1
    # Announcements never make a reader's list be read more often than this.
    _ANNOUNCED_GAP_SECONDS = 5

    def bookorbit_changed(self, user_id: int, bookorbit_id: int | None = None) -> None:
        """BookOrbit announced a change for this reader: check soon instead of at the next tick.

        ``bookorbit_id`` is the book whose progress moved, when the announcement names one.
        Called on socket threads; the poller thread does the reading.
        """
        if not env_truthy('INSTANT_SYNC_ENABLED'):
            return
        with self._announced_lock:
            if bookorbit_id is not None:
                self._announced_books.setdefault(user_id, set()).add(bookorbit_id)
            self._announced_due.setdefault(user_id, max(
                time.time() + self._ANNOUNCED_DELAY_SECONDS,
                self._recent_read_at.get(user_id, 0) + self._ANNOUNCED_GAP_SECONDS,
            ))

    def _check_announced(self) -> None:
        """Check the readers whose announced change is due."""
        now = time.time()
        with self._announced_lock:
            due = {user_id for user_id, at in self._announced_due.items() if at <= now}
        if due:
            self._watch_bookorbit_recent(only=due)

    @staticmethod
    def _recent_row_signature(row: dict) -> tuple:
        """What changes on a recently-read row when its book is read or listened to."""
        read_status = row.get('readStatus') if isinstance(row.get('readStatus'), dict) else {}
        return (row.get('readingProgress'), read_status.get('updatedAt'))

    @staticmethod
    def _recent_touched(previous, current) -> tuple:
        """(BookOrbit ids read or listened to since ``previous``, whether some may have scrolled off).

        A row is touched when its signature changed, it is new to the list, or it
        moved above a row that was above it before. Untouched rows stay in order
        below every touched one, so when the bottom row is untouched nothing touched
        can have dropped off the end of the list.
        """
        if previous is None:
            return set(), False
        before_sig = dict(previous)
        before_rank = {bid: i for i, (bid, _) in enumerate(previous)}
        kept = [bid for bid, _ in current if bid in before_rank]
        touched = {bid for bid, sig in current if before_sig.get(bid) != sig}
        for i, bid in enumerate(kept):
            if any(before_rank[other] < before_rank[bid] for other in kept[i + 1:]):
                touched.add(bid)
        overflow = len(current) >= ClientPoller._RECENT_WATCH_SIZE and current[-1][0] in touched
        return touched, overflow

    def _books_for_bookorbit_id(self, user_id, bookorbit_id: str) -> set:
        """abs_ids this reader's mappings resolve to ``bookorbit_id`` (ebook, audio or companion audio)."""
        db = self._db
        abs_ids = {
            b.abs_id for b in db.find_books_by_bookorbit_id(user_id, bookorbit_id)
            if bookorbit_id in (db.resolve_bookorbit_ebook_id(user_id, b), db.resolve_bookorbit_audio_id(user_id, b))
        }
        companion = db.find_book_by_companion_audio(user_id, 'BookOrbit', bookorbit_id)
        if companion is not None:
            abs_ids.add(companion.abs_id)
        return abs_ids

    def _watch_bookorbit_recent(self, only: set | None = None) -> None:
        """Poll only the BookOrbit books whose recently-read row changed since last tick.

        One request per user instead of one per book, so it runs on every poller tick
        while instant sync is on, whatever the BookOrbit poll mode. Each reader is
        checked on its own, so one failure never skips the others. ``only``: check just
        these readers, between ticks.
        """
        if not env_truthy('INSTANT_SYNC_ENABLED'):
            return
        by_user: dict = {}
        for client_name in self._RECENT_WATCH_CLIENTS:
            for user_id, sync_client in self._poll_targets(client_name):
                by_user.setdefault(user_id, []).append((client_name, sync_client))

        with self._announced_lock:
            for uid in (set(self._announced_due) | set(self._announced_books)) - by_user.keys():
                self._announced_due.pop(uid, None)
                self._announced_books.pop(uid, None)

        conditions = get_persistent_condition_logger()
        for user_id, clients in by_user.items():
            if only is not None and user_id not in only:
                continue
            condition_key = f"bookorbit_recent_watch_failed:{user_id}"
            with self._announced_lock:
                # What is announced from here on is for the check after this one.
                self._announced_due.pop(user_id, None)
                announced = self._announced_books.pop(user_id, set())
                self._recent_read_at[user_id] = time.time()
            try:
                ok = self._watch_bookorbit_recent_for_user(user_id, clients, announced, tick=only is None)
            except Exception as e:
                logger.debug(f"ClientPoller: BookOrbit recently-read check for user {user_id} failed: {e}", exc_info=True)
                ok = False
            if ok:
                conditions.resolve(
                    logger, condition_key, "✅ BookOrbit recently-read check works again for user %s", user_id
                )
            else:
                if announced:
                    with self._announced_lock:  # for the next tick
                        self._announced_books.setdefault(user_id, set()).update(announced)
                conditions.warn(
                    logger, condition_key,
                    "⚠️ BookOrbit recently-read check failed for user %s; BookOrbit changes "
                    "wait for the scheduled sync", user_id,
                )

    def _watch_bookorbit_recent_for_user(self, user_id, clients, announced: set = frozenset(),
                                         tick: bool = True) -> bool:
        """One reader's watch tick; False when the list could not be read.

        The new list is kept only once its changes were handed on, so an error
        part-way leaves them to be found again next tick. Books whose read failed
        are retried for a few ticks; books held for settling are re-checked once their
        row has been still for ``_RECENT_SETTLE_SECONDS``. ``announced``: books BookOrbit
        named itself; their row need not show it (the list carries the main file's progress).
        ``tick``: False for a look between ticks, which does not use up a retry.
        """
        rows = clients[0][1].client.get_recently_read(self._RECENT_WATCH_SIZE)
        if rows is None:
            return False
        current = [(row['id'], self._recent_row_signature(row))
                   for row in rows if isinstance(row, dict) and row.get('id') is not None]
        touched, overflow = self._recent_touched(self._recent_snapshot.get(user_id), current)
        row_touched_abs_ids: set = set()
        for bid in touched:
            row_touched_abs_ids |= self._books_for_bookorbit_id(user_id, str(bid))
        touched_abs_ids = set(row_touched_abs_ids)
        for bid in announced - touched:
            touched_abs_ids |= self._books_for_bookorbit_id(user_id, str(bid))
        now = time.time()
        playing = {abs_id for abs_id in row_touched_abs_ids
                   if now - self._recent_moved_at.get((user_id, abs_id), 0) <= self._PLAYING_GAP_SECONDS}
        for abs_id in row_touched_abs_ids:
            self._recent_moved_at[(user_id, abs_id)] = now

        active_books = None
        for client_name, sync_client in clients:
            retry = self._recent_retry.setdefault((user_id, client_name), {})
            settle = self._is_settle_wait_enabled(client_name)
            # A held book is released only after its row stayed still for the whole
            # settle window; BookOrbit saves a playing book only every 30-60 s.
            still_for = self._RECENT_SETTLE_SECONDS if settle else self._SMALL_STEP_SETTLE_SECONDS
            settled = {
                abs_id for (uid, name, abs_id) in self._pending_sync
                if uid == user_id and name == client_name
                and now - self._recent_moved_at.get((user_id, abs_id), 0) >= still_for
            }
            wanted = touched_abs_ids | set(retry) | settled
            if not wanted and not overflow:
                continue
            if active_books is None:
                active_books = self._db.get_books_by_status('active')
            # A cold book only syncs when the bridge has not just written either
            # BookOrbit side: that write moves the row too, and is not the reader's.
            unseen_ok = {
                abs_id for abs_id in wanted
                if not any(self._recent_self_write(name, abs_id, user_id) for name in self._RECENT_WATCH_CLIENTS)
            }
            failed: set = set()
            self._poll_client_for_user(
                client_name, sync_client, user_id, [b for b in active_books if b.abs_id in wanted],
                settle, sync_unseen=unseen_ok, failed=failed, settle_ready=settled, playing=playing,
            )
            if overflow:
                logger.info(f"📡 {client_name}: recently-read list turned over — checking every book once")
                self._poll_client_for_user(
                    client_name, sync_client, user_id, [b for b in active_books if b.abs_id not in wanted], settle,
                )
            for abs_id in wanted:
                tries = retry.pop(abs_id, 0) + int(tick)
                if abs_id in failed and tries < self._RECENT_RETRY_TICKS:
                    retry[abs_id] = tries
        for key in [k for k, t in self._recent_moved_at.items()
                    if k[0] == user_id and now - t >= self._RECENT_SETTLE_SECONDS
                    and not any((user_id, name, k[1]) in self._pending_sync for name in self._RECENT_WATCH_CLIENTS)]:
            del self._recent_moved_at[key]
        self._recent_snapshot[user_id] = current
        return True

    _KINDLE_HOT_INTERVAL = 30
    _KINDLE_HOT_COUNT = 2

    def _watch_kindle_account(self) -> None:
        """Read the current Kindle books per connected reader."""
        if not env_truthy('INSTANT_SYNC_ENABLED'):
            return
        conditions = get_persistent_condition_logger()
        for user_id, sync_client in self._poll_targets('Kindle'):
            if user_id is None:
                continue
            condition_key = f"kindle_account_watch_failed:{user_id}"
            try:
                ok = self._watch_kindle_account_for_user(user_id, sync_client)
            except Exception as e:
                logger.debug("ClientPoller: Kindle account check for user %s failed: %s",
                             user_id, e, exc_info=True)
                ok = False
            if ok is True:
                conditions.resolve(logger, condition_key,
                                   "✅ Kindle account check works again for user %s", user_id)
            elif ok is False:
                conditions.warn(logger, condition_key,
                                "⚠️ Kindle account check failed for user %s; Kindle changes "
                                "wait for the scheduled sync", user_id)

    def _watch_kindle_account_for_user(self, user_id: int, sync_client: "KindleSyncClient") -> bool | None:
        """Poll at most two linked active books, ranked by this reader's state times."""
        now = time.monotonic()
        last = self._kindle_last_check.get(user_id)
        if last is not None and now - last < self._KINDLE_HOT_INTERVAL:
            return None
        if sync_client._throttled():
            return None
        device = sync_client._device()
        if device is None:
            return None

        # Charge the tick before selection, including failed attempts.
        self._kindle_last_check[user_id] = now
        linked = {link["abs_id"] for link in self._db.get_kindle_links(user_id, device["device_serial"])
                  if link["status"] == "linked"}
        books = [book for book in self._db.get_books_by_status('active') if book.abs_id in linked]
        if not books:
            return None
        newest: dict[str, float] = {}
        for state in self._db.get_all_states(user_id, abs_ids={book.abs_id for book in books}):
            newest[state.abs_id] = max(newest.get(state.abs_id, 0.0), state.last_updated or 0.0)
        books.sort(key=lambda book: (-newest.get(book.abs_id, 0.0), book.abs_id))
        hot_books = books[:self._KINDLE_HOT_COUNT]
        moved: set[str] = set()
        self._poll_client_for_user(
            'Kindle', sync_client, user_id, hot_books,
            self._is_settle_wait_enabled('Kindle'), moved=moved,
        )
        trigger = self.kindle_annotation_trigger
        if moved and trigger is not None:
            threading.Thread(target=trigger, kwargs={'user_id': user_id}, daemon=True).start()
        return True

    def _poll_client(self, client_name: str) -> None:
        """Poll this client for every target user (or globally) and trigger
        per-user sync on change."""
        targets = self._poll_targets(client_name)
        if not targets:
            return

        try:
            active_books = self._db.get_books_by_status('active')
        except Exception as e:
            logger.debug(f"ClientPoller: could not fetch active books: {e}")
            return

        wait_for_settle = self._is_settle_wait_enabled(client_name)

        total_checked = 0
        for user_id, sync_client in targets:
            total_checked += self._poll_client_for_user(
                client_name, sync_client, user_id, active_books, wait_for_settle
            )
            if client_name == 'Kindle' and user_id is not None:
                self._send_new_matches_to_kindle(user_id, sync_client)

        logger.debug(
            f"📡 {client_name} poll: checked {total_checked} across {len(targets)} target(s)"
        )

    def _send_new_matches_to_kindle(self, user_id: int, sync_client) -> None:
        """"Send new matches to my Kindle": send this reader's newly claimed books in the background."""
        from src.services import kindle_discovery
        from src.utils.user_context import reset_current_user_id, set_current_user_id

        def run() -> None:
            token = set_current_user_id(user_id)
            try:
                kindle_discovery.send_new_matches(self._db, sync_client.ebook_parser, user_id)
            except Exception as e:
                logger.debug(f"ClientPoller: Kindle new-match send failed for user {user_id}: {e}", exc_info=True)
            finally:
                reset_current_user_id(token)

        # One send run per reader: a tick during a slow run returns at once.
        threading.Thread(target=run, daemon=True).start()

    def _self_write_window(self, client_name: str) -> int:
        """Self-write lookback covering one full poll gap for this client.

        A push is only observable at the NEXT poll of this client — up to a
        whole poll interval later, far past the tracker's 60s default. With the
        short window, the echo of our own write (fresh timestamp/locator, same
        percentage) reads as an external change and bounces a spurious sync
        cycle after every push. Real jumps still get through the widened
        window via the echo-percentage tolerance check.
        """
        env_prefix = dict(self._POLLABLE).get(client_name)
        interval = self._get_interval(env_prefix) if env_prefix else 0
        return max(interval + 60, 60)

    def _recent_self_write(self, client_name: str, abs_id: str, user_id):
        """Return BookBridge's recent write for this client/book, if any.

        Consults the polled user's namespace and — for a per-user poll — the
        global (``user_id=None``) namespace, because a sync triggered by the
        global ABS socket listener (the admin, whose token equals ``ABS_KEY``)
        runs unscoped and records its pushes under ``None``. Without the fallback
        a per-user poll mistakes that push for an external change and bounces a
        sync straight back — an instant-sync feedback loop.
        """
        from src.services.write_tracker import get_recent_write

        window = self._self_write_window(client_name)
        recent = get_recent_write(client_name, abs_id, suppression_window=window, user_id=user_id)
        if recent is None and user_id is not None:
            recent = get_recent_write(client_name, abs_id, suppression_window=window, user_id=None)
        return recent

    def _poll_client_for_user(self, client_name, sync_client, user_id, active_books, wait_for_settle,
                              sync_unseen=(), failed=None, settle_ready=None, moved: set[str] | None = None,
                              playing: set[str] = frozenset()) -> int:
        """Fetch current position for each active book for one user and trigger
        sync on change. Returns the number of books checked.

        ``sync_unseen``: abs_ids the caller already knows moved, so one with no cached
        position syncs instead of only being cached. ``failed``: a set that collects
        abs_ids whose position could not be read. ``settle_ready``: when given, only
        these held books may be released as settled; the rest stay held.
        ``moved``: when supplied, collects accepted movements after echo suppression.
        ``playing``: books that keep moving from check to check, whose small audio steps may wait.
        """
        if not sync_client or not sync_client.is_configured():
            return 0

        from src.services.write_tracker import marker_echo_verdict

        # Per-user poll: restrict to the books this user actually claimed. The
        # catalog is shared, so scanning every active book wastes a network call
        # per book and — where two users share a client (same KoSync account) —
        # lets a delta be attributed to whichever bundle observed it first. A
        # global/None poll (single-user) keeps scanning everything.
        linked_ids = None
        if user_id is not None:
            try:
                linked_ids = self._db.get_linked_abs_ids(user_id)
            except Exception as e:
                logger.debug(f"ClientPoller: could not resolve linked books for user {user_id}: {e}")
                return 0

        checked = 0
        for book in active_books:
            try:
                if linked_ids is not None and book.abs_id not in linked_ids:
                    continue
                if hasattr(sync_client, "supports_book") and not sync_client.supports_book(book):
                    continue
                current_state = sync_client.get_service_state(book, prev_state=None)
                current_pct = current_state.current.get('pct') if current_state is not None else None
                if current_pct is None:
                    if failed is not None:
                        failed.add(book.abs_id)
                    continue

                checked += 1
                cache_key = (user_id, client_name, book.abs_id)
                current_marker = self._state_fingerprint(current_state.current)
                last_marker = self._last_known.get(cache_key)
                last_pct = self._cached_pct(last_marker, fallback=current_pct)
                last_binding = None
                if isinstance(last_marker, tuple) and len(last_marker) == 3 and last_marker[0] == "state":
                    last_binding = dict(last_marker[2]).get("kindle_doc")
                current_binding = current_state.current.get("kindle_doc")
                if (client_name == "Kindle" and current_state.follower_only
                        and current_state.current.get("kindle_sent")
                        and (last_marker is None or last_binding != current_binding)):
                    # First readable position after opening a document BookBridge sent. This
                    # schedules a fill-only cycle; it is not a reader movement observation.
                    self._last_known[cache_key] = current_marker
                    logger.info(
                        "📡 Kindle poll: '%s' became readable after being sent; initializing its starting position",
                        book.abs_title,
                    )
                    threading.Thread(
                        target=self._sync_manager.sync_cycle,
                        kwargs={'target_abs_id': book.abs_id, 'user_id': user_id},
                        daemon=True,
                    ).start()
                    continue
                if client_name == "Kindle" and last_marker is not None and last_binding != current_binding:
                    self._last_known[cache_key] = current_marker
                    logger.info("📡 Kindle poll: '%s' is linked to another Kindle document; its position is the "
                                "starting point, not a move", book.abs_title)
                    continue
                marker_changed = self._state_changed(last_marker, current_marker, last_pct, current_pct)
                echo_tolerance = self._echo_tolerance
                if (is_cbz_book(book)
                        and callable(getattr(sync_client, 'supports_fixed_page_progress', None))
                        and sync_client.supports_fixed_page_progress() is True
                        and coerce_page(current_state.current.get('page')) is not None
                        and not current_state.current.get('_page_is_estimated')):
                    # Concrete CBZ pages have canonical fractions; a one-page
                    # turn must not fit inside the ordinary ebook echo margin.
                    echo_tolerance = 1e-9

                if last_marker is None and book.abs_id not in sync_unseen:
                    logger.debug(
                        f"📡 {client_name} poll: '{book.abs_title}' initial position cached ({current_pct:.1%})"
                    )
                elif marker_changed or last_marker is None:
                    small_step = (
                        client_name == "BookOrbitAudio" and book.abs_id in playing and not wait_for_settle
                        and self._sync_manager.hold_audio_step(user_id, book, current_state) is True
                    )
                    # Check write-suppression before acting.
                    recent = self._recent_self_write(client_name, book.abs_id, user_id)
                    # A client-supplied position marker (#447) is judged by identity
                    # first: True/False settles echo-vs-foreign outright; None (no
                    # marker on either side) falls back to the percentage match below.
                    echo_verdict = marker_echo_verdict(recent, current_state.current.get('_position_marker'))
                    if echo_verdict is True:
                        logger.debug(
                            f"📡 {client_name} poll: Ignoring self-triggered change for '{book.abs_title}'"
                        )
                    elif echo_verdict is False:
                        if moved is not None and last_marker is not None:
                            moved.add(book.abs_id)
                        self._trigger_or_defer_sync(
                            client_name, book, last_pct, current_pct,
                            wait_for_settle, during_suppression=True, user_id=user_id, small_step=small_step,
                        )
                    elif recent is not None:
                        recent_pct = recent.get("pct")
                        if (
                            recent_pct is not None
                            and abs(current_pct - recent_pct) > echo_tolerance
                        ):
                            if moved is not None and last_marker is not None:
                                moved.add(book.abs_id)
                            self._trigger_or_defer_sync(
                                client_name, book, last_pct, current_pct,
                                wait_for_settle, during_suppression=True, user_id=user_id, small_step=small_step,
                            )
                        else:
                            logger.debug(
                                f"📡 {client_name} poll: Ignoring self-triggered change for '{book.abs_title}'"
                            )
                    else:
                        if moved is not None and last_marker is not None:
                            moved.add(book.abs_id)
                        self._trigger_or_defer_sync(
                            client_name, book, last_pct, current_pct, wait_for_settle, user_id=user_id,
                            small_step=small_step,
                        )
                elif (settle_ready is None or book.abs_id in settle_ready) and self._pending_sync.pop(
                        (user_id, client_name, book.abs_id), None) is not None:
                    # A deferred change has settled. Re-check write-suppression: a
                    # settle wait spans two poll intervals and can outlast the 60s
                    # suppression window, so a position that is still just an echo of
                    # our own push must not bounce a sync back.
                    recent = self._recent_self_write(client_name, book.abs_id, user_id)
                    # Same identity-first precedence as the marker_changed branch above.
                    echo_verdict = marker_echo_verdict(recent, current_state.current.get('_position_marker'))
                    if echo_verdict is not None:
                        still_self_echo = echo_verdict
                    else:
                        recent_pct = recent.get("pct") if recent else None
                        still_self_echo = recent is not None and (
                            recent_pct is None
                            or abs(current_pct - recent_pct) <= echo_tolerance
                        )
                    if still_self_echo:
                        logger.debug(
                            f"📡 {client_name} poll: '{book.abs_title}' settled at "
                            f"{current_pct:.1%} but still self-write — skipping"
                        )
                    else:
                        if client_name == "BookOrbitAudio" and not wait_for_settle:
                            # A sync that read the position before this step may have ended since.
                            self._sync_manager.hold_audio_step(user_id, book, current_state)
                        logger.info(
                            f"📡 {client_name} poll: '{book.abs_title}' position settled at "
                            f"{current_pct:.1%} — triggering sync"
                        )
                        threading.Thread(
                            target=self._sync_manager.sync_cycle,
                            kwargs={'target_abs_id': book.abs_id, 'user_id': user_id},
                            daemon=True,
                        ).start()

                self._last_known[cache_key] = current_marker

            except Exception as e:
                if failed is not None:
                    failed.add(book.abs_id)
                logger.debug(f"ClientPoller: poll check failed for {client_name}/{getattr(book, 'abs_title', '?')}: {e}")

        return checked
