import json
import logging
import threading
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from src.api.api_clients import ABSBulkProgress
from src.sync_manager import SyncManager
from src.utils.user_context import get_current_user_id, set_current_user_id, reset_current_user_id


class _FakeClient:
    def is_configured(self):
        return True


class _FakeBook:
    def __init__(self, abs_id, sync_mode="audiobook", audio_source="ABS"):
        self.abs_id = abs_id
        self.abs_title = abs_id
        self.sync_mode = sync_mode
        self.audio_source = audio_source
        self.status = "pending"


class _FakeABSApi:
    def __init__(self, accessible):
        self.accessible = set(accessible)
        self.calls = []

    def is_configured(self):
        return True

    def get_item_details(self, abs_id):
        self.calls.append(abs_id)
        return {"id": abs_id} if abs_id in self.accessible else None

    def get_all_item_ids(self):
        self.calls.append("<listing>")
        return self.listed


class _FakeABSSyncClient(_FakeClient):
    def __init__(self, accessible=()):
        self.abs_client = _FakeABSApi(accessible)


class _FakeStateDB:
    def __init__(self, state_abs_ids=(), linked=None):
        self.state_abs_ids = set(state_abs_ids)
        self.linked = linked or {}  # user_id -> set(abs_id)

    def get_states_for_book(self, abs_id):
        return [object()] if abs_id in self.state_abs_ids else []

    def get_linked_abs_ids(self, user_id):
        return self.linked.get(user_id, set())


class _FailingLinkDB(_FakeStateDB):
    def get_linked_abs_ids(self, user_id):
        raise RuntimeError("db unavailable")


class _FakeBundle:
    def __init__(
        self,
        sync_clients,
        user_id=None,
        library_service=None,
        abs_client=None,
        booklore_client=None,
        bookorbit_client=None,
        storyteller_client=None,
    ):
        self.user_id = user_id
        self.sync_clients = sync_clients
        self.library_service = library_service
        self.abs_client = abs_client
        self.booklore_client = booklore_client
        self.bookorbit_client = bookorbit_client
        self.storyteller_client = storyteller_client
        self.credentials = {}


class _FakeRegistry:
    def __init__(self, mapping):
        self._mapping = mapping  # user_id -> bundle

    def get_clients(self, user_id):
        return self._mapping[user_id]


def _make_manager(global_clients, registry=None):
    mgr = SyncManager.__new__(SyncManager)
    mgr._global_sync_clients = dict(global_clients)
    mgr.user_client_registry = registry
    mgr._sync_lock = threading.Lock()
    mgr._post_cycle_callbacks = []
    mgr._dispatch_pending_syncs = lambda: None
    # Probe what the cycle "sees" for clients + ambient user.
    mgr._probe = {}

    def _internal(target_abs_id=None):
        mgr._probe['clients'] = mgr.sync_clients
        mgr._probe['user_id'] = get_current_user_id()
        mgr._probe['library_service'] = mgr.active_library_service
        mgr._probe['abs_client'] = mgr.active_abs_client
        mgr._probe['booklore_client'] = mgr.active_booklore_client
        mgr._probe['bookorbit_client'] = mgr.active_bookorbit_client
        mgr._probe['storyteller_client'] = mgr.active_storyteller_client
        mgr._probe['booklore_audio_adapter'] = mgr._get_audio_source_adapter(_FakeBook("bl", audio_source="BookLore"))

    mgr._sync_cycle_internal = _internal
    return mgr


