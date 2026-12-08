"""Phase 3: only compatible, owned and freshly confirmed BookOrbit copies link."""

import hashlib
import os
import time
import zipfile
from unittest.mock import MagicMock

import pytest
from flask import Flask

from src.api import kosync_server as server
from src.api.bookorbit_client import BookOrbitClient
from src.db.database_service import DatabaseService
from src.db.models import Book, KosyncDocument, State
from src.services.koreader_device_sync_service import KOReaderDeviceSyncService
from src.utils.ebook_utils import EbookParser
from src.utils.user_context import set_current_user_id, reset_current_user_id


def make_epub(path, compression, *, changed=False):
    chapter = "<html><body><p>" + ("Different text" if changed else "Hello world") * 100 + "</p></body></html>"
    entries = [
        ("mimetype", "application/epub+zip"),
        ("META-INF/container.xml", '<container><rootfiles><rootfile full-path="book.opf"/></rootfiles></container>'),
        ("book.opf", '<package><manifest><item id="c" href="c.xhtml" media-type="application/xhtml+xml"/></manifest><spine><itemref idref="c"/></spine></package>'),
        ("c.xhtml", chapter),
    ]
    with zipfile.ZipFile(path, "w", compression=compression) as archive:
        for name, data in entries:
            # fixed entry time: a rewrite seconds later must produce the same bytes (and content hash)
            archive.writestr(zipfile.ZipInfo(name, date_time=(2026, 1, 1, 0, 0, 0)), data, compress_type=compression)


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setenv("KOSYNC_HASH_METHOD", "content")
    monkeypatch.setenv("EXTRA_EBOOK_DIRS", "")
    db = DatabaseService(str(tmp_path / "test.db"))
    reader = db.create_user("reader", "pw", role="user")
    other = db.create_user("other", "pw", role="user")
    parser = EbookParser(tmp_path, epub_cache_dir=tmp_path / "cache")
    make_epub(tmp_path / "Old.epub", zipfile.ZIP_STORED)
    make_epub(tmp_path / "Current.epub", zipfile.ZIP_DEFLATED)
    old = parser.get_kosync_content_id(tmp_path / "Old.epub")
    new = parser.get_kosync_content_id(tmp_path / "Current.epub")
    assert old != new
    book = Book(abs_id="bookorbit:6532", abs_title="Book", ebook_filename="Old.epub",
                original_ebook_filename="Current.epub", ebook_source="BookOrbit",
                ebook_source_id="6532", ebook_source_file_id="16874", kosync_doc_id=old,
                status="active", sync_mode="ebook_only")
    db.save_book(book)
    db.link_user_book(reader.id, book.abs_id)
    db.link_user_book(other.id, book.abs_id)
    db.set_user_bookorbit_link(reader.id, book.abs_id, ebook_id="6532")
    db.save_kosync_document(KosyncDocument(old, filename="Old.epub", linked_abs_id=book.abs_id, user_id=reader.id))
    db.save_state(State(book.abs_id, "KoSync", percentage=.4, xpath="/body/p[1]", last_updated=1, user_id=reader.id))
    db.save_state(State(book.abs_id, "KoSync", percentage=.7, xpath="/body/p[2]", last_updated=2, user_id=other.id))
    orbit = BookOrbitClient()
    orbit.get_book_detail = MagicMock(return_value={"id": 6532, "files": [
        {"id": 16874, "format": "epub", "filename": "Current.epub", "fileHash": new},
    ]})
    container = MagicMock()
    container.ebook_parser.return_value = parser
    monkeypatch.setattr(server, "_container", container)
    monkeypatch.setattr(server, "_database_service", db)
    monkeypatch.setattr(server, "_manager", None)
    monkeypatch.setattr(server, "_discovery_client", lambda _: orbit)
    token = set_current_user_id(reader.id)
    try:
        yield db, reader, other, book, old, new, orbit, parser
    finally:
        reset_current_user_id(token)
        db.db_manager.engine.dispose()


