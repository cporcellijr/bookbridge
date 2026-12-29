import calendar
import logging
import os
import re
import threading
from collections import Counter
from contextlib import contextmanager
from datetime import date
from typing import Optional
from urllib.parse import quote, unquote, urlparse

import requests
from bs4 import BeautifulSoup

from src.utils.logging_utils import get_persistent_condition_logger
from src.utils.string_utils import author_match_floor, calculate_similarity, clean_book_title, same_volume
from src.utils.user_config import resolve_setting, setting_enabled
from src.utils.tracker_match_misses import mark_lookup_failed

_AUDIO_FORMAT_MAP = (
    ("digital audiobook", "Digital Audiobook"),
    ("audio cd", "Audio CD"),
    ("mp3", "Audiobook"),
    ("cassette", "Audiobook"),
    ("audiobook", "Audiobook"),
    ("audio", "Audiobook"),
    ("narrated", "Audiobook"),
    ("narrator", "Audiobook"),
)

_PRINT_FORMAT_MAP = (
    ("mass market paperback", "Mass Market Paperback"),
    ("trade paperback", "Paperback"),
    ("paperback", "Paperback"),
    ("hardcover", "Hardcover"),
    ("hardback", "Hardcover"),
    ("kindle edition", "Kindle Edition"),
    ("kindle", "Kindle Edition"),
    ("ebook", "Ebook"),
    ("e-book", "Ebook"),
    ("digital", "Ebook"),
)


def normalize_cookie_value(value) -> str:
    """A pasted StoryGraph cookie value in the form StoryGraph's own Set-Cookie uses.

    StoryGraph sends its cookies URL-encoded (``+`` as ``%2B``, ``/`` as ``%2F``, ``=`` as
    ``%3D``) and reads them back as sent: a decoded session cookie is not a session.
    Copies arrive encoded, decoded or encoded twice, so decode fully and encode once.
    """
    value = (value or "").strip()
    for _ in range(3):
        decoded = unquote(value)
        if decoded == value:
            break
        value = decoded
    return quote(value, safe="*-._")  # the characters Rack leaves unescaped


def _parse_audio_seconds(text: str) -> Optional[int]:
    if not text:
        return None
    lower = text.lower()

    match = re.search(r"(\d+)\s*(?:hours?|hrs?|h)\s*(?:(\d+)\s*(?:minutes?|mins?|m))?", lower)
    if match:
        hours = int(match.group(1))
        minutes = int(match.group(2)) if match.group(2) else 0
        return hours * 3600 + minutes * 60

    match = re.search(r"(\d+)\s*(?:minutes?|mins?)\b", lower)
    if match:
        return int(match.group(1)) * 60

    return None


def _classify_format(text: str) -> tuple[str, bool]:
    if not text:
        return "Unknown", False
    lower = text.lower()

    for needle, label in _AUDIO_FORMAT_MAP:
        if needle in lower:
            return label, True
    for needle, label in _PRINT_FORMAT_MAP:
        if needle in lower:
            return label, False
    return "Unknown", False

logger = logging.getLogger(__name__)


# Editions pages searched for the one on your lists before automatch falls back to its own pick.
SHELVED_EDITION_MAX_PAGES = 5
# How StoryGraph shows a read without a date.
UNDATED_READ = "No date"
# Below this a page count is usually a placeholder or an audio CD's disc count (#645); progress
# posted in pages would round to 0 or 100%.
MIN_PAGE_COUNT = 50
# Names BookBridge honestly: a browser's name here gets every request challenged by Cloudflare (#720).
USER_AGENT = "ABS-KoSync-Bridge/StoryGraph"

_SHELF_LOCK = threading.RLock()


@contextmanager
def shelf_lock():
    """Keep link corrections and sync writes apart, so neither works from a link the other just changed."""
    # shortcut: one lock for all readers; split it per reader if corrections start to hold up a sync.
    with _SHELF_LOCK:
        yield


class StorygraphAuthError(Exception):
    """StoryGraph answered, but the saved cookies do not sign the reader in."""


