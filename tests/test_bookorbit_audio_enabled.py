"""Tests for BOOKORBIT_AUDIO_ENABLED (use BookOrbit for ebooks only when false)."""

import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from src.services.acquisition_library_catalog import search_reader_library
from src.services.audio_bookmark_sync import AudioBookmarkSync
from src.services.audio_source_adapters import AudioResult
from src.services.highlight_audio_bookmark_sync import HighlightAudioBookmarkSync
from src.services.shelf_watch_service import ShelfWatchService
from src.sync_clients.bookorbit_audio_sync_client import BookOrbitAudioSyncClient
from src.sync_manager import SyncManager
from src.utils.config_loader import (
    ALL_SETTINGS,
    DEFAULT_CONFIG,
    RESTART_REQUIRED_SETTINGS,
)
from src.web import suggestions_audio_catalog


def _make_audio_sync_client(configured: bool = True) -> BookOrbitAudioSyncClient:
    client = MagicMock()
    client.is_configured.return_value = configured
    return BookOrbitAudioSyncClient(client, MagicMock())


def test_setting_registration_and_default():
    assert "BOOKORBIT_AUDIO_ENABLED" in ALL_SETTINGS
    assert DEFAULT_CONFIG["BOOKORBIT_AUDIO_ENABLED"] == "true"
    assert "BOOKORBIT_AUDIO_ENABLED" not in RESTART_REQUIRED_SETTINGS


@pytest.mark.parametrize("value, expected", [
    (None, True),
    ("true", True),
    ("on", True),
    ("1", True),
    ("YES", True),
    ("false", False),
    ("off", False),
    ("0", False),
    ("no", False),
])
def test_bookorbit_audio_sync_client_respects_toggle(monkeypatch, value, expected):
    if value is None:
        monkeypatch.delenv("BOOKORBIT_AUDIO_ENABLED", raising=False)
    else:
        monkeypatch.setenv("BOOKORBIT_AUDIO_ENABLED", value)
    sync_client = _make_audio_sync_client(configured=True)
    assert sync_client.is_configured() is expected


def test_bookorbit_audio_sync_client_stays_unconfigured_without_client(monkeypatch):
    monkeypatch.setenv("BOOKORBIT_AUDIO_ENABLED", "true")
    sync_client = _make_audio_sync_client(configured=False)
    assert sync_client.is_configured() is False


def test_get_searchable_audiobooks_excludes_bookorbit_when_disabled(monkeypatch):
    monkeypatch.setenv("BOOKORBIT_AUDIO_ENABLED", "false")

    abs_client = MagicMock()
    abs_client.is_configured.return_value = True
    bo_client = MagicMock()
    bo_client.is_configured.return_value = True

    abs_hit = AudioResult(source="ABS", source_id="abs-1", title="Dune")
    bo_hit = AudioResult(source="BookOrbit", source_id="bo-1", title="Dune")

    fake_abs_adapter = MagicMock()
    fake_abs_adapter.search.return_value = [abs_hit]
    fake_bo_adapter = MagicMock()
    fake_bo_adapter.search.return_value = [bo_hit]

    fake_web = SimpleNamespace(
        _scan_user_clients=lambda: SimpleNamespace(
            abs_client=abs_client,
            booklore_client=None,
            bookorbit_client=bo_client,
        ),
        ABSAudioSourceAdapter=MagicMock(return_value=fake_abs_adapter),
        BookLoreAudioSourceAdapter=MagicMock(),
        BookOrbitAudioSourceAdapter=MagicMock(return_value=fake_bo_adapter),
        container=SimpleNamespace(data_dir=lambda: Path(tempfile.gettempdir())),
        AudioResult=AudioResult,
        logger=MagicMock(),
    )

    with patch.object(suggestions_audio_catalog, "_web_server", return_value=fake_web):
        results = suggestions_audio_catalog.get_searchable_audiobooks("Dune")

    assert [r.source for r in results] == ["ABS"]
    fake_web.BookOrbitAudioSourceAdapter.assert_not_called()
    bo_client.get_all_books.assert_not_called()


