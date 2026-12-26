"""Tests for BookMappingService.

Validates that shelf-watch auto-matches and ebook-only fallbacks produce Book
rows with the expected shape: correct bridge_key for ABS vs BookLore audio
sources, sync_mode plumbed correctly, and Hardcover/StoryGraph automatch
attempted when those clients are configured.
"""

import os
import sys
from unittest.mock import MagicMock

import pytest

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from src.services.book_mapping_service import BookMappingService
from src.db.models import Book


def _build_service(*, kosync_id="abcdef0123456789", db_existing=None):
    db = MagicMock()
    db.get_book.return_value = db_existing
    db.get_book_by_audio_source.return_value = None
    db.get_book_by_kosync_id.return_value = None
    db.save_book.side_effect = lambda b: b

    booklore_client = MagicMock()
    booklore_client.is_configured.return_value = True
    booklore_client.download_book.return_value = b"epub-bytes"

    ebook_parser = MagicMock()
    ebook_parser.get_kosync_id_from_bytes.return_value = kosync_id

    abs_client = MagicMock()
    abs_client.add_to_collection.return_value = True

    hardcover = MagicMock()
    hardcover.is_configured.return_value = False
    storygraph = MagicMock()
    storygraph.is_configured.return_value = False

    svc = BookMappingService(
        database_service=db,
        booklore_client=booklore_client,
        ebook_parser=ebook_parser,
        abs_client=abs_client,
        sync_clients={'Hardcover': hardcover, 'StoryGraph': storygraph},
    )
    return svc, db, booklore_client, ebook_parser, abs_client


def test_audio_mapping_abs_source_creates_book_with_abs_bridge_key():
    svc, db, _bl, _ep, abs_client = _build_service()

    saved = svc.create_audio_mapping_from_match(
        audio_source='ABS',
        audio_source_id='abs-item-1',
        audio_title='Test Audiobook',
        ebook_filename='test.epub',
        audio_duration=3600.0,
        ebook_source='BookLore',
        ebook_source_id='123',
        booklore_ebook_id='123',
    )
    assert saved is not None
    assert isinstance(saved, Book)
    assert saved.abs_id == 'abs-item-1'
    assert saved.audio_source == 'ABS'
    assert saved.sync_mode == 'audiobook'
    assert saved.kosync_doc_id == 'abcdef0123456789'
    abs_client.add_to_collection.assert_called_once()


def test_audio_mapping_uses_generic_ebook_source_id_for_kosync_hash():
    svc, db, booklore_client, _ep, _abs = _build_service()

    saved = svc.create_audio_mapping_from_match(
        audio_source='ABS',
        audio_source_id='abs-item-1',
        audio_title='Test Audiobook',
        ebook_filename='test.epub',
        ebook_source='Grimmory',
        ebook_source_id='123',
    )

    assert saved is not None
    assert saved.kosync_doc_id == 'abcdef0123456789'
    booklore_client.download_book.assert_called_once_with('123')
    db.save_book.assert_called_once()


def test_audio_mapping_booklore_source_uses_bridge_key_prefix():
    svc, db, _bl, _ep, abs_client = _build_service()

    saved = svc.create_audio_mapping_from_match(
        audio_source='BookLore',
        audio_source_id='999',
        audio_title='Grimmory Audiobook',
        ebook_filename='test.epub',
        booklore_ebook_id='999',
    )
    assert saved.abs_id == 'booklore:999'
    assert saved.audio_source == 'BookLore'
    # BookLore audio mappings do NOT call abs_client.add_to_collection
    abs_client.add_to_collection.assert_not_called()


def test_audio_mapping_missing_kosync_id_returns_none():
    svc, db, _bl, ep, _abs = _build_service()
    ep.get_kosync_id_from_bytes.return_value = None

    saved = svc.create_audio_mapping_from_match(
        audio_source='ABS',
        audio_source_id='abs-1',
        audio_title='X',
        ebook_filename='test.epub',
        booklore_ebook_id='123',
    )
    assert saved is None
    db.save_book.assert_not_called()


