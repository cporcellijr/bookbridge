from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from src.db.database_service import DatabaseService
from src.db.models import (
    AcquisitionJob,
    AcquisitionRequest,
    AudioBookmarkLink,
    Book,
    BookAlignmentBackup,
    BookOrbitSessionEvent,
    BookSyncMarker,
    KosyncDocument,
    KosyncUserProgress,
    ReadingSessionBuffer,
    State,
    TranscriptionPreflight,
    UserBookOrbitLink,
    UserCompanionAudio,
)
from src.services.ebook_discovery import _author_key
from src.services.suggestions_service import SuggestionsService
from src.web import kosync_ebook_identity


def _make_db(tmp_path: Path) -> DatabaseService:
    return DatabaseService(str(tmp_path / "test.db"))


def test_delete_kosync_data_with_captured_doc_id_and_delete_book_cleans_bookorbit_link(tmp_path):
    db = _make_db(tmp_path)
    user = db.create_user("alice", "pw", role="admin")
    doc_hash = "a" * 32
    db.save_book(Book(abs_id="b1", abs_title="Book 1", kosync_doc_id=doc_hash, status="active"))
    with db.get_session() as session:
        session.add(KosyncDocument(document_hash=doc_hash, linked_abs_id="b1", user_id=user.id))
        session.add(KosyncUserProgress(user_id=user.id, document_hash=doc_hash, percentage=0.45))
        session.add(UserBookOrbitLink(user_id=user.id, abs_id="b1", ebook_id=101))

    # Even if delete_book runs first (unlinking KosyncDocument and deleting Book),
    # delete_kosync_data_for_book with kosync_doc_id still purges KoSync rows,
    # and delete_book purges UserBookOrbitLink.
    db.delete_book("b1")
    docs_del, prog_del = db.delete_kosync_data_for_book("b1", kosync_doc_id=doc_hash)
    assert docs_del == 1
    assert prog_del == 1

    with db.get_session() as session:
        assert session.query(UserBookOrbitLink).filter_by(abs_id="b1").count() == 0
        assert session.query(KosyncUserProgress).filter_by(document_hash=doc_hash).count() == 0


def test_failed_book_delete_keeps_the_mapping_and_every_kosync_progress_row(tmp_path):
    db = _make_db(tmp_path)
    user = db.create_user("alice", "pw", role="admin")
    primary, sibling = "a" * 32, "b" * 32
    db.save_book(Book(abs_id="b1", abs_title="Book 1", kosync_doc_id=primary, status="active"))
    with db.get_session() as session:
        for doc_hash in (primary, sibling):
            session.add(KosyncDocument(document_hash=doc_hash, linked_abs_id="b1", user_id=user.id))
            session.add(KosyncUserProgress(user_id=user.id, document_hash=doc_hash, percentage=0.45))

    with patch.object(db, "_delete_book_in_session", side_effect=RuntimeError("boom")):
        with pytest.raises(RuntimeError):
            db.delete_book_with_kosync_data("b1", kosync_doc_id=primary, user_id=user.id)

    assert db.get_book("b1") is not None
    with db.get_session() as session:
        assert session.query(KosyncUserProgress).filter(
            KosyncUserProgress.document_hash.in_([primary, sibling])).count() == 2


def test_delete_book_with_kosync_data_removes_book_and_sibling_progress(tmp_path):
    db = _make_db(tmp_path)
    user = db.create_user("alice", "pw", role="admin")
    primary, sibling = "a" * 32, "b" * 32
    db.save_book(Book(abs_id="b1", abs_title="Book 1", kosync_doc_id=primary, status="active"))
    with db.get_session() as session:
        for doc_hash in (primary, sibling):
            session.add(KosyncDocument(document_hash=doc_hash, linked_abs_id="b1", user_id=user.id))
            session.add(KosyncUserProgress(user_id=user.id, document_hash=doc_hash, percentage=0.45))

    assert db.delete_book_with_kosync_data("b1", kosync_doc_id=primary, user_id=user.id)

    assert db.get_book("b1") is None
    with db.get_session() as session:
        assert session.query(KosyncUserProgress).count() == 0


