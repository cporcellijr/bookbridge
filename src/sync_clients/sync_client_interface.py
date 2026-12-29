from dataclasses import dataclass, field
from typing import Optional, Callable, Tuple

from src.db.models import Book, State

# SyncResult.error_code value meaning the target Audiobookshelf library item no
# longer exists (the mapping is stale).
ABS_ITEM_NOT_FOUND = "abs_item_not_found"

@dataclass
class ServiceState:
    # can contain xpath, ts, pct, href, frag
    current: dict
    previous_pct: float
    delta: float
    threshold: float
    is_configured: bool
    display: Tuple[str, str]
    value_formatter: Callable[[float], str]
    value_seconds_formatter: Callable[[float], str] = None
    # How this service stored the position it just reported ('readium' | 'cfi').
    # Set by clients whose write shape has to mirror what the reader already uses,
    # so the write path can reuse this read instead of probing the service again.
    # Deliberately NOT inside `current`: that dict is persisted and fingerprinted,
    # and an extra key there would perturb change detection.
    locator_shape: Optional[str] = None
    # The service has no record of this book yet. The state exists only so the
    # cycle can write the leader's position there; its `current` values are a
    # placeholder and must never feed change detection or leader selection.
    follower_only: bool = False
    # When this ServiceState was read from a KoSync server. Captured before the
    # GET so the write path can report how long the bridge observed the position
    # before writing it back. Non-persisted; not part of the fingerprint.
    kosync_read_started_at: Optional[float] = None

@dataclass
class LocatorResult:
    percentage: float
    xpath: Optional[str] = None
    match_index: Optional[int] = None
    cfi: Optional[str] = None
    href: Optional[str] = None
    fragment: Optional[str] = None
    perfect_ko_xpath: Optional[str] = None
    css_selector: Optional[str] = None
    chapter_progress: Optional[float] = None
    fragments: Optional[list] = None
    # Concrete 1-based position for fixed-page documents. Kept separate from
    # CFI/fragment so page positions cannot leak as fake EPUB data.
    page: Optional[int] = None

@dataclass
class UpdateProgressRequest:
    locator_result: LocatorResult
    txt: Optional[str] = None
    # can be percentage or timestamp (ABS)
    previous_location: Optional[float] = None
    # The most listening time the ABS push may credit, measured by the sync cycle
    # from an audiobook-companion leader's own advance (STORYTELLER_LISTENING_SESSIONS).
    # Zero for reading-driven pushes.
    listening_seconds: float = 0.0
    # The ServiceState this same cycle already read from the client being written
    # to. Lets a client reuse its own read instead of re-fetching state it just
    # had; None whenever the caller has no prior read (resets, ebook-only path),
    # in which case the client falls back to probing.
    current_state: Optional['ServiceState'] = None
    # The leader's position already resolved onto the audio timeline by
    # _normalize_for_cross_format_comparison and used by leader selection. Audio clients
    # prefer it over re-deriving a timestamp from the locator, so the value
    # written is the same one the leader decision was made on. None whenever
    # the leader IS the audio client, or no normalized position was available.
    target_audio_ts: Optional[float] = None
    # This cycle's leader is a rewind the bridge deliberately approved (issue #215).
    # Audio clients refuse a backward write by default, which is right for a stale
    # position and wrong for a reader who went back on purpose: the rewind wins leader
    # selection and is then silently dropped at the write, leaving the ebook side moved
    # and the audio side ahead. Set only on the corroborated paths, never on a guess.
    allow_rewind: bool = False
    # The target has no position yet and this write may only fill that gap. A
    # client that can tell (the built-in KoSync server) must not replace a
    # position it already holds.
    fill_if_absent: bool = False
    # The KoSync observation time even when `current_state` is omitted for a
    # follower-only placeholder, whose position is not a real prior read.
    kosync_read_started_at: Optional[float] = None
    # Last synced KoSync baseline carried separately when that placeholder state
    # is omitted from `current_state`.
    kosync_synced_pct: Optional[float] = None
    # KoSync refuses this write when a device reported after `kosync_read_started_at`,
    # with furthest-wins on as well.
    keep_newer_report: bool = False

@dataclass
class SyncResult:
    # can be percentage or timestamp (ABS)
    location: Optional[float] = None
    success: bool = False
    updated_state: dict = field(default_factory=dict)
    # Optional machine-readable reason for failure; None for ordinary/unknown failures, ABS_ITEM_NOT_FOUND when the target ABS library item no longer exists
    error_code: Optional[str] = None
    # True when the client intentionally performed no remote write (a policy decision, not a failure), which is why success stays True
    skipped: bool = False

