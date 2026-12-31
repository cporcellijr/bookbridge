"""Watch BookOrbit's channels so finished requests and reading changes are noticed within seconds.

BookOrbit broadcasts an empty ``book-requests:changed`` on its ``/book-requests``
Socket.IO namespace whenever any request changes, including a download becoming
available with its ``matchedBookId``. Each active reader with BookOrbit on keeps
one connection under their own login; a change, or a (re)connect that may have
missed one, re-checks that reader's open requests by id. The regular sync cycle
still checks requests, so a dropped connection only costs speed.

The same connection carries ``/scan``, where BookOrbit announces reading: a
``book:progress-changed`` with the book's id for positions from KOReader and Kobo, and
an empty ``books:changed`` for much else (a finished book, another whole percent of an
audiobook, but also edited metadata). Most page turns and audio saves are not announced
(docs/PLAN_BOOKORBIT_EVENTS.md), so these only make the poller look earlier.
"""
import logging
import threading
import time
from typing import Any, Callable, Optional
from urllib.parse import urlsplit

import socketio

from src.utils.logging_utils import get_persistent_condition_logger

logger = logging.getLogger(__name__)

NAMESPACE = "/book-requests"
CHANGED_EVENT = "book-requests:changed"
READING_NAMESPACE = "/scan"


