import math
import os
import logging
from typing import Optional

from src.api.bookorbit_client import BookOrbitClient
from src.db.models import Book, State
from src.utils.ebook_utils import EbookParser
from src.utils.fixed_page_progress import is_cbz_book
from src.utils.progress_metadata import parse_service_timestamp
from src.sync_clients.sync_client_interface import (
    SyncClient,
    SyncResult,
    UpdateProgressRequest,
    ServiceState,
)

logger = logging.getLogger(__name__)


class BookOrbitSyncClient(SyncClient):
    """Ebook sync client for BookOrbit (mirrors BookloreSyncClient)."""

    def __init__(self, bookorbit_client: BookOrbitClient, ebook_parser: EbookParser,
                 database_service=None, user_id: int = None):
        super().__init__(ebook_parser)
        self.client = bookorbit_client
        self._database_service = database_service
        self._user_id = user_id
        self.delta_thresh = float(os.getenv("SYNC_DELTA_KOSYNC_PERCENT", 1)) / 100.0

    def is_configured(self) -> bool:
        return self.client.is_configured()

    def check_connection(self):
        return self.client.check_connection()

    def get_supported_sync_types(self) -> set:
        # Participate in both modes: as the ebook target in audiobook<->ebook
        # matches (audiobook mode) and in ebook-only mappings. Mirrors Grimmory.
        return {"audiobook", "ebook"}

    @staticmethod
    def _resolve_epub_filename(book: Book) -> Optional[str]:
        return getattr(book, "original_ebook_filename", None) or getattr(book, "ebook_filename", None)

    @staticmethod
    def _coerce_id(value):
        if value is None or value == "":
            return None
        try:
            return int(value)
        except (TypeError, ValueError):
            return value

    def _resolve_book_info(self, book: Book) -> Optional[dict]:
        """Resolve the BookOrbit book row for a mapping.

        Fast path: per-user UserBookOrbitLink ebook_id, then shared legacy
        ebook_source_id.  Fallback: best-effort filename resolution against
        the library.
        """
        # Per-user resolution first
        if self._database_service is not None and self._user_id is not None:
            resolved = self._database_service.resolve_bookorbit_ebook_id(self._user_id, book)
            if resolved:
                bid = self._coerce_id(resolved)
                if bid is not None:
                    return self.client.get_book_by_id(bid) or {"id": bid}
            return None
        # Legacy fallback: shared Book fields
        if getattr(book, "ebook_source", None) == "BookOrbit":
            bid = self._coerce_id(getattr(book, "ebook_source_id", None))
            if bid is not None:
                return self.client.get_book_by_id(bid) or {"id": bid}
        epub = self._resolve_epub_filename(book)
        if not epub:
            return None
        return self.client.find_book_by_filename(epub, allow_refresh=False)

    def resolve_bookorbit_book_id(self, book: Book):
        """The BookOrbit entry id this book's ebook maps to, or None.

        Public because the sync cycle has to compare it against the audio side's
        entry id to spot the two formats sharing one entry, which is what makes
        BookOrbit's read-along sync mirror BookBridge's writes.
        """
        return (self._resolve_book_info(book) or {}).get("id")

    def supports_book(self, book: Book) -> bool:
        # An explicit ebook source is authoritative — never hijack a book that
        # belongs to Grimmory/CWA/ABS/etc. just because BookOrbit also hosts the
        # same file (both libraries can point at the same /books disk).
        src = (getattr(book, "ebook_source", None) or "").strip().lower()
        if src and src != "bookorbit":
            return False
        # A reader's reads and writes go through their own link only, so a shared
        # filename without that link would fail every cycle.
        if (self._database_service is not None and self._user_id is not None
                and not self._database_service.resolve_bookorbit_ebook_id(self._user_id, book)):
            return False
        if src:
            return True
        epub = self._resolve_epub_filename(book)
        if not epub:
            return False
        return bool(self.client.find_book_by_filename(epub, allow_refresh=False))

    @staticmethod
    def _effective_service_updated_at(rich: dict) -> Optional[float]:
        """Return the latest valid epoch timestamp across updated_at and text_updated_at.

        BookOrbit stamps `textUpdatedAt` on KOReader/text syncs without advancing
        `updatedAt`, and `PUT /api/v1/reading-progress` compares `editedAt` against
        `greatest(updatedAt, textUpdatedAt)`. Taking the newer of the two prevents
        perpetual `superseded` rejections and lets freshness guards see movement.
        """
        timestamps = []
        for key in ("updated_at", "text_updated_at"):
            raw = rich.get(key)
            if isinstance(raw, bool):
                continue
            ts = parse_service_timestamp(raw)
            if ts is not None and math.isfinite(ts):
                timestamps.append(ts)
        return max(timestamps) if timestamps else None

    def get_service_state(
        self,
        book: Book,
        prev_state: Optional[State],
        title_snip: str = "",
        bulk_context: dict = None,
    ) -> Optional[ServiceState]:
        info = self._resolve_book_info(book)
        if not info:
            return None

        # Rich read when available; non-dict results (mocked/legacy clients)
        # fall back to the classic (pct, cfi) tuple.
        rich = None
        if hasattr(self.client, "get_ebook_progress_rich"):
            from src.utils.provider_ebook_files import mapped_ebook_selection
            candidate = self.client.get_ebook_progress_rich(info["id"], **mapped_ebook_selection(book, info["id"]))
            if candidate is None:
                return None
            if isinstance(candidate, dict):
                rich = candidate
        if rich is not None:
            pct, cfi = rich.get("pct"), rich.get("cfi")
        else:
            pct, cfi = self.client.get_ebook_progress(info["id"])
        if pct is None:
            return None

        current = {"pct": pct, "cfi": cfi}
        if rich is not None:
            service_updated_at = self._effective_service_updated_at(rich)
            if service_updated_at is not None:
                current["service_updated_at"] = service_updated_at
            for source_key, target_key in (
                ("file_id", "file_id"),
                ("page_number", "page"),
                ("koreader_progress", "koreader_progress"),
            ):
                if rich.get(source_key) is not None:
                    current[target_key] = rich[source_key]

        prev_pct = prev_state.percentage if (prev_state and prev_state.percentage is not None) else 0.0
        return ServiceState(
            current=current,
            previous_pct=prev_pct,
            delta=abs(pct - prev_pct),
            threshold=self.delta_thresh,
            is_configured=self.client.is_configured(),
            display=("BookOrbit", "{prev:.4%} -> {curr:.4%}"),
            value_formatter=lambda v: f"{v * 100:.4f}%",
        )

    def get_text_from_current_state(self, book: Book, state: ServiceState) -> Optional[str]:
        # Comics have no text positions; the manager handles CBZ via page locators.
        if is_cbz_book(book):
            return None
        cfi = state.current.get("cfi")
        pct = state.current.get("pct")
        epub = self._resolve_epub_filename(book)
        if cfi and epub and self.ebook_parser:
            txt = self.ebook_parser.get_text_around_cfi(epub, cfi)
            if txt:
                return txt
        if pct is not None and epub and self.ebook_parser:
            return self.ebook_parser.get_text_at_percentage(epub, pct)
        return None

    def update_progress(self, book: Book, request: UpdateProgressRequest) -> SyncResult:
        info = self._resolve_book_info(book)
        if not info:
            return SyncResult(None, False, {})

        pct = request.locator_result.percentage
        edited_at = None
        if request.current_state is not None and isinstance(request.current_state.current, dict):
            edited_at = request.current_state.current.get("service_updated_at")
        from src.utils.provider_ebook_files import mapped_ebook_selection
        selection = mapped_ebook_selection(book, info["id"])
        if selection:
            info = dict(info, bridgeEbookFilename=selection["ebook_filename"], bridgeEbookFileId=selection["ebook_file_id"])
        success = self.client.update_ebook_progress(info, pct, request.locator_result, edited_at=edited_at)
        pop_outcome = getattr(self.client, "pop_last_ebook_write_outcome", None)
        outcome = pop_outcome() if callable(pop_outcome) else None
        if not isinstance(outcome, dict):
            outcome = None

        if not success and outcome and outcome.get("status") == "superseded":
            # Policy skip: keep stored State at its pre-race baseline without
            # queuing a stale-leader retry or stamping write-back provenance, so
            # the next cycle detects BookOrbit's newer position and propagates it.
            return SyncResult(None, True, {}, skipped=True)

        if success:
            try:
                from src.services.write_tracker import record_write
                record_write("BookOrbit", book.abs_id, pct)
            except ImportError:
                pass

        updated_state: dict = {"pct": pct}
        if request.locator_result and request.locator_result.cfi:
            updated_state["cfi"] = request.locator_result.cfi
        effective_ts = outcome.get("service_updated_at") if (success and outcome) else None
        if effective_ts is None and success:
            effective_ts = parse_service_timestamp(edited_at)
        if effective_ts is not None:
            updated_state["service_updated_at"] = effective_ts
        return SyncResult(pct, success, updated_state)