def snapshot(db, book, old):
    doc = db.get_kosync_document(old)
    return (
        tuple((s.user_id, s.percentage, s.xpath, s.last_updated) for s in
              sorted(db.get_all_states(abs_ids=[book.abs_id]), key=lambda s: s.user_id)),
        tuple(getattr(doc, col.name) for col in doc.__table__.columns),
    )


def discover(reader, new, file_id="16874"):
    server._run_put_auto_discovery_inner(new, reader.id, epub_filename="Current.epub",
        ebook_identity=("BookOrbit", "6532", file_id, "Current.epub"))


def test_compatible_sibling_on_same_file_is_linked(setup):
    db, reader, other, book, old, new, orbit, parser = setup
    before = snapshot(db, book, old)
    discover(reader, new)
    assert db.get_kosync_document(new).linked_abs_id == book.abs_id
    assert db.get_book(book.abs_id).kosync_doc_id == old
    assert snapshot(db, book, old) == before
    orbit.get_book_detail.assert_called_with("6532", force=True, strict=True)
    app = Flask(__name__)
    with app.test_request_context():
        from flask import g
        g.kosync_user_id = reader.id
        response, status = server._book_states_response(new, db.get_book(book.abs_id))
        assert status == 200 and response.get_json()["progress"] == "/body/p[1]"


def test_incompatible_sibling_is_not_linked_and_progress_kept(setup, tmp_path):
    db, reader, other, book, old, new, orbit, parser = setup
    make_epub(tmp_path / "Current.epub", zipfile.ZIP_DEFLATED, changed=True)
    new = parser.get_kosync_content_id(tmp_path / "Current.epub")
    orbit.get_book_detail.return_value["files"][0]["fileHash"] = new
    before = snapshot(db, book, old)
    discover(reader, new)
    assert db.get_kosync_document(new) is None
    assert snapshot(db, book, old) == before


def test_sibling_on_other_file_of_same_book_is_not_linked(setup):
    db, reader, other, book, old, new, orbit, parser = setup
    orbit.get_book_detail.return_value["files"][0]["id"] = 999
    discover(reader, new, "999")
    assert db.get_kosync_document(new) is None


def test_sibling_link_never_steals_another_readers_hash(setup):
    db, reader, other, book, old, new, orbit, parser = setup
    db.save_kosync_document(KosyncDocument(new, user_id=other.id))
    discover(reader, new)
    assert db.get_kosync_document(new).linked_abs_id is None
    assert db.get_kosync_document(new).user_id == other.id


def test_sibling_without_source_bytes_is_not_linked(setup, tmp_path):
    db, reader, other, book, old, new, orbit, parser = setup
    (tmp_path / "Old.epub").unlink()
    discover(reader, new)
    assert db.get_kosync_document(new) is None


def test_already_linked_hash_preserves_foreign_book(setup):
    db, reader, other, book, old, new, orbit, parser = setup
    db.save_book(Book(abs_id="foreign", abs_title="Other book", status="active"))
    db.link_user_book(other.id, "foreign")
    db.save_kosync_document(KosyncDocument(new, linked_abs_id="foreign", user_id=other.id))
    discover(reader, new)
    assert db.get_kosync_document(new).linked_abs_id == "foreign"
    assert db.get_book(book.abs_id).kosync_doc_id == old


def test_stale_current_hash_is_not_adopted(setup):
    db, reader, other, book, old, new, orbit, parser = setup
    orbit.get_book_detail.return_value["files"][0]["fileHash"] = "a" * 32
    discover(reader, new)
    assert db.get_kosync_document(new) is None


def test_older_sibling_without_bytes_does_not_block_current_copy(setup):
    db, reader, other, book, old, new, orbit, parser = setup
    db.save_kosync_document(KosyncDocument("b" * 32, linked_abs_id=book.abs_id, user_id=reader.id))
    discover(reader, new)
    assert db.get_kosync_document(new).linked_abs_id == book.abs_id
    assert db.get_kosync_document("b" * 32).linked_abs_id == book.abs_id