class TestSyncCycleUserScoping(unittest.TestCase):
    def test_default_cycle_uses_global_clients_and_no_user(self):
        g = {"ABS": _FakeClient()}
        mgr = _make_manager(g, registry=_FakeRegistry({}))
        mgr.sync_cycle()
        self.assertIs(mgr._probe['clients'], mgr._global_sync_clients)
        self.assertIsNone(mgr._probe['user_id'])

    def test_user_cycle_uses_registry_clients_and_sets_context(self):
        library_service = object()
        abs_client = object()
        booklore_client = object()
        bookorbit_client = object()
        storyteller_client = object()
        per_user = {"KoSync": _FakeClient(), "Storyteller": _FakeClient()}
        registry = _FakeRegistry({
            7: _FakeBundle(
                per_user,
                library_service=library_service,
                abs_client=abs_client,
                booklore_client=booklore_client,
                bookorbit_client=bookorbit_client,
                storyteller_client=storyteller_client,
            )
        })
        mgr = _make_manager({"ABS": _FakeClient()}, registry=registry)
        mgr.library_service = object()
        mgr.data_dir = Path("/tmp")
        mgr.sync_cycle(user_id=7)
        # During the cycle the active clients were the user's bundle...
        self.assertEqual(set(mgr._probe['clients'].keys()), {"KoSync", "Storyteller"})
        self.assertEqual(mgr._probe['user_id'], 7)
        self.assertIs(mgr._probe['library_service'], library_service)
        self.assertIs(mgr._probe['abs_client'], abs_client)
        self.assertIs(mgr._probe['booklore_client'], booklore_client)
        self.assertIs(mgr._probe['bookorbit_client'], bookorbit_client)
        self.assertIs(mgr._probe['storyteller_client'], storyteller_client)
        self.assertIs(mgr._probe['booklore_audio_adapter'].booklore_client, booklore_client)

    def test_user_cycle_missing_provider_clients_does_not_fallback_to_global(self):
        registry = _FakeRegistry({8: _FakeBundle({"KoSync": _FakeClient()})})
        mgr = _make_manager({"ABS": _FakeClient()}, registry=registry)
        mgr.abs_client = object()
        mgr.booklore_client = object()
        mgr.bookorbit_client = object()
        mgr.storyteller_client = object()
        mgr.library_service = object()
        mgr.audio_source_adapters = {"BookLore": object()}

        mgr.sync_cycle(user_id=8)

        self.assertIsNone(mgr._probe['abs_client'])
        self.assertIsNone(mgr._probe['booklore_client'])
        self.assertIsNone(mgr._probe['bookorbit_client'])
        self.assertIsNone(mgr._probe['storyteller_client'])
        self.assertIsNone(mgr._probe['library_service'])
        self.assertIsNone(mgr._probe['booklore_audio_adapter'])

    def test_context_is_reset_after_cycle(self):
        per_user = {"KoSync": _FakeClient()}
        registry = _FakeRegistry({3: _FakeBundle(per_user)})
        mgr = _make_manager({"ABS": _FakeClient()}, registry=registry)
        mgr.sync_cycle(user_id=3)
        # After the cycle: ambient user cleared, clients back to global.
        self.assertIsNone(get_current_user_id())
        self.assertIs(mgr.sync_clients, mgr._global_sync_clients)
        self.assertIs(mgr.active_library_service, getattr(mgr, "library_service", None))

    def test_user_cycle_without_registry_falls_back_to_global(self):
        g = {"ABS": _FakeClient()}
        mgr = _make_manager(g, registry=None)
        mgr.sync_cycle(user_id=9)
        self.assertIs(mgr._probe['clients'], mgr._global_sync_clients)
        # no registry => no per-user context set
        self.assertIsNone(mgr._probe['user_id'])

    def test_user_cycle_registry_failure_does_not_fallback_to_global(self):
        mgr = _make_manager({"ABS": _FakeClient()}, registry=_FakeRegistry({}))
        mgr._sync_cycle_internal = unittest.mock.Mock()

        mgr.sync_cycle(user_id=99)

        mgr._sync_cycle_internal.assert_not_called()

    def test_only_configured_user_clients_are_used(self):
        class _Unconfigured:
            def is_configured(self):
                return False
        per_user = {"KoSync": _FakeClient(), "CWA": _Unconfigured()}
        registry = _FakeRegistry({1: _FakeBundle(per_user)})
        mgr = _make_manager({"ABS": _FakeClient()}, registry=registry)
        mgr.sync_cycle(user_id=1)
        self.assertEqual(set(mgr._probe['clients'].keys()), {"KoSync"})

    def test_background_job_receives_user_library_service(self):
        class _JobDB:
            def __init__(self):
                self.book = _FakeBook("book-1")

            def get_books_by_status(self, status):
                return [self.book] if status == "pending" else []

            def get_pending_alignment_queue(self):
                return self.get_books_by_status('pending')

            def clear_alignment_queue_position(self, abs_id):
                pass

            def claim_alignment_book(self, abs_id, expected_status):
                for book in self.get_books_by_status(expected_status):
                    if book.abs_id == abs_id:
                        book.status = "processing"
                        book.alignment_queue_position = None
                        self.save_book(book)
                        return True
                return False

            def save_book(self, book):
                self.book = book

            def save_job(self, job):
                self.job = job

            def get_latest_job(self, abs_id, kind=None):
                return None

        user_library_service = object()
        global_library_service = object()
        registry = _FakeRegistry({2: _FakeBundle({"ABS": _FakeClient()}, library_service=user_library_service)})
        mgr = SyncManager.__new__(SyncManager)
        mgr._global_sync_clients = {}
        mgr.user_client_registry = registry
        mgr.library_service = global_library_service
        mgr.database_service = _JobDB()
        mgr._sync_lock = threading.Lock()
        mgr._post_cycle_callbacks = []
        mgr._dispatch_pending_syncs = lambda: None
        mgr._job_thread = None
        mgr._sync_cycle_internal = lambda target_abs_id=None: mgr.check_pending_jobs()

        from unittest.mock import patch
        with patch("src.sync_manager.threading.Thread") as thread_cls:
            mgr.sync_cycle(user_id=2)

        thread_cls.assert_called_once()
        args = thread_cls.call_args.kwargs["args"]
        self.assertEqual(args[:3], (mgr.database_service.book, 1, 1))
        self.assertIs(args[3], user_library_service)
        self.assertIsNot(args[3], global_library_service)
        self.assertIs(args[4], registry.get_clients(2))

    def test_background_retry_preserves_attempt_count(self):
        class _RetryJobDB:
            def __init__(self):
                self.book = _FakeBook("retry-book")
                self.book.status = "failed_retry_later"
                self.previous_job = SimpleNamespace(
                    retry_count=3,
                    last_attempt=0,
                )
                self.saved_job = None

            def get_books_by_status(self, status):
                if status == "failed_retry_later":
                    return [self.book]
                return []

            def get_pending_alignment_queue(self):
                return []

            def clear_alignment_queue_position(self, abs_id):
                pass

            def get_latest_job(self, abs_id, kind=None):
                return self.previous_job

            def get_book_user_ids(self, abs_id):
                return []

            def claim_alignment_book(self, abs_id, expected_status):
                for book in self.get_books_by_status(expected_status):
                    if book.abs_id == abs_id:
                        book.status = "processing"
                        book.alignment_queue_position = None
                        self.save_book(book)
                        return True
                return False

            def save_book(self, book):
                self.book = book

            def save_job(self, job):
                self.saved_job = job

        mgr = SyncManager.__new__(SyncManager)
        mgr._global_sync_clients = {}
        mgr.user_client_registry = None
        mgr.library_service = None
        mgr.database_service = _RetryJobDB()
        mgr._job_thread = None

        from unittest.mock import patch
        with patch("src.sync_manager.threading.Thread") as thread_cls, \
             patch("src.sync_manager.register_worker"):
            mgr.check_pending_jobs()

        thread_cls.assert_called_once()
        self.assertEqual(mgr.database_service.saved_job.retry_count, 3)

    def test_global_pending_job_uses_claimant_library_service(self):
        class _JobDB:
            def __init__(self):
                self.book = _FakeBook("book-claim")

            def get_books_by_status(self, status):
                return [self.book] if status == "pending" else []

            def get_pending_alignment_queue(self):
                return self.get_books_by_status('pending')

            def clear_alignment_queue_position(self, abs_id):
                pass

            def get_book_user_ids(self, abs_id):
                return [2] if abs_id == "book-claim" else []

            def claim_alignment_book(self, abs_id, expected_status):
                for book in self.get_books_by_status(expected_status):
                    if book.abs_id == abs_id:
                        book.status = "processing"
                        book.alignment_queue_position = None
                        self.save_book(book)
                        return True
                return False

            def save_book(self, book):
                self.book = book

            def save_job(self, job):
                self.job = job

            def get_latest_job(self, abs_id, kind=None):
                return None

        user_library_service = object()
        global_library_service = object()
        registry = _FakeRegistry({
            2: _FakeBundle(
                {"ABS": _FakeClient()},
                user_id=2,
                library_service=user_library_service,
            )
        })
        mgr = SyncManager.__new__(SyncManager)
        mgr._global_sync_clients = {}
        mgr.user_client_registry = registry
        mgr.library_service = global_library_service
        mgr.database_service = _JobDB()
        mgr._sync_lock = threading.Lock()
        mgr._post_cycle_callbacks = []
        mgr._dispatch_pending_syncs = lambda: None
        mgr._job_thread = None
        mgr._sync_cycle_internal = lambda target_abs_id=None: mgr.check_pending_jobs()

        from unittest.mock import patch
        with patch("src.sync_manager.threading.Thread") as thread_cls:
            mgr.sync_cycle()

        thread_cls.assert_called_once()
        args = thread_cls.call_args.kwargs["args"]
        self.assertEqual(args[:3], (mgr.database_service.book, 1, 1))
        self.assertIs(args[3], user_library_service)
        self.assertIsNot(args[3], global_library_service)
        self.assertIs(args[4], registry.get_clients(2))

    def test_grimmory_epub_fallback_uses_active_booklore_client(self):
        class _BookLoreDownloadClient:
            def __init__(self, content=None, fail=False):
                self.content = content
                self.fail = fail
                self.find_calls = []
                self.download_calls = []

            def is_configured(self):
                return True

            def find_book_by_filename(self, filename, *args, **kwargs):
                self.find_calls.append(filename)
                if self.fail:
                    raise AssertionError("global BookLore client should not be used")
                return {"id": 77}

            def download_book(self, book_id):
                self.download_calls.append(book_id)
                return self.content

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            user_bl = _BookLoreDownloadClient(content=b"user epub")
            global_bl = _BookLoreDownloadClient(fail=True)
            registry = _FakeRegistry({
                4: _FakeBundle({"ABS": _FakeClient()}, booklore_client=user_bl)
            })
            mgr = _make_manager({"ABS": _FakeClient()}, registry=registry)
            mgr.booklore_client = global_bl
            mgr.books_dir = root / "books"
            mgr.books_dir.mkdir()
            mgr.epub_cache_dir = root / "cache"
            mgr._sync_cycle_local_epub_cache = {}

            def _internal(target_abs_id=None):
                mgr._probe["epub_path"] = mgr._get_local_epub("User Book.epub")

            mgr._sync_cycle_internal = _internal
            mgr.sync_cycle(user_id=4)

            self.assertEqual(user_bl.find_calls, ["User Book.epub"])
            self.assertEqual(user_bl.download_calls, [77])
            self.assertEqual(Path(mgr._probe["epub_path"]).read_bytes(), b"user epub")

    def test_grimmory_reading_session_uses_active_booklore_client(self):
        class _BookLoreSessionClient:
            def __init__(self):
                self.session_calls = []

            def create_reading_session(self, **kwargs):
                self.session_calls.append(kwargs)
                return True

            def is_configured(self):
                return True

        user_bl = _BookLoreSessionClient()
        global_bl = _BookLoreSessionClient()
        registry = _FakeRegistry({
            5: _FakeBundle({"ABS": _FakeClient()}, booklore_client=user_bl)
        })
        mgr = _make_manager({"ABS": _FakeClient()}, registry=registry)
        mgr.booklore_client = global_bl
        book = SimpleNamespace(
            abs_id="booklore:123",
            audio_source="BookLore",
            audio_source_id="123",
            ebook_filename="book.epub",
        )
        pending = SimpleNamespace(
            id=1, abs_id=book.abs_id, accumulated_seconds=120, started_at=880,
            last_event_at=1000, start_progress=0.4, end_progress=0.5,
            grimmory_book_id=123, grimmory_status="pending",
            bookorbit_book_id=None, bookorbit_status="disabled",
            bookorbit_candidate_ids=None, leader_client="BookLoreAudio",
            session_type="AUDIOBOOK", end_location=None,
        )
        mgr.database_service = SimpleNamespace(
            close_reading_sessions=lambda *args: None,
            get_pending_reading_sessions=lambda: [pending],
            get_book=lambda abs_id: book,
            mark_reading_session_delivered=lambda *args: None,
            record_reading_session_delivery_failure=lambda *args: False,
        )
        from unittest.mock import patch
        with patch.dict("os.environ", {"GRIMMORY_READING_SESSIONS": "true"}):
            mgr.sync_cycle(user_id=5, sessions_only=True)

        self.assertEqual(len(user_bl.session_calls), 1)
        self.assertEqual(user_bl.session_calls[0]["book_id"], 123)
        self.assertEqual(global_bl.session_calls, [])

    def test_bookorbit_reading_session_uses_active_bookorbit_client(self):
        class _BookOrbitSessionClient:
            def __init__(self):
                self.session_calls = []

            def create_reading_session(self, **kwargs):
                self.session_calls.append(kwargs)
                return True

            def find_covering_sessions(self, **kwargs):
                return []

            def is_configured(self):
                return True

            def _get_base_url(self):
                return 'https://bookorbit.test'

            def _get_username(self):
                return 'reader'

            def _get_api_key(self):
                return ''

            def _resolve_primary_file_id(self, *args):
                return 10

        user_bo = _BookOrbitSessionClient()
        global_bo = _BookOrbitSessionClient()
        registry = _FakeRegistry({
            6: _FakeBundle({"ABS": _FakeClient()}, bookorbit_client=user_bo)
        })
        mgr = _make_manager({"ABS": _FakeClient()}, registry=registry)
        mgr.bookorbit_client = global_bo
        book = SimpleNamespace(
            abs_id="bookorbit-book",
            audio_source="ABS",
            ebook_source="BookOrbit",
            ebook_source_id="42",
            ebook_filename="book.epub",
        )
        pending = SimpleNamespace(
            id=1, abs_id=book.abs_id, accumulated_seconds=90, started_at=910,
            last_event_at=1000, start_progress=0.5, end_progress=0.6,
            grimmory_book_id=None, grimmory_status="disabled",
            bookorbit_book_id=42, bookorbit_status="pending",
            bookorbit_candidate_ids=json.dumps([42]), leader_client="ABS",
            session_type="EPUB", end_location="epubcfi(/6/2)",
        )
        from src.db.database_service import DatabaseService
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        mgr.database_service = DatabaseService(str(Path(directory.name) / 'scoped-outbox.db'))
        self.addCleanup(mgr.database_service.db_manager.close)
        from unittest.mock import patch
        with patch.object(mgr, '_flush_bookorbit_sessions'), \
             patch.object(mgr.database_service, 'get_user', return_value=SimpleNamespace(id=6, active=1)), \
             patch.object(mgr.database_service, 'close_reading_sessions'), \
             patch.object(mgr.database_service, 'get_pending_reading_sessions', return_value=[pending]), \
             patch.object(mgr.database_service, 'get_book', return_value=book), \
             patch.object(mgr.database_service, 'mark_reading_session_delivered'), \
             patch.dict("os.environ", {"BOOKORBIT_READING_SESSIONS": "true"}):
            mgr.sync_cycle(user_id=6, sessions_only=True)

        self.assertEqual(len(user_bo.session_calls), 1)
        self.assertEqual(user_bo.session_calls[0]["book_id"], 42)
        self.assertEqual(user_bo.session_calls[0]["duration_seconds"], 90)
        self.assertTrue(user_bo.session_calls[0]["session_id"])
        self.assertEqual(global_bo.session_calls, [])

    def test_user_scoped_suggestion_uses_user_provider_clients(self):
        # Isolate from ambient env leaked by other suites (create_app loads DB
        # settings into os.environ); this path requires suggestions enabled.
        import os
        from unittest.mock import patch as _patch
        _env = _patch.dict(os.environ, {"SUGGESTIONS_ENABLED": "true"})
        _env.start()
        self.addCleanup(_env.stop)

        class _SuggestionDB:
            def __init__(self):
                self.saved = []

            def suggestion_exists(self, abs_id, user_id=None):
                return False

            def get_all_books(self):
                return []

            def save_pending_suggestion(self, suggestion, user_id=None):
                self.saved.append(suggestion)

        class _AbsSuggestionClient:
            def __init__(self, label):
                self.label = label
                self.calls = []

            def get_progress(self, abs_id):
                self.calls.append(("progress", abs_id))
                return {"progress": 0.2}

            def get_item_details(self, abs_id):
                self.calls.append(("details", abs_id))
                return {
                    "media": {
                        "metadata": {
                            "title": "User Book",
                            "authorName": "Author",
                        }
                    }
                }

            def get_ebook_files(self, abs_id):
                self.calls.append(("ebook_files", abs_id))
                return []

            def search_ebooks(self, term):
                self.calls.append(("search_ebooks", term))
                return []

        class _BookLoreSuggestionClient:
            def __init__(self, label):
                self.label = label
                self.calls = []

            def is_configured(self):
                return True

            def search_books(self, term):
                self.calls.append(("search_books", term))
                return [{"id": 9, "title": "User Book", "fileName": "User Book.epub"}]

        class _CwaSuggestionClient:
            def __init__(self, label):
                self.label = label
                self.calls = []

            def is_configured(self):
                return True

            def search_ebooks(self, term):
                self.calls.append(("search_ebooks", term))
                return []

        user_abs = _AbsSuggestionClient("user")
        global_abs = _AbsSuggestionClient("global")
        user_bl = _BookLoreSuggestionClient("user")
        global_bl = _BookLoreSuggestionClient("global")
        user_cwa = _CwaSuggestionClient("user")
        global_cwa = _CwaSuggestionClient("global")
        user_library = SimpleNamespace(cwa_client=user_cwa)
        global_library = SimpleNamespace(cwa_client=global_cwa)

        registry = _FakeRegistry({
            2: _FakeBundle(
                {"ABS": _FakeClient()},
                abs_client=user_abs,
                booklore_client=user_bl,
                library_service=user_library,
            )
        })
        mgr = SyncManager.__new__(SyncManager)
        mgr.user_client_registry = registry
        mgr.database_service = _SuggestionDB()
        mgr.abs_client = global_abs
        mgr.booklore_client = global_bl
        mgr.library_service = global_library
        mgr.books_dir = None
        mgr._suggestion_lock = threading.Lock()
        mgr._suggestion_in_flight = set()

        mgr.queue_suggestion("book-1", user_id=2)

        self.assertEqual([call[0] for call in user_abs.calls], ["progress", "details", "ebook_files", "search_ebooks"])
        self.assertEqual(user_bl.calls, [("search_books", "User Book")])
        self.assertEqual(user_cwa.calls, [("search_ebooks", "User Book Author")])
        self.assertEqual(global_abs.calls, [])
        self.assertEqual(global_bl.calls, [])
        self.assertEqual(global_cwa.calls, [])
        self.assertEqual(len(mgr.database_service.saved), 1)

    def test_user_filter_skips_abs_books_not_accessible_to_user_token(self):
        mgr = SyncManager.__new__(SyncManager)
        mgr.sync_clients = {"ABS": _FakeABSSyncClient(accessible={"allowed"})}
        # All three are this user's claimed books (linked); the ABS token still
        # gates the audio items by accessibility.
        mgr.database_service = _FakeStateDB(
            state_abs_ids={"ebook"}, linked={2: {"allowed", "forbidden", "ebook"}}
        )
        books = [
            _FakeBook("allowed"),
            _FakeBook("forbidden"),
            _FakeBook("ebook", sync_mode="ebook_only"),
        ]

        token = set_current_user_id(2)
        try:
            visible = mgr._filter_books_for_current_user(books, bulk_states_per_client={})
        finally:
            reset_current_user_id(token)

        self.assertEqual([b.abs_id for b in visible], ["allowed", "ebook"])
        self.assertEqual(
            mgr.sync_clients["ABS"].abs_client.calls,
            ["allowed", "forbidden"],
        )

    def test_user_filter_allows_linked_ebook_only_book_without_state_rows(self):
        # An ebook-only book the user has claimed (user_books link) must sync even
        # before any state row exists, so the first KoSync read can bootstrap it.
        # Regression: previously skipped forever (no state -> skipped -> no state).
        mgr = SyncManager.__new__(SyncManager)
        mgr.sync_clients = {"ABS": _FakeABSSyncClient(accessible=set())}
        mgr.database_service = _FakeStateDB(state_abs_ids=set(), linked={1: {"ebook-linked"}})
        books = [
            _FakeBook("ebook-linked", sync_mode="ebook_only"),
            _FakeBook("ebook-unlinked", sync_mode="ebook_only"),
        ]

        token = set_current_user_id(1)
        try:
            visible = mgr._filter_books_for_current_user(books, bulk_states_per_client={})
        finally:
            reset_current_user_id(token)

        self.assertEqual([b.abs_id for b in visible], ["ebook-linked"])

    def test_user_filter_skips_book_with_state_but_no_link(self):
        # Cross-user leak guard: a state mis-attributed to this user (e.g. a device
        # that authenticated as the admin) on a book they do NOT own (no link) must
        # not sync — otherwise it would be pushed to this user's ABS/StoryGraph.
        mgr = SyncManager.__new__(SyncManager)
        mgr.sync_clients = {"ABS": _FakeABSSyncClient(accessible={"dcc"})}
        mgr.database_service = _FakeStateDB(state_abs_ids={"dcc"}, linked={})
        books = [_FakeBook("dcc")]

        token = set_current_user_id(1)
        try:
            visible = mgr._filter_books_for_current_user(books, bulk_states_per_client={})
        finally:
            reset_current_user_id(token)

        self.assertEqual(visible, [])
        # Not linked -> skipped before the ABS access check even runs.
        self.assertEqual(mgr.sync_clients["ABS"].abs_client.calls, [])

    def test_user_filter_fails_closed_when_link_check_errors(self):
        mgr = SyncManager.__new__(SyncManager)
        mgr.sync_clients = {"ABS": _FakeABSSyncClient(accessible={"book-1"})}
        mgr.database_service = _FailingLinkDB(linked={1: {"book-1"}})
        books = [_FakeBook("book-1")]

        token = set_current_user_id(1)
        try:
            visible = mgr._filter_books_for_current_user(books, bulk_states_per_client={})
        finally:
            reset_current_user_id(token)

        self.assertEqual(visible, [])
        self.assertEqual(mgr.sync_clients["ABS"].abs_client.calls, [])

    def test_user_filter_allows_abs_books_seen_in_bulk_without_detail_call(self):
        mgr = SyncManager.__new__(SyncManager)
        mgr.sync_clients = {"ABS": _FakeABSSyncClient(accessible=set())}
        mgr.database_service = _FakeStateDB(linked={2: {"bulk-visible"}})
        books = [_FakeBook("bulk-visible")]

        token = set_current_user_id(2)
        try:
            visible = mgr._filter_books_for_current_user(
                books,
                bulk_states_per_client={"ABS": {"bulk-visible": {"currentTime": 10}}},
            )
        finally:
            reset_current_user_id(token)

        self.assertEqual([b.abs_id for b in visible], ["bulk-visible"])
        self.assertEqual(mgr.sync_clients["ABS"].abs_client.calls, [])

    def test_user_filter_lists_items_once_when_api_me_grants_all_items(self):
        mgr = SyncManager.__new__(SyncManager)
        mgr.sync_clients = {"ABS": _FakeABSSyncClient(accessible={"book-1"})}
        abs_api = mgr.sync_clients["ABS"].abs_client
        abs_api.listed = {"book-1"}
        mgr.database_service = _FakeStateDB(linked={2: {"book-1", "deleted"}})
        books = [_FakeBook("book-1"), _FakeBook("deleted")]

        sees_all = ABSBulkProgress()
        sees_all.can_access_all_items = True

        def run(bulk_states_per_client):
            abs_api.calls = []
            token = set_current_user_id(2)
            try:
                visible = mgr._filter_books_for_current_user(books, bulk_states_per_client)
            finally:
                reset_current_user_id(token)
            return [b.abs_id for b in visible], abs_api.calls

        # A listed item needs no request; a miss gets its own authoritative check
        self.assertEqual(run({"ABS": sees_all}), (["book-1"], ["<listing>", "deleted"]))
        # Permission comes from the bulk result itself, not from shared client state
        self.assertEqual(run({"ABS": {}}), (["book-1"], ["book-1", "deleted"]))
        # Without this cycle's bulk read (Instant Sync) each item is checked
        self.assertEqual(run({}), (["book-1"], ["book-1", "deleted"]))
        # A failed listing falls back to checking each item
        abs_api.listed = None
        self.assertEqual(run({"ABS": sees_all}), (["book-1"], ["<listing>", "book-1", "deleted"]))

    def test_listed_miss_that_exists_is_kept_and_deleted_item_warns_once(self):
        mgr = SyncManager.__new__(SyncManager)
        mgr.sync_clients = {"ABS": _FakeABSSyncClient(accessible={"new-item"})}
        abs_api = mgr.sync_clients["ABS"].abs_client
        abs_api.listed = set()  # stale listing: the new item is not in it yet
        mgr.database_service = _FakeStateDB(linked={2: {"new-item", "gone-xyz"}})
        sees_all = ABSBulkProgress()
        sees_all.can_access_all_items = True
        books = [_FakeBook("new-item"), _FakeBook("gone-xyz")]

        def run():
            token = set_current_user_id(2)
            try:
                return [b.abs_id for b in mgr._filter_books_for_current_user(books, {"ABS": sees_all})]
            finally:
                reset_current_user_id(token)

        with self.assertLogs("src.sync_manager", level="DEBUG") as logs:
            self.assertEqual(run(), ["new-item"])
            self.assertEqual(run(), ["new-item"])
        loud = [r for r in logs.records if r.levelno == logging.WARNING and "not in the library listing" in r.getMessage()]
        self.assertEqual(len(loud), 1)
        self.assertEqual(loud[0].getMessage(), "\u26a0\ufe0f ABS: Skipping item 'gone-xyz' for user_id=2: not in the library listing")

    def test_ownership_failure_logs_each_skipped_book(self):
        mgr = SyncManager.__new__(SyncManager)
        mgr.sync_clients = {"ABS": _FakeABSSyncClient(accessible={"book-1"})}
        mgr.database_service = _FailingLinkDB(linked={1: {"book-1"}})
        token = set_current_user_id(1)
        try:
            with self.assertLogs("src.sync_manager", level="WARNING") as logs:
                mgr._filter_books_for_current_user([_FakeBook("book-1")], bulk_states_per_client={})
        finally:
            reset_current_user_id(token)
        messages = [r.getMessage() for r in logs.records]
        self.assertIn("Skipping 'book-1' for user_id=1: ownership check failed: db unavailable", messages)