def test_audio_mapping_preserves_existing_kosync_id():
    """If a book already exists with a kosync_doc_id, that ID wins over the
    newly-computed one (matches process_queue behavior at lines 4105-4108)."""
    existing = MagicMock()
    existing.kosync_doc_id = 'existing-hash-xyz'
    existing.original_ebook_filename = None
    existing.audio_cover_url = None
    existing.audio_title = None
    existing.audio_duration = None
    existing.audio_provider_file_id = None
    existing.ebook_source = None
    existing.ebook_source_id = None
    existing.duration = None
    existing.abs_title = None
    svc, _db, _bl, _ep, _abs = _build_service(db_existing=existing)

    saved = svc.create_audio_mapping_from_match(
        audio_source='ABS',
        audio_source_id='abs-1',
        audio_title='Test',
        ebook_filename='test.epub',
        booklore_ebook_id='123',
    )
    assert saved.kosync_doc_id == 'existing-hash-xyz'


def test_ebook_only_mapping_generates_abs_id_pattern():
    svc, db, _bl, _ep, _abs = _build_service(kosync_id='deadbeefcafebabe1234')

    saved = svc.create_ebook_only_mapping(
        ebook_filename='solo.epub',
        ebook_title='Solo Ebook',
        booklore_ebook_id='42',
    )
    assert saved is not None
    assert saved.abs_id == 'ebook-deadbeefcafebabe'  # first 16 chars
    assert saved.sync_mode == 'ebook_only'
    assert saved.audio_source is None
    assert saved.kosync_doc_id == 'deadbeefcafebabe1234'


def test_ebook_only_reuses_existing_mapping_by_kosync():
    """An existing Book at the same kosync hash is reused rather than recreated."""
    existing = MagicMock(abs_id='ebook-existing12345', sync_mode='ebook_only')
    db_overrides = MagicMock()
    db_overrides.get_book.return_value = None
    db_overrides.get_book_by_kosync_id.return_value = existing

    svc = BookMappingService(
        database_service=db_overrides,
        booklore_client=MagicMock(is_configured=lambda: True, download_book=lambda _id: b"x"),
        ebook_parser=MagicMock(get_kosync_id_from_bytes=lambda *_a: 'newhash0000000000'),
        abs_client=MagicMock(),
        sync_clients={},
    )
    saved = svc.create_ebook_only_mapping(
        ebook_filename='solo.epub', booklore_ebook_id='42',
    )
    assert saved is existing
    db_overrides.save_book.assert_not_called()


def test_kosync_compute_no_booklore_id_returns_none():
    svc, _db, _bl, _ep, _abs = _build_service()
    assert svc._compute_kosync_id('x.epub', None) is None
    assert svc._compute_kosync_id('x.epub', '') is None


def _cwa_reader_service():
    """A reader whose ebook lives in CWA while Grimmory is switched off."""
    from pathlib import Path
    from types import SimpleNamespace

    cwa = MagicMock()
    cwa.is_configured.return_value = True
    cwa.get_book_by_id.return_value = {'id': '476', 'download_url': 'http://cwa/opds/download/476/epub/'}
    cwa.download_ebook.side_effect = lambda _url, path: Path(path).write_bytes(b'cwa-epub-bytes') or True
    grimmory = MagicMock()
    grimmory.is_configured.return_value = False
    registry = MagicMock()
    registry.get_clients.return_value = SimpleNamespace(
        cwa_client=cwa, booklore_client=grimmory, bookorbit_client=None, kavita_client=None,
        abs_client=None, sync_clients={},
    )
    svc, db, _bl, parser, _abs = _build_service(kosync_id='cwahash0123456789')
    svc._user_client_registry = registry
    return svc, db, cwa, parser


def test_cwa_ebook_hashes_through_the_readers_cwa_client():
    """Requested audiobook + CWA ebook pairing failed live (2026-11-25) with
    "Shelf-watch: could not compute kosync id for 'cwa_476.epub' (source_id=476);
    skipping mapping": every non-BookOrbit/Kavita source was hashed through the
    Grimmory client, which is off, so a CWA ebook could never be paired."""
    svc, _db, cwa, parser = _cwa_reader_service()

    assert svc._compute_kosync_id('cwa_476.epub', '476', 'CWA', user_id=2) == 'cwahash0123456789'
    cwa.get_book_by_id.assert_called_once_with('476')
    parser.get_kosync_id_from_bytes.assert_called_once_with('cwa_476.epub', b'cwa-epub-bytes')


