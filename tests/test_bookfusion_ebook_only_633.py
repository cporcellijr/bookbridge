"""#633: a BookFusion ebook could not be added without an audiobook.

Reported (7.14.0, Discover -> "No audiobook (ebook only)" -> BookFusion copy
-> Match All):

    ⚠️ Add Book (ebook-only) skipped '<title>': BookFusion links require an audio mapping

The refusal dates from BookFusion's first, progress-only integration. BookFusion
links now download the book's EPUB into the epub cache and hash it like any
other ebook source, so an ebook-only mapping works the same way.
"""
import logging
import unittest
from unittest.mock import patch

import src.web_server as web_server
import tests.test_match_paths_regression as match_paths

_CACHED = "bookfusion_bf-77.epub"


class TestBookFusionEbookOnly(unittest.TestCase):
    # Module import, not the class: importing the class would re-collect its tests here.
    setUp = match_paths.TestMatchPathsRegression.setUp
    tearDown = match_paths.TestMatchPathsRegression.tearDown

    def _saved_book(self):
        db = self.mock_container.mock_database_service
        db.save_book.assert_called_once()
        return db.save_book.call_args.args[0]

    def _assert_bookfusion_ebook_only(self, book):
        self.assertEqual(book.ebook_source, "BookFusion")
        self.assertEqual(book.ebook_source_id, "bf-77")
        self.assertEqual(book.ebook_filename, _CACHED)
        self.assertEqual(book.original_ebook_filename, _CACHED)
        self.assertEqual(book.kosync_doc_id, "hash-bf-77")
        self.assertEqual(book.sync_mode, "ebook_only")
        link = self.mock_container.mock_database_service.set_user_bookfusion_link
        link.assert_called_once()
        self.assertEqual(link.call_args.args[1:3], (book.abs_id, "bf-77"))

    @patch("src.web_server.get_kosync_id_for_ebook", return_value="hash-bf-77")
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

    @patch("src.web_server.get_kosync_id_for_ebook", return_value="hash-bf-77")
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

    @patch("src.web_server.get_kosync_id_for_ebook", return_value="hash-bf-77")
    @patch("src.web_server._ensure_bookfusion_ebook_cached", return_value=_CACHED)
    def test_second_reader_joining_the_shared_book_gets_their_own_link(self, _cache, _hash):
        from src.db.models import Book

        db = self.mock_container.mock_database_service
        db.get_book_by_kosync_id.return_value = Book(
            abs_id="ebook-hash-bf-77", abs_title="Example Book", sync_mode="ebook_only",
            ebook_filename=_CACHED, ebook_source="BookFusion", ebook_source_id="bf-77",
            kosync_doc_id="hash-bf-77",
        )
        token = web_server.set_current_user_id(2)
        try:
            with patch("src.web_server._existing_mapping_access", return_value="join"):
                saved = web_server._create_ebook_only_mapping_from_queue_item({
                    "abs_title": "Example Book", "ebook_source": "BookFusion", "ebook_source_id": "bf-77",
                })
        finally:
            web_server.reset_current_user_id(token)
        self.assertEqual(saved.abs_id, "ebook-hash-bf-77")
        db.save_book.assert_not_called()
        db.set_user_bookfusion_link.assert_called_once()
        self.assertEqual(db.set_user_bookfusion_link.call_args.args[:3], (2, "ebook-hash-bf-77", "bf-77"))

    @patch("src.web_server.get_kosync_id_for_ebook", return_value="hash-bf-77")
    @patch("src.web_server._ensure_bookfusion_ebook_cached", return_value=None)
    def test_download_failure_saves_nothing(self, _cache, _hash):
        token = web_server.set_current_user_id(1)
        try:
            saved = web_server._create_ebook_only_mapping_from_queue_item({
                "abs_title": "Example Book",
                "ebook_source": "BookFusion",
                "ebook_source_id": "bf-77",
            })
        finally:
            web_server.reset_current_user_id(token)
        self.assertIsNone(saved)
        self.mock_container.mock_database_service.save_book.assert_not_called()
        self.mock_container.mock_database_service.set_user_bookfusion_link.assert_not_called()


if __name__ == "__main__":
    unittest.main()