def test_delete_kosync_data_preserves_shared_book_and_other_users_progress(tmp_path):
    db = _make_db(tmp_path)
    u1 = db.create_user("alice", "pw", role="admin")
    u2 = db.create_user("bob", "pw", role="user")

    # Case 1: another Book shares the same kosync_doc_id -> re-link KosyncDocument, do not delete
    shared_hash = "c" * 32
    db.save_book(Book(abs_id="b1", abs_title="Book 1", kosync_doc_id=shared_hash, status="active"))
    db.save_book(Book(abs_id="b2", abs_title="Book 2", kosync_doc_id=shared_hash, status="active"))
    with db.get_session() as session:
        session.add(KosyncDocument(document_hash=shared_hash, linked_abs_id="b1", user_id=u1.id))
        session.add(KosyncUserProgress(user_id=u1.id, document_hash=shared_hash, percentage=0.5))

    docs_del, prog_del = db.delete_kosync_data_for_book("b1", kosync_doc_id=shared_hash)
    assert (docs_del, prog_del) == (0, 0)
    with db.get_session() as session:
        doc = session.query(KosyncDocument).filter_by(document_hash=shared_hash).one()
        assert doc.linked_abs_id == "b2"
        assert session.query(KosyncUserProgress).filter_by(document_hash=shared_hash).count() == 1

    # Case 2: user_id scoped deletion keeps another user's progress and document
    scoped_hash = "d" * 32
    db.save_book(Book(abs_id="b3", abs_title="Book 3", kosync_doc_id=scoped_hash, status="active"))
    with db.get_session() as session:
        session.add(KosyncDocument(document_hash=scoped_hash, linked_abs_id="b3", user_id=u1.id))
        session.add(KosyncUserProgress(user_id=u1.id, document_hash=scoped_hash, percentage=0.3))
        session.add(KosyncUserProgress(user_id=u2.id, document_hash=scoped_hash, percentage=0.8))

    docs_del2, prog_del2 = db.delete_kosync_data_for_book("b3", kosync_doc_id=scoped_hash, user_id=u1.id)
    assert docs_del2 == 0
    assert prog_del2 == 1
    with db.get_session() as session:
        assert session.query(KosyncDocument).filter_by(document_hash=scoped_hash).count() == 1
        assert session.query(KosyncUserProgress).filter_by(document_hash=scoped_hash, user_id=u1.id).count() == 0
        assert session.query(KosyncUserProgress).filter_by(document_hash=scoped_hash, user_id=u2.id).count() == 1


