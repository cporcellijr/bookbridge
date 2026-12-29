"""
Unit test for the clear_progress method in SyncManager.
"""

import unittest
import logging
import os
import tempfile
import sys
from pathlib import Path
from unittest.mock import Mock, MagicMock, patch

# Add project root to Python path
sys.path.insert(0, str(Path(__file__).parent.parent))

# Override environment variables for testing
os.environ['DATA_DIR'] = 'test_data'
os.environ['BOOKS_DIR'] = 'test_data'

# Setup basic logging
logging.basicConfig(level=logging.INFO, format='%(levelname)s - %(message)s')


class TestClearProgressMethod(unittest.TestCase):
    """Unit test for the clear_progress method in SyncManager."""

    def setUp(self):
        """Set up test environment before each test."""
        self._old_reprocess_on_clear = os.environ.get('REPROCESS_ON_CLEAR_IF_NO_ALIGNMENT')
        os.environ['REPROCESS_ON_CLEAR_IF_NO_ALIGNMENT'] = 'true'

        # Create temporary directory for test database
        self.temp_dir = tempfile.mkdtemp()
        self.test_db_path = str(Path(self.temp_dir) / 'test_database.db')

        # Import here to avoid circular imports
        from src.db.database_service import DatabaseService
        from src.db.models import Book, State, KosyncDocument
        from src.sync_manager import SyncManager
        from src.sync_clients.sync_client_interface import SyncResult, UpdateProgressRequest, LocatorResult

        # Create database service
        self.db_service = DatabaseService(self.test_db_path)
        self.test_user = self.db_service.create_user('reader', role='admin')

        # Create test book
        self.test_book = Book(
            abs_id='test-book-123',
            abs_title='Test Book',
            ebook_filename='test-book.epub',
            status='active',
            kosync_doc_id='test-hash-123'
        )
        self.db_service.save_book(self.test_book)

        # Create test KoSync document
        self.test_doc = KosyncDocument(
            document_hash='test-hash-123',
            linked_abs_id='test-book-123',
            percentage=0.45
        )
        self.db_service.save_kosync_document(self.test_doc)
        self.db_service.upsert_user_kosync_progress(
            'test-hash-123',
            0.45,
            progress='/html/body/div[2]/p[5]',
            device='KOReader',
            device_id='device-1',
            user_id=self.test_user.id,
        )

        # Create test states for different clients
        test_states = [
            State(
                abs_id='test-book-123',
                client_name='kosync',
                last_updated=1642291200,  # Some timestamp
                percentage=0.45,  # 45%
                xpath='/html/body/div[2]/p[5]'
            ),
            State(
                abs_id='test-book-123',
                client_name='storyteller',
                last_updated=1642291200,
                percentage=0.42,  # 42%
                cfi='epubcfi(/6/4[chapter01]!/4/2/2[para05]/1:0)'
            ),
            State(
                abs_id='test-book-123',
                client_name='abs',
                last_updated=1642291200,
                percentage=0.44,  # 44%
                timestamp=12345
            )
        ]

        for state in test_states:
            self.db_service.save_state(state)

        # Create mock sync clients
        self.mock_kosync_client = Mock()
        self.mock_storyteller_client = Mock()
        self.mock_abs_client = Mock()

        # Configure mock clients
        self.mock_kosync_client.get_supported_sync_types.return_value = {'audiobook', 'ebook'}
        self.mock_kosync_client.supports_book.return_value = True
        self.mock_storyteller_client.get_supported_sync_types.return_value = {'audiobook', 'ebook'}
        self.mock_storyteller_client.supports_book.return_value = True
        self.mock_abs_client.get_supported_sync_types.return_value = {'audiobook'}
        self.mock_abs_client.supports_book.return_value = True
        self.mock_kosync_client.update_progress.return_value = SyncResult(success=True, location=0.0)
        self.mock_storyteller_client.update_progress.return_value = SyncResult(success=True, location=0.0)
        self.mock_abs_client.update_progress.return_value = SyncResult(success=True, location=0.0)

        # Create sync manager with mocked dependencies
        self.sync_manager = SyncManager(
            abs_client=Mock(),
            booklore_client=Mock(),
            transcriber=Mock(),
            ebook_parser=Mock(),
            database_service=self.db_service,
            sync_clients={
                'kosync': self.mock_kosync_client,
                'storyteller': self.mock_storyteller_client,
                'abs': self.mock_abs_client
            },
            data_dir=Path(self.temp_dir),
            books_dir=Path(self.temp_dir) / 'books'
        )

    def tearDown(self):
        """Clean up after each test."""
        import shutil
        if self._old_reprocess_on_clear is None:
            os.environ.pop('REPROCESS_ON_CLEAR_IF_NO_ALIGNMENT', None)
        else:
            os.environ['REPROCESS_ON_CLEAR_IF_NO_ALIGNMENT'] = self._old_reprocess_on_clear
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_clear_progress_success(self):
        """Test successful clearing of progress for a book."""
        # Verify initial state - should have 3 state records
        initial_states = self.db_service.get_states_for_book('test-book-123')
        self.assertEqual(len(initial_states), 3, "Should start with 3 state records")
        
        # Verify KoSync document exists
        self.assertIsNotNone(self.db_service.get_kosync_document('test-hash-123'))

        # Verify initial progress values
        state_by_client = {state.client_name: state for state in initial_states}
        self.assertAlmostEqual(state_by_client['kosync'].percentage, 0.45, places=2)
        self.assertAlmostEqual(state_by_client['storyteller'].percentage, 0.42, places=2)
        self.assertAlmostEqual(state_by_client['abs'].percentage, 0.44, places=2)

        # Call clear_progress
        result = self.sync_manager.clear_progress('test-book-123')

        # Verify return value structure
        self.assertIsInstance(result, dict)
        self.assertIn('book_id', result)
        self.assertIn('book_title', result)
        self.assertIn('database_states_cleared', result)
        self.assertIn('client_reset_results', result)
        self.assertIn('successful_resets', result)
        self.assertIn('total_clients', result)

        # Verify correct values in result
        self.assertEqual(result['book_id'], 'test-book-123')
        self.assertEqual(result['book_title'], 'Test Book')
        self.assertEqual(result['database_states_cleared'], 3)
        self.assertEqual(result['total_clients'], 3)
        self.assertEqual(result['successful_resets'], 3)

        # Verify all clients were reset
        self.assertEqual(len(result['client_reset_results']), 3)
        for client_name in ['kosync', 'storyteller', 'abs']:
            self.assertIn(client_name, result['client_reset_results'])
            self.assertTrue(result['client_reset_results'][client_name]['success'])
            self.assertEqual(result['client_reset_results'][client_name]['message'], 'Reset to 0%')

        # Verify database states were replaced by explicit 0% reset snapshots.
        remaining_states = self.db_service.get_states_for_book('test-book-123')
        self.assertEqual(len(remaining_states), 3, "Successful resets should leave 0% state snapshots")
        for state in remaining_states:
            self.assertAlmostEqual(state.percentage, 0.0)
            self.assertEqual(state.service_updated_at, state.last_updated)

        # Verify user-scoped KoSync device progress was zeroed so sibling-hash
        # furthest-wins cannot resurrect the old position on the next GET.
        user_progress = self.db_service.get_user_kosync_progress('test-hash-123', self.test_user.id)
        self.assertIsNotNone(user_progress)
        self.assertAlmostEqual(float(user_progress.percentage), 0.0)
        self.assertEqual(user_progress.progress, "")

        # Verify KoSync document was deleted
        self.assertIsNone(self.db_service.get_kosync_document('test-hash-123'), "KoSync document should be deleted")

        # Verify book status was updated to 'pending'
        updated_book = self.db_service.get_book('test-book-123')
        self.assertEqual(updated_book.status, 'pending', "Book status should be 'pending' for re-sync")

        # Verify sync clients were called correctly
        from src.sync_clients.sync_client_interface import UpdateProgressRequest, LocatorResult

        for mock_client in [self.mock_kosync_client, self.mock_storyteller_client, self.mock_abs_client]:
            mock_client.update_progress.assert_called_once()
            call_args = mock_client.update_progress.call_args

            # Verify the book argument
            self.assertEqual(call_args[0][0].abs_id, 'test-book-123')

            # Verify the UpdateProgressRequest argument
            request = call_args[0][1]
            self.assertIsInstance(request, UpdateProgressRequest)
            self.assertEqual(request.locator_result.percentage, 0.0)
            self.assertEqual(request.txt, "")
            self.assertIsNone(request.previous_location)

    def test_clear_progress_nonexistent_book(self):
        """Test clearing progress for a book that doesn't exist."""
        with self.assertRaises(RuntimeError) as context:
            self.sync_manager.clear_progress('nonexistent-book-456')

        self.assertIn('Book not found: nonexistent-book-456', str(context.exception))

    def test_clear_progress_leaves_a_skipped_tracker_out_of_the_results(self):
        from src.sync_clients.sync_client_interface import SyncResult
        for name in ('Hardcover', 'StoryGraph'):
            tracker = Mock()
            tracker.get_supported_sync_types.return_value = {'audiobook', 'ebook'}
            tracker.supports_book.return_value = True
            tracker.update_progress.return_value = SyncResult(None, True, skipped=True)
            self.sync_manager.sync_clients[name] = tracker

        result = self.sync_manager.clear_progress('test-book-123')

        self.assertEqual(set(result['client_reset_results']), {'kosync', 'storyteller', 'abs'})
        self.assertEqual(result['successful_resets'], 3)
        self.sync_manager.sync_clients['Hardcover'].update_progress.assert_called_once()

    def test_clear_progress_with_client_failures(self):
        """Test clearing progress when some clients fail to reset."""
        # Make storyteller client fail
        from src.sync_clients.sync_client_interface import SyncResult
        self.mock_storyteller_client.update_progress.return_value = SyncResult(success=False, location=None)

        # Call clear_progress
        result = self.sync_manager.clear_progress('test-book-123')

        # Verify database was still cleared
        self.assertEqual(result['database_states_cleared'], 3)
        remaining_states = self.db_service.get_states_for_book('test-book-123')
        self.assertEqual(len(remaining_states), 2)
        self.assertEqual({s.client_name for s in remaining_states}, {'kosync', 'abs'})

        # Verify partial success
        self.assertEqual(result['successful_resets'], 2)  # kosync and abs succeeded
        self.assertEqual(result['total_clients'], 3)

        # Verify individual client results
        client_results = result['client_reset_results']
        self.assertTrue(client_results['kosync']['success'])
        self.assertFalse(client_results['storyteller']['success'])  # This one failed
        self.assertTrue(client_results['abs']['success'])

    def test_scoped_clear_progress_resets_user_kosync_progress_without_deleting_document(self):
        """Per-user resets must zero user hash progress while preserving the shared document link."""
        result = self.sync_manager.clear_progress('test-book-123', user_id=self.test_user.id)

        self.assertEqual(result['kosync_progress_rows_reset'], 1)
        self.assertIsNotNone(self.db_service.get_kosync_document('test-hash-123'))

        user_progress = self.db_service.get_user_kosync_progress('test-hash-123', self.test_user.id)
        self.assertIsNotNone(user_progress)
        self.assertAlmostEqual(float(user_progress.percentage), 0.0)
        self.assertEqual(user_progress.progress, "")

    def test_clear_progress_with_client_exception(self):
        """Test clearing progress when a client raises an exception."""
        # Make kosync client raise an exception
        self.mock_kosync_client.update_progress.side_effect = Exception("Connection error")

        # Call clear_progress
        result = self.sync_manager.clear_progress('test-book-123')

        # Verify database was still reset for the clients that succeeded.
        self.assertEqual(result['database_states_cleared'], 3)
        remaining_states = self.db_service.get_states_for_book('test-book-123')
        self.assertEqual(len(remaining_states), 2)
        self.assertEqual({s.client_name for s in remaining_states}, {'storyteller', 'abs'})

        # Verify partial success (2 out of 3 clients succeeded)
        self.assertEqual(result['successful_resets'], 2)
        self.assertEqual(result['total_clients'], 3)

        # Verify the exception was handled properly
        client_results = result['client_reset_results']
        self.assertFalse(client_results['kosync']['success'])
        self.assertIn('Connection error', client_results['kosync']['message'])

    def test_clear_progress_skips_unconfigured_clients(self):
        """Unconfigured per-user clients must not be called during reset."""
        from src.sync_clients.sync_client_interface import SyncResult

        configured = Mock()
        configured.is_configured.return_value = True
        configured.get_supported_sync_types.return_value = {'audiobook', 'ebook'}
        configured.supports_book.return_value = True
        configured.update_progress.return_value = SyncResult(success=True, location=0.0)

        unconfigured = Mock()
        unconfigured.is_configured.return_value = False
        unconfigured.get_supported_sync_types.return_value = {'audiobook', 'ebook'}
        unconfigured.supports_book.return_value = True

        result = self.sync_manager.clear_progress(
            'test-book-123',
            sync_clients={
                'Configured': configured,
                'Hardcover': unconfigured,
            },
        )

        configured.update_progress.assert_called_once()
        unconfigured.update_progress.assert_not_called()
        self.assertEqual(result['total_clients'], 1)
        self.assertEqual(result['database_reset_snapshots_saved'], 1)
        self.assertIn('Configured', result['client_reset_results'])
        self.assertNotIn('Hardcover', result['client_reset_results'])