class StorygraphClient:
    """StoryGraph client using unofficial web endpoints + session cookies."""

    def __init__(self, credentials: dict = None, *, enforce_global_gate: bool = True):
        # `credentials` (multi-user) overrides per-user StoryGraph cookies/token
        # and ENABLED; base URL stays global. None => global client.
        self._creds = credentials
        self._enforce_global_gate = enforce_global_gate
        # HTTP status of StoryGraph's latest answer when it refused to serve BookBridge, else None.
        self._blocked_status: Optional[int] = None
        self.base_url = os.environ.get("STORYGRAPH_BASE_URL", "https://app.thestorygraph.com").rstrip("/")
        self.timeout = 12
        self.user_id = "storygraph_user"
        # Circuit breaker: the session cookie fingerprint for which StoryGraph last
        # answered a write with a sign-in redirect (expired session). While it matches
        # the current cookie, progress writes short-circuit so an expired login does not
        # emit a "HTTP 302" warning for every book on every sync cycle. Saving a fresh
        # cookie changes the fingerprint and clears the breaker automatically.
        self._auth_expired_cookie: Optional[str] = None

    def _session_cookie(self) -> str:
        return normalize_cookie_value(resolve_setting(self._creds, "STORYGRAPH_SESSION_COOKIE"))

    def _remember_user_token(self) -> str:
        return normalize_cookie_value(resolve_setting(self._creds, "STORYGRAPH_REMEMBER_USER_TOKEN"))

    def is_configured(self) -> bool:
        # Hardcover and StoryGraph are independent now — each is gated solely by its
        # own enable toggle (global, or per-user via the user's integrations), not by
        # a global either-or provider selector.
        enabled_val = str(resolve_setting(
            self._creds, "STORYGRAPH_ENABLED", "", enforce_global_gate=self._enforce_global_gate,
        )).strip().lower()
        if enabled_val == "false":
            return False
        return bool(self._session_cookie() and self._remember_user_token())

    def adds_on_link(self) -> bool:
        """Whether a linked book goes on To Read before there is progress to post."""
        return setting_enabled(self._creds, "STORYGRAPH_ADD_ON_LINK", "true")

    def _cookie_header(self, fresh_cookies: Optional[dict] = None) -> str:
        fresh_cookies = fresh_cookies or {}
        return (
            f"remember_user_token={fresh_cookies.get('remember_user_token') or self._remember_user_token()}; "
            "cookies_popup_seen=yes; plus_popup_seen=yes; "
            f"_storygraph_session={fresh_cookies.get('_storygraph_session') or self._session_cookie()}"
        )

    @staticmethod
    def _rotated_cookies(resp) -> dict:
        """Session cookies StoryGraph re-issued with a page response.

        StoryGraph sends a new ``_storygraph_session`` with every page, and the page's
        CSRF token is only accepted together with that new session. A form post that
        sends the saved cookie instead is redirected to sign-in, which looks exactly
        like an expired login. Callers pass these to the post that uses the page's token.
        """
        jar = getattr(resp, "cookies", None) if resp is not None else None
        if jar is None or not hasattr(jar, "get"):
            return {}
        rotated = {}
        for name in ("_storygraph_session", "remember_user_token"):
            value = jar.get(name)
            if isinstance(value, str) and value:
                rotated[name] = value
        return rotated

    def _headers(self, *, accept: str = "text/html,application/xhtml+xml",
                 fresh_cookies: Optional[dict] = None) -> dict:
        return {
            "User-Agent": USER_AGENT,
            "Cookie": self._cookie_header(fresh_cookies),
            "Accept": accept,
            "Origin": self.base_url,
            "Referer": self.base_url,
            "DNT": "1",
        }

    @staticmethod
    def _extract_csrf(html: str) -> Optional[str]:
        if not html:
            return None
        patterns = [
            r'<meta\s+name=["\']csrf-token["\']\s+content=["\']([^"\']+)["\']',
            r'<meta\s+content=["\']([^"\']+)["\']\s+name=["\']csrf-token["\']',
            r'name=["\']authenticity_token["\']\s+value=["\']([^"\']+)["\']',
            r'value=["\']([^"\']+)["\']\s+name=["\']authenticity_token["\']',
        ]
        for pattern in patterns:
            match = re.search(pattern, html, flags=re.IGNORECASE)
            if match:
                return match.group(1)
        return None

    @staticmethod
    def _parse_status_id(status_text: str) -> Optional[int]:
        txt = (status_text or "").strip().lower()
        if "currently reading" in txt or "rereading" in txt:
            return 2
        if txt in {"to-read", "to read"}:
            return 1
        if "did not finish" in txt:
            return 5
        if "paused" in txt:
            return 4
        if txt == "read" or txt.endswith(" read"):
            return 3
        return None

    @staticmethod
    def _is_audio_edition(text: str) -> bool:
        return _classify_format(text)[1]

    @staticmethod
    def _is_sign_in_redirect(resp) -> bool:
        if resp is None or resp.status_code not in (301, 302, 303, 307, 308):
            return False
        location = (resp.headers.get("Location") or resp.headers.get("location") or "").lower()
        return "/users/sign_in" in location

    def _note_auth_expired(self, cookie_fingerprint: str, resp) -> None:
        """Trip the auth circuit breaker on a sign-in redirect, warning only once."""
        if not self._is_sign_in_redirect(resp):
            return
        if self._auth_expired_cookie == cookie_fingerprint:
            return
        self._auth_expired_cookie = cookie_fingerprint
        logger.warning(
            "StoryGraph session expired — re-authenticate in Settings to resume progress sync"
        )

    @staticmethod
    def _extract_book_num_of_pages(html: str) -> str:
        if not html:
            return "0"

        patterns = [
            r'name="read_status\[book_num_of_pages\]"\s+[^>]*value="([^"]+)"',
            r'value="([^"]+)"\s+[^>]*name="read_status\[book_num_of_pages\]"',
            r'class="read-status-book-num-of-pages"\s+[^>]*value="([^"]+)"',
            r"class='read-status-book-num-of-pages'\s+[^>]*value='([^']+)'",
        ]
        for pattern in patterns:
            match = re.search(pattern, html, flags=re.IGNORECASE)
            if match:
                return match.group(1)

        soup = BeautifulSoup(html, "html.parser")
        node = soup.select_one(".read-status-book-num-of-pages")
        if node and node.get("value"):
            return str(node.get("value"))
        return "0"

    @staticmethod
    def _parse_review_count(value: str) -> Optional[int]:
        if not value:
            return None
        match = re.search(r"([\d,.]+)\s+reviews?", value, flags=re.IGNORECASE)
        if not match:
            return None
        try:
            return int(match.group(1).replace(",", "").replace(".", ""))
        except Exception:
            return None

    @classmethod
    def _parse_community_reviews_rating(cls, html: str) -> dict:
        if not html:
            return {"rating": None, "review_count": None}

        soup = BeautifulSoup(html, "html.parser")
        lines = [line.strip() for line in soup.get_text("\n", strip=True).splitlines() if line.strip()]
        rating = None

        for idx, line in enumerate(lines):
            if line.lower() != "community reviews":
                continue
            for candidate in lines[idx + 1: idx + 6]:
                if re.fullmatch(r"[0-5](?:\.\d{1,2})?", candidate):
                    try:
                        rating = float(candidate)
                    except Exception:
                        rating = None
                    break
            if rating is not None:
                break

        if rating is None:
            text = "\n".join(lines)
            match = re.search(
                r"(?<!\d)([0-5](?:\.\d{1,2})?)\s+(?:AVERAGE|average)\b",
                text,
                flags=re.IGNORECASE,
            )
            if match:
                try:
                    rating = float(match.group(1))
                except Exception:
                    rating = None

        review_count = cls._parse_review_count("\n".join(lines))
        return {"rating": rating, "review_count": review_count}

    def _request(
        self,
        path: str,
        *,
        method: str = "GET",
        data: dict | None = None,
        headers: dict | None = None,
        allow_redirects: bool = True,
        fresh_cookies: dict | None = None,
    ):
        if not self.is_configured():
            return None

        url = path if path.startswith("http") else f"{self.base_url}{path}"
        req_headers = self._headers(fresh_cookies=fresh_cookies)
        if headers:
            req_headers.update(headers)

        self._blocked_status = None
        try:
            if method.upper() == "POST":
                resp = requests.post(
                    url,
                    data=data or {},
                    headers=req_headers,
                    timeout=self.timeout,
                    allow_redirects=allow_redirects,
                )
            else:
                resp = requests.get(
                    url,
                    headers=req_headers,
                    timeout=self.timeout,
                    allow_redirects=allow_redirects,
                )
        except Exception as exc:
            logger.warning("StoryGraph request failed for %s: %s", url, exc, exc_info=True)
            return None
        self._note_block(resp)
        return resp

    def _note_block(self, resp) -> None:
        """Remember whether StoryGraph refused this request, and log a block once until it lifts."""
        condition = get_persistent_condition_logger()
        if resp.status_code in (403, 429) or resp.headers.get("cf-mitigated") == "challenge":
            self._blocked_status = resp.status_code
            condition.warn(
                logger, "storygraph_blocked",
                "⚠️ StoryGraph is blocking BookBridge (HTTP %s): progress and linking wait until it stops",
                resp.status_code,
            )
        else:
            condition.resolve(logger, "storygraph_blocked", "✅ StoryGraph is accepting requests again")

    def block_message(self) -> Optional[str]:
        """What to tell the reader when StoryGraph refused the latest request; None when it did not."""
        status = self._blocked_status
        if not status:
            return None
        return f"StoryGraph is blocking BookBridge (HTTP {status}). New cookies won't help; try again later."

    def check_connection(self) -> bool:
        if not self.is_configured():
            raise Exception("StoryGraph is disabled or missing cookies")

        # The sign-in page sends a signed-in reader elsewhere. The search page is one that linking
        # loads: StoryGraph can serve the first and still block the second.
        for path, expected in (("/users/sign_in", (302, 303)), ("/browse?search_term=dune", (200,))):
            resp = self._request(path, headers={"Accept": "text/html"}, allow_redirects=False)
            if resp is None:
                raise Exception("StoryGraph request failed")
            blocked = self.block_message()
            if blocked:
                raise Exception(blocked)
            if self._is_sign_in_redirect(resp):
                raise StorygraphAuthError("StoryGraph authentication failed")
            if resp.status_code not in expected:
                if resp.status_code in (200, 401):
                    raise StorygraphAuthError("StoryGraph authentication failed")
                raise Exception(f"StoryGraph returned HTTP {resp.status_code}")

        logger.info("StoryGraph connection verified")
        return True

    def search_books(self, title: str, author: str = "") -> list[dict]:
        query = f"{title} {author}".strip()
        if not query:
            return []

        resp = self._request(f"/browse?search_term={requests.utils.quote(query)}")
        if not resp or resp.status_code != 200:
            mark_lookup_failed()
            return []

        soup = BeautifulSoup(resp.text, "html.parser")
        response_url = getattr(resp, "url", None)
        if ((isinstance(response_url, str) and urlparse(response_url).path.rstrip("/") == "/users/sign_in")
                or soup.select_one('form[action*="/users/sign_in"] input[type="password"]')):
            mark_lookup_failed()
            return []
        results = []
        seen_ids = set()

        for card in soup.select(".book-title-author-and-series"):
            title_link = card.select_one("a[href^='/books/']")
            if not title_link:
                continue
            href = title_link.get("href", "")
            match = re.search(r"/books/([^/?#]+)", href)
            if not match:
                continue
            book_id = match.group(1)
            if book_id in seen_ids:
                continue
            seen_ids.add(book_id)

            author_link = card.select_one("a[href^='/authors/']")
            entry = {
                "book_id": book_id,
                "title": title_link.get_text(" ", strip=True),
                "author": author_link.get_text(" ", strip=True) if author_link else "",
            }
            series_link = card.select_one("a[href^='/series/']")
            if series_link:
                series = series_link.get_text(" ", strip=True)
                if series:
                    entry["series"] = series
            results.append(entry)

        return results

    def book_url(self, book_id: str) -> str:
        return f"{self.base_url}/books/{book_id}"

    def get_book_editions(self, book_id: str, page: int = 1) -> list[dict]:
        """Return a single page of editions, or an empty list on failure (sync callers)."""
        result = self.get_book_editions_page(book_id, page)
        return result["editions"] if result is not None else []

    def get_book_editions_page(self, book_id: str, page: int = 1) -> Optional[dict]:
        """Return edition metadata and next-page availability; None on request failure."""
        if not book_id:
            return None

        path = f"/books/{book_id}/editions" + (f"?page={int(page)}" if page and int(page) > 1 else "")
        resp = self._request(path)
        if not resp or resp.status_code != 200:
            return None

        # requests follows redirects by default; the final sign-in page can be HTTP 200.
        response_url = getattr(resp, "url", None)
        if isinstance(response_url, str) and urlparse(response_url).path.rstrip("/") == "/users/sign_in":
            return None

        soup = BeautifulSoup(resp.text, "html.parser")
        panes = soup.select(".book-pane")
        if not panes and soup.select_one('form[action*="/users/sign_in"] input[type="password"]'):
            return None
        editions = []

        for pane in panes:
            ed_id = pane.get("data-book-id")
            if not ed_id:
                continue

            title = ""
            title_node = pane.select_one(".book-title-author-and-series a[href^='/books/']")
            if title_node:
                title = title_node.get_text(" ", strip=True)

            # StoryGraph renders the same labels in its desktop and mobile panes.
            metadata = {}
            for p in pane.select(".edition-info p"):
                label, separator, value = p.get_text(" ", strip=True).partition(":")
                value = value.strip()
                if separator and value and value.casefold() not in {"none", "not specified"}:
                    metadata.setdefault(label.strip(), value)
            format_raw = metadata.get("Format", "")
            language = metadata.get("Language", "")

            # Normalize via _classify_format; fall back to raw string if unrecognised
            if format_raw:
                format_val, is_audio = _classify_format(format_raw)
                if format_val == "Unknown":
                    format_val = format_raw
                    is_audio = "audio" in format_raw.lower()
            else:
                format_val, is_audio = "Unknown", False

            # Pages / duration from p.text-xs.font-light (descendant, not direct child)
            pages_val = 0
            audio_seconds = None
            detail_p = pane.select_one("p.text-xs.font-light")
            if detail_p:
                detail_text = detail_p.get_text(" ", strip=True)
                m = re.search(r"(\d+)\s*pages?", detail_text, re.IGNORECASE)
                if m:
                    pages_val = int(m.group(1))
                if is_audio:
                    audio_seconds = _parse_audio_seconds(detail_text)

            # An edition on your lists shows its status label; others show the "add" buttons.
            status_label = pane.select_one(".read-status-label")
            status_id = self._parse_status_id(status_label.get_text(" ", strip=True)) if status_label else None

            editions.append({
                "id": ed_id,
                "book_id": ed_id,
                "title": title,
                "format": format_val,
                "pages": pages_val,
                "audio_seconds": audio_seconds,
                "is_audio": is_audio,
                "language": language,
                "publisher": metadata.get("Publisher"),
                "publication_date": metadata.get("Edition Pub Date"),
                "isbn": metadata.get("ISBN/UID"),
                "status_id": status_id,
            })

        next_link = soup.select_one("a#next_link[href]")
        has_more = bool(next_link and re.search(
            r"[?&]page=" + str(int(page or 1) + 1) + r"(?:&|$)",
            next_link["href"],
        ))
        return {"editions": editions, "has_more": has_more}

    def find_shelved_edition(self, book_id: str, first_page: Optional[list] = None,
                             max_pages: int = SHELVED_EDITION_MAX_PAGES) -> Optional[dict]:
        """The edition of this book that is already on your StoryGraph lists, or None.

        Linking that edition keeps your reading history in one place: posting to any other edition
        adds the book to your lists a second time. `first_page` reuses an editions page already fetched.
        """
        seen = set()
        for page in range(1, max_pages + 1):
            editions = first_page if page == 1 and first_page is not None else self.get_book_editions(book_id, page)
            ids = {e.get("id") for e in editions or []}
            if not editions or ids <= seen:  # past the last page
                return None
            seen |= ids
            for edition in editions:
                if edition.get("status_id"):
                    return edition
        return None

    def get_reading_status(self, book_id: str) -> tuple[bool, Optional[int]]:
        """(read_ok, status_id) for one book: status_id is None when it isn't on your lists."""
        # A signed-out book page still loads but shows no status, which would read as "not on your lists".
        cookie_fingerprint = self._session_cookie()
        if cookie_fingerprint and self._auth_expired_cookie == cookie_fingerprint:
            return False, None
        user_book = self.get_user_book(book_id)
        if not user_book:
            return False, None
        return True, user_book.get("status_id")

    def add_to_read_if_untracked(self, book_id: str) -> bool:
        """Put a newly linked book on To Read, unless it is already on one of your lists.

        Linking used to set To Read unconditionally, which moved books you had read or were reading
        back to To Read. If the status can't be read, nothing is changed."""
        if not self.adds_on_link():
            return True
        ok, status_id = self.get_reading_status(book_id)
        if not ok:
            logger.warning("StoryGraph: could not read the status of %s; not setting To Read", book_id)
            return False
        if status_id:
            logger.info("StoryGraph: %s is already on your lists (status %s); status left as is", book_id, status_id)
            return True
        return self.update_status(book_id, 1)

    def switch_edition(self, from_book_id: str, to_book_id: str) -> bool:
        """
        Switches the currently tracked edition on StoryGraph, moving your reading status and history
        from one edition to the other.

        Only switches when there is something to move: the "from" edition is on your lists and the
        "to" edition isn't. Otherwise StoryGraph would copy the empty state of an edition you don't have
        over the one you do. Returns True when nothing needed switching.
        """
        if not from_book_id or not to_book_id or from_book_id == to_book_id:
            return True

        to_ok, to_status = self.get_reading_status(to_book_id)
        from_ok, from_status = self.get_reading_status(from_book_id) if to_ok and not to_status else (to_ok, None)
        if not (to_ok and from_ok):
            logger.warning("StoryGraph: could not read edition statuses; not switching %s -> %s",
                           from_book_id, to_book_id)
            return False
        if to_status:
            logger.info("StoryGraph: %s is already on your lists; not switching editions", to_book_id)
            return True
        if not from_status:
            logger.info("StoryGraph: %s isn't on your lists; no edition switch needed", from_book_id)
            return True

        # First get the editions page to extract a fresh CSRF token
        page = self._request(f"/books/{from_book_id}/editions")
        if not page or page.status_code != 200:
            return False

        csrf = self._extract_csrf(page.text)
        if not csrf:
            logger.warning("StoryGraph: could not extract CSRF token for edition switch")
            return False

        payload = {
            "authenticity_token": csrf,
            "from_book_id": from_book_id,
            "to_book_id": to_book_id
        }

        resp = self._request(
            "/switch-editions",
            method="POST",
            data=payload,
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "X-CSRF-Token": csrf,
                "X-Requested-With": "XMLHttpRequest",
                "Referer": f"{self.base_url}/books/{from_book_id}/editions",
            },
            allow_redirects=False,
            fresh_cookies=self._rotated_cookies(page),
        )

        return bool(resp and resp.status_code in (200, 204, 302, 303))

    def replace_book(self, from_book_id: str, to_book_id: str) -> bool:
        """Correct a link: move status, progress and read dates to the right book, then remove the wrong one.

        StoryGraph's own switch only works between editions of one book. For two different books it answers
        with success and moves nothing, so they are copied here. A right book with a status of its own keeps
        it and gains the reads it lacks. The wrong book goes only after the right one was read back with
        everything on it. After False nothing is lost, and a new try picks up where this one stopped.
        """
        if from_book_id.casefold() == to_book_id.casefold():
            return True
        from_ok, status = self.get_reading_status(from_book_id)
        if not from_ok or not status:
            return from_ok
        same_book = self._is_edition_of(from_book_id, to_book_id)
        if same_book is None:
            return False
        if same_book:
            return self.switch_edition(from_book_id, to_book_id)
        return self._move_book(from_book_id, to_book_id, status) and self.remove_book(from_book_id)

    def remove_book(self, book_id: str) -> bool:
        """Take a book off your lists, reads and tags included."""
        return (self._post_from_page(f"/books/{book_id}", f"/remove-book/{book_id}?remove_tags=true")
                and self.get_reading_status(book_id) == (True, None))

    def get_reads(self, book_id: str) -> Optional[list[dict]]:
        """Every read of a book as {"id", "dates"}, oldest first; None when they can't be read.

        "dates" is StoryGraph's own text: "1 February 2020 to 10 February 2020", "9 March 2021" or "No date".
        """
        page = self._request(f"/read_instances/new?book_id={book_id}", allow_redirects=False)
        if not page or page.status_code != 200 or self._is_sign_in_redirect(page):
            return None
        soup = BeautifulSoup(page.text, "html.parser")
        summary = soup.select_one("#reading-summary")
        if not summary or not soup.select_one("form#new_read_instance"):
            return None
        rows = [row.get_text(" ", strip=True) for row in summary.select(".font-semibold")]
        ids = [marker["id"].removeprefix("edit_") for marker in summary.select('div[id^="edit_"]')]
        remove_links = summary.select('a[href*="/remove-reread?"]')
        # A page that lists reads in a form not known here must not pass for "never read".
        if not len(rows) == len(ids) == len(remove_links) or not all(rows) or (
                not rows and summary.select("a, span, div")):
            logger.warning("StoryGraph: could not make out the reads of %s", book_id)
            return None
        return [{"id": read_id, "dates": dates} for read_id, dates in zip(ids, rows)][::-1]

    def _is_edition_of(self, book_id: str, other_id: str) -> Optional[bool]:
        """Whether two StoryGraph books are editions of the same book; None when that can't be read."""
        # An editions page lists the edition itself, then the book's most popular ones. So two editions of one
        # book share entries on their first page, however many editions there are.
        listings = []
        for edition_id in (book_id, other_id):
            page = self.get_book_editions_page(edition_id)
            listings.append({edition["id"] for edition in page["editions"]} if page else set())
            if edition_id not in listings[-1]:
                return None
        return not listings[0].isdisjoint(listings[1])

    @staticmethod
    def _missing_reads(reads: list[dict], present: list[dict]) -> list[str]:
        """The dates of the reads that `present` lacks. A read without a date only adds to their number."""
        dated, undated = [], []
        for read in reads:
            (undated if read["dates"] == UNDATED_READ else dated).append(read["dates"])
        missing = list((Counter(dated) - Counter(read["dates"] for read in present)).elements())
        return missing + undated[:max(0, len(reads) - len(present) - len(missing))]

    def _move_book(self, from_book_id: str, to_book_id: str, status_id: int) -> bool:
        """Put the status, progress and reads of one book on another too, and read them back to be sure."""
        source, reads = self.get_user_book(from_book_id), self.get_reads(from_book_id)
        target, own_reads = self.get_user_book(to_book_id), self.get_reads(to_book_id)
        if not source or reads is None or not target or own_reads is None:
            return False
        own_status = target["status_id"]
        # To Read until its reads are there, so an interrupted move is recognized and finished later.
        unstarted = own_status in (None, 1)
        if not own_status and not self.update_status(to_book_id, 1):
            return False

        missing = self._missing_reads(reads, own_reads)
        if unstarted and status_id == 3 and UNDATED_READ in missing:
            missing.remove(UNDATED_READ)  # marking the book as read adds this one
        for dates in missing:
            fields = self._read_date_fields(dates)
            if not fields or not self._post_from_page(
                f"/read_instances/new?book_id={to_book_id}", "/read_instances", {**fields, "book_id": to_book_id}
            ):
                return False

        final_status = status_id if unstarted else own_status
        # A right book marked as finished has no use for a position, one still being read keeps the further one.
        percent = source["last_reached_percent"] if status_id in (2, 4, 5) and final_status in (2, status_id) else 0
        report = percent and (unstarted or percent > target["last_reached_percent"])
        if report:
            # Reporting progress marks a book as currently reading, so any other status is set after it.
            self.update_status(to_book_id, 2)
            self.update_progress(to_book_id, percent / 100)
        if final_status != (2 if report else own_status or 1):
            self.update_status(to_book_id, final_status)

        moved_reads = self.get_reads(to_book_id)
        if moved_reads is None:
            return False
        if unstarted:
            known = [read["dates"] for read in reads + own_reads].count(UNDATED_READ)
            for read in [read for read in moved_reads if read["dates"] == UNDATED_READ][known:]:
                self._post_from_page(
                    f"/read_instances/new?book_id={to_book_id}",
                    f"/remove-reread?book_id={to_book_id}&read_instance_id={read['id']}", {"_method": "delete"})
            moved_reads = self.get_reads(to_book_id)
        moved = self.get_user_book(to_book_id)
        if moved_reads is None or not moved:
            return False
        # A page number stands for the percentage, so it comes back rounded to a page and to a whole percent.
        pages = moved["book_num_of_pages"]
        slack = 1 + (100 / pages if pages >= MIN_PAGE_COUNT else 0)
        return (not self._missing_reads(reads, moved_reads)
                and moved["status_id"] == final_status
                and moved["last_reached_percent"] >= percent - slack)

    @staticmethod
    def _read_date_fields(dates: str) -> Optional[dict]:
        """The "add a read" form fields for a read's dates as StoryGraph shows them."""
        start, _, end = ("" if dates == UNDATED_READ else dates).rpartition(" to ")
        fields = {}
        for prefix, text in (("start_", start), ("", end)):
            match = re.fullmatch(r"(?:(?:(\d{1,2}) )?([A-Z][a-z]+) )?(\d{4})", text)
            if text and (not match or (match[2] and match[2] not in calendar.month_name)):
                return None
            day, month, year = match.groups() if match else (None, None, None)
            fields[f"new_read_instance[{prefix}day]"] = day or ""
            fields[f"new_read_instance[{prefix}month]"] = str(list(calendar.month_name).index(month)) if month else ""
            fields[f"new_read_instance[{prefix}year]"] = year or ""
        return fields

    def _post_from_page(self, page_path: str, path: str, fields: Optional[dict] = None) -> bool:
        """Open a page for its form token, then post to `path` the way that page does."""
        page = self._request(page_path, allow_redirects=False)
        if not page or page.status_code != 200 or self._is_sign_in_redirect(page):
            return False
        csrf = self._extract_csrf(page.text)
        if not csrf:
            logger.warning("StoryGraph: could not extract CSRF token for %s", path.partition("?")[0])
            return False
        resp = self._request(
            path,
            method="POST",
            data={"authenticity_token": csrf, **(fields or {})},
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Accept": "text/javascript, text/html",
                "X-CSRF-Token": csrf,
                "X-Requested-With": "XMLHttpRequest",
                "Referer": f"{self.base_url}{page_path}",
            },
            allow_redirects=False,
            fresh_cookies=self._rotated_cookies(page),
        )
        return bool(resp and resp.status_code in (200, 204, 302, 303) and not self._is_sign_in_redirect(resp))

    def _extract_book_id_from_input(self, input_str: str) -> str:
        value = (input_str or "").strip()
        if not value:
            return ""

        try:
            parsed = urlparse(value)
            if parsed.scheme and parsed.netloc:
                match = re.search(r"/books/([^/?#]+)", parsed.path or "", flags=re.IGNORECASE)
                if match:
                    return match.group(1)
        except Exception:
            pass

        match = re.search(r"/books/([^/?#]+)", value, flags=re.IGNORECASE)
        if match:
            return match.group(1)

        match = re.search(r"(?:^|/)([^/?#\s]+)$", value)
        return match.group(1) if match else value

    def get_book_details(self, book_id: str) -> Optional[dict]:
        if not book_id:
            return None

        resp = self._request(f"/books/{book_id}", allow_redirects=False)
        if not resp or resp.status_code != 200 or self._is_sign_in_redirect(resp):
            return None

        soup = BeautifulSoup(resp.text, "html.parser")
        title = ""
        author = ""

        # The book page puts the title in an h3 inside the title/author/series block.
        for selector in (".book-title-author-and-series h3", "h1", "[data-testid='book-title']", ".book-title"):
            node = soup.select_one(selector)
            if node:
                title = node.get_text(" ", strip=True)
                if title:
                    break

        for selector in (".book-title-author-and-series a[href^='/authors/']", "a[href^='/authors/']",
                         ".book-author a", ".contributors a"):
            node = soup.select_one(selector)
            if node:
                author = node.get_text(" ", strip=True)
                if author:
                    break

        return {
            "book_id": book_id,
            "title": title,
            "author": author,
            "url": self.book_url(book_id),
        }

    def get_book_rating(self, book_id: str) -> dict:
        if not book_id:
            return {"rating": None, "review_count": None}

        resp = self._request(f"/books/{book_id}/community_reviews", allow_redirects=False)
        if not resp or resp.status_code != 200 or self._is_sign_in_redirect(resp):
            return {"rating": None, "review_count": None}

        return self._parse_community_reviews_rating(resp.text)

    def resolve_book_from_input(self, input_str: str) -> Optional[dict]:
        value = (input_str or "").strip()
        if not value:
            return None

        if "/books/" in value or value.startswith("http") or "thestorygraph.com" in value:
            book_id = self._extract_book_id_from_input(value)
            return self.get_book_details(book_id)

        if " " not in value:
            direct_details = self.get_book_details(self._extract_book_id_from_input(value))
            if direct_details and direct_details.get("title"):
                return direct_details

        results = self.search_books(value, "")
        return results[0] if results else None

    def resolve_book(self, title: str, author: str = "", isbn: str = "") -> Optional[dict]:
        candidates = []
        if isbn:
            candidates.extend(self.search_books(isbn, ""))
        # An ISBN hit is trusted; a title hit must also be the same volume.
        candidates.extend(item for item in self.search_books(title, author)
                          if same_volume(title, item.get("title", "")))

        if not candidates:
            return None

        clean_title = clean_book_title(title or "")
        best = None
        best_score = -1
        best_author_score = 0.0
        for item in candidates:
            score = calculate_similarity(clean_title, clean_book_title(item.get("title", "")))
            author_score = 0.0
            if author and item.get("author"):
                author_score = calculate_similarity(author.lower(), item.get("author", "").lower())
                score = (score + author_score) / 2
            if score > best_score:
                best_score = score
                best = item
                best_author_score = author_score

        if not best:
            return None

        # Author gate: when an author was supplied and the chosen candidate carries an
        # author that clearly disagrees, refuse the match rather than returning a
        # same-title/different-author book. StoryGraph search results almost always
        # include an author, so a missing one is treated as inconclusive (allowed).
        if author and best.get("author") and best_author_score < author_match_floor():
            logger.info(
                "Rejected StoryGraph match '%s' for '%s' by '%s': author mismatch (%.2f)",
                best.get("title"), title, author, best_author_score,
            )
            return None

        resolved = dict(best)
        resolved["url"] = self.book_url(best["book_id"])
        return resolved

    def get_user_book(self, book_id: str) -> Optional[dict]:
        if not book_id:
            return None

        resp = self._request(f"/books/{book_id}", allow_redirects=False)
        if not resp or resp.status_code != 200 or self._is_sign_in_redirect(resp):
            return None

        soup = BeautifulSoup(resp.text, "html.parser")

        status_text = ""
        status_label = soup.select_one(".read-status-label")
        if status_label:
            status_text = status_label.get_text(" ", strip=True)

        progress_type = "percentage"
        progress_type_el = soup.select_one(".read-status-progress-type option[selected='selected']")
        if progress_type_el and progress_type_el.get("value"):
            progress_type = progress_type_el["value"]

        def int_value(selector: str) -> int:
            node = soup.select_one(selector)
            if not node:
                return 0
            val = node.get("value") or "0"
            try:
                return int(float(val))
            except Exception:
                return 0

        progress_pages = int_value(".read-status-last-reached-pages")
        total_pages = int_value(".read-status-book-num-of-pages")
        percentage = int_value(".read-status-last-reached-percent")

        if percentage == 0:
            bar = re.search(r"width:\s*(\d+)%", resp.text)
            if bar:
                percentage = int(bar.group(1))

        return {
            "id": book_id,
            "book_id": book_id,
            "status_id": self._parse_status_id(status_text),
            "last_reached_percent": percentage,
            "progress_type": progress_type,
            "book_num_of_pages": total_pages,
            "user_book_reads": [
                {
                    "id": f"{book_id}_read",
                    "edition_id": book_id,
                    "progress_pages": progress_pages,
                    "started_at": date.today().isoformat(),
                }
            ],
        }

    def update_status(self, book_id: str, status_id: int) -> bool:
        status_map = {
            1: "to-read",
            2: "currently-reading",
            3: "read",
            4: "paused",
            5: "did-not-finish",
        }
        status = status_map.get(int(status_id or 0))
        if not book_id or not status:
            return False

        page = self._request(f"/books/{book_id}", allow_redirects=False)
        if not page or page.status_code != 200 or self._is_sign_in_redirect(page):
            return False

        csrf = self._extract_csrf(page.text)
        if not csrf:
            logger.warning("StoryGraph: could not extract CSRF token for status update")
            return False

        headers = {
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "text/javascript, application/javascript, application/ecmascript, application/x-ecmascript, */*; q=0.01",
            "X-CSRF-Token": csrf,
            "X-Requested-With": "XMLHttpRequest",
            "Referer": f"{self.base_url}/books/{book_id}",
        }
        payload = {"authenticity_token": csrf}
        fresh_cookies = self._rotated_cookies(page)

        def post_status(status_name: str):
            return self._request(
                f"/update-status.js?book_id={book_id}&status={status_name}",
                method="POST",
                data=payload,
                headers=headers,
                allow_redirects=False,
                fresh_cookies=fresh_cookies,
            )

        resp = post_status(status)
        if status == "currently-reading" and (
            (resp and resp.status_code == 422) or self._is_sign_in_redirect(resp)
        ):
            resp = post_status("rereading")

        if not resp or self._is_sign_in_redirect(resp):
            return False
        return resp.status_code in (200, 204, 302, 303)

    def update_progress(self, book_id: str, percentage: float, started_at: Optional[str] = None) -> bool:
        del started_at
        if not book_id:
            return False

        # Skip the write entirely while the session is known-expired; a stale login
        # otherwise produces a "HTTP 302" warning for every book on every cycle.
        cookie_fingerprint = self._session_cookie()
        if cookie_fingerprint and self._auth_expired_cookie == cookie_fingerprint:
            return False

        page = self._request(f"/books/{book_id}", allow_redirects=False)
        if not page or page.status_code != 200 or self._is_sign_in_redirect(page):
            self._note_auth_expired(cookie_fingerprint, page)
            return False

        csrf = self._extract_csrf(page.text)
        if not csrf:
            logger.warning("StoryGraph: could not extract CSRF token")
            return False

        clamped_percent = max(0, min(100, int(round((percentage or 0) * 100 if percentage <= 1 else percentage))))
        book_num_of_pages = self._extract_book_num_of_pages(page.text)
        progress_type = "percentage"
        progress_number = clamped_percent
        try:
            total_pages = int(book_num_of_pages)
        except (TypeError, ValueError):
            total_pages = 0
        if total_pages >= MIN_PAGE_COUNT:
            # The source position has no print-page map; this page is estimated.
            fraction = percentage if percentage <= 1 else percentage / 100
            progress_type = "pages"
            progress_number = max(0, min(total_pages, round(fraction * total_pages)))

        payload = {
            "read_status[progress_number]": str(progress_number),
            "read_status[progress_type]": progress_type,
            "read_status[book_num_of_pages]": str(book_num_of_pages),
            "book_id": book_id,
            "on_book_page": "true",
            "authenticity_token": csrf,
        }

        resp = self._request(
            "/update-progress",
            method="POST",
            data=payload,
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Accept": "text/javascript, application/javascript, application/ecmascript, application/x-ecmascript, */*; q=0.01",
                "X-CSRF-Token": csrf,
                "X-Requested-With": "XMLHttpRequest",
                "Referer": f"{self.base_url}/books/{book_id}",
            },
            allow_redirects=False,
            fresh_cookies=self._rotated_cookies(page),
        )

        ok = bool(resp and resp.status_code in (200, 204, 302, 303) and not self._is_sign_in_redirect(resp))
        if ok:
            self._auth_expired_cookie = None
        elif resp is not None:
            if self._is_sign_in_redirect(resp):
                self._note_auth_expired(cookie_fingerprint, resp)
            else:
                logger.warning("StoryGraph progress update failed: HTTP %s", resp.status_code)
        return ok
