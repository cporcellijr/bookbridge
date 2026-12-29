#!/usr/bin/env python3
"""
Unit tests for HardcoverSyncClient to verify auto-matching and progress sync functionality.
"""

import sys
import tempfile
import unittest
import os
from functools import partial
from pathlib import Path
from unittest.mock import Mock, patch

# Add project root to path
sys.path.insert(0, str(Path(__file__).parent.parent))

from src.api.hardcover_client import HardcoverClient, HardcoverRateLimitError
from src.sync_clients.hardcover_sync_client import HardcoverSyncClient
from src.sync_clients.sync_client_interface import UpdateProgressRequest, LocatorResult
from src.db.models import Book, HardcoverDetails
from src.db.database_service import DatabaseService
from src.utils.user_config import _ALLOW_GLOBAL_FALLBACK_KEY


class TestHardcoverSyncClient(unittest.TestCase):
    """Test suite for HardcoverSyncClient auto-matching and progress sync."""

    def setUp(self):
        """Set up test environment before each test."""
        # Create temporary directory for test database
        self.temp_dir = tempfile.mkdtemp()
        self.test_db_path = str(Path(self.temp_dir) / 'test_hardcover.db')

        # Create real database service for testing
        self.database_service = DatabaseService(self.test_db_path)

        # Create mock clients
        self.mock_hardcover_client = Mock()
        self.mock_abs_client = Mock()
        self.mock_ebook_parser = Mock()
        self.mock_booklore_client = Mock()

        # Configure hardcover client mock
        self.mock_hardcover_client.is_configured.return_value = True
        self.mock_hardcover_client.get_user_book.return_value = None
        self.mock_hardcover_client.get_or_add_user_book.side_effect = partial(
            HardcoverClient.get_or_add_user_book, self.mock_hardcover_client
        )
        self.mock_hardcover_client.get_latest_read.return_value = None

        # Create HardcoverSyncClient instance
        self.hardcover_sync_client = HardcoverSyncClient(
            hardcover_client=self.mock_hardcover_client,
            ebook_parser=self.mock_ebook_parser,
            abs_client=self.mock_abs_client,
            database_service=self.database_service,
            booklore_client=self.mock_booklore_client
        )

        # Create test book
        self.test_book = Book(
            abs_id='test-hardcover-book',
            abs_title='Test Hardcover Book',
            ebook_filename='test-hardcover.epub',
            status='active',
            duration=7200.0  # 2 hours
        )
        self.database_service.save_book(self.test_book)

    def tearDown(self):
        """Clean up after each test."""
        import shutil
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_basic_interface_compliance(self):
        """Test that HardcoverSyncClient implements the required interface correctly."""
        # Test basic methods exist
        self.assertTrue(hasattr(self.hardcover_sync_client, 'is_configured'))
        self.assertTrue(hasattr(self.hardcover_sync_client, 'can_be_leader'))
        self.assertTrue(hasattr(self.hardcover_sync_client, 'get_service_state'))
        self.assertTrue(hasattr(self.hardcover_sync_client, 'update_progress'))

        # Test basic behavior
        self.assertTrue(self.hardcover_sync_client.is_configured())
        self.assertFalse(self.hardcover_sync_client.can_be_leader())
        self.assertIsNone(self.hardcover_sync_client.get_service_state(self.test_book, None))

    def test_automatch_successful_isbn_search(self):
        """Test successful auto-matching by ISBN with API calls verification."""
        # Mock ABS item details with ISBN
        mock_abs_item = {
            'media': {
                'metadata': {
                    'title': 'Test ISBN Book',
                    'authorName': 'Test Author',
                    'isbn': '9781234567890'
                }
            }
        }
        self.mock_abs_client.get_item_details.return_value = mock_abs_item

        # Mock Hardcover search success
        self.mock_hardcover_client.search_by_isbn.return_value = {
            'book_id': '12345',
            'edition_id': '67890',
            'pages': 300,
            'title': 'Test ISBN Book'
        }

        # Mock user book for progress update
        mock_user_book = {'id': 'test-user-book', 'status_id': 1, 'page_number': 10}
        self.mock_hardcover_client.get_user_book.return_value = mock_user_book

        # Create update request to trigger auto-matching
        update_request = UpdateProgressRequest(
            locator_result=LocatorResult(percentage=0.5)
        )

        # Execute update_progress which should trigger auto-matching
        result = self.hardcover_sync_client.update_progress(self.test_book, update_request)

        # Verify the API calls were made correctly
        self.mock_abs_client.get_item_details.assert_called_once_with('test-hardcover-book')
        self.mock_hardcover_client.search_by_isbn.assert_called_once_with('9781234567890')

        # This book is already on the shelf. The only status write is promotion.
        self.mock_hardcover_client.update_status.assert_called_once_with('12345', 2, '67890')

        # Verify hardcover details were saved to database
        saved_details = self.database_service.get_hardcover_details('test-hardcover-book')
        self.assertIsNotNone(saved_details)
        self.assertEqual(saved_details.hardcover_book_id, '12345')
        self.assertEqual(saved_details.isbn, '9781234567890')
        self.assertEqual(saved_details.matched_by, 'isbn')

        # Verify progress update was attempted
        self.assertTrue(result.success)

    def test_automatch_adds_grimmory_shelves_to_hardcover_lists(self):
        """A Grimmory-backed Hardcover match is projected to matching Hardcover lists."""
        self.test_book.ebook_source = "BookLore"
        self.test_book.ebook_source_id = "42"
        self.database_service.save_book(self.test_book)
        self.mock_abs_client.get_item_details.return_value = {
            'media': {
                'metadata': {
                    'title': 'Shelf Book',
                    'authorName': 'Shelf Author',
                    'isbn': '9781234567890'
                }
            }
        }
        self.mock_hardcover_client.search_by_isbn.return_value = {
            'book_id': '12345',
            'edition_id': '67890',
            'pages': 300,
            'title': 'Shelf Book'
        }
        self.mock_hardcover_client.get_user_book.return_value = {
            'id': 'test-user-book',
            'status_id': 1,
        }
        self.mock_booklore_client.is_configured.return_value = True
        self.mock_booklore_client.get_book_shelf_mapping.return_value = {
            "42": ["Fantasy"]
        }

        with patch.dict(os.environ, {
            "HARDCOVER_GRIMMORY_LIST_SYNC": "all",
            "HARDCOVER_GRIMMORY_LIST_PREFIX": "BB: ",
            "HARDCOVER_GRIMMORY_LIST_EXCLUDED_SHELVES": "Archive",
            "BOOKLORE_SHELF_NAME": "Kobo",
        }, clear=False):
            result = self.hardcover_sync_client.update_progress(
                self.test_book,
                UpdateProgressRequest(locator_result=LocatorResult(percentage=0.5)),
            )

        self.assertTrue(result.success)
        self.mock_booklore_client.get_book_shelf_mapping.assert_called_once_with(
            mode="all",
            excludes=["Archive", "Kobo"],
            target_book_ids=["42"],
        )
        self.mock_hardcover_client.ensure_book_on_list.assert_called_once_with(
            "BB: Fantasy",
            12345,
            edition_id='67890',
            description="Managed by BookBridge from Grimmory shelf 'Fantasy'.",
        )

    def test_projection_uses_per_user_settings_over_global_env(self):
        """The acting user's own credentials drive the projection and override the
        global os.environ config — the global toggle can be OFF and it still runs."""
        self.test_book.ebook_source = "BookLore"
        self.test_book.ebook_source_id = "42"
        self.database_service.save_book(self.test_book)
        self.mock_abs_client.get_item_details.return_value = {
            'media': {'metadata': {'title': 'Shelf Book', 'authorName': 'Shelf Author',
                                   'isbn': '9781234567890'}}
        }
        self.mock_hardcover_client.search_by_isbn.return_value = {
            'book_id': '12345', 'edition_id': '67890', 'pages': 300, 'title': 'Shelf Book'
        }
        self.mock_hardcover_client.get_user_book.return_value = {'id': 'ub', 'status_id': 1}
        self.mock_booklore_client.is_configured.return_value = True
        self.mock_booklore_client.get_book_shelf_mapping.return_value = {"42": ["Fantasy"]}
        # The registry builds this user's hardcover/booklore clients from one creds
        # dict; the projection settings live there, isolated from the admin's global.
        self.mock_hardcover_client._creds = {
            "HARDCOVER_GRIMMORY_LIST_SYNC": "all",
            "HARDCOVER_GRIMMORY_LIST_PREFIX": "BB: ",
            "HARDCOVER_GRIMMORY_LIST_EXCLUDED_SHELVES": "Archive",
            "BOOKLORE_SHELF_NAME": "Kobo",
            _ALLOW_GLOBAL_FALLBACK_KEY: False,
        }

        with patch.dict(os.environ, {
            "HARDCOVER_GRIMMORY_LIST_SYNC": "off",
            "HARDCOVER_GRIMMORY_LIST_PREFIX": "GLOBAL: ",
            "HARDCOVER_GRIMMORY_LIST_EXCLUDED_SHELVES": "GlobalEx",
            "BOOKLORE_SHELF_NAME": "GlobalShelf",
        }, clear=False):
            result = self.hardcover_sync_client.update_progress(
                self.test_book,
                UpdateProgressRequest(locator_result=LocatorResult(percentage=0.5)),
            )

        self.assertTrue(result.success)
        self.mock_booklore_client.get_book_shelf_mapping.assert_called_once_with(
            mode="all",
            excludes=["Archive", "Kobo"],
            target_book_ids=["42"],
        )
        self.mock_hardcover_client.ensure_book_on_list.assert_called_once_with(
            "BB: Fantasy",
            12345,
            edition_id='67890',
            description="Managed by BookBridge from Grimmory shelf 'Fantasy'.",
        )

    def test_projection_isolated_for_regular_user_without_own_setting(self):
        """A regular user with no per-user toggle must NOT inherit the admin's global
        ON setting — their books are never projected to the admin/global config."""
        self.test_book.ebook_source = "BookLore"
        self.test_book.ebook_source_id = "42"
        self.database_service.save_book(self.test_book)
        self.mock_abs_client.get_item_details.return_value = {
            'media': {'metadata': {'title': 'Shelf Book', 'authorName': 'A',
                                   'isbn': '9781234567890'}}
        }
        self.mock_hardcover_client.search_by_isbn.return_value = {
            'book_id': '12345', 'edition_id': '67890', 'pages': 300, 'title': 'Shelf Book'
        }
        self.mock_hardcover_client.get_user_book.return_value = {'id': 'ub', 'status_id': 1}
        self.mock_booklore_client.is_configured.return_value = True
        self.mock_booklore_client.get_book_shelf_mapping.return_value = {"42": ["Fantasy"]}
        # Regular user: fallback disabled, no projection setting of their own.
        self.mock_hardcover_client._creds = {_ALLOW_GLOBAL_FALLBACK_KEY: False}

        with patch.dict(os.environ, {"HARDCOVER_GRIMMORY_LIST_SYNC": "all"}, clear=False):
            result = self.hardcover_sync_client.update_progress(
                self.test_book,
                UpdateProgressRequest(locator_result=LocatorResult(percentage=0.5)),
            )

        self.assertTrue(result.success)
        self.mock_booklore_client.get_book_shelf_mapping.assert_not_called()
        self.mock_hardcover_client.ensure_book_on_list.assert_not_called()

    def _save_matched_details(self) -> None:
        self.database_service.save_hardcover_details(HardcoverDetails(
            abs_id='test-hardcover-book', hardcover_book_id='427554',
            hardcover_edition_id='999', hardcover_pages=200, matched_by='pre-existing',
        ))

    def test_website_edition_change_is_used_on_the_next_post(self):
        self._save_matched_details()
        api = HardcoverClient(credentials={'HARDCOVER_TOKEN': 'test'})
        api.user_id = 7
        self.hardcover_sync_client.hardcover_client = api
        request = UpdateProgressRequest(locator_result=LocatorResult(percentage=0.5))
        for edition_id, metadata, pages, seconds in [
            (41, {'pages': 400}, 200, None),
            (42, {'reading_format_id': 2, 'audio_seconds': 3600}, None, 1800),
        ]:
            read = {'id': 88, 'edition_id': edition_id, 'edition': metadata}
            shelf = {'id': 7, 'status_id': 2, 'edition_id': 39, 'edition': {'pages': 100},
                     'user_book_reads': [read]}
            api.query = Mock(side_effect=[
                {'user_books': [shelf]}, {'update_user_book_read': {'user_book_read': {'id': 88}}},
            ])
            with patch.object(api, 'is_configured', return_value=True):
                result = self.hardcover_sync_client.update_progress(self.test_book, request)
            self.assertTrue(result.success)
            mutation, variables = api.query.call_args.args
            self.assertIn('update_user_book_read', mutation)
            self.assertEqual(variables['id'], 88)
            self.assertEqual(variables['progress']['progress_pages'], pages)
            self.assertEqual(variables['progress']['progress_seconds'], seconds)
            self.assertNotIn('edition_id', variables['progress'])
        self.assertEqual(self.database_service.get_hardcover_details(self.test_book.abs_id).hardcover_edition_id, '999')

    def test_finished_read_does_not_supply_the_next_reads_edition(self):
        self._save_matched_details()
        self.mock_hardcover_client.get_user_book.return_value = {
            'id': 7, 'status_id': 1, 'edition_id': 41, 'edition': {'pages': 400},
            'user_book_reads': [{'id': 8, 'finished_at': '2026-01-01', 'edition_id': 40,
                                 'edition': {'pages': 300}}],
        }
        new_read = {'id': 9, 'edition_id': 41}
        self.mock_hardcover_client.update_status.return_value = {'user_book_reads': [new_read]}
        result = self.hardcover_sync_client.update_progress(
            self.test_book, UpdateProgressRequest(locator_result=LocatorResult(percentage=0.5)))
        self.assertTrue(result.success)
        self.mock_hardcover_client.update_status.assert_called_once_with('427554', 2, None)
        self.mock_hardcover_client.update_progress.assert_called_once_with(
            7, 200, edition_id='41', is_finished=False, current_percentage=0.5,
            allow_new_read=False, active_read=new_read)

    def test_shelf_edition_without_a_usable_length_skips_progress(self):
        self._save_matched_details()
        for metadata in [None, {'reading_format_id': 2, 'pages': 300}]:
            self.mock_hardcover_client.get_user_book.return_value = {
                'id': 7, 'status_id': 2, 'edition_id': 41, 'edition': metadata,
            }
            # Repeats of a persistent condition drop to DEBUG, so capture DEBUG.
            with self.assertLogs('src.sync_clients.hardcover_sync_client', level='DEBUG') as logs:
                result = self.hardcover_sync_client.update_progress(
                    self.test_book, UpdateProgressRequest(locator_result=LocatorResult(percentage=0.5)))
            self.assertFalse(result.success)
            self.assertIn("has no page count or duration", "\n".join(logs.output))
        self.mock_hardcover_client.update_progress.assert_not_called()
        self.mock_hardcover_client.get_default_edition.assert_not_called()

    def test_update_progress_recreates_missing_user_book(self):
        """A confirmed-empty UserBook lookup is re-created as Want to Read and progress continues."""
        self._save_matched_details()
        self.mock_hardcover_client.get_user_book.return_value = {}
        self.mock_hardcover_client.update_status.return_value = {
            'id': 'ub', 'status_id': 1, 'user_book_reads': [],
        }

        result = self.hardcover_sync_client.update_progress(
            self.test_book, UpdateProgressRequest(locator_result=LocatorResult(percentage=0.01)))

        self.mock_hardcover_client.update_status.assert_any_call('427554', 1, '999')
        self.assertTrue(result.success)
        self.assertEqual(self.mock_hardcover_client.update_progress.call_args[0][0], 'ub')

    def test_update_progress_failed_user_book_lookup_writes_no_status(self):
        """A failed lookup (query error, 429, no user id) must not re-add the book as Want to Read."""
        self._save_matched_details()
        self.mock_hardcover_client.get_user_book.return_value = None

        result = self.hardcover_sync_client.update_progress(
            self.test_book, UpdateProgressRequest(locator_result=LocatorResult(percentage=0.5)))

        self.assertFalse(result.success)
        self.mock_hardcover_client.update_status.assert_not_called()
        self.mock_hardcover_client.update_progress.assert_not_called()

    def test_update_progress_missing_user_book_warns_once_then_debug(self):
        """When the UserBook cannot be re-created the warning is not repeated at WARNING."""
        from src.utils.logging_utils import get_persistent_condition_logger
        self._save_matched_details()
        self.mock_hardcover_client.get_user_book.return_value = None
        self.mock_hardcover_client.update_status.return_value = None
        request = UpdateProgressRequest(locator_result=LocatorResult(percentage=0.5))
        get_persistent_condition_logger().reset()
        try:
            with self.assertLogs('src.sync_clients.hardcover_sync_client', level='DEBUG') as cm:
                results = [self.hardcover_sync_client.update_progress(self.test_book, request)
                           for _ in range(3)]
        finally:
            get_persistent_condition_logger().reset()

        self.assertFalse(any(r.success for r in results))
        hits = [r for r in cm.records if 'get_user_book returned None' in r.getMessage()]
        self.assertEqual([r.levelname for r in hits], ['WARNING', 'DEBUG', 'DEBUG'])
        self.assertEqual(
            hits[0].getMessage(),
            "⚠️ Hardcover: get_user_book returned None for book_id=427554 "
            "('Test Hardcover Book') — skipping progress update")

    def _post(self, percentage):
        return self.hardcover_sync_client.update_progress(
            self.test_book, UpdateProgressRequest(locator_result=LocatorResult(percentage=percentage)))

    def test_add_on_link_off_leaves_an_unshelved_book_alone_until_real_progress(self):
        self._save_matched_details()
        self.mock_hardcover_client.adds_on_link.return_value = False
        self.mock_hardcover_client.get_user_book.return_value = {}

        result = self._post(0.02)

        self.assertEqual((result.success, result.skipped), (True, True))
        self.mock_hardcover_client.update_status.assert_not_called()
        self.mock_hardcover_client.update_progress.assert_not_called()

    def test_add_on_link_off_still_updates_a_shelved_book_at_the_start(self):
        self._save_matched_details()
        self.mock_hardcover_client.adds_on_link.return_value = False
        self.mock_hardcover_client.get_user_book.return_value = {'id': 'ub', 'status_id': 1, 'user_book_reads': []}

        result = self._post(0.01)

        self.assertTrue(result.success)
        self.assertFalse(result.skipped)
        self.assertEqual(self.mock_hardcover_client.update_progress.call_args[0][0], 'ub')

    def test_add_on_link_off_adds_with_the_status_progress_earned(self):
        self._save_matched_details()
        self.mock_hardcover_client.adds_on_link.return_value = False
        self.mock_hardcover_client.get_user_book.return_value = {}
        self.mock_hardcover_client.update_status.return_value = {'id': 'ub', 'status_id': 2, 'user_book_reads': []}
        for percentage, status in ((0.5, 2), (0.995, 3)):
            self.mock_hardcover_client.update_status.reset_mock()
            self._post(percentage)
            self.assertEqual(self.mock_hardcover_client.update_status.call_args_list[0][0], ('427554', status, '999'))

    def test_add_on_link_off_automatch_creates_no_shelf_entry(self):
        self.mock_abs_client.get_item_details.return_value = {
            'media': {'metadata': {'title': 'T', 'authorName': 'A', 'isbn': '9781234567890'}}}
        self.mock_hardcover_client.search_by_isbn.return_value = {
            'book_id': '12345', 'edition_id': '67890', 'pages': 300, 'title': 'T'}
        self.mock_hardcover_client.adds_on_link.return_value = False

        self.hardcover_sync_client._automatch_hardcover(self.test_book)

        self.assertEqual(
            self.database_service.get_hardcover_details(self.test_book.abs_id).hardcover_book_id, '12345')
        self.mock_hardcover_client.get_or_add_user_book.assert_not_called()

    def test_a_blocked_book_is_never_sent_to_hardcover(self):
        reader = self.database_service.create_user('reader', 'password', role='user')
        self.database_service.link_user_book(reader.id, self.test_book.abs_id)
        self.database_service.set_hardcover_blocked(self.test_book.abs_id, True, reader.id)
        self.hardcover_sync_client.user_id = reader.id

        result = self._post(0.5)
        self.hardcover_sync_client._automatch_hardcover(self.test_book)

        self.assertEqual((result.success, result.skipped), (True, True))
        self.assertEqual({c[0] for c in self.mock_hardcover_client.method_calls}, {'is_configured'})
        self.mock_abs_client.get_item_details.assert_not_called()

    def test_update_progress_calls_hardcover_api(self):
        """A status promotion updates the new read returned by Hardcover."""
        # Pre-setup matched book to skip auto-matching
        hardcover_details = HardcoverDetails(
            abs_id='test-hardcover-book',
            hardcover_book_id='existing-book-123',
            hardcover_edition_id='existing-edition-456',
            hardcover_pages=200,
            matched_by='pre-existing'
        )
        self.database_service.save_hardcover_details(hardcover_details)

        # Mock user book with "Want to Read" status
        mock_user_book = {
            'id': 'user-book-id-789',
            'status_id': 1,  # Want to Read
            'page_number': 0
        }
        self.mock_hardcover_client.get_user_book.return_value = mock_user_book
        active_read = {
            'id': 'new-current-read-790',
            'started_at': None,
            'finished_at': None,
        }
        self.mock_hardcover_client.update_status.return_value = {
            'id': 'user-book-id-789',
            'status_id': 2,
            'user_book_reads': [active_read],
        }

        # Test progress > 2% should promote to "Currently Reading"
        update_request = UpdateProgressRequest(
            locator_result=LocatorResult(percentage=0.25)  # 25% progress
        )

        result = self.hardcover_sync_client.update_progress(self.test_book, update_request)

        # Verify status update API call
        self.mock_hardcover_client.update_status.assert_called_with('existing-book-123', 2, 'existing-edition-456')

        # Verify progress update API call
        expected_page = int(200 * 0.25)  # 50 pages out of 200
        self.mock_hardcover_client.update_progress.assert_called_with(
            'user-book-id-789',
            expected_page,
            allow_new_read=False,
            edition_id='existing-edition-456',
            is_finished=False,
            current_percentage=0.25,
            active_read=active_read,
        )

        # Verify successful result
        self.assertTrue(result.success)

    def test_finished_book_status_promotion(self):
        """Test that finished books (>99%) get promoted to 'Read' status."""
        # Pre-setup matched book
        hardcover_details = HardcoverDetails(
            abs_id='test-hardcover-book',
            hardcover_book_id='finished-book-123',
            hardcover_edition_id='finished-edition-456',
            hardcover_pages=100,
            matched_by='test'
        )
        self.database_service.save_hardcover_details(hardcover_details)

        # Mock user book with "Currently Reading" status
        mock_user_book = {
            'id': 'finished-user-book',
            'status_id': 2,  # Currently Reading
            'page_number': 95
        }
        self.mock_hardcover_client.get_user_book.return_value = mock_user_book
        open_read = {
            'id': 'open-read-1',
            'started_at': '2026-01-01',
            'finished_at': None,
        }
        self.mock_hardcover_client.get_latest_read.return_value = open_read

        # Test finished book (>99% progress)
        update_request = UpdateProgressRequest(
            locator_result=LocatorResult(percentage=0.995)  # 99.5% progress
        )

        self.hardcover_sync_client.update_progress(self.test_book, update_request)

        # Verify status was promoted to "Read" (3)
        self.mock_hardcover_client.update_status.assert_called_with('finished-book-123', 3, 'finished-edition-456')

        # Verify progress was updated with finished flag
        expected_page = int(100 * 0.995)  # 99 pages out of 100
        self.mock_hardcover_client.update_progress.assert_called_with(
            'finished-user-book',
            expected_page,
            active_read=open_read,
            allow_new_read=False,
            edition_id='finished-edition-456',
            is_finished=True,
            current_percentage=0.995
        )

    def test_automatch_skip_when_already_matched(self):
        """Test that auto-matching is skipped if book is already matched."""
        # Pre-save hardcover details to simulate already matched book
        existing_details = HardcoverDetails(
            abs_id='test-hardcover-book',
            hardcover_book_id='existing-123',
            hardcover_edition_id='existing-456',
            hardcover_pages=200,
            matched_by='manual'
        )
        self.database_service.save_hardcover_details(existing_details)

        # Mock user book for progress update
        mock_user_book = {'id': 'existing-user-book', 'status_id': 1}
        self.mock_hardcover_client.get_user_book.return_value = mock_user_book

        # Create update request
        update_request = UpdateProgressRequest(
            locator_result=LocatorResult(percentage=0.4)
        )

        # Execute update_progress
        self.hardcover_sync_client.update_progress(self.test_book, update_request)

        # Verify ABS client was NOT called since book is already matched
        self.mock_abs_client.get_item_details.assert_not_called()

        # Verify no new hardcover search was performed
        self.mock_hardcover_client.search_by_isbn.assert_not_called()

    def test_zero_pages_edge_case(self):
        """Test handling of books with zero pages."""
        # Pre-setup matched book with zero pages
        hardcover_details = HardcoverDetails(
            abs_id='test-hardcover-book',
            hardcover_book_id='zero-pages-123',
            hardcover_edition_id='zero-pages-456',
            hardcover_pages=0,  # Zero pages
            matched_by='test'
        )
        self.database_service.save_hardcover_details(hardcover_details)

        # Create update request
        update_request = UpdateProgressRequest(
            locator_result=LocatorResult(percentage=0.5)
        )

        # Mock get_default_edition to return None (refresh fails)
        self.mock_hardcover_client.get_default_edition.return_value = None

        # Execute update_progress
        result = self.hardcover_sync_client.update_progress(self.test_book, update_request)

        # Verify it returns failure for zero pages
        self.assertFalse(result.success)
        self.assertIsNone(result.location)

        # Verify no progress update was attempted
        self.mock_hardcover_client.update_progress.assert_not_called()

    def test_no_configuration_returns_failure(self):
        """Test that unconfigured client returns failure."""
        # Mock hardcover client as not configured
        self.mock_hardcover_client.is_configured.return_value = False

        update_request = UpdateProgressRequest(
            locator_result=LocatorResult(percentage=0.5)
        )

        result = self.hardcover_sync_client.update_progress(self.test_book, update_request)

        # Verify it returns failure when not configured
        self.assertFalse(result.success)

    def test_api_error_handling(self):
        """Test error handling when Hardcover API calls fail."""
        # Pre-setup matched book
        hardcover_details = HardcoverDetails(
            abs_id='test-hardcover-book',
            hardcover_book_id='error-book-123',
            hardcover_edition_id='error-edition-456',
            hardcover_pages=150,
            matched_by='test'
        )
        self.database_service.save_hardcover_details(hardcover_details)

        # Mock user book
        mock_user_book = {'id': 'error-user-book', 'status_id': 2, 'page_number': 50}
        self.mock_hardcover_client.get_user_book.return_value = mock_user_book

        # Mock API error during progress update
        self.mock_hardcover_client.update_progress.side_effect = Exception("Hardcover API Error")

        update_request = UpdateProgressRequest(
            locator_result=LocatorResult(percentage=0.6)
        )

        result = self.hardcover_sync_client.update_progress(self.test_book, update_request)

        # Verify it returns failure on API error
        self.assertFalse(result.success)

    def test_rejected_progress_mutation_returns_failure(self):
        """A false API result must not be persisted as a successful tracker write."""
        self.database_service.save_hardcover_details(HardcoverDetails(
            abs_id='test-hardcover-book',
            hardcover_book_id='rejected-book-123',
            hardcover_edition_id='rejected-edition-456',
            hardcover_pages=150,
            matched_by='test',
        ))
        self.mock_hardcover_client.get_user_book.return_value = {
            'id': 'rejected-user-book',
            'status_id': 2,
        }
        self.mock_hardcover_client.update_progress.return_value = False

        result = self.hardcover_sync_client.update_progress(
            self.test_book,
            UpdateProgressRequest(locator_result=LocatorResult(percentage=0.6)),
        )

        self.assertFalse(result.success)
        self.assertIsNone(result.location)

    def test_rate_limited_automatch_skips_without_false_no_match_log(self):
        self.mock_abs_client.get_item_details.return_value = {
            'media': {
                'metadata': {
                    'title': 'Rate Limited Book',
                    'authorName': 'Test Author',
                    'isbn': '9781234567890'
                }
            }
        }
        self.mock_hardcover_client.search_by_isbn.side_effect = HardcoverRateLimitError("throttled")

        update_request = UpdateProgressRequest(
            locator_result=LocatorResult(percentage=0.5)
        )

        with self.assertLogs('src.sync_clients.hardcover_sync_client', level='WARNING') as logs:
            result = self.hardcover_sync_client.update_progress(self.test_book, update_request)

        self.assertFalse(result.success)
        self.assertIsNone(self.database_service.get_hardcover_details('test-hardcover-book'))
        self.assertFalse(any('No match found' in entry for entry in logs.output))
        self.assertTrue(any('Rate limited while matching' in entry for entry in logs.output))

    def test_get_text_from_current_state_returns_none(self):
        """Test that get_text_from_current_state always returns None since Hardcover doesn't provide text."""
        text = self.hardcover_sync_client.get_text_from_current_state(self.test_book, None)
        self.assertIsNone(text)

    def test_get_user_book_returns_none_logs_warning(self):
        """When get_user_book() returns None (e.g. upstream HTTP 500),
        update_progress must log a warning and return SyncResult(None, False).
        """
        # Pre-setup matched book
        hardcover_details = HardcoverDetails(
            abs_id='test-hardcover-book',
            hardcover_book_id='none-book-123',
            hardcover_edition_id='none-edition-456',
            hardcover_pages=200,
            matched_by='test'
        )
        self.database_service.save_hardcover_details(hardcover_details)

        # Simulate upstream failure — get_user_book returns None
        self.mock_hardcover_client.get_user_book.return_value = None

        update_request = UpdateProgressRequest(
            locator_result=LocatorResult(percentage=0.5)
        )

        with self.assertLogs('src.sync_clients.hardcover_sync_client', level='WARNING') as logs:
            result = self.hardcover_sync_client.update_progress(self.test_book, update_request)

        self.assertFalse(result.success)
        self.assertIsNone(result.location)
        self.assertTrue(any('get_user_book returned None' in entry for entry in logs.output))



if __name__ == '__main__':
    unittest.main(verbosity=2)