class BookOrbitRequestWatcher:
    """One supervised connection per active reader; a request change calls ``on_change(user_id)``.

    ``on_reading(user_id, book_id)`` hears about reading, on the socket's thread: it must
    return at once. ``book_id`` is None when BookOrbit did not say which book.
    """

    def __init__(self, database_service: Any, user_client_registry: Any,
                 on_change: Callable[[int], None], *,
                 on_reading: Optional[Callable[[int, Optional[int]], None]] = None,
                 debounce_secs: float = 5.0, idle_secs: float = 60.0, restart_base_secs: float = 5.0,
                 restart_max_secs: float = 300.0, healthy_session_secs: float = 60.0) -> None:
        self._db = database_service
        self._registry = user_client_registry
        self._on_change = on_change
        self._on_reading = on_reading
        self._debounce_secs = debounce_secs
        self._idle_secs = idle_secs
        self._restart_base_secs = restart_base_secs
        self._restart_max_secs = restart_max_secs
        self._healthy_session_secs = healthy_session_secs
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._supervisors: dict[int, threading.Thread] = {}
        self._sockets: dict[int, socketio.Client] = {}
        self._logins: dict[int, tuple] = {}  # what each open connection was opened with
        self._due: dict[int, float] = {}

    def start(self) -> None:
        """Start the user scan (which spawns per-user supervisors) and the debounce loop."""
        threading.Thread(target=self._debounce_loop, daemon=True, name="bookorbit-requests-debounce").start()
        threading.Thread(target=self._user_loop, daemon=True, name="bookorbit-requests-users").start()

    def stop(self) -> None:
        """Stop supervising and close every connection."""
        self._stop.set()
        with self._lock:
            sockets = list(self._sockets.values())
        for sio in sockets:
            try:
                sio.disconnect()
            except Exception as e:
                logger.debug("BookOrbit requests: error closing a connection: %s", e)

    # ---- change handling -------------------------------------------------

    def _reading_changed(self, user_id: int, data: Any) -> None:
        """A named book's position moved. Only its id is used; the position is read from the API."""
        book_id = data.get("bookId") if isinstance(data, dict) else None
        if isinstance(book_id, int) and not isinstance(book_id, bool) and book_id > 0:
            self._on_reading(user_id, book_id)

    def _schedule(self, user_id: int) -> None:
        """Queue a check; a burst of changes becomes one check ``debounce_secs`` after its first."""
        with self._lock:
            self._due.setdefault(user_id, time.monotonic() + self._debounce_secs)

    def _fire_due(self) -> None:
        now = time.monotonic()
        with self._lock:
            ready = [user_id for user_id, due in self._due.items() if due <= now]
            for user_id in ready:
                del self._due[user_id]
        for user_id in ready:
            try:
                # An account disabled (or BookOrbit switched off) while connected must not act on events.
                active, client = self._bookorbit_client(user_id)
                if not active or client is None:
                    self._disconnect(user_id)
                    continue
                self._on_change(user_id)
            except Exception:
                logger.warning("BookOrbit requests: checking user %s's requests failed", user_id, exc_info=True)

    def _disconnect(self, user_id: int, why: str = "account disabled or BookOrbit off") -> None:
        """Close the user's connection; their supervisor then re-checks the account and exits or idles."""
        with self._lock:
            sio = self._sockets.get(user_id)
        if sio is not None:
            logger.info("📡 BookOrbit requests: stopped watching user %s (%s)", user_id, why)
            try:
                sio.disconnect()
            except Exception as e:
                logger.debug("BookOrbit requests: error closing user %s's connection: %s", user_id, e)

    def _debounce_loop(self) -> None:
        # One thread runs every check, so a reader's checks never overlap each other.
        while not self._stop.wait(1.0):
            self._fire_due()

    # ---- supervision -----------------------------------------------------

    def _user_loop(self) -> None:
        """Supervise each active user, looking again for new accounts every ``idle_secs``."""
        while not self._stop.is_set():
            try:
                for user in self._db.list_users():
                    if getattr(user, "active", 1) and not self._running(user.id):
                        self._spawn(user.id)
                self._drop_outdated()
            except Exception:
                logger.warning("BookOrbit requests: could not list users", exc_info=True)
            self._stop.wait(self._idle_secs)

    def _drop_outdated(self) -> None:
        """Close connections of an account that is gone or now logs in to BookOrbit differently."""
        with self._lock:
            logins = dict(self._logins)
        for user_id, login in logins.items():
            try:
                active, client = self._bookorbit_client(user_id)
            except Exception:
                logger.warning("BookOrbit requests: could not check user %s's BookOrbit login", user_id, exc_info=True)
                continue
            if not active or client is None:
                self._disconnect(user_id)
            elif client.login_identity() != login:
                self._disconnect(user_id, "its BookOrbit login changed")

    def _running(self, user_id: int) -> bool:
        with self._lock:
            thread = self._supervisors.get(user_id)
        return thread is not None and thread.is_alive()

    def _spawn(self, user_id: int) -> None:
        thread = threading.Thread(target=self._supervise, args=(user_id,), daemon=True,
                                  name=f"bookorbit-requests-{user_id}")
        with self._lock:
            self._supervisors[user_id] = thread
        thread.start()

    def _bookorbit_client(self, user_id: int) -> tuple[bool, Optional[Any]]:
        """``(account_active, configured BookOrbit client or None)`` for this user right now."""
        user = self._db.get_user(user_id)
        if user is None or not getattr(user, "active", 1):
            return False, None
        client = getattr(self._registry.get_clients(user_id), "bookorbit_client", None)
        return True, (client if client is not None and client.is_configured() else None)

    def _supervise(self, user_id: int) -> None:
        """Keep one connection open for the user, reconnecting (with backoff) with fresh credentials."""
        key = f"bookorbit_request_watch:{user_id}"
        backoff = self._restart_base_secs
        while not self._stop.is_set():
            try:
                active, client = self._bookorbit_client(user_id)
            except Exception:
                logger.warning("BookOrbit requests: could not load user %s's BookOrbit client", user_id, exc_info=True)
                active, client = True, None
            if not active:
                return
            if client is None:
                self._stop.wait(self._idle_secs)
                continue
            started = time.monotonic()
            self._watch(user_id, client, key)
            if time.monotonic() - started >= self._healthy_session_secs:
                backoff = self._restart_base_secs
            if self._stop.wait(backoff):
                return
            backoff = min(backoff * 2, self._restart_max_secs)

    def _watch(self, user_id: int, client: Any, key: str) -> None:
        """Hold one connection until it ends; a connect and every change schedule a check."""
        login = client.login_identity()
        token, base_url = client._get_fresh_token(), client._get_base_url()
        if not token or not base_url:
            get_persistent_condition_logger().warn(
                logger, key, "⚠️ BookOrbit requests: user %s has no BookOrbit login to watch requests with", user_id,
            )
            return
        sio = socketio.Client(reconnection=False, logger=False, engineio_logger=False)

        def watching(*_: Any) -> None:
            get_persistent_condition_logger().resolve(
                logger, key, "📡 BookOrbit requests: watching user %s's requests again", user_id,
            )
            logger.info("📡 BookOrbit requests: watching user %s's requests", user_id)
            self._schedule(user_id)

        namespaces = [NAMESPACE]
        sio.on("connect", watching, namespace=NAMESPACE)
        # BookOrbit first accepts a channel and then refuses it.
        sio.on("unauthorized", lambda *_: logger.info(
            "📡 BookOrbit requests: BookOrbit refused user %s's login, or the account may not request books", user_id,
        ), namespace=NAMESPACE)
        sio.on(CHANGED_EVENT, lambda *_: self._schedule(user_id), namespace=NAMESPACE)
        if self._on_reading is not None:
            # First: the library drops the whole connection when the only channel open so far is refused.
            namespaces.insert(0, READING_NAMESPACE)
            sio.on("connect", lambda *_: logger.info("📡 BookOrbit reading: listening for user %s", user_id),
                   namespace=READING_NAMESPACE)
            sio.on("book:progress-changed", lambda data=None, *_: self._reading_changed(user_id, data),
                   namespace=READING_NAMESPACE)
            sio.on("books:changed", lambda *_: self._on_reading(user_id, None), namespace=READING_NAMESPACE)
        path = urlsplit(base_url).path.strip("/")
        with self._lock:
            if self._stop.is_set():
                return
            self._sockets[user_id] = sio
            self._logins[user_id] = login
        try:
            # Waiting would drop every channel when BookOrbit doesn't have one or refuses it (a
            # reader without request permission), and miss a refusal that comes meanwhile.
            sio.connect(base_url, namespaces=namespaces, auth={"token": token},
                        transports=["websocket"], wait=False,
                        socketio_path=f"{path}/socket.io" if path else "socket.io")
            sio.wait()
        except Exception:
            get_persistent_condition_logger().warn(
                logger, key,
                "⚠️ BookOrbit requests: could not watch user %s's requests; the regular sync still checks them",
                user_id, exc_info=True,
            )
        finally:
            with self._lock:
                if self._sockets.get(user_id) is sio:
                    del self._sockets[user_id]
                    del self._logins[user_id]
            try:
                sio.disconnect()
            except Exception as e:
                logger.debug("BookOrbit requests: error closing user %s's connection: %s", user_id, e)