class _FakeUser:
    def __init__(self, uid, active=1):
        self.id = uid
        self.active = active


class _FakeDB:
    def __init__(self, users):
        self._users = users

    def list_users(self):
        return self._users


class _Unconfigured:
    def is_configured(self):
        return False


class TestRunSyncForAllUsers(unittest.TestCase):
    def _mgr(self, users, bundles, registry=True):
        mgr = SyncManager.__new__(SyncManager)
        mgr.database_service = _FakeDB(users)
        mgr.user_client_registry = _FakeRegistry(bundles) if registry else None
        mgr._calls = []
        mgr.sync_cycle = lambda target_abs_id=None, user_id=None, wait_for_lock=False: mgr._calls.append((target_abs_id, user_id))
        return mgr

    def test_loops_eligible_users(self):
        bundles = {
            1: _FakeBundle({"ABS": _FakeClient()}),
            2: _FakeBundle({"KoSync": _FakeClient()}),
        }
        mgr = self._mgr([_FakeUser(1), _FakeUser(2)], bundles)
        mgr.run_sync_for_all_users(target_abs_id="bookX")
        self.assertEqual(set(mgr._calls), {("bookX", 1), ("bookX", 2)})

    def test_skips_users_with_no_configured_clients(self):
        bundles = {
            1: _FakeBundle({"ABS": _FakeClient()}),
            2: _FakeBundle({"CWA": _Unconfigured()}),
        }
        mgr = self._mgr([_FakeUser(1), _FakeUser(2)], bundles)
        mgr.run_sync_for_all_users()
        self.assertEqual(mgr._calls, [(None, 1)])

    def test_skips_inactive_users(self):
        bundles = {1: _FakeBundle({"ABS": _FakeClient()}), 2: _FakeBundle({"ABS": _FakeClient()})}
        mgr = self._mgr([_FakeUser(1), _FakeUser(2, active=0)], bundles)
        mgr.run_sync_for_all_users()
        self.assertEqual(mgr._calls, [(None, 1)])

    def test_falls_back_to_single_cycle_without_registry(self):
        mgr = self._mgr([_FakeUser(1)], {}, registry=False)
        mgr.run_sync_for_all_users(target_abs_id="b")
        self.assertEqual(mgr._calls, [("b", None)])  # default cycle, no user

    def test_falls_back_when_no_eligible_users(self):
        mgr = self._mgr([], {})
        mgr.run_sync_for_all_users()
        self.assertEqual(mgr._calls, [(None, None)])


