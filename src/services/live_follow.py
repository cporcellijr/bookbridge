"""Follow Mode: tells a reader which sentence of its book is being narrated right now.

While a reader asks, one thread per (user, book) looks at the user's own audio
services about once a second, feeds what it sees to a ``PlaybackTracker`` and wakes
the waiting requests when playback did something the reader could not have worked out
itself. It stops shortly after the last request.

Everything here is for showing. Nothing is written to the database or to a service,
and nothing reaches the sync engine: an estimated position must never become progress.
"""

import logging
import threading
import time
from collections import OrderedDict
from typing import TYPE_CHECKING, Dict, List, Optional, Tuple

from src.services.follow_timeline import FollowTimeline, build_timeline
from src.services.playback_tracker import PLAYING, WAITING, Estimate, PlaybackTracker
from src.services.write_tracker import get_recent_write, marker_echo_verdict
from src.sync_clients.abs_ebook_sync_client import ABSEbookSyncClient
from src.utils.service_names import SERVICE_DISPLAY_NAMES
from src.utils.user_context import (
    reset_current_user_credentials,
    reset_current_user_id,
    set_current_user_credentials,
    set_current_user_id,
)

if TYPE_CHECKING:
    from src.db.database_service import DatabaseService
    from src.db.models import Book
    from src.services.alignment_service import AlignmentService
    from src.services.user_client_registry import UserClientRegistry
    from src.utils.ebook_utils import EbookParser

logger = logging.getLogger(__name__)

# The audio sync clients whose reports say when a position was taken.
_PLAYERS = ("BookOrbitAudio", "ABS")
# Maps drawn as a straight line from start to end: they know no sentence's time.
_UNTIMED_METHODS = frozenset({"linear", "storyteller_linear"})
_WINDOW_BACK = 20.0
_WINDOW_AHEAD = 300.0
_LOOK_SECONDS = 1.0
# A source that fails or holds no position yet is looked at less often.
_IDLE_LOOK_SECONDS = 10.0
# How long to keep looking after the last request: long enough to reconnect.
_LINGER_SECONDS = 45.0
_MAX_HOLD_SECONDS = 25.0
_MAX_FOLLOWS = 20
_TIMELINES_KEPT = 3
# How far playback may leave the line a reader was given before it is told.
_TOLD_TOLERANCE = 0.3
# Players known to send their regular reports at whole multiples of so many seconds of audio, by the
# name and device maker they give Audiobookshelf. See ``PlaybackTracker.marks``. Not Absorb on
# Android: it looks only once a second there, so its reports land anywhere in the second after a mark.
_REPORT_MARKS = {("absorb", "apple"): 5.0}
# Sessions that say nothing about the audio player: BookBridge's own, from writing a position, and
# the time Absorb spent showing the ebook.
_NOT_PLAYERS = frozenset({"", "bookbridge", "absorb (ebook)"})
# How often to ask which player it is, while nothing plays.
_PLAYER_CHECK_SECONDS = 30.0