def test_migrate_book_data_dedupes_state_and_migrates_all_related_tables(tmp_path):
    db = _make_db(tmp_path)
    user = db.create_user("bob", "pw", role="admin")
    db.save_book(Book(abs_id="old-id", abs_title="Old", status="active"))
    db.save_book(Book(abs_id="new-id", abs_title="New", status="active"))

    with db.get_session() as session:
        # Newer state on old-id, older state on new-id -> newer wins, no duplicate rows
        session.add(State(abs_id="old-id", client_name="bookorbit", user_id=user.id, percentage=0.75, last_updated=200.0))
        session.add(State(abs_id="new-id", client_name="bookorbit", user_id=user.id, percentage=0.25, last_updated=100.0))
        session.add(UserBookOrbitLink(user_id=user.id, abs_id="old-id", ebook_id=55))
        session.add(BookSyncMarker(user_id=user.id, abs_id="old-id", leader_client="ABS", synced_at=150.0))
        session.add(ReadingSessionBuffer(user_id=user.id, abs_id="old-id", session_type="ebook", leader_client="BookOrbit", started_at=100.0, last_event_at=110.0, accumulated_seconds=10.0, start_progress=0.1, end_progress=0.2))
        session.add(BookOrbitSessionEvent(
            event_id="evt-1", account_scope="global", user_id=user.id, abs_id="old-id",
            bookorbit_book_id=55, direction="push", origin="bridge", status="sent", payload_json="{}", created_at=100.0,
        ))
        session.add(UserCompanionAudio(
            user_id=user.id, abs_id="old-id", provider="BookOrbit", item_id="bo-1",
            primary_provider="ABS", primary_item_id="old-id",
        ))
        session.add(AudioBookmarkLink(
            user_id=user.id, provider="ABS", direction="pull", remote_book_id="old-id",
            remote_bookmark_id="bm-1", abs_id="old-id",
        ))
        session.add(AcquisitionRequest(
            user_id=user.id, service="BookOrbit", media_kind="ebook", title="Old", linked_abs_id="old-id",
        ))
        session.add(AcquisitionJob(
            id="job-1", user_id=user.id, title="Old", linked_abs_id="old-id",
        ))
        session.add(BookAlignmentBackup(abs_id="old-id", alignment_map_json="[]"))
        session.add(TranscriptionPreflight(
            user_id=user.id, abs_id="old-id", pairing_key="k", identity="id", evidence_json="{}", updated_at=100.0,
        ))

    notified = []
    db.register_catalog_change_callback(lambda: notified.append(True))
    db.migrate_book_data("old-id", "new-id", delete_source=True)

    assert len(notified) == 1
    assert db.get_book("old-id") is None
    with db.get_session() as session:
        states = session.query(State).filter_by(abs_id="new-id", client_name="bookorbit", user_id=user.id).all()
        assert len(states) == 1
        assert states[0].percentage == pytest.approx(0.75)
        assert session.query(UserBookOrbitLink).filter_by(abs_id="new-id", user_id=user.id).count() == 1
        assert session.query(BookSyncMarker).filter_by(abs_id="new-id", user_id=user.id).count() == 1
        assert session.query(ReadingSessionBuffer).filter_by(abs_id="new-id").count() == 1
        assert session.query(BookOrbitSessionEvent).filter_by(abs_id="new-id").count() == 1
        assert session.query(UserCompanionAudio).filter_by(abs_id="new-id", user_id=user.id).count() == 1
        assert session.query(AudioBookmarkLink).filter_by(abs_id="new-id").count() == 1
        assert session.query(AcquisitionRequest).filter_by(linked_abs_id="new-id").count() == 1
        assert session.query(AcquisitionJob).filter_by(linked_abs_id="new-id").count() == 1
        assert session.query(BookAlignmentBackup).filter_by(abs_id="old-id").count() == 0
        assert session.query(TranscriptionPreflight).filter_by(abs_id="old-id").count() == 0


def test_absorb_duplicate_mapping_uses_atomic_delete_source(tmp_path):
    db = _make_db(tmp_path)
    doc_hash = "e" * 32
    db.save_book(Book(abs_id="ebook-dup", abs_title="Dup", kosync_doc_id=doc_hash, sync_mode="ebook_only", status="active"))
    keep = Book(abs_id="abs-main", abs_title="Main", kosync_doc_id=doc_hash, sync_mode="audiobook", status="active")
    db.save_book(keep)

    with patch.object(db, "migrate_book_data", wraps=db.migrate_book_data) as spy_migrate:
        absorbed = db.absorb_duplicate_mapping(keep)

    assert absorbed == "ebook-dup"
    spy_migrate.assert_called_once_with("ebook-dup", "abs-main", delete_source=True)
    assert db.get_book("ebook-dup") is None


def test_japanese_dakuten_and_author_spacing_preserved():
    # Unspaced vs spaced Japanese author names must match with 100
    assert SuggestionsService._score_author_names(["村上春樹"], ["村上 春樹"]) == pytest.approx(100.0)
    assert _author_key("村上春樹") == _author_key("村上 春樹")

    # Dakuten/handakuten must NOT be stripped (さとう != ざとう, はな != ばな != ぱな)
    assert _author_key("さとう") != _author_key("ざとう")
    assert _author_key("はな") != _author_key("ばな")
    assert _author_key("ばな") != _author_key("ぱな")

    # Latin diacritics still fold
    assert SuggestionsService._score_author_names(["Roberto Bolaño"], ["Roberto Bolano"]) >= 95.0