class SyncClient:
    """
    Base class for sync clients.
    
    Error Handling Convention:
    - Methods return None when data is not found (e.g., book doesn't exist)
    - Methods return SyncResult(success=False) for operational failures
    - Exceptions are only raised for unexpected errors (connection issues, etc.)
    """

    def __init__(self, ebook_parser):
        self.ebook_parser = ebook_parser

    def is_configured(self) -> bool:
        ...

    def check_connection(self):
        """
        Check if the client can connect to its service.
        Should raise an exception if connection fails.
        """
        ...

    def can_be_leader(self) -> bool:
        """
        Determine if this client can be the leader in the sync cycle.
        Most clients can be leaders, but some (like Hardcover) cannot provide
        text content and should never lead.
        """
        return True

    def fetch_bulk_state(self) -> Optional[dict]:
        """
        Pre-fetch all progress data in one API call.
        Returns a dict keyed by book identifier for quick lookup.
        Only implemented by clients that support bulk fetching (ABS, Storyteller).
        Default returns None (no bulk support).

        Contract: None means the read failed, is unknown or unsupported; any dict,
        even an empty one, means the read succeeded and is handed to every
        get_service_state call as ``bulk_context``. A client whose per-book read
        would find more than the map must fall back to it for a missing key; a
        client for which a missing key after a successful read means "no progress"
        (ABS) must say so.
        """
        return None

    def get_supported_sync_types(self) -> set:
        """
        Return set of sync types this client supports.
        Options: 'audiobook', 'ebook'
        Used for filtering which clients apply to which book sync modes.
        """
        return {'audiobook', 'ebook'}  # Default: supports both

    def supports_book(self, book: Book) -> bool:
        """Return True when this client is applicable to the provided book."""
        return True

    def supports_fixed_page_progress(self) -> bool:
        """Return whether this concrete client speaks page-based progress."""
        return False

    def get_service_state(self, book: Book, prev_state: Optional[State], title_snip: str = "", bulk_context: dict = None) -> Optional[ServiceState]:
        """
        Args:
            bulk_context: Optional pre-fetched data to avoid redundant API calls
        """
        ...
    def get_text_from_current_state(self, book: Book, state: ServiceState) -> Optional[str]:
        ...
    def get_fallback_text(self, book: Book, state: ServiceState) -> Optional[str]:
        """Optional method to return fallback text (e.g. previous segment) if primary match fails."""
        return None

    def update_progress(self, book: Book, request: UpdateProgressRequest) -> SyncResult:
        ...

    def get_locator_from_text(self, txt: str, epub_file_name: str, hint_percentage: float) -> Optional[LocatorResult]:
        if not txt or not epub_file_name:
            return None
        locator_result: LocatorResult = self.ebook_parser.find_text_location(epub_file_name, txt, hint_percentage=hint_percentage)
        if not locator_result:
            return None
        # Add perfect_xpath if match_index is present, special case for KoSync
        perfect_xpath = None
        if locator_result.match_index is not None:
            perfect_xpath = self.ebook_parser.get_perfect_ko_xpath(epub_file_name, locator_result.match_index)
        # Return a new LocatorResult with perfect_xpath included
        return LocatorResult(
            percentage=locator_result.percentage,
            xpath=locator_result.xpath,
            match_index=locator_result.match_index,
            cfi=locator_result.cfi,
            href=locator_result.href,
            fragment=locator_result.fragment,
            perfect_ko_xpath=perfect_xpath,
            css_selector=locator_result.css_selector,
            chapter_progress=locator_result.chapter_progress,
            fragments=locator_result.fragments,
            page=locator_result.page,
        )

    def get_exact_locator(self, book: Book, state: ServiceState, epub_file_name: str) -> Optional[LocatorResult]:
        """Return a locator built from the state's own exact position when that position refers to epub_file_name itself, else None."""
        return None

    def _locator_from_index(self, epub_file_name: str, index: int) -> Optional[LocatorResult]:
        # Only a concrete character index is an exact position; anything else
        # (None, or a non-int from a stand-in parser) leaves the text-match path in charge.
        if not epub_file_name or not isinstance(index, int) or isinstance(index, bool):
            return None
        locator_result = self.ebook_parser.get_locator_from_char_offset(epub_file_name, index)
        if not locator_result:
            return None
        perfect_xpath = self.ebook_parser.get_perfect_ko_xpath(epub_file_name, index)
        return LocatorResult(
            percentage=locator_result.percentage,
            xpath=locator_result.xpath,
            match_index=index,
            cfi=locator_result.cfi,
            href=locator_result.href,
            fragment=locator_result.fragment,
            perfect_ko_xpath=perfect_xpath,
            css_selector=locator_result.css_selector,
            chapter_progress=locator_result.chapter_progress,
            fragments=locator_result.fragments,
            page=locator_result.page,
        )
