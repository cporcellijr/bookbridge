"""Live playback position for devices that follow the narration.

The Audiobookshelf socket listener hands every progress report it hears to
:func:`get_playback_service`. A device asks ``GET /device-sync/books/<id>/playback``
and gets "playing or not, where, how fast" for right now, worked out by
:mod:`src.services.playback_tracker`. It can hold the request open until the
answer changes (play, pause, skip, a new speed), so it needs no polling loop of
its own and learns of a pause within a second or two.

Two things the socket cannot tell it are handled here:

* **Pauses.** Audiobookshelf does not announce the report a player makes when
  it pauses. So while a book is playing *and a device is following it*, the
  stored progress is looked at every second or two; a new value there is the
  player's latest report. Nobody following, nothing fetched.
* **BookBridge's own writes.** The stored progress is also where BookBridge
  puts a position it synced from elsewhere. Those are remembered and never
  taken for the player's position.

Everything is in memory and per process. Nothing here writes anywhere.
"""

import logging
import threading
import time
import uuid
from typing import Callable, Dict, Optional, Tuple

from src.services.playback_tracker import Playback

logger = logging.getLogger(__name__)

MAX_WAIT_SECONDS = 25.0       # longest a device's request is held open
LOOK_EVERY_SECONDS = 1.5      # how often the stored progress is looked at while playing
FOLLOWER_TTL_SECONDS = 90.0   # a device that has not asked for this long is gone
SAME_POSITION = 0.01          # two stored positions this close are the same write
SEED_RETRY_SECONDS = 5.0      # how soon a failed first read of the stored progress is tried again
MAX_WAITERS_PER_SCOPE = 4     # held requests per listener account; more are answered at once
MAX_ENTRIES = 200             # books remembered; the idlest are dropped beyond this
IDLE_ENTRY_SECONDS = 3600.0

# (currentTime in seconds, lastUpdate as epoch seconds) of a book's stored progress, or None
FetchProgress = Callable[[str], Optional[Tuple[float, float]]]
Key = Tuple[object, str]      # (listener's user id or None, abs_id)


class _Entry:
    def __init__(self) -> None:
        self.playback = Playback()
        self.item_id: Optional[str] = None        # the Audiobookshelf library item
        self.heard: Optional[Tuple[float, float]] = None      # (time, position): the player's last report
        self.synced: Optional[Tuple[float, float]] = None     # (time, position): BookBridge's last write
        self.followed_at = 0.0
        self.looked_at = 0.0
        self.looked_update: Optional[float] = None
        self.seeded = False
        self.seed_tried_at = -1e18