def test_japanese_volume_number_and_fullwidth_parens():
    assert SuggestionsService._volume_number("本好きの下剋上 第3巻") == 3.0
    assert SuggestionsService._volume_number("無職転生 12巻") == 12.0
    assert SuggestionsService._volume_number("ソードアート・オンライン（２）") == 2.0
    assert SuggestionsService._volume_number("ダンジョンに出会いを求めるのは間違っているだろうか (5)") == 5.0
    assert SuggestionsService._volume_number("シリーズ 全3巻合本版") is None
    assert SuggestionsService._volume_number("シリーズ 全10巻合本版") is None
    assert SuggestionsService._volume_number("シリーズ 全12巻") is None
    assert SuggestionsService._normalize_title_for_match("シリーズ 全12巻") == "シリーズ 全12巻"
    assert SuggestionsService._normalize_title_for_match("タイトル【特装版】") == "タイトル"
    assert SuggestionsService._normalize_title_for_match("タイトル（新装版）") == "タイトル"
    assert SuggestionsService._normalize_title_for_match("シリーズ 全3巻") == "シリーズ 全3巻"
    # strip_volume=False preserves Japanese volume parens including 第N巻, N巻, and decimal volumes
    assert SuggestionsService._normalize_title_for_match("本好き (第2巻)", strip_volume=False) == "本好き (第2巻)"
    assert SuggestionsService._normalize_title_for_match("本好き（２巻）", strip_volume=False) == "本好き（２巻）"
    assert SuggestionsService._normalize_title_for_match("本好き (2.5)", strip_volume=False) == "本好き (2.5)"


def test_japanese_title_normalization_redos_resistant():
    pathological = "(" * 400 + "a" * 400 + " " * 400
    assert isinstance(SuggestionsService._normalize_title_for_match(pathological), str)
    assert SuggestionsService._volume_number(pathological) is None


def test_kosync_identity_revalidates_bookorbit_partial_md5_cache_hit_and_miss(tmp_path):
    cache_dir = tmp_path / "epub_cache"
    cache_dir.mkdir()
    cached_file = cache_dir / "book.epub"
    stale_bytes = b"OLD_EPUB_BYTES" * 200
    new_bytes = b"NEW_EPUB_BYTES" * 200
    stale_partial_md5 = "a" * 32
    fresh_partial_md5 = "b" * 32
    cached_file.write_bytes(stale_bytes)

    bo_client = Mock()
    bo_client.is_configured.return_value = True
    bo_client.get_book_detail.return_value = {
        "id": 77,
        "files": [{"id": 9, "filename": "book.epub", "fileHash": fresh_partial_md5}],
    }
    bo_client.download_book.return_value = new_bytes

    ebook_parser = Mock()
    ebook_parser.get_kosync_id.side_effect = (
        lambda p: fresh_partial_md5 if p.read_bytes() == new_bytes else stale_partial_md5
    )
    ebook_parser.get_kosync_content_id.side_effect = (
        lambda p: fresh_partial_md5 if p.read_bytes() == new_bytes else stale_partial_md5
    )
    ebook_parser.get_kosync_id_from_bytes.return_value = fresh_partial_md5

    fake_web = SimpleNamespace(
        logger=Mock(),
        find_ebook_file=Mock(return_value=None),
        uc=lambda: fake_clients,
        acting_user_is_regular=lambda db: True,
        database_service=None,
        current_user=lambda: None,
        user_setting=lambda k, d=None: d,
        safe_cache_path=lambda d, name: d / name,
        container=SimpleNamespace(
            epub_cache_dir=lambda: cache_dir,
            ebook_parser=lambda: ebook_parser,
        ),
    )
    fake_clients = SimpleNamespace(
        bookorbit_client=bo_client,
        abs_client=None,
        booklore_client=None,
        storyteller_client=None,
        kavita_client=None,
        cwa_client=None,
    )

    with patch.object(kosync_ebook_identity, "_web_server", return_value=fake_web):
        # 1. Stale cache (partial MD5 mismatch) -> re-downloads and atomically replaces cache
        res = kosync_ebook_identity.get_kosync_id_for_ebook(
            "book.epub", bookorbit_id=77
        )
        assert res == fresh_partial_md5
        assert cached_file.read_bytes() == new_bytes
        assert bo_client.download_book.call_count == 1
        # No stray temp files left in cache dir
        assert [p.name for p in cache_dir.iterdir()] == ["book.epub"]

        # 2. Fresh cache (partial MD5 matches BookOrbit fileHash) -> cache hit, no re-download
        res2 = kosync_ebook_identity.get_kosync_id_for_ebook(
            "book.epub", bookorbit_id=77
        )
        assert res2 == fresh_partial_md5
        assert bo_client.download_book.call_count == 1


