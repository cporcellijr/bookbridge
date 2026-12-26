"""Issue #434 — the audio timestamp BookBridge writes must be the same number
leader selection decided on.

`_normalize_for_cross_format_comparison` (called from `_determine_leader`) already
resolves a non-audio leader's position onto the audio timeline and stores it on
`client_state.current["_normalized_ts"]` — that's the number leader selection and
the rollback veto compare against. Until this change, the dispatch loop threw that
number away: it converted `_normalized_ts` back into a text locator
(`_resolve_alignment_locator_from_abs_timestamp`) and each audio client
(ABS/BookLoreAudio/BookOrbitAudio) then re-derived a *different* timestamp from
that locator via `alignment_service.get_time_for_text(...)`. The round trip is a
pure conversion loss — it can only lose precision, never gain it — and issue #434
reports an audio position landing ~336s away from what the leader's own alignment
map says.

`UpdateProgressRequest.target_audio_ts` carries the leader's normalized timestamp
straight through to the three audio clients, which now prefer it over re-deriving
one from the locator. This file pins:

1. Each audio client writes `target_audio_ts` verbatim and skips
   `alignment_service.get_time_for_text` entirely when it is supplied.
2. `target_audio_ts=None` still uses the existing `get_time_for_text` path
   (back-compat when the audio client itself leads, or normalization didn't
   resolve a value).
3. The `percentage == 0.0` reset-to-start short-circuit still wins first.
4. ABS's backward-write guard still applies to the value actually written.
5. `sync_manager`'s dispatch loop only supplies `target_audio_ts` to an
   audio-only client (`get_supported_sync_types() == {'audiobook'}`) when a
   non-audio client is leading and normalization produced a value; it is None
   when the audio client itself leads.
"""

import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from src.db.models import Book
from src.sync_clients.abs_sync_client import ABSSyncClient
from src.sync_clients.booklore_audio_sync_client import BookLoreAudioSyncClient
from src.sync_clients.bookorbit_audio_sync_client import BookOrbitAudioSyncClient
from src.sync_clients.sync_client_interface import (
    LocatorResult,
    ServiceState,
    SyncResult,
    UpdateProgressRequest,
)
from src.sync_manager import SyncManager


# --------------------------------------------------------------------------
# 1-4: ABSSyncClient.update_progress
# --------------------------------------------------------------------------

def _abs_client_and_mocks():
    abs_client = MagicMock()
    transcriber = MagicMock()
    ebook_parser = MagicMock()
    alignment_service = MagicMock()
    client = ABSSyncClient(abs_client, transcriber, ebook_parser, alignment_service=alignment_service)
    return client, abs_client, transcriber, alignment_service


def test_abs_prefers_target_audio_ts_and_skips_alignment_lookup():
    """(1) target_audio_ts is written verbatim; get_time_for_text is never called."""
    client, abs_client, _transcriber, alignment_service = _abs_client_and_mocks()

    book = Book(abs_id="abs-1", ebook_filename="test.epub")
    book.transcript_file = "DB_MANAGED"
    book.duration = 1000.0

    abs_client.get_progress.return_value = {"currentTime": 50.0}
    abs_client.update_progress.return_value = {"success": True}

    request = UpdateProgressRequest(
        LocatorResult(percentage=0.3, match_index=999),
        txt="anchor text",
        target_audio_ts=333.0,
    )
    result = client.update_progress(book, request)

    alignment_service.get_time_for_text.assert_not_called()
    abs_client.update_progress.assert_called_once_with("abs-1", 333.0, 0)
    assert result.success is True
    assert result.location == 333.0


def test_abs_companion_reads_and_writes_the_readers_remote_item():
    client, transport, _, _ = _abs_client_and_mocks()
    client.database_service = MagicMock()
    client.user_id = 7
    client.database_service.resolve_companion_audio.return_value = 'remote-abs'
    book = Book(abs_id='bridge-book', audio_source='BookOrbit', ebook_filename='book.epub', duration=1000,
                transcript_file='DB_MANAGED')
    transport.get_progress.return_value = {'currentTime': 100.0}
    transport.update_progress.return_value = {'success': True}

    assert client.get_service_state(book, None).current['ts'] == 100.0
    result = client.update_progress(book, UpdateProgressRequest(
        LocatorResult(percentage=0.3), target_audio_ts=300.0,
    ))
    assert result.success
    assert {call.args for call in transport.get_progress.call_args_list} == {('remote-abs',)}
    transport.update_progress.assert_called_once_with('remote-abs', 300.0, 0)
    client.database_service.resolve_companion_audio.assert_called_with(7, book, 'ABS')
    client.database_service.resolve_companion_audio.return_value = None
    assert not client.supports_book(book)
    assert client.get_service_state(book, None) is None


def test_abs_back_compat_falls_back_to_alignment_lookup_when_no_target_audio_ts():
    """(2) target_audio_ts=None reproduces today's get_time_for_text path."""
    client, abs_client, _transcriber, alignment_service = _abs_client_and_mocks()

    book = Book(abs_id="abs-1", ebook_filename="test.epub")
    book.transcript_file = "DB_MANAGED"
    book.duration = 1000.0

    alignment_service.get_time_for_text.return_value = 250.0
    abs_client.get_progress.return_value = {"currentTime": 50.0}
    abs_client.update_progress.return_value = {"success": True}

    request = UpdateProgressRequest(
        LocatorResult(percentage=0.3, match_index=999),
        txt="anchor text",
        target_audio_ts=None,
    )
    result = client.update_progress(book, request)

    alignment_service.get_time_for_text.assert_called_once_with(
        "abs-1", "anchor text", char_offset_hint=999
    )
    abs_client.update_progress.assert_called_once_with("abs-1", 250.0, 0)
    assert result.success is True
    assert result.location == 250.0