if __name__ == '__main__':
    unittest.main()


class TestClearProgressClearsKoreaderStatus(TestClearProgressMethod):
    """Clearing progress must also tell the reader devices to forget the status.

    The usual reason to clear a book is being about to re-read it, so leaving
    'complete' in every device's sidecar makes the clear look like it did nothing.
    """

    def setUp(self):
        super().setUp()
        self._old_gate = os.environ.get('KOREADER_STATUS_SYNC_ENABLED')
        os.environ['KOREADER_STATUS_SYNC_ENABLED'] = 'true'
        # A device had already reported this book as finished.
        self.db_service.upsert_koreader_book_status(
            device='kindle', device_id='kindle', user_id=self.test_user.id,
            books=[{"md5": 'test-hash-123', "status": "complete", "modified": "2026-01-01"}],
        )

    def tearDown(self):
        if self._old_gate is None:
            os.environ.pop('KOREADER_STATUS_SYNC_ENABLED', None)
        else:
            os.environ['KOREADER_STATUS_SYNC_ENABLED'] = self._old_gate
        super().tearDown()

    def _winner(self):
        rows = self.db_service.resolve_koreader_book_status(user_id=self.test_user.id)
        return next((r for r in rows if r["md5"] == 'test-hash-123'), None)

    def test_clear_progress_marks_the_book_unread_for_devices(self):
        self.assertEqual(self._winner()["status"], "complete")

        self.sync_manager.clear_progress('test-book-123', user_id=self.test_user.id)

        winner = self._winner()
        self.assertIsNotNone(winner, "the clear must leave a row for devices to apply")
        self.assertEqual(winner["status"], "unread")
        self.assertEqual(winner["source_device_key"], "bridge")

    def test_gate_off_leaves_device_status_alone(self):
        os.environ['KOREADER_STATUS_SYNC_ENABLED'] = 'false'

        self.sync_manager.clear_progress('test-book-123', user_id=self.test_user.id)

        self.assertEqual(self._winner()["status"], "complete")