def test_kosync_identity_does_not_unlink_cache_when_redownload_fails(tmp_path):
    cache_dir = tmp_path / "epub_cache"
    cache_dir.mkdir()
    cached_file = cache_dir / "book.epub"
    cached_file.write_bytes(b"OLD_BYTES")

    bo_client = Mock()
    bo_client.is_configured.return_value = True
    bo_client.get_book_detail.return_value = {
        "id": 77,
        "files": [{"id": 9, "filename": "book.epub", "fileHash": "f" * 32}],
    }
    bo_client.download_book.return_value = None

    ebook_parser = Mock()
    ebook_parser.get_kosync_id.return_value = "a" * 32
    ebook_parser.get_kosync_content_id.return_value = "a" * 32

    fake_clients = SimpleNamespace(
        bookorbit_client=bo_client,
        abs_client=None,
        booklore_client=Mock(is_configured=Mock(return_value=False)),
        storyteller_client=None,
        kavita_client=None,
        cwa_client=None,
    )
    fake_web = SimpleNamespace(
        logger=Mock(),
        find_ebook_file=Mock(return_value=None),
        uc=lambda: fake_clients,
        acting_user_is_regular=lambda db: True,
        database_service=None,
        current_user=lambda: None,
        user_setting=lambda k, d=None: d,
        safe_cache_path=lambda d, name: d / name,
        EBOOK_DIR=tmp_path / "missing_books",
        _optional_client_configured=lambda c, n: False,
        container=SimpleNamespace(
            epub_cache_dir=lambda: cache_dir,
            ebook_parser=lambda: ebook_parser,
        ),
    )

    with patch.object(kosync_ebook_identity, "_web_server", return_value=fake_web):
        res = kosync_ebook_identity.get_kosync_id_for_ebook("book.epub", bookorbit_id=77)
        assert res is None
        # Existing cached file is NOT destroyed when re-download fails
        assert cached_file.exists() and cached_file.read_bytes() == b"OLD_BYTES"


def test_japanese_comparable_title_dakuten_and_bracket_wrapped_title():
    assert SuggestionsService._comparable_title("ばか") != SuggestionsService._comparable_title("はか")
    assert SuggestionsService._normalize_title_for_match("【推しの子】") == "【推しの子】"
    assert SuggestionsService._normalize_title_for_match("無職転生 12巻") == "無職転生"
    assert SuggestionsService._normalize_title_for_match("ソードアート・オンライン（２）", strip_volume=False) == "ソードアート・オンライン（２）"
    assert SuggestionsService._volume_number("ソードアート・オンライン (2) 【特装版】") == 2