def test_abs_percentage_zero_resets_to_start_even_with_target_audio_ts():
    """(3) The 0% short-circuit wins even when target_audio_ts is set and nonzero."""
    client, abs_client, _transcriber, alignment_service = _abs_client_and_mocks()

    book = Book(abs_id="abs-1", ebook_filename="test.epub")
    book.transcript_file = "DB_MANAGED"
    book.duration = 1000.0
    abs_client.update_progress.return_value = {"success": True}

    request = UpdateProgressRequest(
        LocatorResult(percentage=0.0),
        txt="whatever",
        target_audio_ts=500.0,
    )
    result = client.update_progress(book, request)

    alignment_service.get_time_for_text.assert_not_called()
    # 0% still routes through the rewind guard (get_progress) while winning over target_audio_ts
    abs_client.get_progress.assert_called_once_with('abs-1', strict=True)
    abs_client.update_progress.assert_called_once_with("abs-1", 0.0, 0)
    assert result.location == 0.0
    assert result.updated_state["pct"] == 0.0


def test_abs_backward_guard_fires_against_target_audio_ts():
    """(4) The backward-write guard still applies to a supplied target_audio_ts."""
    client, abs_client, _transcriber, alignment_service = _abs_client_and_mocks()

    book = Book(abs_id="abs-1", ebook_filename="test.epub")
    book.transcript_file = "DB_MANAGED"
    book.duration = 1000.0

    abs_client.get_progress.return_value = {"currentTime": 500.0}

    request = UpdateProgressRequest(
        LocatorResult(percentage=0.6, match_index=1200),
        txt="anchor text",
        target_audio_ts=400.0,  # behind the current ABS position of 500.0
    )
    result = client.update_progress(book, request)

    alignment_service.get_time_for_text.assert_not_called()
    abs_client.update_progress.assert_not_called()
    assert result.success is True
    assert result.skipped is True
    assert result.location == 500.0


# --------------------------------------------------------------------------
# 5: BookOrbitAudioSyncClient / BookLoreAudioSyncClient prefer target_audio_ts
# --------------------------------------------------------------------------

def _bookorbit_book(**overrides):
    b = MagicMock()
    values = dict(
        audio_source="BookOrbit", audio_source_id="5", abs_id="abs1",
        audio_provider_book_id=None, audio_duration=14400, duration=14400,
        transcript_file="DB_MANAGED",
    )
    values.update(overrides)
    for k, v in values.items():
        setattr(b, k, v)
    return b


def test_bookorbit_audio_prefers_target_audio_ts_and_skips_alignment_lookup():
    client_api = MagicMock()
    client_api.get_audiobook_info.return_value = {"primary_file_id": 11, "duration_seconds": 14400}
    client_api.update_audiobook_progress.return_value = True
    alignment_service = MagicMock()

    sc = BookOrbitAudioSyncClient(client_api, ebook_parser=None, alignment_service=alignment_service)
    req = UpdateProgressRequest(
        locator_result=LocatorResult(percentage=0.5, match_index=222),
        txt="anchor text",
        target_audio_ts=999.0,
    )
    res = sc.update_progress(_bookorbit_book(), req)

    alignment_service.get_time_for_text.assert_not_called()
    assert res.success is True
    assert res.location == pytest.approx(999.0)
    _, kwargs = client_api.update_audiobook_progress.call_args
    assert kwargs["position_seconds"] == pytest.approx(999.0)


def _booklore_book(**overrides):
    values = {
        "abs_id": "abs-1",
        "abs_title": "BookLore Audio Test",
        "audio_source": "BookLore",
        "audio_source_id": "bl-1",
        "audio_duration": 100.0,
        "duration": 100.0,
        "ebook_filename": "test.epub",
        "status": "active",
        "transcript_file": "DB_MANAGED",
    }
    values.update(overrides)
    return Book(**values)


def test_booklore_audio_prefers_target_audio_ts_and_skips_alignment_lookup():
    booklore_client = MagicMock()
    booklore_client.get_audiobook_info.return_value = {
        "bookFileId": 10157, "folderBased": False, "tracks": [],
    }
    booklore_client.update_audiobook_progress.return_value = True
    alignment_service = MagicMock()

    client = BookLoreAudioSyncClient(booklore_client, MagicMock(), alignment_service=alignment_service)
    req = UpdateProgressRequest(
        locator_result=LocatorResult(percentage=0.5, match_index=222),
        txt="anchor text",
        target_audio_ts=77.0,
    )
    res = client.update_progress(_booklore_book(), req)

    alignment_service.get_time_for_text.assert_not_called()
    assert res.success is True
    assert res.location == pytest.approx(77.0)


# --------------------------------------------------------------------------
# 6: sync_manager's dispatch loop supplies target_audio_ts
# --------------------------------------------------------------------------

def _state(current: dict, previous_pct: float = 0.0, delta: float = 0.0,
           threshold: float = 0.01) -> ServiceState:
    return ServiceState(
        current=current,
        previous_pct=previous_pct,
        delta=delta,
        threshold=threshold,
        is_configured=True,
        display=("X", "{prev:.2%}->{curr:.2%}"),
        value_formatter=lambda v: f"{v:.4%}",
        value_seconds_formatter=lambda v: f"{v:.2f}s",
    )


class _StubClient:
    """Minimal sync-client stand-in — just enough for the dispatch loop."""

    def __init__(self, supported_types):
        self._supported_types = supported_types
        self.update_progress = MagicMock(return_value=SyncResult(0.0, True, {"pct": 0.0}))
        # Only exercised by the fuzzy-text fallthrough test; every other test
        # mocks `_resolve_alignment_locator_from_abs_timestamp` to a real locator
        # and never reaches these.
        self.get_text_from_current_state = MagicMock(return_value="leader anchor text")
        # No exact leader position (#523), so the fuzzy-text fallthrough stays reachable.
        self.get_exact_locator = MagicMock(return_value=None)
        self.get_locator_from_text = MagicMock(
            return_value=LocatorResult(percentage=0.71, match_index=480, cfi="epubcfi(/6/4!/4/2:0)")
        )
        self.get_fallback_text = MagicMock(return_value=None)

    def get_supported_sync_types(self):
        return self._supported_types

    def can_be_leader(self):
        return True

    def is_configured(self):
        return True

    def supports_book(self, book):
        return True

    def fetch_bulk_state(self):
        return None


