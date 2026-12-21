import os
import sys
import tempfile
import unittest
import json
import time
from pathlib import Path
from contextlib import nullcontext
from unittest.mock import Mock, patch

# Add project root to Python path
sys.path.insert(0, str(Path(__file__).parent.parent))

import src.web_server as web_server
from src.db.models import Book


class MockContainer:
    """Mock container implementing the web dependency contract."""

    def __init__(self):
        self.mock_sync_manager = Mock()
        self.mock_abs_client = Mock()
        self.mock_booklore_client = Mock()
        self.mock_bookorbit_client = Mock()
        self.mock_storyteller_client = Mock()
        self.mock_storygraph_client = Mock()
        self.mock_database_service = Mock()
        self.mock_ebook_parser = Mock()
        self.mock_forge_service = Mock()

        # Default DB behavior
        self.mock_database_service.get_all_settings.return_value = {}
        self.mock_database_service.get_all_books.return_value = []
        self.mock_database_service.get_all_storygraph_details.return_value = []
        self.mock_database_service.get_all_pending_suggestions.return_value = []
        self.mock_database_service.get_ignored_suggestion_source_ids.return_value = []
        self.mock_database_service.get_kosync_doc_by_filename.return_value = None
        self.mock_database_service.ignore_suggestion.return_value = True
        self.mock_database_service.get_book.return_value = None
        self.mock_database_service.get_book_by_kosync_id.return_value = None
        self.mock_database_service.get_pending_suggestion.return_value = None
        self.mock_database_service.watch_approval_lock.side_effect = nullcontext
        self.mock_database_service.watch_approval_scope.side_effect = nullcontext
        self.mock_database_service.get_watch_suggestion.return_value = None
        self.mock_database_service.get_book_by_ebook_source.return_value = None
        self.mock_database_service.get_book_by_audio_source.return_value = None
        self.mock_database_service._resolve_uid.side_effect = lambda uid: uid
        self.mock_database_service.record_watch_forge.return_value = True
        self.mock_database_service.save_job.return_value.id = 1
        # An unmocked Mock() reads as a document owned by a truthy stranger, which
        # would trip the fail-closed ownership guard in _adopt_kosync_progress_for_book.
        self.mock_database_service.get_kosync_document.return_value = None

        # Default manager behavior
        self.mock_sync_manager.abs_client = self.mock_abs_client
        self.mock_sync_manager.get_abs_title.return_value = "Regression Book"
        self.mock_sync_manager.get_duration.return_value = 3600

        # Default ABS behavior
        self.mock_abs_client.base_url = "http://abs.test"
        self.mock_abs_client.token = "token"
        self.mock_abs_client.get_all_audiobooks.return_value = [
            {
                "id": "ab-1",
                "media": {
                    "metadata": {"title": "Regression Book", "authorName": "Test Author"},
                    "duration": 3600,
                },
            }
        ]
        self.mock_abs_client.get_item_details.return_value = {
            "media": {
                "chapters": [{"start": 0.0, "end": 10.0}],
                "metadata": {"title": "Regression Book", "authorName": "Test Author"},
            }
        }

        # Default booklore behavior
        self.mock_booklore_client.is_configured.return_value = True
        self.mock_booklore_client.find_book_by_filename.return_value = {"id": "bl-1"}
        self.mock_bookorbit_client.is_configured.return_value = True
        self.mock_bookorbit_client.remove_from_shelf.return_value = True
        self.mock_bookorbit_client.move_between_shelves.return_value = True

        # Default storyteller behavior
        self.mock_storyteller_client.is_configured.return_value = False

        # Default sync clients map
        self._sync_clients = {
            "Hardcover": Mock(is_configured=Mock(return_value=False)),
            "StoryGraph": Mock(is_configured=Mock(return_value=False)),
        }

    def sync_manager(self):
        return self.mock_sync_manager

    def abs_client(self):
        return self.mock_abs_client

    def booklore_client(self):
        return self.mock_booklore_client

    def bookorbit_client(self):
        return self.mock_bookorbit_client

    def storyteller_client(self):
        return self.mock_storyteller_client

    def storygraph_client(self):
        return self.mock_storygraph_client

    def ebook_parser(self):
        return self.mock_ebook_parser

    def forge_service(self):
        return self.mock_forge_service

    def database_service(self):
        return self.mock_database_service

    def sync_clients(self):
        return self._sync_clients

    def data_dir(self):
        return Path(tempfile.gettempdir()) / "test_data_match_paths"

    def books_dir(self):
        return Path(tempfile.gettempdir()) / "test_books_match_paths"

    def epub_cache_dir(self):
        return Path(tempfile.gettempdir()) / "test_epub_cache_match_paths"


