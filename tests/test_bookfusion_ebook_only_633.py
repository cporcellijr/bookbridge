"""#633: a BookFusion ebook could not be added without an audiobook.

Reported (7.14.0, Discover -> "No audiobook (ebook only)" -> BookFusion copy
-> Match All):

    ⚠️ Add Book (ebook-only) skipped '<title>': BookFusion links require an audio mapping

The refusal dates from BookFusion's first, progress-only integration. BookFusion
links now download the book's EPUB into the epub cache and hash it like any
other ebook source, so an ebook-only mapping works the same way.
"""
import io
import logging
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import src.web_server as web_server
import tests.test_match_paths_regression as match_paths

_CACHED = "bookfusion_bf-77.epub"
_NOT_BY_FILENAME = AssertionError("BookFusion must hash its cached copy, not a file found by name")


def _epub_bytes() -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("mimetype", "application/epub+zip")
        archive.writestr("OEBPS/c1.xhtml", "<html><body><p>Text</p></body></html>")
    return buffer.getvalue()


class TestBookFusionEbookOnly(unittest.TestCase):
    # Module import, not the class: importing the class would re-collect its tests here.
    tearDown = match_paths.TestMatchPathsRegression.tearDown

    def setUp(self):
        match_paths.TestMatchPathsRegression.setUp(self)
        self.db = self.mock_container.mock_database_service
        self.db.get_user_bookfusion_link_by_bookfusion_id.return_value = None
        self.mock_container.mock_ebook_parser.get_kosync_id.return_value = "hash-bf-77"

    def _saved_book(self):
        self.db.save_book.assert_called_once()
        return self.db.save_book.call_args.args[0]

    def _assert_bookfusion_ebook_only(self, book):
        self.assertEqual(book.ebook_source, "BookFusion")
        self.assertEqual(book.ebook_source_id, "bf-77")
        self.assertEqual(book.ebook_filename, _CACHED)
        self.assertEqual(book.original_ebook_filename, _CACHED)
        self.assertEqual(book.kosync_doc_id, "hash-bf-77")
        self.assertEqual(book.sync_mode, "ebook_only")
        self.mock_container.mock_ebook_parser.get_kosync_id.assert_called_with(Path(self.temp_dir) / _CACHED)
        link = self.db.set_user_bookfusion_link
        link.assert_called_once()
        self.assertEqual(link.call_args.args[1:3], (book.abs_id, "bf-77"))

    def _upsert_as(self, user_id, bookfusion_id="bf-77"):
        token = web_server.set_current_user_id(user_id)
        try:
            return web_server._upsert_storyteller_mapping(
                mode_hint="ebook_only_create", abs_title="Example Book",
                ebook_source="BookFusion", ebook_source_id=bookfusion_id,
            )
        finally:
            web_server.reset_current_user_id(token)

    def _shared_row(self):
        from src.db.models import Book

        return Book(
            abs_id="ebook-hash-bf-77", abs_title="Example Book", sync_mode="ebook_only",
            ebook_filename=_CACHED, ebook_source="BookFusion", ebook_source_id="bf-77",
            kosync_doc_id="hash-bf-77",
        )

    @patch("src.web_server.get_kosync_id_for_ebook", side_effect=_NOT_BY_FILENAME)
    @patch("src.web_server._ensure_bookfusion_ebook_cached", return_value=_CACHED)
    def test_match_all_queue_item_creates_the_ebook_only_mapping(self, cache, _hash):
        token = web_server.set_current_user_id(1)
        try:
            with self.assertLogs(web_server.logger.name, level=logging.INFO) as logs:
                saved = web_server._create_ebook_only_mapping_from_queue_item({
                    "abs_title": "Example Book - Example Author",
                    "ebook_source": "BookFusion",
                    "ebook_source_id": "bf-77",
                    # Discover puts the display title here, not a file name.
                    "ebook_filename": "Example Book",
                })
        finally:
            web_server.reset_current_user_id(token)
        self.assertNotIn("BookFusion links require an audio mapping", "\n".join(logs.output))
        cache.assert_called_once_with("bf-77")
        self.assertIsNotNone(saved)
        self._assert_bookfusion_ebook_only(self._saved_book())

    @patch("src.web_server.get_kosync_id_for_ebook", side_effect=_NOT_BY_FILENAME)
    @patch("src.web_server._ensure_bookfusion_ebook_cached", return_value=_CACHED)
    def test_match_page_without_audiobook_creates_the_ebook_only_mapping(self, _cache, _hash):
        self.app.config["LOGIN_DISABLED"] = True
        result = self.client.post("/match", data={
            "ebook_source": "BookFusion",
            "ebook_source_id": "bf-77",
            "ebook_display_name": "Example Book",
        })
        self.assertEqual(result.status_code, 302, result.get_data(as_text=True))
        self._assert_bookfusion_ebook_only(self._saved_book())

    @patch("src.web_server._ensure_bookfusion_ebook_cached", return_value=_CACHED)
    def test_second_reader_joining_the_shared_book_gets_their_own_link(self, _cache):
        self.db.get_book_by_kosync_id.return_value = self._shared_row()
        with patch("src.web_server._existing_mapping_access", return_value="join"):
            saved, _message, _code = self._upsert_as(2)
        self.assertEqual(saved.abs_id, "ebook-hash-bf-77")
        self.db.save_book.assert_not_called()
        self.db.set_user_bookfusion_link.assert_called_once()
        self.assertEqual(self.db.set_user_bookfusion_link.call_args.args[:3], (2, "ebook-hash-bf-77", "bf-77"))

    @patch("src.web_server._ensure_bookfusion_ebook_cached", return_value="bookfusion_bf-88.epub")
    def test_second_reader_with_their_own_bookfusion_copy_of_the_same_file_joins(self, _cache):
        """Each reader's BookFusion library gives the same upload a different id."""
        self.db.get_book_by_kosync_id.return_value = self._shared_row()
        with patch("src.web.book_access._acting_user_may_modify_book", return_value=False):
            saved, message, code = self._upsert_as(2, "bf-88")
        self.assertIsNotNone(saved, (message, code))
        self.assertEqual(saved.abs_id, "ebook-hash-bf-77")
        self.db.save_book.assert_not_called()
        self.assertEqual(self.db.set_user_bookfusion_link.call_args.args[:3], (2, "ebook-hash-bf-77", "bf-88"))

    @patch("src.web_server._ensure_bookfusion_ebook_cached", return_value=_CACHED)
    def test_bookfusion_book_already_linked_elsewhere_is_a_conflict(self, _cache):
        self.db.get_user_bookfusion_link_by_bookfusion_id.return_value = {
            "abs_id": "audio-edition", "bookfusion_id": "bf-77",
        }
        saved, _message, code = self._upsert_as(1)
        self.assertIsNone(saved)
        self.assertEqual(code, 409)
        self.db.get_user_bookfusion_link_by_bookfusion_id.assert_called_once_with(1, "bf-77")
        self.db.save_book.assert_not_called()
        self.db.set_user_bookfusion_link.assert_not_called()

    @patch("src.web_server._ensure_bookfusion_ebook_cached", return_value=None)
    def test_download_failure_saves_nothing(self, cache):
        saved, _message, code = self._upsert_as(1)
        cache.assert_called_once_with("bf-77")
        self.assertIsNone(saved)
        self.assertEqual(code, 502)
        self.db.save_book.assert_not_called()
        self.db.set_user_bookfusion_link.assert_not_called()