def _base_manager() -> SyncManager:
    """A SyncManager with just enough state for `_sync_cycle_internal` to run
    the dispatch loop for one targeted book, without touching a real service."""
    manager = SyncManager.__new__(SyncManager)
    manager.cross_format_deadband_seconds = 2.0
    manager.sync_delta_between_clients = 0.005
    manager.delta_chars_thresh = 2000
    manager._sync_cycle_ebook_cache = {}
    manager._sync_cycle_local_epub_cache = {}
    manager._storyteller_epub_ensure_attempted = set()
    manager._last_library_sync = 0
    manager.library_service = None
    manager.booklore_client = None
    manager.alignment_service = None
    manager._storygraph_cooldown = {}
    manager._storygraph_cooldown_lock = threading.Lock()
    manager._hardcover_cooldown = {}
    manager._hardcover_cooldown_lock = threading.Lock()
    manager._suggestion_in_flight = set()
    manager._suggestion_lock = threading.Lock()
    manager._job_queue = []
    manager._job_lock = threading.Lock()
    manager._sync_lock = threading.Lock()
    manager._pending_sync_lock = threading.Lock()
    manager._pending_sync_books = set()
    manager._replay_worker_running = False
    manager._job_thread = None
    manager._post_cycle_callbacks = []
    manager.user_client_registry = None

    manager.ebook_parser = MagicMock()
    manager.ebook_parser.extract_text_and_map.return_value = ("a" * 10000, [])
    manager.ebook_parser.locator_roundtrip_tolerance = 5
    manager._get_local_epub = lambda filename: Path(f"/tmp/{filename}")

    manager._promote_alignment_backed_book = MagicMock(return_value=False)
    manager._record_reading_movement = MagicMock()
    return manager


def _wire_database(manager, book):
    manager.database_service = MagicMock()
    manager.database_service.get_book.return_value = book
    manager.database_service.get_states_for_book.return_value = []
    manager.database_service.get_linked_abs_ids.return_value = {book.abs_id}
    manager.database_service.save_state = MagicMock()
    manager.database_service.save_book = MagicMock()


@pytest.mark.parametrize(("approved", "leader", "prior_rewind"), [
    (False, "ABS", False), (True, "ABS", False), (True, "KoSync", False),
    (True, "KoSync", True),
])
def test_434_sync_cycle_persists_rewind_intent_for_next_kosync_get(
    tmp_path, monkeypatch, caplog, approved, leader, prior_rewind,
):
    """A real cycle and SQLite round trip distinguish 62.72->62.37 drift from rewind."""
    import time
    from datetime import timedelta
    from flask import Flask, g
    from src.api import kosync_server
    from src.db.database_service import DatabaseService
    from src.db.models import KosyncDocument
    from src.sync_clients.kosync_sync_client import KoSyncSyncClient
    from src.utils.progress_metadata import get_kosync_approved_rewind_at, state_metadata_kwargs
    from src.utils.time_utils import utcnow
    from src.utils.user_context import set_current_user_id, reset_current_user_id

    db = DatabaseService(str(tmp_path / "rewind.db"))
    caplog.set_level("INFO", logger="src.api.kosync_server")
    reader = db.create_user("reader", "test-password", role="user")
    book = Book(abs_id="abs-434", abs_title="Issue 434", status="active",
                ebook_filename="book.epub", kosync_doc_id="a" * 32,
                transcript_file="DB_MANAGED", duration=57084)
    db.save_book(book)
    db.save_kosync_document(KosyncDocument(
        document_hash=book.kosync_doc_id, linked_abs_id=book.abs_id, filename="book.epub",
    ))
    db.upsert_user_kosync_progress(
        book.kosync_doc_id, 0.6272, progress="/body/DocFragment[1]/body/p[2].0",
        device="Readest (iOS)", device_id="readest", timestamp=utcnow() - timedelta(minutes=7),
        user_id=reader.id,
    )
    manager = _base_manager()
    _wire_database(manager, book)
    manager.database_service.save_state.side_effect = db.save_state
    manager._get_primary_audio_client_name = MagicMock(return_value="ABS")
    manager._determine_leader = MagicMock(return_value=(leader, 0.6237))
    manager._resolve_alignment_locator_from_abs_timestamp = MagicMock(
        return_value=(LocatorResult(percentage=0.6237, match_index=490094), "anchor"),
    )
    transport = MagicMock()
    transport.update_progress.return_value = True
    manager.ebook_parser.get_sentence_level_ko_xpath.return_value = "/body/DocFragment[1]/body/p[1].0"
    client = KoSyncSyncClient(transport, manager.ebook_parser)
    monkeypatch.setattr(client, "_generated_xpath_exists_in_epub", lambda *args: True)
    monkeypatch.setenv("KOSYNC_XPATH_ORDER_ENABLED", "false")
    manager.sync_clients = {"ABS": _StubClient({"audiobook"}), "KoSync": client}
    manager._fetch_states_parallel = MagicMock(return_value={
        "ABS": _state({"pct": 0.6237, "ts": 26917.63, "_approved_rewind": approved},
                      previous_pct=0.70, delta=500, threshold=60),
        "KoSync": _state({"pct": 0.6237 if leader == "KoSync" else 0.6272,
                          "xpath": "/body/DocFragment[1]/body/p[1].0",
                          "_normalized_ts": 26917.63, "_normalization_source": "xpath",
                          "_approved_rewind": approved}, previous_pct=0.6272),
    })
    if prior_rewind:
        # A second approved rewind must also retire device positions reported
        # after the first cutoff, rather than preserving that obsolete cutoff.
        manager._fetch_states_parallel.return_value["KoSync"].current[
            "kosync_approved_rewind_at"
        ] = time.time() - 20 * 60
    monkeypatch.setattr(kosync_server, "_database_service", db)
    monkeypatch.setattr(kosync_server, "_suppress_empty_progress_response", lambda *args: None)
    app = Flask(__name__)
    app.add_url_rule("/syncs/progress/<doc_id>", view_func=lambda doc_id:
                     kosync_server._respond_from_book_states(doc_id, book))

    @app.before_request
    def authenticate_reader():
        g.kosync_user_id = reader.id

    token = set_current_user_id(reader.id)
    try:
        before = time.time()
        manager.sync_cycle(target_abs_id=book.abs_id)
        assert transport.update_progress.call_count == (0 if leader == "KoSync" else 1)
        saved = db.get_state(book.abs_id, "kosync", user_id=reader.id)
        cutoff = get_kosync_approved_rewind_at(saved)
        assert (cutoff is not None) is approved
        if approved:
            assert cutoff >= before
        response = app.test_client().get(f"/syncs/progress/{book.kosync_doc_id}")
        assert response.status_code == 200
        assert response.json["percentage"] == (0.6237 if approved else 0.6272)
        if approved:
            assert "KOSync: Ignoring stale device position 62.72%" in caplog.text

        # The next ordinary read/write must carry the ORIGINAL cutoff, not renew it.
        transport.get_progress_with_metadata.return_value = (0.6237, saved.xpath, {})
        observed = client.get_service_state(book, saved)
        result = client.update_progress(book, UpdateProgressRequest(
            LocatorResult(percentage=0.6238), current_state=observed,
        ))
        from src.db.models import State
        db.save_state(State(abs_id=book.abs_id, client_name="kosync", percentage=0.6238,
                            xpath=saved.xpath, last_updated=time.time(),
                            **state_metadata_kwargs(result.updated_state)))
        assert get_kosync_approved_rewind_at(db.get_state(book.abs_id, "kosync")) == cutoff
    finally:
        reset_current_user_id(token)