def _abs_reader_service(tmp_path, *, files):
    """A reader whose ebook is hosted in Audiobookshelf while Grimmory is switched off."""
    from pathlib import Path
    from types import SimpleNamespace

    reader_abs = MagicMock()
    reader_abs.is_configured.return_value = True
    reader_abs.get_ebook_files.return_value = files
    reader_abs.download_file.side_effect = lambda _url, path: Path(path).write_bytes(b'e' * 2048) or True
    grimmory = MagicMock()
    grimmory.is_configured.return_value = False
    svc, _db, global_grimmory, parser, global_abs = _build_service()
    global_grimmory.is_configured.return_value = False
    parser.epub_cache_dir = tmp_path
    parser.get_kosync_id.return_value = 'abshash0123456789'
    svc._user_client_registry = MagicMock()
    svc._user_client_registry.get_clients.return_value = SimpleNamespace(
        abs_client=reader_abs, booklore_client=grimmory, bookorbit_client=None,
        kavita_client=None, cwa_client=None, library_service=None, sync_clients={},
    )
    return svc, reader_abs, global_abs, parser


def test_abs_hosted_ebook_is_linked_and_cached_for_alignment(tmp_path):
    """#718: "Shelf-watch: could not compute kosync id for '<item id>_abs.epub' (source_id=<item id>);
    skipping mapping". An ABS ebook was hashed through the Grimmory client, which is off."""
    from src.services.library_service import LibraryService

    files = [{'ext': 'pdf', 'ino': '1', 'stream_url': 'http://abs/pdf'},
             {'ext': 'epub', 'ino': '2', 'stream_url': 'http://abs/epub'}]
    svc, reader_abs, global_abs, parser = _abs_reader_service(tmp_path, files=files)

    saved = svc.create_audio_mapping_from_match(
        audio_source='ABS', audio_source_id='audio-item', audio_title='Dune',
        ebook_filename='ebook-item_abs.epub', ebook_source='ABS', ebook_source_id='ebook-item', user_id=2,
    )

    assert saved is not None
    assert saved.kosync_doc_id == 'abshash0123456789'
    reader_abs.get_ebook_files.assert_called_once_with('ebook-item')
    assert reader_abs.download_file.call_args.args[0] == 'http://abs/epub'
    global_abs.get_ebook_files.assert_not_called()
    # The alignment job must read the file that was hashed, not search ABS for the title.
    cached = tmp_path / 'ebook-item_abs.epub'
    parser.get_kosync_id.assert_called_once_with(cached)
    library = LibraryService(MagicMock(), None, None, reader_abs, str(tmp_path))
    acquired = library.acquire_ebook({'id': 'audio-item', 'media': {'metadata': {'title': 'Dune'}}}, saved)
    assert acquired == str(cached)

    # A later attempt reuses the cached copy.
    assert svc._compute_kosync_id('ebook-item_abs.epub', 'ebook-item', 'ABS', user_id=2) == 'abshash0123456789'
    assert reader_abs.download_file.call_count == 1


def test_unscoped_abs_ebook_hashes_through_the_shared_abs_client(tmp_path):
    svc, reader_abs, global_abs, _parser = _abs_reader_service(tmp_path, files=[])
    global_abs.is_configured.return_value = True
    global_abs.get_ebook_files.return_value = [{'ext': 'epub', 'ino': '2', 'stream_url': 'http://abs/epub'}]
    global_abs.download_file.return_value = True

    assert svc._compute_kosync_id('ebook-item_abs.epub', 'ebook-item', 'ABS') == 'abshash0123456789'
    reader_abs.get_ebook_files.assert_not_called()