class TestBookFusionEpubCache(unittest.TestCase):
    tearDown = match_paths.TestMatchPathsRegression.tearDown

    def setUp(self):
        match_paths.TestMatchPathsRegression.setUp(self)
        self.bookfusion = MagicMock()
        self.bookfusion.is_configured.return_value = True
        self.bookfusion.get_download_url.return_value = "https://example.invalid/signed"
        patcher = patch("src.web_server.uc", return_value=SimpleNamespace(bookfusion_client=self.bookfusion))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.cached = Path(self.temp_dir) / _CACHED

    def test_shared_cached_copy_needs_this_readers_access(self):
        self.cached.write_bytes(_epub_bytes())
        self.bookfusion.get_download_url.return_value = None
        self.assertIsNone(web_server._ensure_bookfusion_ebook_cached("bf-77"))
        self.bookfusion.get_download_url.assert_called_once_with("bf-77")
        self.bookfusion.download_book.assert_not_called()

    def test_shared_cached_copy_is_reused_for_a_reader_with_access(self):
        self.cached.write_bytes(_epub_bytes())
        self.assertEqual(web_server._ensure_bookfusion_ebook_cached("bf-77"), _CACHED)
        self.bookfusion.download_book.assert_not_called()

    def test_unconfigured_reader_gets_nothing_even_when_cached(self):
        self.cached.write_bytes(_epub_bytes())
        self.bookfusion.is_configured.return_value = False
        self.assertIsNone(web_server._ensure_bookfusion_ebook_cached("bf-77"))

    def test_html_download_is_not_cached(self):
        self.bookfusion.download_book.return_value = b"<html><body>Sign in</body></html>"
        self.assertIsNone(web_server._ensure_bookfusion_ebook_cached("bf-77"))
        self.assertEqual(list(Path(self.temp_dir).glob("*bookfusion*")), [])

    def test_earlier_non_epub_cache_file_is_replaced(self):
        self.cached.write_bytes(b"<html>stale</html>")
        self.bookfusion.download_book.return_value = _epub_bytes()
        self.assertEqual(web_server._ensure_bookfusion_ebook_cached("bf-77"), _CACHED)
        self.assertTrue(zipfile.is_zipfile(self.cached))
        self.assertEqual(list(Path(self.temp_dir).glob(".*.part")), [])


if __name__ == "__main__":
    unittest.main()
