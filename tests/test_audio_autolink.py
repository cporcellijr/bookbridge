"""Audio auto-link (#698): a reader's unmapped audiobook gets an audio-only mapping."""

import os
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from src.db.database_service import DatabaseService
from src.db.models import PendingSuggestion
from src.services.shelf_watch_service import ShelfWatchService
from src.sync_manager import SyncManager
from src.utils.user_context import (
    reset_current_user_credentials, reset_current_user_id,
    set_current_user_credentials, set_current_user_id,
)

ABS_ID = "item-1"


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("SUGGESTIONS_ENABLED", "true")
    monkeypatch.setenv("AUDIO_AUTOLINK_ENABLED", "false")
    monkeypatch.setenv("ABS_LIBRARY_ID", "")
    db = DatabaseService(str(tmp_path / "autolink.db"))
    alice = db.create_user("alice", "pw", role="user")
    bob = db.create_user("bob", "pw", role="user")
    abs_client = MagicMock()
    abs_client.get_item_details.return_value = {
        "libraryId": "lib-1",
        "media": {"duration": 1000.0, "metadata": {"title": "Lonely Audiobook", "authorName": "A. Writer"}},
    }
    abs_client.get_ebook_files.return_value = []
    abs_client.search_ebooks.return_value = []
    abs_client.get_progress.return_value = {"progress": 0.05, "currentTime": 50.0, "duration": 1000.0}
    manager = SyncManager(abs_client=abs_client, database_service=db, sync_clients={}, data_dir=tmp_path,
                          books_dir=tmp_path / "books")
    (tmp_path / "books").mkdir()
    tokens = []

    def as_user(user, **creds):
        tokens.append((set_current_user_id(user.id), set_current_user_credentials(creds)))

    try:
        yield SimpleNamespace(db=db, alice=alice, bob=bob, manager=manager, abs=abs_client, as_user=as_user)
    finally:
        for uid, credentials in reversed(tokens):
            reset_current_user_credentials(credentials)
            reset_current_user_id(uid)
        db.db_manager.close()


def _cycle(env, progress, user=None):
    item = {"duration": 1000.0, "currentTime": 1000.0 * progress, "progress": progress}
    env.manager.check_for_suggestions({ABS_ID: item}, [])


def _mapped(env, user):
    book = env.db.get_book(ABS_ID)
    return book is not None and env.db.is_user_linked(user.id, ABS_ID)


@pytest.mark.parametrize("value", ["true", "on"])
def test_abs_cycle_creates_audio_only_mapping_when_no_ebook_found(env, value):
    env.as_user(env.alice, AUDIO_AUTOLINK_ENABLED=value)
    _cycle(env, 0.05)
    assert _mapped(env, env.alice)
    assert env.db.get_book(ABS_ID).sync_mode == "audiobook_only"


def test_abs_cycle_does_nothing_when_setting_off(env):
    env.as_user(env.alice, AUDIO_AUTOLINK_ENABLED="false")
    _cycle(env, 0.05)
    assert env.db.get_book(ABS_ID) is None


@pytest.mark.parametrize("progress", [0.005, 0.8])
def test_abs_cycle_respects_one_percent_floor_and_seventy_percent_cap(env, progress):
    env.as_user(env.alice, AUDIO_AUTOLINK_ENABLED="on")
    _cycle(env, progress)
    assert env.db.get_book(ABS_ID) is None


def test_abs_cycle_respects_an_existing_dismissed_suggestion(env):
    env.as_user(env.alice, AUDIO_AUTOLINK_ENABLED="on")
    env.db.save_pending_suggestion(PendingSuggestion(source_id=ABS_ID, title="x", matches_json="[]"), user_id=env.alice.id)
    env.db.dismiss_suggestion(ABS_ID, user_id=env.alice.id)
    _cycle(env, 0.05)
    assert env.db.get_book(ABS_ID) is None


def test_abs_cycle_skips_items_outside_the_readers_library(env):
    env.as_user(env.alice, AUDIO_AUTOLINK_ENABLED="on", ABS_LIBRARY_ID="other-lib")
    _cycle(env, 0.05)
    assert env.db.get_book(ABS_ID) is None


def test_abs_cycle_with_ebook_hit_suggests_and_never_maps(env):
    env.as_user(env.alice, AUDIO_AUTOLINK_ENABLED="on")
    env.abs.get_ebook_files.return_value = [{"ext": "epub", "stream_url": "http://x"}]
    _cycle(env, 0.05)
    assert env.db.get_book(ABS_ID) is None
    assert env.db.suggestion_exists(ABS_ID, user_id=env.alice.id)