def test_target_audio_ts_passed_to_audio_follower_when_text_client_leads():
    """When a TEXT client leads, the audio follower's request carries the
    leader's own `_normalized_ts` as `target_audio_ts`."""
    manager = _base_manager()

    abs_client = _StubClient({"audiobook"})
    kosync_client = _StubClient({"audiobook", "ebook"})
    manager.sync_clients = {"ABS": abs_client, "KoSync": kosync_client}
    manager._get_primary_audio_client_name = MagicMock(return_value="ABS")
    manager._determine_leader = MagicMock(return_value=("KoSync", 0.71))
    manager._resolve_alignment_locator_from_abs_timestamp = MagicMock(
        return_value=(
            LocatorResult(percentage=0.71, match_index=500, cfi="epubcfi(/6/4!/4/2:0)"),
            "anchor text",
        )
    )

    book = SimpleNamespace(
        abs_id="abs-1", abs_title="Normalized TS Test", status="active",
        duration=32385, transcript_file="DB_MANAGED",
        ebook_filename="book.epub", original_ebook_filename="book.epub",
        audio_source="ABS", sync_mode="audiobook",
    )
    _wire_database(manager, book)

    config = {
        "ABS": _state({"pct": 0.70, "ts": 23000.0}, previous_pct=0.70, delta=0.0, threshold=60.0),
        "KoSync": _state(
            {
                "pct": 0.71,
                "xpath": "/body/DocFragment[1]/body/p[1]/text().0",
                "_normalized_ts": 23052.9,
                "_normalization_source": "xpath",
            },
            previous_pct=0.68, delta=0.03, threshold=0.005,
        ),
    }
    manager._fetch_states_parallel = MagicMock(return_value=config)

    manager._sync_cycle_internal(target_abs_id="abs-1")

    abs_client.update_progress.assert_called_once()
    kosync_client.update_progress.assert_not_called()
    request = abs_client.update_progress.call_args[0][1]
    assert request.target_audio_ts == pytest.approx(23052.9)


def test_target_audio_ts_none_when_audio_client_leads():
    """When the audio client itself leads, no follower gets a direct
    target_audio_ts — even an audio-only follower (get_supported_sync_types()
    == {'audiobook'}) that would otherwise be eligible."""
    manager = _base_manager()

    abs_client = _StubClient({"audiobook"})
    audio_follower = _StubClient({"audiobook"})
    manager.sync_clients = {"ABS": abs_client, "BookLoreAudio": audio_follower}
    manager._get_primary_audio_client_name = MagicMock(return_value="ABS")
    manager._determine_leader = MagicMock(return_value=("ABS", 0.70))
    manager._resolve_alignment_locator_from_abs_timestamp = MagicMock(
        return_value=(
            LocatorResult(percentage=0.70, match_index=490, cfi="epubcfi(/6/4!/4/2:0)"),
            "anchor text",
        )
    )

    book = SimpleNamespace(
        abs_id="abs-1", abs_title="Normalized TS Test 2", status="active",
        duration=32385, transcript_file="DB_MANAGED",
        ebook_filename="book.epub", original_ebook_filename="book.epub",
        audio_source="ABS", sync_mode="audiobook",
    )
    _wire_database(manager, book)

    config = {
        # The leader's own state deliberately CARRIES a normalized position and a
        # high-confidence source. Without these the assertion below passes for the
        # wrong reason -- `_normalized_ts` would be absent and the result None no
        # matter what the guard did.
        "ABS": _state(
            {
                "pct": 0.70,
                "ts": 23000.0,
                "_normalized_ts": 23000.0,
                "_normalization_source": "xpath",
            },
            previous_pct=0.65, delta=5000.0, threshold=60.0,
        ),
        "BookLoreAudio": _state({"pct": 0.60, "ts": 20000.0}, previous_pct=0.60, delta=0.0, threshold=60.0),
    }
    manager._fetch_states_parallel = MagicMock(return_value=config)

    manager._sync_cycle_internal(target_abs_id="abs-1")

    audio_follower.update_progress.assert_called_once()
    request = audio_follower.update_progress.call_args[0][1]
    assert request.target_audio_ts is None


def test_companion_leads_and_updates_epub_when_primary_audio_is_offline():
    manager = _base_manager()
    reader = _StubClient({'audiobook', 'ebook'})
    manager.sync_clients = {'ABS': _StubClient({'audiobook'}),
                            'BookOrbitAudio': _StubClient({'audiobook'}), 'KoSync': reader}
    manager.sync_clients['ABS'].update_progress.return_value = SyncResult(success=False)
    book = Book(abs_id='abs-1', abs_title='Shared audio', status='active', duration=1000,
                transcript_file='DB_MANAGED', ebook_filename='book.epub', audio_source='ABS',
                sync_mode='audiobook')
    _wire_database(manager, book)
    manager.database_service.resolve_companion_audio.return_value = 'orbit-copy'
    manager._fetch_states_parallel = MagicMock(return_value={
        'BookOrbitAudio': _state({'pct': 0.7, 'ts': 700.0}, previous_pct=0.2, delta=500, threshold=60),
        'KoSync': _state({'pct': 0.2}, previous_pct=0.2),
    })
    locator = LocatorResult(percentage=0.7, match_index=7000, cfi='epubcfi(/6/4!/4/2:0)')
    manager._resolve_alignment_locator_from_abs_timestamp = MagicMock(return_value=(locator, 'anchor'))

    manager._sync_cycle_internal(target_abs_id=book.abs_id)

    assert manager._resolve_alignment_locator_from_abs_timestamp.call_args.args[1] == 700.0
    reader.update_progress.assert_called_once()
    assert reader.update_progress.call_args.args[1].locator_result.cfi == locator.cfi


