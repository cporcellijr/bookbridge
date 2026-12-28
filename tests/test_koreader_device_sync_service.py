import os
import shutil
import time
import unittest
from pathlib import Path
from unittest.mock import ANY, MagicMock, patch

from src.api.api_clients import ABSClient
from src.api.bookorbit_client import BookOrbitClient
from src.db.database_service import DatabaseService
from src.db.models import Book, KosyncDocument
from src.services.koreader_device_sync_service import KOReaderDeviceSyncService


from tests._streamed_downloads import streams
from tests._tmpdirs import process_test_dir
TEST_DIR = process_test_dir('test_koreader_device_sync_service')


class TestKOReaderDeviceSyncService(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if os.path.exists(TEST_DIR):
            shutil.rmtree(TEST_DIR)
        os.makedirs(TEST_DIR, exist_ok=True)
        cls.db = DatabaseService(os.path.join(TEST_DIR, "test.db"))

    def setUp(self):
        with self.db.get_session() as session:
            session.query(Book).delete()
            session.query(KosyncDocument).delete()

        self.books_dir = Path(TEST_DIR) / "books"
        self.cache_dir = Path(TEST_DIR) / "epub_cache"
        self.books_dir.mkdir(parents=True, exist_ok=True)
        self.cache_dir.mkdir(parents=True, exist_ok=True)

        ebook_parser = MagicMock()

        def resolve_book_path(filename):
            candidate = self.books_dir / filename
            if candidate.exists():
                return candidate
            cached = self.cache_dir / filename
            if cached.exists():
                return cached
            raise FileNotFoundError(filename)

        ebook_parser.resolve_book_path.side_effect = resolve_book_path
        ebook_parser.hash_method = "content"
        ebook_parser.get_kosync_id.side_effect = lambda filepath: f"hash-{Path(filepath).stem}"
        ebook_parser.get_kosync_content_id.side_effect = lambda filepath: f"hash-{Path(filepath).stem}"

        self.service = KOReaderDeviceSyncService(
            database_service=self.db,
            ebook_parser=ebook_parser,
            abs_client=MagicMock(),
            booklore_client=MagicMock(),
            cwa_client=MagicMock(),
            kavita_client=MagicMock(),
            epub_cache_dir=self.cache_dir,
            bookorbit_client=MagicMock(),
        )

    def _write_book_file(self, filename: str, content: bytes = b"epub") -> Path:
        path = self.books_dir / filename
        path.write_bytes(content)
        return path

    def test_manifest_prefers_original_non_storyteller_filename(self):
        self._write_book_file("kavita_187.epub")
        book = Book(
            abs_id="abs-1",
            abs_title="Dragon's Justice",
            ebook_filename="storyteller_abc.epub",
            original_ebook_filename="kavita_187.epub",
            kosync_doc_id="hash-1",
            status="active",
        )
        self.db.save_book(book)

        manifest = self.service.build_manifest()
        self.assertEqual(len(manifest["books"]), 1)
        item = manifest["books"][0]
        self.assertEqual(item["abs_id"], "abs-1")
        self.assertEqual(item["content_hash"], "hash-kavita_187")
        self.assertEqual(item["download_path"], "/koreader/device-sync/books/abs-1/download")
        self.assertEqual(item["size"], 4)
        self.assertEqual(item["filename"], "Dragon's Justice.epub")

    def test_manifest_uses_storyteller_artifact_for_ebook_only_mode(self):
        """Regression for #1375: when sync_mode is 'ebook_only' and the only
        available filename is a Storyteller artifact, it should be used instead
        of emitting a warning and skipping the book."""
        self._write_book_file("storyteller_abc.epub")
        book = Book(
            abs_id="abs-ebook-only-1",
            abs_title="Storyteller Only Book",
            ebook_filename="storyteller_abc.epub",
            original_ebook_filename=None,
            sync_mode="ebook_only",
            kosync_doc_id="hash-1",
            status="active",
        )
        self.db.save_book(book)

        with self.assertNoLogs("src.services.koreader_device_sync_service", level="WARNING"):
            manifest = self.service.build_manifest()

        self.assertEqual(len(manifest["books"]), 1)
        item = manifest["books"][0]
        self.assertEqual(item["abs_id"], "abs-ebook-only-1")
        self.assertEqual(item["content_hash"], "hash-storyteller_abc")
        self.assertEqual(item["download_path"], "/koreader/device-sync/books/abs-ebook-only-1/download")
        self.assertEqual(item["filename"], "Storyteller Only Book.epub")

    def test_manifest_excludes_audiobook_only_book_without_warning(self):
        """Audiobook-only mappings have no ebook file by design and must not be
        pulled into the ebook device-sync manifest -- previously every cycle
        logged a spurious "no original ebook filename" warning for them,
        forever, since such a book can never satisfy that check.
        """
        self._write_book_file("kavita_187.epub")
        ebook_book = Book(
            abs_id="abs-ebook-1",
            abs_title="Dragon's Justice",
            ebook_filename="kavita_187.epub",
            kosync_doc_id="hash-1",
            status="active",
        )
        audio_only_book = Book(
            abs_id="abs-audio-only-1",
            abs_title="Exiles",
            sync_mode="audiobook_only",
            kosync_doc_id="forging_abs-audio-only-1",
            status="active",
        )
        self.db.save_book(ebook_book)
        self.db.save_book(audio_only_book)

        with self.assertNoLogs("src.services.koreader_device_sync_service", level="WARNING"):
            manifest = self.service.build_manifest()

        self.assertEqual(len(manifest["books"]), 1)
        self.assertEqual(manifest["books"][0]["abs_id"], "abs-ebook-1")

    def test_manifest_adds_suffix_for_filename_collisions(self):
        self._write_book_file("kavita_1.epub")
        self._write_book_file("kavita_2.epub")
        self.db.save_book(
            Book(
                abs_id="abs-a",
                abs_title="Same Title",
                original_ebook_filename="kavita_1.epub",
                kosync_doc_id="hash-a",
                status="active",
            )
        )
        self.db.save_book(
            Book(
                abs_id="abs-b",
                abs_title="Same Title",
                original_ebook_filename="kavita_2.epub",
                kosync_doc_id="hash-b",
                status="active",
            )
        )

        manifest = self.service.build_manifest()
        filenames = sorted(item["filename"] for item in manifest["books"])
        self.assertEqual(
            filenames,
            ["Same Title__abs-a.epub", "Same Title__abs-b.epub"],
        )

    def test_one_unstattable_file_does_not_lose_the_whole_manifest(self):
        """A file deleted between resolution and sizing must cost only its own size.

        The cache-cleanup paths delete orphaned EPUBs concurrently. An unguarded
        stat() raised out of the whole build_manifest loop, so one vanished file
        left every book without a manifest entry.
        """
        self._write_book_file("kavita_1.epub")
        self._write_book_file("kavita_2.epub")
        for abs_id, filename in (("abs-a", "kavita_1.epub"), ("abs-b", "kavita_2.epub")):
            self.db.save_book(
                Book(
                    abs_id=abs_id,
                    abs_title=f"Book {abs_id}",
                    original_ebook_filename=filename,
                    kosync_doc_id=f"hash-{abs_id}",
                    status="active",
                )
            )

        # Reproduce the real race: the file is present when the artifact is
        # resolved and gone by the time the manifest item is sized.
        original_resolve = self.service._resolve_download_artifact

        def _resolve_then_delete(book, *args, **kwargs):
            resolved = original_resolve(book, *args, **kwargs)
            if resolved and str(getattr(book, "abs_id", "")) == "abs-a":
                Path(resolved["path"]).unlink()
            return resolved

        with patch.object(
            self.service, "_resolve_download_artifact", side_effect=_resolve_then_delete
        ):
            manifest = self.service.build_manifest()

        sizes = {item["abs_id"]: item["size"] for item in manifest["books"]}
        self.assertEqual(len(sizes), 2, "both books must still be in the manifest")
        self.assertIsNone(sizes["abs-a"], "the un-stat-able book reports no size")
        self.assertEqual(sizes["abs-b"], len(b"epub"))

    def test_unresolvable_book_is_reported_unavailable_not_silently_dropped(self):
        """A book whose file cannot be resolved right now must be flagged so the
        plugin does not delete the device copy; a deleted book is in neither list."""
        self._write_book_file("outage_present.epub")
        for abs_id, filename in (("abs-ok", "outage_present.epub"), ("abs-missing", "outage_absent.epub")):
            self.db.save_book(
                Book(
                    abs_id=abs_id,
                    abs_title=f"Book {abs_id}",
                    original_ebook_filename=filename,
                    kosync_doc_id=f"hash-{abs_id}",
                    status="active",
                )
            )
        self.db.save_book(
            Book(abs_id="abs-gone", abs_title="Gone", original_ebook_filename="outage_gone.epub",
                 kosync_doc_id="hash-gone", status="active")
        )
        real_get_book = self.db.get_book
        with patch.object(
            self.db, "get_book",
            side_effect=lambda abs_id, *a, **k: None if abs_id == "abs-gone" else real_get_book(abs_id, *a, **k),
        ):
            manifest = self.service.build_manifest()

        self.assertEqual([item["abs_id"] for item in manifest["books"]], ["abs-ok"])
        self.assertEqual(manifest["unavailable_abs_ids"], ["abs-missing"])

    def test_resolve_download_uses_local_original_file(self):
        source_path = self.books_dir / "kavita_187.epub"
        source_path.write_bytes(b"epub")
        self.db.save_book(
            Book(
                abs_id="abs-1",
                abs_title="Dragon's Justice",
                original_ebook_filename="kavita_187.epub",
                kosync_doc_id="hash-1",
                status="active",
            )
        )

        resolved = self.service.resolve_download("abs-1")
        self.assertIsNotNone(resolved)
        self.assertEqual(Path(resolved["path"]), source_path)
        self.assertEqual(resolved["filename"], "Dragon's Justice.epub")
        self.assertEqual(resolved["content_hash"], "hash-kavita_187")
        self.assertEqual(resolved["mime_type"], "application/epub+zip")

    def test_manifest_includes_shelves_from_mapping(self):
        self._write_book_file("horror.epub")
        self.db.save_book(
            Book(
                abs_id="abs-1",
                abs_title="Horror Book",
                original_ebook_filename="horror.epub",
                kosync_doc_id="hash-1",
                ebook_source="booklore",
                ebook_source_id="42",
                status="active",
            )
        )

        shelf_mapping = {"42": ["Sci-fi Horror", "Dark Fiction"]}
        manifest = self.service.build_manifest(shelf_mapping=shelf_mapping)
        self.assertEqual(len(manifest["books"]), 1)
        item = manifest["books"][0]
        self.assertEqual(item["shelves"], ["Sci-fi Horror", "Dark Fiction"])

    def test_manifest_revision_changes_when_shelves_change(self):
        base_item = {
            "abs_id": "abs-1",
            "filename": "Book.epub",
            "content_hash": "hash-1",
            "size": 123,
        }

        without_shelves = self.service._compute_revision([dict(base_item)])
        with_shelves = self.service._compute_revision([
            {**base_item, "shelves": ["Owned", "Sci-Fi"]}
        ])

        self.assertNotEqual(without_shelves, with_shelves)

    def test_manifest_revision_changes_when_an_unavailable_book_is_removed(self):
        """A device keeps an unavailable book; removing it later must change the
        revision, or the plugin's unchanged-revision short-circuit skips the delete."""
        from src.api import kosync_server

        items = [{"abs_id": "abs-1", "filename": "Book.epub", "content_hash": "hash-1", "size": 123}]
        self.assertNotEqual(
            self.service._compute_revision(items, ["abs-lost"]), self.service._compute_revision(items, []),
        )
        self.assertNotEqual(
            kosync_server._compute_manifest_revision(items, ["abs-lost"]),
            kosync_server._compute_manifest_revision(items),
        )
        self.assertEqual(
            self.service._compute_revision(items, []), kosync_server._compute_manifest_revision(items),
        )

    def test_manifest_no_shelves_when_disabled(self):
        self._write_book_file("plain.epub")
        self.db.save_book(
            Book(
                abs_id="abs-1",
                abs_title="Plain Book",
                original_ebook_filename="plain.epub",
                kosync_doc_id="hash-1",
                status="active",
            )
        )

        manifest = self.service.build_manifest()
        self.assertEqual(len(manifest["books"]), 1)
        item = manifest["books"][0]
        self.assertNotIn("shelves", item)

    def test_manifest_uses_unsorted_shelf_for_unmatched_book(self):
        self._write_book_file("unshelved.epub")
        self.db.save_book(
            Book(
                abs_id="abs-1",
                abs_title="Unshelved Book",
                original_ebook_filename="unshelved.epub",
                kosync_doc_id="hash-1",
                ebook_source="booklore",
                ebook_source_id="99",
                status="active",
            )
        )

        shelf_mapping = {"42": ["Fantasy"]}
        manifest = self.service.build_manifest(shelf_mapping=shelf_mapping)
        self.assertEqual(len(manifest["books"]), 1)
        item = manifest["books"][0]
        self.assertEqual(item["shelves"], ["Unsorted"])

    def test_manifest_uses_unsorted_shelf_when_source_id_missing(self):
        self._write_book_file("no-source.epub")
        self.db.save_book(
            Book(
                abs_id="abs-1",
                abs_title="No Source Book",
                original_ebook_filename="no-source.epub",
                kosync_doc_id="hash-1",
                status="active",
            )
        )

        manifest = self.service.build_manifest(shelf_mapping={"42": ["Fantasy"]})
        self.assertEqual(len(manifest["books"]), 1)
        item = manifest["books"][0]
        self.assertEqual(item["shelves"], ["Unsorted"])

    def test_manifest_and_download_use_resolved_cached_artifact_hash(self):
        self.service.booklore_client.is_configured.return_value = True
        self.service.booklore_client.download_book.return_value = b"remote-epub"

        self.db.save_book(
            Book(
                abs_id="abs-1",
                abs_title="Remote Book",
                original_ebook_filename="remote.epub",
                kosync_doc_id="stale-hash",
                ebook_source="booklore",
                ebook_source_id="42",
                status="active",
            )
        )

        manifest = self.service.build_manifest()
        self.assertEqual(len(manifest["books"]), 1)
        self.assertEqual(manifest["books"][0]["content_hash"], "hash-remote")

        # A primary may intentionally identify another EPUB build. Keep it stable
        # while linking the hash of the bytes actually served by the manifest.
        self.assertEqual(self.db.get_book("abs-1").kosync_doc_id, "stale-hash")
        served_doc = self.db.get_kosync_document("hash-remote")
        self.assertIsNotNone(served_doc)
        self.assertEqual(served_doc.linked_abs_id, "abs-1")

        resolved = self.service.resolve_download("abs-1")
        self.assertIsNotNone(resolved)
        # Compare resolved: a hosted copy now comes back from safe_cache_path, which
        # resolves for traversal safety. Identical on POSIX; on Windows an unresolved
        # "/tmp/..." expectation picks up a drive letter and only looks different.
        self.assertEqual(
            Path(resolved["path"]).resolve(),
            (self.cache_dir / "remote.epub").resolve(),
        )
        self.assertEqual(resolved["content_hash"], "hash-remote")

    def test_manifest_downloads_bookorbit_source_into_epub_cache(self):
        self.service.bookorbit_client.is_configured.return_value = True
        self.service.bookorbit_client.download_ebook_to_path.side_effect = streams(b"bookorbit-epub")

        self.db.save_book(
            Book(
                abs_id="abs-1",
                abs_title="Jackknife",
                original_ebook_filename="Jackknife.epub",
                kosync_doc_id="hash-Jackknife",
                ebook_source="BookOrbit",
                ebook_source_id="42",
                status="active",
            )
        )

        manifest = self.service.build_manifest()

        self.assertEqual(len(manifest["books"]), 1)
        self.assertEqual(manifest["books"][0]["content_hash"], "hash-Jackknife")
        self.assertEqual((self.cache_dir / "Jackknife.epub").read_bytes(), b"bookorbit-epub")
        self.service.bookorbit_client.download_ebook_to_path.assert_called_once_with("42", output_path=ANY, ebook_filename=None)

    def test_unpinned_bookorbit_book_over_the_in_memory_cap_reaches_the_reader(self):
        """Fleet 11376: "BookOrbit: ebook file ... exceeds in-memory limit (... > 104857600 bytes);
        use download_ebook_to_path" on every rebuild, so the book never reached KOReader."""
        body = b"a book larger than the cap"
        client = BookOrbitClient()
        response = MagicMock(status_code=200, headers={"Content-Length": str(len(body))})
        response.__enter__.return_value = response
        response.iter_content.side_effect = lambda chunk_size: iter([body[:10], body[10:]])
        detail = {"id": 42, "files": [
            {"id": 9, "filename": "Read-along.epub", "format": "epub"},
            {"id": 7, "filename": "Big.epub", "format": "epub", "role": "primary"},
        ]}
        self.service.bookorbit_client = client
        self.db.save_book(Book(abs_id="abs-1", abs_title="Big", original_ebook_filename="Big.epub",
                               kosync_doc_id="hash-Big", ebook_source="BookOrbit",
                               ebook_source_id="42", status="active"))

        with patch.object(client, "MAX_EBOOK_MEMORY_BYTES", 5), \
                patch.object(client, "is_configured", return_value=True), \
                patch.object(client, "get_book_detail", return_value=detail), \
                patch.object(client, "_get_fresh_token", return_value="tok"), \
                patch.object(client.session, "get", return_value=response) as get, \
                self.assertNoLogs("src.api.bookorbit_client", level="ERROR"):
            manifest = self.service.build_manifest()

        self.assertEqual([book["content_hash"] for book in manifest["books"]], ["hash-Big"])
        self.assertEqual((self.cache_dir / "Big.epub").read_bytes(), body)
        self.assertTrue(get.call_args.args[0].endswith("/api/v1/books/files/7/download"))

    def test_bookorbit_changed_hash_not_prelinked_by_reconcile_or_manifest(self):
        self._write_book_file("drifted.epub")
        self.db.save_book(Book(abs_id="abs-1", abs_title="Book",
                               original_ebook_filename="drifted.epub",
                               kosync_doc_id="old-hash", ebook_source="BookOrbit",
                               ebook_source_id="42", status="active"))
        self.db.ensure_linked_kosync_document("old-hash", "abs-1")
        self.assertEqual(self.service.reconcile_hashes()["linked"], 0)
        self.assertEqual(self.service.build_manifest()["books"], [])
        self.assertIsNone(self.db.get_kosync_document("hash-drifted"))
        self.assertEqual(self.db.get_kosync_document("old-hash").linked_abs_id, "abs-1")
        self.assertEqual(self.db.get_book("abs-1").kosync_doc_id, "old-hash")

    def test_manifest_downloads_kavita_source_by_mapped_chapter_id(self):
        """Natural Kavita filenames still resolve through ebook_source_id."""
        self.service.bookorbit_client.is_configured.return_value = False
        self.service.booklore_client.is_configured.return_value = False
        self.service.abs_client.is_configured.return_value = False
        self.service.cwa_client.is_configured.return_value = False
        self.service.kavita_client.is_configured.return_value = True
        self.service.kavita_client.download_book.return_value = b"kavita-epub"

        self.db.save_book(
            Book(
                abs_id="abs-kavita-1",
                abs_title="The Example",
                original_ebook_filename="The Example.epub",
                kosync_doc_id="stale-hash",
                ebook_source="Kavita",
                ebook_source_id="73",
                status="active",
            )
        )

        manifest = self.service.build_manifest()

        self.assertEqual(len(manifest["books"]), 1)
        self.assertEqual(manifest["books"][0]["content_hash"], "hash-The Example")
        self.assertEqual((self.cache_dir / "The Example.epub").read_bytes(), b"kavita-epub")
        self.service.kavita_client.download_book.assert_called_once_with("73")
        self.service.kavita_client.find_book_by_filename.assert_not_called()

    def test_abs_download_never_saves_another_format_under_the_mapped_name(self):
        """A mapping made while PDFs were offered got the item's EPUB as ``item-9_abs.pdf``."""
        response = MagicMock(status_code=200)
        with patch.dict(os.environ, {"ABS_SERVER": "http://abs.example", "ABS_KEY": "token"}):
            abs_client = ABSClient()
            abs_client.session = MagicMock()
            abs_client.session.get.return_value = response
            abs_client.download_file = MagicMock(return_value=True)
            self.service.abs_client = abs_client
            book = Book(abs_id="item-9", ebook_filename="item-9_abs.pdf")
            for extensions, file_id in (((".epub", ".PDF"), "1"), ((".epub",), None)):
                abs_client.download_file.reset_mock()
                response.json.return_value = {"libraryFiles": [
                    {"ino": str(n), "metadata": {"ext": ext}} for n, ext in enumerate(extensions)]}
                downloaded = self.service._download_from_abs(book, "item-9_abs.pdf", self.cache_dir / "item-9_abs.pdf")
                self.assertEqual(downloaded, file_id is not None, extensions)
                self.assertEqual(
                    [call.args[0] for call in abs_client.download_file.call_args_list],
                    [f"http://abs.example/api/items/item-9/file/{file_id}?token=token"] if file_id else [])

    def test_manifest_downloads_natural_filename_from_abs_id(self):
        """ABS uploads need not use the legacy ``{item_id}_abs.epub`` filename."""
        self.service.bookorbit_client.is_configured.return_value = False
        self.service.booklore_client.is_configured.return_value = False
        self.service.cwa_client.is_configured.return_value = False
        self.service.kavita_client.is_configured.return_value = False
        self.service.abs_client.is_configured.return_value = True
        self.service.abs_client.get_ebook_files.return_value = [
            {"ext": "epub", "stream_url": "https://abs.invalid/book.epub"}
        ]

        def download_file(_url, output_path):
            Path(output_path).write_bytes(b"abs-epub")
            return True

        self.service.abs_client.download_file.side_effect = download_file
        self.db.save_book(
            Book(
                abs_id="abs-item-42",
                abs_title="The Big Book of Cyberpunk Vol. I",
                original_ebook_filename=(
                    "The Big Book of Cyberpunk Vol. I - Jared Shurin.epub"
                ),
                kosync_doc_id="stale-hash",
                status="active",
            )
        )

        with self.assertNoLogs(
            "src.services.koreader_device_sync_service",
            level="WARNING",
        ):
            manifest = self.service.build_manifest()

        self.assertEqual(len(manifest["books"]), 1)
        self.service.abs_client.get_ebook_files.assert_called_once_with("abs-item-42", ext="epub")
        self.assertEqual(
            (
                self.cache_dir
                / "The Big Book of Cyberpunk Vol. I - Jared Shurin.epub"
            ).read_bytes(),
            b"abs-epub",
        )

    def test_matching_stored_hash_is_not_rewritten(self):
        self._write_book_file("kavita_187.epub")
        self.db.save_book(
            Book(
                abs_id="abs-1",
                abs_title="Already Correct",
                original_ebook_filename="kavita_187.epub",
                kosync_doc_id="hash-kavita_187",
                status="active",
            )
        )

        self.service.build_manifest()

        self.assertEqual(self.db.get_book("abs-1").kosync_doc_id, "hash-kavita_187")

    def test_served_hash_linked_as_sibling_even_when_matching(self):
        self._write_book_file("kavita_187.epub")
        self.db.save_book(
            Book(
                abs_id="abs-1",
                abs_title="Already Correct",
                original_ebook_filename="kavita_187.epub",
                kosync_doc_id="hash-kavita_187",
                status="active",
            )
        )

        self.service.build_manifest()

        # The served file's hash is now durably linked, so a BridgeSync device that
        # downloaded it resolves to the book via the document link (not just the column).
        served_doc = self.db.get_kosync_document("hash-kavita_187")
        self.assertIsNotNone(served_doc)
        self.assertEqual(served_doc.linked_abs_id, "abs-1")

    def test_drifted_primary_hash_preserved_with_served_hash_as_sibling(self):
        self._write_book_file("kavita_187.epub")
        self.db.save_book(
            Book(
                abs_id="abs-1",
                abs_title="Drifted",
                original_ebook_filename="kavita_187.epub",
                kosync_doc_id="stale-hash",
                status="active",
            )
        )

        self.service.build_manifest()

        self.assertEqual(self.db.get_book("abs-1").kosync_doc_id, "stale-hash")
        stale_doc = self.db.get_kosync_document("stale-hash")
        self.assertIsNotNone(stale_doc)
        self.assertEqual(stale_doc.linked_abs_id, "abs-1")
        served_doc = self.db.get_kosync_document("hash-kavita_187")
        self.assertIsNotNone(served_doc)
        self.assertEqual(served_doc.linked_abs_id, "abs-1")

    def test_active_device_hash_remains_primary(self):
        self._write_book_file("kavita_187.epub")
        self.db.save_book(
            Book(
                abs_id="abs-1",
                abs_title="Forged Book",
                original_ebook_filename="kavita_187.epub",
                kosync_doc_id="device-forged-hash",
                status="active",
            )
        )
        # A real reader (KOReader 'go7') is actively syncing against the forged-EPUB hash.
        self.db.save_kosync_document(
            KosyncDocument(
                document_hash="device-forged-hash",
                percentage=0.5,
                device="go7",
                device_id="go7",
                linked_abs_id="abs-1",
            )
        )

        self.service.build_manifest()

        # Device activity is not needed to protect the selected primary hash.
        self.assertEqual(self.db.get_book("abs-1").kosync_doc_id, "device-forged-hash")
        # The served-file hash is still linked as a sibling for BridgeSync devices.
        served_doc = self.db.get_kosync_document("hash-kavita_187")
        self.assertIsNotNone(served_doc)
        self.assertEqual(served_doc.linked_abs_id, "abs-1")

    def test_internal_bot_hash_remains_primary(self):
        self._write_book_file("kavita_187.epub")
        self.db.save_book(
            Book(
                abs_id="abs-1",
                abs_title="Bot Only",
                original_ebook_filename="kavita_187.epub",
                kosync_doc_id="stale-hash",
                status="active",
            )
        )
        # Internal activity does not make the primary hash eligible for replacement.
        self.db.save_kosync_document(
            KosyncDocument(
                document_hash="stale-hash",
                percentage=0.5,
                device="abs-sync-bot",
                device_id="abs-sync-bot",
                linked_abs_id="abs-1",
            )
        )

        self.service.build_manifest()

        self.assertEqual(self.db.get_book("abs-1").kosync_doc_id, "stale-hash")
        served_doc = self.db.get_kosync_document("hash-kavita_187")
        self.assertIsNotNone(served_doc)
        self.assertEqual(served_doc.linked_abs_id, "abs-1")

    def test_manifest_rebuild_is_idempotent_for_drifted_primary(self):
        self._write_book_file("kavita_187.epub")
        self.db.save_book(
            Book(
                abs_id="abs-1",
                abs_title="Pinned",
                original_ebook_filename="kavita_187.epub",
                kosync_doc_id="pinned-hash",
                status="active",
            )
        )

        self.service.build_manifest()
        self.service.build_manifest()

        self.assertEqual(self.db.get_book("abs-1").kosync_doc_id, "pinned-hash")
        linked_hashes = {
            doc.document_hash
            for doc in self.db.get_kosync_documents_for_book("abs-1")
        }
        self.assertEqual(linked_hashes, {"pinned-hash", "hash-kavita_187"})

    def test_kept_primary_is_logged_only_when_the_sibling_link_is_new(self):
        """Every manifest pass revisits a drifted primary; only the first link logs.

        Reported: the debug log repeated "keeping primary kosync_doc_id for ..."
        for ~40 books on every pass although nothing was relinked.
        """
        from src.services import koreader_device_sync_service as module

        self._write_book_file("kavita_187.epub")
        self.db.save_book(
            Book(
                abs_id="abs-1",
                abs_title="Pinned",
                original_ebook_filename="kavita_187.epub",
                kosync_doc_id="pinned-hash",
                status="active",
            )
        )

        def kept_primary_lines(mock_debug):
            return [
                c for c in mock_debug.call_args_list
                if str(c.args[0]).startswith("KOReader device-sync: keeping primary kosync_doc_id")
            ]

        with patch.object(module.logger, "debug") as first:
            self.service.build_manifest()
        self.assertEqual(len(kept_primary_lines(first)), 1)

        with patch.object(module.logger, "debug") as second:
            self.service.build_manifest()
        self.assertEqual(kept_primary_lines(second), [])
        self.assertEqual(self.db.get_kosync_document("pinned-hash").linked_abs_id, "abs-1")

    def test_bare_primary_hash_is_linked_during_manifest_build(self):
        self._write_book_file("kavita_187.epub")
        self.db.save_book(
            Book(
                abs_id="abs-1",
                abs_title="Bare Primary",
                original_ebook_filename="kavita_187.epub",
                kosync_doc_id="bare-primary-hash",
                status="active",
            )
        )

        self.service.build_manifest()

        primary_doc = self.db.get_kosync_document("bare-primary-hash")
        self.assertIsNotNone(primary_doc)
        self.assertEqual(primary_doc.linked_abs_id, "abs-1")

    def test_ensure_linked_kosync_document_upserts_and_relinks(self):
        for abs_id in ("abs-1", "abs-2"):
            self.db.save_book(Book(abs_id=abs_id, status="active"))
        # Creates a row when missing.
        self.assertTrue(self.db.ensure_linked_kosync_document("h1", "abs-1"))
        doc = self.db.get_kosync_document("h1")
        self.assertIsNotNone(doc)
        self.assertEqual(doc.linked_abs_id, "abs-1")
        # No-op when already linked to the same book.
        self.assertFalse(self.db.ensure_linked_kosync_document("h1", "abs-1"))
        # Relinks when pointing elsewhere.
        self.assertTrue(self.db.ensure_linked_kosync_document("h1", "abs-2"))
        self.assertEqual(self.db.get_kosync_document("h1").linked_abs_id, "abs-2")

    def test_reconcile_skips_book_deleted_after_catalog_snapshot(self):
        """A running pass must not resolve or link an already deleted snapshot entry."""
        self._write_book_file("deleted.epub")
        book = self.db.save_book(Book(abs_id="deleted", abs_title="Pattern Recognition",
                                     original_ebook_filename="deleted.epub", status="active"))
        snapshot = self.service._get_active_books()
        self.db.delete_book(book.abs_id)
        with patch.object(self.service, '_get_active_books', return_value=snapshot), \
                patch.object(self.service, '_resolve_source_path') as resolve:
            summary = self.service.reconcile_hashes()
        resolve.assert_not_called()
        self.assertEqual(summary['skipped'], 1)
        self.assertEqual(summary['linked'], 0)
        self.assertEqual(self.db.get_all_kosync_documents(), [])

    def test_reconcile_cannot_link_book_deleted_during_resolution(self):
        """Deletion during slow hashing must not recreate the reported orphan link."""
        self._write_book_file("deleted.epub")
        self.db.save_book(Book(abs_id="deleted", abs_title="Pattern Recognition",
                               original_ebook_filename="deleted.epub", status="active"))
        def hash_then_delete(path):
            self.db.delete_book('deleted')
            return 'stale-hash'
        self.service.ebook_parser.get_kosync_content_id.side_effect = hash_then_delete
        with self.assertLogs('src.services.koreader_device_sync_service', level='INFO') as logs:
            summary = self.service.reconcile_hashes()
        self.assertEqual(summary['linked'], 0)
        self.assertFalse(any("bound new hash stale-hash to 'Pattern Recognition'" in line for line in logs.output))
        self.assertIsNone(self.db.get_kosync_document('stale-hash'))

    def test_stale_user_snapshot_does_not_resolve_unclaimed_shared_book(self):
        user = self.db.create_user('removed-reader', 'password')
        other = self.db.create_user('remaining-reader', 'password')
        self.db.save_book(Book(abs_id='shared', original_ebook_filename='shared.epub',
                               status='active', user_id=user.id))
        self.db.link_user_book(other.id, 'shared')
        self.service.user_id = user.id
        snapshot = self.service._get_active_books()
        self.db.unlink_user_book(user.id, 'shared')
        with patch.object(self.service, '_get_active_books', return_value=snapshot), \
                patch.object(self.service, '_resolve_source_path') as resolve:
            summary = self.service.reconcile_hashes()
        resolve.assert_not_called()
        self.assertEqual(summary['skipped'], 1)
        self.assertIsNotNone(self.db.get_book('shared'))

    def test_missing_book_cannot_steal_existing_hash_link(self):
        self.db.save_book(Book(abs_id='remaining', status='active'))
        self.assertTrue(self.db.ensure_linked_kosync_document('existing-hash', 'remaining'))
        self.assertFalse(self.db.ensure_linked_kosync_document('existing-hash', 'deleted'))
        self.assertEqual(self.db.get_kosync_document('existing-hash').linked_abs_id, 'remaining')

    def test_reconcile_reports_primary_hash_owner_without_document_row(self):
        """9846: a missing document row can still have a primary Book owner."""
        self._write_book_file("shared.epub")
        self.db.save_book(Book(
            abs_id="primary-owner", abs_title="Primary owner",
            kosync_doc_id="hash-shared", status="active",
        ))
        self.db.save_book(Book(
            abs_id="requester", abs_title="Second copy",
            original_ebook_filename="shared.epub", status="active",
        ))
        self.assertIsNone(self.db.get_kosync_document("hash-shared"))

        with self.assertLogs("src.services.koreader_device_sync_service", level="WARNING") as logs:
            summary = self.service.reconcile_hashes()

        self.assertEqual(summary["conflicts"], 1)
        self.assertIn("owned by 'primary-owner'", "\n".join(logs.output))
        self.assertIsNone(self.db.get_kosync_document("hash-shared"))
        self.assertEqual(self.db.get_book("primary-owner").kosync_doc_id, "hash-shared")
        self.assertIsNone(self.db.get_book("requester").kosync_doc_id)

    def test_content_hash_not_recomputed_when_ebook_unchanged(self):
        """Regression for #342: the 60s prebuilder loop must not re-hash
        unchanged ebook files. The mtime/size cache should serve the second
        build_manifest() call without calling get_kosync_id again."""
        self._write_book_file("kavita_187.epub")
        self.db.save_book(
            Book(
                abs_id="abs-1",
                abs_title="Cached Book",
                original_ebook_filename="kavita_187.epub",
                kosync_doc_id="hash-1",
                status="active",
            )
        )

        self.service.build_manifest()
        self.service.build_manifest()

        self.assertEqual(
            self.service.ebook_parser.get_kosync_content_id.call_count,
            1,
            "Second manifest build should be served from mtime cache (issue #342)",
        )

    def test_content_hash_recomputed_when_ebook_changes(self):
        """A changed ebook file (different size) must be re-hashed on the next
        manifest build."""
        path = self._write_book_file("changing.epub", content=b"epub-v1")
        self.db.save_book(
            Book(
                abs_id="abs-1",
                abs_title="Changing Book",
                original_ebook_filename="changing.epub",
                kosync_doc_id="hash-1",
                status="active",
            )
        )

        self.service.build_manifest()

        # Rewrite with clearly different content AND different size to guarantee
        # a cache miss regardless of mtime granularity.
        path.write_bytes(b"epub-v2-much-longer-body")
        os.utime(path, None)  # bump mtime

        self.service.build_manifest()

        self.assertEqual(
            self.service.ebook_parser.get_kosync_content_id.call_count,
            2,
            "Changed file (different size) must be re-hashed",
        )

    def _use_filename_hashing(self):
        parser = self.service.ebook_parser
        parser.hash_method = "filename"
        parser.get_kosync_id.side_effect = lambda filepath: f"name-{Path(filepath).name}"
        parser.get_kosync_content_id.side_effect = lambda filepath: f"content-{Path(filepath).stem}"

    def test_filename_mode_manifest_carries_the_content_hash(self):
        """BridgeSync checks each download against its content hash, so a filename
        hash in the manifest fails every download."""
        self._use_filename_hashing()
        self._write_book_file("kavita_187.epub")
        self.db.save_book(
            Book(
                abs_id="abs-1",
                abs_title="Dragon's Justice",
                original_ebook_filename="kavita_187.epub",
                status="active",
            )
        )

        manifest = self.service.build_manifest()
        resolved = self.service.resolve_download("abs-1")

        self.assertEqual(manifest["books"][0]["content_hash"], "content-kavita_187")
        self.assertEqual(resolved["content_hash"], "content-kavita_187")

    def test_filename_mode_links_the_filename_hash_for_progress(self):
        """Devices on filename hashing report the filename's hash over KoSync, so
        that is the hash linked to the book, not the content hash."""
        self._use_filename_hashing()
        self._write_book_file("kavita_187.epub")
        self.db.save_book(
            Book(
                abs_id="abs-1",
                abs_title="Dragon's Justice",
                original_ebook_filename="kavita_187.epub",
                status="active",
            )
        )

        self.service.build_manifest()

        self.assertEqual(
            self.db.get_kosync_document("name-Dragon's Justice.epub").linked_abs_id, "abs-1"
        )

    def test_filename_mode_links_the_content_hash_for_reader_statistics(self):
        """KOReader's statistics, reading statuses and highlights name a book by its
        content hash in either hash method, so the served file's content hash is
        linked too."""
        self._use_filename_hashing()
        self._write_book_file("kavita_187.epub")
        self.db.save_book(
            Book(
                abs_id="abs-1",
                abs_title="Dragon's Justice",
                original_ebook_filename="kavita_187.epub",
                status="active",
            )
        )

        self.service.build_manifest()

        self.assertEqual(self.db.get_kosync_document("content-kavita_187").linked_abs_id, "abs-1")

    def test_filename_mode_shared_content_hash_keeps_its_owner_across_reconcile_and_manifest(self):
        """Two books served from one file share its content hash. Reconcile gives it
        to the first book; building the manifest must not move it to the second."""
        self._use_filename_hashing()
        self._write_book_file("shared.epub")
        for abs_id, title in (("abs-a", "Book A"), ("abs-b", "Book B")):
            self.db.save_book(Book(abs_id=abs_id, abs_title=title,
                                   original_ebook_filename="shared.epub", status="active"))

        owners = []
        for _ in range(2):
            self.service.reconcile_hashes()
            owners.append(self.db.get_kosync_document("content-shared").linked_abs_id)
            self.service.build_manifest()
            owners.append(self.db.get_kosync_document("content-shared").linked_abs_id)

        self.assertEqual(len(set(owners)), 1, owners)

    def test_filename_mode_reconcile_binds_the_filename_hash(self):
        self._use_filename_hashing()
        self._write_book_file("kavita_187.epub")
        self.db.save_book(
            Book(
                abs_id="abs-1",
                abs_title="Dragon's Justice",
                original_ebook_filename="kavita_187.epub",
                status="active",
            )
        )

        summary = self.service.reconcile_hashes()

        self.assertEqual(summary["linked"], 2)
        self.assertEqual(
            self.db.get_kosync_document("name-Dragon's Justice.epub").linked_abs_id, "abs-1"
        )
        self.assertEqual(self.db.get_kosync_document("content-kavita_187").linked_abs_id, "abs-1")

    def test_filename_mode_reconcile_uses_global_filename_map_across_users(self):
        """Reader B adding another "Home" must not take the hash of reader A's Home.epub."""
        self._use_filename_hashing()
        self._write_book_file("HomeA.epub", content=b"epubA")
        self._write_book_file("HomeB.epub", content=b"epubB")

        user_a = self.db.create_user("userA", password="p")
        user_b = self.db.create_user("userB", password="p")

        self.db.save_book(Book(abs_id="abs-a", abs_title="Home", original_ebook_filename="HomeA.epub", status="active"))
        self.db.save_book(Book(abs_id="abs-b", abs_title="Home", original_ebook_filename="HomeB.epub", status="active"))

        self.db.link_user_book(user_a.id, "abs-a")
        self.db.link_user_book(user_b.id, "abs-b")

        # Reader A's hash already exists for the global manifest name
        self.db.ensure_linked_kosync_document("name-Home.epub", "abs-a")

        original_user_id = self.service.user_id
        try:
            self.service.user_id = user_b.id
            self.service.reconcile_hashes()
        finally:
            self.service.user_id = original_user_id

        # A's hash must still be linked to A's book
        self.assertEqual(self.db.get_kosync_document("name-Home.epub").linked_abs_id, "abs-a")
        # B's hash must be the suffixed global name, not the plain one
        self.assertEqual(
            self.db.get_kosync_document("name-Home__abs-b.epub").linked_abs_id, "abs-b"
        )
        # Ensure we didn't bind A's plain hash to B
        doc = self.db.get_kosync_document("name-Home.epub")
        self.assertIsNotNone(doc)
        self.assertNotEqual(doc.linked_abs_id, "abs-b")

    def test_content_mode_shared_file_hash_stays_with_first_owner_and_second_manifest_skipped(self):
        """Two books share one EPUB in content mode. The first owner keeps the hash;
        repeated manifests/downloads/reconcile must not steal it, and the second book
        must not appear in the manifest/download once the conflict exists."""
        self._write_book_file("shared.epub")
        self.db.save_book(Book(abs_id="abs-a", abs_title="Book A",
                               original_ebook_filename="shared.epub", status="active"))
        self.db.save_book(Book(abs_id="abs-b", abs_title="Book B",
                               original_ebook_filename="shared.epub", status="active"))

        manifest = self.service.build_manifest()
        winner = self.db.get_kosync_document("hash-shared").linked_abs_id
        self.assertEqual(len(manifest["books"]), 1)
        self.assertEqual(manifest["books"][0]["abs_id"], winner)

        owners = []
        for _ in range(3):
            self.service.reconcile_hashes()
            owners.append(self.db.get_kosync_document("hash-shared").linked_abs_id)
            self.service.build_manifest()
            owners.append(self.db.get_kosync_document("hash-shared").linked_abs_id)
        self.assertEqual(len(set(owners)), 1, owners)

        resolved_b = self.service.resolve_download("abs-b")
        self.assertIsNone(resolved_b, "Second book must be unavailable due to hash conflict")

    def test_atomic_concurrent_adoption_refusal(self):
        """Interleaving regression: a foreign ensure_linked inside adopt must not allow A to serve."""
        self._write_book_file("shared.epub")
        self.db.save_book(Book(abs_id="abs-a", abs_title="Book A",
                               original_ebook_filename="shared.epub", status="active"))
        self.db.save_book(Book(abs_id="abs-b", abs_title="Book B",
                               original_ebook_filename="shared.epub", status="active"))

        original_adopt = self.service.database_service.adopt_kosync_document_if_unowned
        def adopt_with_interleaving(doc_hash, abs_id, expected_storyteller_uuid=None, owner_user_id=None):
            # Simulate another book linking the hash after pre-read but before atomic write
            if abs_id == "abs-a":
                self.db.ensure_linked_kosync_document(doc_hash, "abs-b")
            return original_adopt(doc_hash, abs_id, expected_storyteller_uuid=expected_storyteller_uuid, owner_user_id=owner_user_id)

        with patch.object(self.service.database_service, "adopt_kosync_document_if_unowned", side_effect=adopt_with_interleaving):
            resolved = self.service._resolve_download_artifact(
                self.db.get_book("abs-a"), link_hashes=True, allow_revalidation=False
            )
        # Artifact must be unavailable because adopt verification sees owner B
        self.assertIsNone(resolved)
        self.assertEqual(self.db.get_kosync_document("hash-shared").linked_abs_id, "abs-b")

    def test_scoped_user_cannot_adopt_unlinked_document_owned_by_other_user(self):
        """A scoped service must not adopt a document that belongs to another user."""
        self._write_book_file("shared.epub")
        user_a = self.db.create_user("userC", password="p")
        user_b = self.db.create_user("userD", password="p")
        self.db.save_book(Book(abs_id="abs-a", abs_title="Book A",
                               original_ebook_filename="shared.epub", status="active", user_id=user_a.id))
        self.db.save_book(Book(abs_id="abs-b", abs_title="Book B",
                               original_ebook_filename="shared.epub", status="active", user_id=user_b.id))
        # Create an unlinked document owned by user A
        from src.db.models import KosyncDocument
        doc = KosyncDocument(document_hash="hash-shared", user_id=user_a.id)
        self.db.save_kosync_document(doc)
        self.service.user_id = user_b.id
        resolved = self.service._resolve_download_artifact(
            self.db.get_book("abs-b"), link_hashes=True, allow_revalidation=False
        )
        # Adopt should be refused because document is owned by user A
        self.assertIsNone(resolved)
        # Document remains unlinked to abs-b
        doc_after = self.db.get_kosync_document("hash-shared")
        self.assertEqual(doc_after.linked_abs_id, None)

    def test_primary_hash_reserved_by_another_book_without_document_row(self):
        """If another book has kosync_doc_id set to the hash but no KosyncDocument row exists,
        adopt must refuse and artifact must be unavailable."""
        self._write_book_file("shared.epub")
        self.db.save_book(Book(abs_id="abs-a", abs_title="Book A",
                               original_ebook_filename="shared.epub", status="active",
                               kosync_doc_id="hash-shared"))
        self.db.save_book(Book(abs_id="abs-b", abs_title="Book B",
                               original_ebook_filename="shared.epub", status="active"))
        # No KosyncDocument row for hash-shared
        resolved = self.service._resolve_download_artifact(
            self.db.get_book("abs-b"), link_hashes=True, allow_revalidation=False
        )
        self.assertIsNone(resolved)

    def test_filename_mode_shared_content_hash_does_not_block_unique_filename_hash(self):
        """In filename mode the content hash may be shared, but each book has a unique
        filename hash. A content-hash conflict must not prevent the unique filename-hash
        artifact from being served."""
        self._use_filename_hashing()
        self._write_book_file("shared.epub")
        self.db.save_book(Book(abs_id="abs-a", abs_title="Book A",
                               original_ebook_filename="shared.epub", status="active"))
        self.db.save_book(Book(abs_id="abs-b", abs_title="Book B",
                               original_ebook_filename="shared.epub", status="active"))

        manifest = self.service.build_manifest()
        # Both books should appear because their filename hashes are unique
        abs_ids = {item["abs_id"] for item in manifest["books"]}
        self.assertEqual(abs_ids, {"abs-a", "abs-b"})
        # Content hash is shared, so it should stay with the first owner
        content_owner = self.db.get_kosync_document("content-shared").linked_abs_id
        self.assertIn(content_owner, ("abs-a", "abs-b"))
        # Filename hashes must be linked correctly
        self.assertIsNotNone(self.db.get_kosync_document("name-Book A.epub"))
        self.assertIsNotNone(self.db.get_kosync_document("name-Book B.epub"))

    def test_missing_original_warns_once_then_repeats_at_debug(self):
        from src.utils.logging_utils import get_persistent_condition_logger
        get_persistent_condition_logger().reset()
        try:
            book = Book(abs_id="gone", abs_title="Gone Book", original_ebook_filename="gone.epub", status="active")
            self.db.save_book(book)
            with self.assertLogs('src.services.koreader_device_sync_service', level='DEBUG') as cm:
                for _ in range(3):
                    result = self.service._resolve_download_artifact(book)
                    self.assertIsNone(result)
            records = [r for r in cm.records if r.getMessage().startswith("KOReader device-sync could not resolve original ebook for 'Gone Book'")]
            self.assertEqual([r.levelname for r in records], ['WARNING', 'DEBUG', 'DEBUG'])
            self._write_book_file("gone.epub")
            with self.assertLogs('src.services.koreader_device_sync_service', level='DEBUG') as cm2:
                result = self.service._resolve_download_artifact(book)
            info_records = [r for r in cm2.records if r.levelname == 'INFO' and "original ebook for 'Gone Book' is available again" in r.getMessage()]
            self.assertEqual(len(info_records), 1)
        finally:
            get_persistent_condition_logger().reset()