class PlaybackService:
    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self._clock = clock
        self._cond = threading.Condition()
        self._entries: Dict[Key, _Entry] = {}
        self._sources: Dict[object, FetchProgress] = {}
        self._worker: Optional[threading.Thread] = None
        self._waiters: Dict[object, int] = {}
        # `rev` values are only comparable within one process: a restart must not
        # hand a waiting device a number it already holds.
        self._instance = uuid.uuid4().hex[:8]

    # ------------------------------------------------------------------ fed by the socket listener

    def register_source(self, user_id, fetch: FetchProgress) -> None:
        """A connected listener's way of reading one book's stored progress."""
        with self._cond:
            self._sources[user_id] = fetch

    def unregister_source(self, user_id, fetch: Optional[FetchProgress] = None) -> None:
        """Forget a listener. With ``fetch``, only if it is still the registered one,
        so a listener that is stopping late cannot remove its replacement."""
        with self._cond:
            if fetch is None or self._sources.get(user_id) == fetch:
                self._sources.pop(user_id, None)

    def has_source(self, user_id) -> bool:
        with self._cond:
            return user_id in self._sources

    def on_progress_event(self, user_id, abs_id: str, item_id: str, current_time, own_write: bool,
                          recent_own_write: bool = False) -> None:
        """A progress update announced on the socket for one of the user's books.

        ``own_write``: the event names BookBridge as its author. ``recent_own_write``:
        BookBridge wrote this book's progress a moment ago (the write tracker). Such a
        write may not touch the audio position at all (ebook progress, finished flag),
        so an event that repeats the position already known is then taken for its echo.
        """
        try:
            cur = float(current_time)
        except (TypeError, ValueError):
            return
        now = self._clock()
        with self._cond:
            entry = self._entry((user_id, abs_id), now)
            entry.item_id = item_id
            if recent_own_write and not own_write:
                known = entry.heard or entry.synced
                own_write = known is not None and abs(known[1] - cur) < SAME_POSITION
            if own_write:
                entry.synced = (now, cur)
                return
            self._player_report(entry, cur, now)

    def _entry(self, key: Key, now: float) -> _Entry:
        # caller holds the lock
        entry = self._entries.get(key)
        if entry is None:
            if len(self._entries) >= MAX_ENTRIES:
                self._drop_idle(now)
            entry = self._entries[key] = _Entry()
        return entry

    def _drop_idle(self, now: float) -> None:
        # caller holds the lock
        def last_used(item) -> float:
            e = item[1]
            return max(e.followed_at, e.heard[0] if e.heard else 0.0, e.synced[0] if e.synced else 0.0)
        for key, e in sorted(self._entries.items(), key=last_used):
            if len(self._entries) < MAX_ENTRIES and now - last_used((key, e)) < IDLE_ENTRY_SECONDS:
                break
            del self._entries[key]

    def _player_report(self, entry: _Entry, cur: float, now: float) -> None:
        # caller holds the lock
        entry.heard = (now, cur)
        if entry.playback.report(cur, now):
            self._cond.notify_all()

    # ------------------------------------------------------------------ asked by devices

    def get(self, user_id, abs_id: str, item_id: Optional[str] = None,
            rev: Optional[str] = None, wait: float = 0.0) -> Optional[dict]:
        """The estimate for now, or None when no listener serves this user.

        With ``rev`` (the last answer's) and ``wait``, returns as soon as the
        answer is a different one, or after ``wait`` seconds with the same.
        """
        deadline = self._clock() + max(0.0, min(float(wait or 0.0), MAX_WAIT_SECONDS))
        with self._cond:
            if user_id not in self._sources:
                return None
            now = self._clock()
            entry = self._entry((user_id, abs_id), now)
            if item_id and not entry.item_id:
                entry.item_id = item_id
            entry.followed_at = now
            need_seed = not entry.seeded and now - entry.seed_tried_at >= SEED_RETRY_SECONDS
            if need_seed:
                entry.seed_tried_at = now
        if need_seed:
            self._seed(user_id, entry)
        self._ensure_worker()
        with self._cond:
            held = rev is not None and self._waiters.get(user_id, 0) < MAX_WAITERS_PER_SCOPE
            if held:
                self._waiters[user_id] = self._waiters.get(user_id, 0) + 1
            try:
                while held and self._rev(entry) == rev:
                    left = deadline - self._clock()
                    if left <= 0:
                        break
                    self._cond.wait(min(left, 5.0))
                    entry.followed_at = self._clock()
            finally:
                if held:
                    self._waiters[user_id] -= 1
            now = self._clock()
            out = entry.playback.snapshot(now)
            out["rev"] = self._rev(entry)
            out["server_time"] = round(now, 3)
            return out

    def _rev(self, entry: _Entry) -> str:
        return "%s-%d" % (self._instance, entry.playback.rev)

    def _seed(self, user_id, entry: _Entry) -> None:
        """Start from where the audio was left: the stored progress, unless that is
        BookBridge's own later write, in which case what the player last said.
        When nothing can be read yet the next request tries again."""
        stored = self._fetch(user_id, entry)
        with self._cond:
            if entry.playback.estimator.t is not None:
                entry.seeded = True       # a report got there first
                return
            heard, synced = entry.heard, entry.synced
            if stored is None:
                if heard:
                    entry.playback.seed(heard[1], heard[0])
                    entry.seeded = True
                return
            cur, updated = stored
            if heard and synced and synced[0] > heard[0] and abs(synced[1] - cur) < SAME_POSITION:
                cur, updated = heard[1], heard[0]
            entry.playback.seed(cur, updated)
            entry.seeded = True
            self._cond.notify_all()

    def _fetch(self, user_id, entry: _Entry) -> Optional[Tuple[float, float]]:
        with self._cond:
            fetch, item_id = self._sources.get(user_id), entry.item_id
        if fetch is None or not item_id:
            return None
        try:
            return fetch(item_id)
        except Exception as e:
            logger.debug("Playback: could not read stored progress for %s: %s", item_id, e)
            return None

    # ------------------------------------------------------------------ while someone follows

    def _ensure_worker(self) -> None:
        with self._cond:
            if self._worker is not None and self._worker.is_alive():
                return
            self._worker = threading.Thread(target=self._work, name="playback-follow", daemon=True)
            self._worker.start()

    def _followed(self, now: float):
        return [(key, e) for key, e in self._entries.items() if now - e.followed_at < FOLLOWER_TTL_SECONDS]

    def _work(self) -> None:
        while True:
            time.sleep(0.5)
            try:
                if not self.step():
                    with self._cond:
                        if not self._followed(self._clock()):
                            self._worker = None
                            return
            except Exception:
                logger.exception("Playback: follow worker error")

    def step(self) -> bool:
        """One pass over the books being followed. False when there are none."""
        now = self._clock()
        with self._cond:
            followed = self._followed(now)
            due = []
            for key, entry in followed:
                if entry.playback.tick(now):
                    self._cond.notify_all()
                if entry.playback.estimator.moving and now - entry.looked_at >= LOOK_EVERY_SECONDS:
                    entry.looked_at = now
                    due.append((key, entry))
        for key, entry in due:
            stored = self._fetch(key[0], entry)
            if stored is None:
                continue
            cur, updated = stored
            with self._cond:
                if updated == entry.looked_update:
                    continue
                entry.looked_update = updated
                if entry.synced and abs(entry.synced[1] - cur) < SAME_POSITION:
                    continue              # BookBridge's own write, not the player
                if entry.heard and abs(entry.heard[1] - cur) < SAME_POSITION:
                    # Stored again with the position already heard: the other half of
                    # the player's report, or a write that left the audio position
                    # alone (ebook progress, finished flag). Nothing new either way.
                    continue
                self._player_report(entry, cur, self._clock())
        return bool(followed)


_service: Optional[PlaybackService] = None
_service_lock = threading.Lock()


def get_playback_service() -> PlaybackService:
    global _service
    with _service_lock:
        if _service is None:
            _service = PlaybackService()
        return _service