def rewrite_canonical_in_place(db, book, tmp_path, *, changed=False):
    """BookOrbit rewrote the shared-library file the bridge reads; old bytes are gone."""
    (tmp_path / "Old.epub").unlink()
    make_epub(tmp_path / "Current.epub", zipfile.ZIP_DEFLATED, changed=changed)
    book.ebook_filename = "Current.epub"
    db.save_book(book)


def test_current_copy_links_after_bookorbit_rewrote_the_canonical_file_in_place(setup, tmp_path):
    db, reader, other, book, old, new, orbit, parser = setup
    rewrite_canonical_in_place(db, book, tmp_path)
    before = snapshot(db, book, old)
    discover(reader, new)
    assert db.get_kosync_document(new).linked_abs_id == book.abs_id
    assert db.get_book(book.abs_id).kosync_doc_id == old
    assert snapshot(db, book, old) == before


@pytest.mark.parametrize("changed", [False, True])
def test_managed_download_survives_in_place_bookorbit_rewrite(setup, tmp_path, changed):
    db, reader, _, book, old, new, orbit, parser = setup
    rewrite_canonical_in_place(db, book, tmp_path, changed=changed)
    current = parser.get_kosync_content_id(tmp_path / "Current.epub")
    orbit.get_book_detail.return_value["files"][0]["fileHash"] = current
    service = KOReaderDeviceSyncService(db, parser, None, None, None,
                                       epub_cache_dir=tmp_path / "cache",
                                       bookorbit_client=orbit, user_id=reader.id)
    before = snapshot(db, book, old)

    assert service.build_manifest()["books"] == []
    assert service.reconcile_hashes()["linked"] == 1
    assert service.build_manifest()["books"][0]["content_hash"] == current
    assert service.resolve_download(book.abs_id)["content_hash"] == current
    assert db.get_kosync_document(current).linked_abs_id == book.abs_id
    assert snapshot(db, book, old) == before


def test_stats_hash_pair_cannot_bypass_bookorbit_proof(setup, tmp_path, monkeypatch):
    db, reader, _, book, old, _, orbit, parser = setup
    make_epub(tmp_path / "Current.epub", zipfile.ZIP_DEFLATED, changed=True)
    changed = parser.get_kosync_content_id(tmp_path / "Current.epub")
    orbit.get_book_detail.return_value["files"][0]["fileHash"] = changed
    discover(reader, changed)
    assert db.get_kosync_document(changed) is None
    filename_hash = hashlib.md5(b"Current.epub").hexdigest()
    db.ensure_linked_kosync_document(filename_hash, book.abs_id)
    app = Flask(__name__)
    app.register_blueprint(server.kosync_sync_bp)
    monkeypatch.setattr(server, "authenticate_kosync", lambda *_: (True, reader.id))
    before = snapshot(db, book, old)

    response = app.test_client().post(
        "/device-sync/hashes", headers={"x-auth-user": "reader", "x-auth-key": "fixture"},
        json={"pairs": [{"content_hash": changed, "filename_hash": filename_hash}]},
    )

    assert response.status_code == 200
    assert response.json["linked"] == 0
    assert response.json["unresolved"] == 1
    assert db.get_kosync_document(changed) is None
    assert snapshot(db, book, old) == before