class _Follow:
    """One user listening to one book."""

    def __init__(self, book: "Book", user_id: Optional[int], bundle) -> None:
        self.book = book
        self.user_id = user_id
        self.changed = threading.Condition()
        self.wanted_until = 0.0
        # Starts at the clock so a version from before a restart is never taken for a current one.
        self.version = int(time.time() * 1000)
        self.trackers: Dict[str, PlaybackTracker] = {}
        # Which item each tracker has been watching.
        self._items: Dict[str, object] = {}
        self._logins: Dict[str, str] = {}
        self.source: Optional[str] = None
        self.reports = 0
        self._told: Tuple[Estimate, float] = (Estimate(WAITING, None, 1.0), 0.0)
        self._skip_until: Dict[str, float] = {}
        self._marks: Dict[str, Optional[float]] = {}
        self._player_checked: Dict[str, float] = {}
        # What each source held at the last look, and what it holds that no player put there.
        self._seen: Dict[str, tuple] = {}
        self._not_the_player: Dict[str, tuple] = {}
        # The speed each player ran at the last time this book was followed, by source and item.
        self.known_rates: Dict[tuple, float] = {}
        self.use(bundle)

    def use(self, bundle) -> None:
        """Take the user's current clients, at the start and when their settings change."""
        logins = {key: value for key, value in (bundle.credentials or {}).items() if key.startswith(("ABS_", "BOOKORBIT_"))}
        with self.changed:
            self.credentials = bundle.credentials
            self._clients = {name: bundle.sync_clients[name] for name in _PLAYERS if name in bundle.sync_clients}
            if logins != self._logins:
                # Another login may be another listener.
                for name in _PLAYERS:
                    self._forget(name)
                self.known_rates.clear()
            self._logins = logins
            self._skip_until.clear()

    def _forget(self, name: str) -> None:
        """Drop everything learned about one source. Call with ``changed`` held."""
        for learned in (self.trackers, self._marks, self._player_checked, self._seen, self._not_the_player):
            learned.pop(name, None)

    @property
    def clients(self) -> dict:
        """The audio services that are switched on for this book right now."""
        return {name: client for name, client in self._clients.items()
                if client.is_configured() and client.supports_book(self.book)}

    def forget_replaced(self, book: "Book", clients: dict) -> Dict[str, object]:
        """The item each source plays ``book`` from. Playback of any other item, or of a source the
        book no longer plays from, says nothing about it now and is dropped."""
        items = {name: self._item_id(name, client, book) for name, client in clients.items()}
        with self.changed:
            for name in _PLAYERS:
                if items.get(name) != self._items.get(name):
                    self._forget(name)
            self._items = items
        return items

    def look(self) -> None:
        """Read every source once and wake the readers if something changed."""
        # A request may replace the book by one linked to other audio at any moment.
        book, clients = self.book, self.clients
        items = self.forget_replaced(book, clients)
        for name, client in clients.items():
            now = time.time()
            if now < self._skip_until.get(name, 0.0):
                continue
            try:
                state = client.get_service_state(book, None)
            except Exception as e:
                logger.warning("Live follow could not read %s for '%s': %s", name, book.abs_id, e, exc_info=True)
                state = None
            current = state.current if state else {}
            position, sampled_at = current.get("ts"), current.get("service_updated_at")
            with self.changed:
                if not self._still_plays(name, client, items[name]):
                    continue
                now = time.time()
                # A book nobody started is at 0 as well, but not since any moment.
                if position is None or (not position and sampled_at is None):
                    self._skip_until[name] = now + _IDLE_LOOK_SECONDS
                    continue
                ours = self._is_our_write(name, items[name], current)
                key = (float(position), sampled_at)
                if key == self._not_the_player.get(name) or self._is_ebook_write(name, items[name], key):
                    # Our write of the ebook's place into the same Audiobookshelf record: the audio
                    # stands where the player left it, with a new time on it. That is not a pause.
                    self._not_the_player[name] = key
                    continue
                self._seen[name] = key
                tracker = self.trackers.get(name)
                ask = (not ours and now >= self._player_checked.get(name, 0.0)
                       and (tracker is None or tracker.estimate(now).state != PLAYING and tracker.is_news(*key)))
            # Before the report is taken in: the first one after pressing play is the one it helps with.
            marks = self._report_marks(name, client, items[name]) if ask else None
            with self.changed:
                if not self._still_plays(name, client, items[name]):
                    continue
                now = time.time()
                if ask:
                    self._player_checked[name], self._marks[name] = now + _PLAYER_CHECK_SECONDS, marks
                tracker = self.trackers.setdefault(name, PlaybackTracker(self.known_rates.get((name, items[name]))))
                tracker.marks = self._marks.get(name)
                if tracker.observe(float(position), sampled_at, now, ours=ours):
                    self.reports += 1
        with self.changed:
            now = time.time()
            estimate = self.estimate(now)
            if self._departs(estimate, now):
                self._told = (estimate, now)
                self.version += 1
                self.changed.notify_all()

    def _still_plays(self, name: str, client, item_id: object) -> bool:
        """Whether an answer read from ``client`` is still about this book. Call with ``changed`` held."""
        return self._clients.get(name) is client and self._items.get(name) == item_id

    def rates(self) -> Dict[tuple, float]:
        """The speeds to start the next follow of this book with."""
        with self.changed:
            measured = {(name, self._items.get(name)): t.rate for name, t in self.trackers.items() if t.rate_known}
            return {**self.known_rates, **measured}

    def estimate(self, now: float) -> Estimate:
        """The player that is running, else the one heard from last. Call with ``changed`` held."""
        best: Tuple[bool, float] = (False, 0.0)
        answer, self.source = Estimate(WAITING, None, 1.0), None
        for name, tracker in self.trackers.items():
            estimate = tracker.estimate(now)
            rank = (estimate.state == PLAYING, tracker.last_report_at or 0.0)
            if rank > best:
                best, answer, self.source = rank, estimate, name
        return answer

    def _departs(self, estimate: Estimate, now: float) -> bool:
        told, told_at = self._told
        if estimate.state != told.state or (estimate.position is None) != (told.position is None):
            return True
        if estimate.position is None:
            return False
        expected = told.position + (told.rate * (now - told_at) if told.state == PLAYING else 0.0)
        return abs(estimate.position - expected) > _TOLD_TOLERANCE or abs(estimate.rate - told.rate) > 0.02

    @staticmethod
    def _report_marks(name: str, client, item_id: object) -> Optional[float]:
        """The marks of the player that last played this item, when it is one whose habits are known."""
        abs_client = getattr(client, "abs_client", None) if name == "ABS" else None
        if abs_client is None:
            return None
        try:
            sessions = (abs_client.get_item_listening_sessions(item_id, items_per_page=5) or {}).get("sessions") or []
        except Exception as e:
            logger.warning("Live follow could not read which player plays '%s': %s", item_id, e, exc_info=True)
            return None
        for session in sessions:
            device = session.get("deviceInfo") or {}
            player, maker = (str(device.get(key) or "").strip().lower() for key in ("clientName", "manufacturer"))
            if player not in _NOT_PLAYERS:
                return _REPORT_MARKS.get((player, maker))
        return None

    @staticmethod
    def _item_id(name: str, client, book: "Book") -> object:
        """The service's own id for the audio ``book`` plays from."""
        return client._audio_item_id(book) if name == "ABS" else client.resolve_bookorbit_book_id(book)

    def _is_ebook_write(self, name: str, item_id: object, key: tuple) -> bool:
        """Whether the same position only got a new time because a sync cycle saved the ebook's place."""
        seen = self._seen.get(name)
        if name != "ABS" or seen is None or key[0] != seen[0] or key[1] is None or key == seen:
            return False
        if ABSEbookSyncClient._resolve_target_id(self.book) != item_id:
            # The ebook is another item there, with a record of its own.
            return False
        recent = get_recent_write("ABS_Ebook", self.book.abs_id, 120, user_id=self.user_id)
        return bool(recent) and -15.0 < key[1] - recent["ts"] < 2.0

    def _is_our_write(self, name: str, item_id: object, current: dict) -> bool:
        """Whether the service only holds what a sync cycle just put there."""
        # Writes to an Audiobookshelf copy of another service's book are noted under its own id.
        recent = get_recent_write(name, item_id if name == "ABS" else self.book.abs_id, 120, user_id=self.user_id)
        verdict = marker_echo_verdict(recent, current.get("_position_marker"))
        if verdict is not None:
            return verdict
        if not recent or recent["pct"] is None or current.get("pct") is None:
            return False
        sampled_at = current.get("service_updated_at")
        if sampled_at is not None and not -15.0 < sampled_at - recent["ts"] < 2.0:
            return False
        return abs(current["pct"] - recent["pct"]) < 0.0005