@pytest.mark.parametrize('files, download_ok', [
    ([], True),
    ([{'ext': 'epub', 'ino': '1', 'stream_url': 'a'}, {'ext': 'epub', 'ino': '2', 'stream_url': 'b'}], True),
    ([{'ext': 'epub', 'ino': '1', 'stream_url': 'a'}], False),
])
def test_abs_ebook_that_cannot_be_chosen_or_downloaded_is_not_hashed(tmp_path, files, download_ok):
    """An item with two EPUBs is the reader's choice, never an automatic one."""
    svc, reader_abs, _global_abs, parser = _abs_reader_service(tmp_path, files=files)
    if not download_ok:
        reader_abs.download_file.side_effect = None
        reader_abs.download_file.return_value = False

    assert svc._compute_kosync_id('ebook-item_abs.epub', 'ebook-item', 'ABS', user_id=2) is None
    parser.get_kosync_id.assert_not_called()


def test_bookorbit_ebook_hashes_the_saved_file_not_the_entrys_primary():
    """Review 2026-12-01: an entry holding Title.epub and a primary generated Title.readalong.epub
    saved the plain filename with the read-along's hash, because the download took the primary file."""
    from types import SimpleNamespace

    orbit = MagicMock()
    orbit.is_configured.return_value = True
    orbit.download_book.return_value = b'plain-epub-bytes'
    registry = MagicMock()
    registry.get_clients.return_value = SimpleNamespace(bookorbit_client=orbit)
    svc, _db, _bl, parser, _abs = _build_service(kosync_id='plainhash')
    svc._user_client_registry = registry

    assert svc._compute_kosync_id('Title.epub', '7280', 'BookOrbit', user_id=2) == 'plainhash'
    orbit.download_book.assert_called_once_with('7280', ebook_filename='Title.epub', quiet_oversize=True)
    parser.get_kosync_id_from_bytes.assert_called_once_with('Title.epub', b'plain-epub-bytes')


def test_bookorbit_ebook_over_the_in_memory_cap_is_hashed_from_disk():
    """Fleet #11461: "Shelf-watch: could not compute kosync id for '... War (readaloud).epub'
    (source_id=538); skipping mapping" after download_book refused a 758 MB read-along."""
    from types import SimpleNamespace

    orbit = MagicMock()
    orbit.is_configured.return_value = True
    orbit.download_book.return_value = None
    orbit.download_ebook_to_path.side_effect = lambda _id, _name, target, **_kw: target.write_bytes(b'big') or True
    registry = MagicMock()
    registry.get_clients.return_value = SimpleNamespace(bookorbit_client=orbit)
    svc, _db, _bl, parser, _abs = _build_service(kosync_id='unused')
    parser.get_kosync_id.return_value = 'readalonghash'
    svc._user_client_registry = registry

    assert svc._compute_kosync_id('War (readaloud).epub', '538', 'BookOrbit', user_id=2) == 'readalonghash'
    assert orbit.download_ebook_to_path.call_args.args[:2] == ('538', 'War (readaloud).epub')
    assert parser.get_kosync_id.call_args.args[0].name == 'War (readaloud).epub'


def test_audio_mapping_pairs_an_abs_audiobook_with_a_cwa_ebook():
    svc, db, _cwa, _parser = _cwa_reader_service()

    saved = svc.create_audio_mapping_from_match(
        audio_source='ABS', audio_source_id='3b230d40', audio_title='A Requested Book',
        ebook_filename='cwa_476.epub', ebook_source='CWA', ebook_source_id='476', user_id=2,
    )

    assert saved is not None
    assert saved.kosync_doc_id == 'cwahash0123456789'
    assert saved.ebook_source == 'CWA'
    db.save_book.assert_called()