def test_get_searchable_audiobooks_includes_bookorbit_when_enabled(monkeypatch):
    monkeypatch.setenv("BOOKORBIT_AUDIO_ENABLED", "true")

    abs_client = MagicMock()
    abs_client.is_configured.return_value = True
    bo_client = MagicMock()
    bo_client.is_configured.return_value = True

    abs_hit = AudioResult(source="ABS", source_id="abs-1", title="Dune")
    bo_hit = AudioResult(source="BookOrbit", source_id="bo-1", title="Dune")

    fake_abs_adapter = MagicMock()
    fake_abs_adapter.search.return_value = [abs_hit]
    fake_bo_adapter = MagicMock()
    fake_bo_adapter.search.return_value = [bo_hit]

    fake_web = SimpleNamespace(
        _scan_user_clients=lambda: SimpleNamespace(
            abs_client=abs_client,
            booklore_client=None,
            bookorbit_client=bo_client,
        ),
        ABSAudioSourceAdapter=MagicMock(return_value=fake_abs_adapter),
        BookLoreAudioSourceAdapter=MagicMock(),
        BookOrbitAudioSourceAdapter=MagicMock(return_value=fake_bo_adapter),
        container=SimpleNamespace(data_dir=lambda: Path(tempfile.gettempdir())),
        AudioResult=AudioResult,
        logger=MagicMock(),
    )

    with patch.object(suggestions_audio_catalog, "_web_server", return_value=fake_web):
        results = suggestions_audio_catalog.get_searchable_audiobooks("Dune")

    assert {r.source for r in results} == {"ABS", "BookOrbit"}
    fake_web.BookOrbitAudioSourceAdapter.assert_called_once()


def test_get_searchable_audiobooks_fallback_filters_bookorbit_when_disabled(monkeypatch):
    monkeypatch.setenv("BOOKORBIT_AUDIO_ENABLED", "false")

    abs_hit = AudioResult(source="ABS", source_id="abs-1", title="Dune")
    fake_abs_adapter = MagicMock()
    fake_abs_adapter.search.return_value = [abs_hit]
    fake_bo_adapter = MagicMock()
    fake_bo_adapter.search.return_value = [AudioResult(source="BookOrbit", source_id="bo-1", title="Dune")]

    def _boom():
        raise RuntimeError("no user scope")

    fake_web = SimpleNamespace(
        _scan_user_clients=_boom,
        _acting_user_may_use_global_config=lambda: True,
        container=SimpleNamespace(
            audio_source_adapters=lambda: {"ABS": fake_abs_adapter, "BookOrbit": fake_bo_adapter},
        ),
        AudioResult=AudioResult,
        logger=MagicMock(),
    )

    with patch.object(suggestions_audio_catalog, "_web_server", return_value=fake_web):
        results = suggestions_audio_catalog.get_searchable_audiobooks("Dune")

    assert [r.source for r in results] == ["ABS"]
    fake_bo_adapter.search.assert_not_called()


def test_sync_manager_active_audio_source_adapters_excludes_bookorbit(monkeypatch):
    mgr = SyncManager.__new__(SyncManager)
    mgr.data_dir = Path(tempfile.gettempdir())
    mgr.audio_source_adapters = {"ABS": MagicMock(), "BookOrbit": MagicMock()}

    monkeypatch.setenv("BOOKORBIT_AUDIO_ENABLED", "false")
    with patch.object(SyncManager, "active_client_bundle", new=None):
        assert list(mgr.active_audio_source_adapters.keys()) == ["ABS"]

    bundle = SimpleNamespace(abs_client=MagicMock(), booklore_client=None, bookorbit_client=MagicMock())
    with patch.object(SyncManager, "active_client_bundle", new=bundle):
        assert list(mgr.active_audio_source_adapters.keys()) == ["ABS"]

    monkeypatch.setenv("BOOKORBIT_AUDIO_ENABLED", "true")
    with patch.object(SyncManager, "active_client_bundle", new=bundle):
        assert set(mgr.active_audio_source_adapters.keys()) == {"ABS", "BookOrbit"}


def test_shelf_watch_listening_watch_skips_when_bookorbit_audio_disabled(monkeypatch):
    monkeypatch.setenv("BOOKORBIT_AUDIO_ENABLED", "false")
    monkeypatch.setenv("BOOKORBIT_READING_WATCH_ENABLED", "true")

    svc = ShelfWatchService.__new__(ShelfWatchService)
    svc._source_name = "BookOrbit"
    client = MagicMock()
    client.is_configured.return_value = True
    client.list_continue_listening_books.return_value = [{"id": 10, "editionEbookIds": [20]}]

    assert svc._process_listening_watch(user_id=1, active_client=client) == 0
    client.list_continue_listening_books.assert_not_called()


@pytest.mark.parametrize("value, expected_calls", [("false", 0), ("true", 1)])
def test_shelf_watch_same_entry_audio_match_respects_toggle(monkeypatch, value, expected_calls):
    monkeypatch.setenv("BOOKORBIT_AUDIO_ENABLED", value)

    svc = ShelfWatchService.__new__(ShelfWatchService)
    svc._source_name = "BookOrbit"
    client = MagicMock()
    client.get_audiobook_info.return_value = {"tracks": [{"id": 1}], "duration_seconds": 60}

    match = svc._same_entry_audio_match({"title": "Book"}, "42", client)

    assert client.get_audiobook_info.call_count == expected_calls
    assert (match is None) == (expected_calls == 0)