def test_migrate_book_data_dedupes_open_reading_session_buffer_and_coalesces_bookorbit_link(tmp_path):
    db = DatabaseService(str(tmp_path / "merge_collision.db"))
    db.save_book(Book(abs_id="old-b", abs_title="Old", status="active"))
    db.save_book(Book(abs_id="new-b", abs_title="New", status="active"))
    with db.get_session() as s:
        s.add(ReadingSessionBuffer(user_id=1, abs_id="old-b", session_type="ebook", leader_client="BookOrbit", started_at=50.0, last_event_at=200.0, accumulated_seconds=20.0, start_progress=0.1, end_progress=0.3, closed_at=None))
        s.add(ReadingSessionBuffer(user_id=1, abs_id="new-b", session_type="ebook", leader_client="BookOrbit", started_at=50.0, last_event_at=100.0, accumulated_seconds=10.0, start_progress=0.1, end_progress=0.2, closed_at=None))
        s.add(UserBookOrbitLink(user_id=1, abs_id="old-b", ebook_id="42", audio_id=None, title="OldTitle"))
        s.add(UserBookOrbitLink(user_id=1, abs_id="new-b", ebook_id=None, audio_id="99", title=None))

    db.migrate_book_data("old-b", "new-b", delete_source=True)
    assert db.get_book("old-b") is None
    with db.get_session() as s:
        bufs = s.query(ReadingSessionBuffer).filter(ReadingSessionBuffer.abs_id == "new-b").all()
        assert len(bufs) == 1 and bufs[0].last_event_at == 200.0
        bo = s.query(UserBookOrbitLink).filter(UserBookOrbitLink.abs_id == "new-b").one()
        assert bo.ebook_id == "42" and bo.audio_id == "99" and bo.title == "OldTitle"


def test_cleanup_mapping_resources_forwards_user_id_and_preserves_other_user_kosync(tmp_path):
    from src.web import mapping_cleanup

    db = _make_db(tmp_path)
    u1 = db.create_user("u1", "pw", role="admin")
    u2 = db.create_user("u2", "pw", role="user")
    doc_hash = "f" * 32
    book = Book(abs_id="b-clean", abs_title="Clean", kosync_doc_id=doc_hash, status="active")
    db.save_book(book)
    with db.get_session() as session:
        session.add(KosyncDocument(document_hash=doc_hash, linked_abs_id="b-clean", user_id=u1.id))
        session.add(KosyncUserProgress(user_id=u1.id, document_hash=doc_hash, percentage=0.2))
        session.add(KosyncUserProgress(user_id=u2.id, document_hash=doc_hash, percentage=0.9))

    db.delete_book("b-clean")
    fake_clients = SimpleNamespace(
        abs_client=Mock(is_configured=Mock(return_value=False)),
        booklore_client=Mock(is_configured=Mock(return_value=False)),
        bookorbit_client=Mock(is_configured=Mock(return_value=False)),
        storyteller_client=Mock(is_configured=Mock(return_value=False)),
        hardcover_client=Mock(is_configured=Mock(return_value=False)),
        storygraph_client=Mock(is_configured=Mock(return_value=False)),
        goodreads_client=Mock(is_configured=Mock(return_value=False)),
        fable_client=Mock(is_configured=Mock(return_value=False)),
    )
    fake_web = SimpleNamespace(
        uc=lambda: fake_clients,
        database_service=db,
        logger=Mock(),
        container=SimpleNamespace(
            epub_cache_dir=lambda: tmp_path / "epub_cache",
            data_dir=lambda: tmp_path,
        ),
        user_setting=lambda k, d=None: d,
        safe_cache_path=lambda d, n: d / n,
        DATA_DIR=tmp_path,
        remove_book_cache_dirs=lambda *a, **k: [],
        local_ebook_filename=lambda b: None,
        manager=Mock(),
    )
    with patch.object(mapping_cleanup, "_web_server", return_value=fake_web):
        mapping_cleanup.cleanup_mapping_resources(book, user_id=u1.id)

    with db.get_session() as session:
        assert session.query(KosyncUserProgress).filter_by(document_hash=doc_hash, user_id=u1.id).count() == 0
        assert session.query(KosyncUserProgress).filter_by(document_hash=doc_hash, user_id=u2.id).count() == 1
        assert session.query(KosyncDocument).filter_by(document_hash=doc_hash).count() == 1
