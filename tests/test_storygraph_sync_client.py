import unittest
from unittest.mock import Mock

from src.db.models import StorygraphDetails
from src.sync_clients.storygraph_sync_client import StorygraphSyncClient
from src.sync_clients.sync_client_interface import UpdateProgressRequest, LocatorResult


class _Book:
    def __init__(self, abs_id="a1", abs_title="Title"):
        self.abs_id = abs_id
        self.abs_title = abs_title


class TestStorygraphSyncClient(unittest.TestCase):
    def setUp(self):
        self.client = Mock()
        self.client.is_configured.return_value = True
        self.client.resolve_book.return_value = {"book_id": "sg-1"}
        self.client.update_status.return_value = True
        self.client.update_progress.return_value = True
        self.client.find_shelved_edition.return_value = None

        self.abs_client = Mock()
        self.abs_client.get_item_details.return_value = {
            "media": {"metadata": {"title": "Title", "authorName": "Author", "isbn": "123"}}
        }
        self.database_service = Mock()
        self.database_service.get_storygraph_details.return_value = None

        self.sync = StorygraphSyncClient(
            self.client,
            ebook_parser=Mock(),
            abs_client=self.abs_client,
            database_service=self.database_service,
        )

    def _post_without_add_on_link(self, percentage, status):
        self.client.adds_on_link.return_value = False
        self.client.get_reading_status.return_value = status
        return self.sync.update_progress(
            _Book(), UpdateProgressRequest(locator_result=LocatorResult(percentage=percentage)))

    def test_add_on_link_off_skips_an_unlisted_book_at_the_start(self):
        result = self._post_without_add_on_link(0.02, (True, None))
        self.assertEqual((result.success, result.skipped), (True, True))
        self.client.update_status.assert_not_called()
        self.client.update_progress.assert_not_called()

    def test_add_on_link_off_reports_an_unreadable_status_as_a_failure(self):
        result = self._post_without_add_on_link(0.01, (False, None))
        self.assertEqual((result.success, result.skipped), (False, False))
        self.client.update_status.assert_not_called()

    def test_add_on_link_off_still_updates_a_listed_book_at_the_start(self):
        result = self._post_without_add_on_link(0.01, (True, 2))
        self.assertTrue(result.success)
        self.client.update_progress.assert_called_once_with("sg-1", 0.01)

    def test_add_on_link_off_posts_real_progress_as_currently_reading(self):
        self._post_without_add_on_link(0.5, (True, None))
        self.client.update_status.assert_called_once_with("sg-1", 2)

    def test_update_progress_resolves_and_updates(self):
        book = _Book()
        req = UpdateProgressRequest(locator_result=LocatorResult(percentage=0.5))

        result = self.sync.update_progress(book, req)

        self.assertTrue(result.success)
        self.client.resolve_book.assert_called_once()
        self.client.update_status.assert_called_once()
        self.client.update_progress.assert_called_once_with("sg-1", 0.5)

    def test_update_progress_uses_saved_storygraph_link(self):
        self.database_service.get_storygraph_details.return_value = StorygraphDetails(
            abs_id="a1",
            storygraph_book_id="linked-sg-1",
            storygraph_url="https://app.thestorygraph.com/books/linked-sg-1",
            matched_by="manual",
        )
        book = _Book()
        req = UpdateProgressRequest(locator_result=LocatorResult(percentage=0.5))

        result = self.sync.update_progress(book, req)

        self.assertTrue(result.success)
        self.client.resolve_book.assert_not_called()
        self.client.update_status.assert_called_once_with("linked-sg-1", 2)
        self.client.update_progress.assert_called_once_with("linked-sg-1", 0.5)

    def test_update_progress_prefers_saved_edition_id(self):
        self.database_service.get_storygraph_details.return_value = StorygraphDetails(
            abs_id="a1",
            storygraph_book_id="linked-sg-1",
            storygraph_edition_id="linked-ed-1",
            storygraph_url="https://app.thestorygraph.com/books/linked-sg-1",
            matched_by="manual",
        )
        book = _Book()
        req = UpdateProgressRequest(locator_result=LocatorResult(percentage=0.75))

        result = self.sync.update_progress(book, req)

        self.assertTrue(result.success)
        self.client.resolve_book.assert_not_called()
        self.client.update_status.assert_called_once_with("linked-ed-1", 2)
        self.client.update_progress.assert_called_once_with("linked-ed-1", 0.75)

    def _edition(self, ed_id, pages, is_audio=False):
        return {"id": ed_id, "book_id": ed_id, "title": "Title", "format": "Paperback",
                "pages": pages, "language": "English", "is_audio": is_audio}

    def test_automatch_skips_placeholder_page_counts(self):
        """#645: an edition listing "1 page" is a placeholder or a disc count, not a book."""
        self.client.get_book_editions.return_value = [
            self._edition("ed-tiny", 1), self._edition("ed-real", 532),
        ]
        self.client.switch_edition.return_value = True
        self.sync._automatch_storygraph(_Book())
        saved = self.database_service.save_storygraph_details.call_args.args[0]
        self.assertEqual((saved.storygraph_edition_id, saved.storygraph_pages), ("ed-real", 532))

    def test_automatch_still_links_a_book_whose_editions_are_all_short(self):
        self.client.get_book_editions.return_value = [
            self._edition("ed-audio", 0, is_audio=True), self._edition("ed-short", 12),
        ]
        self.client.switch_edition.return_value = True
        self.sync._automatch_storygraph(_Book())
        saved = self.database_service.save_storygraph_details.call_args.args[0]
        self.assertEqual((saved.storygraph_edition_id, saved.storygraph_pages), ("ed-short", 12))

    def test_automatch_storygraph_saves_selected_edition(self):
        self.database_service.get_storygraph_details.return_value = None
        self.client.resolve_book.return_value = {"book_id": "sg-1"}
        self.client.get_book_editions.return_value = [
            {
                "id": "ed-1",
                "book_id": "ed-1",
                "title": "Paperback Edition",
                "format": "Paperback",
                "pages": 320,
                "language": "English",
                "is_audio": False,
            },
            {
                "id": "ed-2",
                "book_id": "ed-2",
                "title": "Audiobook Edition",
                "format": "Audiobook",
                "pages": 0,
                "language": "English",
                "is_audio": True,
            },
        ]
        self.client.switch_edition.return_value = True

        book = _Book()
        self.sync._automatch_storygraph(book)

        saved_details = self.database_service.save_storygraph_details.call_args.args[0]
        self.assertEqual(saved_details.storygraph_book_id, "sg-1")
        self.assertEqual(saved_details.storygraph_edition_id, "ed-1")
        self.assertEqual(saved_details.storygraph_pages, 320)
        self.assertEqual(saved_details.matched_by, "automatch")
        self.client.switch_edition.assert_called_once_with("sg-1", "ed-1")
        self.client.add_to_read_if_untracked.assert_called_once_with("ed-1")
        self.client.update_status.assert_not_called()

    def test_automatch_links_the_edition_already_on_your_lists(self):
        editions = [
            {"id": "ed-1", "book_id": "ed-1", "format": "Paperback", "pages": 320, "is_audio": False,
             "status_id": None},
            {"id": "ed-yours", "book_id": "ed-yours", "format": "Hardcover", "pages": 604, "is_audio": False,
             "status_id": 3},
        ]
        self.client.resolve_book.return_value = {"book_id": "sg-1"}
        self.client.get_book_editions.return_value = editions
        self.client.find_shelved_edition.return_value = editions[1]

        self.sync._automatch_storygraph(_Book())

        saved_details = self.database_service.save_storygraph_details.call_args.args[0]
        self.assertEqual(saved_details.storygraph_book_id, "sg-1")
        self.assertEqual(saved_details.storygraph_edition_id, "ed-yours")
        self.assertEqual(saved_details.storygraph_pages, 604)
        self.client.find_shelved_edition.assert_called_once_with("sg-1", first_page=editions)
        self.client.switch_edition.assert_not_called()  # nothing to move: it's already yours
        self.client.update_status.assert_not_called()  # and it isn't moved back to To Read
        self.client.add_to_read_if_untracked.assert_not_called()


if __name__ == "__main__":
    unittest.main(verbosity=2)