class TestMatchPathsRegression(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        os.environ["DATA_DIR"] = self.temp_dir
        os.environ["BOOKS_DIR"] = self.temp_dir
        # Point the app at the real templates dir so XHR fragment responses render.
        os.environ["TEMPLATE_DIR"] = str(Path(__file__).parent.parent / "templates")

        self.mock_container = MockContainer()
        self.mock_container.data_dir = lambda: Path(self.temp_dir)
        self.mock_container.books_dir = lambda: Path(self.temp_dir)
        self.mock_container.epub_cache_dir = lambda: Path(self.temp_dir)

        def _mock_initialize_database(_data_dir):
            return self.mock_container.mock_database_service

        import src.db.migration_utils

        self.original_init_db = src.db.migration_utils.initialize_database
        src.db.migration_utils.initialize_database = _mock_initialize_database

        from src.web_server import create_app
        import src.web_server as web_server

        # Ensure isolated in-memory scan state per test run
        with web_server.SUGGESTIONS_SCAN_JOBS_LOCK:
            web_server.SUGGESTIONS_SCAN_JOBS.clear()
        with web_server.SUGGESTIONS_STATE_LOCK:
            web_server.SUGGESTIONS_STATE_STORE.clear()

        self.app, _ = create_app(test_container=self.mock_container)
        self.app.config["TESTING"] = True
        self.client = self.app.test_client()

        # The batch-match queue is now a server-side file (DATA_DIR/match_queue.json),
        # not the per-client session cookie — reset it so tests don't leak into each other.
        web_server._match_queue_clear()

    def tearDown(self):
        import shutil
        import src.db.migration_utils

        src.db.migration_utils.initialize_database = self.original_init_db
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def _prepare_storyteller_assets(self, title: str, chapter_count: int = 2):
        assets_root = Path(self.temp_dir) / "storyteller_assets"
        transcriptions_dir = assets_root / "assets" / title / "transcriptions"
        transcriptions_dir.mkdir(parents=True, exist_ok=True)
        for idx in range(chapter_count):
            chapter_name = f"{idx + 1:05d}-00001.json"
            payload = {"transcript": f"chapter {idx + 1}", "wordTimeline": []}
            (transcriptions_dir / chapter_name).write_text(json.dumps(payload), encoding="utf-8")
        os.environ["STORYTELLER_ASSETS_DIR"] = str(assets_root)
        self.addCleanup(lambda: os.environ.pop("STORYTELLER_ASSETS_DIR", None))

    def _set_abs_chapters(self, chapter_count: int = 2):
        chapters = [{"start": idx * 10.0, "end": (idx + 1) * 10.0} for idx in range(chapter_count)]
        self.mock_container.mock_abs_client.get_item_details.return_value = {
            "media": {
                "chapters": chapters,
                "metadata": {"title": "Regression Book", "authorName": "Test Author"},
            }
        }

    def _post_as_user(self, user_id, path, data):
        token = web_server.set_current_user_id(user_id)
        try:
            return self.client.post(path, data=data)
        finally:
            web_server.reset_current_user_id(token)

    def _load_queue_as_user(self, user_id):
        token = web_server.set_current_user_id(user_id)
        try:
            return web_server._load_match_queue()
        finally:
            web_server.reset_current_user_id(token)

    @patch("src.web_server.get_kosync_id_for_ebook", return_value="hash-match-1")
    def test_match_rejects_existing_bookorbit_audio_without_replacing_it(self, _mock_hash):
        from src.db.models import Book

        db = self.mock_container.mock_database_service
        db.get_book_by_kosync_id.return_value = Book(abs_id="bookorbit:42", audio_source="BookOrbit")
        result = self.client.post("/match", data={"audiobook_id": "ab-1", "ebook_filename": "book.epub"})
        self.assertEqual(result.status_code, 409)
        db.save_book.assert_not_called()
        db.migrate_book_data.assert_not_called()
        db.delete_book.assert_not_called()

    @patch("src.web_server.get_kosync_id_for_ebook", return_value="hash-match-1")
    def test_bookfusion_match_rejects_an_ebook_paired_with_another_audiobook(self, _mock_hash):
        from src.db.models import Book

        db = self.mock_container.mock_database_service
        db.get_book.return_value = None
        db.get_book_by_kosync_id.return_value = Book(abs_id="bookorbit:42", audio_source="BookOrbit",
                                                     sync_mode="audiobook")

        def link(book, _bookfusion_id):
            book.kosync_doc_id = "hash-bf-1"

        with patch("src.web.mapping_creation._link_bookfusion_ebook_source", side_effect=link):
            saved, message, code = web_server._create_or_update_bookfusion_progress_mapping(
                audio_source_id="ab-1", audio_title="Example", bookfusion_id="bf-77")
        self.assertEqual((saved, code), (None, 409))
        self.assertEqual(message, web_server._AUDIO_MATCH_CONFLICT)
        db.save_book.assert_not_called()
        db.delete_book.assert_not_called()

    @patch("src.web_server.get_kosync_id_for_ebook", return_value="hash-match-1")
    def test_batch_abs_rematch_keeps_ready_alignment_only_for_same_epub(self, _mock_hash):
        from src.db.models import Book

        db = self.mock_container.mock_database_service
        for filename, expected in (("book.epub", "active"), ("other.epub", "pending")):
            with self.subTest(filename=filename):
                db.get_book.return_value = Book(
                    abs_id="ab-1", audio_source="ABS", audio_source_id="ab-1",
                    ebook_filename="book.epub", kosync_doc_id="hash-match-1", status="active",
                    transcript_source="smil", transcript_file="DB_MANAGED",
                )
                db.has_alignment.return_value = True
                web_server._process_batch_queue([dict(
                    abs_id="ab-1", audio_source="ABS", duration=42, ebook_filename=filename,
                    abs_title="Example",
                )])
                saved = db.save_book.call_args.args[0]
                self.assertEqual(saved.status, expected)
                if expected == "active":
                    self.assertEqual(saved.transcript_file, "DB_MANAGED")

    def test_mixed_batch_reports_conflict_and_success(self):
        db = self.mock_container.mock_database_service
        db.get_book_by_kosync_id.side_effect = lambda key: (
            Book(abs_id="other-audio", audio_source="ABS", sync_mode="audiobook")
            if key == "conflict-hash" else None
        )
        db.save_book.side_effect = lambda book: book
        items = [
            dict(abs_id="conflict", abs_title="Conflict", audio_source="ABS", duration=42, ebook_filename="conflict.epub"),
            dict(abs_id="success", abs_title="Success", audio_source="ABS", duration=42, ebook_filename="success.epub"),
        ]
        with patch.object(web_server, "get_kosync_id_for_ebook", side_effect=["conflict-hash", "success-hash"]),              patch.object(web_server, "_enqueue_tracker_automatch"),              patch.object(web_server, "_shelve_matched_ebook"),              patch.object(web_server, "ingest_storyteller_transcripts", return_value=None),              self.assertLogs(web_server.logger.name, level="WARNING") as logs:
            report = Mock()
            web_server._process_batch_queue(items, report=report)
        report.assert_any_call(items[0], "rejected", web_server._AUDIO_MATCH_CONFLICT)
        report.assert_any_call(items[1], "processing", None)
        self.assertIn("Batch Match skipped 'conflict': " + web_server._AUDIO_MATCH_CONFLICT, " ".join(logs.output))
        self.assertEqual(db.save_book.call_count, 1)
        self.assertEqual(db.save_book.call_args.args[0].abs_id, "success")

    @patch("src.web_server.get_kosync_id_for_ebook", return_value="queued-file-hash")
    def test_batch_queue_checks_the_file_pin_before_joining_a_foreign_mapping(self, _mock_hash):
        self._as_user()
        db = self.mock_container.mock_database_service
        db.get_user.return_value.is_admin = False
        db.is_user_linked.return_value = False
        item = dict(abs_id="ab-1", audio_source="ABS", ebook_source="Booklore",
                    ebook_source_id="42", ebook_source_file_id="20", ebook_filename="book.epub",
                    abs_title="Example", duration=42)
        for existing_pin, may_join in (("10", False), ("20", True), (None, True)):
            with self.subTest(existing_pin=existing_pin):
                db.get_book.return_value = Book(
                    abs_id="ab-1", audio_source="ABS", audio_source_id="ab-1", ebook_source="Booklore",
                    ebook_source_id="42", ebook_source_file_id=existing_pin, ebook_filename="book.epub",
                    kosync_doc_id="existing-file-hash",
                )
                with patch.object(web_server, "_claim_book_for_user_id") as claim:
                    web_server._process_batch_queue([item])
                if may_join:
                    claim.assert_called_once_with(7, "ab-1")
                else:
                    claim.assert_not_called()
                db.save_book.assert_not_called()

    @patch.dict(os.environ, {"BOOKLORE_SHELF_NAME": "Kobo"})
    @patch("src.web_server.get_kosync_id_for_ebook", return_value="hash-match-1")
    def test_match_route_creates_mapping(self, _mock_kosync):
        response = self.client.post(
            "/match",
            data={
                "audiobook_id": "ab-1",
                "ebook_filename": "book.epub",
            },
        )

        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.location.endswith("/"))

        self.mock_container.mock_database_service.save_book.assert_called_once()
        saved_book = self.mock_container.mock_database_service.save_book.call_args[0][0]
        self.assertEqual(saved_book.abs_id, "ab-1")
        self.assertEqual(saved_book.ebook_filename, "book.epub")
        self.assertEqual(saved_book.kosync_doc_id, "hash-match-1")
        self.assertEqual(saved_book.status, "pending")

        self.mock_container.mock_database_service.dismiss_suggestion.assert_any_call("ab-1")
        self.mock_container.mock_database_service.dismiss_suggestion.assert_any_call("hash-match-1")
        self.mock_container.mock_abs_client.add_to_collection.assert_called_once_with("ab-1", "Synced with KOReader")
        self.mock_container.mock_booklore_client.add_to_shelf.assert_called_once_with("book.epub", "Kobo")

    def _merge_into_audiobook(self, existing):
        existing.sync_mode = "ebook_only"
        db = self.mock_container.mock_database_service
        db.get_book_by_kosync_id.return_value = existing
        with patch("src.web_server.get_kosync_id_for_ebook", return_value="e0262d5cceb927d0aa"):
            response = self.client.post("/match", data={"audiobook_id": "ab-1", "ebook_filename": "book.epub"})
        self.assertEqual(response.status_code, 302)
        return db.save_book.call_args[0][0]

    def _rematch_with_merge(self, migrate_side_effect):
        from src.db.models import Book

        db = self.mock_container.mock_database_service
        db.get_book.return_value = Book(abs_id="ab-1", abs_title="Book", audio_source="ABS",
                                        audio_source_id="ab-1", ebook_filename="old.epub",
                                        kosync_doc_id="old-hash", status="active")
        db.get_book_by_kosync_id.return_value = Book(abs_id="ebook-e0262d5cceb927d0", abs_title="Book",
                                                     ebook_filename="book.epub", kosync_doc_id="e0262d5cceb927d0aa",
                                                     sync_mode="ebook_only")
        db.migrate_book_data.side_effect = migrate_side_effect
        with patch("src.web_server.get_kosync_id_for_ebook", return_value="e0262d5cceb927d0aa"):
            response = self.client.post("/match", data={"audiobook_id": "ab-1", "ebook_filename": "book.epub"})
        return response, db

    def test_failed_merge_keeps_the_kindle_pairings_of_the_previous_ebook(self):
        response, db = self._rematch_with_merge(RuntimeError("merge failed"))
        self.assertEqual(response.status_code, 500)
        db.forget_kindle_book.assert_not_called()

    def test_successful_merge_drops_the_kindle_pairings_of_the_previous_ebook(self):
        response, db = self._rematch_with_merge(None)
        self.assertEqual(response.status_code, 302)
        db.forget_kindle_book.assert_called_once_with("ab-1")

    def test_match_merge_never_stores_an_ebook_only_key_as_the_abs_ebook_item(self):
        """#597: merging an ebook-only row stored its `ebook-<hash>` key as the ABS ebook item."""
        existing = Book(abs_id="ebook-e0262d5cceb927d0", abs_title="Book",
                        ebook_filename="book.epub", kosync_doc_id="e0262d5cceb927d0aa")
        self.assertIsNone(self._merge_into_audiobook(existing).abs_ebook_item_id)

    def test_match_merge_clears_a_previously_stored_synthetic_abs_ebook_item(self):
        existing = Book(abs_id="ebook-e0262d5cceb927d0", abs_title="Book", ebook_filename="book.epub",
                        kosync_doc_id="e0262d5cceb927d0aa", abs_ebook_item_id="ebook-e0262d5cceb927d0")
        self.assertIsNone(self._merge_into_audiobook(existing).abs_ebook_item_id)

    def test_match_merge_keeps_a_real_abs_ebook_item_key(self):
        existing = Book(abs_id="li_ebook_1", abs_title="Book",
                        ebook_filename="book.epub", kosync_doc_id="e0262d5cceb927d0aa")
        self.assertEqual(self._merge_into_audiobook(existing).abs_ebook_item_id, "li_ebook_1")

    @patch("src.web_server.get_kosync_id_for_ebook", return_value="hash-match-1")
    def test_match_route_adopts_existing_kosync_document(self, _mock_kosync):
        """Add Book must adopt a KoSync document that already holds the reader's progress.

        KOReader stores progress under the document hash before the book is mapped.
        Dismissing the suggestion without linking left that progress orphaned and the
        book reading as unstarted, because the resolution path reaches per-user progress
        by joining KosyncDocument.linked_abs_id (#431).
        """
        response = self.client.post(
            "/match",
            data={
                "audiobook_id": "ab-1",
                "ebook_filename": "book.epub",
            },
        )

        self.assertEqual(response.status_code, 302)
        self.mock_container.mock_database_service.adopt_kosync_document_if_unowned.assert_called_once_with(
            "hash-match-1", "ab-1"
        )

    @patch("src.web_server.get_kosync_id_for_ebook", return_value="hash-match-1")
    def test_match_route_adopts_unclaimed_device_hash_for_the_same_filename(self, _mock_kosync):
        """A device-served build of the same book is adopted as a durable sibling hash."""
        device_doc = Mock()
        device_doc.document_hash = "device-hash-9"
        device_doc.linked_abs_id = None
        self.mock_container.mock_database_service.get_kosync_doc_by_filename.return_value = device_doc

        self.client.post(
            "/match",
            data={
                "audiobook_id": "ab-1",
                "ebook_filename": "book.epub",
            },
        )

        self.mock_container.mock_database_service.link_kosync_document.assert_called_once_with(
            "device-hash-9", "ab-1"
        )

    @patch("src.web_server.get_kosync_id_for_ebook", return_value="hash-match-1")
    def test_match_route_never_steals_a_device_hash_linked_elsewhere(self, _mock_kosync):
        """A hash already claimed by another book is dismissed but never re-pointed."""
        device_doc = Mock()
        device_doc.document_hash = "device-hash-9"
        device_doc.linked_abs_id = "some-other-book"
        self.mock_container.mock_database_service.get_kosync_doc_by_filename.return_value = device_doc

        self.client.post(
            "/match",
            data={
                "audiobook_id": "ab-1",
                "ebook_filename": "book.epub",
            },
        )

        self.mock_container.mock_database_service.link_kosync_document.assert_not_called()

    @patch("src.web_server.get_kosync_id_for_ebook", return_value="hash-match-1")
    def test_match_route_never_steals_a_primary_hash_linked_elsewhere(self, _mock_kosync):
        """The primary hash gets the same fail-closed treatment as a sibling hash.

        The database adoption operation checks ownership in the same statement
        that links the hash. Consolidation's repointing operation stays separate.
        """
        owned = Mock()
        owned.document_hash = "hash-match-1"
        owned.linked_abs_id = "some-other-book"
        self.mock_container.mock_database_service.get_kosync_document.return_value = owned

        response = self.client.post(
            "/match",
            data={
                "audiobook_id": "ab-1",
                "ebook_filename": "book.epub",
            },
        )

        self.assertEqual(response.status_code, 302)
        self.mock_container.mock_database_service.ensure_linked_kosync_document.assert_not_called()

    def test_adopt_links_a_hash_no_book_has_claimed(self):
        """An orphaned document row is still adopted — the #431 fix itself."""
        orphan = Mock()
        orphan.document_hash = "hash-orphan"
        orphan.linked_abs_id = None
        self.mock_container.mock_database_service.get_kosync_document.return_value = orphan

        web_server._adopt_kosync_progress_for_book("ab-1", "hash-orphan")

        self.mock_container.mock_database_service.adopt_kosync_document_if_unowned.assert_called_once_with(
            "hash-orphan", "ab-1"
        )

    def test_adopt_creates_the_row_when_no_document_exists_yet(self):
        """A hash with no row at all is created, not skipped by the ownership guard."""
        self.mock_container.mock_database_service.get_kosync_document.return_value = None

        web_server._adopt_kosync_progress_for_book("ab-1", "hash-new")

        self.mock_container.mock_database_service.adopt_kosync_document_if_unowned.assert_called_once_with(
            "hash-new", "ab-1"
        )

    def test_adopt_is_a_noop_when_the_book_already_owns_the_hash(self):
        """Re-adopting a book's own hash still goes through, staying idempotent."""
        owned = Mock()
        owned.document_hash = "hash-mine"
        owned.linked_abs_id = "ab-1"
        self.mock_container.mock_database_service.get_kosync_document.return_value = owned

        web_server._adopt_kosync_progress_for_book("ab-1", "hash-mine")

        self.mock_container.mock_database_service.adopt_kosync_document_if_unowned.assert_called_once_with(
            "hash-mine", "ab-1"
        )

    def test_adopt_refuses_to_repoint_a_hash_owned_by_another_book(self):
        """The guard at the choke point, covering every mapping path that adopts.

        `_upsert_storyteller_mapping(mode_hint="existing")` — the Storyteller link
        route — computes `existing_by_hash` only for "ebook_only_create", so it is the
        one adoption path with no duplicate merge ahead of it to clear a rival's link.
        """
        owned = Mock()
        owned.document_hash = "hash-theirs"
        owned.linked_abs_id = "some-other-book"
        self.mock_container.mock_database_service.get_kosync_document.return_value = owned
        self.mock_container.mock_database_service.adopt_kosync_document_if_unowned.return_value = False

        with self.assertLogs("src.web_server", level="INFO") as logs:
            web_server._adopt_kosync_progress_for_book("ab-1", "hash-theirs")

        self.mock_container.mock_database_service.adopt_kosync_document_if_unowned.assert_called_once_with(
            "hash-theirs", "ab-1"
        )
        self.assertTrue(any(
            "🔒 KoSync document 'hash-theirs' already belongs to 'some-other-book'" in line
            for line in logs.output
        ))

    @patch("src.web_server.get_kosync_id_for_ebook", return_value="hash-match-1")
    def test_match_route_reuses_alignment_instead_of_requeueing_transcription(self, _mock_kosync):
        """Re-matching an unchanged, already-aligned ABS mapping must stay active.

        `_preserve_or_reset_mapping_status` exists because re-matching used to reset
        every mapping to 'pending', sending an already-aligned book back through
        transcription and alignment. The inline ABS path built its replacement Book
        with a hardcoded status='pending' and never consulted that guard.
        """
        from src.db.models import Book

        existing = Book(
            abs_id="ab-1",
            abs_title="Regression Book",
            audio_source="ABS",
            audio_source_id="ab-1",
            ebook_filename="book.epub",
            kosync_doc_id="hash-match-1",
            status="active",
            duration=3600,
        )
        db = self.mock_container.mock_database_service
        db.get_book.return_value = existing
        db.has_alignment.return_value = True
        db.save_book.side_effect = lambda book: book

        response = self.client.post(
            "/match",
            data={
                "audiobook_id": "ab-1",
                "ebook_filename": "book.epub",
            },
        )

        self.assertEqual(response.status_code, 302)
        saved_book = db.save_book.call_args[0][0]
        self.assertEqual(saved_book.status, "active")
        db.has_alignment.assert_called_with("ab-1")

    @patch("src.web_server.get_kosync_id_for_ebook", return_value="hash-bo-1")
    def test_library_audio_rematch_keeps_the_id_the_mapping_was_stored_under(self, _mock_kosync):
        """A library-audio mapping must never be re-keyed onto its bridge key.

        `get_book_by_audio_source` can return a row whose abs_id is a UUID while
        `_build_bridge_key` yields 'bookorbit:<id>'. Rewriting abs_id would strand
        every State, annotation and per-user claim filed against the original id.
        """
        from src.db.models import Book

        existing = Book(
            abs_id="uuid-legacy-1",
            abs_title="Legacy Mapping",
            audio_source="BookOrbit",
            audio_source_id="5143",
            ebook_filename="legacy.epub",
            kosync_doc_id="hash-bo-1",
            status="active",
        )
        db = self.mock_container.mock_database_service
        db.get_book.return_value = None
        db.get_book_by_audio_source.return_value = existing
        db.save_book.side_effect = lambda book: book

        response = self.client.post(
            "/match",
            data={
                "audio_source": "BookOrbit",
                "audio_source_id": "5143",
                "ebook_filename": "legacy.epub",
                "ebook_source": "BookOrbit",
                "ebook_source_id": "2171",
            },
        )

        self.assertEqual(response.status_code, 302)
        saved_book = db.save_book.call_args[0][0]
        self.assertEqual(saved_book.abs_id, "uuid-legacy-1")

    @patch("src.web_server.get_kosync_id_for_ebook", return_value="hash-bo-693")
    def test_library_audio_match_without_a_duration_stores_the_bookorbit_total(self, _mock_kosync):
        """#693: the manual /match form sent no duration, so the mapping saved none."""
        db = self.mock_container.mock_database_service
        db.save_book.side_effect = lambda book: book
        self.mock_container.mock_bookorbit_client.get_audiobook_info.return_value = {"duration_seconds": 41234.5}

        response = self.client.post("/match", data={
            "audio_source": "BookOrbit", "audio_source_id": "7264", "audio_duration": "0",
            "ebook_filename": "example.epub", "ebook_source": "BookOrbit", "ebook_source_id": "7263",
        })

        self.assertEqual(response.status_code, 302)
        saved_book = db.save_book.call_args[0][0]
        self.assertEqual((saved_book.audio_duration, saved_book.duration), (41234.5, 41234.5))

    def test_audio_only_rematch_keeps_the_stored_duration_when_bookorbit_has_none(self):
        """#693: a zero duration on rematch must not overwrite a good stored one."""
        db = self.mock_container.mock_database_service
        existing = Book(abs_id="bookorbit:7264", audio_source="BookOrbit", audio_source_id="7264",
                        sync_mode="audiobook_only", status="active", audio_duration=5000.0, duration=5000.0)
        db.get_book.return_value = existing
        db.save_book.side_effect = lambda book: book
        self.mock_container.mock_bookorbit_client.get_audiobook_info.return_value = {"duration_seconds": None}

        with self.app.test_request_context():
            saved, message, code = web_server._create_or_update_audio_only_mapping(
                audio_source="BookOrbit", audio_source_id="7264", audio_title="Example", audio_duration=0.0)

        self.assertIsNotNone(saved, message)
        self.assertEqual((saved.audio_duration, saved.duration), (5000.0, 5000.0))

    @patch("src.web_server.get_kosync_id_for_ebook", return_value="hash-bf-693")
    def test_bookfusion_match_without_a_duration_stores_the_bookorbit_total(self, _mock_hash):
        """#693: the BookFusion match flow saved a BookOrbit mapping with no duration."""
        db = self.mock_container.mock_database_service
        db.save_book.side_effect = lambda book: book
        self.mock_container.mock_bookorbit_client.get_audiobook_info.return_value = {"duration_seconds": 41234.5}

        with self.app.test_request_context(), \
                patch("src.web.mapping_creation._link_bookfusion_ebook_source"):
            saved, message, code = web_server._create_or_update_bookfusion_progress_mapping(
                audio_source="BookOrbit", audio_source_id="7264", audio_title="Example", bookfusion_id="bf-693")

        self.assertIsNotNone(saved, message)
        self.assertEqual((saved.audio_duration, saved.duration), (41234.5, 41234.5))

    @patch("src.web_server.get_kosync_id_for_ebook", return_value="hash-forge-693")
    def test_forge_placeholders_store_the_bookorbit_total(self, _mock_kosync):
        """#693: the single and batch forge paths stage the BookOrbit mapping with its total."""
        db = self.mock_container.mock_database_service
        self.mock_container.mock_storyteller_client.is_configured.return_value = True
        self.mock_container.mock_bookorbit_client.get_audiobook_info.return_value = {"duration_seconds": 41234.5}
        form = {"audio_source": "BookOrbit", "audio_source_id": "7264", "audio_title": "Example",
                "ebook_filename": "source.epub", "source_type": "BookOrbit", "source_id": "7263", "source_path": ""}

        response = self.client.post("/match", data={"action": "forge_match", **form})
        self.assertEqual(response.status_code, 302)
        staged = db.save_book.call_args[0][0]
        self.assertEqual((staged.abs_id, staged.audio_duration, staged.duration), ("bookorbit:7264", 41234.5, 41234.5))

        db.save_book.reset_mock()
        with self.app.test_request_context():
            web_server._process_forge_match_queue([{
                "audio_source": "BookOrbit", "audio_source_id": "7264", "abs_id": "bookorbit:7264",
                "audio_title": "Example", "ebook_filename": "source.epub", "audio_duration": "0",
                "ebook_source": "BookOrbit", "ebook_source_id": "7263",
            }])
        staged = db.save_book.call_args[0][0]
        self.assertEqual((staged.abs_id, staged.audio_duration, staged.duration), ("bookorbit:7264", 41234.5, 41234.5))

    @patch("src.web_server.get_kosync_id_for_ebook", return_value="hash-bo-2")
    def test_library_audio_rematch_writes_the_bookorbit_ebook_id_into_the_user_link(self, _mock_kosync):
        """Re-matching must repair an audio-only per-user BookOrbit link.

        The link outranks Book.ebook_source_id in resolve_bookorbit_ebook_id, so a
        link stuck at ebook_id=NULL kept the ebook out of sync however often the
        book was re-matched.
        """
        from src.db.models import Book

        existing = Book(
            abs_id="bookorbit:6277",
            abs_title="Rematched Book",
            audio_source="BookOrbit",
            audio_source_id="6277",
            audio_provider_book_id="6277",
            ebook_filename="rematched.epub",
            kosync_doc_id="hash-bo-2",
            status="active",
        )
        db = self.mock_container.mock_database_service
        db.get_book.return_value = existing
        db.save_book.side_effect = lambda book: book

        response = self._post_as_user(1, "/match", {
            "audio_source": "BookOrbit",
            "audio_source_id": "6277",
            "ebook_filename": "rematched.epub",
            "ebook_source": "BookOrbit",
            "ebook_source_id": "6264",
        })

        self.assertEqual(response.status_code, 302)
        db.set_user_bookorbit_link.assert_called_once_with(
            1, "bookorbit:6277", ebook_id="6264", audio_id="6277", title="rematched",
        )

    @patch("src.web_server.get_kosync_id_for_ebook", return_value="1234567890abcdef1234567890abcdef")
    def test_library_audio_match_resolves_series_on_match(self, _mock_kosync):
        """A BookOrbit/Grimmory audio match resolves series at match time, so the book
        collapses into its series card without a manual backfill."""
        from src.utils.series_metadata import SeriesResolution

        db = self.mock_container.mock_database_service
        db.get_book.return_value = None
        db.get_book_by_audio_source.return_value = None
        db.save_book.side_effect = lambda book: book

        with patch(
            "src.web_server.resolve_series_details",
            return_value=SeriesResolution("The Reckoning", 3.0, "bookorbit", True),
        ) as resolve:
            response = self.client.post(
                "/match",
                data={
                    "audio_source": "BookOrbit",
                    "audio_source_id": "5143",
                    "ebook_filename": "b.epub",
                    "ebook_source": "BookOrbit",
                    "ebook_source_id": "2171",
                },
            )

        self.assertEqual(response.status_code, 302)
        resolve.assert_called_once()
        saved_book = db.save_book.call_args[0][0]
        self.assertEqual(saved_book.series_name, "The Reckoning")
        self.assertEqual(saved_book.series_sequence, 3.0)

    @patch("src.web_server.get_kosync_id_for_ebook", return_value="1234567890abcdef1234567890abcdef")
    def test_library_audio_match_queues_tracker_automatch(self, _mock_kosync):
        """A BookOrbit/Grimmory audio match queues the Hardcover/StoryGraph/Goodreads
        automatch like the ABS and ebook-only paths, instead of leaving every tracker
        to be linked by hand from the dashboard."""
        db = self.mock_container.mock_database_service
        db.get_book.return_value = None
        db.get_book_by_audio_source.return_value = None
        db.save_book.side_effect = lambda book: book

        with patch("src.web_server._enqueue_tracker_automatch") as enqueue:
            response = self.client.post(
                "/match",
                data={
                    "audio_source": "BookOrbit",
                    "audio_source_id": "6336",
                    "ebook_filename": "b.epub",
                    "ebook_source": "BookOrbit",
                    "ebook_source_id": "2171",
                },
            )

        self.assertEqual(response.status_code, 302)
        enqueue.assert_called_once()
        self.assertEqual(enqueue.call_args[0][1].abs_id, "bookorbit:6336")

    @patch("src.web_server.ingest_storyteller_transcripts", return_value=None)
    @patch("src.web_server._download_storyteller_artifact",
           return_value=("storyteller_abcd-1234.epub", None))
    def test_auto_attach_storyteller_keeps_original_kosync_hash_and_epub(self, _download, _ingest):
        from src.db.models import Book

        existing = Book(
            abs_id="existing-519", abs_title="Existing",
            ebook_filename="original.epub",
            kosync_doc_id="a" * 32, sync_mode="ebook_only",
        )
        db = self.mock_container.mock_database_service
        db.get_book.return_value = existing
        db.save_book.side_effect = lambda book: book

        with patch("src.web_server.get_kosync_id_for_ebook") as recompute, \
             patch("src.web_server._existing_mapping_access", return_value="modify"), \
             patch("src.web_server._preserve_or_reset_mapping_status"), \
             patch("src.web_server._enqueue_tracker_automatch"), \
             patch("src.web_server._spawn_user_background"):
            saved, error, _status = web_server._upsert_storyteller_mapping(
                mode_hint="existing", existing_book=existing,
                storyteller_uuid="abcd-1234", preserve_primary_kosync=True,
            )
        self.assertIsNone(error)
        self.assertEqual(saved.storyteller_uuid, "abcd-1234")
        self.assertEqual(saved.kosync_doc_id, "a" * 32)
        self.assertEqual(saved.ebook_filename, "original.epub")
        recompute.assert_not_called()

    @patch("src.web_server.get_kosync_id_for_ebook", return_value="1234567890abcdef1234567890abcdef")
    def test_match_route_creates_ebook_only_mapping_from_storyteller_without_audiobook(self, _mock_kosync):
        self.mock_container.mock_storyteller_client.download_slim_book.return_value = True
        self.mock_container.mock_storyteller_client.is_configured.return_value = True
        self.mock_container.mock_storyteller_client.get_book_details.return_value = {
            "title": "Story Only Title",
            "subtitle": "Story Only Subtitle",
            "authors": [{"name": "Story Only Author"}],
        }

        response = self.client.post(
            "/match",
            data={
                "storyteller_uuid": "story-uuid-ebook-only",
            },
        )

        self.assertEqual(response.status_code, 302)
        self.mock_container.mock_database_service.save_book.assert_called_once()
        saved_book = self.mock_container.mock_database_service.save_book.call_args[0][0]
        self.assertEqual(saved_book.abs_id, "ebook-1234567890abcdef")
        self.assertEqual(saved_book.abs_title, "Story Only Title")
        self.assertEqual(saved_book.sync_mode, "ebook_only")
        self.assertEqual(saved_book.storyteller_uuid, "story-uuid-ebook-only")
        self.assertEqual(saved_book.transcript_source, "storyteller")
        self.mock_container.mock_abs_client.add_to_collection.assert_not_called()

    @patch("src.web_server.get_kosync_id_for_ebook", return_value="abcdef1234567890abcdef1234567890")
    def test_match_route_ebook_only_storyteller_preserves_original_filename_for_hash(self, _mock_kosync):
        self.mock_container.mock_storyteller_client.download_slim_book.return_value = True
        self.mock_container.mock_booklore_client.find_book_by_filename.return_value = None

        response = self.client.post(
            "/match",
            data={
                "ebook_filename": "ebook-source.epub",
                "storyteller_uuid": "story-uuid-with-original",
            },
        )

        self.assertEqual(response.status_code, 302)
        self.mock_container.mock_database_service.save_book.assert_called_once()
        saved_book = self.mock_container.mock_database_service.save_book.call_args[0][0]
        self.assertEqual(saved_book.sync_mode, "ebook_only")
        self.assertEqual(saved_book.original_ebook_filename, "ebook-source.epub")
        self.assertEqual(saved_book.ebook_filename, "storyteller_story-uuid-with-original.epub")
        self.assertEqual(saved_book.kosync_doc_id, "abcdef1234567890abcdef1234567890")

    @patch("src.web_server.get_kosync_id_for_ebook", return_value="hash-bookorbit-ebook-only")
    def test_match_route_ebook_only_bookorbit_shelves_by_id(self, _mock_kosync):
        self.mock_container.mock_bookorbit_client.add_book_id_to_shelf.return_value = True

        response = self.client.post(
            "/match",
            data={
                "ebook_filename": "bookorbit-source.epub",
                "ebook_source": "BookOrbit",
                "ebook_source_id": "bo-17",
            },
        )

        self.assertEqual(response.status_code, 302)
        self.mock_container.mock_bookorbit_client.add_book_id_to_shelf.assert_called_once_with(
            "bo-17", "Kobo"
        )
        self.mock_container.mock_booklore_client.add_to_shelf.assert_not_called()

    def test_match_route_rejects_ebook_only_without_text_source(self):
        response = self.client.post("/match", data={})
        self.assertEqual(response.status_code, 400)
        self.assertIn("Please select a text source", response.get_data(as_text=True))

    @patch("src.web_server.get_kosync_id_for_ebook", return_value="hash-match-story-real")
    def test_match_storyteller_uuid_real_ingest_persists_manifest(self, _mock_kosync):
        self._prepare_storyteller_assets("Regression Book", chapter_count=2)
        self._set_abs_chapters(chapter_count=2)
        self.mock_container.mock_storyteller_client.download_slim_book.return_value = True

        response = self.client.post(
            "/match",
            data={
                "audiobook_id": "ab-1",
                "ebook_filename": "book.epub",
                "storyteller_uuid": "story-uuid-match-real",
            },
        )

        self.assertEqual(response.status_code, 302)
        self.mock_container.mock_database_service.save_book.assert_called_once()
        saved_book = self.mock_container.mock_database_service.save_book.call_args[0][0]
        self.assertEqual(saved_book.storyteller_uuid, "story-uuid-match-real")
        self.assertEqual(saved_book.transcript_source, "storyteller")
        self.assertIsNotNone(saved_book.transcript_file)
        self.assertTrue(Path(saved_book.transcript_file).exists())

    @patch("src.web_server.ingest_storyteller_transcripts", return_value=None)
    @patch("src.web_server.get_kosync_id_for_ebook", side_effect=[None, "hash-match-story-fallback"])
    def test_match_storyteller_uuid_falls_back_to_artifact_hash_when_original_missing(self, _mock_kosync, _mock_ingest):
        self.mock_container.mock_storyteller_client.download_slim_book.return_value = True
        self.mock_container.mock_booklore_client.find_book_by_filename.return_value = None

        response = self.client.post(
            "/match",
            data={
                "audiobook_id": "ab-1",
                "ebook_filename": "book.epub",
                "storyteller_uuid": "story-uuid-match-fallback",
            },
        )

        self.assertEqual(response.status_code, 302)
        saved_book = self.mock_container.mock_database_service.save_book.call_args[0][0]
        self.assertEqual(saved_book.kosync_doc_id, "hash-match-story-fallback")
        call_args = [call.args for call in _mock_kosync.call_args_list]
        self.assertEqual(call_args[0], ("book.epub", None))
        self.assertEqual(call_args[1], ("storyteller_story-uuid-match-fallback.epub",))

    @patch("src.web_server.get_kosync_id_for_ebook", return_value="hash-forge-1")
    def test_match_forge_action_only_stages(self, _mock_kosync):
        self.mock_container.mock_storyteller_client.is_configured.return_value = True
        response = self.client.post(
            "/match",
            data={
                "action": "forge_match",
                "audiobook_id": "ab-1",
                "ebook_filename": "source.epub",
                "source_type": "Booklore",
                "source_id": "42",
                "source_path": "",
            },
        )

        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.location.endswith("/"))

        self.mock_container.mock_database_service.save_book.assert_called_once()
        staged_book = self.mock_container.mock_database_service.save_book.call_args[0][0]
        self.assertEqual(staged_book.abs_id, "ab-1")
        self.assertEqual(staged_book.ebook_filename, "source.epub")
        self.assertEqual(staged_book.kosync_doc_id, "hash-forge-1")
        self.assertEqual(staged_book.status, "forging")

        self.mock_container.mock_forge_service.start_auto_forge_match.assert_called_once()
        kwargs = self.mock_container.mock_forge_service.start_auto_forge_match.call_args.kwargs
        self.assertEqual(kwargs["abs_id"], "ab-1")
        self.assertEqual(kwargs["original_filename"], "source.epub")
        self.assertEqual(kwargs["original_hash"], "hash-forge-1")

        # Route should stage only; final linking side effects happen after forge completion.
        self.mock_container.mock_abs_client.add_to_collection.assert_not_called()
        self.mock_container.mock_booklore_client.add_to_shelf.assert_not_called()

    @patch("src.web_server.get_kosync_id_for_ebook", return_value="hash-forge-hardlink")
    def test_match_forge_action_forwards_stage_mode(self, _mock_kosync):
        self.mock_container.mock_storyteller_client.is_configured.return_value = True
        response = self.client.post(
            "/match",
            data={
                "action": "forge_match",
                "audiobook_id": "ab-1",
                "ebook_filename": "source.epub",
                "source_type": "Booklore",
                "source_id": "42",
                "source_path": "",
                "forge_stage_mode": "hardlink",
            },
        )

        self.assertEqual(response.status_code, 302)
        kwargs = self.mock_container.mock_forge_service.start_auto_forge_match.call_args.kwargs
        self.assertEqual(kwargs["stage_mode"], "hardlink")

    def test_forge_process_forwards_stage_mode(self):
        self.mock_container.mock_storyteller_client.is_configured.return_value = True
        response = self.client.post(
            "/api/forge/process",
            json={
                "abs_id": "ab-1",
                "text_item": {"source": "Booklore", "booklore_id": "42"},
                "forge_stage_mode": "hardlink",
            },
        )

        self.assertEqual(response.status_code, 202)
        self.mock_container.mock_forge_service.start_manual_forge.assert_called_once_with(
            "ab-1",
            {"source": "Booklore", "booklore_id": "42"},
            "Regression Book",
            "Test Author",
            stage_mode="hardlink",
        )

    def test_new_bookorbit_audio_mappings_refused_while_bookorbit_audio_is_off(self):
        """#705: stale Discover entries and queued matches must not create a BookOrbit audio mapping."""
        db = self.mock_container.mock_database_service
        db.get_book.return_value = None
        db.get_book_by_audio_source.return_value = None
        with patch.dict(os.environ, {"BOOKORBIT_AUDIO_ENABLED": "false"}), self.app.test_request_context():
            only = web_server._create_or_update_audio_only_mapping(
                audio_source="BookOrbit", audio_source_id="7264", audio_title="Example")
            paired = web_server._create_or_update_library_audio_mapping(
                audio_source="BookOrbit", audio_source_id="7264", audio_title="Example",
                audio_cover_url=None, audio_duration=None, audio_provider_book_id=None,
                audio_provider_file_id=None, ebook_filename="Example.epub", ebook_source="BookOrbit",
                ebook_source_id="7265", storyteller_uuid=None)
        for saved, message, code in (only, paired):
            self.assertIsNone(saved)
            self.assertEqual(code, 409)
            self.assertIn("BookOrbit audiobooks are turned off", message)
        db.save_book.assert_not_called()

    def test_existing_bookorbit_audio_mapping_still_updates_while_bookorbit_audio_is_off(self):
        db = self.mock_container.mock_database_service
        db.get_book.return_value = Book(abs_id="bookorbit:7264", audio_source="BookOrbit", audio_source_id="7264",
                                        sync_mode="audiobook_only", status="active")
        db.save_book.side_effect = lambda book: book
        self.mock_container.mock_bookorbit_client.get_audiobook_info.return_value = {"duration_seconds": 100.0}
        with patch.dict(os.environ, {"BOOKORBIT_AUDIO_ENABLED": "false"}), self.app.test_request_context():
            saved, message, _code = web_server._create_or_update_audio_only_mapping(
                audio_source="BookOrbit", audio_source_id="7264", audio_title="Example")
        self.assertIsNotNone(saved, message)

    def test_forge_search_audio_omits_bookorbit_while_bookorbit_audio_is_off(self):
        self.mock_container.mock_bookorbit_client.search_audiobooks.return_value = [{"id": "7", "title": "Orbit Audio"}]
        self.mock_container.mock_abs_client.get_all_audiobooks.return_value = []
        counts = {}
        for value in ("true", "false"):
            with patch.dict(os.environ, {"BOOKORBIT_AUDIO_ENABLED": value}):
                payload = self.client.get("/api/forge/search_audio?q=orbit").get_json()
            counts[value] = sum(1 for row in payload if row["audio_source"] == "BookOrbit")
        self.assertEqual(counts, {"true": 1, "false": 0})

    def test_forge_search_audio_includes_booklore_results(self):
        self.mock_container.mock_booklore_client.search_audiobooks.return_value = [
            {
                "id": "42",
                "title": "BookLore Audio",
                "authors": "BookLore Author",
                "audiobookInfo": {
                    "tracks": [{"sizeBytes": 1048576}, {"sizeBytes": 1048576}],
                },
            }
        ]
        self.mock_container.mock_abs_client.get_all_audiobooks.return_value = []

        response = self.client.get("/api/forge/search_audio?q=booklore")

        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertEqual(len(payload), 1)
        self.assertEqual(payload[0]["audio_source"], "BookLore")
        self.assertEqual(payload[0]["audio_source_id"], "42")
        self.assertEqual(payload[0]["id"], "booklore:42")

    def test_forge_process_booklore_audio_uses_bridge_key_and_audio_kwargs(self):
        self.mock_container.mock_storyteller_client.is_configured.return_value = True
        self.mock_container.mock_booklore_client.get_book_by_id.return_value = {
            "id": "42",
            "title": "BookLore Audio",
            "authors": "BookLore Author",
        }

        response = self.client.post(
            "/api/forge/process",
            json={
                "abs_id": "booklore:42",
                "audio_source": "BookLore",
                "audio_source_id": "42",
                "text_item": {"source": "Booklore", "booklore_id": "77"},
                "forge_stage_mode": "hardlink",
            },
        )

        self.assertEqual(response.status_code, 202)
        self.mock_container.mock_forge_service.start_manual_forge.assert_called_once_with(
            "booklore:42",
            {"source": "Booklore", "booklore_id": "77"},
            "BookLore Audio",
            "BookLore Author",
            audio_source="BookLore",
            audio_source_id="42",
            stage_mode="hardlink",
        )

    @patch("src.web_server.get_kosync_id_for_ebook", return_value="hash-forge-booklore")
    def test_match_forge_booklore_uses_bridge_key_identity(self, _mock_kosync):
        self.mock_container.mock_storyteller_client.is_configured.return_value = True
        response = self.client.post(
            "/match",
            data={
                "action": "forge_match",
                "audio_source": "BookLore",
                "audio_source_id": "42",
                "audio_title": "BookLore Forge",
                "ebook_filename": "source.epub",
                "source_type": "Booklore",
                "source_id": "42",
                "source_path": "",
            },
        )

        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.location.endswith("/"))

        self.mock_container.mock_database_service.save_book.assert_called_once()
        staged_book = self.mock_container.mock_database_service.save_book.call_args[0][0]
        self.assertEqual(staged_book.abs_id, "booklore:42")
        self.assertEqual(staged_book.audio_source, "BookLore")
        self.assertEqual(staged_book.status, "forging")

        self.mock_container.mock_forge_service.start_auto_forge_match.assert_called_once()
        kwargs = self.mock_container.mock_forge_service.start_auto_forge_match.call_args.kwargs
        self.assertEqual(kwargs["abs_id"], "booklore:42")
        self.assertEqual(kwargs["audio_source"], "BookLore")
        self.assertEqual(kwargs["audio_source_id"], "42")

    def test_storyteller_configuration_controls_forge_ui(self):
        self.client.post(
            "/add-book",
            data={
                "action": "add_to_queue",
                "audiobook_id": "ab-1",
                "audio_source": "ABS",
                "audio_source_id": "ab-1",
                "ebook_filename": "source.epub",
                "ebook_display_name": "Source Book",
                "ebook_source": "Booklore",
                "ebook_source_id": "42",
            },
        )

        html = self.client.get("/suggestions").get_data(as_text=True)
        self.assertIn("Match All (1)", html)
        self.assertNotIn("Create Storyteller Edition", html)
        self.assertNotIn('id="forgeStageModal"', html)

        fragment = self.client.post(
            "/suggestions",
            data={"action": "remove_from_queue", "abs_id": "not-in-queue"},
            headers={"X-Requested-With": "XMLHttpRequest"},
        ).get_data(as_text=True)
        self.assertIn("Match All (1)", fragment)
        self.assertNotIn("Create Storyteller Edition", fragment)

        self.mock_container.mock_storyteller_client.is_configured.return_value = True

        suggestions_html = self.client.get("/suggestions").get_data(as_text=True)
        self.assertIn("Create Storyteller Edition &amp; Match All (1)", suggestions_html)
        self.assertIn("Create Storyteller Edition Only", suggestions_html)
        self.assertIn('id="forgeStageModal"', suggestions_html)
        self.assertNotIn("Forge &amp; Match All", suggestions_html)

        fragment = self.client.post(
            "/suggestions",
            data={"action": "remove_from_queue", "abs_id": "not-in-queue"},
            headers={"X-Requested-With": "XMLHttpRequest"},
        ).get_data(as_text=True)
        self.assertIn("Create Storyteller Edition &amp; Match All (1)", fragment)

    def test_unconfigured_storyteller_preserves_queue_on_forge_posts(self):
        for path, action, redirect_suffix in (
            ("/add-book", "forge_and_match_queue", "/suggestions"),
            ("/add-book", "forge_only_queue", "/suggestions"),
            ("/suggestions", "forge_and_match_queue", "/suggestions"),
            ("/suggestions", "forge_only_queue", "/suggestions"),
        ):
            with self.subTest(path=path, action=action):
                web_server._match_queue_clear()
                self.client.post(
                    "/add-book",
                    data={
                        "action": "add_to_queue",
                        "audiobook_id": "ab-1",
                        "audio_source": "ABS",
                        "audio_source_id": "ab-1",
                        "ebook_filename": "source.epub",
                        "ebook_display_name": "Source Book",
                        "ebook_source": "Booklore",
                        "ebook_source_id": "42",
                    },
                )

                with patch("src.web_server._spawn_user_background") as mock_spawn:
                    response = self.client.post(path, data={"action": action})

                self.assertEqual(response.status_code, 302)
                self.assertTrue(response.location.endswith(redirect_suffix))
                self.assertEqual(len(web_server._load_match_queue()), 1)
                mock_spawn.assert_not_called()

    def test_unconfigured_storyteller_rejects_legacy_forge_endpoints(self):
        api_response = self.client.post(
            "/api/forge/process",
            json={
                "abs_id": "ab-1",
                "text_item": {"source": "Booklore", "booklore_id": "42"},
            },
        )
        self.assertEqual(api_response.status_code, 409)
        self.assertEqual(api_response.get_json()["error"], "Storyteller is not configured")

        match_response = self.client.post(
            "/match",
            data={
                "action": "forge_match",
                "audiobook_id": "ab-1",
                "ebook_filename": "source.epub",
                "source_type": "Booklore",
                "source_id": "42",
            },
        )
        self.assertEqual(match_response.status_code, 409)
        self.assertIn("Storyteller is not configured", match_response.get_data(as_text=True))
        self.mock_container.mock_forge_service.start_manual_forge.assert_not_called()
        self.mock_container.mock_forge_service.start_auto_forge_match.assert_not_called()
        self.mock_container.mock_database_service.save_book.assert_not_called()

    @patch("src.web_server.get_kosync_id_for_ebook", return_value="hash-batch-1")
    def test_batch_match_add_and_process_queue(self, _mock_kosync):
        add_response = self.client.post(
            "/batch-match",
            data={
                "action": "add_to_queue",
                "audiobook_id": "ab-1",
                "ebook_filename": "batch.epub",
                "ebook_display_name": "Batch Book",
                "ebook_source_path": "/books/Author/Batch/batch.epub",
            },
        )
        self.assertEqual(add_response.status_code, 302)

        queue = web_server._load_match_queue()
        self.assertEqual(len(queue), 1)
        self.assertEqual(queue[0]["abs_id"], "ab-1")

        process_response = self.client.post(
            "/batch-match",
            data={"action": "process_queue"},
        )
        self.assertEqual(process_response.status_code, 302)
        self.assertTrue(process_response.location.endswith("/"))

        self.mock_container.mock_database_service.save_book.assert_called_once()
        processed_book = self.mock_container.mock_database_service.save_book.call_args[0][0]
        self.assertEqual(processed_book.abs_id, "ab-1")
        self.assertEqual(processed_book.ebook_filename, "batch.epub")
        self.assertEqual(processed_book.kosync_doc_id, "hash-batch-1")
        self.assertEqual(
            _mock_kosync.call_args.kwargs.get("source_path"),
            "/books/Author/Batch/batch.epub",
        )

        self.assertEqual(web_server._load_match_queue(), [])

    def test_batch_match_audio_only_queue_creates_active_audio_mapping(self):
        self.mock_container.mock_database_service.get_book_by_audio_source.return_value = None
        self.mock_container.mock_database_service.save_book.side_effect = lambda book: book

        add_response = self.client.post(
            "/batch-match",
            data={
                "action": "add_to_queue",
                "audiobook_id": "ab-1",
                "audio_source": "ABS",
                "audio_source_id": "ab-1",
                "audio_title": "Regression Book",
                "audio_duration": "3600",
                "audio_only": "true",
            },
        )
        self.assertEqual(add_response.status_code, 302)
        queue = web_server._load_match_queue()
        self.assertEqual(len(queue), 1)
        self.assertTrue(queue[0]["audio_only"])
        self.assertEqual(queue[0]["ebook_filename"], "")

        process_response = self.client.post(
            "/batch-match",
            data={"action": "process_queue"},
        )
        self.assertEqual(process_response.status_code, 302)
        processed_book = self.mock_container.mock_database_service.save_book.call_args[0][0]
        self.assertEqual(processed_book.abs_id, "ab-1")
        self.assertEqual(processed_book.sync_mode, "audiobook_only")
        self.assertEqual(processed_book.status, "active")
        self.assertIsNone(processed_book.ebook_filename)
        self.assertEqual(web_server._load_match_queue(), [])

    def test_batch_match_audio_only_queue_succeeds_when_abs_lookup_misses(self):
        """The audio-only Add-to-Queue path must trust the title/duration already
        submitted from the rendered audiobook card rather than hard-requiring a
        fresh get_audiobooks_conditionally() lookup to resolve `audiobook_id`.

        That lookup returns a differently-shaped list (raw ABS dicts) than the one
        the card was actually rendered from (AudioResult records via
        get_searchable_audiobooks/_search_audiobooks_with_fallback), so a lookup
        miss is expected in real usage. Before the fix, any miss silently dropped
        the whole submission before it ever reached _match_queue_add -- no queue
        item, no error.
        """
        self.mock_container.mock_database_service.get_book_by_audio_source.return_value = None
        self.mock_container.mock_database_service.save_book.side_effect = lambda book: book

        # This id deliberately does NOT appear in MockContainer's
        # get_all_audiobooks() mock, simulating the real-world lookup miss.
        add_response = self.client.post(
            "/batch-match",
            data={
                "action": "add_to_queue",
                "audiobook_id": "ab-not-in-full-library-dump",
                "audio_source": "ABS",
                "audio_source_id": "ab-not-in-full-library-dump",
                "audio_title": "Untracked Audiobook",
                "audio_duration": "5400",
                "audio_only": "true",
            },
        )
        self.assertEqual(add_response.status_code, 302)

        queue = web_server._load_match_queue()
        self.assertEqual(len(queue), 1)
        self.assertTrue(queue[0]["audio_only"])
        self.assertEqual(queue[0]["abs_title"], "Untracked Audiobook")
        self.assertEqual(queue[0]["duration"], 5400.0)
        self.assertEqual(queue[0]["ebook_filename"], "")

    def test_create_app_wires_the_background_job_to_the_readalong_dispatcher(self):
        """Without this wiring the background job's hook is a silent no-op."""
        self.assertEqual(
            self.mock_container.mock_sync_manager.readalong_intent_dispatcher,
            self.mock_container.mock_forge_service.generate_readalong_if_requested,
        )

    def _match_all_library_audio(self, audio_source="BookOrbit", readalong="on"):
        """Add to Queue with a library audiobook + ebook (optionally ticking "Also
        generate a read-along EPUB"), then Match All, with the background spawn
        run inline -- the Storyteller-free path end to end."""
        form = {
            "action": "add_to_queue",
            "audiobook_id": "5143",
            "audio_source": audio_source,
            "audio_source_id": "5143",
            "audio_title": "Readalong Book",
            "audio_duration": "3600",
            "ebook_filename": "readalong.epub",
            "ebook_source": audio_source,
            "ebook_source_id": "2171",
        }
        if readalong:
            form["readalong_epub_requested"] = readalong
        self.assertEqual(self.client.post("/batch-match", data=form).status_code, 302)
        with patch("src.web_server.resolve_series_details", return_value=None), patch.object(
            web_server, "_spawn_user_background",
            side_effect=lambda fn, *args, **_kwargs: fn(*args),
        ):
            response = self.client.post("/batch-match", data={"action": "process_queue"})
        self.assertEqual(response.status_code, 302)

    @patch("src.web_server.get_kosync_id_for_ebook", return_value="hash-readalong-1")
    def test_match_all_records_the_readalong_request_for_a_new_bookorbit_match(self, _mock_kosync):
        """Reported bug: Match All dropped the checkbox, so only the Storyteller
        forge path ever generated a read-along. A new match is queued for
        alignment, so the request is recorded and left for the background job."""
        db = self.mock_container.mock_database_service
        saved = {}
        db.get_book.side_effect = lambda abs_id: saved.get(abs_id)
        db.get_book_by_audio_source.return_value = None
        db.has_alignment.return_value = False
        db.save_book.side_effect = lambda book: saved.setdefault(book.abs_id, book)
        forge = self.mock_container.mock_forge_service

        self._match_all_library_audio()

        db.set_readalong_epub_requested.assert_called_once_with("bookorbit:5143", True)
        self.assertEqual(saved["bookorbit:5143"].status, "pending")
        forge.generate_readalong_if_requested.assert_not_called()

    @patch("src.web_server.get_kosync_id_for_ebook", return_value="hash-readalong-1")
    def test_match_all_dispatches_the_readalong_now_for_an_already_aligned_rematch(self, _mock_kosync):
        """A re-match whose alignment still applies stays active and never
        re-runs the background job, so the request is dispatched immediately."""
        from src.db.models import Book

        existing = Book(
            abs_id="bookorbit:5143", abs_title="Readalong Book", audio_source="BookOrbit",
            audio_source_id="5143", ebook_filename="readalong.epub", ebook_source="BookOrbit",
            ebook_source_id="2171", kosync_doc_id="hash-readalong-1", status="active",
        )
        db = self.mock_container.mock_database_service
        db.get_book.return_value = existing
        db.get_book_by_audio_source.return_value = existing
        db.has_alignment.return_value = True
        db.save_book.side_effect = lambda book: book
        forge = self.mock_container.mock_forge_service

        self._match_all_library_audio()

        db.set_readalong_epub_requested.assert_called_once_with("bookorbit:5143", True)
        forge.generate_readalong_if_requested.assert_called_once()
        self.assertEqual(forge.generate_readalong_if_requested.call_args.args[0].abs_id, "bookorbit:5143")

    @patch("src.web_server.get_kosync_id_for_ebook", return_value="hash-readalong-1")
    def test_match_all_without_the_checkbox_records_nothing(self, _mock_kosync):
        db = self.mock_container.mock_database_service
        db.get_book.return_value = None
        db.get_book_by_audio_source.return_value = None
        db.save_book.side_effect = lambda book: book

        self._match_all_library_audio(readalong=None)

        db.set_readalong_epub_requested.assert_not_called()
        self.mock_container.mock_forge_service.generate_readalong_if_requested.assert_not_called()

    @patch("src.web_server.get_kosync_id_for_ebook", return_value="hash-readalong-1")
    def test_match_all_ignores_the_readalong_request_for_non_bookorbit_audio(self, _mock_kosync):
        """Read-alongs are delivered into BookOrbit; Grimmory audio is not eligible."""
        db = self.mock_container.mock_database_service
        db.get_book.return_value = None
        db.get_book_by_audio_source.return_value = None
        db.save_book.side_effect = lambda book: book

        self._match_all_library_audio(audio_source="BookLore")

        db.set_readalong_epub_requested.assert_not_called()

    def test_suggestions_queue_readalong_box_marks_only_bookorbit_items(self):
        self.mock_container.mock_storyteller_client.is_configured.return_value = True
        for action in ("process_queue", "forge_and_match_queue"):
            for flag, expected in ((None, None), ("true", True)):
                with self.subTest(action=action, flag=flag):
                    items = [{"abs_id": "bo-1", "audio_source": "BookOrbit"},
                             {"abs_id": "ab-1", "audio_source": "ABS"}]
                    data = {"action": action}
                    if flag:
                        data["readalong_epub_requested"] = flag
                    with patch.object(web_server, "_match_queue_drain", return_value=items),                             patch.object(web_server, "_spawn_user_background") as mock_spawn:
                        self.client.post("/suggestions", data=data)
                    queued = mock_spawn.call_args.args[1]
                    self.assertEqual(queued[0].get("readalong_epub_requested"), expected)
                    self.assertIsNone(queued[1].get("readalong_epub_requested"))

    def test_queue_panel_offers_readalong_box_only_with_bookorbit_items(self):
        template = self.client.application.jinja_env.get_template("_match_queue_panel.html")
        with_bookorbit = template.render(queue=[{"abs_id": "bo-1", "audio_source": "BookOrbit"}])
        abs_only = template.render(queue=[{"abs_id": "ab-1", "audio_source": "ABS"}])
        self.assertIn('id="queueReadalongCheckbox"', with_bookorbit)
        self.assertNotIn('id="queueReadalongCheckbox"', abs_only)

    @patch("src.web_server._create_audio_only_mapping_from_queue_item")
    def test_suggestions_drains_shared_audio_only_queue(self, mock_audio_only):
        self.client.post(
            "/add-book",
            data={
                "action": "add_to_queue",
                "audiobook_id": "ab-1",
                "audio_source": "ABS",
                "audio_source_id": "ab-1",
                "audio_title": "Regression Book",
                "audio_duration": "3600",
                "audio_only": "true",
            },
        )

        with patch.object(
            web_server, "_match_queue_drain", wraps=web_server._match_queue_drain
        ) as mock_drain, patch.object(
            web_server,
            "_spawn_user_background",
            side_effect=lambda fn, *args, **_kwargs: fn(*args),
        ) as mock_spawn:
            response = self.client.post("/suggestions", data={"action": "process_queue"})

        self.assertEqual(response.status_code, 302)
        mock_drain.assert_called_once_with()
        self.assertIs(mock_spawn.call_args.args[0], web_server._process_batch_queue)
        self.assertEqual(mock_spawn.call_args.kwargs["label"], "batch-match-process")
        mock_audio_only.assert_called_once()
        self.assertTrue(mock_audio_only.call_args.args[0]["audio_only"])
        self.assertEqual(web_server._load_match_queue(), [])

    @patch("src.web_server._create_audio_only_mapping_from_queue_item")
    def test_forge_queue_actions_route_audio_only_items_without_forging(self, mock_audio_only):
        item = {
            "audio_only": True,
            "audio_source": "ABS",
            "audio_source_id": "ab-1",
            "abs_id": "ab-1",
            "abs_title": "Regression Book",
        }

        web_server._process_forge_match_queue([item])
        web_server._process_forge_only_queue([item])

        self.assertEqual(mock_audio_only.call_count, 2)
        self.mock_container.mock_forge_service.start_manual_forge.assert_not_called()

    def test_forge_only_completes_bookfusion_shelf_watch_approval(self):
        # An ordinary BookFusion link has no explicit watched-ebook approval.
        pending = Mock(
            origin="shelf_watch",
            origin_metadata={
                "source_name": "BookOrbit",
                "grimmory_filename": "bookorbit-origin.epub",
            },
        )
        self.mock_container.mock_database_service.get_pending_suggestion.side_effect = (
            lambda key, **_kw: pending if key == "ab-1" else None
        )

        with patch.dict(
            os.environ, {"BOOKORBIT_SHELF_WATCH_NAME": "Reading Next"}, clear=False
        ), patch(
            "src.web_server._create_or_update_bookfusion_progress_mapping",
            return_value=(Mock(abs_id="ab-1"), None, None),
        ) as mapper:
            web_server._process_forge_only_queue([
                {
                    "abs_id": "ab-1",
                    "abs_title": "Regression Book",
                    "audio_source": "ABS",
                    "audio_source_id": "ab-1",
                    "ebook_filename": "bookfusion.epub",
                    "ebook_source": "BookFusion",
                    "ebook_source_id": "bf-77",
                }
            ])

        mapper.assert_called_once()
        self.mock_container.mock_bookorbit_client.move_between_shelves.assert_not_called()
        self.mock_container.mock_database_service.set_watch_suggestion_status.assert_not_called()
        self.mock_container.mock_forge_service.start_manual_forge.assert_not_called()

    @patch("src.web_server.get_kosync_id_for_ebook", return_value="hash-batch-forge-1")
    def test_batch_match_add_and_forge_queue_stages_standard_ebook(self, _mock_kosync):
        self.mock_container.mock_storyteller_client.is_configured.return_value = True
        add_response = self.client.post(
            "/batch-match",
            data={
                "action": "add_to_queue",
                "audiobook_id": "ab-1",
                "ebook_filename": "batch-forge.epub",
                "ebook_display_name": "Batch Forge",
                "ebook_source": "Booklore",
                "ebook_source_id": "42",
                "ebook_source_path": "",
            },
        )
        self.assertEqual(add_response.status_code, 302)

        queue = web_server._load_match_queue()
        self.assertEqual(len(queue), 1)
        self.assertIsNone(queue[0]["ebook_source_path"])

        process_response = self.client.post(
            "/batch-match",
            data={"action": "forge_and_match_queue"},
        )
        self.assertEqual(process_response.status_code, 302)
        self.assertTrue(process_response.location.endswith("/"))

        self.mock_container.mock_database_service.save_book.assert_called_once()
        staged_book = self.mock_container.mock_database_service.save_book.call_args[0][0]
        self.assertEqual(staged_book.abs_id, "ab-1")
        self.assertEqual(staged_book.status, "forging")
        self.assertEqual(staged_book.ebook_filename, "batch-forge.epub")

        self.mock_container.mock_forge_service.start_auto_forge_match.assert_called_once()
        forge_kwargs = self.mock_container.mock_forge_service.start_auto_forge_match.call_args.kwargs
        self.assertEqual(forge_kwargs["abs_id"], "ab-1")
        self.assertEqual(forge_kwargs["text_item"]["source"], "Booklore")
        self.assertEqual(forge_kwargs["text_item"]["booklore_id"], "42")

        self.mock_container.mock_abs_client.add_to_collection.assert_not_called()

        self.assertEqual(web_server._load_match_queue(), [])

    @patch("src.web_server.ingest_storyteller_transcripts", return_value=None)
    @patch("src.web_server.get_kosync_id_for_ebook", return_value="hash-batch-forge-story")
    def test_batch_match_forge_queue_storyteller_items_use_direct_match(self, _mock_kosync, _mock_ingest):
        self.mock_container.mock_storyteller_client.is_configured.return_value = True
        self.mock_container.mock_storyteller_client.download_slim_book.return_value = True

        add_response = self.client.post(
            "/batch-match",
            data={
                "action": "add_to_queue",
                "audiobook_id": "ab-1",
                "ebook_filename": "batch-story.epub",
                "ebook_display_name": "Batch Story",
                "storyteller_uuid": "story-uuid-batch-forge",
            },
        )
        self.assertEqual(add_response.status_code, 302)

        process_response = self.client.post(
            "/batch-match",
            data={"action": "forge_and_match_queue"},
        )
        self.assertEqual(process_response.status_code, 302)

        self.mock_container.mock_database_service.save_book.assert_called_once()
        processed_book = self.mock_container.mock_database_service.save_book.call_args[0][0]
        self.assertEqual(processed_book.status, "pending")
        self.assertEqual(processed_book.storyteller_uuid, "story-uuid-batch-forge")
        self.mock_container.mock_forge_service.start_auto_forge_match.assert_not_called()

    @patch("src.web_server.get_kosync_id_for_ebook", return_value="hash-batch-forge-booklore")
    def test_batch_match_forge_queue_booklore_uses_bridge_key_identity(self, _mock_kosync):
        self.mock_container.mock_storyteller_client.is_configured.return_value = True
        add_response = self.client.post(
            "/batch-match",
            data={
                "action": "add_to_queue",
                "audiobook_id": "",
                "audio_source": "BookLore",
                "audio_source_id": "42",
                "audio_title": "BookLore Batch Forge",
                "audio_cover_url": "/api/booklore/audiobook-cover/42",
                "audio_duration": "5123",
                "audio_provider_book_id": "42",
                "audio_provider_file_id": "991",
                "ebook_filename": "booklore-source.epub",
                "ebook_display_name": "BookLore Source",
                "ebook_source": "Booklore",
                "ebook_source_id": "6798",
            },
        )
        self.assertEqual(add_response.status_code, 302)

        process_response = self.client.post(
            "/batch-match",
            data={"action": "forge_and_match_queue"},
        )
        self.assertEqual(process_response.status_code, 302)

        self.mock_container.mock_database_service.save_book.assert_called_once()
        staged_book = self.mock_container.mock_database_service.save_book.call_args[0][0]
        self.assertEqual(staged_book.abs_id, "booklore:42")
        self.assertEqual(staged_book.audio_source, "BookLore")
        self.assertEqual(staged_book.status, "forging")

        self.mock_container.mock_forge_service.start_auto_forge_match.assert_called_once()
        kwargs = self.mock_container.mock_forge_service.start_auto_forge_match.call_args.kwargs
        self.assertEqual(kwargs["abs_id"], "booklore:42")
        self.assertEqual(kwargs["audio_source"], "BookLore")
        self.assertEqual(kwargs["audio_source_id"], "42")

    @patch("src.web_server.ingest_storyteller_transcripts", return_value=None)
    @patch("src.web_server.get_kosync_id_for_ebook", return_value="hash-batch-story-1")
    def test_batch_match_storyteller_uuid_preserves_storyteller_source(self, _mock_kosync, _mock_ingest):
        self.mock_container.mock_storyteller_client.download_slim_book.return_value = True

        add_response = self.client.post(
            "/batch-match",
            data={
                "action": "add_to_queue",
                "audiobook_id": "ab-1",
                "ebook_filename": "batch-original.epub",
                "ebook_display_name": "Batch Story",
                "storyteller_uuid": "story-uuid-1",
            },
        )
        self.assertEqual(add_response.status_code, 302)

        process_response = self.client.post(
            "/batch-match",
            data={"action": "process_queue"},
        )
        self.assertEqual(process_response.status_code, 302)

        self.mock_container.mock_database_service.save_book.assert_called_once()
        processed_book = self.mock_container.mock_database_service.save_book.call_args[0][0]
        self.assertEqual(processed_book.storyteller_uuid, "story-uuid-1")
        self.assertEqual(processed_book.transcript_source, "storyteller")
        self.assertIsNone(processed_book.transcript_file)

        self.assertEqual(web_server._load_match_queue(), [])

    @patch("src.web_server.get_kosync_id_for_ebook", return_value="hash-batch-story-real")
    def test_batch_match_storyteller_uuid_real_ingest_persists_manifest(self, _mock_kosync):
        self._prepare_storyteller_assets("Regression Book", chapter_count=2)
        self._set_abs_chapters(chapter_count=2)
        self.mock_container.mock_storyteller_client.download_slim_book.return_value = True

        add_response = self.client.post(
            "/batch-match",
            data={
                "action": "add_to_queue",
                "audiobook_id": "ab-1",
                "ebook_filename": "batch-original.epub",
                "ebook_display_name": "Batch Story Real",
                "storyteller_uuid": "story-uuid-batch-real",
            },
        )
        self.assertEqual(add_response.status_code, 302)

        process_response = self.client.post("/batch-match", data={"action": "process_queue"})
        self.assertEqual(process_response.status_code, 302)

        self.mock_container.mock_database_service.save_book.assert_called_once()
        saved_book = self.mock_container.mock_database_service.save_book.call_args[0][0]
        self.assertEqual(saved_book.storyteller_uuid, "story-uuid-batch-real")
        self.assertEqual(saved_book.transcript_source, "storyteller")
        self.assertIsNotNone(saved_book.transcript_file)
        self.assertTrue(Path(saved_book.transcript_file).exists())

    @patch("src.web_server.ingest_storyteller_transcripts", return_value=None)
    @patch("src.web_server.get_kosync_id_for_ebook", side_effect=[None, "hash-batch-story-fallback"])
    def test_batch_match_storyteller_uuid_falls_back_to_artifact_hash_when_original_missing(self, _mock_kosync, _mock_ingest):
        self.mock_container.mock_storyteller_client.download_slim_book.return_value = True
        self.mock_container.mock_booklore_client.find_book_by_filename.return_value = None

        add_response = self.client.post(
            "/batch-match",
            data={
                "action": "add_to_queue",
                "audiobook_id": "ab-1",
                "ebook_filename": "batch-original.epub",
                "ebook_display_name": "Batch Story Fallback",
                "storyteller_uuid": "story-uuid-batch-fallback",
            },
        )
        self.assertEqual(add_response.status_code, 302)

        process_response = self.client.post("/batch-match", data={"action": "process_queue"})
        self.assertEqual(process_response.status_code, 302)

        saved_book = self.mock_container.mock_database_service.save_book.call_args[0][0]
        self.assertEqual(saved_book.kosync_doc_id, "hash-batch-story-fallback")
        call_args = [call.args for call in _mock_kosync.call_args_list]
        self.assertEqual(call_args[0], ("batch-original.epub", None))
        self.assertEqual(call_args[1], ("storyteller_story-uuid-batch-fallback.epub",))

    def test_batch_match_remove_from_queue(self):
        web_server._save_match_queue([
            {"abs_id": "ab-1"},
            {"abs_id": "ab-2"},
        ])

        response = self.client.post(
            "/batch-match",
            data={"action": "remove_from_queue", "abs_id": "ab-1"},
        )
        self.assertEqual(response.status_code, 302)

        queue = web_server._load_match_queue()
        self.assertEqual(len(queue), 1)
        self.assertEqual(queue[0]["abs_id"], "ab-2")

    def test_suggestions_queue_add_clear_xhr_returns_panel_fragment(self):
        # An XHR add/clear returns the re-rendered queue panel fragment (200) instead of a
        # redirect, so the page swaps it in place without reloading (preserving scroll).
        self.mock_container.mock_abs_client.get_all_audiobooks.reset_mock()
        add_response = self.client.post(
            "/suggestions",
            data={
                "action": "add_to_queue",
                "audiobook_id": "ab-1",
                "audio_source": "ABS",
                "audio_source_id": "ab-1",
                "ebook_filename": "suggested.epub",
                "ebook_display_name": "Suggested Book",
            },
            headers={"X-Requested-With": "XMLHttpRequest"},
        )
        self.assertEqual(add_response.status_code, 200)
        body = add_response.get_data(as_text=True)
        self.assertIn("Regression Book", body)
        self.assertIn("Match All", body)
        queue = web_server._load_match_queue()
        self.assertEqual(len(queue), 1)
        self.assertEqual(queue[0]["abs_title"], "Regression Book")
        self.assertEqual(queue[0]["duration"], 3600)
        self.mock_container.mock_abs_client.get_all_audiobooks.assert_called_once_with()

        clear_response = self.client.post(
            "/suggestions",
            data={"action": "clear_queue"},
            headers={"X-Requested-With": "XMLHttpRequest"},
        )
        self.assertEqual(clear_response.status_code, 200)
        self.assertIn("Queue is empty", clear_response.get_data(as_text=True))
        self.assertEqual(web_server._load_match_queue(), [])

    def test_match_form_aliases_and_ebook_only_work_across_routes(self):
        cases = (
            (51, "/add-book", {
                "audiobook_id": "ab-alias",
                "audio_source": "ABS",
                "audio_source_id": "ab-alias",
                "audio_title": "Alias Audio",
                "audio_duration": "90",
                "ebook_filename": "alias.epub",
                "source_type": "BookOrbit",
                "source_id": "bo-alias",
                "source_path": "/books/alias.epub",
            }, "ab-alias"),
            (52, "/suggestions", {
                "ebook_filename": "ebook-only.epub",
                "ebook_display_name": "Ebook Only",
                "source_type": "BookLore",
                "source_id": "bl-ebook-only",
                "source_path": "/books/ebook-only.epub",
            }, "ebook:ebook-only.epub"),
        )
        for user_id, endpoint, form_data, expected_id in cases:
            with self.subTest(endpoint=endpoint):
                self._post_as_user(
                    user_id, endpoint, {"action": "add_to_queue", **form_data}
                )
                item = self._load_queue_as_user(user_id)[0]
                self.assertEqual(item["abs_id"], expected_id)
                self.assertEqual(item["ebook_source"], form_data["source_type"])
                self.assertEqual(item["ebook_source_id"], form_data["source_id"])
                self.assertEqual(item["ebook_source_path"], form_data["source_path"])
        self.assertIsNone(self._load_queue_as_user(52)[0]["audio_source"])

    def test_suggestions_add_many_to_queue_bulk(self):
        # Bulk add posts suggestion keys; the server builds each queue item from its
        # cached suggestion's top match (used by "Add all exact" / "Add selected").
        with self.client.session_transaction() as session_data:
            session_data["suggestions_state_id"] = "state-bulk"
        with web_server.SUGGESTIONS_STATE_LOCK:
            web_server.SUGGESTIONS_STATE_STORE["state-bulk"] = {
                "owner": web_server._suggestions_cache_scope_key(),
                "scan_results": [],
                "scan_cache_by_abs": {
                    "ab-1": {
                        "bridge_key": "ab-1", "abs_id": "ab-1",
                        "audio_source": "ABS", "audio_source_id": "ab-1",
                        "audio_title": "Exact Audio", "audio_duration": 3600,
                        "audio_cover_url": "",
                        "matches": [{
                            "ebook_filename": "exact.epub", "display_name": "Exact Ebook",
                            "source": "Grimmory", "source_id": "g-1",
                            "source_path": "/books/x/exact.epub",
                            "score": 100.0, "match_reason": "same_folder",
                        }],
                    },
                    "ab-2": {
                        "bridge_key": "ab-2", "abs_id": "ab-2",
                        "audio_source": "ABS", "audio_source_id": "ab-2",
                        "audio_title": "Fuzzy Audio", "audio_duration": 3600,
                        "audio_cover_url": "",
                        "matches": [{
                            "ebook_filename": "fuzzy.epub", "display_name": "Fuzzy Ebook",
                            "source": "Grimmory", "source_id": "g-2",
                            "source_path": "", "score": 88.0,
                        }],
                    },
                },
                "scan_cache_no_match_abs_ids": [],
                "scan_last_stats": {},
                "scan_has_run": True,
                "updated_at": time.time(),
            }

        response = self.client.post(
            "/suggestions",
            data={"action": "add_many_to_queue", "bridge_keys": ["ab-1", "ab-2"]},
            headers={"X-Requested-With": "XMLHttpRequest"},
        )
        self.assertEqual(response.status_code, 200)

        queue = web_server._load_match_queue()
        self.assertEqual({item["bridge_key"] for item in queue}, {"ab-1", "ab-2"})
        exact_item = next(i for i in queue if i["bridge_key"] == "ab-1")
        self.assertEqual(exact_item["ebook_filename"], "exact.epub")
        self.assertEqual(exact_item["ebook_source"], "Grimmory")
        self.assertEqual(exact_item["ebook_source_path"], "/books/x/exact.epub")
        self.assertEqual(exact_item["storyteller_uuid"], "")

    def _as_user(self, user_id=7):
        token = web_server.set_current_user_id(user_id)
        self.addCleanup(web_server.reset_current_user_id, token)

    def _discovery_entries(self, tab="pairs"):
        response = self.client.get(f"/api/suggestions/discovery?tab={tab}")
        self.assertEqual(response.status_code, 200)
        return response.get_json()["entries"]

    def _bulk_guard_cache(self):
        evidence = {"author_agrees": True, "source": "BookOrbit", "score": 100.0}

        def suggestion(key, *matches):
            return {"bridge_key": key, "abs_id": key, "audio_source": "ABS", "audio_source_id": key,
                    "audio_title": key, "audio_duration": 3600, "audio_cover_url": "", "matches": list(matches)}

        with self.client.session_transaction() as session_data:
            session_data["suggestions_state_id"] = "state-guard"
        with web_server.SUGGESTIONS_STATE_LOCK:
            web_server.SUGGESTIONS_STATE_STORE["state-guard"] = {
                "owner": web_server._suggestions_cache_scope_key(),
                "scan_results": [],
                "scan_cache_by_abs": {
                    "ok": suggestion("ok", dict(evidence, ebook_filename="ok.epub", display_name="Ok",
                                                source_id="1", title_key="ok")),
                    "tie": suggestion(
                        "tie",
                        dict(evidence, ebook_filename="tie-a.epub", display_name="Tie A", source_id="2", title_key="a"),
                        dict(evidence, ebook_filename="tie-b.epub", display_name="Tie B", source_id="3", title_key="b")),
                    "local": suggestion("local", dict(evidence, ebook_filename="local.epub", display_name="Local",
                                                      source="Local File", source_id=None, title_key="local")),
                },
                "scan_cache_no_match_abs_ids": [],
                "scan_last_stats": {},
                "scan_has_run": True,
                "updated_at": time.time(),
            }

    def test_add_all_exact_rechecks_eligibility_on_the_server(self):
        self._bulk_guard_cache()
        response = self.client.post(
            "/suggestions",
            data={"action": "add_many_to_queue", "bulk_intent": "exact", "bridge_keys": ["ok", "tie", "local"]},
            headers={"X-Requested-With": "XMLHttpRequest"},
        )
        self.assertEqual(response.headers.get("X-Skipped-Manual"), "2")
        self.assertEqual({item["bridge_key"] for item in web_server._load_match_queue()}, {"ok"})

    def test_add_selected_skips_only_a_tie(self):
        self._bulk_guard_cache()
        response = self.client.post(
            "/suggestions",
            data={"action": "add_many_to_queue", "bridge_keys": ["ok", "tie", "local"]},
            headers={"X-Requested-With": "XMLHttpRequest"},
        )
        self.assertEqual(response.headers.get("X-Skipped-Manual"), "1")
        self.assertEqual({item["bridge_key"] for item in web_server._load_match_queue()}, {"ok", "local"})

    def test_add_all_exact_queues_the_same_unpaired_edition_as_the_pairs_tab(self):
        self._as_user()
        self._bulk_guard_cache()
        cache = web_server.SUGGESTIONS_STATE_STORE["state-guard"]["scan_cache_by_abs"]
        first, second = cache["tie"]["matches"]
        for match, file_id in ((first, "10"), (second, "20")):
            match.update(source="Grimmory", source_id="42", ebook_filename="Book.epub", source_file_id=file_id)
        web_server._save_persisted_suggestions_cache({"scan_cache_by_abs": cache, "scan_generation": "paired-ebook-test"})
        db = self.mock_container.mock_database_service
        db.get_all_books.return_value = [
            Book(abs_id="other-audio", ebook_source="Booklore", ebook_source_id="42",
                 ebook_source_file_id="10", ebook_filename="Book.epub", sync_mode="audiobook"),
        ]
        entry = next(row for row in self._discovery_entries() if row["bridge_key"] == "tie")
        self.assertTrue(entry["bulk_eligible"])
        self.assertEqual([m["source_file_id"] for m in entry["matches"]], ["20"])
        response = self.client.post(
            "/suggestions", data={"action": "add_many_to_queue", "bridge_keys": ["tie"],
                                  "bulk_intent": "exact", "generation": "paired-ebook-test"},
            headers={"X-Requested-With": "XMLHttpRequest"},
        )
        self.assertEqual(response.status_code, 200)
        queued, = web_server._load_match_queue()
        client = self.mock_container.mock_booklore_client

        def download(book_id, filename, target, *, ebook_file_id):
            self.assertEqual((book_id, filename, ebook_file_id), ("42", "Book.epub", "20"))
            target.write_bytes(b"second edition")
            return True

        client.download_ebook_to_path.side_effect = download
        self.mock_container.mock_ebook_parser.get_kosync_id.return_value = "second-hash"
        web_server._process_batch_queue([queued])
        client.download_ebook_to_path.assert_called_once()
        saved = db.save_book.call_args.args[0]
        self.assertEqual((saved.ebook_source_file_id, saved.kosync_doc_id), ("20", "second-hash"))

    def test_suggestion_cards_mark_what_add_all_exact_will_take(self):
        self._as_user()
        self._bulk_guard_cache()
        with web_server.SUGGESTIONS_STATE_LOCK:
            cache = dict(web_server.SUGGESTIONS_STATE_STORE["state-guard"]["scan_cache_by_abs"])
        web_server._save_persisted_suggestions_cache({
            "scan_cache_by_abs": cache,
            "scan_cache_no_match_abs_ids": [],
            "scan_last_stats": {},
            "updated_at": time.time(),
        })
        entries = {entry["bridge_key"]: entry for entry in self._discovery_entries()}
        self.assertTrue(entries["ok"]["bulk_eligible"])
        self.assertFalse(entries["tie"]["bulk_eligible"])
        self.assertEqual(entries["tie"]["bulk_block_reason"], "tie")
        html = self.client.get("/suggestions").get_data(as_text=True)
        self.assertIn("Manual choice", html)
        self.assertIn("Two ebooks match equally", html)

    def test_suggestions_add_many_to_queue_uses_persisted_cache_after_restart(self):
        # #351 regression: bulk add must rehydrate from the persisted per-user cache
        # when the in-memory SUGGESTIONS_STATE_STORE is empty (container restart,
        # stale open tab). The handler sets a stale state_id in the session that
        # has no entry in the store, then posts action=add_many_to_queue.
        with self.client.session_transaction() as session_data:
            session_data["suggestions_state_id"] = "state-stale-restart"

        # Seed ONLY the persisted cache (global scope) with two 100-score suggestions.
        # The in-memory store remains empty, simulating a process restart.
        cache_payload = {
            "scan_cache_by_abs": {
                "ab-1": {
                    "bridge_key": "ab-1",
                    "abs_id": "ab-1",
                    "audio_source": "ABS",
                    "audio_source_id": "ab-1",
                    "audio_title": "Cached Exact One",
                    "audio_duration": 3600,
                    "audio_cover_url": "",
                    "matches": [{
                        "ebook_filename": "cached_exact_one.epub",
                        "display_name": "Cached Exact One",
                        "source": "Grimmory",
                        "source_id": "g-10",
                        "source_path": "/books/cached_exact_one.epub",
                        "score": 100.0,
                        "match_reason": "same_folder",
                    }],
                },
                "ab-2": {
                    "bridge_key": "ab-2",
                    "abs_id": "ab-2",
                    "audio_source": "ABS",
                    "audio_source_id": "ab-2",
                    "audio_title": "Cached Exact Two",
                    "audio_duration": 5400,
                    "audio_cover_url": "",
                    "matches": [{
                        "ebook_filename": "cached_exact_two.epub",
                        "display_name": "Cached Exact Two",
                        "source": "Grimmory",
                        "source_id": "g-11",
                        "source_path": "/books/cached_exact_two.epub",
                        "score": 100.0,
                        "match_reason": "same_folder",
                    }],
                },
            },
            "scan_cache_no_match_abs_ids": [],
            "scan_last_stats": {},
            "updated_at": time.time(),
        }
        web_server._save_persisted_suggestions_cache(cache_payload)

        response = self.client.post(
            "/suggestions",
            data={"action": "add_many_to_queue", "bridge_keys": ["ab-1", "ab-2"]},
            headers={"X-Requested-With": "XMLHttpRequest"},
        )
        self.assertEqual(response.status_code, 200)

        queue = web_server._load_match_queue()
        self.assertEqual({item["bridge_key"] for item in queue}, {"ab-1", "ab-2"})
        item1 = next(i for i in queue if i["bridge_key"] == "ab-1")
        self.assertEqual(item1["ebook_filename"], "cached_exact_one.epub")
        self.assertEqual(item1["ebook_source"], "Grimmory")
        self.assertEqual(item1["ebook_source_path"], "/books/cached_exact_one.epub")
        item2 = next(i for i in queue if i["bridge_key"] == "ab-2")
        self.assertEqual(item2["ebook_filename"], "cached_exact_two.epub")
        self.assertEqual(item2["ebook_source"], "Grimmory")
        self.assertEqual(item2["ebook_source_path"], "/books/cached_exact_two.epub")

    def test_suggestions_state_is_not_handed_to_the_next_reader_on_the_same_session(self):
        # A reader opening Discover for the first time saw the admin's pairs: login
        # keeps the browser session, so its state id still pointed at the admin's
        # newer scan, which the page then saved into the reader's own cache file.
        def as_user(user_id, fn):
            token = web_server.set_current_user_id(user_id)
            try:
                return fn()
            finally:
                web_server.reset_current_user_id(token)

        with self.app.test_request_context("/suggestions"):
            web_server.session["suggestions_state_id"] = "shared-browser"
            _, admin_state = as_user(1, web_server._get_suggestions_state)
            admin_state["scan_cache_by_abs"] = {"bookorbit:5111": {"bridge_key": "bookorbit:5111"}}
            admin_state["scanned_at"] = time.time()

            _, reader_state = as_user(2, web_server._get_suggestions_state)
            as_user(2, lambda: web_server._persist_suggestions_state(reader_state))
            reader_cache = as_user(2, web_server._load_persisted_suggestions_cache)
            _, admin_again = as_user(1, web_server._get_suggestions_state)

        self.assertEqual(reader_state["scan_cache_by_abs"], {})
        self.assertEqual(reader_cache["scan_cache_by_abs"], {})
        self.assertEqual(admin_again["scan_cache_by_abs"], {})

    def test_suggestions_add_many_to_queue_prefers_live_state_over_persisted_cache(self):
        # #351 fix: rehydrate must never clobber a fresh in-memory scan. Seed both
        # an in-memory state and a persisted cache for the same bridge key with
        # DIFFERENT ebook matches; the live state should win.
        with self.client.session_transaction() as session_data:
            session_data["suggestions_state_id"] = "state-live-wins"

        # In-memory state has ab-1 pointing at ebook A.
        with web_server.SUGGESTIONS_STATE_LOCK:
            web_server.SUGGESTIONS_STATE_STORE["state-live-wins"] = {
                "owner": web_server._suggestions_cache_scope_key(),
                "scan_results": [],
                "scan_cache_by_abs": {
                    "ab-1": {
                        "bridge_key": "ab-1",
                        "abs_id": "ab-1",
                        "audio_source": "ABS",
                        "audio_source_id": "ab-1",
                        "audio_title": "Live Scan Audio",
                        "audio_duration": 3600,
                        "audio_cover_url": "",
                        "matches": [{
                            "ebook_filename": "live_ebook.epub",
                            "display_name": "Live Ebook",
                            "source": "Grimmory",
                            "source_id": "g-live",
                            "source_path": "/books/live_ebook.epub",
                            "score": 95.0,
                            "match_reason": "fuzzy",
                        }],
                    },
                },
                "scan_cache_no_match_abs_ids": [],
                "scan_last_stats": {},
                "scan_has_run": True,
                "updated_at": time.time(),
            }

        # Persisted cache has ab-1 pointing at a DIFFERENT ebook B.
        cache_payload = {
            "scan_cache_by_abs": {
                "ab-1": {
                    "bridge_key": "ab-1",
                    "abs_id": "ab-1",
                    "audio_source": "ABS",
                    "audio_source_id": "ab-1",
                    "audio_title": "Cached Audio",
                    "audio_duration": 3600,
                    "audio_cover_url": "",
                    "matches": [{
                        "ebook_filename": "cached_ebook.epub",
                        "display_name": "Cached Ebook",
                        "source": "Grimmory",
                        "source_id": "g-cached",
                        "source_path": "/books/cached_ebook.epub",
                        "score": 100.0,
                        "match_reason": "same_folder",
                    }],
                },
            },
            "scan_cache_no_match_abs_ids": [],
            "scan_last_stats": {},
            "updated_at": time.time(),
        }
        web_server._save_persisted_suggestions_cache(cache_payload)

        response = self.client.post(
            "/suggestions",
            data={"action": "add_many_to_queue", "bridge_keys": ["ab-1"]},
            headers={"X-Requested-With": "XMLHttpRequest"},
        )
        self.assertEqual(response.status_code, 200)

        queue = web_server._load_match_queue()
        self.assertEqual(len(queue), 1)
        self.assertEqual(queue[0]["bridge_key"], "ab-1")
        # The queued item must carry the LIVE (in-memory) ebook, not the cached one.
        self.assertEqual(queue[0]["ebook_filename"], "live_ebook.epub")
        self.assertEqual(queue[0]["ebook_source"], "Grimmory")
        self.assertEqual(queue[0]["ebook_source_path"], "/books/live_ebook.epub")

    def _suggestion_card(self, key, title):
        return {
            "bridge_key": key,
            "abs_id": key,
            "audio_source": "ABS",
            "audio_source_id": key,
            "audio_title": title,
            "audio_duration": 3600,
            "audio_cover_url": "",
            "matches": [{
                "ebook_filename": f"{key}.epub",
                "display_name": title,
                "source": "Grimmory",
                "source_id": f"g-{key}",
                "source_path": f"/books/{key}.epub",
                "score": 95.0,
                "match_reason": "fuzzy",
            }],
        }

    def _open_session_behind_a_newer_scan(self):
        live = self._suggestion_card("ab-live", "Live Scan Audio")
        with self.client.session_transaction() as session_data:
            session_data["suggestions_state_id"] = "state-open"
        with web_server.SUGGESTIONS_STATE_LOCK:
            web_server.SUGGESTIONS_STATE_STORE["state-open"] = {
                "owner": web_server._suggestions_cache_scope_key(),
                "scan_results": [live],
                "scan_cache_by_abs": {"ab-live": live},
                "scan_cache_no_match_abs_ids": [],
                "scan_last_stats": {},
                "scanned_at": 100.0,
                "scan_has_run": True,
                "updated_at": time.time(),
            }

        self.addCleanup(lambda: web_server._suggestions_cache_file_path().unlink(missing_ok=True))
        web_server._save_persisted_suggestions_cache({
            "scan_cache_by_abs": {
                "ab-scheduled": self._suggestion_card("ab-scheduled", "Scheduled Scan Audio"),
            },
            "scan_cache_no_match_abs_ids": [],
            "scan_last_stats": {"scanned_new": 1, "reused_cached": 0},
            "scanned_at": 200.0,
        })

        mapped_book = Mock()
        mapped_book.abs_id = "ab-mapped"
        mapped_book.audio_source = "ABS"
        mapped_book.audio_source_id = "ab-mapped"
        self.mock_container.mock_database_service.get_all_books.return_value = [mapped_book]
        return live

    def test_suggestions_get_shows_newer_scan_over_live_state_and_keeps_it_persisted(self):
        self._as_user()
        self._open_session_behind_a_newer_scan()

        response = self.client.get("/suggestions")
        self.assertEqual(response.status_code, 200)

        titles = [entry["title"] for entry in self._discovery_entries()]
        self.assertIn("Scheduled Scan Audio", titles)
        self.assertNotIn("Live Scan Audio", titles)
        persisted = web_server._load_persisted_suggestions_cache()
        self.assertEqual(list(persisted["scan_cache_by_abs"]), ["ab-scheduled"])
        self.assertEqual(persisted["scanned_at"], 200.0)

    @patch("src.web_server._start_suggestions_scan_job", return_value="job-1")
    def test_suggestions_scan_reuses_newer_scan_instead_of_stale_session_cache(self, mock_start_job):
        self._open_session_behind_a_newer_scan()

        response = self.client.post(
            "/suggestions",
            data={"action": "scan"},
            headers={"X-Requested-With": "XMLHttpRequest"},
        )
        self.assertEqual(response.status_code, 200)

        cached = mock_start_job.call_args.kwargs["cached_suggestions_by_abs"]
        self.assertEqual(list(cached), ["ab-scheduled"])

    def _running_scan_as_user(self, owner_id, viewer_id, request):
        """Seed a running scan owned by owner_id, then make one request as viewer_id."""
        with web_server.SUGGESTIONS_SCAN_JOBS_LOCK:
            web_server.SUGGESTIONS_SCAN_JOBS["job-running"] = {
                "status": "running", "user_id": owner_id, "results": {}, "error": None,
                "progress": {"phase": "reranking", "percent": 60, "message": "Checking matches with local LLM 3/10..."},
                "started_at": time.time(), "updated_at": time.time(),
            }
        token = web_server.set_current_user_id(viewer_id)
        try:
            return request()
        finally:
            web_server.reset_current_user_id(token)

    def test_suggestions_page_shows_a_running_scan_the_session_lost(self):
        # Reported: after Full Refresh the page showed "No scan results yet" while the scan ran.
        html = self._running_scan_as_user(7, 7, lambda: self.client.get("/suggestions")).get_data(as_text=True)
        self.assertIn('class="scan-overlay show"', html)
        status = self._running_scan_as_user(7, 7, lambda: self.client.get("/api/suggestions/scan-status"))
        self.assertEqual(status.get_json()["status"], "running")

    def test_suggestions_page_ignores_another_users_running_scan(self):
        html = self._running_scan_as_user(8, 7, lambda: self.client.get("/suggestions")).get_data(as_text=True)
        self.assertNotIn('class="scan-overlay show"', html)

    def test_suggestions_scan_request_reuses_the_running_scan(self):
        response = self._running_scan_as_user(7, 7, lambda: self.client.post(
            "/suggestions", data={"action": "scan_full"}, headers={"X-Requested-With": "XMLHttpRequest"}))
        self.assertEqual(response.get_json()["job_id"], "job-running")
        self.assertEqual(list(web_server.SUGGESTIONS_SCAN_JOBS), ["job-running"])

    def test_suggestions_finished_session_scan_does_not_overwrite_newer_scan(self):
        self._as_user()
        live = self._open_session_behind_a_newer_scan()
        with self.client.session_transaction() as session_data:
            session_data["suggestions_scan_job_id"] = "job-open"
        with web_server.SUGGESTIONS_SCAN_JOBS_LOCK:
            web_server.SUGGESTIONS_SCAN_JOBS["job-open"] = {
                "status": "done",
                "results": {
                    "suggestions": [live],
                    "cache_by_abs": {"ab-live": live},
                    "no_match_abs_ids": [],
                    "stats": {"scanned_new": 1, "reused_cached": 0},
                },
                "error": None,
                "scanned_at": 100.0,
                "started_at": time.time(),
                "updated_at": time.time(),
            }

        response = self.client.get("/suggestions")
        self.assertEqual(response.status_code, 200)

        titles = [entry["title"] for entry in self._discovery_entries()]
        self.assertIn("Scheduled Scan Audio", titles)
        self.assertNotIn("Live Scan Audio", titles)
        persisted = web_server._load_persisted_suggestions_cache()
        self.assertEqual(list(persisted["scan_cache_by_abs"]), ["ab-scheduled"])

    def test_suggestions_get_rehydrates_scan_results_from_persisted_cache(self):
        # #351 fix: a GET to /suggestions after restart must render the cached
        # suggestions instead of the "No scan results yet" empty state.
        # Seed only the persisted cache, leave the store empty, and do NOT set a
        # state_id in the session (a fresh tab after restart gets a new state_id
        # with an empty default state, which rehydrate will populate).
        cache_payload = {
            "scan_cache_by_abs": {
                "ab-restored": {
                    "bridge_key": "ab-restored",
                    "abs_id": "ab-restored",
                    "audio_source": "ABS",
                    "audio_source_id": "ab-restored",
                    "audio_title": "Restored After Restart",
                    "audio_duration": 7200,
                    "audio_cover_url": "/covers/ab-restored.jpg",
                    "matches": [{
                        "ebook_filename": "restored.epub",
                        "display_name": "Restored Ebook",
                        "source": "Grimmory",
                        "source_id": "g-restored",
                        "source_path": "/books/restored.epub",
                        "score": 99.0,
                        "match_reason": "same_folder",
                    }],
                },
            },
            "scan_cache_no_match_abs_ids": [],
            "scan_last_stats": {"scanned_new": 1, "reused_cached": 0},
            "updated_at": time.time(),
        }
        self._as_user()
        web_server._save_persisted_suggestions_cache(cache_payload)

        # GET /suggestions with no prior state_id in session
        response = self.client.get("/suggestions")
        self.assertEqual(response.status_code, 200)

        # The restored suggestion is served by the discovery API, scan state is not "never scanned"
        body = self.client.get("/api/suggestions/discovery?tab=pairs").get_json()
        restored = [e for e in body["entries"] if e["suggestion_key"] == "pair:ab-restored"]
        self.assertEqual(len(restored), 1)
        self.assertEqual(restored[0]["title"], "Restored After Restart")
        self.assertNotEqual(body["scan"]["state"], "never_scanned")

    def test_suggestions_bulk_add_warns_when_scan_cache_is_empty(self):
        # #351 diagnosability: when BOTH the in-memory store AND the persisted
        # cache are empty, the bulk add must log a WARNING (not silently return
        # 200 with an empty queue). This catches misconfigurations and stale tabs.
        with self.client.session_transaction() as session_data:
            session_data["suggestions_state_id"] = "state-empty-both"

        # Ensure no persisted cache exists (setUp already clears DATA_DIR, but be explicit)
        global_cache = web_server._suggestions_cache_file_path()
        if global_cache.exists():
            global_cache.unlink()

        with self.assertLogs("src.web_server", level="WARNING") as cm:
            response = self.client.post(
                "/suggestions",
                data={"action": "add_many_to_queue", "bridge_keys": ["ab-missing"]},
                headers={"X-Requested-With": "XMLHttpRequest"},
            )

        self.assertEqual(response.status_code, 200)
        # Queue must remain empty
        queue = web_server._load_match_queue()
        self.assertEqual(queue, [])

        # A WARNING must be logged mentioning the missing cache entry
        warning_msgs = [rec.getMessage() for rec in cm.records if rec.levelno >= 30]
        self.assertTrue(
            any("scan cache had no entry for any of them" in msg for msg in warning_msgs),
            f"Expected warning about missing cache entries, got: {warning_msgs}",
        )

    @patch("src.web_server.get_kosync_id_for_ebook", return_value="hash-sugg-forge-1")
    def test_suggestions_forge_and_match_queue(self, _mock_kosync):
        self.mock_container.mock_storyteller_client.is_configured.return_value = True
        # The Suggestions page can run the same forge/match-all path as Add Book, so the
        # user no longer has to switch pages to process the queue.
        self.client.post(
            "/suggestions",
            data={
                "action": "add_to_queue",
                "audiobook_id": "ab-1",
                "audio_source": "ABS",
                "audio_source_id": "ab-1",
                "ebook_filename": "sugg-forge.epub",
                "ebook_display_name": "Sugg Forge",
                "ebook_source": "Booklore",
                "ebook_source_id": "55",
            },
        )
        self.assertEqual(len(web_server._load_match_queue()), 1)

        response = self.client.post("/suggestions", data={"action": "forge_and_match_queue"})
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.location.endswith("/"))
        self.assertEqual(web_server._load_match_queue(), [])
        self.mock_container.mock_forge_service.start_auto_forge_match.assert_called_once()

    @patch("src.web_server._start_suggestions_scan_job", return_value="job-1")
    def test_suggestions_scan_ajax_and_status(self, _mock_start_job):
        scan_response = self.client.post(
            "/suggestions",
            data={"action": "scan"},
            headers={"X-Requested-With": "XMLHttpRequest"},
        )
        self.assertEqual(scan_response.status_code, 200)
        payload = scan_response.get_json()
        self.assertTrue(payload["success"])
        self.assertEqual(payload["status"], "running")
        self.assertEqual(payload["job_id"], "job-1")

        with self.client.session_transaction() as session_data:
            self.assertEqual(session_data.get("suggestions_scan_job_id"), "job-1")

        with patch(
            "src.web.suggestions_scan_workflow._get_suggestions_scan_job",
            return_value={
                "status": "running",
                "error": None,
                "progress": {"phase": "scanning", "percent": 40},
            },
        ):
            status_response = self.client.get("/api/suggestions/scan-status")
            self.assertEqual(status_response.status_code, 200)
            status_payload = status_response.get_json()
            self.assertEqual(status_payload["status"], "running")
            self.assertEqual(status_payload["progress"]["percent"], 40)

        with patch(
            "src.web.suggestions_scan_workflow._get_suggestions_scan_job",
            return_value={
                "status": "done",
                "error": None,
                "progress": {"phase": "finalizing", "percent": 100},
                "results": {
                    "suggestions": [{"abs_id": "ab-1"}, {"abs_id": "ab-2"}],
                    "stats": {"scanned_new": 2, "reused_cached": 0},
                },
            },
        ):
            done_response = self.client.get("/api/suggestions/scan-status")
            self.assertEqual(done_response.status_code, 200)
            done_payload = done_response.get_json()
            self.assertEqual(done_payload["status"], "done")
            self.assertEqual(done_payload["count"], 2)
            self.assertEqual(done_payload["stats"]["scanned_new"], 2)

    @patch("src.web_server.render_template", return_value="ok")
    def test_suggestions_page_dedupes_same_source_title_author(self, _mock_render):
        import src.web_server as web_server

        self.mock_container.mock_database_service.get_all_books.return_value = []

        with self.client.session_transaction() as session_data:
            session_data["suggestions_state_id"] = "state-dedupe"

        with web_server.SUGGESTIONS_STATE_LOCK:
            web_server.SUGGESTIONS_STATE_STORE["state-dedupe"] = {
                "owner": web_server._suggestions_cache_scope_key(),
                "scan_results": [
                    {
                        "bridge_key": "ab-duplicate-1",
                        "abs_id": "ab-duplicate-1",
                        "audio_source": "ABS",
                        "audio_title": "Dark Hollow",
                        "audio_author": "Brian Keene",
                        "matches": [{"display_name": "dark-hollow.epub", "score": 92.0}],
                    },
                    {
                        "bridge_key": "ab-duplicate-2",
                        "abs_id": "ab-duplicate-2",
                        "audio_source": "ABS",
                        "audio_title": "Dark Hollow",
                        "audio_author": "Brian Keene",
                        "matches": [{"display_name": "dark-hollow-alt.epub", "score": 89.0}],
                    },
                    {
                        "bridge_key": "ab-unique-1",
                        "abs_id": "ab-unique-1",
                        "audio_source": "ABS",
                        "audio_title": "Unique Title",
                        "audio_author": "Unique Author",
                        "matches": [{"display_name": "unique.epub", "score": 85.0}],
                    },
                ],
                "scan_cache_by_abs": {
                    "ab-duplicate-1": {"bridge_key": "ab-duplicate-1"},
                    "ab-duplicate-2": {"bridge_key": "ab-duplicate-2"},
                    "ab-unique-1": {"bridge_key": "ab-unique-1"},
                },
                "scan_cache_no_match_abs_ids": [],
                "scan_last_stats": {},
                "scan_has_run": True,
                "created_at": time.time(),
                "updated_at": time.time(),
            }

        response = self.client.get("/suggestions")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, b"ok")

        rendered = _mock_render.call_args.kwargs["suggestions"]
        rendered_keys = [(s.get("bridge_key") or s.get("abs_id")) for s in rendered]
        self.assertEqual(rendered_keys, ["ab-duplicate-1", "ab-unique-1"])

        with web_server.SUGGESTIONS_STATE_LOCK:
            updated_state = web_server.SUGGESTIONS_STATE_STORE["state-dedupe"]
            self.assertEqual(len(updated_state.get("scan_results", [])), 2)
            self.assertNotIn("ab-duplicate-2", updated_state.get("scan_cache_by_abs", {}))

    @patch("src.web_server.render_template", return_value="ok")
    def test_suggestions_page_filters_active_booklore_legacy_mapping(self, _mock_render):
        import src.web_server as web_server

        active_book = Mock()
        active_book.abs_id = "booklore_audio_8655"
        active_book.audio_source = "BookLore"
        active_book.audio_source_id = "8655"
        self.mock_container.mock_database_service.get_all_books.return_value = [active_book]

        with self.client.session_transaction() as session_data:
            session_data["suggestions_state_id"] = "state-legacy"

        with web_server.SUGGESTIONS_STATE_LOCK:
            web_server.SUGGESTIONS_STATE_STORE["state-legacy"] = {
                "owner": web_server._suggestions_cache_scope_key(),
                "scan_results": [
                    {
                        "bridge_key": "booklore:8655",
                        "abs_id": "booklore:8655",
                        "audio_source": "BookLore",
                        "audio_source_id": "8655",
                        "audio_title": "Legacy BookLore",
                        "audio_author": "Test Author",
                        "audio_cover_url": "/api/booklore/audiobook-cover/8655",
                        "matches": [{"display_name": "legacy.epub", "score": 88.0}],
                    }
                ],
                "scan_cache_by_abs": {
                    "booklore:8655": {
                        "bridge_key": "booklore:8655",
                        "abs_id": "booklore:8655",
                        "audio_source": "BookLore",
                        "audio_source_id": "8655",
                        "audio_title": "Legacy BookLore",
                        "audio_author": "Test Author",
                        "audio_cover_url": "/api/booklore/audiobook-cover/8655",
                        "matches": [{"display_name": "legacy.epub", "score": 88.0}],
                    }
                },
                "scan_cache_no_match_abs_ids": ["booklore:8655"],
                "scan_last_stats": {},
                "scan_has_run": True,
                "created_at": time.time(),
                "updated_at": time.time(),
            }

        response = self.client.get("/suggestions")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, b"ok")

        with web_server.SUGGESTIONS_STATE_LOCK:
            updated_state = web_server.SUGGESTIONS_STATE_STORE["state-legacy"]
            self.assertEqual(updated_state.get("scan_results", []), [])
            self.assertEqual(updated_state.get("scan_cache_by_abs", {}), {})
            self.assertEqual(updated_state.get("scan_cache_no_match_abs_ids", []), [])

    @patch("src.web_server.get_kosync_id_for_ebook", return_value="hash-suggestions-1")
    def test_suggestions_queue_processes_bookorbit_ebook_and_claims_user(self, _mock_kosync):
        self.mock_container.mock_database_service.get_kosync_doc_by_filename.return_value = Mock(
            document_hash="device-hash"
        )
        add_response = self._post_as_user(
            41,
            "/suggestions",
            {
                "action": "add_to_queue",
                "audiobook_id": "ab-1",
                "ebook_filename": "suggested.epub",
                "ebook_display_name": "Suggested Book",
                "ebook_source": "BookOrbit",
                "ebook_source_id": "bo-17",
                "ebook_source_path": "/books/Author/Suggested/suggested.epub",
            },
        )
        self.assertEqual(add_response.status_code, 302)

        queue = self._load_queue_as_user(41)
        self.assertEqual(len(queue), 1)
        self.assertEqual(queue[0]["abs_id"], "ab-1")

        process_response = self._post_as_user(
            41, "/suggestions", {"action": "process_queue"}
        )
        self.assertEqual(process_response.status_code, 302)

        self.mock_container.mock_database_service.save_book.assert_called_once()
        self.assertEqual(
            _mock_kosync.call_args.kwargs.get("source_path"),
            "/books/Author/Suggested/suggested.epub",
        )
        self.assertEqual(_mock_kosync.call_args.kwargs.get("bookorbit_id"), "bo-17")
        self.mock_container.mock_database_service.link_user_book.assert_called_once_with(41, "ab-1")
        dismissed = {
            call.args[0]
            for call in self.mock_container.mock_database_service.dismiss_suggestion.call_args_list
        }
        self.assertEqual(dismissed, {"ab-1", "hash-suggestions-1", "device-hash"})
        self.assertEqual(self._load_queue_as_user(41), [])

    def test_watch_review_match_all_hashes_exact_single_file_not_grimmory_namesake(self):
        from types import SimpleNamespace

        db = self.mock_container.mock_database_service
        db.get_book_by_audio_source.return_value = None
        db.find_duplicate_mapping.return_value = None
        db.save_book.side_effect = lambda book, **_kwargs: book
        bo = self.mock_container.mock_bookorbit_client
        grimmory = self.mock_container.mock_booklore_client
        bo.get_book_detail.return_value = {
            "id": 2680, "files": [{"id": 26801, "filename": "Esoterica 1.epub", "role": "primary"}],
        }
        def download(book_id, filename, target, *, ebook_file_id):
            self.assertEqual((book_id, filename, ebook_file_id), ("2680", "Esoterica 1.epub", "26801"))
            Path(target).write_bytes(b"watched ebook")
            return True

        def hash_file(path):
            self.assertEqual(Path(path).read_bytes(), b"watched ebook")
            return "a" * 32

        self._enable_no_cache_with_resolvable_original("Esoterica 1.epub")
        storyteller = self.mock_container.mock_storyteller_client
        storyteller.is_configured.return_value = True
        def download_artifact(_uuid, path, *, allow_local_fallback):
            self.assertFalse(allow_local_fallback)
            path.write_bytes(b"chosen Storyteller artifact")
            return True
        storyteller.download_slim_book.side_effect = download_artifact
        bo.download_ebook_to_path.side_effect = download
        self.mock_container.mock_ebook_parser.get_kosync_id.side_effect = hash_file
        for action, uuid in (("process_queue", ""), ("process_queue", "selected-uuid"),
                             ("forge_and_match_queue", "selected-uuid"), ("forge_and_match_queue", "")):
            for audio_source, source_id, bridge_key in (
                    ("BookOrbit", "5387", "bookorbit:5387"), ("ABS", "ab-1", "ab-1")):
                with self.subTest(audio_source=audio_source, action=action, uuid=uuid):
                    db.save_book.reset_mock()
                    self.mock_container.mock_forge_service.start_auto_forge_match.reset_mock()
                    storyteller.download_slim_book.reset_mock()
                    bo.download_ebook_to_path.reset_mock()
                    grimmory.find_book_by_filename.reset_mock()
                    db.get_watch_suggestion.return_value = SimpleNamespace(
                        id=17, action_source_id="watch:bookorbit:2680", status="pending",
                        title="Esoterica", origin="shelf_watch",
                        matches=[{"audio_source": audio_source, "audio_source_id": source_id, "audio_title": "Esoterica",
                                  "audio_provider_book_id": source_id, "score": 89}],
                        origin_metadata={"source_name": "BookOrbit", "grimmory_id": "2680",
                                         "grimmory_filename": "Esoterica 1.epub", "ebook_file_id": 26801},
                    )
                    form = {
                        "action": "add_to_queue", "watch_review_source_id": "watch:bookorbit:2680",
                        "audio_source": audio_source, "audio_source_id": source_id,
                        "audio_title": "Esoterica", "audio_duration": "3600",
                        "ebook_source": "BookOrbit", "ebook_source_id": "2680",
                        "ebook_filename": "Esoterica 1.epub", "ebook_source_file_id": "26801",
                        "storyteller_uuid": uuid,
                    }
                    self.assertEqual(self._post_as_user(41, "/suggestions", form).status_code, 302)
                    item, = self._load_queue_as_user(41)
                    self.assertEqual(item["ebook_source_file_id"], "26801")
                    with patch("src.web_server.get_kosync_id_for_ebook") as fallback,                      patch("src.web_server._shelve_matched_ebook"),                      patch("src.web_server._adopt_kosync_progress_for_book"),                      patch("src.web_server._enqueue_tracker_automatch"),                      patch("src.web_server.ingest_storyteller_transcripts", return_value="wrong-narrator.json") as ingest:
                        self.assertEqual(self._post_as_user(41, "/suggestions", {"action": action}).status_code, 302)
                    bo.download_ebook_to_path.assert_called_once()
                    fallback.assert_not_called()
                    grimmory.find_book_by_filename.assert_not_called()
                    grimmory.download_book.assert_not_called()
                    db.save_book.assert_called_once()
                    saved = db.save_book.call_args.args[0]
                    self.assertEqual(saved.kosync_doc_id, "a" * 32)
                    self.assertEqual(saved.ebook_source_file_id, "26801")
                    if action == "forge_and_match_queue" and not uuid:
                        staged = self.mock_container.mock_forge_service.start_auto_forge_match.call_args.kwargs["text_item"]
                        self.assertEqual(staged["ebook_source_file_id"], "26801")
                    if uuid:
                        self.assertEqual(saved.ebook_filename, "storyteller_selected-uuid.epub")
                        self.assertEqual(saved.storyteller_uuid, uuid)
                        storyteller.download_slim_book.assert_called_once()
                    else:
                        self.assertEqual(saved.ebook_filename, "Esoterica 1.epub")
                        storyteller.download_slim_book.assert_not_called()

    def test_watch_rematch_preserves_hash_only_for_same_exact_file(self):
        db = self.mock_container.mock_database_service
        db.get_book_by_audio_source.return_value = None
        db.find_duplicate_mapping.return_value = None
        db.save_book.side_effect = lambda book, **_kwargs: book
        for audio_source, key, audio_id, forge in (
            ("ABS", "ab-1", "ab-1", False), ("BookOrbit", "bookorbit:5387", "5387", False),
            ("ABS", "ab-1", "ab-1", True), ("BookOrbit", "bookorbit:5387", "5387", True),
        ):
            for source, book_id, pin, expected in (
                ("BookOrbit", "2680", "26801", "manual-hash"),
                ("BookOrbit", "2680", None, "verified-hash"),
                ("BookOrbit", "2680", "26802", "verified-hash"),
                ("Booklore", "2680", "26801", "verified-hash"),
                ("BookOrbit", "9999", "26801", "verified-hash"),
            ):
                with self.subTest(audio=audio_source, source=source, book=book_id, pin=pin, forge=forge):
                    db.get_book.return_value = Book(
                        abs_id=key, audio_source=audio_source, audio_source_id=audio_id,
                        ebook_filename="Esoterica 1.epub", ebook_source=source,
                        ebook_source_id=book_id, ebook_source_file_id=pin, kosync_doc_id="manual-hash",
                    )
                    db.save_book.reset_mock()
                    item = dict(abs_id=key, bridge_key=key, audio_source=audio_source,
                                audio_source_id=audio_id, abs_title="Esoterica", duration=3600,
                                ebook_filename="Esoterica 1.epub", ebook_source="BookOrbit",
                                ebook_source_id="2680", ebook_source_file_id="26801",
                                watch_review_source_id=key, storyteller_uuid="selected-uuid" if forge else "")
                    with (
                        patch("src.web.match_queue_processor.hash_watch_review_ebook", return_value="verified-hash"),
                        patch("src.web.kosync_ebook_identity.hash_watch_review_ebook", return_value="verified-hash"),
                        patch.object(web_server, "_existing_mapping_access", return_value="modify"),
                        patch.object(web_server, "_download_storyteller_artifact", return_value=("storyteller_selected-uuid.epub", Path(self.temp_dir))),
                        patch.object(web_server, "ingest_storyteller_transcripts", return_value=None),
                        patch.object(web_server, "_shelve_matched_ebook"),
                        patch.object(web_server, "_adopt_kosync_progress_for_book"),
                        patch.object(web_server, "_enqueue_tracker_automatch"),
                    ):
                        (web_server._process_forge_match_queue if forge else web_server._process_batch_queue)([item], _watch_validated=True)
                    db.save_book.assert_called_once()
                    self.assertEqual(db.save_book.call_args.args[0].kosync_doc_id, expected)

    def test_unavailable_watched_ebook_logs_which_mapping_was_skipped(self):
        db = self.mock_container.mock_database_service
        for forge, uuid in ((False, ""), (True, "selected-uuid"), (True, "")):
            with self.subTest(forge=forge, uuid=uuid):
                item = dict(abs_id="ab-1", bridge_key="ab-1", audio_source="ABS",
                            audio_source_id="ab-1", abs_title="Esoterica", duration=3600,
                            ebook_filename="Esoterica 1.epub", ebook_source="BookOrbit",
                            ebook_source_id="2680", ebook_source_file_id="26801",
                            watch_review_source_id="ab-1", storyteller_uuid=uuid)
                with (
                    patch("src.web.match_queue_processor.hash_watch_review_ebook", return_value=None),
                    self.assertLogs(web_server.logger.name, level="WARNING") as logs,
                ):
                    (web_server._process_forge_match_queue if forge else web_server._process_batch_queue)([item], _watch_validated=True)
                self.assertIn("Esoterica", " ".join(logs.output))
                self.assertIn("BookOrbit:2680", " ".join(logs.output))
                db.save_book.assert_not_called()

    def test_strict_storyteller_link_does_not_reuse_cached_artifact_when_denied(self):
        artifact = Path(self.temp_dir) / "storyteller_denied-uuid.epub"
        artifact.write_bytes(b"other reader's cached artifact")
        self.mock_container.mock_storyteller_client.download_slim_book.return_value = False
        with self.app.test_request_context():
            filename, path = web_server._download_storyteller_artifact(
                "denied-uuid", "Same title", original_ebook_filename="same.epub", strict_selection=True,
            )
        self.assertIsNone(filename)
        self.assertIsNone(path)
        self.mock_container.mock_storyteller_client.download_slim_book.assert_called_once()
        self.assertEqual(artifact.read_bytes(), b"other reader's cached artifact")

    def test_library_audio_captures_bookorbit_shelf_origin_before_mapping(self):
        add_response = self._post_as_user(
            42,
            "/suggestions",
            {
                "action": "add_to_queue",
                "audiobook_id": "booklore:42",
                "audio_source_id": "42",
                "audio_title": "BookLore Regression",
                "audio_cover_url": "/api/booklore/audiobook-cover/42",
                "audio_duration": "5123",
                "audio_provider_book_id": "42",
                "audio_provider_file_id": "991",
                "ebook_filename": "booklore-suggested.epub",
                "ebook_display_name": "BookLore Suggested",
                "ebook_source": "BookLore",
                "ebook_source_id": "6798",
                "ebook_source_path": "/books/BookLore/booklore-suggested.epub",
            },
        )
        self.assertEqual(add_response.status_code, 302)

        queue = self._load_queue_as_user(42)
        self.assertEqual(len(queue), 1)
        self.assertEqual(queue[0]["abs_id"], "booklore:42")
        self.assertEqual(queue[0]["audio_source"], "BookLore")

        pending = Mock(
            origin="shelf_watch",
            origin_metadata={
                "source_name": "BookOrbit",
                "grimmory_filename": "bookorbit-origin.epub",
            },
        )
        events = []

        def lookup_pending(key, **_kw):
            events.append(f"lookup:{key}")
            return pending if key == "booklore:42" else None

        def save_mapping(**_kwargs):
            events.append("mapping")
            return Mock(abs_id="booklore:42"), None, None

        self.mock_container.mock_database_service.get_pending_suggestion.side_effect = lookup_pending
        with patch.dict(
            os.environ, {"BOOKORBIT_SHELF_WATCH_NAME": "Reading Next"}, clear=False
        ), patch(
            "src.web_server._create_or_update_library_audio_mapping",
            side_effect=save_mapping,
        ) as mock_mapping:
            self._post_as_user(42, "/suggestions", {"action": "process_queue"})

        self.assertEqual(events, ["mapping"])
        self.assertEqual(pending.origin, "shelf_watch")
        mock_mapping.assert_called_once()
        call_kwargs = mock_mapping.call_args.kwargs
        self.assertEqual(call_kwargs["audio_source_id"], "42")
        self.assertEqual(call_kwargs["audio_title"], "BookLore Regression")
        self.assertEqual(call_kwargs["ebook_filename"], "booklore-suggested.epub")
        self.assertEqual(call_kwargs["ebook_source"], "BookLore")
        self.assertEqual(call_kwargs["ebook_source_id"], "6798")
        self.assertEqual(call_kwargs["ebook_source_path"], "/books/BookLore/booklore-suggested.epub")

        self.mock_container.mock_bookorbit_client.remove_from_shelf.assert_not_called()
        self.mock_container.mock_database_service.set_watch_suggestion_status.assert_not_called()
        self.mock_container.mock_bookorbit_client.move_between_shelves.assert_not_called()
        self.mock_container.mock_database_service.link_user_book.assert_called_once_with(
            42, "booklore:42"
        )
        self.mock_container.mock_database_service.save_book.assert_not_called()
        self.assertEqual(self._load_queue_as_user(42), [])

    @patch("src.web_server.get_kosync_id_for_ebook", return_value="hash-forge-shelf-watch")
    def test_forge_queue_completes_bookorbit_shelf_watch_before_dismissal(self, _mock_kosync):
        pending = Mock(
            origin="shelf_watch",
            origin_metadata={
                "source_name": "BookOrbit",
                "grimmory_filename": "bookorbit-origin.epub",
            },
        )
        events = []

        def lookup_pending(key, **_kw):
            events.append(f"lookup:{key}")
            return pending if key == "ab-1" and pending.origin == "shelf_watch" else None

        def dismiss_suggestion(key):
            events.append(f"dismiss:{key}")

        self.mock_container.mock_database_service.get_pending_suggestion.side_effect = lookup_pending
        self.mock_container.mock_database_service.dismiss_suggestion.side_effect = dismiss_suggestion
        self.mock_container.mock_forge_service.start_auto_forge_match.side_effect = (
            lambda **_kwargs: events.append("forge")
        )
        self.mock_container.mock_bookorbit_client.move_between_shelves.side_effect = (
            lambda *_args: events.append("move") or True
        )

        item = {
            "abs_id": "ab-1",
            "abs_title": "Regression Book",
            "audio_source": "ABS",
            "audio_source_id": "ab-1",
            "ebook_filename": "source.epub",
            "ebook_source": "BookOrbit",
            "ebook_source_id": "bo-17",
            "duration": 3600,
        }

        with patch.dict(
            os.environ, {"BOOKORBIT_SHELF_WATCH_NAME": "Reading Next"}, clear=False
        ):
            web_server._process_forge_match_queue([item])

        self.assertEqual(events, ["forge", "dismiss:ab-1", "dismiss:hash-forge-shelf-watch"])
        self.mock_container.mock_database_service.set_watch_suggestion_status.assert_not_called()
        self.mock_container.mock_bookorbit_client.move_between_shelves.assert_not_called()

    def test_forge_queue_library_audio_removes_shelf_watch_source_after_mapping(self):
        pending = Mock(
            origin="shelf_watch",
            origin_metadata={
                "source_name": "BookOrbit",
                "grimmory_filename": "bookorbit-origin.epub",
            },
        )
        self.mock_container.mock_database_service.get_pending_suggestion.side_effect = (
            lambda key, **_kw: pending if key == "booklore:42" else None
        )

        with patch.dict(
            os.environ, {"BOOKORBIT_SHELF_WATCH_NAME": "Reading Next"}, clear=False
        ), patch(
            "src.web_server._create_or_update_library_audio_mapping",
            return_value=(Mock(abs_id="booklore:42"), None, None),
        ):
            web_server._process_forge_match_queue([
                {
                    "abs_id": "booklore:42",
                    "audio_source": "BookLore",
                    "audio_source_id": "42",
                    "audio_title": "BookLore Regression",
                    "ebook_filename": "source.epub",
                    "ebook_source": "BookLore",
                    "ebook_source_id": "6798",
                    "storyteller_uuid": "story-42",
                }
            ])

        self.mock_container.mock_bookorbit_client.remove_from_shelf.assert_not_called()
        self.mock_container.mock_database_service.set_watch_suggestion_status.assert_not_called()
        self.mock_container.mock_bookorbit_client.move_between_shelves.assert_not_called()

    def test_add_to_queue_records_readalong_checkbox_for_bookorbit(self):
        """The template only shows/enables the checkbox for a BookOrbit
        audiobook selection, but _queue_item_from_match_form re-checks the
        audio source itself as defense in depth."""
        self.client.post(
            "/add-book",
            data={
                "action": "add_to_queue",
                "audiobook_id": "bookorbit:55",
                "audio_source": "BookOrbit",
                "audio_source_id": "55",
                "audio_title": "Regression Book",
                "ebook_filename": "source.epub",
                "ebook_source": "BookOrbit",
                "ebook_source_id": "99",
                "readalong_epub_requested": "true",
            },
        )
        queue = web_server._load_match_queue()
        self.assertEqual(len(queue), 1)
        self.assertTrue(queue[0]["readalong_epub_requested"])

    def test_add_to_queue_ignores_readalong_checkbox_for_non_bookorbit(self):
        """A checkbox value that somehow arrives despite being disabled/hidden
        for a non-BookOrbit selection (e.g. a replayed/hand-crafted request)
        must never be honored."""
        self.client.post(
            "/add-book",
            data={
                "action": "add_to_queue",
                "audiobook_id": "ab-1",
                "audio_source": "ABS",
                "audio_source_id": "ab-1",
                "ebook_filename": "source.epub",
                "ebook_source": "Booklore",
                "ebook_source_id": "42",
                "readalong_epub_requested": "true",
            },
        )
        queue = web_server._load_match_queue()
        self.assertEqual(len(queue), 1)
        self.assertFalse(queue[0]["readalong_epub_requested"])

    def test_add_to_queue_defaults_readalong_checkbox_to_false(self):
        self.client.post(
            "/add-book",
            data={
                "action": "add_to_queue",
                "audiobook_id": "bookorbit:55",
                "audio_source": "BookOrbit",
                "audio_source_id": "55",
                "audio_title": "Regression Book",
                "ebook_filename": "source.epub",
                "ebook_source": "BookOrbit",
                "ebook_source_id": "99",
            },
        )
        queue = web_server._load_match_queue()
        self.assertEqual(len(queue), 1)
        self.assertFalse(queue[0]["readalong_epub_requested"])

    @patch("src.web_server.get_kosync_id_for_ebook", return_value="hash-readalong-1")
    def test_forge_queue_bookorbit_readalong_intent_recorded(self, _mock_kosync):
        """A BookOrbit-audio
        queue item queued with the read-along checkbox ticked records the
        intent on the freshly-created Book row -- after it is saved (so the
        UPDATE finds a row) and before the real forge pipeline starts. The
        post-forge hook (ForgeService._maybe_generate_readalong_epub) is what
        actually consumes it once forging completes."""
        item = {
            "audio_title": "Regression Book",
            "audio_source": "BookOrbit",
            "audio_source_id": "55",
            "ebook_filename": "source.epub",
            "ebook_source": "BookOrbit",
            "ebook_source_id": "99",
            "readalong_epub_requested": True,
        }
        web_server._process_forge_match_queue([item])

        self.mock_container.mock_database_service.set_readalong_epub_requested.assert_called_once_with(
            "bookorbit:55", True
        )
        self.mock_container.mock_forge_service.start_auto_forge_match.assert_called_once()

    @patch("src.web_server.get_kosync_id_for_ebook", return_value="hash-readalong-2")
    def test_forge_queue_bookorbit_readalong_intent_not_recorded_when_unchecked(self, _mock_kosync):
        item = {
            "audio_title": "Regression Book",
            "audio_source": "BookOrbit",
            "audio_source_id": "56",
            "ebook_filename": "source.epub",
            "ebook_source": "BookOrbit",
            "ebook_source_id": "99",
            "readalong_epub_requested": False,
        }
        web_server._process_forge_match_queue([item])

        self.mock_container.mock_database_service.set_readalong_epub_requested.assert_not_called()
        self.mock_container.mock_forge_service.start_auto_forge_match.assert_called_once()

    @patch("src.web_server.get_kosync_id_for_ebook", return_value="hash-readalong-3")
    def test_forge_queue_bookorbit_readalong_intent_never_recorded_for_booklore(self, _mock_kosync):
        """The read-along option is BookOrbit-only (needs a resolvable BookOrbit
        audio entry to deliver into). BookLore shares this same forge branch,
        so guard on audio_source explicitly rather than trusting the flag."""
        item = {
            "audio_title": "Regression Book",
            "audio_source": "BookLore",
            "audio_source_id": "77",
            "ebook_filename": "source.epub",
            "ebook_source": "BookLore",
            "ebook_source_id": "99",
            "readalong_epub_requested": True,
        }
        web_server._process_forge_match_queue([item])

        self.mock_container.mock_database_service.set_readalong_epub_requested.assert_not_called()

    def test_early_queue_mappings_complete_shelf_watch_approval_after_success(self):
        metadata = {
            "source_name": "BookOrbit",
            "grimmory_filename": "bookorbit-origin.epub",
        }
        cases = (
            (
                web_server._process_batch_queue,
                {"audio_source": "ABS", "audio_only": True, "abs_id": "ab-1"},
                "_create_audio_only_mapping_from_queue_item",
            ),
            (
                web_server._process_forge_match_queue,
                {"audio_source": "ABS", "audio_only": True, "abs_id": "ab-1"},
                "_create_audio_only_mapping_from_queue_item",
            ),
            (
                web_server._process_batch_queue,
                {"ebook_filename": "ebook-only.epub"},
                "_create_ebook_only_mapping_from_queue_item",
            ),
            (
                web_server._process_forge_match_queue,
                {"ebook_filename": "ebook-only.epub"},
                "_create_ebook_only_mapping_from_queue_item",
            ),
        )

        for processor, item, mapping_name in cases:
            with patch(
                f"src.web_server.{mapping_name}", return_value=Mock(abs_id="saved")
            ) as mock_mapping, patch(
                "src.web_server._complete_shelf_watch_approval"
            ) as mock_complete, patch(
                "src.web_server._shelve_saved_ebook"
            ) as mock_shelve:
                mock_complete.return_value = True
                processor([item])

            mock_mapping.assert_called_once_with(item)
            mock_complete.assert_not_called()
            if mapping_name == "_create_ebook_only_mapping_from_queue_item":
                mock_shelve.assert_called_once_with(mock_mapping.return_value)
            else:
                mock_shelve.assert_not_called()

    def test_ebook_only_queues_fall_back_after_failed_shelf_watch_completion(self):
        metadata = {
            "source_name": "BookOrbit",
            "grimmory_filename": "bookorbit-origin.epub",
        }
        item = {
            "ebook_filename": "ebook-only.epub",
            "ebook_source": "BookOrbit",
            "ebook_source_id": "bo-17",
        }
        for processor in (web_server._process_batch_queue, web_server._process_forge_match_queue):
            with patch(
                "src.web_server._create_ebook_only_mapping_from_queue_item",
                return_value=Mock(abs_id="saved"),
            ) as mock_mapping, patch(
                "src.web_server._complete_shelf_watch_approval", return_value=False
            ) as mock_complete, patch(
                "src.web_server._shelve_saved_ebook"
            ) as mock_shelve:
                processor([item])

            mock_mapping.assert_called_once_with(item)
            mock_complete.assert_not_called()
            mock_shelve.assert_called_once_with(mock_mapping.return_value)

    def test_failed_ebook_only_queue_mapping_does_not_shelve(self):
        item = {
            "ebook_filename": "ebook-only.epub",
            "ebook_source": "BookOrbit",
            "ebook_source_id": "bo-17",
        }
        for processor in (web_server._process_batch_queue, web_server._process_forge_match_queue):
            with patch(
                "src.web_server._create_ebook_only_mapping_from_queue_item", return_value=None
            ) as mock_mapping, patch(
                "src.web_server._complete_shelf_watch_approval"
            ) as mock_complete, patch(
                "src.web_server._shelve_saved_ebook"
            ) as mock_shelve:
                processor([item])

            mock_mapping.assert_called_once_with(item)
            mock_complete.assert_not_called()
            mock_shelve.assert_not_called()

    @patch("src.web_server.ingest_storyteller_transcripts", return_value=None)
    @patch("src.web_server.get_kosync_id_for_ebook", return_value="hash-shelf-fallback")
    def test_batch_queue_falls_back_when_shelf_watch_move_fails(self, _mock_kosync, _mock_ingest):
        pending = Mock(
            origin="shelf_watch",
            origin_metadata={
                "source_name": "BookOrbit",
                "grimmory_filename": "bookorbit-origin.epub",
            },
        )
        self.mock_container.mock_database_service.get_pending_suggestion.side_effect = (
            lambda key, **_kw: pending if key == "ab-1" else None
        )
        self.mock_container.mock_bookorbit_client.move_between_shelves.return_value = False
        item = {
            "abs_id": "ab-1",
            "abs_title": "Regression Book",
            "audio_source": "ABS",
            "audio_source_id": "ab-1",
            "ebook_filename": "source.epub",
            "ebook_source": "BookOrbit",
            "ebook_source_id": "bo-17",
            "duration": 3600,
        }

        with patch("src.web_server._shelve_matched_ebook") as mock_shelve:
            web_server._process_batch_queue([item])

        self.mock_container.mock_bookorbit_client.move_between_shelves.assert_not_called()
        self.mock_container.mock_database_service.set_watch_suggestion_status.assert_not_called()
        mock_shelve.assert_called_once_with("source.epub", "BookOrbit", "bo-17", book=unittest.mock.ANY)

    @patch(
        "src.web_server._create_or_update_bookfusion_progress_mapping",
        return_value=(Mock(abs_id="ab-1"), None, None),
    )
    def test_suggestions_bookfusion_preserves_audio_fields_and_claims_user(self, mock_mapping):
        self._post_as_user(
            43,
            "/suggestions",
            {
                "action": "add_to_queue",
                "audiobook_id": "ab-1",
                "audio_source": "ABS",
                "audio_source_id": "ab-1",
                "audio_title": "BookFusion Audio",
                "audio_cover_url": "/covers/ab-1",
                "audio_duration": "4321.5",
                "audio_provider_book_id": "provider-book-1",
                "audio_provider_file_id": "provider-file-1",
                "ebook_filename": "bookfusion.epub",
                "ebook_display_name": "BookFusion Edition",
                "ebook_source": "BookFusion",
                "ebook_source_id": "bf-77",
                "storyteller_uuid": "story-bf-1",
            },
        )

        self._post_as_user(43, "/suggestions", {"action": "process_queue"})

        self.assertEqual(
            mock_mapping.call_args.kwargs,
            {
                "audio_source": "ABS",
                "audio_source_id": "ab-1",
                "audio_title": "BookFusion Audio",
                "audio_cover_url": "/covers/ab-1",
                "audio_duration": 4321.5,
                "audio_provider_book_id": "provider-book-1",
                "audio_provider_file_id": "provider-file-1",
                "bookfusion_id": "bf-77",
                "bookfusion_title": "BookFusion Edition",
                "storyteller_uuid": "story-bf-1",
            },
        )
        self.mock_container.mock_database_service.link_user_book.assert_called_once_with(43, "ab-1")
        self.assertEqual(self._load_queue_as_user(43), [])

    @patch("src.web_server.ingest_storyteller_transcripts", return_value=None)
    @patch("src.web_server.get_kosync_id_for_ebook", return_value="hash-suggestions-story-1")
    def test_suggestions_queue_storyteller_uuid_preserves_storyteller_source(self, _mock_kosync, _mock_ingest):
        self.mock_container.mock_storyteller_client.download_slim_book.return_value = True

        add_response = self.client.post(
            "/suggestions",
            data={
                "action": "add_to_queue",
                "audiobook_id": "ab-1",
                "ebook_filename": "suggested-original.epub",
                "ebook_display_name": "Suggested Story",
                "storyteller_uuid": "story-uuid-2",
            },
        )
        self.assertEqual(add_response.status_code, 302)

        process_response = self.client.post(
            "/suggestions",
            data={"action": "process_queue"},
        )
        self.assertEqual(process_response.status_code, 302)
        self.assertTrue(process_response.location.endswith("/"))

        self.mock_container.mock_database_service.save_book.assert_called_once()
        processed_book = self.mock_container.mock_database_service.save_book.call_args[0][0]
        self.assertEqual(processed_book.storyteller_uuid, "story-uuid-2")
        self.assertEqual(processed_book.transcript_source, "storyteller")
        self.assertIsNone(processed_book.transcript_file)

        self.assertEqual(web_server._load_match_queue(), [])

    @patch("src.web_server.get_kosync_id_for_ebook", return_value="hash-suggestions-story-real")
    def test_suggestions_queue_storyteller_uuid_real_ingest_persists_manifest(self, _mock_kosync):
        self._prepare_storyteller_assets("Regression Book", chapter_count=2)
        self._set_abs_chapters(chapter_count=2)
        self.mock_container.mock_storyteller_client.download_slim_book.return_value = True

        add_response = self.client.post(
            "/suggestions",
            data={
                "action": "add_to_queue",
                "audiobook_id": "ab-1",
                "ebook_filename": "suggested-original.epub",
                "ebook_display_name": "Suggested Story Real",
                "storyteller_uuid": "story-uuid-suggestions-real",
            },
        )
        self.assertEqual(add_response.status_code, 302)

        process_response = self.client.post("/suggestions", data={"action": "process_queue"})
        self.assertEqual(process_response.status_code, 302)

        self.mock_container.mock_database_service.save_book.assert_called_once()
        saved_book = self.mock_container.mock_database_service.save_book.call_args[0][0]
        self.assertEqual(saved_book.storyteller_uuid, "story-uuid-suggestions-real")
        self.assertEqual(saved_book.transcript_source, "storyteller")
        self.assertIsNotNone(saved_book.transcript_file)
        self.assertTrue(Path(saved_book.transcript_file).exists())

    @patch("src.web_server.ingest_storyteller_transcripts", return_value=None)
    @patch("src.web_server.get_kosync_id_for_ebook", side_effect=[None, "hash-suggestions-story-fallback"])
    def test_suggestions_queue_storyteller_uuid_falls_back_to_artifact_hash_when_original_missing(self, _mock_kosync, _mock_ingest):
        self.mock_container.mock_storyteller_client.download_slim_book.return_value = True
        self.mock_container.mock_booklore_client.find_book_by_filename.return_value = None

        add_response = self.client.post(
            "/suggestions",
            data={
                "action": "add_to_queue",
                "audiobook_id": "ab-1",
                "ebook_filename": "suggested-original.epub",
                "ebook_display_name": "Suggested Story Fallback",
                "storyteller_uuid": "story-uuid-suggestions-fallback",
            },
        )
        self.assertEqual(add_response.status_code, 302)

        process_response = self.client.post("/suggestions", data={"action": "process_queue"})
        self.assertEqual(process_response.status_code, 302)

        saved_book = self.mock_container.mock_database_service.save_book.call_args[0][0]
        self.assertEqual(saved_book.kosync_doc_id, "hash-suggestions-story-fallback")
        call_args = [call.args for call in _mock_kosync.call_args_list]
        self.assertEqual(call_args[0], ("suggested-original.epub", None))
        self.assertEqual(call_args[1], ("storyteller_story-uuid-suggestions-fallback.epub",))

    # -- STORYTELLER_NO_EPUB_CACHE flag honored in batch flows --

    def _enable_no_cache_with_resolvable_original(self, original_name: str):
        """Drop a real EPUB file on disk and wire resolve_book_path to it."""
        original_path = Path(self.temp_dir) / original_name
        original_path.write_bytes(b"epub bytes")
        self.mock_container.mock_ebook_parser.resolve_book_path.return_value = original_path
        os.environ["STORYTELLER_NO_EPUB_CACHE"] = "true"
        self.addCleanup(lambda: os.environ.pop("STORYTELLER_NO_EPUB_CACHE", None))
        return original_path

    @patch("src.web_server.ingest_storyteller_transcripts", return_value=None)
    @patch("src.web_server.get_kosync_id_for_ebook", return_value="hash-batch-forge-nocache")
    def test_batch_forge_queue_no_epub_cache_uses_original_epub(self, _mock_kosync, _mock_ingest):
        self.mock_container.mock_storyteller_client.is_configured.return_value = True
        self._enable_no_cache_with_resolvable_original("batch-forge-original.epub")

        add_response = self.client.post(
            "/batch-match",
            data={
                "action": "add_to_queue",
                "audiobook_id": "ab-1",
                "ebook_filename": "batch-forge-original.epub",
                "ebook_display_name": "Batch Forge No Cache",
                "storyteller_uuid": "story-uuid-forge-nocache",
            },
        )
        self.assertEqual(add_response.status_code, 302)

        process_response = self.client.post(
            "/batch-match",
            data={"action": "forge_and_match_queue"},
        )
        self.assertEqual(process_response.status_code, 302)

        self.mock_container.mock_storyteller_client.download_slim_book.assert_not_called()
        self.mock_container.mock_database_service.save_book.assert_called_once()
        saved_book = self.mock_container.mock_database_service.save_book.call_args[0][0]
        self.assertEqual(saved_book.ebook_filename, "batch-forge-original.epub")
        self.assertEqual(saved_book.original_ebook_filename, "batch-forge-original.epub")
        self.assertEqual(saved_book.storyteller_uuid, "story-uuid-forge-nocache")

    @patch("src.web_server.ingest_storyteller_transcripts", return_value=None)
    @patch("src.web_server.get_kosync_id_for_ebook", return_value="hash-batch-match-nocache")
    def test_batch_match_process_queue_no_epub_cache_uses_original_epub(self, _mock_kosync, _mock_ingest):
        self._enable_no_cache_with_resolvable_original("batch-match-original.epub")

        add_response = self.client.post(
            "/batch-match",
            data={
                "action": "add_to_queue",
                "audiobook_id": "ab-1",
                "ebook_filename": "batch-match-original.epub",
                "ebook_display_name": "Batch Match No Cache",
                "storyteller_uuid": "story-uuid-match-nocache",
            },
        )
        self.assertEqual(add_response.status_code, 302)

        process_response = self.client.post(
            "/batch-match",
            data={"action": "process_queue"},
        )
        self.assertEqual(process_response.status_code, 302)

        self.mock_container.mock_storyteller_client.download_slim_book.assert_not_called()
        self.mock_container.mock_database_service.save_book.assert_called_once()
        saved_book = self.mock_container.mock_database_service.save_book.call_args[0][0]
        self.assertEqual(saved_book.ebook_filename, "batch-match-original.epub")
        self.assertEqual(saved_book.original_ebook_filename, "batch-match-original.epub")
        self.assertEqual(saved_book.storyteller_uuid, "story-uuid-match-nocache")

    @patch("src.web_server.ingest_storyteller_transcripts", return_value=None)
    @patch("src.web_server.get_kosync_id_for_ebook", return_value="hash-suggestions-nocache")
    def test_suggestions_process_queue_no_epub_cache_uses_original_epub(self, _mock_kosync, _mock_ingest):
        self._enable_no_cache_with_resolvable_original("suggestions-original.epub")

        add_response = self.client.post(
            "/suggestions",
            data={
                "action": "add_to_queue",
                "audiobook_id": "ab-1",
                "ebook_filename": "suggestions-original.epub",
                "ebook_display_name": "Suggestions No Cache",
                "storyteller_uuid": "story-uuid-suggestions-nocache",
            },
        )
        self.assertEqual(add_response.status_code, 302)

        process_response = self.client.post(
            "/suggestions",
            data={"action": "process_queue"},
        )
        self.assertEqual(process_response.status_code, 302)

        self.mock_container.mock_storyteller_client.download_slim_book.assert_not_called()
        self.mock_container.mock_database_service.save_book.assert_called_once()
        saved_book = self.mock_container.mock_database_service.save_book.call_args[0][0]
        self.assertEqual(saved_book.ebook_filename, "suggestions-original.epub")
        self.assertEqual(saved_book.original_ebook_filename, "suggestions-original.epub")
        self.assertEqual(saved_book.storyteller_uuid, "story-uuid-suggestions-nocache")


    def _little_eyes_watch_suggestion(self, origin="shelf_watch"):
        """Reported: the shelf watch suggested 'Little Eve' for the shelved 'Little Eyes'."""
        pending = Mock(
            origin=origin, status="pending", id=17, action_source_id="watch:bookorbit:6367",
            title="Little Eve",
            matches=[{
                "bridge_key": "bookorbit:5512", "audio_source": "BookOrbit",
                "audio_source_id": "5512", "audio_title": "Little Eve",
                "audio_author": "Catriona Ward", "audio_cover_url": "/api/bookorbit/audiobook-cover/5512",
                "audio_duration": 40148.0, "audio_provider_book_id": "5512", "score": 60.0,
            }],
            origin_metadata={
                "grimmory_id": "6367", "grimmory_filename": "Little Eyes (2020).epub",
                "grimmory_title": "Little Eyes", "source_name": "BookOrbit",
            },
        )
        self.mock_container.mock_database_service.get_watch_suggestion.side_effect = (
            lambda key, **_kw: pending if origin and key in ("bookorbit:5512", "watch:bookorbit:6367") else None
        )
        return [
            web_server.EbookResult("Little Eyes (2020).epub", title="Little Eyes",
                                   source="BookOrbit", source_id=6367),
            web_server.EbookResult("Little Eve - Catriona Ward (2022).epub", title="Little Eve",
                                   source="BookOrbit", source_id=1577),
        ]

    def test_review_preselects_the_watched_ebook_and_suggested_audiobook(self):
        self.app.config["LOGIN_DISABLED"] = True
        client = self.mock_container.mock_bookorbit_client
        client.get_book_detail.return_value = {
            "id": 6367, "files": [{"id": 101, "filename": "Little Eyes (2020).epub", "role": "primary"}],
        }
        for origin in ("shelf_watch", "reading_watch"):
            self._little_eyes_watch_suggestion(origin)
            with patch("src.web_server._search_ebooks_with_fallback") as search,                     patch("src.web_server._search_audiobooks_with_fallback") as audio_search:
                response = self.client.get(
                    "/api/suggestions/search?q=Little+Eve&review=bookorbit:5512")
            self.assertEqual(response.status_code, 200)
            data = response.get_json()
            search.assert_not_called()
            audio_search.assert_not_called()
            self.assertEqual(data["mode"], "review")
            self.assertEqual([e["name"] for e in data["ebooks"]], ["Little Eyes (2020).epub"])
            self.assertEqual([a["source_id"] for a in data["audiobooks"]], ["5512"])

    def test_explicit_review_of_a_non_watch_suggestion_does_not_search(self):
        self.app.config["LOGIN_DISABLED"] = True
        ebooks = self._little_eyes_watch_suggestion(origin=None)
        with patch("src.web_server._search_ebooks_with_fallback", return_value=ebooks) as search,                 patch("src.web_server._search_audiobooks_with_fallback", return_value=[]):
            response = self.client.get("/api/suggestions/search?q=Little+Eve&review=bookorbit:5512")
            self.assertEqual(response.status_code, 404)
            search.assert_not_called()
            self.client.get("/api/suggestions/search?q=Little+Eve")
            search.assert_called_once_with("little eve", fuzzy=True)

    def test_approving_another_book_from_the_watched_library_leaves_the_shelf_alone(self):
        from src.web.shelf_watch_service import watch_queue_ebook
        self._little_eyes_watch_suggestion()
        self.mock_container.mock_bookorbit_client.get_book_detail.return_value = {
            "id": 6367, "files": [{"id": 101, "filename": "Little Eyes (2020).epub", "role": "primary"}],
        }
        with self.app.test_request_context():
            review = web_server._watch_suggestion_review("watch:bookorbit:6367", enrich=False)
            item = {"bridge_key": "bookorbit:5512", "abs_id": "bookorbit:5512",
                    "audio_source": "BookOrbit", "audio_source_id": "5512", "audio_provider_book_id": "5512",
                    "ebook_source": "BookOrbit", "ebook_source_id": "1577",
                    "ebook_filename": "Little Eyes (2020).epub", "ebook_source_file_id": "101"}
            self.assertIsNone(watch_queue_ebook(item, review))
            item["ebook_source_id"] = "6367"
            self.assertIsNotNone(watch_queue_ebook(item, review))
            # A copy from a different provider is not the original watched ebook.
            item.update(ebook_source="BookFusion", ebook_source_id="bf-77")
            self.assertIsNone(watch_queue_ebook(item, review))



if __name__ == "__main__":
    unittest.main(verbosity=2)