class TestClearProgressResetsBookOrbitEntries(TestClearProgressMethod):
    """A bridge reset puts BookOrbit entries back to unread, not merely 0%."""

    def _bookorbit_clients(self, ebook_entry, audio_entry):
        from src.sync_clients.sync_client_interface import SyncResult
        api = Mock()
        api.reset_reading_state.return_value = True
        clients = {}
        for name, entry in (('BookOrbit', ebook_entry), ('BookOrbitAudio', audio_entry)):
            client = Mock()
            client.get_supported_sync_types.return_value = {'audiobook', 'ebook'}
            client.supports_book.return_value = True
            client.update_progress.return_value = SyncResult(success=True, location=0.0)
            client.resolve_bookorbit_book_id.return_value = entry
            client.client = api
            clients[name] = client
        return clients, api

    def test_each_bookorbit_entry_is_reset_after_the_zero_write(self):
        self.db_service.set_user_credential(self.test_user.id, "BOOKORBIT_RESET_MODE", "state")
        clients, api = self._bookorbit_clients(7342, 7341)

        def reset_after_position_writes(entry):
            for client in clients.values():
                client.update_progress.assert_called_once()
            return True

        api.reset_reading_state.side_effect = reset_after_position_writes
        result = self.sync_manager.clear_progress('test-book-123', user_id=self.test_user.id, sync_clients=clients)

        self.assertEqual(sorted(c.args[0] for c in api.reset_reading_state.call_args_list), ['7341', '7342'])
        self.assertEqual(result['bookorbit_reset_results'], {'7341': True, '7342': True})
        self.assertEqual(result['successful_resets'], 2)
        for client in clients.values():
            client.update_progress.assert_called_once()

    def test_a_shared_read_along_entry_is_reset_once(self):
        self.db_service.set_user_credential(self.test_user.id, "BOOKORBIT_RESET_MODE", "state")
        clients, api = self._bookorbit_clients(5180, 5180)

        self.sync_manager.clear_progress('test-book-123', user_id=self.test_user.id, sync_clients=clients)

        api.reset_reading_state.assert_called_once_with('5180')

    def test_a_failed_reset_keeps_the_zero_write(self):
        self.db_service.set_user_credential(self.test_user.id, "BOOKORBIT_RESET_MODE", "state")
        clients, api = self._bookorbit_clients(7342, None)
        api.reset_reading_state.side_effect = RuntimeError("boom")

        result = self.sync_manager.clear_progress('test-book-123', user_id=self.test_user.id, sync_clients=clients)

        api.reset_reading_state.assert_called_once_with('7342')
        self.assertEqual(result['successful_resets'], 2)
        self.assertFalse(result['bookorbit_reset_results']['7342'])
        self.assertEqual(result['database_reset_snapshots_saved'], 2)

    def test_missing_preference_never_resets_reading_state(self):
        clients, api = self._bookorbit_clients(7342, 7341)
        with patch.dict(os.environ, {"BOOKORBIT_RESET_MODE": "state"}):
            result = self.sync_manager.clear_progress(
                'test-book-123', user_id=self.test_user.id, sync_clients=clients)
        api.reset_reading_state.assert_not_called()
        self.assertEqual(result['successful_resets'], 2)
        self.assertEqual(result['bookorbit_reset_results'], {})

    def test_invalid_or_unavailable_preference_never_resets_reading_state(self):
        self.db_service.set_user_credential(self.test_user.id, "BOOKORBIT_RESET_MODE", "invalid")
        clients, api = self._bookorbit_clients(7342, 7341)
        self.sync_manager.clear_progress('test-book-123', user_id=self.test_user.id, sync_clients=clients)
        api.reset_reading_state.assert_not_called()
        with patch.object(self.db_service, 'get_user_credential', side_effect=RuntimeError('unavailable')):
            self.sync_manager.clear_progress('test-book-123', user_id=self.test_user.id, sync_clients=clients)
        api.reset_reading_state.assert_not_called()

    def test_failed_progress_write_does_not_escalate_to_state_reset(self):
        from src.sync_clients.sync_client_interface import SyncResult
        clients, api = self._bookorbit_clients(7342, 7341)
        clients['BookOrbit'].update_progress.return_value = SyncResult(success=False)
        result = self.sync_manager.clear_progress('test-book-123', user_id=self.test_user.id, sync_clients=clients)
        api.reset_reading_state.assert_not_called()
        self.assertFalse(result['client_reset_results']['BookOrbit']['success'])
        self.assertEqual(result['successful_resets'], 1)

    def test_readers_use_independent_saved_reset_preferences(self):
        other = self.db_service.create_user('another-reader', role='user')
        self.db_service.link_user_book(other.id, 'test-book-123')
        self.db_service.set_user_credential(self.test_user.id, "BOOKORBIT_RESET_MODE", "state")
        first_clients, first_api = self._bookorbit_clients(7342, 7341)
        other_clients, other_api = self._bookorbit_clients(8182, 8181)
        self.sync_manager.clear_progress('test-book-123', user_id=other.id, sync_clients=other_clients)
        self.sync_manager.clear_progress('test-book-123', user_id=self.test_user.id, sync_clients=first_clients)
        other_api.reset_reading_state.assert_not_called()
        self.assertEqual(sorted(c.args[0] for c in first_api.reset_reading_state.call_args_list), ['7341', '7342'])
        for client in other_clients.values():
            client.update_progress.assert_called_once()

    def test_stale_or_forged_confirmation_cannot_override_saved_mode(self):
        clients, api = self._bookorbit_clients(7342, 7341)
        for saved, confirmed in (("progress", "state"), ("state", "progress")):
            self.db_service.set_user_credential(self.test_user.id, "BOOKORBIT_RESET_MODE", saved)
            with patch.object(self.db_service, 'delete_states_for_book') as delete:
                result = self.sync_manager.clear_progress(
                    'test-book-123', user_id=self.test_user.id, sync_clients=clients,
                    confirmed_bookorbit_mode=confirmed)
            self.assertTrue(result['confirmation_required'])
            delete.assert_not_called()
        api.reset_reading_state.assert_not_called()
        for client in clients.values():
            client.update_progress.assert_not_called()

    def test_single_format_and_false_native_reset_result(self):
        for name, entry, sync_mode in (('BookOrbit', '7342', 'ebook_only'),
                                       ('BookOrbitAudio', '7341', 'audiobook_only')):
            book = self.db_service.get_book('test-book-123')
            book.sync_mode = sync_mode
            self.db_service.save_book(book)
            for mode in ("progress", "state"):
                with self.subTest(name=name, mode=mode):
                    self.db_service.set_user_credential(self.test_user.id, "BOOKORBIT_RESET_MODE", mode)
                    clients, api = self._bookorbit_clients(7342, 7341)
                    api.reset_reading_state.return_value = False
                    result = self.sync_manager.clear_progress(
                        'test-book-123', user_id=self.test_user.id, sync_clients={name: clients[name]},
                        confirmed_bookorbit_mode=mode)
                    if mode == "state":
                        api.reset_reading_state.assert_called_once_with(entry)
                        self.assertEqual(result['bookorbit_reset_results'], {entry: False})
                    else:
                        api.reset_reading_state.assert_not_called()
                        self.assertEqual(result['bookorbit_reset_results'], {})
                    self.assertEqual(result['successful_resets'], 1)
                    clients[name].update_progress.assert_called_once()

    def test_unrelated_ebook_reset_ignores_stale_bookorbit_confirmation(self):
        book = self.db_service.get_book('test-book-123')
        book.ebook_source = 'Kavita'
        book.sync_mode = 'ebook_only'
        self.db_service.save_book(book)
        clients, api = self._bookorbit_clients(7342, 7341)
        clients['BookOrbit'].supports_book.return_value = False
        clients['BookOrbitAudio'].get_supported_sync_types.return_value = {'audiobook'}
        clients['Kavita'] = self.mock_kosync_client
        for saved, confirmed in (('state', 'progress'), ('progress', 'state')):
            with self.subTest(saved=saved):
                self.db_service.set_user_credential(self.test_user.id, 'BOOKORBIT_RESET_MODE', saved)
                self.mock_kosync_client.reset_mock()
                result = self.sync_manager.clear_progress(
                    book.abs_id, user_id=self.test_user.id, sync_clients=clients,
                    confirmed_bookorbit_mode=confirmed)
                self.assertFalse(result.get('confirmation_required'))
                self.mock_kosync_client.update_progress.assert_called_once()
                self.assertEqual(result['bookorbit_reset_results'], {})
        api.reset_reading_state.assert_not_called()

    def test_disabled_bookorbit_side_is_reported_and_other_positions_are_kept(self):
        book = self.db_service.get_book('test-book-123')
        book.ebook_source = 'BookOrbit'
        book.ebook_source_id = '7342'
        self.db_service.save_book(book)
        self.db_service.set_user_credential(self.test_user.id, 'BOOKORBIT_RESET_MODE', 'state')
        clients, api = self._bookorbit_clients(7342, None)
        clients['BookOrbit'].is_configured.return_value = False
        clients['BookOrbitAudio'].supports_book.return_value = False
        clients['ABS'] = self.mock_abs_client
        result = self.sync_manager.clear_progress(
            book.abs_id, user_id=self.test_user.id, sync_clients=clients,
            confirmed_bookorbit_mode='state')
        api.reset_reading_state.assert_not_called()
        clients['BookOrbit'].update_progress.assert_not_called()
        self.mock_abs_client.update_progress.assert_called_once()
        self.assertEqual(result['bookorbit_reset_skipped'], ['BookOrbit'])
        self.assertEqual(result['successful_resets'], 1)
        self.assertEqual(result['database_reset_snapshots_saved'], 1)

    def test_missing_companion_bookorbit_client_is_reported(self):
        book = self.db_service.get_book('test-book-123')
        book.ebook_source = 'Kavita'
        book.audio_source = 'ABS'
        self.db_service.save_book(book)
        self.db_service.set_companion_audio(
            self.test_user.id, book.abs_id, 'BookOrbit', '7341', book.abs_id)
        self.db_service.set_user_credential(self.test_user.id, 'BOOKORBIT_RESET_MODE', 'state')
        result = self.sync_manager.clear_progress(
            book.abs_id, user_id=self.test_user.id, sync_clients={'ABS': self.mock_abs_client},
            confirmed_bookorbit_mode='state')
        self.mock_abs_client.update_progress.assert_called_once()
        self.assertEqual(result['bookorbit_reset_skipped'], ['BookOrbitAudio'])
        self.assertEqual(result['successful_resets'], 1)

    def test_disabled_side_is_not_an_additional_native_reset_for_a_shared_entry(self):
        book = self.db_service.get_book('test-book-123')
        book.ebook_source = book.audio_source = 'BookOrbit'
        self.db_service.save_book(book)
        self.db_service.set_user_credential(self.test_user.id, 'BOOKORBIT_RESET_MODE', 'state')
        for audio_id, expected_skipped in (('5180', []), ('7341', ['BookOrbitAudio'])):
            with self.subTest(audio_id=audio_id):
                self.db_service.set_user_bookorbit_link(
                    self.test_user.id, book.abs_id, ebook_id='5180', audio_id=audio_id)
                clients, api = self._bookorbit_clients(5180, audio_id)
                clients['BookOrbitAudio'].is_configured.return_value = False
                result = self.sync_manager.clear_progress(
                    book.abs_id, user_id=self.test_user.id, sync_clients=clients,
                    confirmed_bookorbit_mode='state')
                api.reset_reading_state.assert_called_once_with('5180')
                self.assertEqual(result['bookorbit_reset_results'], {'5180': True})
                self.assertEqual(result['bookorbit_reset_skipped'], expected_skipped)
                clients['BookOrbitAudio'].update_progress.assert_not_called()

    def test_progress_only_shared_entry(self):
        self.db_service.set_user_credential(self.test_user.id, "BOOKORBIT_RESET_MODE", "progress")
        clients, api = self._bookorbit_clients(5180, 5180)
        result = self.sync_manager.clear_progress(
            'test-book-123', user_id=self.test_user.id, sync_clients=clients,
            confirmed_bookorbit_mode='progress')
        api.reset_reading_state.assert_not_called()
        self.assertEqual(result['successful_resets'], 2)
        self.assertEqual(result['bookorbit_reset_results'], {})
