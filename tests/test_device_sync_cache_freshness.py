"""Tests for KOReaderDeviceSyncService cache freshness and fallback behavior.

Covers _hosted_cache_expired and _resolve_source_path cache TTL logic:
- Fresh cached copy served without download
- Expired cached copy triggers revalidation
- Zero/negative TTL means never expire
- Malformed TTL falls back to default (360 minutes)
- Failed revalidation reuses stale cached copy
- No cache and failed download returns None
"""

import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import ANY, MagicMock, patch

from src.api.api_clients import ABSClient
from src.services.koreader_device_sync_service import KOReaderDeviceSyncService
from src.utils.cache_paths import safe_cache_path
from tests._streamed_downloads import streams


class TestDeviceSyncCacheFreshness(unittest.TestCase):
    """Test cache TTL and fallback behavior in KOReaderDeviceSyncService."""

    def setUp(self):
        # Create temp directory for epub cache
        self.cache_temp_dir = tempfile.TemporaryDirectory()
        self.cache_dir = Path(self.cache_temp_dir.name)

        # Save original TTL env value
        self.original_ttl = os.environ.get("DEVICE_SYNC_EBOOK_CACHE_TTL_MINUTES")

        # Ebook parser stub that always raises FileNotFoundError
        self.ebook_parser = MagicMock()
        self.ebook_parser.resolve_book_path.side_effect = FileNotFoundError("not found")

        # BookOrbit client mock - configured and returns content by default
        self.bookorbit_client = MagicMock()
        self.bookorbit_client.is_configured.return_value = True
        self.bookorbit_client.download_ebook_to_path.side_effect = streams(b"EPUBBYTES")

        # Other clients - not configured so their download helpers fail fast
        self.abs_client = MagicMock()
        self.abs_client.is_configured.return_value = False

        self.booklore_client = MagicMock()
        self.booklore_client.is_configured.return_value = False

        self.cwa_client = MagicMock()
        self.cwa_client.is_configured.return_value = False

        self.kavita_client = MagicMock()
        self.kavita_client.is_configured.return_value = False

        # Database service mock
        self.database_service = MagicMock()

        # Construct the service
        self.service = KOReaderDeviceSyncService(
            database_service=self.database_service,
            ebook_parser=self.ebook_parser,
            abs_client=self.abs_client,
            booklore_client=self.booklore_client,
            cwa_client=self.cwa_client,
            kavita_client=self.kavita_client,
            epub_cache_dir=self.cache_dir,
            bookorbit_client=self.bookorbit_client,
        )

        # Book stub with bookorbit source
        self.book = SimpleNamespace(
            ebook_source="bookorbit",
            ebook_source_id="42",
            abs_id="book-1",
            abs_title="Test Book",
            sync_mode="ebook_only",
        )

    def tearDown(self):
        # Restore original TTL env value exactly
        if self.original_ttl is None:
            os.environ.pop("DEVICE_SYNC_EBOOK_CACHE_TTL_MINUTES", None)
        else:
            os.environ["DEVICE_SYNC_EBOOK_CACHE_TTL_MINUTES"] = self.original_ttl

        self.cache_temp_dir.cleanup()

    def _write_cache_file(self, source_filename: str, content: bytes = b"CACHED_EPUB") -> Path:
        """Write a cache file using the same path logic as the service."""
        cache_path = safe_cache_path(self.cache_dir, source_filename)
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_bytes(content)
        return cache_path

    def _backdate_mtime(self, path: Path, seconds_ago: float) -> None:
        """Set the file's mtime to `seconds_ago` seconds in the past."""
        past = time.time() - seconds_ago
        os.utime(path, (past, past))

    def test_fresh_cached_copy_is_served_without_download(self):
        """TTL 360, fresh cache file -> served without download."""
        os.environ["DEVICE_SYNC_EBOOK_CACHE_TTL_MINUTES"] = "360"
        source_filename = "test-book.epub"

        cache_path = self._write_cache_file(source_filename)

        result = self.service._resolve_source_path(self.book, source_filename)

        self.assertEqual(result, cache_path)
        self.bookorbit_client.download_ebook_to_path.assert_not_called()

    def test_expired_cached_copy_triggers_revalidation(self):
        """TTL 60, cache file backdated 7200s (2h) -> revalidation triggers download."""
        os.environ["DEVICE_SYNC_EBOOK_CACHE_TTL_MINUTES"] = "60"
        source_filename = "test-book.epub"

        cache_path = self._write_cache_file(source_filename)
        self._backdate_mtime(cache_path, 7200)  # 2 hours ago, > 60 min TTL

        result = self.service._resolve_source_path(
            self.book, source_filename, allow_revalidation=True
        )

        self.assertEqual(result, cache_path)
        self.bookorbit_client.download_ebook_to_path.assert_called_once_with("42", output_path=ANY, ebook_filename=None)

    def test_device_facing_path_never_downloads_an_expired_copy(self):
        """Refreshing costs a network round trip, so it must stay off the request path.

        build_manifest runs inline on a cold cache, so allowing revalidation there
        made a reader's first sync wait on the library re-sending up to a whole
        catalogue of books (reported live as KOReader hanging on first sync).
        """
        os.environ["DEVICE_SYNC_EBOOK_CACHE_TTL_MINUTES"] = "60"
        source_filename = "test-book.epub"

        cache_path = self._write_cache_file(source_filename)
        self._backdate_mtime(cache_path, 7200)

        # Default (device-facing) call: stale bytes are fine, a stalled reader is not.
        result = self.service._resolve_source_path(self.book, source_filename)

        self.assertEqual(result, cache_path)
        self.bookorbit_client.download_ebook_to_path.assert_not_called()

    def test_first_acquisition_still_downloads_without_revalidation(self):
        """No cached copy at all must still be fetched, or the book can never ship."""
        os.environ["DEVICE_SYNC_EBOOK_CACHE_TTL_MINUTES"] = "60"

        result = self.service._resolve_source_path(self.book, "never-seen.epub")

        self.assertIsNotNone(result)
        self.bookorbit_client.download_ebook_to_path.assert_called_once_with("42", output_path=ANY, ebook_filename=None)

    def test_zero_ttl_never_expires(self):
        """TTL 0, cache file backdated 30 days -> still served, no download."""
        os.environ["DEVICE_SYNC_EBOOK_CACHE_TTL_MINUTES"] = "0"
        source_filename = "test-book.epub"

        cache_path = self._write_cache_file(source_filename)
        self._backdate_mtime(cache_path, 30 * 24 * 3600)  # 30 days ago

        result = self.service._resolve_source_path(self.book, source_filename)

        self.assertEqual(result, cache_path)
        self.bookorbit_client.download_ebook_to_path.assert_not_called()

    def test_malformed_ttl_falls_back_to_default(self):
        """TTL 'abc', fresh cache file -> served (default 360 min applies)."""
        os.environ["DEVICE_SYNC_EBOOK_CACHE_TTL_MINUTES"] = "abc"
        source_filename = "test-book.epub"

        cache_path = self._write_cache_file(source_filename)

        result = self.service._resolve_source_path(self.book, source_filename)

        self.assertEqual(result, cache_path)
        self.bookorbit_client.download_ebook_to_path.assert_not_called()

    def test_failed_revalidation_reuses_stale_copy(self):
        """TTL 60, expired cache, download fails -> stale copy returned (not None)."""
        os.environ["DEVICE_SYNC_EBOOK_CACHE_TTL_MINUTES"] = "60"
        source_filename = "test-book.epub"

        cache_path = self._write_cache_file(source_filename, content=b"OLD")
        self._backdate_mtime(cache_path, 7200)  # Expired
        self.bookorbit_client.download_ebook_to_path.side_effect = streams(None)  # Download fails

        result = self.service._resolve_source_path(
            self.book, source_filename, allow_revalidation=True
        )

        self.assertEqual(result, cache_path)
        self.assertEqual(cache_path.read_bytes(), b"OLD")
        self.bookorbit_client.download_ebook_to_path.assert_called_once()

    def test_failed_revalidation_backs_off_a_full_ttl(self):
        """A failing source must not be retried by every manifest rebuild.

        The prebuilder rebuilds every 60s, so without a backoff an unreachable or
        401ing source is re-downloaded every minute for as long as the copy stays
        expired (observed live as a CWA 401 storm with ERROR tracebacks).
        """
        os.environ["DEVICE_SYNC_EBOOK_CACHE_TTL_MINUTES"] = "60"
        source_filename = "test-book.epub"

        cache_path = self._write_cache_file(source_filename)
        self._backdate_mtime(cache_path, 7200)
        self.bookorbit_client.download_ebook_to_path.side_effect = streams(None)

        self.service._resolve_source_path(
            self.book, source_filename, allow_revalidation=True
        )

        self.assertFalse(
            self.service._hosted_cache_expired(cache_path),
            "a failed refresh must push the next attempt out by a full TTL",
        )

        # A second immediate pass therefore attempts no further download.
        self.bookorbit_client.download_ebook_to_path.reset_mock()
        self.service._resolve_source_path(
            self.book, source_filename, allow_revalidation=True
        )
        self.bookorbit_client.download_ebook_to_path.assert_not_called()

    def test_cwa_is_not_asked_for_another_providers_id(self):
        """ebook_source_id is namespaced per source and must not leak into CWA.

        Reading it unconditionally sent every BookOrbit book's id to CWA as
        /opds/download/<bookorbit id>/, which 401s or 404s forever. Observed live as
        a flood of CWA errors for books CWA has never held.
        """
        cwa_client = MagicMock()
        cwa_client.is_configured.return_value = True
        self.service.cwa_client = cwa_client

        bookorbit_book = SimpleNamespace(
            ebook_source="bookorbit", ebook_source_id="1689",
            abs_id="abs-1", abs_title="A BookOrbit Book", sync_mode="ebook_only",
        )

        self.assertFalse(
            self.service._download_from_cwa(bookorbit_book, "some-book.epub", self.cache_dir / "x.epub")
        )
        cwa_client.get_book_by_id.assert_not_called()

    def test_cwa_still_downloads_its_own_books(self):
        cwa_client = MagicMock()
        cwa_client.is_configured.return_value = True
        cwa_client.get_book_by_id.return_value = {"download_url": "http://cwa/x"}
        cwa_client.download_ebook.return_value = True
        self.service.cwa_client = cwa_client

        cwa_book = SimpleNamespace(
            ebook_source="CWA", ebook_source_id="42",
            abs_id="abs-2", abs_title="A CWA Book", sync_mode="ebook_only",
        )

        self.assertTrue(
            self.service._download_from_cwa(cwa_book, "cwa_42.epub", self.cache_dir / "y.epub")
        )
        cwa_client.get_book_by_id.assert_called_once_with("42")

    def test_cwa_filename_pattern_still_recognised(self):
        """A cwa_<id>.epub filename identifies a CWA book even without the source."""
        cwa_client = MagicMock()
        cwa_client.is_configured.return_value = True
        cwa_client.get_book_by_id.return_value = {"download_url": "http://cwa/x"}
        cwa_client.download_ebook.return_value = True
        self.service.cwa_client = cwa_client

        unknown = SimpleNamespace(
            ebook_source=None, ebook_source_id=None,
            abs_id="abs-3", abs_title="Unknown", sync_mode="ebook_only",
        )

        self.assertTrue(
            self.service._download_from_cwa(unknown, "cwa_99.epub", self.cache_dir / "z.epub")
        )
        cwa_client.get_book_by_id.assert_called_once_with("99")

    def test_abs_is_not_asked_for_an_ebook_only_books_minted_key(self):
        """Revalidating an ebook-only CWA book never sends its `ebook-<hash>` key to ABS.

        `_download_from_abs` falls back to the book's abs_id, which for an ebook-only
        book is a key BookBridge minted, not an ABS item. Every scheduled hash
        reconcile asked ABS for it, and ABS logged "Library item not found" once per
        such book before CWA served the download.
        """
        os.environ["DEVICE_SYNC_EBOOK_CACHE_TTL_MINUTES"] = "60"
        with patch.dict(os.environ, {"ABS_SERVER": "http://abs.example", "ABS_KEY": "token"}):
            abs_client = ABSClient()
            abs_client.session = MagicMock()
            self.service.abs_client = abs_client

            def write_download(_url, path):
                Path(path).write_bytes(b"NEWBYTES")
                return True

            cwa_client = MagicMock()
            cwa_client.is_configured.return_value = True
            cwa_client.get_book_by_id.return_value = {"download_url": "http://cwa/x"}
            cwa_client.download_ebook.side_effect = write_download
            self.service.cwa_client = cwa_client

            cwa_book = SimpleNamespace(
                ebook_source="CWA", ebook_source_id="371", abs_ebook_item_id=None,
                abs_id="ebook-0123456789abcdef", abs_title="A CWA Book", sync_mode="ebook_only",
            )
            cache_path = self._write_cache_file("cwa_371.epub", content=b"OLD")
            self._backdate_mtime(cache_path, 7200)

            result = self.service._resolve_source_path(
                cwa_book, "cwa_371.epub", allow_revalidation=True
            )

        self.assertEqual(result, cache_path)
        self.assertEqual(cache_path.read_bytes(), b"NEWBYTES")
        abs_client.session.get.assert_not_called()
        cwa_client.get_book_by_id.assert_called_once_with("371")

    def test_abs_ebook_files_refuses_minted_keys_without_a_request(self):
        with patch.dict(os.environ, {"ABS_SERVER": "http://abs.example", "ABS_KEY": "token"}):
            abs_client = ABSClient()
            abs_client.session = MagicMock()
            for key in ("ebook-0123456789abcdef", "ebook:storyteller-1", "booklore:5", "bookorbit:7"):
                self.assertEqual(abs_client.get_ebook_files(key), [], key)
                self.assertEqual(abs_client.get_ebook_files(key, strict=True), [], key)
        abs_client.session.get.assert_not_called()

    def test_destructive_download_cannot_clobber_the_cached_copy(self):
        """A download helper that deletes the path it is given must not lose the cache.

        The helpers write straight to the path handed to them, and a failure can leave
        it truncated or removed (observed live: CWA streamed a 401 over the cache file
        and deleted it). Revalidation must therefore download into a temp sibling and
        keep the previous copy intact when the refresh fails.
        """
        os.environ["DEVICE_SYNC_EBOOK_CACHE_TTL_MINUTES"] = "60"
        source_filename = "test-book.epub"

        cache_path = self._write_cache_file(source_filename, content=b"GOOD")
        self._backdate_mtime(cache_path, 7200)

        def destructive_download(book_id, ebook_filename, output_path):
            # Simulate a helper that truncates/removes its target then fails.
            for candidate in self.cache_dir.iterdir():
                if candidate.name.endswith(".refresh"):
                    candidate.unlink()
            return False

        self.bookorbit_client.download_ebook_to_path.side_effect = destructive_download

        result = self.service._resolve_source_path(
            self.book, source_filename, allow_revalidation=True
        )

        self.assertEqual(result, cache_path)
        self.assertTrue(cache_path.exists(), "cached copy must survive a failed refresh")
        self.assertEqual(cache_path.read_bytes(), b"GOOD")

    def test_unchanged_revalidation_keeps_the_cached_file_untouched(self):
        """Identical bytes must not rewrite the copy: its mtime keys the parse and cover caches.

        Live, a 193 MB book was swapped in unchanged every 6 hours and then re-parsed
        for ~12 s by the next sync cycle.
        """
        os.environ["DEVICE_SYNC_EBOOK_CACHE_TTL_MINUTES"] = "60"
        source_filename = "test-book.epub"
        cache_path = self._write_cache_file(source_filename, content=b"EPUBBYTES")
        self._backdate_mtime(cache_path, 7200)
        before = cache_path.stat()

        result = self.service._resolve_source_path(self.book, source_filename, allow_revalidation=True)

        self.assertEqual(result, cache_path)
        after = cache_path.stat()
        self.assertEqual((after.st_mtime_ns, after.st_ino), (before.st_mtime_ns, before.st_ino))
        self.assertFalse(self.service._hosted_cache_expired(cache_path))
        self.assertEqual([p.name for p in self.cache_dir.iterdir() if p.name.endswith(".refresh")], [])

    def test_failed_revalidation_does_not_touch_the_cached_file(self):
        os.environ["DEVICE_SYNC_EBOOK_CACHE_TTL_MINUTES"] = "60"
        source_filename = "test-book.epub"
        cache_path = self._write_cache_file(source_filename)
        self._backdate_mtime(cache_path, 7200)
        before = cache_path.stat().st_mtime_ns
        self.bookorbit_client.download_ebook_to_path.side_effect = streams(None)

        self.service._resolve_source_path(self.book, source_filename, allow_revalidation=True)

        self.assertEqual(cache_path.stat().st_mtime_ns, before)
        self.assertFalse(self.service._hosted_cache_expired(cache_path))

    def test_recorded_check_survives_a_restart(self):
        """The check is on disk, so a restart does not re-download every cached book."""
        os.environ["DEVICE_SYNC_EBOOK_CACHE_TTL_MINUTES"] = "60"
        source_filename = "test-book.epub"
        cache_path = self._write_cache_file(source_filename, content=b"EPUBBYTES")
        self._backdate_mtime(cache_path, 7200)
        before = cache_path.stat().st_mtime_ns
        self.service._resolve_source_path(self.book, source_filename, allow_revalidation=True)
        # The marker, not the ebook's own mtime, carries the check across the restart.
        self.assertEqual(cache_path.stat().st_mtime_ns, before)
        self.assertTrue(self.service._checked_marker(cache_path).is_file())

        restarted = KOReaderDeviceSyncService(
            database_service=self.database_service, ebook_parser=self.ebook_parser,
            abs_client=self.abs_client, booklore_client=self.booklore_client,
            cwa_client=self.cwa_client, kavita_client=self.kavita_client,
            epub_cache_dir=self.cache_dir, bookorbit_client=self.bookorbit_client,
        )
        self.bookorbit_client.download_ebook_to_path.reset_mock()
        restarted._resolve_source_path(self.book, source_filename, allow_revalidation=True)
        self.bookorbit_client.download_ebook_to_path.assert_not_called()

    def test_successful_revalidation_swaps_in_new_bytes(self):
        """A successful refresh replaces the cached copy atomically and leaves no temp."""
        os.environ["DEVICE_SYNC_EBOOK_CACHE_TTL_MINUTES"] = "60"
        source_filename = "test-book.epub"

        cache_path = self._write_cache_file(source_filename, content=b"OLD")
        self._backdate_mtime(cache_path, 7200)
        self.bookorbit_client.download_ebook_to_path.side_effect = streams(b"NEWBYTES")

        result = self.service._resolve_source_path(
            self.book, source_filename, allow_revalidation=True
        )

        self.assertEqual(result, cache_path)
        self.assertEqual(cache_path.read_bytes(), b"NEWBYTES")
        leftovers = [p.name for p in self.cache_dir.iterdir() if p.name.endswith(".refresh")]
        self.assertEqual(leftovers, [], "revalidation temp file must not be left behind")

    def test_no_cache_and_failed_download_returns_none(self):
        """No cache file, download fails -> returns None."""
        os.environ["DEVICE_SYNC_EBOOK_CACHE_TTL_MINUTES"] = "60"
        source_filename = "test-book.epub"
        self.bookorbit_client.download_ebook_to_path.side_effect = streams(None)

        result = self.service._resolve_source_path(self.book, source_filename)

        self.assertIsNone(result)
        self.bookorbit_client.download_ebook_to_path.assert_called_once_with("42", output_path=ANY, ebook_filename=None)

    def test_resolver_returning_cached_copy_does_not_bypass_ttl(self):
        """A resolver that hands back the cache copy must not skip revalidation.

        EbookParser.resolve_book_path falls back to the epub cache directory for
        ordinary filenames, so it "resolves" hosted books to their cached copy. If
        that counted as a real library file, the TTL branch would be unreachable for
        exactly the hosted books it exists to refresh (caught in live verification).
        """
        os.environ["DEVICE_SYNC_EBOOK_CACHE_TTL_MINUTES"] = "60"
        source_filename = "test-book.epub"

        cache_path = self._write_cache_file(source_filename)
        self._backdate_mtime(cache_path, 7200)

        # Resolver succeeds, returning the cached copy itself.
        self.ebook_parser.resolve_book_path.side_effect = None
        self.ebook_parser.resolve_book_path.return_value = str(cache_path)

        result = self.service._resolve_source_path(
            self.book, source_filename, allow_revalidation=True
        )

        self.assertEqual(result, cache_path)
        self.bookorbit_client.download_ebook_to_path.assert_called_once_with("42", output_path=ANY, ebook_filename=None)

    def test_real_library_file_wins_and_skips_cache_logic(self):
        """A genuine library file outside the cache dir short-circuits, as before."""
        os.environ["DEVICE_SYNC_EBOOK_CACHE_TTL_MINUTES"] = "60"
        source_filename = "test-book.epub"

        # An expired cached copy exists, but the real library file must win.
        cache_path = self._write_cache_file(source_filename)
        self._backdate_mtime(cache_path, 7200)

        library_dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, library_dir, True)
        library_file = library_dir / source_filename
        library_file.write_bytes(b"LIBRARY_COPY")

        self.ebook_parser.resolve_book_path.side_effect = None
        self.ebook_parser.resolve_book_path.return_value = str(library_file)

        result = self.service._resolve_source_path(self.book, source_filename)

        self.assertEqual(result, library_file)
        self.bookorbit_client.download_ebook_to_path.assert_not_called()


if __name__ == "__main__":
    unittest.main()