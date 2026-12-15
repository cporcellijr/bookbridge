from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock
import zipfile

import pytest

from src.db.models import Book
from src.sync_manager import SyncManager
from src.services.library_service import LibraryService


def test_ebook_only_background_skips_transcript_pipeline_and_activates(tmp_path):
    manager = SyncManager.__new__(SyncManager)
    manager.abs_client = MagicMock()
    manager.booklore_client = MagicMock()
    manager.hardcover_client = MagicMock()
    manager.transcriber = MagicMock()
    manager.ebook_parser = MagicMock()
    manager.database_service = MagicMock()
    manager.storyteller_client = MagicMock()
    manager.alignment_service = MagicMock()
    manager.library_service = None
    manager.migration_service = None
    manager.data_dir = tmp_path
    manager.books_dir = tmp_path
    manager.epub_cache_dir = tmp_path / "epub_cache"

    epub_path = tmp_path / "book.epub"
    epub_path.write_text("dummy", encoding="utf-8")

    manager._get_local_epub = MagicMock(return_value=epub_path)
    manager.ebook_parser.extract_text_and_map.return_value = ("hello world", [])
    manager.database_service.update_latest_job = MagicMock()

    job = SimpleNamespace(retry_count=2, last_error="prev", progress=0.4)
    manager.database_service.get_latest_job.return_value = job

    book = Book(
        abs_id="ebook-abc123",
        abs_title="Ebook Only",
        ebook_filename="book.epub",
        kosync_doc_id="hash-1",
        sync_mode="ebook_only",
        status="processing",
    )

    manager._run_background_job(book, 1, 1)

    manager.abs_client.get_item_details.assert_not_called()
    manager.transcriber.transcribe_from_smil.assert_not_called()
    manager.transcriber.process_audio.assert_not_called()
    manager.abs_client.get_audio_files.assert_not_called()
    manager.alignment_service.align_and_store.assert_not_called()

    assert book.status == "active"
    manager.database_service.update_book_if_exists.assert_called()
    manager.database_service.save_job.assert_called()
    assert job.progress == 1.0
    assert job.last_error is None
    assert job.retry_count == 0


def _abs_ebook_worker(tmp_path, files, file_id=None):
    manager = SyncManager.__new__(SyncManager)
    manager.abs_client = MagicMock()
    manager.abs_client.get_ebook_files.return_value = files
    manager.abs_client.download_file.side_effect = _download_test_epub
    manager.booklore_client = MagicMock()
    manager.hardcover_client = MagicMock()
    manager.transcriber = MagicMock()
    manager.ebook_parser = MagicMock()
    manager.ebook_parser.resolve_book_path.return_value = None
    manager.ebook_parser.extract_text_and_map.return_value = ("hello world", [])
    manager.database_service = MagicMock()
    manager.database_service.get_latest_job.return_value = SimpleNamespace(
        retry_count=2, last_error="prev", progress=0.4
    )
    manager.storyteller_client = MagicMock()
    manager.alignment_service = MagicMock()
    manager.migration_service = None
    manager.data_dir = manager.books_dir = tmp_path
    manager.epub_cache_dir = tmp_path / "epub_cache"
    manager.library_service = LibraryService(
        manager.database_service, None, None, manager.abs_client, manager.epub_cache_dir
    )
    book = Book(
        abs_id="bcdc81ac-6c6c-48d6-b731-278619bf14b4", abs_title="War and Peace",
        ebook_filename="bcdc81ac-6c6c-48d6-b731-278619bf14b4_abs.epub",
        ebook_source="ABS", ebook_source_id="bcdc81ac-6c6c-48d6-b731-278619bf14b4",
        ebook_source_file_id=file_id, kosync_doc_id="hash-1", sync_mode="ebook_only", status="processing",
    )
    return manager, book


def _download_test_epub(url, target):
    with zipfile.ZipFile(target, "w") as archive:
        archive.writestr("mimetype", "application/epub+zip")
        archive.writestr("META-INF/container.xml", '<container><rootfile full-path="book.opf"/></container>')
        archive.writestr("book.opf", "x" * 2048)
    return True


def test_abs_ebook_only_retry_downloads_selected_epub_without_audio_lookup(tmp_path):
    manager, book = _abs_ebook_worker(tmp_path, [
        {"ext": "pdf", "ino": "1", "stream_url": "pdf"},
        {"ext": "epub", "ino": "2", "stream_url": "epub"},
    ])
    manager._run_background_job(book, raise_failures=True)
    assert book.status == "active"
    assert (manager.epub_cache_dir / book.ebook_filename).is_file()
    manager.abs_client.get_ebook_files.assert_called_once_with(book.ebook_source_id)
    assert manager.abs_client.download_file.call_args.args[0] == "epub"
    manager.abs_client.get_item_details.assert_not_called()
    manager.transcriber.process_audio.assert_not_called()
    manager.transcriber.transcribe_from_smil.assert_not_called()


@pytest.mark.parametrize("file_id,expected", [("2", "second"), (None, None), ("missing", None)])
def test_abs_ebook_mapping_with_multiple_epubs_requires_the_selected_inode(tmp_path, file_id, expected):
    manager, book = _abs_ebook_worker(tmp_path, [
        {"ext": "epub", "ino": "1", "stream_url": "first"},
        {"ext": "epub", "ino": "2", "stream_url": "second"},
    ], file_id)
    result = manager.library_service.acquire_ebook(None, book)
    if expected:
        assert Path(result).is_file()
        assert manager.abs_client.download_file.call_args.args[0] == expected
    else:
        assert result is None
        manager.abs_client.download_file.assert_not_called()
        if file_id is not None:
            manager._get_local_epub = MagicMock(return_value=tmp_path / "wrong.epub")
            assert manager._resolve_alignment_epub(book, None) is None
            manager._get_local_epub.assert_not_called()


def test_invalid_abs_epub_is_not_published_to_cache(tmp_path):
    manager, book = _abs_ebook_worker(tmp_path, [{"ext": "epub", "ino": "1", "stream_url": "bad"}])
    def download_invalid(url, target):
        Path(target).write_bytes(b"invalid" * 300)
        return True
    manager.abs_client.download_file.side_effect = download_invalid
    assert manager.library_service.acquire_ebook(None, book) is None
    assert not (manager.epub_cache_dir / book.ebook_filename).exists()


def test_pinned_abs_epub_replaces_an_unverified_same_name_cache(tmp_path):
    manager, book = _abs_ebook_worker(tmp_path, [
        {"ext": "epub", "ino": "1", "stream_url": "first"},
        {"ext": "epub", "ino": "2", "stream_url": "second"},
    ], "2")
    cached = manager.epub_cache_dir / book.ebook_filename
    _download_test_epub("first", cached)
    with zipfile.ZipFile(cached, "a") as archive:
        archive.comment = b"old edition"
    old_bytes = cached.read_bytes()
    assert Path(manager.library_service.acquire_ebook(None, book)) == cached
    manager.abs_client.download_file.assert_called_once()
    assert manager.abs_client.download_file.call_args.args[0] == "second"
    assert cached.read_bytes() != old_bytes