def test_kosync_bookorbit_edition_audio_candidate_skipped_when_disabled(monkeypatch):
    from src.api import kosync_server

    monkeypatch.setenv("BOOKORBIT_AUDIO_ENABLED", "false")
    with patch.object(kosync_server, "_discovery_client") as mock_client:
        result = kosync_server._bookorbit_edition_audio_candidate(
            "book.epub", ebook_identity=("BookOrbit", "42"),
        )
    assert result is None
    mock_client.assert_not_called()


def test_acquisition_library_search_skips_bookorbit_audiobooks_when_disabled(monkeypatch):
    monkeypatch.setenv("BOOKORBIT_AUDIO_ENABLED", "false")

    abs_client = MagicMock()
    abs_client.is_configured.return_value = True
    bo_client = MagicMock()
    bo_client.is_configured.return_value = True

    abs_hit = AudioResult(source="ABS", source_id="abs-1", title="Dune")
    fake_abs_adapter = MagicMock()
    fake_abs_adapter.catalog_incomplete = False
    fake_abs_adapter.search.return_value = [abs_hit]

    clients = SimpleNamespace(abs_client=abs_client, booklore_client=None, bookorbit_client=bo_client)
    with patch("src.services.acquisition_library_catalog.ABSAudioSourceAdapter", return_value=fake_abs_adapter), \
         patch("src.services.acquisition_library_catalog.BookOrbitAudioSourceAdapter") as mock_bo_adapter:
        candidates, errors = search_reader_library(clients, "audiobook", "Dune")

    assert [c["source"] for c in candidates] == ["ABS"]
    assert errors == {}
    mock_bo_adapter.assert_not_called()


def test_audio_bookmark_sync_skips_bookorbit_when_disabled(monkeypatch):
    monkeypatch.setenv("BOOKORBIT_AUDIO_ENABLED", "false")
    sync = AudioBookmarkSync(MagicMock(), MagicMock(), MagicMock())
    creds = {"BOOKORBIT_AUDIO_BOOKMARK_TO_EBOOK": "true"}
    with patch("src.services.audio_bookmark_sync.BookOrbitClient") as mock_bo:
        assert sync.sync_user(1, creds) is False
    mock_bo.assert_not_called()


def test_highlight_audio_bookmark_export_excludes_bookorbit_when_disabled(monkeypatch):
    monkeypatch.setenv("BOOKORBIT_AUDIO_ENABLED", "false")
    sync = HighlightAudioBookmarkSync(MagicMock(), MagicMock(), MagicMock())
    creds = {"EBOOK_HIGHLIGHT_TO_AUDIO_BOOKMARK": "true"}

    bo_client = MagicMock()
    bo_client.is_configured.return_value = True
    abs_client = MagicMock()
    abs_client.is_configured.return_value = True
    gr_client = MagicMock()
    gr_client.is_configured.return_value = False

    with patch("src.services.highlight_audio_bookmark_sync.BookOrbitClient", return_value=bo_client), \
         patch("src.services.highlight_audio_bookmark_sync.ABSClient", return_value=abs_client), \
         patch("src.services.highlight_audio_bookmark_sync.BookloreClient", return_value=gr_client), \
         patch("src.services.highlight_audio_bookmark_sync.candidate_audio_books", return_value=[]) as mock_cand:
        assert sync.sync_user(1, creds) is False

    mock_cand.assert_called_once()
    assert mock_cand.call_args[0][2] == ("abs",)


def test_settings_form_renders_and_saves_bookorbit_audio_enabled_live(monkeypatch):
    temp_dir = tempfile.mkdtemp()
    monkeypatch.setenv("DATA_DIR", temp_dir)
    monkeypatch.setenv("TEMPLATE_DIR", str(Path(__file__).parent.parent / "templates"))
    monkeypatch.setenv("STATIC_DIR", str(Path(__file__).parent.parent / "static"))
    monkeypatch.delenv("BOOKORBIT_AUDIO_ENABLED", raising=False)

    store = {"SYNC_PERIOD_MINS": "5", "DATA_DIR": temp_dir, "BOOKORBIT_AUDIO_ENABLED": "true"}
    db = MagicMock()
    db.get_all_settings.side_effect = lambda: dict(store)
    db.set_setting.side_effect = store.__setitem__

    class _Container:
        def database_service(self): return db
        def sync_manager(self): return MagicMock()
        def booklore_client(self): return MagicMock()
        def sync_clients(self): return {}
        def data_dir(self): return Path(temp_dir)
        def books_dir(self): return Path(temp_dir)
        def epub_cache_dir(self): return Path(temp_dir) / "epub_cache"
        def __getattr__(self, _name): return MagicMock

    import src.db.migration_utils
    orig_init_db = src.db.migration_utils.initialize_database
    src.db.migration_utils.initialize_database = lambda _data_dir: db
    try:
        from src.web_server import create_app

        app, _ = create_app(test_container=_Container())
        app.config["TESTING"] = True
        client = app.test_client()

        html = client.get("/settings").get_data(as_text=True)
        assert 'id="bookorbit_audio_enabled"' in html
        checkbox = html.split('name="BOOKORBIT_AUDIO_ENABLED"', 1)[1].split(">", 1)[0]
        assert "checked" in checkbox

        resp = client.post("/settings", data={
            "SYNC_PERIOD_MINS": "5",
            "DATA_DIR": temp_dir,
            "ABS_ENABLED": "on",
            "INSTANT_SYNC_ENABLED": "on",
        })
        assert resp.status_code == 302
        assert store["BOOKORBIT_AUDIO_ENABLED"] == "false"
        assert os.environ["BOOKORBIT_AUDIO_ENABLED"] == "false"

        html_off = client.get("/settings").get_data(as_text=True)
        checkbox_off = html_off.split('name="BOOKORBIT_AUDIO_ENABLED"', 1)[1].split(">", 1)[0]
        assert "checked" not in checkbox_off
    finally:
        src.db.migration_utils.initialize_database = orig_init_db
        import shutil
        shutil.rmtree(temp_dir, ignore_errors=True)


