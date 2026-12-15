"""Attempt limiter for credential checks: counts the attempt before it is verified."""

import logging
import threading
import time
import unicodedata
from typing import Optional

logger = logging.getLogger(__name__)

Reservation = tuple[str, str, float]


class AuthAttemptLimiter:
    """Per (username, client): ``user_limit`` attempts per ``user_window`` seconds.

    Per client: ``client_usernames`` distinct usernames per ``client_window`` seconds.
    Both are counted BEFORE the credentials are checked, inside one lock, so a burst
    of parallel requests cannot all see the old count. Tables are bounded by
    ``max_keys`` and the username part of a key is truncated to 256 characters.
    Usernames are keyed like dashboard sign-in matches them (NFC + casefold), so two
    spellings of one account share one budget.
    """

    def __init__(self, user_limit: int = 5, user_window: float = 60, client_usernames: int = 10,
                 client_window: float = 900, max_keys: int = 10_000) -> None:
        self._user_limit, self._user_window = user_limit, user_window
        self._client_usernames, self._client_window = client_usernames, client_window
        self._max_keys = max_keys
        self._lock = threading.Lock()
        self._by_user: dict[Reservation, list[float]] = {}
        self._by_client: dict[str, dict[str, float]] = {}
        self._spray_logged: dict[str, float] = {}

    def reserve(self, username: str, client: str) -> Optional[Reservation]:
        """Count an attempt; return a reservation to pass to `succeeded`, or None if refused."""
        name = unicodedata.normalize("NFC", unicodedata.normalize("NFC", str(username or "").strip()).casefold())[:256]
        now = time.time()
        with self._lock:
            user_key = (name, client)
            attempts = [t for t in self._by_user.pop(user_key, []) if now - t < self._user_window]
            names = {n: t for n, t in self._by_client.pop(client, {}).items() if now - t < self._client_window}
            user_limited = len(attempts) >= self._user_limit
            client_limited = name not in names and len(names) >= self._client_usernames
            refused = user_limited or client_limited
            if not refused:
                attempts.append(now)
                names[name] = now
            if attempts:
                self._by_user[user_key] = attempts
            if names:
                self._by_client[client] = names
            self._evict(now)
            if client_limited and not user_limited:
                self._log_spraying(client, now)
            return None if refused else (name, client, now)

    def succeeded(self, reservation: Reservation) -> None:
        """Clear the successful username's attempts up to this one; newer attempts stay counted."""
        name, client, at = reservation
        with self._lock:
            newer = [t for t in self._by_user.pop((name, client), []) if t > at]
            if newer:
                self._by_user[(name, client)] = newer
            names = self._by_client.get(client)
            if names is not None and names.get(name, at) <= at:
                names.pop(name, None)
                if not names:
                    del self._by_client[client]

    def clear(self) -> None:
        """Forget every recorded attempt."""
        with self._lock:
            self._by_user.clear()
            self._by_client.clear()
            self._spray_logged.clear()

    def _log_spraying(self, client: str, now: float) -> None:
        """Log a client's first refusal per window; the lock is held by the caller."""
        if now - self._spray_logged.get(client, -self._client_window) < self._client_window:
            return
        if len(self._spray_logged) >= self._max_keys:
            self._spray_logged.clear()
        self._spray_logged[client] = now
        logger.info(
            "Auth limiter refused client %s: more than %d distinct usernames in %d seconds. "
            "Behind a reverse proxy every client shares its address; set KOSYNC_TRUSTED_PROXIES "
            "(or REMOTE_AUTH_TRUSTED_PROXIES for the dashboard) to the proxy's address.",
            client, self._client_usernames, int(self._client_window),
        )

    def _evict(self, now: float) -> None:
        """Drop expired keys and, past the cap, the least recently touched ones."""
        for table, expired in ((self._by_user, lambda v: now - v[-1] >= self._user_window),
                               (self._by_client, lambda v: now - max(v.values()) >= self._client_window)):
            while table:
                oldest = next(iter(table))
                if len(table) <= self._max_keys and not expired(table[oldest]):
                    break
                del table[oldest]