class LiveFollowService:
    """Answers readers' follow requests. One per process; holds nothing across a restart."""

    def __init__(self, database_service: "DatabaseService", alignment_service: "AlignmentService",
                 ebook_parser: "EbookParser", client_registry: "UserClientRegistry") -> None:
        self._db = database_service
        self._alignment = alignment_service
        self._parser = ebook_parser
        self._registry = client_registry
        self._lock = threading.Lock()
        self._follows: Dict[Tuple[Optional[int], str], _Follow] = {}
        self._timelines: "OrderedDict[tuple, Optional[FollowTimeline]]" = OrderedDict()
        self._timeline_lock = threading.Lock()
        # Listeners keep their speed, so the next follow of a book starts at the last one's.
        self._rates: "OrderedDict[tuple, Dict[tuple, float]]" = OrderedDict()

    def follow(self, book: "Book", user_id: Optional[int], epub: Optional[str], *,
               version: Optional[int] = None, hold: float = 0.0) -> Tuple[int, dict]:
        """``(http_status, body)`` for one request.

        With ``version`` still current, waits up to ``hold`` seconds for playback to
        leave the course that answer described.
        """
        timeline, reason = self._timeline(book, epub)
        if timeline is None:
            return 409, {"status": "unsupported", "reason": reason}
        follow = self._join(book, user_id)
        if follow is None:
            return 503, {"status": "busy"}
        clients = follow.clients
        if not clients:
            return 409, {"status": "unsupported", "reason": "no_player"}
        follow.forget_replaced(book, clients)
        deadline = time.monotonic() + min(max(hold, 0.0), _MAX_HOLD_SECONDS)
        with follow.changed:
            while version == follow.version and time.monotonic() < deadline:
                follow.changed.wait(deadline - time.monotonic())
            now = time.time()
            version, estimate = follow.version, follow.estimate(now)
        body = {
            "status": estimate.state,
            "version": version,
            "source": SERVICE_DISPLAY_NAMES.get((follow.source or "").lower()),
            "position": estimate.position and round(estimate.position, 3),
            "rate": round(estimate.rate, 4),
            "sentences": [],
        }
        if estimate.position is not None:
            until = estimate.position + _WINDOW_AHEAD
            body["until"] = round(until, 3)
            body["sentences"] = [
                [round(s.start, 2), round(s.end, 2), s.pos0, s.pos1, s.length]
                for s in timeline.window(estimate.position - _WINDOW_BACK, until)
            ]
        return 200, body

    def sentences(self, book: "Book", user_id: Optional[int], epub: Optional[str], fragment: int) -> Tuple[int, dict]:
        """``(http_status, body)``: when each sentence of one KOReader DocFragment is narrated.

        For a reader that wants to tell its user where in the audiobook a sentence on the
        page is, so they can move the player there. With the audiobook's chapters, which
        is how players show a position. Nothing is moved from here.
        """
        timeline, reason = self._timeline(book, epub)
        if timeline is None:
            return 409, {"status": "unsupported", "reason": reason}
        return 200, {
            "sentences": [[round(s.start, 2), round(s.end, 2), s.pos0, s.pos1] for s in timeline.in_fragment(fragment)],
            "chapters": self._chapters(book, user_id),
        }

    def _chapters(self, book: "Book", user_id: Optional[int]) -> List[list]:
        """The audiobook's chapters as ``[start, end, title]``, or none when the player has none to give."""
        try:
            # Always the user's present login, and asked anew each time: what one account may see of
            # an item, another may not.
            bundle = self._registry.get_clients(user_id) if user_id is not None else self._registry.new_clients(user_id)
            client = bundle.sync_clients.get("ABS")
            item_id = client._audio_item_id(book) if client and client.is_configured() else None
            if not item_id:
                return []
            user_token = set_current_user_id(user_id)
            credentials_token = set_current_user_credentials(bundle.credentials)
            try:
                details = client.abs_client.get_item_details(item_id)
            finally:
                reset_current_user_credentials(credentials_token)
                reset_current_user_id(user_token)
            return [[float(c.get("start") or 0.0), float(c.get("end") or 0.0), str(c.get("title") or "")]
                    for c in ((details or {}).get("media") or {}).get("chapters") or []]
        except Exception as e:
            logger.warning("Live follow could not read the chapters of '%s': %s", book.abs_id, e, exc_info=True)
            return []

    def _join(self, book: "Book", user_id: Optional[int]) -> Optional[_Follow]:
        """The running follow for this user and book, started if there is none."""
        key = (user_id, book.abs_id)
        wanted_until = time.monotonic() + _MAX_HOLD_SECONDS + _LINGER_SECONDS
        with self._lock:
            follow = self._follows.get(key)
            if follow is not None:
                follow.wanted_until = wanted_until
                # It may have been linked to other audio since.
                follow.book = book
        if follow is not None:
            if user_id is not None and self._registry.get_clients(user_id).credentials != follow.credentials:
                follow.use(self._registry.new_clients(user_id))
            return follow
        started = _Follow(book, user_id, self._registry.new_clients(user_id))
        started.wanted_until = wanted_until
        with self._lock:
            started.known_rates = dict(self._rates.get(key, {}))
        with self._lock:
            # Another reader of the same user may have started it meanwhile.
            follow = self._follows.setdefault(key, started) if len(self._follows) < _MAX_FOLLOWS else None
        if follow is started and started.clients:
            threading.Thread(target=self._run, args=(key, started), daemon=True, name="live-follow").start()
        elif follow is started:
            with self._lock:
                self._follows.pop(key, None)
        return follow

    def _run(self, key: tuple, follow: _Follow) -> None:
        began = time.monotonic()
        logger.info("🎧 Live follow started for '%s' (user %s), looking at %s",
                    key[1], key[0], ", ".join(follow.clients))
        try:
            while True:
                with self._lock:
                    if time.monotonic() > follow.wanted_until:
                        self._follows.pop(key, None)
                        break
                user_token = set_current_user_id(follow.user_id)
                credentials_token = set_current_user_credentials(follow.credentials)
                try:
                    follow.look()
                finally:
                    reset_current_user_credentials(credentials_token)
                    reset_current_user_id(user_token)
                time.sleep(_LOOK_SECONDS)
        finally:
            with self._lock:
                if self._follows.get(key) is follow:
                    del self._follows[key]
                self._rates[key] = follow.rates()
                self._rates.move_to_end(key)
                while len(self._rates) > 5 * _MAX_FOLLOWS:
                    self._rates.popitem(last=False)
        logger.info("🎧 Live follow ended for '%s' (user %s) after %d min: %s", key[1], key[0],
                    (time.monotonic() - began) // 60, _summary(follow))

    def _timeline(self, book: "Book", epub: Optional[str]) -> Tuple[Optional[FollowTimeline], Optional[str]]:
        """The book's timeline, or why it has none. Built once per map and EPUB version."""
        meta = self._db.get_alignment_meta(book.abs_id)
        if meta is None:
            return None, "not_matched_yet"
        if meta["align_method"] in _UNTIMED_METHODS:
            return None, "coarse_alignment"
        if not epub:
            return None, "no_ebook"
        try:
            path = self._parser.resolve_book_path(epub)
            stat = path.stat()
        except OSError as e:
            logger.warning("Live follow could not open the EPUB of '%s': %s", book.abs_id, e, exc_info=True)
            return None, "no_ebook"
        key = (book.abs_id, str(meta["last_updated"]), str(path), stat.st_mtime_ns, stat.st_size)
        # One build at a time; the few seconds only matter to a reader that is starting.
        with self._timeline_lock:
            if key not in self._timelines:
                self._timelines[key] = build_timeline(self._parser, path, self._alignment, book.abs_id)
                while len(self._timelines) > max(_TIMELINES_KEPT, len(self._follows)):
                    self._timelines.popitem(last=False)
            self._timelines.move_to_end(key)
            timeline = self._timelines[key]
        if timeline is None:
            return None, "different_ebook"
        return (timeline, None) if len(timeline) else (None, "coarse_alignment")


def _summary(follow: _Follow) -> str:
    """What the players did, for diagnosing accuracy: rhythm and speed, no positions."""
    parts: List[str] = [f"{follow.reports} reports"]
    for name, tracker in follow.trackers.items():
        rhythm = "/".join(f"{seconds:.0f}" for seconds in tracker.intervals) or "unknown"
        parts.append(f"{name} every {rhythm} s at {tracker.rate:.2f}x")
    return ", ".join(parts)
