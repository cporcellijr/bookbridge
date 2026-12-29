"""
Hardcover.app GraphQL API Client

Handles book tracking, progress updates, and reading dates for Hardcover.app integration.

Key features:
- Auto-sets started_at when creating a new read
- Auto-sets finished_at when marking as finished (>99% progress)
- Supports ISBN and title/author search for book matching


"""

import os
import json
import logging
import hashlib
import math
import re
import threading
import time
from typing import Any, Optional, Dict, List
from datetime import date
from collections import Counter
from contextlib import contextmanager

import requests

from src.utils.logging_utils import get_persistent_condition_logger
from src.utils.string_utils import author_match_floor, calculate_similarity, clean_book_title, same_volume
from src.utils.user_config import resolve_setting, setting_enabled

from src.utils.tracker_match_misses import mark_lookup_failed

logger = logging.getLogger(__name__)


# Pause before each request of a link correction: a quick burst gets a 429, and refused writes aren't repeated.
SHELF_PAUSE_SECONDS = 1.0

_SHELF_LOCK = threading.RLock()


@contextmanager
def shelf_lock():
    """Keep link corrections and sync writes apart, so neither works from a link the other just changed."""
    # shortcut: one lock for all readers; split it per reader if corrections start to hold up a sync.
    with _SHELF_LOCK:
        yield


def _read_dates(read: Dict) -> tuple:
    return read.get("started_at"), read.get("finished_at")


class HardcoverRateLimitError(Exception):
    """Raised when Hardcover throttles a read query after bounded retries."""