def test_managed_reconcile_proves_replacement_without_device_upload(setup, tmp_path):
    db, reader, _, book, old, new, orbit, parser = setup
    service = KOReaderDeviceSyncService(db, parser, None, None, None,
                                       epub_cache_dir=tmp_path / "cache",
                                       bookorbit_client=orbit, user_id=reader.id)
    before = snapshot(db, book, old)

    assert service.build_manifest()["books"][0]["content_hash"] == old
    assert service.resolve_download(book.abs_id)["content_hash"] == old
    orbit.get_book_detail.assert_not_called()
    assert db.get_kosync_document(new) is None
    assert service.reconcile_hashes()["linked"] == 1
    assert service.build_manifest()["books"][0]["content_hash"] == new
    assert service.resolve_download(book.abs_id)["content_hash"] == new
    assert db.get_kosync_document(new).linked_abs_id == book.abs_id
    assert db.get_book(book.abs_id).kosync_doc_id == old
    assert snapshot(db, book, old) == before


def test_bookorbit_hosted_refresh_of_an_unchanged_copy_leaves_it_untouched(setup, tmp_path, monkeypatch):
    db, reader, _, book, old, new, orbit, parser = setup
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir(exist_ok=True)
    cached = cache_dir / "Current.epub"
    cached.write_bytes((tmp_path / "Old.epub").read_bytes())
    (tmp_path / "Current.epub").unlink()  # served from the cache, not the library
    os.utime(cached, (time.time() - 7 * 3600,) * 2)
    before = cached.stat().st_mtime_ns
    monkeypatch.setattr(orbit, "is_configured", lambda: True)
    monkeypatch.setattr(orbit, "download_ebook_to_path", MagicMock(
        side_effect=lambda *a, output_path, **k: bool(output_path.write_bytes(cached.read_bytes()))))
    service = KOReaderDeviceSyncService(db, parser, None, None, None, epub_cache_dir=cache_dir,
                                       bookorbit_client=orbit, user_id=reader.id)

    assert service.resolve_download(book.abs_id)["content_hash"] == old
    service.reconcile_hashes()
    service.reconcile_hashes()

    orbit.download_ebook_to_path.assert_called_once()
    assert cached.stat().st_mtime_ns == before


def test_bookorbit_hosted_refresh_skips_the_download_when_bookorbit_reports_the_same_hash(
        setup, tmp_path, monkeypatch):
    db, reader, _, book, old, new, orbit, parser = setup
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir(exist_ok=True)
    cached = cache_dir / "Current.epub"
    cached.write_bytes((tmp_path / "Old.epub").read_bytes())
    (tmp_path / "Current.epub").unlink()
    os.utime(cached, (time.time() - 7 * 3600,) * 2)
    before = cached.stat().st_mtime_ns
    orbit.get_book_detail.return_value["files"][0]["fileHash"] = old.upper()
    monkeypatch.setattr(orbit, "is_configured", lambda: True)
    monkeypatch.setattr(orbit, "download_ebook_to_path", MagicMock(side_effect=AssertionError("downloaded")))
    service = KOReaderDeviceSyncService(db, parser, None, None, None, epub_cache_dir=cache_dir,
                                       bookorbit_client=orbit, user_id=reader.id)

    assert service.resolve_download(book.abs_id)["content_hash"] == old
    assert service.reconcile_hashes()["errors"] == 0
    assert service.reconcile_hashes()["errors"] == 0

    orbit.download_ebook_to_path.assert_not_called()
    orbit.get_book_detail.assert_called_once()  # the second pass is inside the TTL
    assert cached.stat().st_mtime_ns == before
    assert not service._hosted_cache_expired(cached)