def test_abs_socket_path_creates_mapping_and_honours_one_percent_floor(env):
    env.as_user(env.alice, AUDIO_AUTOLINK_ENABLED="on")
    env.abs.get_progress.return_value = {"progress": 0.005}
    env.manager.queue_suggestion(ABS_ID, user_id=env.alice.id)
    assert env.db.get_book(ABS_ID) is None
    env.abs.get_progress.return_value = {"progress": 0.05}
    env.manager.queue_suggestion(ABS_ID, user_id=env.alice.id)
    assert _mapped(env, env.alice)


def test_removed_book_returns_only_after_one_more_percent(env):
    env.as_user(env.alice, AUDIO_AUTOLINK_ENABLED="on")
    env.db.record_audio_autolink_removal(env.alice.id, "ABS", ABS_ID, 0.30)
    _cycle(env, 0.305)
    assert env.db.get_book(ABS_ID) is None
    _cycle(env, 0.315)
    assert _mapped(env, env.alice)
    assert env.db.get_audio_autolink_removal(env.alice.id, "ABS", ABS_ID) is None


def test_second_reader_is_linked_to_the_shared_book_without_touching_it(env):
    env.as_user(env.alice, AUDIO_AUTOLINK_ENABLED="on")
    _cycle(env, 0.05)
    before = env.db.get_book(ABS_ID).audio_title
    env.as_user(env.bob, AUDIO_AUTOLINK_ENABLED="on")
    env.abs.get_item_details.reset_mock()
    _cycle(env, 0.06)
    assert env.db.is_user_linked(env.bob.id, ABS_ID)
    assert env.db.get_book(ABS_ID).audio_title == before
    assert env.db.is_user_linked(env.alice.id, ABS_ID)


def test_regular_user_never_inherits_the_admin_setting(env, monkeypatch):
    monkeypatch.setenv("AUDIO_AUTOLINK_ENABLED", "true")
    from src.utils.user_config import _ALLOW_GLOBAL_FALLBACK_KEY, user_setting
    env.as_user(env.bob, **{_ALLOW_GLOBAL_FALLBACK_KEY: False})
    assert user_setting("AUDIO_AUTOLINK_ENABLED", "false") == "false"
    _cycle(env, 0.05)
    assert env.db.get_book(ABS_ID) is None


# ---- BookOrbit ----

ORBIT_ID = "5114"


@pytest.fixture
def orbit(tmp_path, monkeypatch):
    monkeypatch.setenv("BOOKORBIT_READING_WATCH_ENABLED", "false")
    monkeypatch.setenv("BOOKORBIT_SHELF_WATCH_RESCAN_HOURS", "24")
    db = DatabaseService(str(tmp_path / "orbit.db"))
    user = db.create_user("alice", "pw", role="user")
    client = MagicMock()
    client.is_configured.return_value = True
    client.discovery_library_ids.return_value = set()
    client.get_audiobook_progress.return_value = {"pct": 0.05}
    client.list_continue_listening_books.return_value = [
        {"id": 5114, "title": "Audio Title", "language": "", "editionEbookIds": []}]
    scanner = MagicMock()
    scanner._build_ebook_candidate_pool.return_value = [{"title": "Some Ebook"}]
    # The real scanner returns None when nothing matched (suggestions_service._scan_single_audiobook).
    scanner._scan_single_audiobook.return_value = None
    scanner.get_searchable_ebooks.return_value = []
    scanner._prepare_candidate_pool.return_value = []
    client.get_book_by_id.return_value = {"authors": "A. Writer"}
    mapping = MagicMock()
    watch = ShelfWatchService(booklore_client=client, database_service=db, book_mapping_service=mapping,
                              suggestions_service_factory=lambda: scanner,
                              source_name="BookOrbit", env_prefix="BOOKORBIT")
    credentials = {"AUDIO_AUTOLINK_ENABLED": "on"}
    token = set_current_user_credentials(credentials)
    try:
        yield SimpleNamespace(db=db, user=user, client=client, scanner=scanner, mapping=mapping,
                              watch=watch, credentials=credentials)
    finally:
        reset_current_user_credentials(token)
        db.db_manager.close()


def _run(orbit):
    return orbit.watch._process_listening_watch(user_id=orbit.user.id, active_client=orbit.client)