def test_combined_audiobook_ebook_follower_gets_no_target_audio_ts():
    """The audio gate is exact set equality, not membership.

    Eight clients declare {'audiobook', 'ebook'} for combined mode. They write a
    locator/percentage rather than a timestamp, so none of them may receive
    `target_audio_ts` -- an `'audiobook' in ...` membership test would hand it to
    all of them. This pins the distinction with a combined-mode client in the
    FOLLOWER position, where `update_progress` is actually called."""
    manager = _base_manager()

    abs_client = _StubClient({"audiobook"})
    kosync_client = _StubClient({"audiobook", "ebook"})
    combined_follower = _StubClient({"audiobook", "ebook"})
    manager.sync_clients = {
        "ABS": abs_client,
        "KoSync": kosync_client,
        "BookOrbit": combined_follower,
    }
    manager._get_primary_audio_client_name = MagicMock(return_value="ABS")
    manager._determine_leader = MagicMock(return_value=("KoSync", 0.71))
    manager._resolve_alignment_locator_from_abs_timestamp = MagicMock(
        return_value=(
            LocatorResult(percentage=0.71, match_index=500, cfi="epubcfi(/6/4!/4/2:0)"),
            "anchor text",
        )
    )

    book = SimpleNamespace(
        abs_id="abs-1", abs_title="Combined Follower Test", status="active",
        duration=32385, transcript_file="DB_MANAGED",
        ebook_filename="book.epub", original_ebook_filename="book.epub",
        audio_source="ABS", sync_mode="audiobook",
    )
    _wire_database(manager, book)

    config = {
        "ABS": _state({"pct": 0.70, "ts": 23000.0}, previous_pct=0.70, delta=0.0, threshold=60.0),
        "KoSync": _state(
            {
                "pct": 0.71,
                "xpath": "/body/DocFragment[1]/body/p[1]/text().0",
                "_normalized_ts": 23052.9,
                "_normalization_source": "xpath",
            },
            previous_pct=0.68, delta=0.03, threshold=0.005,
        ),
        "BookOrbit": _state({"pct": 0.60}, previous_pct=0.60, delta=0.0, threshold=0.005),
    }
    manager._fetch_states_parallel = MagicMock(return_value=config)

    manager._sync_cycle_internal(target_abs_id="abs-1")

    # The audio-only client still gets it...
    abs_client.update_progress.assert_called_once()
    assert abs_client.update_progress.call_args[0][1].target_audio_ts == pytest.approx(23052.9)
    # ...and the combined-mode follower does not.
    combined_follower.update_progress.assert_called_once()
    assert combined_follower.update_progress.call_args[0][1].target_audio_ts is None


def test_target_audio_ts_withheld_when_the_locator_came_from_fuzzy_text():
    """The audio write must not diverge from the locator the ebook clients get.

    When `_resolve_alignment_locator_from_abs_timestamp` declines, the cycle
    falls through to `fuzzy_text`, which resolves the leader's text
    independently and lands at its own position. Writing `_normalized_ts` to
    ABS anyway would put the ebook clients at one position and the audio
    clients at another -- reintroducing, on the untrusted path, exactly the
    split this change exists to close."""
    manager = _base_manager()

    abs_client = _StubClient({"audiobook"})
    kosync_client = _StubClient({"audiobook", "ebook"})
    manager.sync_clients = {"ABS": abs_client, "KoSync": kosync_client}
    manager._get_primary_audio_client_name = MagicMock(return_value="ABS")
    manager._determine_leader = MagicMock(return_value=("KoSync", 0.71))
    # The alignment-direct path declines -> fuzzy text wins.
    manager._resolve_alignment_locator_from_abs_timestamp = MagicMock(return_value=(None, None))

    book = SimpleNamespace(
        abs_id="abs-1", abs_title="Fuzzy Text Fallthrough", status="active",
        duration=32385, transcript_file="DB_MANAGED",
        ebook_filename="book.epub", original_ebook_filename="book.epub",
        audio_source="ABS", sync_mode="audiobook",
    )
    _wire_database(manager, book)

    config = {
        "ABS": _state({"pct": 0.70, "ts": 23000.0}, previous_pct=0.70, delta=0.0, threshold=60.0),
        "KoSync": _state(
            {
                "pct": 0.71,
                "xpath": "/body/DocFragment[1]/body/p[1]/text().0",
                "_normalized_ts": 23052.9,
                "_normalization_source": "xpath",
            },
            previous_pct=0.68, delta=0.03, threshold=0.005,
        ),
    }
    manager._fetch_states_parallel = MagicMock(return_value=config)

    manager._sync_cycle_internal(target_abs_id="abs-1")

    # The locator really did come from the fuzzy-text path.
    kosync_client.get_locator_from_text.assert_called()
    abs_client.update_progress.assert_called_once()
    assert abs_client.update_progress.call_args[0][1].target_audio_ts is None