def test_unpinned_book_with_several_files_compares_the_primary_and_skips_the_download(
        setup, tmp_path, monkeypatch):
    # Live: books moved from CWA to BookOrbit have no pinned file; with an epub and a
    # kepub in BookOrbit the check could not pick one and re-downloaded every 6 hours.
    db, reader, _, book, old, new, orbit, parser = setup
    db.update_book_fields(book.abs_id, ebook_source_file_id=None)
    book = db.get_book(book.abs_id)
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir(exist_ok=True)
    cached = cache_dir / "Current.epub"
    cached.write_bytes((tmp_path / "Old.epub").read_bytes())
    (tmp_path / "Current.epub").unlink()
    os.utime(cached, (time.time() - 7 * 3600,) * 2)
    orbit.get_book_detail.return_value["files"] = [
        {"id": 16875, "format": "kepub", "filename": "Current.kepub", "fileHash": "b" * 32},
        {"id": 16874, "format": "epub", "filename": "Current.epub", "fileHash": old, "role": "primary"},
    ]
    monkeypatch.setattr(orbit, "is_configured", lambda: True)
    monkeypatch.setattr(orbit, "download_book", MagicMock(side_effect=AssertionError("downloaded")))
    monkeypatch.setattr(orbit, "download_ebook_to_path", MagicMock(side_effect=AssertionError("downloaded")))
    service = KOReaderDeviceSyncService(db, parser, None, None, None, epub_cache_dir=cache_dir,
                                       bookorbit_client=orbit, user_id=reader.id)

    assert service.reconcile_hashes()["errors"] == 0

    orbit.download_book.assert_not_called()
    assert not service._hosted_cache_expired(cached)


def test_content_hash_cache_sees_a_swapped_copy_with_the_same_size_and_mtime(setup, tmp_path):
    # Suite flake 2026-12-07: a refresh swapped new bytes in within one Windows mtime
    # tick and at the same size, and the (mtime, size) key served the old hash.
    db, reader, _, book, old, new, orbit, parser = setup
    service = KOReaderDeviceSyncService(db, parser, None, None, None, epub_cache_dir=tmp_path,
                                       user_id=reader.id)
    cached = tmp_path / "Swap.epub"
    cached.write_bytes(b"a" * 4096)
    first = service._content_hash_for_path(cached)
    stamp = cached.stat().st_mtime_ns
    staged = tmp_path / "Swap.epub.part"
    staged.write_bytes(b"b" * 4096)
    os.utime(staged, ns=(stamp, stamp))
    os.replace(staged, cached)

    assert service._content_hash_for_path(cached) == parser.get_kosync_content_id(cached) != first


@pytest.mark.parametrize("changed", [False, True])
def test_bookorbit_hosted_refresh_checks_staged_bytes_before_swap(setup, tmp_path, monkeypatch, changed):
    db, reader, _, book, old, new, orbit, parser = setup
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir(exist_ok=True)
    cached = cache_dir / "Current.epub"
    cached.write_bytes((tmp_path / "Old.epub").read_bytes())
    remote = tmp_path / "Current.epub"
    make_epub(remote, zipfile.ZIP_DEFLATED, changed=changed)
    remote_hash = parser.get_kosync_content_id(remote)
    orbit.get_book_detail.return_value["files"][0]["fileHash"] = remote_hash
    remote_bytes = remote.read_bytes()
    remote.unlink()
    monkeypatch.setattr(orbit, "is_configured", lambda: True)

    def download(*args, output_path, **kwargs):
        return bool(output_path.write_bytes(remote_bytes))

    monkeypatch.setattr(orbit, "download_ebook_to_path", MagicMock(side_effect=download))
    service = KOReaderDeviceSyncService(db, parser, None, None, None, epub_cache_dir=cache_dir,
                                       bookorbit_client=orbit, user_id=reader.id)
    monkeypatch.setattr(service, "_hosted_cache_expired", lambda _: True)
    before = snapshot(db, book, old)

    assert service.resolve_download(book.abs_id)["content_hash"] == old
    assert service.reconcile_hashes()["linked"] == (0 if changed else 1)
    orbit.download_ebook_to_path.assert_called_once()
    # No staging leftovers; the .checked folder holds TTL markers only.
    assert [p for p in cache_dir.iterdir() if p.name != ".checked"] == [cached]
    assert service.resolve_download(book.abs_id)["content_hash"] == (old if changed else new)
    assert (db.get_kosync_document(remote_hash) is None) == changed
    assert snapshot(db, book, old) == before