@pytest.mark.parametrize("value", ["true", "on"])
def test_bookorbit_no_editions_no_ebook_creates_audio_only_mapping(orbit, value):
    orbit.credentials["AUDIO_AUTOLINK_ENABLED"] = value
    assert _run(orbit) == 1
    book = orbit.db.get_book(f"bookorbit:{ORBIT_ID}")
    assert (book.audio_source, book.sync_mode) == ("BookOrbit", "audiobook_only")
    assert orbit.db.is_user_linked(orbit.user.id, book.abs_id)


def test_bookorbit_autolink_off_changes_nothing(orbit):
    orbit.credentials["AUDIO_AUTOLINK_ENABLED"] = "false"
    assert _run(orbit) == 0
    assert orbit.db.get_book(f"bookorbit:{ORBIT_ID}") is None
    orbit.client.get_audiobook_progress.assert_not_called()


def test_bookorbit_scanner_match_creates_nothing_and_throttles(orbit, caplog):
    orbit.scanner._scan_single_audiobook.return_value = {"matches": [{"filename": "a.epub"}]}
    with caplog.at_level("INFO"):
        assert _run(orbit) == 0
        assert _run(orbit) == 0
    assert orbit.db.get_book(f"bookorbit:{ORBIT_ID}") is None
    assert orbit.scanner._scan_single_audiobook.call_count == 1
    assert "🎧 Audio auto-link: 'Audio Title' (bookorbit:5114) has an ebook candidate; left for Discover" in caplog.text


def test_bookorbit_progress_floor_cap_and_removal_marker(orbit):
    orbit.client.get_audiobook_progress.return_value = {"pct": 0.005}
    assert _run(orbit) == 0
    orbit.db.record_audio_autolink_removal(orbit.user.id, "BookOrbit", ORBIT_ID, 0.30)
    orbit.client.get_audiobook_progress.return_value = {"pct": 0.305}
    assert _run(orbit) == 0
    orbit.client.get_audiobook_progress.return_value = {"pct": 0.315}
    assert _run(orbit) == 1


def test_bookorbit_one_edition_keeps_the_edition_path_and_needs_the_reading_watch_toggle(orbit, monkeypatch):
    orbit.client.list_continue_listening_books.return_value = [
        {"id": 5114, "title": "Audio Title", "language": "", "editionEbookIds": ["2348"]}]
    orbit.client._enrich_ebook.return_value = {"id": "2348", "title": "E", "fileName": "a.epub", "language": ""}
    assert _run(orbit) == 0
    orbit.mapping.create_audio_mapping_from_match.assert_not_called()
    assert orbit.db.get_book(f"bookorbit:{ORBIT_ID}") is None

    monkeypatch.setenv("BOOKORBIT_READING_WATCH_ENABLED", "true")
    orbit.mapping.create_audio_mapping_from_match.return_value = MagicMock()
    assert _run(orbit) == 1
    orbit.mapping.create_audio_mapping_from_match.assert_called_once()
    assert orbit.db.get_book(f"bookorbit:{ORBIT_ID}") is None


def test_removing_an_audiobook_records_the_readers_fraction(env):
    from src.db.models import State
    from src.web import book_access

    env.as_user(env.alice, AUDIO_AUTOLINK_ENABLED="on")
    _cycle(env, 0.05)
    book = env.db.get_book(ABS_ID)
    env.db.save_state(State(abs_id=ABS_ID, client_name="abs", user_id=env.alice.id, percentage=0.42))
    web = SimpleNamespace(database_service=env.db, manager=MagicMock(), cleanup_mapping_resources=MagicMock())
    with patch.object(book_access, "_web_server", return_value=web):
        book_access._delete_or_unlink_book(env.alice, ABS_ID, book)
    marker = env.db.get_audio_autolink_removal(env.alice.id, "ABS", ABS_ID)
    assert marker.progress_fraction_at_removal == pytest.approx(0.42)
    _cycle(env, 0.425)
    assert env.db.get_book(ABS_ID) is None


def test_migration_applies_base_to_head_on_a_fresh_sqlite(tmp_path):
    import sqlalchemy as sa
    from alembic import command
    from alembic.config import Config

    root = Path(__file__).resolve().parents[1]
    url = f"sqlite:///{(tmp_path / 'fresh.db').as_posix()}"
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "alembic"))
    cfg.set_main_option("sqlalchemy.url", url)
    with patch.dict(os.environ, {"DATABASE_URL": url, "DB_PATH": str(tmp_path / "fresh.db")}):
        command.upgrade(cfg, "head")
    assert "audio_autolink_removals" in sa.inspect(sa.create_engine(url)).get_table_names()