@pytest.mark.parametrize("value, expected", [("false", False), ("true", True), ("on", True)])
def test_sync_client_supports_book_follows_toggle_live(monkeypatch, value, expected):
    """The global cycle keeps clients built at startup, so the per-book filter must apply the toggle."""
    monkeypatch.setenv("BOOKORBIT_AUDIO_ENABLED", value)
    client = _make_audio_sync_client()
    assert client.supports_book(SimpleNamespace(audio_source="BookOrbit")) is expected


def test_new_bookorbit_audio_mappings_refused_when_disabled(monkeypatch):
    from src.services.book_mapping_service import BookMappingService, new_bookorbit_audio_blocked

    monkeypatch.setenv("BOOKORBIT_AUDIO_ENABLED", "false")
    assert new_bookorbit_audio_blocked("BookOrbit", None) is True
    assert new_bookorbit_audio_blocked("BookOrbit", object()) is False  # existing mappings stay editable
    assert new_bookorbit_audio_blocked("ABS", None) is False

    db = MagicMock()
    db.get_book.return_value = None
    db.get_book_by_audio_source.return_value = None
    service = BookMappingService(db, None, MagicMock(), None, {})
    assert service.create_audio_mapping_from_match(
        audio_source="BookOrbit", audio_source_id="7", audio_title="Book",
        ebook_filename="Book.epub", kosync_doc_id="hash",
    ) is None
    assert BookMappingService.create_audio_only_mapping(
        db, bridge_key="bookorbit:7", audio_source="BookOrbit", audio_source_id="7",
        title="Book", default_cover="",
    ) is None
    db.save_book.assert_not_called()
    db.create_book_with_kosync_claim.assert_not_called()

    monkeypatch.setenv("BOOKORBIT_AUDIO_ENABLED", "true")
    assert new_bookorbit_audio_blocked("BookOrbit", None) is False


def test_acquisition_refuses_pairing_a_bookorbit_audiobook_when_disabled(monkeypatch):
    from src.services.acquisition_service import AcquisitionService
    from src.services.book_mapping_service import BOOKORBIT_AUDIO_OFF_MESSAGE

    monkeypatch.setenv("BOOKORBIT_AUDIO_ENABLED", "false")
    svc = AcquisitionService.__new__(AcquisitionService)
    svc._audio_book = lambda *_a: None
    svc._ebook_book = lambda *_a: None
    svc._abs_copy_of = lambda *_a: None
    svc.book_mapping_service = MagicMock()

    abs_id, reason = svc._pair_books(1, ("BookOrbit", "7"), ("BookOrbit", "8", "Book.epub"), "Book", MagicMock())

    assert (abs_id, reason) == (None, BOOKORBIT_AUDIO_OFF_MESSAGE)
    svc.book_mapping_service.create_audio_mapping_from_match.assert_not_called()


@pytest.mark.parametrize("value, expected", [("false", 0), ("true", 1)])
def test_audio_repoint_offers_no_bookorbit_targets_when_disabled(monkeypatch, value, expected):
    from src.services.audio_repoint_service import AudioRepointService

    monkeypatch.setenv("BOOKORBIT_AUDIO_ENABLED", value)
    svc = AudioRepointService.__new__(AudioRepointService)
    svc.bookorbit_client = MagicMock()
    svc.bookorbit_client.is_configured.return_value = True
    svc.bookorbit_client._info_offers_kind = lambda info, kind: True
    svc.bookorbit_client.get_all_books.return_value = [{"id": 7, "title": "Book"}]

    assert len(svc._audiobook_catalog()) == expected