class _BusyLock:
    def acquire(self, *args, **kwargs):
        return False


class TestPendingSyncUserScope(unittest.TestCase):
    def test_lock_timeout_queues_and_replays_with_user_id(self):
        registry = _FakeRegistry({2: _FakeBundle({"KoSync": _FakeClient()})})
        mgr = SyncManager.__new__(SyncManager)
        mgr._global_sync_clients = {}
        mgr.user_client_registry = registry
        mgr._sync_lock = _BusyLock()
        mgr._pending_sync_lock = threading.Lock()
        mgr._pending_sync_books = set()
        mgr._replay_worker_running = False
        mgr._post_cycle_callbacks = []
        mgr._sync_cycle_internal = lambda target_abs_id=None: None

        # Use the real sync_cycle to trigger the timeout→queue path
        mgr.sync_cycle(target_abs_id="book-1", user_id=2)
        self.assertEqual(mgr._pending_sync_books, {(2, "book-1")})

        # Now set up a mock for the worker's replay of the queued item
        replayed = []
        def _fake_sync_cycle(target_abs_id=None, user_id=None):
            replayed.append((target_abs_id, user_id))
        mgr.sync_cycle = _fake_sync_cycle

        from unittest.mock import patch
        with patch("src.sync_manager.threading.Thread") as thread_cls:
            mgr._dispatch_pending_syncs()

        self.assertEqual(mgr._pending_sync_books, set())
        thread_cls.assert_called_once()
        # Execute the worker synchronously to verify it replays correctly.
        worker_target = thread_cls.call_args.kwargs["target"]
        worker_target()

        self.assertEqual(replayed, [("book-1", 2)])
        self.assertFalse(mgr._replay_worker_running)

    def test_dispatch_handles_mixed_none_and_int_user_ids(self):
        # A global cycle (user_id=None) and a per-user instant sync (user_id=int)
        # can queue in the same busy window. Sorting the mixed set must not raise
        # TypeError — which, because the clear() is on the next line, would strand
        # the queue and stop every future replay until a restart.
        mgr = SyncManager.__new__(SyncManager)
        mgr._pending_sync_lock = threading.Lock()
        mgr._pending_sync_books = {(None, "book-a"), (2, "book-b"), (1, "book-a")}
        mgr._replay_worker_running = False
        mgr.sync_cycle = lambda **kw: None

        from unittest.mock import patch
        with patch("src.sync_manager.threading.Thread") as thread_cls:
            mgr._dispatch_pending_syncs()
            # Dispatch clears the set and captures items in the worker.
            self.assertEqual(mgr._pending_sync_books, set())
            worker_target = thread_cls.call_args.kwargs["target"]

        # Execute the worker to drain all queued items.
        replayed = []
        mgr.sync_cycle = lambda target_abs_id=None, user_id=None: replayed.append((target_abs_id, user_id))
        worker_target()
        self.assertEqual(
            set(replayed),
            {("book-a", None), ("book-b", 2), ("book-a", 1)},
        )
        self.assertFalse(mgr._replay_worker_running)