def test_abs_cycle_does_not_refetch_an_item_the_reader_already_has(env):
    env.as_user(env.alice, AUDIO_AUTOLINK_ENABLED="on")
    _cycle(env, 0.05)
    env.abs.get_item_details.reset_mock()
    _cycle(env, 0.06)
    env.abs.get_item_details.assert_not_called()


def test_bookorbit_empty_shared_pool_searches_by_title(orbit, caplog):
    """Live 12-16: BookOrbit's ebook list has no file names, so the shared pool was always
    empty and every pass logged 'ebook candidate pool is empty; deferring' and linked nothing."""
    orbit.scanner._build_ebook_candidate_pool.return_value = []
    orbit.scanner._prepare_candidate_pool.side_effect = lambda found: found
    orbit.scanner.get_searchable_ebooks.side_effect = (
        lambda term: [{"title": "B ebook"}] if term == "B" else [])
    orbit.scanner._scan_single_audiobook.return_value = {"matches": [{"filename": "b.epub"}]}
    orbit.client.list_continue_listening_books.return_value = [
        {"id": 5114, "title": "A", "language": "", "editionEbookIds": []},
        {"id": 5115, "title": "B", "language": "", "editionEbookIds": []}]
    with caplog.at_level("INFO"):
        assert _run(orbit) == 1
    assert orbit.db.get_book(f"bookorbit:{ORBIT_ID}").sync_mode == "audiobook_only"
    assert orbit.db.get_book("bookorbit:5115") is None
    assert "'B' (bookorbit:5115) has an ebook candidate; left for Discover" in caplog.text
    assert "candidate pool is empty" not in caplog.text
    orbit.scanner._build_ebook_candidate_pool.assert_called_once()
    assert orbit.scanner._scan_single_audiobook.call_args.args[1] == [{"title": "B ebook"}]


def test_bookorbit_failed_title_search_defers_without_mapping_or_throttle(orbit):
    orbit.scanner._build_ebook_candidate_pool.return_value = []
    orbit.scanner.get_searchable_ebooks.side_effect = RuntimeError("search down")
    assert _run(orbit) == 0
    assert orbit.db.get_book(f"bookorbit:{ORBIT_ID}") is None
    assert orbit.db.get_shelf_watch_scan("bookorbit:audio-autolink:5114", user_id=orbit.user.id) is None
    orbit.scanner._scan_single_audiobook.assert_not_called()


def test_bookorbit_audiobook_without_a_title_defers_without_scan_or_mapping(orbit):
    orbit.client.list_continue_listening_books.return_value = [
        {"id": 5114, "title": "", "language": "", "editionEbookIds": []}]
    assert _run(orbit) == 0
    orbit.scanner._scan_single_audiobook.assert_not_called()
    assert orbit.db.get_book(f"bookorbit:{ORBIT_ID}") is None


def test_bookorbit_scanner_none_is_no_match_and_creates_the_mapping(orbit):
    """Live 12-16: the scanner's None (nothing matched) was read as a failure, so nothing was ever linked."""
    orbit.scanner._scan_single_audiobook.return_value = None
    assert _run(orbit) == 1
    assert orbit.db.get_book(f"bookorbit:{ORBIT_ID}").sync_mode == "audiobook_only"


def test_bookorbit_book_past_the_cap_is_throttled_but_one_under_the_floor_is_not(orbit):
    orbit.client.get_audiobook_progress.return_value = {"pct": 0.8}
    assert _run(orbit) == 0
    assert _run(orbit) == 0
    assert orbit.client.get_audiobook_progress.call_count == 1
    assert orbit.db.get_book(f"bookorbit:{ORBIT_ID}") is None
    assert orbit.db.get_shelf_watch_scan("bookorbit:audio-autolink:5114", user_id=orbit.user.id) is not None


def test_bookorbit_below_the_floor_is_not_throttled(orbit):
    orbit.client.get_audiobook_progress.return_value = {"pct": 0.002}
    _run(orbit)
    _run(orbit)
    assert orbit.client.get_audiobook_progress.call_count == 2


def test_bookorbit_scan_gets_the_cached_author(orbit):
    _run(orbit)
    ab = orbit.scanner._scan_single_audiobook.call_args.args[0]
    assert ab["audio_author"] == "A. Writer"
    orbit.client.get_book_by_id.assert_called_with("5114", allow_refresh=False)