def test_target_audio_ts_withheld_when_normalization_fell_back_to_percentage():
    """A `_normalized_ts` derived from `pct * total_len` is not written to ABS.

    `_determine_leader` demotes `percent_fallback` candidates and
    `_should_skip_deadband_rollback` refuses to act on them; this keeps the
    direct write consistent with that, instead of being the one place a
    low-confidence normalization is written verbatim."""
    manager = _base_manager()

    abs_client = _StubClient({"audiobook"})
    kosync_client = _StubClient({"audiobook", "ebook"})
    manager.sync_clients = {"ABS": abs_client, "KoSync": kosync_client}
    manager._get_primary_audio_client_name = MagicMock(return_value="ABS")
    manager._determine_leader = MagicMock(return_value=("KoSync", 0.71))
    manager._resolve_alignment_locator_from_abs_timestamp = MagicMock(
        return_value=(
            LocatorResult(percentage=0.71, match_index=500, cfi="epubcfi(/6/4!/4/2:0)"),
            "anchor text",
        )
    )

    book = SimpleNamespace(
        abs_id="abs-1", abs_title="Percent Fallback Test", status="active",
        duration=32385, transcript_file="DB_MANAGED",
        ebook_filename="book.epub", original_ebook_filename="book.epub",
        audio_source="ABS", sync_mode="audiobook",
    )
    _wire_database(manager, book)

    config = {
        "ABS": _state({"pct": 0.70, "ts": 23000.0}, previous_pct=0.70, delta=0.0, threshold=60.0),
        "KoSync": _state(
            {
                "pct": 0.71,
                "_normalized_ts": 23052.9,
                "_normalization_source": "percent_fallback",
            },
            previous_pct=0.68, delta=0.03, threshold=0.005,
        ),
    }
    manager._fetch_states_parallel = MagicMock(return_value=config)

    manager._sync_cycle_internal(target_abs_id="abs-1")

    abs_client.update_progress.assert_called_once()
    assert abs_client.update_progress.call_args[0][1].target_audio_ts is None


def test_abs_honours_a_corroborated_rewind_backward_write():
    """A corroborated rewind must reach ABS (#215 / #391).

    ABS refuses any backward write by default, which is right for a stale position
    and wrong for a deliberate rewind: without this the rewind wins leader selection
    and is then silently dropped at the write, leaving the ebook side moved back and
    ABS still ahead — and the next cycle drags the reader forward again.
    """
    from src.sync_clients.abs_sync_client import ABSSyncClient

    client = ABSSyncClient.__new__(ABSSyncClient)
    client.abs_client = MagicMock()
    client.abs_client.get_progress.return_value = {"currentTime": 9000.0}
    client.transcriber = MagicMock()
    client.alignment_service = MagicMock()
    client._abs_to_percentage = MagicMock(return_value=0.20)
    client._update_abs_progress_with_offset = MagicMock(return_value=({"success": True}, 4000.0))

    book = SimpleNamespace(
        abs_id="abs-1", abs_title="Rewind Book", transcript_file="DB_MANAGED",
        duration=30000, ebook_filename="book.epub",
    )
    request = UpdateProgressRequest(
        LocatorResult(percentage=0.13, match_index=1000),
        "anchor text",
        target_audio_ts=4000.0,      # behind ABS's 9000s
        allow_rewind=True,
    )

    result = client.update_progress(book, request)

    assert getattr(result, "skipped", False) is not True, "the rewind must not be skipped"
    client._update_abs_progress_with_offset.assert_called_once()
    assert client._update_abs_progress_with_offset.call_args[0][1] == 4000.0


def test_abs_still_refuses_an_unapproved_backward_write():
    """The guard itself is unchanged for every other case."""
    from src.sync_clients.abs_sync_client import ABSSyncClient

    client = ABSSyncClient.__new__(ABSSyncClient)
    client.abs_client = MagicMock()
    client.abs_client.get_progress.return_value = {"currentTime": 9000.0}
    client.transcriber = MagicMock()
    client.alignment_service = MagicMock()
    client._abs_to_percentage = MagicMock(return_value=0.30)
    client._update_abs_progress_with_offset = MagicMock()

    book = SimpleNamespace(
        abs_id="abs-1", abs_title="Rewind Book", transcript_file="DB_MANAGED",
        duration=30000, ebook_filename="book.epub",
    )
    request = UpdateProgressRequest(
        LocatorResult(percentage=0.13, match_index=1000),
        "anchor text",
        target_audio_ts=4000.0,
        allow_rewind=False,
    )

    result = client.update_progress(book, request)

    assert result.skipped is True
    client._update_abs_progress_with_offset.assert_not_called()


def test_idle_retry_survives_a_tie_with_the_follower_that_took_the_write():
    """KoSync led and ABS took its write, but Grimmory's failed. Next idle cycle ABS
    ties KoSync on the audio timeline and the deadband hands it the lead: the retry
    must still reach Grimmory instead of being dropped as a different leader."""
    from src.db.models import State
    from src.sync_clients.sync_client_interface import LocatorResult

    manager = _base_manager()
    # Ebook clients also sync audiobook-mode books, as the real KoSync/Grimmory clients do.
    abs_c = _StubClient({"audiobook"})
    ko, bl = _StubClient({"audiobook", "ebook"}), _StubClient({"audiobook", "ebook"})
    manager.sync_clients = {"ABS": abs_c, "KoSync": ko, "BookLore": bl}
    manager._get_primary_audio_client_name = MagicMock(return_value="ABS")
    manager._normalize_for_cross_format_comparison = MagicMock(
        return_value={"ABS": 600.0, "KoSync": 600.0, "BookLore": 100.0})
    manager._resolve_alignment_locator_from_abs_timestamp = MagicMock(
        return_value=(LocatorResult(percentage=0.60, match_index=6000), "anchor"))
    manager._completion_propagation_enabled = MagicMock(return_value=False)
    manager._mark_koreader_complete = MagicMock()
    manager._mark_koreader_reading = MagicMock()
    book = SimpleNamespace(abs_id="b1", abs_title="Book", status="active", duration=1000.0,
                           transcript_file="DB_MANAGED", ebook_filename="b.epub",
                           original_ebook_filename="b.epub", audio_source=None, sync_mode="audiobook")
    _wire_database(manager, book)
    manager._fetch_states_parallel = MagicMock(return_value={
        "ABS": _state({"pct": 0.60, "ts": 600.0}, previous_pct=0.60, threshold=60.0),
        "KoSync": _state({"pct": 0.60, "xpath": "/x", "_normalized_ts": 600.0,
                          "_normalization_source": "xpath"}, previous_pct=0.60, threshold=0.005),
        "BookLore": _state({"pct": 0.10, "_normalized_ts": 100.0,
                            "_normalization_source": "cfi"}, previous_pct=0.10, threshold=0.005),
    })
    manager._write_retries = {(None, "b1"): {"spent": 0, "leader": "KoSync"}}
    manager.database_service.get_books_by_status.return_value = [book]
    manager.database_service.get_all_books.return_value = [book]
    manager._filter_books_for_current_user = lambda books, *a, **k: books
    states = [
        State(abs_id="b1", client_name="abs", percentage=0.6, timestamp=600.0, last_updated=1),
        State(abs_id="b1", client_name="kosync", percentage=0.6, last_updated=1),
        State(abs_id="b1", client_name="booklore", percentage=0.1, last_updated=1),
    ]
    manager.database_service.get_states_for_book.return_value = states
    manager.database_service.get_all_states.return_value = states

    manager._sync_cycle_internal()

    assert bl.update_progress.call_count == 1