class TestReplayWorkerSerialism(unittest.TestCase):
    """Verify the serial replay worker starts at most one worker and preserves
    queued target_abs_id / user_id pairs."""

    def test_multi_item_replay_starts_at_most_one_worker(self):
        mgr = SyncManager.__new__(SyncManager)
        mgr._pending_sync_lock = threading.Lock()
        mgr._pending_sync_books = {
            (None, "book-a"),
            (2, "book-b"),
            (1, "book-c"),
        }
        mgr._replay_worker_running = False
        mgr._sync_cycle_calls = []

        def _fake_sync_cycle(target_abs_id=None, user_id=None):
            mgr._sync_cycle_calls.append((target_abs_id, user_id))

        mgr.sync_cycle = _fake_sync_cycle

        from unittest.mock import patch
        with patch("src.sync_manager.threading.Thread") as thread_cls:
            mgr._dispatch_pending_syncs()
            # The dispatch itself only starts one thread.
            self.assertEqual(thread_cls.call_count, 1)
            worker_target = thread_cls.call_args.kwargs["target"]

        # Execute the worker synchronously to verify behaviour.
        worker_target()

        # All three queued items were replayed.
        self.assertEqual(
            set(mgr._sync_cycle_calls),
            {("book-a", None), ("book-b", 2), ("book-c", 1)},
        )
        # Worker is not running after draining.
        self.assertFalse(mgr._replay_worker_running)

    def test_second_dispatch_while_worker_runs_is_noop(self):
        mgr = SyncManager.__new__(SyncManager)
        mgr._pending_sync_lock = threading.Lock()
        mgr._pending_sync_books = set()
        mgr._replay_worker_running = True

        from unittest.mock import patch
        with patch("src.sync_manager.threading.Thread") as thread_cls:
            mgr._dispatch_pending_syncs()
            thread_cls.assert_not_called()

    def test_empty_queue_does_not_start_worker(self):
        mgr = SyncManager.__new__(SyncManager)
        mgr._pending_sync_lock = threading.Lock()
        mgr._pending_sync_books = set()
        mgr._replay_worker_running = False

        from unittest.mock import patch
        with patch("src.sync_manager.threading.Thread") as thread_cls:
            mgr._dispatch_pending_syncs()
            thread_cls.assert_not_called()
        self.assertFalse(mgr._replay_worker_running)

    def test_dispatch_starts_worker_after_previous_worker_clears_flag(self):
        mgr = SyncManager.__new__(SyncManager)
        mgr._pending_sync_lock = threading.Lock()
        mgr._pending_sync_books = set()
        mgr._replay_worker_running = True

        from unittest.mock import patch
        with patch("src.sync_manager.threading.Thread") as thread_cls:
            mgr._dispatch_pending_syncs()
            thread_cls.assert_not_called()

            with mgr._pending_sync_lock:
                mgr._replay_worker_running = False
                mgr._pending_sync_books.add((4, "queued-after-worker"))

            mgr._dispatch_pending_syncs()
            thread_cls.assert_called_once()

    def test_worker_drains_items_added_during_run(self):
        mgr = SyncManager.__new__(SyncManager)
        mgr._pending_sync_lock = threading.Lock()
        mgr._pending_sync_books = {("x", "initial")}
        mgr._replay_worker_running = False
        mgr.sync_cycle = lambda **kw: None

        from unittest.mock import patch
        with patch("src.sync_manager.threading.Thread") as thread_cls:
            mgr._dispatch_pending_syncs()
            worker_target = thread_cls.call_args.kwargs["target"]

        call_log = []

        def _sync_with_inject(**kw):
            call_log.append(kw.get("target_abs_id"))
            if kw.get("target_abs_id") == "initial":
                with mgr._pending_sync_lock:
                    mgr._pending_sync_books.add((3, "injected"))

        mgr.sync_cycle = _sync_with_inject
        worker_target()

        self.assertEqual(set(call_log), {"initial", "injected"})
        self.assertFalse(mgr._replay_worker_running)


if __name__ == "__main__":
    unittest.main()