def test_abs_item_without_audio_is_throttled_across_cycles(env):
    env.as_user(env.alice, AUDIO_AUTOLINK_ENABLED="on")
    env.abs.get_item_details.return_value = {"libraryId": "lib-1", "media": {"metadata": {"title": "Ebook Only"}}}
    _cycle(env, 0.05)
    _cycle(env, 0.06)
    assert env.abs.get_item_details.call_count == 1
    env.manager.queue_suggestion(ABS_ID, user_id=env.alice.id)
    assert env.abs.get_item_details.call_count == 1


def test_abs_item_outside_library_is_throttled_across_cycles(env):
    env.as_user(env.alice, AUDIO_AUTOLINK_ENABLED="on", ABS_LIBRARY_ID="other-lib")
    _cycle(env, 0.05)
    _cycle(env, 0.06)
    assert env.abs.get_item_details.call_count == 1


def test_abs_ebook_hit_with_suggestions_off_is_throttled_but_search_failure_is_not(env, monkeypatch):
    env.as_user(env.alice, AUDIO_AUTOLINK_ENABLED="on")
    monkeypatch.setenv("SUGGESTIONS_ENABLED", "false")
    env.abs.get_ebook_files.return_value = [{"ext": "epub", "stream_url": "http://x"}]
    _cycle(env, 0.05)
    _cycle(env, 0.06)
    assert env.abs.get_item_details.call_count == 1
    assert not env.db.suggestion_exists(ABS_ID, user_id=env.alice.id)


def test_abs_search_failure_is_retried_next_cycle(env):
    env.as_user(env.alice, AUDIO_AUTOLINK_ENABLED="on")
    env.abs.get_ebook_files.side_effect = RuntimeError("boom")
    _cycle(env, 0.05)
    _cycle(env, 0.06)
    assert env.abs.get_item_details.call_count == 2


def _tracker_registry(env):
    """Each reader gets their own Hardcover/Fable clients, as the user client registry does."""
    trackers = {}

    def get_clients(user_id):
        if user_id not in trackers:
            hardcover, fable = MagicMock(), MagicMock()
            hardcover.is_configured.return_value = fable.is_configured.return_value = True
            trackers[user_id] = {"Hardcover": hardcover, "Fable": fable}
        return SimpleNamespace(sync_clients=trackers[user_id])

    env.manager.user_client_registry = MagicMock(get_clients=MagicMock(side_effect=get_clients))
    global_hardcover = MagicMock()
    env.manager.sync_clients = {"Hardcover": global_hardcover}
    return trackers, global_hardcover


def test_abs_auto_link_matches_the_readers_own_trackers_once(env):
    """Live 12-16: an auto-linked audiobook never reached Hardcover, StoryGraph, Goodreads or Fable."""
    trackers, global_hardcover = _tracker_registry(env)
    env.as_user(env.alice, AUDIO_AUTOLINK_ENABLED="on")
    _cycle(env, 0.05)
    book = env.db.get_book(ABS_ID)
    trackers[env.alice.id]["Hardcover"]._automatch_hardcover.assert_called_once()
    assert trackers[env.alice.id]["Hardcover"]._automatch_hardcover.call_args.args[0].abs_id == ABS_ID
    trackers[env.alice.id]["Fable"]._automatch.assert_called_once()
    global_hardcover._automatch_hardcover.assert_not_called()
    _cycle(env, 0.06)
    trackers[env.alice.id]["Hardcover"]._automatch_hardcover.assert_called_once()
    assert book.sync_mode == "audiobook_only"


def test_abs_second_reader_claim_matches_their_trackers(env):
    trackers, _ = _tracker_registry(env)
    env.as_user(env.alice, AUDIO_AUTOLINK_ENABLED="on")
    _cycle(env, 0.05)
    env.as_user(env.bob, AUDIO_AUTOLINK_ENABLED="on")
    _cycle(env, 0.06)
    trackers[env.bob.id]["Hardcover"]._automatch_hardcover.assert_called_once()


def test_bookorbit_auto_link_matches_the_readers_trackers(orbit):
    assert _run(orbit) == 1
    orbit.mapping._automatch_progress_trackers.assert_called_once()
    call = orbit.mapping._automatch_progress_trackers.call_args
    assert call.args[0].abs_id == f"bookorbit:{ORBIT_ID}" and call.kwargs["user_id"] == orbit.user.id


def test_bookorbit_left_for_discover_does_not_match_trackers(orbit):
    orbit.scanner._scan_single_audiobook.return_value = {"matches": [{"filename": "a.epub"}]}
    assert _run(orbit) == 0
    orbit.mapping._automatch_progress_trackers.assert_not_called()
