"""Opening an unmatched book must run the complete discovery pipeline."""

import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from flask import Flask

from src.api import kosync_server
from src.api.bookorbit_client import BookOrbitClient
from src.db.database_service import DatabaseService
from src.db.models import Book, KosyncDocument, State
from src.utils.time_utils import utcnow
from src.utils.user_context import get_current_user_id


def _run_on_discovery_thread(callback):
    """Run a discovery job like ``_discovery_executor``: on a fresh thread, outside the request's user context."""
    with ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(callback).result()
    return MagicMock()


class TestUnmatchedDiscovery(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = DatabaseService(str(Path(self.tmp.name) / "test.db"))
        self.addCleanup(self.db.db_manager.engine.dispose)
        self.user = self.db.create_user("reader", "pw", role="user")
        self.container = MagicMock()
        self.bundle = SimpleNamespace(
            abs_client=MagicMock(), bookorbit_client=MagicMock(),
            booklore_client=MagicMock(), kavita_client=MagicMock(),
        )
        self.bundle.bookorbit_client.is_configured.return_value = True
        self.bundle.bookorbit_client.find_book_by_filename.return_value = {"id": 42}
        self.bundle.booklore_client.is_configured.return_value = False
        self.bundle.kavita_client.is_configured.return_value = False
        self.bundle.abs_client.is_configured.return_value = False
        self.bundle.abs_client.get_progress.return_value = None
        self.container.user_client_registry.return_value.get_clients.return_value = self.bundle
        self.container.ebook_parser.return_value.get_book_metadata.return_value = {
            "title": "Unmatched Book", "author": "Test Author",
        }
        self.container.ebook_parser.return_value.get_book_identifiers.return_value = set()
        for name, value in (
            ("_container", self.container), ("_database_service", self.db), ("_manager", None),
            ("_kosync_recent_external_puts", {}), ("_kosync_device_session_registry", {}),
        ):
            p = patch.object(kosync_server, name, value)
            p.start()
            self.addCleanup(p.stop)
        p = patch.object(kosync_server.observation_trail, "_trails", {})
        p.start()
        self.addCleanup(p.stop)
        p = patch.dict(os.environ, {
            "AUTO_CREATE_EBOOK_MAPPING": "true", "KOSYNC_AUTO_MAP_ON_AGREEMENT": "true",
            "KOSYNC_FURTHEST_WINS": "true", "SYNC_TRUST_CORROBORATED_REWIND": "true",
            "SYNC_REWIND_CORROBORATION_COUNT": "2", "INSTANT_SYNC_ENABLED": "true",
            "SYNC_DELTA_KOSYNC_PERCENT": "1",
        })
        p.start()
        self.addCleanup(p.stop)
        kosync_server._active_scans.clear()
        kosync_server._invalidate_filename_variant_index()
        self.addCleanup(kosync_server._invalidate_filename_variant_index)
        self.db.register_catalog_change_callback(kosync_server._invalidate_filename_variant_index)
        self.app = Flask(__name__)
        self.app.register_blueprint(kosync_server.kosync_sync_bp)
        self.client = self.app.test_client()
        self.hash = "f" * 32
        self.headers = {"x-auth-user": "reader", "x-auth-key": "secret"}

    def _open(self, expected_status=404):
        with (
            patch.object(kosync_server, "authenticate_kosync", return_value=(True, self.user.id)),
            patch.object(kosync_server, "_resolve_book_by_sibling_hash", return_value=None),
            patch.object(kosync_server, "_resolve_book_by_cwa_checksum", return_value=None),
            patch.object(kosync_server, "_try_find_epub_by_hash", return_value="Unmatched Book.epub"),
            patch.object(kosync_server._discovery_executor, "submit", side_effect=_run_on_discovery_thread),
        ):
            response = self.client.get(f"/syncs/progress/{self.hash}", headers=self.headers)
        self.assertEqual(response.status_code, expected_status)
        return response

    def _put(self, percentage, *, device_id="K", doc_hash=None, user_id=None,
             epub_filename="Unmatched Book.epub"):
        uid = self.user.id if user_id is None else user_id
        with (
            patch.object(kosync_server, "authenticate_kosync", return_value=(True, uid)),
            patch.object(kosync_server, "_resolve_book_by_sibling_hash", return_value=None),
            patch.object(kosync_server, "_resolve_book_by_cwa_checksum", return_value=None),
            patch.object(kosync_server, "_try_find_epub_by_hash", return_value=epub_filename),
            patch.object(kosync_server._discovery_executor, "submit", side_effect=_run_on_discovery_thread),
        ):
            response = self.client.put(
                "/syncs/progress",
                headers=self.headers,
                json={
                    "document": doc_hash or self.hash,
                    "progress": "/body/p[1]",
                    "percentage": percentage,
                    "device": "Kobo_monza",
                    "device_id": device_id,
                },
            )
        return response

    def test_open_checks_audiobook_and_maps_agreement(self):
        self.bundle.abs_client.is_configured.return_value = True
        self.bundle.abs_client.get_all_audiobooks.return_value = [{
            "id": "audio-1", "media": {"duration": 1000, "metadata": {
                "title": "Unmatched Book", "authorName": "Test Author", "isbn": "1234567890",
            }},
        }]
        self.container.ebook_parser.return_value.get_book_metadata.return_value["isbn"] = "1234567890"
        mapping = self.container.book_mapping_service.return_value
        def save_mapping(**kwargs):
            book = self.db.save_book(Book(abs_id="audio-1", abs_title="Unmatched Book", status="pending"))
            self.db.link_user_book(kwargs["user_id"], book.abs_id)
            return book
        mapping.create_audio_mapping_from_match.side_effect = save_mapping
        self._open()
        self.bundle.abs_client.get_all_audiobooks.assert_called_once()
        kwargs = mapping.create_audio_mapping_from_match.call_args.kwargs
        self.assertEqual(kwargs["ebook_source"], "BookOrbit")
        self.assertEqual(kwargs["ebook_source_id"], "42")
        self.assertEqual(kwargs["user_id"], self.user.id)
        self.assertEqual(self.db.get_kosync_document(self.hash).linked_abs_id, "audio-1")
        self.container.abs_client.assert_not_called()

    def test_open_without_audio_keeps_bookorbit_identity_and_user(self):
        self._open()
        book = self.db.get_book_by_kosync_id(self.hash)
        self.assertIsNotNone(book)
        self.assertEqual((book.ebook_source, book.ebook_source_id), ("BookOrbit", "42"))
        self.assertEqual(book.sync_mode, "ebook_only")
        self.assertTrue(self.db.is_user_linked(self.user.id, book.abs_id))
        link = self.db.get_user_bookorbit_link(self.user.id, book.abs_id)
        self.assertEqual(link["ebook_id"], "42")
        self.assertIsNone(get_current_user_id())
        self.container.bookorbit_client.assert_not_called()

    @patch.dict(os.environ, {"BOOKORBIT_ENABLED": "true"})
    def test_forward_put_links_bookorbit_ebook_with_subtitle_in_filename(self):
        title = "How I got Laid and Survived The Alien Apocalypse"
        filename = (
            f"{title}_ A Sci-fi, Time Travel, Alien Invasion, Harem Fantasy, "
            "Sci-Fi Erotica, Alternate History Story. (John Price_ You Must Save The Human Race.) (2022).epub"
        )
        self.container.ebook_parser.return_value.get_book_metadata.return_value = {
            "title": title, "author": "John Price",
        }
        bookorbit = BookOrbitClient(credentials={
            "BOOKORBIT_SERVER": "http://bookorbit.invalid",
            "BOOKORBIT_API_KEY": "test-key",
            "__allow_global_fallback__": False,
        })
        self.bundle.bookorbit_client = bookorbit

        def search(query, limit=20):
            return [{"id": 99, "title": title}, {"id": 6532, "title": title}] if query == title else []

        details = {
            99: {"files": [{"filename": "Different Edition.epub", "format": "epub"}]},
            6532: {"files": [{"filename": filename, "format": "epub"}]},
        }
        with (
            patch.object(bookorbit, "_search_raw", side_effect=search),
            patch.object(bookorbit, "get_book_detail", side_effect=details.get),
            patch.object(bookorbit, "get_book_by_id", return_value={"id": 6532}),
            patch.object(bookorbit, "_llm_match_from_cache", return_value=None),
        ):
            self.assertEqual(self._put(0.20, epub_filename=filename).status_code, 200)
            with self.assertLogs(kosync_server.logger, level="INFO") as logs:
                response = self._put(0.25, epub_filename=filename)

        self.assertEqual(response.status_code, 200)
        self.assertTrue(any(
            f"KOSync: Scheduled auto-discovery for unmapped document {self.hash}" in message
            for message in logs.output
        ))
        book = self.db.get_book_by_kosync_id(self.hash)
        self.assertEqual(book.sync_mode, "ebook_only")
        self.assertEqual((book.ebook_source, book.ebook_source_id), ("BookOrbit", "6532"))
        self.assertEqual(self.db.get_user_bookorbit_link(self.user.id, book.abs_id)["ebook_id"], "6532")

    def _kavita_hash_setup(self, *, bytes_hash=None):
        self.bundle.bookorbit_client.is_configured.return_value = False
        parser = self.container.ebook_parser.return_value
        parser.hash_method = "content"
        parser.get_kosync_id_from_bytes.return_value = bytes_hash or self.hash
        self.container.data_dir.return_value = Path(self.tmp.name)
        kavita = self.bundle.kavita_client
        kavita.is_configured.return_value = True
        kavita.find_book_by_koreader_hash.return_value = {"id": "73", "fileName": "Kavita Book.epub"}
        kavita.find_book_by_filename.return_value = {"id": "99"}
        kavita.download_book.return_value = b"kavita-epub"
        return kavita

    def _kavita_discovery_patches(self):
        return (
            patch.object(kosync_server, "_find_epub_by_cwa_checksum", return_value=None),
            patch.object(kosync_server, "_ebook_search_dirs", return_value=[]),
            patch.object(kosync_server, "get_current_user_id", return_value=self.user.id),
        )

    def test_unknown_hash_found_by_kavita_stored_hash(self):
        kavita = self._kavita_hash_setup()
        cwa, dirs, uid = self._kavita_discovery_patches()
        with cwa, dirs, uid, self.assertLogs(kosync_server.logger, level="INFO") as logs:
            self.assertEqual(kosync_server._try_find_epub_by_hash(self.hash), "Kavita Book.epub")
        kavita.find_book_by_koreader_hash.assert_called_once_with(self.hash)
        self.assertEqual((Path(self.tmp.name) / "epub_cache" / "Kavita Book.epub").read_bytes(), b"kavita-epub")
        doc = self.db.get_kosync_document(self.hash)
        self.assertEqual((doc.filename, doc.source), ("Kavita Book.epub", "kavita"))
        self.assertTrue(any("Matched EPUB via Kavita hash: Kavita Book.epub" in m for m in logs.output))

    def test_kavita_hash_whose_bytes_differ_is_not_used(self):
        kavita = self._kavita_hash_setup(bytes_hash="e" * 32)
        cwa, dirs, uid = self._kavita_discovery_patches()
        with cwa, dirs, uid:
            self.assertIsNone(kosync_server._try_find_epub_by_hash(self.hash))
        kavita.download_book.assert_called_once_with("73")
        self.assertFalse((Path(self.tmp.name) / "epub_cache" / "Kavita Book.epub").exists())
        self.assertIsNone(self.db.get_kosync_document(self.hash))

    def test_kavita_match_never_takes_another_books_cache_name(self):
        # Another reader's book already uses the same basename (different bytes): the
        # verified Kavita file must neither overwrite that cache file nor link to that book.
        self._kavita_hash_setup()
        self.db.save_book(Book(abs_id="other-book", abs_title="Other", ebook_filename="Kavita Book.epub",
                               ebook_source="BookOrbit", ebook_source_id="5", status="active"))
        other = self.db.create_user("other-reader", "pw", role="user")
        self.db.unlink_user_book(self.user.id, "other-book")
        self.db.link_user_book(other.id, "other-book")
        cache = Path(self.tmp.name) / "epub_cache"
        cache.mkdir(exist_ok=True)
        (cache / "Kavita Book.epub").write_bytes(b"other-readers-epub")
        cwa, dirs, uid = self._kavita_discovery_patches()
        # The mocked parser gives every EPUB the same identifiers; real files differ.
        ident = patch.object(kosync_server, "_resolve_book_by_epub_identifier", return_value=None)
        with cwa, dirs, uid, ident:
            self.assertEqual(kosync_server._try_find_epub_by_hash(self.hash), "kavita_73.epub")
            kosync_server._run_get_auto_discovery(self.hash, self.user.id)
        self.assertEqual((cache / "Kavita Book.epub").read_bytes(), b"other-readers-epub")
        self.assertEqual((cache / "kavita_73.epub").read_bytes(), b"kavita-epub")
        self.assertNotEqual(getattr(self.db.get_book_by_kosync_id(self.hash), "abs_id", None), "other-book")
        self.assertFalse(self.db.is_user_linked(self.user.id, "other-book"))

    def test_kavita_hash_sent_uppercase_still_matches_its_bytes(self):
        kavita = self._kavita_hash_setup()
        cwa, dirs, uid = self._kavita_discovery_patches()
        with cwa, dirs, uid:
            self.assertEqual(kosync_server._try_find_epub_by_hash(self.hash.upper()), "Kavita Book.epub")
        kavita.find_book_by_koreader_hash.assert_called_once_with(self.hash)

    def test_kavita_identity_ignores_stored_hashes_in_filename_mode(self):
        kavita = self._kavita_hash_setup()
        self.container.ebook_parser.return_value.hash_method = "filename"
        with patch.object(kosync_server, "get_current_user_id", return_value=self.user.id):
            identity = kosync_server._resolve_library_ebook_identity("Kavita Book.epub", self.hash)
        self.assertEqual(identity, ("Kavita", "99", None, None))
        kavita.find_book_by_koreader_hash.assert_not_called()

    def test_kavita_identity_prefers_the_hash_over_a_same_name_file(self):
        self._kavita_hash_setup()
        with patch.object(kosync_server, "get_current_user_id", return_value=self.user.id):
            identity = kosync_server._resolve_library_ebook_identity("Kavita Book.epub", self.hash)
        self.assertEqual(identity, ("Kavita", "73", None, None))

    def test_open_unknown_hash_maps_the_kavita_book(self):
        self._kavita_hash_setup()
        cwa, dirs, uid = self._kavita_discovery_patches()
        with cwa, dirs, uid:
            kosync_server._run_get_auto_discovery(self.hash, self.user.id)
        book = self.db.get_book_by_kosync_id(self.hash)
        self.assertIsNotNone(book)
        self.assertEqual((book.ebook_source, book.ebook_source_id), ("Kavita", "73"))
        self.assertTrue(self.db.is_user_linked(self.user.id, book.abs_id))

    def _hash_bookorbit(self, details):
        client = BookOrbitClient(credentials={
            "BOOKORBIT_SERVER": "http://bookorbit.invalid",
            "BOOKORBIT_API_KEY": "test-key",
            "__allow_global_fallback__": False,
        })
        def request(method, path, **kwargs):
            bid = int(path.rsplit("/", 1)[-1])
            detail = details.get(bid)
            response = MagicMock(status_code=200 if detail else 404)
            response.json.return_value = detail
            return response
        client._make_request = MagicMock(side_effect=request)
        client._search_raw = MagicMock(return_value=[
            {"id": bid, "title": "Unmatched Book"} for bid in details
        ])
        client.get_book_by_id = MagicMock(return_value={"id": 6532})
        client.download_book = MagicMock(side_effect=AssertionError("unexpected download"))
        client.get_all_books = MagicMock(return_value=[{"id": bid, "kind": "ebook"} for bid in details])
        return client

    @patch.dict(os.environ, {"BOOKORBIT_ENABLED": "true"})
    def test_long_subtitle_ebook_links_by_file_hash_when_filename_differs(self):
        self.container.ebook_parser.return_value.hash_method = "content"
        self.hash = "4530b926a88305ed52f8b44b8f0cd52b"
        filename = "Unmatched Book_ A Very Long Subtitle - Test Author (2022).epub"
        remote = "Renamed BookOrbit Original.epub"
        client = self._hash_bookorbit({
            99: {"id": 99, "files": [{"id": 100, "filename": filename,
                  "format": "epub", "fileHash": "a" * 32}]},
            6532: {"id": 6532, "files": [{"id": 16874, "filename": remote,
                    "format": "epub", "fileHash": self.hash}]},
        })
        self.bundle.bookorbit_client = client
        self.assertEqual(self._put(0.20, epub_filename=filename).status_code, 200)
        with self.assertLogs(kosync_server.logger, level="INFO") as logs:
            self.assertEqual(self._put(0.25, epub_filename=filename).status_code, 200)
        book = self.db.get_book_by_kosync_id(self.hash)
        self.assertIsNotNone(book)
        self.assertEqual((book.ebook_source, book.ebook_source_id, book.ebook_source_file_id),
                         ("BookOrbit", "6532", "16874"))
        self.assertEqual(book.original_ebook_filename, remote)
        self.assertEqual(self.db.get_user_bookorbit_link(self.user.id, book.abs_id)["ebook_id"], "6532")
        self.assertTrue(any(f"content hash {self.hash} matched book 6532 file 16874" in m
                            for m in logs.output))
        client.download_book.assert_not_called()

    @patch.dict(os.environ, {"BOOKORBIT_ENABLED": "true"})
    def test_same_name_decoy_with_other_hash_is_rejected(self):
        self.container.ebook_parser.return_value.hash_method = "content"
        filename = "Unmatched Book.epub"
        client = self._hash_bookorbit({
            99: {"id": 99, "files": [{"id": 100, "filename": filename,
                  "format": "epub", "fileHash": "a" * 32}]},
        })
        self.bundle.bookorbit_client = client
        self._put(0.20, epub_filename=filename)
        self._put(0.25, epub_filename=filename)
        book = self.db.get_book_by_kosync_id(self.hash)
        if book:
            self.assertNotEqual(book.ebook_source, "BookOrbit")
            self.assertIsNone(self.db.get_user_bookorbit_link(self.user.id, book.abs_id))
        client.download_book.assert_not_called()

    @patch.dict(os.environ, {"BOOKORBIT_ENABLED": "true"})
    def test_existing_bookorbit_filename_decoy_is_not_linked(self):
        self.container.ebook_parser.return_value.hash_method = "content"
        filename = "Unmatched Book.epub"
        old_hash = "a" * 32
        self.db.save_book(Book(abs_id="old", abs_title="Other edition", ebook_filename=filename,
                               ebook_source="BookOrbit", ebook_source_id="99",
                               kosync_doc_id=old_hash, status="active", sync_mode="ebook_only"))
        self.db.link_user_book(self.user.id, "old")
        self.bundle.bookorbit_client = self._hash_bookorbit({
            99: {"id": 99, "files": [{"id": 100, "filename": filename,
                  "format": "epub", "fileHash": old_hash}]},
        })
        self._put(0.20, epub_filename=filename)
        self._put(0.25, epub_filename=filename)
        self.assertIsNone(self.db.get_kosync_document(self.hash).linked_abs_id)
        self.assertEqual(self.db.get_book_by_kosync_id(old_hash).abs_id, "old")

    @patch.dict(os.environ, {"BOOKORBIT_ENABLED": "true"})
    def test_cross_book_collision_does_not_auto_link(self):
        self.container.ebook_parser.return_value.hash_method = "content"
        self.hash = "8b964999163e50867c18febd9e2499f6"
        client = self._hash_bookorbit({
            bid: {"id": bid, "files": [{"id": bid + 100, "filename": f"{bid}.epub",
                  "format": "epub", "fileHash": self.hash}]}
            for bid in (6560, 6562)
        })
        self.bundle.bookorbit_client = client
        client.get_book_detail(6560)
        client.get_book_detail(6562)
        self._put(0.20, epub_filename="6560.epub")
        self._put(0.25, epub_filename="6560.epub")
        self.assertIsNone(self.db.get_book_by_kosync_id(self.hash))
        self.assertIsNone(self.db.get_kosync_document(self.hash).linked_abs_id)

    @patch.dict(os.environ, {"BOOKORBIT_ENABLED": "true"})
    def test_partially_warmed_hash_collision_is_not_linked(self):
        self.container.ebook_parser.return_value.hash_method = "content"
        self.hash = "8b964999163e50867c18febd9e2499f6"
        client = self._hash_bookorbit({
            bid: {"id": bid, "files": [{"id": bid + 100, "filename": f"{bid}.epub",
                  "format": "epub", "fileHash": self.hash}]}
            for bid in (6560, 6562)
        })
        self.bundle.bookorbit_client = client
        client.get_book_detail(6560)
        client._search_raw.return_value = [{"id": 6562, "title": "6562"}]
        self._put(0.20, epub_filename="6562.epub")
        self._put(0.25, epub_filename="6562.epub")
        self.assertIsNone(self.db.get_book_by_kosync_id(self.hash))
        self.assertIsNone(self.db.get_kosync_document(self.hash).linked_abs_id)
        client._search_raw.assert_called()

    @patch.dict(os.environ, {"BOOKORBIT_ENABLED": "true"})
    def test_local_warm_hash_checks_catalog_when_title_search_misses_collision(self):
        self.container.ebook_parser.return_value.hash_method = "content"
        client = self._hash_bookorbit({
            bid: {"id": bid, "files": [{"id": bid + 100, "filename": f"{bid}.epub",
                                       "format": "epub", "fileHash": self.hash}]}
            for bid in (6560, 6562)
        })
        self.bundle.bookorbit_client = client
        client.get_book_detail(6560)
        client.get_all_books = MagicMock(return_value=[{"id": 6562, "kind": "ebook"}])
        client._search_raw.return_value = []
        self._put(0.20, epub_filename="6562.epub")
        self._put(0.25, epub_filename="6562.epub")
        self.assertIsNone(self.db.get_book_by_kosync_id(self.hash))
        self.assertIsNone(self.db.get_kosync_document(self.hash).linked_abs_id)

    def test_hashless_file_revision_invalidates_previous_byte_verification(self):
        book = {"id": 6532, "files": [
            {"id": 16874, "filename": "Original.epub", "format": "epub", "contentVersion": "old"},
        ]}
        client = self._hash_bookorbit({6532: book})
        client.download_book.side_effect = [b"original", b"replacement"]
        parser = self.container.ebook_parser.return_value
        parser.get_kosync_id_from_bytes.side_effect = [self.hash, "a" * 32]
        verify = kosync_server._bookorbit_missing_hash_verifier(
            client, parser, self.hash, kosync_server._BookOrbitDownloadBudget(2),
        )
        candidate = {"id": 6532, "fileId": 16874, "filename": "Original.epub", "fileHash": None}
        self.assertIsNotNone(client.confirm_ebook_hash_match(candidate, self.hash, verify_missing_hash=verify))
        book["files"][0]["contentVersion"] = "new"
        self.assertIsNone(client.confirm_ebook_hash_match(candidate, self.hash, verify_missing_hash=verify))
        self.assertEqual(client.download_book.call_count, 2)

    @patch.dict(os.environ, {"BOOKORBIT_ENABLED": "true"})
    def test_hashless_filename_candidate_requires_exact_bytes(self):
        self.container.ebook_parser.return_value.hash_method = "content"
        filename = "Unmatched Book.epub"
        client = self._hash_bookorbit({6532: {"id": 6532, "files": [
            {"id": 16874, "filename": filename, "format": "epub"}
        ]}})
        self.bundle.bookorbit_client = client
        client.download_book.side_effect = None
        client.download_book.return_value = b"wrong bytes"
        self.container.ebook_parser.return_value.get_kosync_id_from_bytes.return_value = "a" * 32
        self._put(0.20, epub_filename=filename)
        self._put(0.25, epub_filename=filename)
        book = self.db.get_book_by_kosync_id(self.hash)
        self.assertTrue(book is None or book.ebook_source != "BookOrbit")
        client.download_book.assert_called_once_with(6532, ebook_filename=filename, ebook_file_id=16874)

    @patch.dict(os.environ, {"BOOKORBIT_ENABLED": "true"})
    def test_hashless_exact_file_bytes_persist_verified_ids(self):
        self.container.ebook_parser.return_value.hash_method = "content"
        filename = "Unmatched Book.epub"
        client = self._hash_bookorbit({6532: {"id": 6532, "files": [
            {"id": 16873, "filename": "Other.epub", "format": "epub", "fileHash": "a" * 32},
            {"id": 16874, "filename": filename, "format": "epub", "contentVersion": "stable"}
        ]}})
        self.bundle.bookorbit_client = client
        client.download_book.side_effect = None
        client.download_book.return_value = b"correct bytes"
        self.container.ebook_parser.return_value.get_kosync_id_from_bytes.return_value = self.hash
        self._put(0.20, epub_filename=filename)
        self._put(0.25, epub_filename=filename)
        book = self.db.get_book_by_kosync_id(self.hash)
        self.assertEqual((book.ebook_source_id, book.ebook_source_file_id), ("6532", "16874"))
        client.download_book.assert_called_once_with(6532, ebook_filename=filename, ebook_file_id=16874)

    @patch.dict(os.environ, {"BOOKORBIT_ENABLED": "true"})
    def test_cached_hash_with_failed_search_stays_unresolved(self):
        self.container.ebook_parser.return_value.hash_method = "content"
        client = self._hash_bookorbit({6532: {"id": 6532, "files": [
            {"id": 16874, "filename": "Remote.epub", "format": "epub", "fileHash": self.hash}
        ]}})
        self.bundle.bookorbit_client = client
        client.get_book_detail(6532)
        client._search_raw.side_effect = RuntimeError("BookOrbit catalog search failed")
        self._put(0.20, epub_filename="Different.epub")
        self._put(0.25, epub_filename="Different.epub")
        self.assertIsNone(self.db.get_book_by_kosync_id(self.hash))
        self.assertIsNone(self.db.get_kosync_document(self.hash).linked_abs_id)

    @patch.dict(os.environ, {"BOOKORBIT_ENABLED": "true"})
    def test_two_verified_hashless_books_stay_unresolved(self):
        self.container.ebook_parser.return_value.hash_method = "content"
        filename = "Unmatched Book.epub"
        client = self._hash_bookorbit({
            bid: {"id": bid, "files": [{"id": bid + 100, "filename": filename, "format": "epub"}]}
            for bid in (6560, 6562)
        })
        self.bundle.bookorbit_client = client
        client.download_book.side_effect = None
        client.download_book.return_value = b"same bytes"
        self.container.ebook_parser.return_value.get_kosync_id_from_bytes.return_value = self.hash
        self._put(0.20, epub_filename=filename)
        self._put(0.25, epub_filename=filename)
        self.assertIsNone(self.db.get_book_by_kosync_id(self.hash))
        self.assertIsNone(self.db.get_kosync_document(self.hash).linked_abs_id)
        self.assertEqual(client.download_book.call_count, 2)

    @patch.dict(os.environ, {"BOOKORBIT_ENABLED": "true", "KOSYNC_BOOKORBIT_DISCOVERY_LIMIT": "1"})
    def test_hashless_scan_preserves_exact_identity_and_one_download_budget(self):
        self.container.ebook_parser.return_value.hash_method = "content"
        filename = "Original.epub"
        client = self._hash_bookorbit({6532: {"id": 6532, "files": [
            {"id": 16874, "filename": filename, "format": "epub", "contentVersion": "stable"}
        ]}})
        self.bundle.bookorbit_client = client
        client.get_all_books = MagicMock(return_value=[{"id": 6532, "kind": "ebook"}])
        client.download_book.side_effect = None
        client.download_book.return_value = b"exact file bytes"
        self.container.ebook_parser.return_value.get_kosync_id_from_bytes.return_value = self.hash
        self.container.data_dir.return_value = Path(self.tmp.name)
        from src.utils.user_context import set_current_user_id, reset_current_user_id
        token = set_current_user_id(self.user.id)
        try:
            with patch.object(kosync_server, "_try_find_epub_by_hash", side_effect=lambda h, **kw:
                    kosync_server._scan_bookorbit_for_hash(h, return_identity=True, **kw)):
                kosync_server._run_put_auto_discovery_inner(self.hash, self.user.id)
        finally:
            reset_current_user_id(token)
        book = self.db.get_book_by_kosync_id(self.hash)
        self.assertEqual((book.ebook_source, book.ebook_source_id, book.ebook_source_file_id),
                         ("BookOrbit", "6532", "16874"))
        self.assertEqual(self.db.get_kosync_document(self.hash).linked_abs_id, book.abs_id)
        client.download_book.assert_called_once_with(6532, ebook_filename=filename, ebook_file_id=16874)

    @patch.dict(os.environ, {"BOOKORBIT_ENABLED": "true", "KOSYNC_BOOKORBIT_DISCOVERY_LIMIT": "1"})
    def test_scan_miss_does_not_reset_filename_verification_budget(self):
        self.container.ebook_parser.return_value.hash_method = "content"
        filename = "Original.epub"
        client = self._hash_bookorbit({
            10: {"id": 10, "files": [{"id": 100, "filename": "Decoy.epub", "format": "epub"}]},
            6532: {"id": 6532, "files": [{"id": 16874, "filename": filename, "format": "epub"}]},
        })
        self.bundle.bookorbit_client = client
        client.get_all_books = MagicMock(return_value=[{"id": 10, "kind": "ebook"}])
        client.download_book.side_effect = None
        client.download_book.return_value = b"bytes"
        self.container.ebook_parser.return_value.get_kosync_id_from_bytes.side_effect = [
            "a" * 32, self.hash,
        ]

        def scan_then_local(doc_hash, **kw):
            self.assertIsNone(kosync_server._scan_bookorbit_for_hash(doc_hash, **kw))
            return filename

        from src.utils.user_context import set_current_user_id, reset_current_user_id
        token = set_current_user_id(self.user.id)
        try:
            with patch.object(kosync_server, "_try_find_epub_by_hash", side_effect=scan_then_local):
                kosync_server._run_put_auto_discovery_inner(self.hash, self.user.id)
        finally:
            reset_current_user_id(token)
        self.assertIsNone(self.db.get_book_by_kosync_id(self.hash))
        client.download_book.assert_called_once_with(10, ebook_filename="Decoy.epub", ebook_file_id=100)

    def test_rejected_ebook_hash_claim_leaves_no_mapping_or_link(self):
        self.container.ebook_parser.return_value.hash_method = "content"
        other = self.db.create_user("competitor", "pw", role="user")
        self.db.save_book(Book(abs_id="winner", abs_title="Winner", kosync_doc_id="a" * 32))
        self.db.save_kosync_document(KosyncDocument(
            document_hash=self.hash, linked_abs_id="winner", user_id=other.id,
            progress="/body/p[8]", percentage=0.7,
        ))
        manager = MagicMock()
        with (
            patch.object(kosync_server, "_bookorbit_new_mapping_allowed", return_value=True),
            patch.object(kosync_server, "_manager", manager),
        ):
            kosync_server._run_put_auto_discovery_inner(
                self.hash, self.user.id, epub_filename="Unmatched Book.epub",
                ebook_identity=("BookOrbit", "6532", "16874", "Unmatched Book.epub"),
            )
        abs_id = "ebook-" + self.hash[:16]
        self.assertIsNone(self.db.get_book(abs_id))
        self.assertIsNone(self.db.get_user_bookorbit_link(self.user.id, abs_id))
        self.assertFalse(self.db.is_user_linked(self.user.id, abs_id))
        doc = self.db.get_kosync_document(self.hash)
        self.assertEqual((doc.linked_abs_id, doc.user_id, doc.progress, float(doc.percentage)),
                         ("winner", other.id, "/body/p[8]", 0.7))
        manager.run_sync_for_all_users.assert_not_called()

    @patch.dict(os.environ, {"BOOKORBIT_ENABLED": "true"})
    def test_hash_index_is_per_reader(self):
        from src.utils.user_context import set_current_user_id, reset_current_user_id
        self.container.ebook_parser.return_value.hash_method = "content"
        filename = "Unmatched Book.epub"
        a = self._hash_bookorbit({6532: {"id": 6532, "files": [
            {"id": 16874, "filename": filename, "format": "epub", "fileHash": self.hash}
        ]}})
        b = self._hash_bookorbit({})
        b._search_raw.return_value = [{"id": 6532, "title": "Unmatched Book"}]
        b.get_all_books = MagicMock(return_value=[{"id": 6532, "kind": "ebook"}])
        self.bundle.bookorbit_client = a
        reader_b = self.db.create_user("reader-b", "pw", role="user")
        bundle_b = SimpleNamespace(**vars(self.bundle))
        bundle_b.bookorbit_client = b
        self.container.user_client_registry.return_value.get_clients.side_effect = (
            lambda uid: self.bundle if uid == self.user.id else bundle_b
        )
        a.get_book_detail(6532)
        self.assertEqual(a.find_ebook_by_hash(self.hash)["id"], 6532)
        a._make_request.reset_mock()
        token = set_current_user_id(reader_b.id)
        try:
            self.assertEqual(kosync_server._resolve_library_ebook_source(filename, self.hash), (None, None))
            self.assertIsNone(kosync_server._scan_bookorbit_for_hash(self.hash))
            with patch.object(kosync_server, "_try_find_epub_by_hash", return_value=None):
                kosync_server._run_put_auto_discovery_inner(self.hash, reader_b.id)
        finally:
            reset_current_user_id(token)
        self.assertEqual(self.db.get_all_books(user_id=reader_b.id), [])
        self.assertIsNone(self.db.get_book_by_kosync_id(self.hash))
        self.assertTrue(b._make_request.called)
        a._make_request.assert_not_called()

    def test_open_known_unlinked_document_does_not_match(self):
        self.db.save_kosync_document(KosyncDocument(
            document_hash=self.hash, percentage=0.2, progress="/body/p[1]", user_id=self.user.id,
        ))
        with self.assertLogs(kosync_server.logger, level="INFO") as logs:
            self._open(expected_status=200)
        self.assertIsNone(self.db.get_book_by_kosync_id(self.hash))
        self.assertAlmostEqual(float(self.db.get_kosync_document(self.hash).percentage), 0.2)
        self.assertTrue(any(f"Not matching {self.hash} on open" in r.getMessage() for r in logs.records))

    def test_stale_backward_put_on_removed_book_does_not_rematch(self):
        from datetime import datetime
        self.db.save_kosync_document(KosyncDocument(
            document_hash=self.hash, percentage=0.4446, progress="/body/p[1]",
            user_id=self.user.id, device="abs-sync-bot", device_id="abs-sync-bot",
        ))
        self.db.upsert_user_kosync_progress(
            self.hash, 0.4446, progress="/body/p[1]",
            device="abs-sync-bot", device_id="abs-sync-bot",
            timestamp=datetime.utcnow(), user_id=self.user.id,
        )
        with self.assertLogs(kosync_server.logger, level="INFO") as logs:
            resp = self._put(0.1658)
        self.assertEqual(resp.status_code, 200)
        self.assertIsNone(self.db.get_book_by_kosync_id(self.hash))
        self.assertTrue(any(
            f"Not matching {self.hash} from 'Kobo_monza' yet" in r.getMessage()
            and "no qualifying forward reading from this device" in r.getMessage()
            for r in logs.records
        ))

    def test_first_put_for_unseen_document_does_not_match(self):
        with self.assertLogs(kosync_server.logger, level="INFO") as logs:
            resp = self._put(0.05)
        self.assertEqual(resp.status_code, 200)
        self.assertIsNone(self.db.get_book_by_kosync_id(self.hash))
        self.assertTrue(any("no qualifying forward reading from this device" in r.getMessage() for r in logs.records))

    def test_forward_put_on_known_document_matches(self):
        self._put(0.20)
        with self.assertLogs(kosync_server.logger, level="INFO"):
            resp = self._put(0.25)
        self.assertEqual(resp.status_code, 200)
        book = self.db.get_book_by_kosync_id(self.hash)
        self.assertIsNotNone(book)
        self.assertEqual(book.sync_mode, "ebook_only")
        self.assertTrue(self.db.is_user_linked(self.user.id, book.abs_id))

    @patch.dict(os.environ, {"SHARE_ALL_BOOKS_WITH_ALL_USERS": "false"})
    def test_regular_readers_discovered_ebook_is_not_linked_to_admin(self):
        """#575: an ebook-only mapping found from a reader's device belongs to that reader alone."""
        admin = self.db.create_user("admin", "pw", role="admin")
        self._put(0.20)
        with self.assertNoLogs("src.db.database_service", level="WARNING"):
            self._put(0.25)
        book = self.db.get_book_by_kosync_id(self.hash)
        self.assertEqual(book.sync_mode, "ebook_only")
        self.assertEqual(self.db.get_book_user_ids(book.abs_id), [self.user.id])
        self.assertFalse(self.db.is_user_linked(admin.id, book.abs_id))
        self.container.abs_client.assert_not_called()

    @patch.dict(os.environ, {"SHARE_ALL_BOOKS_WITH_ALL_USERS": "false"})
    def test_regular_readers_auto_mapped_audiobook_is_not_linked_to_admin(self):
        """#575: an audiobook auto-mapped from a reader's device belongs to that reader alone."""
        from src.services.book_mapping_service import BookMappingService

        admin = self.db.create_user("admin", "pw", role="admin")
        self.bundle.abs_client.is_configured.return_value = True
        self.bundle.abs_client.get_all_audiobooks.return_value = [{
            "id": "audio-1", "media": {"duration": 1000, "metadata": {
                "title": "Unmatched Book", "authorName": "Test Author", "isbn": "1234567890",
            }},
        }]
        self.container.abs_client.return_value = self.bundle.abs_client
        self.container.ebook_parser.return_value.get_book_metadata.return_value["isbn"] = "1234567890"
        mapping = BookMappingService(self.db, None, MagicMock(), None, {})
        self.container.book_mapping_service.return_value = mapping
        with patch.object(
            mapping, "create_audio_mapping_from_match", wraps=mapping.create_audio_mapping_from_match,
        ) as create:
            self._put(0.20)
            self._put(0.25)
        self.assertEqual(create.call_args.kwargs["user_id"], self.user.id)
        self.assertEqual(self.db.get_kosync_document(self.hash).linked_abs_id, "audio-1")
        self.assertEqual(self.db.get_book_user_ids("audio-1"), [self.user.id])
        self.assertFalse(self.db.is_user_linked(admin.id, "audio-1"))

    @patch.dict(os.environ, {"SYNC_ABS_EBOOK": "true"})
    def test_auto_mapped_audiobook_has_abs_ebook_item(self):
        """Auto-mapped audiobook inherits abs_ebook_item_id from discovery."""
        from src.services.book_mapping_service import BookMappingService

        self.bundle.abs_client.is_configured.return_value = True
        self.bundle.abs_client.get_all_audiobooks.return_value = [{
            "id": "audio-1", "media": {"duration": 1000, "metadata": {
                "title": "Unmatched Book", "authorName": "Test Author", "isbn": "1234567890",
            }},
        }]
        self.bundle.abs_client.find_ebook_item_for_file.return_value = "abs-ebook-1"
        self.container.abs_client.return_value = self.bundle.abs_client
        self.container.ebook_parser.return_value.get_book_metadata.return_value["isbn"] = "1234567890"
        mapping = BookMappingService(self.db, None, MagicMock(), None, {})
        self.container.book_mapping_service.return_value = mapping
        self._put(0.20)
        self._put(0.25)
        book = self.db.get_book("audio-1")
        self.assertIsNotNone(book)
        self.assertEqual(book.abs_ebook_item_id, "abs-ebook-1")

    def _discover_without_audio_or_bookorbit(self):
        self.bundle.bookorbit_client.find_book_by_filename.return_value = None
        self.bundle.abs_client.is_configured.return_value = True
        self.bundle.abs_client.get_all_audiobooks.return_value = []
        self.bundle.abs_client.find_ebook_item_for_file.return_value = "abs-ebook-1"
        self._put(0.20)
        self._put(0.25)
        return self.db.get_book_by_kosync_id(self.hash)

    @patch.dict(os.environ, {"SYNC_ABS_EBOOK": "true"})
    def test_abs_hosted_epub_is_linked_to_its_abs_item(self):
        """#576: a discovered EPUB that is an ABS item's primary ebook syncs to that item."""
        from src.sync_clients.abs_ebook_sync_client import ABSEbookSyncClient

        book = self._discover_without_audio_or_bookorbit()
        self.assertEqual(book.abs_ebook_item_id, "abs-ebook-1")
        self.assertIsNone(book.ebook_source)
        abs_ebook = ABSEbookSyncClient(MagicMock(), MagicMock())
        self.assertTrue(abs_ebook.supports_book(book))
        self.assertEqual(abs_ebook._resolve_target_id(book), "abs-ebook-1")
        self.container.abs_client.assert_not_called()

    @patch.dict(os.environ, {"SYNC_ABS_EBOOK": "false"})
    def test_abs_ebook_lookup_waits_for_abs_ebook_sync(self):
        """#576: with ABS ebook sync off, discovery leaves Audiobookshelf alone."""
        book = self._discover_without_audio_or_bookorbit()
        self.assertIsNone(book.ebook_source)
        self.assertIsNone(book.abs_ebook_item_id)
        self.bundle.abs_client.find_ebook_item_for_file.assert_not_called()

    @patch.dict(os.environ, {"SYNC_ABS_EBOOK": "true"})
    def test_bookorbit_and_abs_copies_both_link(self):
        """Both BookOrbit and Audiobookshelf copies are preserved on discovery."""
        from src.sync_clients.abs_ebook_sync_client import ABSEbookSyncClient

        self.bundle.abs_client.is_configured.return_value = True
        self.bundle.abs_client.get_all_audiobooks.return_value = []
        self.bundle.abs_client.find_ebook_item_for_file.return_value = "abs-ebook-1"
        self._put(0.20)
        self._put(0.25)
        book = self.db.get_book_by_kosync_id(self.hash)
        self.assertIsNotNone(book)
        self.assertEqual((book.ebook_source, book.ebook_source_id), ("BookOrbit", "42"))
        self.assertEqual(book.abs_ebook_item_id, "abs-ebook-1")
        abs_ebook = ABSEbookSyncClient(MagicMock(), MagicMock())
        self.assertTrue(abs_ebook.supports_book(book))
        self.assertEqual(abs_ebook._resolve_target_id(book), "abs-ebook-1")

    def test_reflow_jitter_is_not_forward_reading(self):
        self._put(0.20)
        with self.assertLogs(kosync_server.logger, level="INFO") as logs:
            resp = self._put(0.205)
        self.assertEqual(resp.status_code, 200)
        self.assertIsNone(self.db.get_book_by_kosync_id(self.hash))

    def test_ambiguous_audio_becomes_suggestion_instead_of_ebook_only(self):
        self.bundle.abs_client.is_configured.return_value = True
        self.bundle.abs_client.get_all_audiobooks.return_value = [{
            "id": "audio-1", "media": {"duration": 1000, "metadata": {
                "title": "Unmatched Book", "authorName": "Test Author",
            }},
        }]
        self.container.ollama_client.return_value.is_configured.return_value = False
        self._open()
        self.assertTrue(self.db.suggestion_exists(self.hash))
        self.assertIsNone(self.db.get_book_by_kosync_id(self.hash))
        self.container.book_mapping_service.assert_not_called()

    def _seed_linked_book(self, *, owner_id=None, linked=True, doc_hash=None):
        uid = self.user.id if owner_id is None else owner_id
        doc_hash = doc_hash or self.hash
        book = self.db.create_book(Book(
            abs_id="wake-" + doc_hash[:8], abs_title="Wake test", kosync_doc_id=doc_hash,
            original_ebook_filename="Unmatched Book.epub", status="active", user_id=uid,
        ))
        self.db.link_user_book(uid, book.abs_id)
        self.db.save_kosync_document(KosyncDocument(
            document_hash=doc_hash, linked_abs_id=book.abs_id if linked else None,
            percentage=.8, progress="/body/p[80]", device="Kobo_monza", device_id="K",
            timestamp=utcnow(), user_id=uid,
        ))
        self.db.upsert_user_kosync_progress(
            doc_hash, .8, progress="/body/p[80]", device="Kobo_monza", device_id="K",
            timestamp=utcnow(), user_id=uid,
        )
        self.db.save_state(State(
            book.abs_id, "kosync", percentage=.8, xpath="/body/p[80]", user_id=uid,
        ))
        return book

    def test_lower_removed_position_accumulates_forward_reading(self):
        self.db.save_kosync_document(KosyncDocument(
            self.hash, percentage=.4446, progress="/body/p[80]", user_id=self.user.id,
            device="abs-sync-bot", device_id="abs-sync-bot",
        ))
        with patch.dict(os.environ, {"SYNC_DELTA_KOSYNC_PERCENT": "0.5"}):
            for pct in (.1658, .1658, .1678, .1698):
                self.assertEqual(self._put(pct).status_code, 200)
                self.assertIsNone(self.db.get_book_by_kosync_id(self.hash))
            self._put(.1718)
        self.assertIsNotNone(self.db.get_book_by_kosync_id(self.hash))

    def test_first_large_forward_put_still_only_anchors(self):
        self.db.save_kosync_document(KosyncDocument(
            self.hash, percentage=.2, progress="/body/p[1]", user_id=self.user.id,
        ))
        self._put(.8)
        self.assertIsNone(self.db.get_book_by_kosync_id(self.hash))

    def test_discovery_evidence_is_scoped_and_repeated_values_do_not_qualify(self):
        other = self.db.create_user("other", "pw")
        with patch.object(kosync_server, "_schedule_auto_discovery") as schedule:
            self._put(.2)
            self._put(.212, device_id="second-device")
            self._put(.212, user_id=other.id)
            self._put(.212, doc_hash="e" * 32)
            schedule.assert_not_called()
            self._put(.215)
            with patch.dict(os.environ, {"SYNC_DELTA_KOSYNC_PERCENT": "0"}):
                self._put(.215)
            self.assertEqual(schedule.call_count, 1)

    def test_idle_and_backward_movement_reset_the_anchor(self):
        with patch.object(kosync_server.time, "monotonic", return_value=100):
            self._put(.2)
        with patch.object(kosync_server.time, "monotonic", return_value=700):
            self._put(.3)
        self.assertIsNone(self.db.get_book_by_kosync_id(self.hash))
        with patch.object(kosync_server.time, "monotonic", return_value=701):
            self._put(.304)
            self._put(.302)
            self._put(.311)
            self.assertIsNone(self.db.get_book_by_kosync_id(self.hash))
            self._put(.313)
        self.assertIsNotNone(self.db.get_book_by_kosync_id(self.hash))

    def test_removing_mapping_discards_previous_reading_evidence(self):
        for pct in (.2, .22, .23, .24):
            self._put(pct)
        book = self.db.get_book_by_kosync_id(self.hash)
        self.assertIsNotNone(book)
        self.db.delete_book(book.abs_id)
        self._put(.26)
        self.assertIsNone(self.db.get_book_by_kosync_id(self.hash))
        self._put(.28)
        self.assertIsNotNone(self.db.get_book_by_kosync_id(self.hash))

    def test_reported_zero_does_not_match_on_get(self):
        self._put(0)
        self._open()
        self.assertIsNone(self.db.get_book_by_kosync_id(self.hash))

    def test_metadata_only_zero_stub_can_match_on_get(self):
        self.db.save_kosync_document(KosyncDocument(
            self.hash, filename="Unmatched Book.epub", user_id=self.user.id,
        ))
        self._open()
        self.assertIsNotNone(self.db.get_book_by_kosync_id(self.hash))

    def _assert_foreign_put_is_private(self, *, linked):
        owner = self.db.create_user("owner", "pw")
        book = self._seed_linked_book(owner_id=owner.id, linked=linked)
        before = self.db.get_kosync_document(self.hash)
        self.assertEqual(self._put(.2).status_code, 404)
        after = self.db.get_kosync_document(self.hash)
        for field in ("user_id", "percentage", "progress", "device", "device_id", "linked_abs_id", "timestamp"):
            self.assertEqual(getattr(after, field), getattr(before, field), field)
        self.assertAlmostEqual(float(self.db.get_user_kosync_progress(self.hash, owner.id).percentage), .8)
        self.assertAlmostEqual(self.db.get_state(book.abs_id, "kosync", user_id=owner.id).percentage, .8)
        reader_progress = self.db.get_user_kosync_progress(self.hash, self.user.id)
        self.assertIsNotNone(reader_progress)
        self.assertAlmostEqual(float(reader_progress.percentage), .2)
        self.assertFalse(self.db.is_user_linked(self.user.id, book.abs_id))

    def test_foreign_linked_put_saves_only_requesting_reader(self):
        self._assert_foreign_put_is_private(linked=True)

    def test_foreign_primary_only_put_saves_only_requesting_reader(self):
        self._assert_foreign_put_is_private(linked=False)

    def test_same_device_wake_requires_new_reading_and_consumes_the_proof(self):
        book = self._seed_linked_book()
        for pct in (.15, .2):
            kosync_server.observation_trail.record_observation(
                "KoSync", book.abs_id, pct, "put", user_id=self.user.id, device="Kobo_monza",
            )
        with (
            patch.object(kosync_server, "_manager", object()),
            patch.object(kosync_server, "_record_kosync_event") as event,
            patch.object(kosync_server, "_update_grouped_kosync_session"),
        ):
            with self.assertLogs(kosync_server.logger, level="INFO") as logs:
                self._put(.2)
                self._put(.2)
            self.assertTrue(any("Ignored progress from 'Kobo_monza'" in x for x in logs.output))
            self.assertAlmostEqual(self._open(200).get_json()["percentage"], .8)
            self.assertAlmostEqual(float(self.db.get_user_kosync_progress(self.hash, self.user.id).percentage), .8)
            self.assertAlmostEqual(float(self.db.get_kosync_document(self.hash).percentage), .8)
            self.assertEqual(kosync_server._kosync_recent_external_puts, {})
            event.assert_not_called()
            self._put(.205)
            self.assertAlmostEqual(self._open(200).get_json()["percentage"], .205)
            self.assertEqual(event.call_count, 1)
            self.db.upsert_user_kosync_progress(
                self.hash, .8, progress="/body/p[80]", device="abs-sync-bot",
                device_id="abs-sync-bot", timestamp=utcnow(), user_id=self.user.id,
            )
            self.db.save_state(State(
                book.abs_id, "kosync", percentage=.8, xpath="/body/p[80]", user_id=self.user.id,
            ))
            self._put(.206)
            self.assertAlmostEqual(self._open(200).get_json()["percentage"], .8)
            self.assertEqual(event.call_count, 1)

    def test_other_device_user_or_book_cannot_supply_rewind_proof(self):
        book = self._seed_linked_book()
        other_book = self._seed_linked_book(doc_hash="e" * 32)
        other = self.db.create_user("other", "pw")
        self.db.link_user_book(other.id, book.abs_id)
        self.db.upsert_user_kosync_progress(
            self.hash, .8, progress="/body/p[80]", device="Kobo_monza", device_id="K",
            timestamp=utcnow(), user_id=other.id,
        )
        self.db.save_state(State(book.abs_id, "kosync", percentage=.8, xpath="/body/p[80]", user_id=other.id))
        for uid, target in ((other.id, book.abs_id), (self.user.id, other_book.abs_id)):
            for pct in (.15, .2):
                kosync_server.observation_trail.record_observation(
                    "KoSync", target, pct, "put", user_id=uid, device="Kobo_monza",
                )
        self._put(.2)
        self._put(.21, device_id="second-device")
        self._put(.21, user_id=other.id)
        self._put(.21, doc_hash="e" * 32)
        for uid, target in ((self.user.id, book.abs_id), (other.id, book.abs_id), (self.user.id, other_book.abs_id)):
            self.assertAlmostEqual(self.db.get_state(target, "kosync", user_id=uid).percentage, .8)

    def test_rewind_waits_for_configured_number_of_reports(self):
        book = self._seed_linked_book()
        with patch.dict(os.environ, {"SYNC_REWIND_CORROBORATION_COUNT": "3"}):
            self._put(.2)
            self._put(.205)
            self.assertAlmostEqual(self.db.get_state(book.abs_id, "kosync", user_id=self.user.id).percentage, .8)
            self._put(.21)
        self.assertAlmostEqual(self.db.get_state(book.abs_id, "kosync", user_id=self.user.id).percentage, .21)