@pytest.mark.parametrize("scenario", [
    "reread", "other_source", "no_locator", "unchanged_locator", "late_echo", "expired", "disabled",
    "no_reader_time", "no_first_time", "no_audio_time", "no_times", "equal_time", "out_of_order_recent",
    "older_than_audio", "expired_remote_time", "future_time", "invalid_time", "remapped",
    "audio_updated", "same_location_newer_stamp", "freshness_disabled", "many_replays",
    "aligned_then_old", "missing_then_old", "missing_then_fresh", "remap_aligned_away_back",
    "remap_old_watermark", "new_item_fresh", "echo_clock_blocks_old", "audio_clock_replay",
    "fresh_after_aligned", "unavailable_then_old", "unavailable_then_fresh",
])
def test_abs_reader_can_reread_after_two_independent_positions(monkeypatch, scenario):
    """The actual cycle needs two independently timed moves in the same reader item."""
    import time

    from src.db.models import State
    from src.services import observation_trail
    from src.sync_clients.abs_ebook_sync_client import ABSEbookSyncClient

    monkeypatch.setenv("SYNC_ABS_EBOOK", "true")
    monkeypatch.setenv("SYNC_TRUST_CORROBORATED_REWIND", "false" if scenario == "disabled" else "true")
    monkeypatch.setenv("SYNC_FRESHNESS_GUARDS", "false" if scenario == "freshness_disabled" else "true")
    monkeypatch.setenv("SYNC_OBSERVATION_TRAIL_SECONDS", "600")
    monkeypatch.setenv("SYNC_REWIND_CORROBORATION_COUNT", "2")
    manager = _base_manager()
    book = Book(abs_id=f"audio-719-{scenario}", abs_ebook_item_id="reader-719", abs_title="Reread",
                status="active", duration=10000, ebook_filename="reread.epub",
                audio_source="ABS", transcript_file="DB_MANAGED", sync_mode="audiobook")
    _wire_database(manager, book)
    saved = {client: State(abs_id=book.abs_id, client_name=client, percentage=.755,
                           timestamp=7550 if client == "abs" else None, last_updated=1)
             for client in ("abs", "absebook")}
    manager.database_service.get_states_for_book.side_effect = lambda _: list(saved.values())
    manager.database_service.save_state.side_effect = lambda state: saved.update({state.client_name: state})
    manager.ebook_parser.extract_text_and_map.return_value = (
        "a" * 10000, [{"href": "one.xhtml", "start": 0, "end": 10000}])
    manager.alignment_service = MagicMock()
    manager.alignment_service.get_time_for_text.side_effect = lambda *_, char_offset_hint: char_offset_hint
    manager._resolve_alignment_locator_from_abs_timestamp = lambda book, ts, *a, **kw: (
        LocatorResult(percentage=ts / 10000, match_index=int(ts),
                      cfi=f"epubcfi(/6/2!/4/2:{int(ts)})"), "anchor")
    manager.ebook_parser.resolve_cfi_to_index.side_effect = lambda _, cfi: int(cfi.split(":")[-1][:-1])
    transport = MagicMock()
    audio = ABSSyncClient(transport, MagicMock(), manager.ebook_parser,
                          alignment_service=manager.alignment_service)
    reader = ABSEbookSyncClient(transport, manager.ebook_parser)
    manager.sync_clients = {"ABS": audio, "ABSEbook": reader}
    stamp = int(time.time() * 1000) - 60000
    audio_stamp = stamp - (7200000 if scenario == "expired_remote_time" else 10000)
    payloads = {book.abs_id: {"currentTime": 7550, "duration": 10000,
                              "lastUpdate": None if scenario in ("no_audio_time", "no_times") else audio_stamp}}
    transport.get_progress_with_status.side_effect = lambda item: (
        (dict(payloads[item]), 200) if payloads.get(item) is not None else (None, 404)
    )
    transport.get_progress.side_effect = lambda item, strict=False: dict(payloads[item])

    server_clock = [stamp]

    def put_ebook(item, pct, locator):
        server_clock[0] += 100
        payloads[item] = {"ebookProgress": pct, "ebookLocation": locator, "lastUpdate": server_clock[0]}
        return True

    def put_audio(item, ts, elapsed):
        server_clock[0] += 100
        payloads[item].update(currentTime=ts, lastUpdate=server_clock[0])
        return {"success": True}

    transport.update_ebook_progress.side_effect = put_ebook
    transport.update_progress.side_effect = put_audio

    def reading(pct, reported_at, locator_pct=None, missing=False):
        if isinstance(reported_at, (int, float)):
            server_clock[0] = max(server_clock[0], reported_at)
        if locator_pct is None:
            locator_pct = pct
        location = "" if missing else {
            "href": "one.xhtml", "locations": {"progression": locator_pct, "totalProgression": pct}}
        payloads[book.abs_ebook_item_id] = {
            "ebookProgress": pct, "ebookLocation": location, "lastUpdate": reported_at,
        }
        manager.sync_cycle(target_abs_id=book.abs_id)

    first_stamp, second_stamp = stamp + 1000, stamp + 2000
    if scenario == "no_times":
        first_stamp = second_stamp = None
    elif scenario == "no_reader_time":
        second_stamp = None
    elif scenario == "no_first_time":
        first_stamp = None
    elif scenario == "equal_time":
        second_stamp = first_stamp
    elif scenario in ("out_of_order_recent", "many_replays"):
        first_stamp, second_stamp = second_stamp, first_stamp
    elif scenario == "older_than_audio":
        first_stamp, second_stamp = stamp - 30000, stamp - 20000
    elif scenario == "expired_remote_time":
        first_stamp, second_stamp = stamp - 3600000, stamp - 1800000
    elif scenario == "future_time":
        first_stamp, second_stamp = stamp + 120000, stamp + 130000
    elif scenario == "invalid_time":
        second_stamp = "not a timestamp"

    now = [time.time()]
    if scenario == "late_echo":
        # The book-to-audio map need not round-trip: the bridge's own write
        # can land materially behind the leader on the next read.
        manager._resolve_alignment_locator_from_abs_timestamp = lambda *a, **kw: (
            LocatorResult(percentage=.7197, match_index=7197, cfi="epubcfi(/6/2!/4/2:7197)"), "anchor")

    observation_trail.clear("ABSEbook", book.abs_id)
    try:
        # A watermark must survive an aligned no-delta cycle, a fetch that
        # cannot furnish a timestamp, and an intervening different mapping.
        if scenario in ("aligned_then_old", "fresh_after_aligned", "remap_old_watermark", "new_item_fresh"):
            original_item = book.abs_ebook_item_id
            reading(.755, stamp + 10000)
            if scenario in ("remap_old_watermark", "new_item_fresh"):
                book.abs_ebook_item_id = "other-reader-item"
                reading(.755, stamp + 11000)
                if scenario == "remap_old_watermark":
                    book.abs_ebook_item_id = original_item
            fresh = scenario in ("fresh_after_aligned", "new_item_fresh")
            reading(.7156, stamp + (12000 if fresh else 1000))
            assert payloads[book.abs_id]["currentTime"] == 7550
            reading(.7197, stamp + (14000 if fresh else 2000))
            assert payloads[book.abs_id]["currentTime"] == (7197 if fresh else 7550)
            return
        if scenario in ("missing_then_old", "missing_then_fresh", "unavailable_then_old", "unavailable_then_fresh"):
            reading(.7146, stamp + 10000)
            if scenario in ("unavailable_then_old", "unavailable_then_fresh"):
                payloads[book.abs_ebook_item_id] = None
                manager.sync_cycle(target_abs_id=book.abs_id)
            else:
                reading(.7136, None)
            fresh = scenario in ("missing_then_fresh", "unavailable_then_fresh")
            reading(.7156, stamp + (12000 if fresh else 1000))
            assert payloads[book.abs_id]["currentTime"] == 7550
            reading(.7197, stamp + (14000 if fresh else 2000))
            assert payloads[book.abs_id]["currentTime"] == (7197 if fresh else 7550)
            return
        if scenario == "remap_aligned_away_back":
            reading(.7156, stamp + 1000)
            original_item = book.abs_ebook_item_id
            book.abs_ebook_item_id = "other-reader-item"
            reading(.755, stamp + 1500)  # No progress delta on the intervening edition.
            book.abs_ebook_item_id = original_item
            reading(.7197, stamp + 2000)
            assert payloads[book.abs_id]["currentTime"] == 7550
            return
        if scenario == "echo_clock_blocks_old":
            reading(.7156, stamp + 1000)
            manager.sync_cycle(target_abs_id=book.abs_id)
            reflected_stamp = payloads[book.abs_ebook_item_id]["lastUpdate"]
            # A modified locator bearing the same service time as a confirmed
            # write-back is not a new independent reader report.
            reading(.7197, reflected_stamp)
            assert payloads[book.abs_id]["currentTime"] == 7550
            reading(.7207, stamp + 3000)
            assert payloads[book.abs_id]["currentTime"] == 7207
            return
        if scenario == "audio_clock_replay":
            reading(.755, stamp + 10000)
            payloads[book.abs_id]["lastUpdate"] = stamp + 11000
            manager.sync_cycle(target_abs_id=book.abs_id)
            # An older audio snapshot returns with unchanged raw position.
            payloads[book.abs_id]["lastUpdate"] = stamp - 10000
            reading(.7156, stamp + 12000)
            reading(.7197, stamp + 14000)
            assert payloads[book.abs_id]["currentTime"] == 7550
            return

        reading(.7156, first_stamp, missing=scenario == "no_locator")
        assert payloads[book.abs_id]["currentTime"] == 7550
        assert transport.update_ebook_progress.call_count == 1
        manager.sync_cycle(target_abs_id=book.abs_id)  # Bridge's own write isn't new evidence.
        if scenario == "other_source":
            # Genuine listening on the other item.
            payloads[book.abs_id].update(currentTime=7800, lastUpdate=stamp + 1500)
            manager.sync_cycle(target_abs_id=book.abs_id)
        elif scenario == "audio_updated":
            # Position didn't move enough to count, but the audio clock changed.
            payloads[book.abs_id]["lastUpdate"] = stamp + 500
        elif scenario == "remapped":
            book.abs_ebook_item_id = "reader-719-remapped"
        elif scenario == "same_location_newer_stamp":
            reading(.7156, stamp + 3000)
        elif scenario == "many_replays":
            reading(.7105, stamp + 500)
            assert payloads[book.abs_id]["currentTime"] == 7550
        elif scenario == "expired":
            monkeypatch.setattr(observation_trail, "time", SimpleNamespace(time=lambda: now[0]))
            now[0] += observation_trail.trail_ttl_seconds() + 1
        elif scenario == "late_echo":
            # A stale DB snapshot makes the reflected position look changed
            # even though its origin is an actual ebook write from the bridge.
            saved["absebook"].percentage = .755
            manager.sync_cycle(target_abs_id=book.abs_id)
            assert [round(o.pct, 4) for o in observation_trail.get_trail("ABSEbook", book.abs_id)] == [.7156]
        elif scenario == "reread":
            reading(.7156, first_stamp)  # Reopening the identical page isn't corroboration.
            assert payloads[book.abs_id]["currentTime"] == 7550

        reading(.7197, second_stamp, .7156 if scenario == "unchanged_locator" else .7197)
        if scenario == "reread":
            assert payloads[book.abs_id]["currentTime"] == pytest.approx(7197, abs=1)
            assert payloads[book.abs_ebook_item_id]["ebookProgress"] == .7197
            reading(.7207, stamp + 5000)
            assert payloads[book.abs_ebook_item_id]["ebookProgress"] == .7207
        else:
            assert payloads[book.abs_id]["currentTime"] == (7800 if scenario == "other_source" else 7550)
    finally:
        observation_trail.clear("ABSEbook", book.abs_id)