class HardcoverClient:
    _LONG_RETRY_THRESHOLD_SECONDS = 10.0
    _cooldowns: dict[str, float] = {}
    _cooldowns_lock = threading.Lock()

    def __init__(self, credentials: dict = None):
        self._creds = credentials  # multi-user: per-user HARDCOVER_TOKEN
        self.api_url = "https://api.hardcover.app/v1/graphql"
        self.token = resolve_setting(credentials, "HARDCOVER_TOKEN")
        self.user_id = None

        if self.token:
            self.token = self.token.strip()
            if self.token.lower().startswith("bearer "):
                self.token = self.token[7:].strip()

        if not self.token:
            logger.info("HARDCOVER_TOKEN not set")
            return

        self.headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.token}",
            "User-Agent": "ABS-KoSync-Enhanced/5.9",
        }

    @staticmethod
    def _extract_me_payload(data) -> Optional[dict]:
        me = (data or {}).get("me")
        if isinstance(me, list):
            me = me[0] if me and isinstance(me[0], dict) else None
        elif not isinstance(me, dict):
            me = None
        return me

    # Persistent-condition keys, one per failure shape. Hardcover produced three
    # distinct shapes in a single day during its API beta (401 invalid_token after
    # a key reset, 500 from their own backend, and a Hasura session-variable
    # error), so keeping them separate means a new shape still surfaces loudly
    # instead of hiding behind an already-counted one.
    _CONDITION_KEYS = (
        "hardcover_api:auth",
        "hardcover_api:server",
        "hardcover_api:http",
        "hardcover_api:graphql",
    )
    _MAX_LOGGED_BODY = 300

    def _token_hint(self) -> str:
        """Actionable next step, tailored to which kind of credential is configured.

        Hardcover replaced long-lived JWTs with `hc_pat_` personal access tokens
        and reset the old ones without notice during the API beta, so the useful
        advice differs by token kind.
        """
        token = self.token or ""
        if token.startswith("hc_pat_"):
            return (
                "Hardcover rejected this personal access token — confirm it has not "
                "expired and regenerate it in Hardcover account settings if needed."
            )
        if token.count(".") == 2:
            return (
                "The configured Hardcover token is a legacy JWT. Hardcover resets "
                "these without notice during its API beta — generate a new hc_pat_ "
                "key in Hardcover account settings and save it under "
                "Account -> Integrations."
            )
        return "Check the Hardcover token under Account -> Integrations."

    @classmethod
    def _short_body(cls, response) -> str:
        """Response text trimmed for logs.

        Hardcover answers a failed request with a full HTML error page; dumping it
        buried the useful line. The `❌ HTTP {status}: ` prefix is unchanged so the
        greppable contract holds.
        """
        text = (getattr(response, "text", "") or "").strip()
        if "<html" in text[:200].lower():
            title = ""
            lowered = text.lower()
            start = lowered.find("<title>")
            if start != -1:
                end = lowered.find("</title>", start)
                if end != -1:
                    title = text[start + 7:end].strip()
            text = title or "HTML error page"
        text = " ".join(text.split())
        if len(text) > cls._MAX_LOGGED_BODY:
            text = text[:cls._MAX_LOGGED_BODY] + "…"
        return text

    def _note_api_failure(self, key: str, message: str, *, response=None) -> None:
        """Report a Hardcover API failure once, then quietly until it recovers."""
        suffix = ""
        if response is not None:
            request_id = ""
            try:
                request_id = response.headers.get("X-Request-Id", "") or ""
            except Exception:
                request_id = ""
            status = getattr(response, "status_code", None)
            if status is not None and 500 <= int(status) < 600:
                suffix = (
                    " — this is an error inside Hardcover, not a configuration "
                    "problem; retry later"
                )
                if request_id:
                    suffix += f" (Hardcover request id {request_id})"
            elif status in (401, 403):
                suffix = f" — {self._token_hint()}"
        get_persistent_condition_logger().warn(
            logger, key, f"{message}{suffix}", level=logging.ERROR,
        )

    def _note_api_success(self) -> None:
        """Announce recovery for any failure shape that had been firing."""
        condition_logger = get_persistent_condition_logger()
        for key in self._CONDITION_KEYS:
            condition_logger.resolve(
                logger, key, "✅ Hardcover API reachable again",
            )

    @staticmethod
    def _is_read_only_graphql(query: str) -> bool:
        normalized = (query or "").strip()
        if not normalized:
            return False
        return not normalized.lower().startswith("mutation")

    @staticmethod
    def _get_retry_delay(response, attempt: int) -> float:
        retry_after = response.headers.get("Retry-After") if response is not None else None
        if retry_after:
            try:
                delay = float(retry_after)
                if math.isfinite(delay) and delay > 0:
                    return delay
            except (TypeError, ValueError):
                pass
        return float(2 ** (attempt - 1))

    def _cooldown_key(self) -> str:
        """Share cooldowns across client instances without retaining credentials."""
        return hashlib.sha256((self.token or "").encode("utf-8")).hexdigest()

    def _cooldown_remaining(self) -> float:
        key = self._cooldown_key()
        with self._cooldowns_lock:
            remaining = self._cooldowns.get(key, 0.0) - time.monotonic()
            if remaining <= 0:
                self._cooldowns.pop(key, None)
                return 0.0
            return remaining

    def _start_cooldown(self, seconds: float) -> None:
        if not math.isfinite(seconds) or seconds <= 0:
            return
        key = self._cooldown_key()
        with self._cooldowns_lock:
            deadline = time.monotonic() + seconds
            if not math.isfinite(deadline):
                return
            self._cooldowns[key] = max(self._cooldowns.get(key, 0.0), deadline)

    def is_configured(self):
        # Hardcover and StoryGraph are independent now — each is gated solely by its
        # own enable toggle (global, or per-user via the user's integrations), not by
        # a global either-or provider selector.
        enabled_val = str(resolve_setting(self._creds, "HARDCOVER_ENABLED", "")).strip().lower()
        if enabled_val == "false":
            return False
        return bool(self.token)

    def adds_on_link(self) -> bool:
        """Whether a linked book goes on Want to Read before there is progress to post."""
        return setting_enabled(self._creds, "HARDCOVER_ADD_ON_LINK", "true")

    def check_connection(self):
        """Test connection to Hardcover API by trying to get user ID."""
        if not self.is_configured():
            raise Exception("Hardcover not configured - HARDCOVER_TOKEN not set")

        user_id = self.get_user_id()
        if not user_id:
            raise Exception("Failed to fetch user ID from Hardcover API")

        logger.info(f"✅ Hardcover client connection verified, user id: {user_id}")
        return True

    def query(self, query: str, variables: Dict = None) -> Optional[Dict]:
        if not self.token:
            return None

        is_read_only = self._is_read_only_graphql(query)
        max_attempts = 3 if is_read_only else 1

        try:
            for attempt in range(1, max_attempts + 1):
                cooldown = self._cooldown_remaining()
                if cooldown:
                    if is_read_only:
                        raise HardcoverRateLimitError(
                            f"Hardcover request skipped during rate-limit cooldown ({cooldown:.0f}s remaining)"
                        )
                    return None
                response = requests.post(
                    self.api_url,
                    json={"query": query, "variables": variables or {}},
                    headers=self.headers,
                    timeout=10,
                )

                if response.status_code == 200:
                    data = response.json()
                    if data.get("data"):
                        self._note_api_success()
                        return data["data"]
                    if data.get("errors"):
                        self._note_api_failure(
                            "hardcover_api:graphql",
                            f"❌ GraphQL errors: {data['errors']}",
                            response=response,
                        )
                    return None

                if response.status_code == 429:
                    delay = self._get_retry_delay(response, attempt)
                    if delay > self._LONG_RETRY_THRESHOLD_SECONDS:
                        self._start_cooldown(delay)
                        logger.warning("⚠️ Hardcover rate limited; pausing requests for %.1fs.", delay)
                        if is_read_only:
                            raise HardcoverRateLimitError(
                                f"Hardcover read query throttled; requests paused for {delay:.0f}s"
                            )
                    if is_read_only:
                        if attempt < max_attempts:
                            logger.warning(
                                "⚠️ Hardcover rate limited read query. Retrying in %.1fs (attempt %d/%d).",
                                delay,
                                attempt,
                                max_attempts,
                            )
                            time.sleep(delay)
                            continue
                        raise HardcoverRateLimitError(
                            f"Hardcover read query throttled after {max_attempts} attempts"
                        )

                # Hardcover's beta API returns transient 5xx in long clusters (measured
                # 4/20 success with a 12-request failure streak on 2026-08-20), and
                # their docs mark 503 as safe to retry. Reads are retried; a mutation
                # is never retried on 5xx because the write may already have applied.
                if (
                    500 <= response.status_code < 600
                    and is_read_only
                    and attempt < max_attempts
                ):
                    delay = self._get_retry_delay(response, attempt)
                    if delay > self._LONG_RETRY_THRESHOLD_SECONDS:
                        self._start_cooldown(delay)
                        logger.warning("Hardcover server unavailable; pausing requests for %.1fs.", delay)
                        return None
                    logger.debug(
                        "Hardcover returned %s on a read query. Retrying in %.1fs (attempt %d/%d).",
                        response.status_code,
                        delay,
                        attempt,
                        max_attempts,
                    )
                    time.sleep(delay)
                    continue

                if 500 <= response.status_code < 600:
                    delay = self._get_retry_delay(response, attempt)
                    if delay > self._LONG_RETRY_THRESHOLD_SECONDS:
                        self._start_cooldown(delay)

                status = response.status_code
                if status in (401, 403):
                    key = "hardcover_api:auth"
                elif 500 <= status < 600:
                    key = "hardcover_api:server"
                else:
                    key = "hardcover_api:http"
                self._note_api_failure(
                    key,
                    f"❌ HTTP {status}: {self._short_body(response)}",
                    response=response,
                )
                return None
        except HardcoverRateLimitError:
            raise
        except Exception as e:
            logger.error(f"❌ Hardcover query failed: {e}", exc_info=True)

        return None

    def get_user_id(self) -> Optional[int]:
        if self.user_id:
            return self.user_id

        result = self.query("{ me { id } }")
        me = self._extract_me_payload(result)
        if me:
            self.user_id = me.get("id")
        return self.user_id

    def get_user_book(self, book_id: Any) -> Optional[Dict]:
        """Fetch the user's UserBook for a book_id: {} when confirmed absent, None when the lookup failed."""
        # Avoid querying when book_id is missing.
        if not book_id:
            return None

        # Ensure we query for the current user as well as the book
        user_id = self.get_user_id()
        if not user_id:
            return None

        query = """
        query GetUserBook($book_id: Int!, $user_id: Int!) {
            user_books(where: {book_id: {_eq: $book_id}, user_id: {_eq: $user_id}}) {
                id
                status_id
                edition_id
                edition { pages audio_seconds reading_format_id }
                user_book_reads(order_by: {id: desc}, limit: 1) {
                    id started_at finished_at edition_id
                    edition { pages audio_seconds reading_format_id }
                }
            }
        }
        """
        try:
            response = self.query(
                query, {"book_id": int(book_id), "user_id": int(user_id)}
            )

            if response and isinstance(response.get("user_books"), list):
                books = response["user_books"]
                if not books:
                    return {}
                return books[0] if books[0] and books[0].get("id") else None

        except Exception as e:
            logger.error(f"❌ Error fetching user book: {e}", exc_info=True)

        return None

    def get_or_add_user_book(self, book_id, edition_id=None, status_id: int = 1) -> Optional[Dict]:
        """Only a confirmed empty shelf lookup may add the book, as Want to Read unless told otherwise."""
        user_book = self.get_user_book(book_id)
        if user_book == {}:
            user_book = self.update_status(book_id, status_id, edition_id)
            if not user_book or not user_book.get("id"):
                return None
        return user_book

    def replace_user_book(self, from_book_id: Any, to_book_id: Any, to_edition_id: Any = None) -> bool:
        """Correct a link: move the shelf entry and its reads to the right book, then delete the wrong entry.

        A right book with a status of its own keeps it and gains what it lacks: reads, rating, notes, review.
        The wrong entry goes only after the right one was read back with everything on it. After False nothing
        is lost, and a new try picks up where this one stopped.
        """
        from_id, to_id = int(from_book_id), int(to_book_id)
        if from_id == to_id:
            return True
        shelf = self._get_shelf_entries(from_id, to_id)
        if shelf is None:
            return False
        wrong = shelf.get(from_id)
        if not wrong:
            return True
        if not self._move_user_book(wrong, shelf.get(to_id), to_id, to_edition_id):
            return False
        deleted = self._shelf_query(
            "mutation DeleteUserBook($id: Int!) { delete_user_book(id: $id) { id } }", {"id": wrong["id"]}
        )
        return bool(((deleted or {}).get("delete_user_book") or {}).get("id"))

    def _shelf_query(self, query: str, variables: Optional[Dict] = None) -> Optional[Dict]:
        time.sleep(SHELF_PAUSE_SECONDS)
        return self.query(query, variables)

    def _get_shelf_entries(self, *book_ids: int) -> Optional[Dict[int, Dict]]:
        """This reader's shelf entries for these books, by book id; None when they couldn't be read."""
        user_id = self.get_user_id()
        if not user_id:
            return None
        result = self._shelf_query(
            """
            query GetShelfEntries($book_ids: [Int!]!, $user_id: Int!) {
                user_books(where: {book_id: {_in: $book_ids}, user_id: {_eq: $user_id}}) {
                    id book_id status_id privacy_setting_id date_added rating private_notes
                    has_review review_slate review_has_spoilers reviewed_at
                    user_book_reads(order_by: {id: asc}) { id started_at finished_at }
                }
            }
            """,
            {"book_ids": list(book_ids), "user_id": int(user_id)},
        )
        if not result or not isinstance(result.get("user_books"), list):
            return None
        return {row["book_id"]: row for row in result["user_books"]}

    def _move_user_book(self, wrong: Dict, right: Optional[Dict], book_id: int, edition_id: Any) -> bool:
        """Put everything on the wrong entry on the right book's entry too, and read it back to be sure."""
        if not right:
            # Want to Read until its reads are there, so an interrupted move is recognized and finished later.
            entry = {"book_id": book_id, "status_id": 1, "edition_id": int(edition_id) if edition_id else None,
                     "privacy_setting_id": wrong.get("privacy_setting_id"), "date_added": wrong.get("date_added")}
            result = self._shelf_query(
                """
                mutation AddUserBook($object: UserBookCreateInput!) {
                    insert_user_book(object: $object) {
                        error user_book { id status_id user_book_reads { id started_at finished_at } }
                    }
                }
                """,
                {"object": {key: value for key, value in entry.items() if value is not None}},
            )
            created = (result or {}).get("insert_user_book") or {}
            right = created.get("user_book")
            if created.get("error") or not right:
                logger.error("❌ Hardcover could not add the right book to the shelf: %s", created.get("error"))
                return False

        own_reads = right.get("user_book_reads") or []
        own_ids = {read["id"] for read in own_reads}
        known = [*(wrong.get("user_book_reads") or []), *own_reads]
        status_set, drop = False, []
        for _ in range(2):  # the second round puts right what a new status did to the reads
            reads, fields = self._missing_from_entry(wrong, right)
            if not (reads or fields or drop):
                return True
            status_set = status_set or "status_id" in fields
            self._change_shelf(drop + reads, right["id"], fields)
            right = (self._get_shelf_entries(book_id) or {}).get(book_id)
            if not right:
                return False
            if status_set:
                # Hardcover starts a read, or finishes an open one, on the day the status is set.
                extra = Counter(map(_read_dates, right["user_book_reads"])) - Counter(map(_read_dates, known))
                drop, keep = [], []
                for read in reversed(right["user_book_reads"]):
                    if read["id"] not in own_ids and extra[_read_dates(read)] > 0:
                        extra[_read_dates(read)] -= 1
                        drop.append(f"delete_user_book_read(id: {int(read['id'])}) {{ error }}")
                    else:
                        keep.insert(0, read)
                right["user_book_reads"] = keep
        if drop:
            logger.warning("⚠️ Hardcover: book %s keeps %d extra read(s) dated today", book_id, len(drop))
        return not any(self._missing_from_entry(wrong, right))

    @staticmethod
    def _missing_from_entry(wrong: Dict, right: Dict) -> tuple[list[str], Dict]:
        """What the right shelf entry still lacks: (mutations for its reads, fields to set)."""
        own_reads = right.get("user_book_reads") or []
        own_open = next((read for read in own_reads if not read.get("finished_at")), None)
        missing = Counter(map(_read_dates, wrong.get("user_book_reads") or [])) - Counter(map(_read_dates, own_reads))
        reads = []
        for started, finished in missing.elements():
            dates = f"{{started_at: {json.dumps(started)}, finished_at: {json.dumps(finished)}}}"
            if finished or not own_open:
                reads.append(f"insert_user_book_read(user_book_id: {int(right['id'])}, user_book_read: {dates}) {{ error }}")
            elif started and started < (own_open.get("started_at") or "9999"):
                # An unfinished read on both books is one read; it began on the earlier day.
                reads.append(f"update_user_book_read(id: {int(own_open['id'])}, object: {dates}) {{ error }}")

        fields = {key: wrong[key] for key in ("rating", "private_notes") if wrong.get(key) and not right.get(key)}
        if wrong.get("has_review") and not right.get("has_review"):
            fields.update({key: wrong[key] for key in ("review_slate", "review_has_spoilers", "reviewed_at")
                           if wrong.get(key) is not None})
        if right.get("status_id") == 1 and (wrong.get("status_id") or 1) != 1:
            fields["status_id"] = wrong["status_id"]
        return reads, fields

    def _change_shelf(self, changes: list[str], user_book_id: Any, fields: Dict) -> None:
        """Send read mutations, then the fields of a shelf entry, in one request; the caller checks the outcome."""
        if fields:
            changes = [*changes, f"update_user_book(id: {int(user_book_id)}, object: $fields) {{ error }}"]
        if not changes:
            return True
        self._shelf_query(
            f"mutation ChangeShelf{'($fields: UserBookUpdateInput!)' if fields else ''} {{ "
            + " ".join(f"c{i}: {change}" for i, change in enumerate(changes)) + " }",
            {"fields": fields} if fields else None,
        )

    def _extract_authors_from_cached(self, cached_contributors) -> list[str]:
        """
        Parses the JSON list of contributors from Hardcover API.
        Handles both formats: {'author': {'name': '...'}} or {'name': '...'}
        """
        if not cached_contributors or not isinstance(cached_contributors, list):
            return []

        authors = []
        for item in cached_contributors:
            if not isinstance(item, dict):
                continue
            
            # Case 1: {'author': {'name': 'Author Name'}}
            if "author" in item and isinstance(item["author"], dict):
                name = item["author"].get("name")
                if name:
                    authors.append(name)
            # Case 2: {'name': 'Author Name'}
            elif "name" in item:
                authors.append(item["name"])
        
        return authors

    def search_by_isbn(self, isbn: str) -> Optional[Dict]:
        """Search by ISBN-13 or ISBN-10."""
        isbn_key = "isbn_13" if len(str(isbn)) == 13 else "isbn_10"

        query = f"""
        query ($isbn: String!) {{
            editions(where: {{ {isbn_key}: {{ _eq: $isbn }} }}) {{
                id
                pages
                book {{
                    id
                    title
                    slug
                }}
            }}
        }}
        """

        result = self.query(query, {"isbn": str(isbn)})
        if result is None or "editions" not in result:
            mark_lookup_failed()
        if result and result.get("editions") and len(result["editions"]) > 0:
            edition = result["editions"][0]
            return {
                "book_id": edition["book"]["id"],
                "slug": edition["book"].get("slug"),
                "edition_id": edition["id"],
                "pages": edition["pages"],
                "title": edition["book"]["title"],
            }
        return None

    def _search_candidate_books(self, title: str, author: str = None) -> List[Dict]:
        """Fetch up to 10 candidate books (id, title, slug, cached_contributors) for a query."""
        clean_input_title = clean_book_title(title)
        search_query = f"{clean_input_title} {author or ''}".strip()

        query = """
        query ($query: String!) {
            search(
                query: $query,
                per_page: 10,
                page: 1,
                query_type: "Book"
            ) {
                ids
            }
        }
        """

        result = self.query(query, {"query": search_query})
        if result is None or not isinstance(result.get("search"), dict):
            mark_lookup_failed()
        if not result or not result.get("search") or not result["search"].get("ids"):
            return []

        book_ids = result["search"]["ids"]
        if not book_ids:
            return []

        # Fetch details for up to 10 books to compare. Try the enriched query
        # (year + series, for better LLM judging) and fall back to the basic
        # field set if the live schema rejects it.
        book_query_enriched = """
        query ($ids: [Int!]) {
            books(where: { id: { _in: $ids }}) {
                id
                title
                slug
                cached_contributors
                release_year
                book_series {
                    position
                    series { name }
                }
            }
        }
        """
        book_query_basic = """
        query ($ids: [Int!]) {
            books(where: { id: { _in: $ids }}) {
                id
                title
                slug
                cached_contributors
            }
        }
        """

        book_result = self.query(book_query_enriched, {"ids": book_ids})
        if not book_result or not book_result.get("books"):
            book_result = self.query(book_query_basic, {"ids": book_ids})
        if not book_result or not book_result.get("books"):
            mark_lookup_failed()
            return []

        return book_result["books"]

    def search_books(self, text: str) -> List[Dict]:
        """Books matching text a reader typed, best match first, in one request.

        The text goes out as typed: the auto-match clean-up cuts "American Gods: My Ainsel #1"
        down to "American Gods".
        """
        query = """
        query ($query: String!) {
            search(query: $query, per_page: 20, page: 1, query_type: "Book") {
                results
            }
        }
        """
        result = self.query(query, {"query": text})
        found = ((result or {}).get("search") or {}).get("results") or {}
        books = []
        for hit in found.get("hits") or []:
            doc = hit.get("document") or {}
            if not doc.get("id"):
                continue
            books.append({
                "book_id": int(doc["id"]),
                "title": doc.get("title"),
                "author": (doc.get("author_names") or [""])[0],
                "slug": doc.get("slug"),
                "year": doc.get("release_year"),
                "series": (doc.get("series_names") or [""])[0],
            })
        return books

    def list_candidates_by_title_author(self, title: str, author: str = None) -> List[Dict]:
        """Return search candidates normalized to {book_id, title, author, slug} for LLM judging."""
        candidates = self._search_candidate_books(title, author)
        normalized = []
        for book in candidates:
            authors = self._extract_authors_from_cached(book.get("cached_contributors"))
            entry = {
                "book_id": book.get("id"),
                "title": book.get("title"),
                "author": authors[0] if authors else "",
                "slug": book.get("slug"),
            }
            if book.get("release_year"):
                entry["year"] = book["release_year"]
            series_label = self._format_series(book.get("book_series"))
            if series_label:
                entry["series"] = series_label
            normalized.append(entry)
        return normalized

    @staticmethod
    def _format_series(book_series) -> str:
        """Format the first series link as 'Name #position' (or '' when absent)."""
        if not isinstance(book_series, list):
            return ""
        for link in book_series:
            if not isinstance(link, dict):
                continue
            name = ((link.get("series") or {}).get("name") or "").strip()
            if not name:
                continue
            position = link.get("position")
            return f"{name} #{position}" if position is not None else name
        return ""

    def resolve_match_for_book(self, book: Dict) -> Optional[Dict]:
        """Resolve a chosen candidate to the standard match dict (edition + pages/audio)."""
        book_id = book.get("book_id")
        if not book_id:
            return None
        edition = self.get_default_edition(book_id)
        pages = edition.get("pages") if edition else None
        match = {
            "book_id": book_id,
            "slug": book.get("slug"),
            "edition_id": edition.get("id") if edition else None,
            "pages": pages if (pages and pages > 0) else None,
            "title": book.get("title"),
        }
        # Audiobook-only edition: use the same sentinel the legacy automatch path expects.
        if (not pages or pages <= 0) and edition and edition.get("audio_seconds") and edition["audio_seconds"] > 0:
            match["pages"] = -1
            match["audio_seconds"] = edition["audio_seconds"]
        return match

    def search_by_title_author(self, title: str, author: str = None) -> Optional[Dict]:
        """Search by title and author, returning the best fuzzy match."""
        # Clean the input title for better matching comparison
        clean_input_title = clean_book_title(title)
        clean_input_author = author.lower().strip() if author else ""

        candidates = self._search_candidate_books(title, author)
        if not candidates:
            return None

        best_match = None
        best_score = 0.0
        best_author_score = 0.0
        best_match_has_author = False

        for book in candidates:
            if not same_volume(title, book["title"]):
                continue
            # Score match
            candidate_title = clean_book_title(book["title"])
            title_score = calculate_similarity(clean_input_title, candidate_title)

            # Author Score
            author_score = 0.0
            candidate_has_author = False
            if clean_input_author:
                # Get all authors for this book from cached_contributors
                authors = [
                    a.lower().strip()
                    for a in self._extract_authors_from_cached(book.get("cached_contributors"))
                ]
                candidate_has_author = bool(authors)
                if authors:
                    # Find best similarity among all authors
                    author_score = max(
                        calculate_similarity(clean_input_author, a) for a in authors
                    )
                else:
                    # If book has no authors and we provided one, penalize?
                    # For now, let's keep it 0.0
                    author_score = 0.0
            else:
                # If no author provided, author matching shouldn't hurt or help disproportionally
                author_score = 1.0

            # Combined Score logic:
            # Title is primary, but author acts as a strong multiplier/filter.
            # If author matches well (>0.8), we trust the match more.
            # If author is way off (<0.4), it's likely a different book with same title.

            if clean_input_author:
                # Weights: 60% Title, 40% Author
                score = (title_score * 0.6) + (author_score * 0.4)

                # Boost if author is an excellent match
                if author_score > 0.9:
                    score += 0.1
            else:
                score = title_score

            logger.debug(
                f"Matches for '{title}' by '{author}': '{book['title']}' (Score: {score:.2f}, Title: {title_score:.2f}, Author: {author_score:.2f})"
            )

            if score > best_score:
                best_score = score
                best_match = book
                best_author_score = author_score
                best_match_has_author = candidate_has_author

        # Threshold check
        if best_match and best_score > 0.5:
            # Author gate: when an author was supplied, refuse a strong-title match whose
            # author clearly disagrees (e.g. "Stuck On You" by Jasper Bark vs Portia
            # MacIntosh). Without this, a perfect title alone (0.6) clears the 0.5 gate and
            # the author weight can never veto. Returning None here leaves the book for the
            # LLM judge / manual link instead of committing a wrong match.
            floor = author_match_floor()
            if clean_input_author and best_match_has_author and best_author_score < floor:
                logger.info(
                    f"Rejected title match '{best_match['title']}' for '{title}' by "
                    f"'{author}': author mismatch (author score {best_author_score:.2f} "
                    f"< {floor:.2f})"
                )
                return None

            logger.info(
                f"Selected best match: '{best_match['title']}' (Score: {best_score:.2f})"
            )

            edition = self.get_default_edition(best_match["id"])

            return {
                "book_id": best_match["id"],
                "slug": best_match.get("slug"),
                "edition_id": edition.get("id") if edition else None,
                "pages": edition.get("pages") if edition else None,
                "title": best_match["title"],
            }

        return None

    def get_default_edition(self, book_id: int) -> Optional[Dict]:
        """Get default edition for a book. Tries ebook, physical, then audiobook."""
        query = """
        query ($bookId: Int!) {
            books_by_pk(id: $bookId) {
                default_ebook_edition {
                    id
                    pages
                }
                default_physical_edition {
                    id
                    pages
                }
                default_audio_edition {
                    id
                    audio_seconds
                }
            }
        }
        """

        result = self.query(query, {"bookId": book_id})
        if result is None or "books_by_pk" not in result:
            mark_lookup_failed()
        if result and result.get("books_by_pk"):
            book = result["books_by_pk"]
            if book.get("default_ebook_edition"):
                return book["default_ebook_edition"]
            elif book.get("default_physical_edition"):
                return book["default_physical_edition"]
            elif book.get("default_audio_edition"):
                return book["default_audio_edition"]

        return None

    def get_book_author(self, book_id: int) -> Optional[str]:
        """Fetch the primary author name for a book."""
        query = """
        query ($bookId: Int!) {
            books_by_pk(id: $bookId) {
                cached_contributors
            }
        }
        """
        result = self.query(query, {"bookId": book_id})
        if result and result.get("books_by_pk"):
            cached_contributors = result["books_by_pk"].get("cached_contributors", [])
            authors = self._extract_authors_from_cached(cached_contributors)
            if authors:
                return authors[0]
        return None

    def get_book_editions(self, book_id: int) -> list:
        """Fetch edition picker metadata, most-tracked editions first."""
        query = """
        query ($bookId: Int!) {
            editions(
                where: { book_id: { _eq: $bookId } }
                order_by: [{users_count: desc_nulls_last}, {id: asc}]
            ) {
                id
                title
                language { language }
                publisher { name }
                pages
                audio_seconds
                edition_format
                physical_format
                release_date
            }
        }
        """
        result = self.query(query, {"bookId": book_id})
        if result and result.get("editions"):
            editions = []
            for ed in result["editions"]:
                # Determine format label: prefer edition_format, fall back to physical_format
                format_label = ed.get("edition_format") or ed.get("physical_format")
                if not format_label:
                    # Infer format from available data
                    if ed.get("audio_seconds") and ed.get("audio_seconds") > 0:
                        format_label = "Audiobook"
                    elif ed.get("pages") and ed.get("pages") > 0:
                        format_label = "Book"
                    else:
                        format_label = "Unknown"
                # Normalize format label
                if format_label and format_label != "Unknown":
                    format_lower = format_label.lower()
                    if format_lower == "ebook":
                        format_label = "eBook"
                    else:
                        format_label = format_label.capitalize()
                # Extract year from release_date (format: "YYYY-MM-DD")
                release_date = ed.get("release_date")
                year = (
                    int(release_date[:4])
                    if release_date and len(release_date) >= 4
                    else None
                )

                editions.append(
                    {
                        "id": ed.get("id"),
                        "title": ed.get("title"),
                        "language": (ed.get("language") or {}).get("language"),
                        "publisher": (ed.get("publisher") or {}).get("name"),
                        "format": format_label,
                        "pages": ed.get("pages"),
                        "audio_seconds": ed.get("audio_seconds"),
                        "year": year,
                    }
                )
            return editions
        return []

    def resolve_book_from_input(self, input_str: str) -> Optional[Dict]:
        """
        Resolve a Hardcover book from a URL, numeric ID, or slug.
        Returns dict: { 'book_id', 'edition_id', 'pages', 'title' } or None.
        """
        if not input_str:
            return None

        s = input_str.strip()
        link = re.search(r"/books/([^/?#\s]+)", s)
        if link:
            s = link.group(1)
            if s.isdigit():
                # /books/1984 is a slug on Hardcover, but BookBridge's own links can carry an ID.
                result = self.query(
                    "query ($slug: String!) { books(where: { slug: { _eq: $slug }}, limit: 1) { id } }",
                    {"slug": s},
                )
                if result and result.get("books"):
                    s = str(result["books"][0]["id"])

        # If it looks numeric, treat as book ID
        book = None
        if s.isdigit():
            try:
                book_id = int(s)
                query = """
                query ($id: Int!) {
                    books_by_pk(id: $id) {
                        id
                        title
                        slug
                        default_ebook_edition {
                            id
                            pages
                        }
                        default_physical_edition {
                            id
                            pages
                        }
                        default_audio_edition {
                            id
                            audio_seconds
                        }
                    }
                }
                """
                result = self.query(query, {"id": book_id})
                if result and result.get("books_by_pk"):
                    book = result["books_by_pk"]
                else:
                    return None
            except Exception as e:
                logger.error(f"❌ resolve_book_from_input error (id): {e}", exc_info=True)
                return None
        else:
            # Treat as slug
            slug = s
            query = """
            query ($slug: String!) {
                books(where: { slug: { _eq: $slug }}, limit: 1) {
                    id
                    title
                    slug
                    default_ebook_edition {
                        id
                        pages
                    }
                    default_physical_edition {
                        id
                        pages
                    }
                    default_audio_edition {
                        id
                        audio_seconds
                    }
                }
            }
            """
            result = self.query(query, {"slug": slug})
            if result and result.get("books") and len(result["books"]) > 0:
                book = result["books"][0]
            else:
                return None

        edition = None
        audio_seconds = None
        if book.get("default_ebook_edition"):
            edition = book["default_ebook_edition"]
        elif book.get("default_physical_edition"):
            edition = book["default_physical_edition"]
        elif book.get("default_audio_edition"):
            edition = book["default_audio_edition"]
            audio_seconds = edition.get("audio_seconds")

        return {
            "book_id": book.get("id"),
            "slug": book.get("slug"),
            "edition_id": edition.get("id") if edition else None,
            "pages": edition.get("pages") if edition else None,
            "audio_seconds": audio_seconds,
            "title": book.get("title"),
        }

    def update_status(
        self, book_id: int, status_id: int, edition_id: int = None
    ) -> Optional[Dict]:
        """
        Create/update user_book status.

        Status IDs:
        - 1: Want to Read
        - 2: Currently Reading
        - 3: Read (Finished)
        - 4: Did Not Finish
        """
        query = """
        mutation ($object: UserBookCreateInput!) {
            insert_user_book(object: $object) {
                error
                user_book {
                    id
                    status_id
                    edition_id
                    edition { pages audio_seconds reading_format_id }
                    user_book_reads(order_by: {id: desc}, limit: 1) {
                        id
                        started_at
                        finished_at
                        edition_id
                        edition { pages audio_seconds reading_format_id }
                    }
                }
            }
        }
        """

        update_args = {
            "book_id": int(book_id),
            "status_id": status_id,
            "privacy_setting_id": 1,
        }

        if edition_id:
            update_args["edition_id"] = int(edition_id)

        result = self.query(query, {"object": update_args})
        if result and result.get("insert_user_book"):
            error = result["insert_user_book"].get("error")
            if error:
                logger.error(f"❌ Hardcover update_status error: {error}")
            return result["insert_user_book"].get("user_book")
        return None

    def get_list_by_name(self, name: str) -> Optional[Dict]:
        """Return the current user's Hardcover list with the exact display name."""
        list_name = str(name or "").strip()
        user_id = self.get_user_id()
        if not list_name or not user_id:
            return None

        result = self.query(
            """
            query GetListByName($userId: Int!, $name: String!) {
                lists(where: {user_id: {_eq: $userId}, name: {_eq: $name}}, limit: 1) {
                    id
                    name
                }
            }
            """,
            {"userId": int(user_id), "name": list_name},
        )
        rows = (result or {}).get("lists") or []
        return rows[0] if rows else None

    def get_user_lists(self) -> Optional[List[Dict]]:
        """Return the current user's Hardcover lists, or None when they could not be read."""
        user_id = self.get_user_id()
        if not user_id:
            return None
        result = self.query(
            """
            query GetUserLists($userId: Int!) {
                lists(where: {user_id: {_eq: $userId}}, order_by: {name: asc}, limit: 1000) {
                    id
                    name
                }
            }
            """,
            {"userId": int(user_id)},
        )
        lists = result.get("lists") if isinstance(result, dict) else None
        return lists if isinstance(lists, list) else None

    def get_list_book_memberships(self, list_ids: list[int]) -> Optional[List[Dict]]:
        """Return list/book memberships for the given Hardcover list ids, or None when unreadable."""
        ids = [int(list_id) for list_id in (list_ids or []) if list_id]
        if not ids:
            return []
        result = self.query(
            """
            query GetListBookMemberships($listIds: [Int!]) {
                list_books(where: {list_id: {_in: $listIds}}, limit: 10000) {
                    id
                    list_id
                    book_id
                }
            }
            """,
            {"listIds": ids},
        )
        rows = result.get("list_books") if isinstance(result, dict) else None
        return rows if isinstance(rows, list) else None

    def create_list(self, name: str, description: str = "") -> Optional[Dict]:
        """Create a private unranked Hardcover list for the current user."""
        list_name = str(name or "").strip()
        if not list_name:
            return None

        result = self.query(
            """
            mutation CreateList($object: ListInput!) {
                insert_list(object: $object) {
                    id
                    errors
                    list {
                        id
                        name
                    }
                }
            }
            """,
            {
                "object": {
                    "name": list_name,
                    "description": str(description or ""),
                    "privacy_setting_id": 3,
                    "ranked": False,
                }
            },
        )
        payload = (result or {}).get("insert_list") or {}
        if payload.get("errors"):
            logger.error("❌ Hardcover create_list error: %s", payload["errors"])
            return None
        created = payload.get("list")
        if created:
            return created
        if payload.get("id"):
            return {"id": payload["id"], "name": list_name}
        return None

    def ensure_list(self, name: str, description: str = "") -> Optional[Dict]:
        """Find or create the current user's Hardcover list with the given name."""
        existing = self.get_list_by_name(name)
        if existing:
            return existing
        return self.create_list(name, description=description)

    def get_list_book(self, list_id: int, book_id: int) -> Optional[Dict]:
        """Return an existing list_books row for the list/book pair, if present."""
        if not list_id or not book_id:
            return None
        result = self.query(
            """
            query GetListBook($listId: Int!, $bookId: Int!) {
                list_books(where: {list_id: {_eq: $listId}, book_id: {_eq: $bookId}}, limit: 1) {
                    id
                    list_id
                    book_id
                }
            }
            """,
            {"listId": int(list_id), "bookId": int(book_id)},
        )
        rows = (result or {}).get("list_books") or []
        return rows[0] if rows else None

    def add_book_to_list(
        self,
        list_id: int,
        book_id: int,
        edition_id: int = None,
    ) -> Optional[Dict]:
        """Add a Hardcover book to a user list, returning the created row."""
        if not list_id or not book_id:
            return None
        obj = {
            "list_id": int(list_id),
            "book_id": int(book_id),
        }
        if edition_id:
            obj["edition_id"] = int(edition_id)
        result = self.query(
            """
            mutation AddBookToList($object: ListBookInput!) {
                insert_list_book(object: $object) {
                    id
                    list_book {
                        id
                        list_id
                        book_id
                    }
                }
            }
            """,
            {"object": obj},
        )
        payload = (result or {}).get("insert_list_book") or {}
        return payload.get("list_book") or ({"id": payload["id"]} if payload.get("id") else None)

    def ensure_book_on_list(
        self,
        list_name: str,
        book_id: int,
        edition_id: int = None,
        description: str = "",
    ) -> bool:
        """Ensure a Hardcover book is present on the named current-user list."""
        target_list = self.ensure_list(list_name, description=description)
        if not target_list or not target_list.get("id"):
            return False
        list_id = int(target_list["id"])
        if self.get_list_book(list_id, int(book_id)):
            return True
        return bool(self.add_book_to_list(list_id, int(book_id), edition_id=edition_id))

    def _get_today_date(self) -> str:
        """Get today's date in YYYY-MM-DD format for Hardcover API."""
        return date.today().isoformat()

    def get_latest_read(self, user_book_id: int) -> Optional[Dict]:
        """Fetch the most recent user_book_read row for the given user_book_id.

        Returns the read dict with id, started_at, finished_at when present, otherwise None.
        """
        read_query = """
        query ($userBookId: Int!) {
            user_book_reads(where: { user_book_id: { _eq: $userBookId }}, order_by: {id: desc}, limit: 1) {
                id
                started_at
                finished_at
                edition_id
            }
        }
        """
        result = self.query(read_query, {"userBookId": user_book_id})
        if result and result.get("user_book_reads"):
            return result["user_book_reads"][0]
        return None

    def update_progress(
        self,
        user_book_id: int,
        page: int,
        edition_id: int = None,
        is_finished: bool = False,
        current_percentage: float = 0.0,
        audio_seconds: int = None,
        active_read: Optional[Dict] = None,
        allow_new_read: bool = False,
    ) -> bool:
        """
        Update reading progress.
        Uses current_percentage > 0.02 (2%) to decide when to set 'started_at'.
        For audiobook editions, pass audio_seconds to use progress_seconds instead of progress_pages.

        Args:
            allow_new_read: When True, the caller has confirmed from BookBridge's own
                cross-cycle progress state that a genuine re-read is underway. Without
                this flag, a completed read (finished_at set) is left untouched.
                Default False is the safe direction.
        """
        # active_read and get_latest_read both yield a bare read dict; wrap once.
        latest_read = (
            active_read
            if active_read and active_read.get("id")
            else self.get_latest_read(user_book_id)
        )
        read_result = {"user_book_reads": [latest_read] if latest_read else []}
        today = self._get_today_date()

        # LOGIC: Only set started date if we are past 2%
        should_start = current_percentage > 0.02

        # Hardcover keeps rereads as separate user_book_read rows. A completed row
        # is historical data: never rewrite it with a later reading position.
        if latest_read and latest_read.get("finished_at"):
            if not allow_new_read:
                # Persistent-condition log: this fires on every sync cycle for every
                # finished book, so use the repo's persistent-condition logger to avoid
                # flooding INFO or hiding the override at DEBUG.
                get_persistent_condition_logger().warn(
                    logger,
                    f"hardcover_preserve_completed_read:{latest_read.get('id')}",
                    "Hardcover: Preserving completed read %s (finished_at set); no re-read confirmed via allow_new_read flag",
                    latest_read.get("id"),
                    level=logging.INFO,
                )
                return True

            logger.info(
                "🔄 Hardcover: Starting a new read instead of overwriting completed read %s",
                latest_read.get("id"),
            )
            read_result = {"user_book_reads": []}

        if (
            read_result
            and read_result.get("user_book_reads")
            and len(read_result["user_book_reads"]) > 0
        ):
            # --- UPDATE EXISTING READ ---
            existing_read = read_result["user_book_reads"][0]
            read_id = existing_read["id"]

            # Preserve existing dates
            started_at_val = existing_read.get("started_at")
            finished_at_val = existing_read.get("finished_at")

            # If no start date exists, and we passed 2%, set it to today
            if not started_at_val and should_start:
                started_at_val = today
                logger.info(
                    f"🔄 Hardcover: Setting started_at to '{today}' (Progress: {current_percentage:.1%})"
                )

            if is_finished and not finished_at_val:
                finished_at_val = today
                logger.info(f"🔄 Hardcover: Setting finished_at to '{today}'")

            # An edition already on the read belongs to the reader. A mismatch can
            # occur if a status transition returned a new read on a different edition.
            read_edition_id = existing_read.get("edition_id")
            if read_edition_id and str(read_edition_id) != str(edition_id):
                logger.info("Hardcover: read %s changed editions; deferring progress", read_id)
                return False

            progress = {
                "started_at": started_at_val,
                "finished_at": finished_at_val,
                "progress_pages": page,
                "progress_seconds": None,
            }
            if audio_seconds and audio_seconds > 0:
                progress["progress_seconds"] = int(audio_seconds * current_percentage)
                progress["progress_pages"] = None
            if not read_edition_id and edition_id:
                progress["edition_id"] = int(edition_id)

            query = """
            mutation UpdateBookProgress($id: Int!, $progress: DatesReadInput!) {
                update_user_book_read(id: $id, object: $progress) {
                    error
                    user_book_read { id }
                }
            }
            """
            variables = {"id": read_id, "progress": progress}

            result = self.query(query, variables)

            if result and result.get("update_user_book_read"):
                if result["update_user_book_read"].get("error"):
                    return False
                return True
            return False

        else:
            # --- CREATE NEW READ ---
            # Apply logic to new reads too
            started_at_val = today if should_start else None
            finished_at_val = today if is_finished else None

            # Use progress_seconds for audiobooks, progress_pages for page-based editions
            if audio_seconds and audio_seconds > 0:
                progress_seconds = int(audio_seconds * current_percentage)
                query = """
                mutation InsertUserBookRead($id: Int!, $seconds: Int, $editionId: Int, $startedAt: date, $finishedAt: date) {
                    insert_user_book_read(user_book_id: $id, user_book_read: {
                        progress_seconds: $seconds,
                        progress_pages: null,
                        edition_id: $editionId,
                        started_at: $startedAt,
                        finished_at: $finishedAt
                    }) {
                        error
                        user_book_read { id }
                    }
                }
                """
                variables = {
                    "id": user_book_id,
                    "seconds": progress_seconds,
                    "editionId": int(edition_id),
                    "startedAt": started_at_val,
                    "finishedAt": finished_at_val,
                }
            else:
                query = """
                mutation InsertUserBookRead($id: Int!, $pages: Int, $editionId: Int, $startedAt: date, $finishedAt: date) {
                    insert_user_book_read(user_book_id: $id, user_book_read: {
                        progress_pages: $pages,
                        progress_seconds: null,
                        edition_id: $editionId,
                        started_at: $startedAt,
                        finished_at: $finishedAt
                    }) {
                        error
                        user_book_read { id }
                    }
                }
                """
                variables = {
                    "id": user_book_id,
                    "pages": page,
                    "editionId": int(edition_id),
                    "startedAt": started_at_val,
                    "finishedAt": finished_at_val,
                }

            result = self.query(query, variables)

            if result and result.get("insert_user_book_read"):
                if result["insert_user_book_read"].get("error"):
                    return False
                return True
            return False

    # ------------------------------------------------------------------
    # Annotations via private_notes
    # ------------------------------------------------------------------

    def get_user_book_summary(self, hardcover_book_id: int) -> tuple[Optional[int], Optional[str]]:
        """Return (user_book.id, private_notes) for the current user + book.

        Returns (None, None) when the user has no library entry for the book.
        Fetching the id and the current notes in one call lets the annotation
        spoke splice its managed block into whatever the user already has there.
        """
        uid = self.get_user_id()
        if not uid or not hardcover_book_id:
            return None, None
        result = self.query(
            """
            query GetUserBook($bookId: Int!, $userId: Int!) {
                user_books(where: {book_id: {_eq: $bookId}, user_id: {_eq: $userId}}) {
                    id
                    private_notes
                }
            }
            """,
            {"bookId": hardcover_book_id, "userId": uid},
        )
        rows = (result or {}).get("user_books") or []
        if not rows:
            return None, None
        return int(rows[0]["id"]), rows[0].get("private_notes")

    def update_private_notes(self, user_book_id: int, notes_text: str) -> bool:
        """Replace the private_notes field on a user_book with the given text block.

        Uses the real ``update_user_book(id, object)`` mutation — there is no
        ``update_user_books_by_pk`` in the Hardcover schema (verified via live
        introspection). ``private_notes`` is a member of ``UserBookUpdateInput``.
        """
        result = self.query(
            """
            mutation UpdatePrivateNotes($id: Int!, $notes: String) {
                update_user_book(id: $id, object: {private_notes: $notes}) {
                    id
                    error
                }
            }
            """,
            {"id": user_book_id, "notes": notes_text},
        )
        payload = (result or {}).get("update_user_book")
        if not payload:
            return False
        if payload.get("error"):
            logger.error("❌ Hardcover update_private_notes error: %s", payload["error"])
            return False
        return bool(payload.get("id"))