def test_audio_mapping_absorbs_an_existing_ebook_only_entry():
    """An ebook-only mapping upgraded to audiobook must be folded in, not doubled.

    The duplicate-merge check lived only in the manual match route, so matching
    through Suggestions produced two rows for one ebook -- observed live as
    an ebook-only row alongside its new audiobook row, both carrying
    kosync_doc_id a real ebook's content hash. Since
    KosyncDocument.linked_abs_id holds a single book, the loser of such a pair is
    listed and served but can never receive progress.
    """
    svc, db, _bl, _ep, _abs = _build_service()
    stale = Book(
        abs_id='ebook-abcdef0123456789',
        abs_title="Winter's Tale",
        sync_mode='ebook_only',
        kosync_doc_id='abcdef0123456789',
        storyteller_uuid='st-uuid-1',
        transcript_file='stale-transcript.json',
    )
    db.get_book_by_kosync_id.return_value = stale

    saved = svc.create_audio_mapping_from_match(
        audio_source='BookOrbit',
        audio_source_id='1002',
        audio_title="Winter's Tale",
        ebook_filename='test.epub',
        ebook_source='Grimmory',
        ebook_source_id='5951',
    )

    assert saved.abs_id == 'bookorbit:1002'
    db.absorb_duplicate_mapping.assert_called_once_with(saved)
    # What only the ebook-only row knew has to survive the merge.
    assert saved.storyteller_uuid == 'st-uuid-1'
    assert saved.transcript_file == 'stale-transcript.json'


def test_audio_mapping_refuses_an_ebook_already_paired_with_another_audiobook():
    """#624: the duplicate merge no longer folds an audiobook pairing in, so this
    path must refuse too; saving would leave two rows on one KOSync hash."""
    svc, db, _bl, _ep, _abs = _build_service()
    db.get_book_by_kosync_id.return_value = Book(
        abs_id='bookorbit:42', audio_source='BookOrbit', sync_mode='audiobook',
        kosync_doc_id='abcdef0123456789',
    )

    saved = svc.create_audio_mapping_from_match(
        audio_source='ABS', audio_source_id='ab-1', audio_title="Winter's Tale",
        ebook_filename='test.epub', ebook_source='Grimmory', ebook_source_id='5951',
    )

    assert saved is None
    db.save_book.assert_not_called()
    db.absorb_duplicate_mapping.assert_not_called()


def test_audio_mapping_does_not_absorb_itself_on_a_re_match():
    """Re-matching the same book must not try to absorb its own row."""
    existing = Book(
        abs_id='bookorbit:1002',
        abs_title="Winter's Tale",
        sync_mode='audiobook',
        kosync_doc_id='abcdef0123456789',
    )
    svc, db, _bl, _ep, _abs = _build_service(db_existing=existing)
    db.get_book_by_kosync_id.return_value = existing

    saved = svc.create_audio_mapping_from_match(
        audio_source='BookOrbit',
        audio_source_id='1002',
        audio_title="Winter's Tale",
        ebook_filename='test.epub',
        ebook_source='Grimmory',
        ebook_source_id='5951',
    )

    assert saved.abs_id == 'bookorbit:1002'
    # The guard lives in absorb_duplicate_mapping, which is still called -- what
    # must not happen is the field-preservation loop treating the row as stale.
    db.absorb_duplicate_mapping.assert_called_once_with(saved)


def test_unhashable_candidate_warns_once_then_repeats_at_debug(caplog):
    """Diagnostics finding 4401: shelf-watch re-logged this WARNING on every pass
    for the same unhashable candidate (4,552 occurrences across 10 installs)."""
    import logging
    from src.utils.logging_utils import get_persistent_condition_logger

    get_persistent_condition_logger().reset()
    try:
        svc, *_ = _build_service()
        svc._compute_kosync_id = lambda *args, **kwargs: None
        with caplog.at_level(logging.DEBUG, logger="src.services.book_mapping_service"):
            for _ in range(3):
                assert svc.create_audio_mapping_from_match(
                    audio_source='ABS', audio_source_id='abs-item-1', audio_title='Test Audiobook',
                    ebook_filename='test.epub', audio_duration=3600.0,
                ) is None

        message = "Shelf-watch: could not compute kosync id for 'test.epub' (source_id=None); skipping mapping"
        levels = [r.levelno for r in caplog.records if r.getMessage() == message]
        assert levels == [logging.WARNING, logging.DEBUG, logging.DEBUG]
    finally:
        get_persistent_condition_logger().reset()
