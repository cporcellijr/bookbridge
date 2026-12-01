"""BookOrbit read-along mirror in a real sync cycle (independent review of 3024a49e).

With both formats on one BookOrbit entry and its read-along sync on, BookOrbit drives the
audio side. The bridge must record what that side reports on every cycle, including the
ones that write nothing, and must never write it, including on completion."""

import logging
from unittest.mock import Mock

import pytest

from src.api.bookorbit_client import BookOrbitClient
from src.db.models import Book, State
from tests.test_leader_normalized_ts_write import (
    _StubClient,
    _base_manager,
    _state,
    _wire_database,
)


@pytest.fixture
def mirror_cycle(monkeypatch):
    book = Book(
        abs_id="bookorbit:9000",
        status="active",
        audio_source="BookOrbit",
        sync_mode="audiobook",
        duration=10000.0,
        ebook_filename="synthetic.epub",
        transcript_file="DB_MANAGED",
    )
    manager = _base_manager()
    _wire_database(manager, book)
    transport = Mock()
    transport.get_read_aloud_sync.return_value = {"state": "enabled"}
    transport.read_aloud_sync_is_active = BookOrbitClient.read_aloud_sync_is_active
    audio = _StubClient({"audiobook"})
    ebook = _StubClient({"audiobook", "ebook"})
    for client in (audio, ebook):
        client.resolve_bookorbit_book_id = Mock(return_value=9000)
        client.client = transport
    reader = _StubClient({"audiobook", "ebook"})
    manager.sync_clients = {"BookOrbitAudio": audio, "BookOrbit": ebook, "KoSync": reader}
    manager._mark_koreader_complete = Mock()
    manager._mark_koreader_reading = Mock()
    manager._completion_propagation_enabled = Mock(return_value=False)
    manager._freshness_guards_enabled = Mock(return_value=True)
    monkeypatch.setenv("BOOKORBIT_READALONG_POLICY", "defer")
    return manager, book, audio, ebook, reader


@pytest.mark.parametrize("quiet_exit", ["within-threshold", "no-leader"])
def test_bookorbit_audio_observation_is_saved_when_no_write_is_needed(mirror_cycle, caplog, quiet_exit):
    manager, book, audio, ebook, reader = mirror_cycle
    if quiet_exit == "within-threshold":
        previous_audio, current_audio = 0.113, 0.117
        ebook_pct = reader_pct = current_audio
        expected_log = "Below threshold"
        manager._normalize_for_cross_format_comparison = Mock(return_value=None)
    else:
        previous_audio, current_audio = 0.0, 0.117
        ebook_pct, reader_pct = 0.120, 0.130
        expected_log = "No leader: no client moved"
        manager._normalize_for_cross_format_comparison = Mock(return_value={
            "BookOrbitAudio": 1170.0, "BookOrbit": 1170.0, "KoSync": 1170.0,
        })
    manager.database_service.get_states_for_book.return_value = [
        State(abs_id=book.abs_id, client_name=name.lower(), percentage=pct, last_updated=1.0)
        for name, pct in (("BookOrbitAudio", previous_audio), ("BookOrbit", ebook_pct), ("KoSync", reader_pct))
    ]
    manager._fetch_states_parallel = Mock(return_value={
        "BookOrbitAudio": _state(
            {"pct": current_audio, "ts": 1170.0},
            previous_pct=previous_audio, delta=(current_audio - previous_audio) * book.duration,
            threshold=60.0,
        ),
        "BookOrbit": _state({"pct": ebook_pct}, previous_pct=ebook_pct),
        "KoSync": _state({"pct": reader_pct}, previous_pct=reader_pct),
    })

    with caplog.at_level(logging.INFO, logger="src.sync_manager"):
        manager._sync_cycle_internal(target_abs_id=book.abs_id)

    assert expected_log in caplog.text
    for client in (audio, ebook, reader):
        client.update_progress.assert_not_called()
    saved = [
        float(call.args[0].percentage)
        for call in manager.database_service.save_state.call_args_list
        if call.args[0].client_name == "bookorbitaudio"
    ]
    assert saved == [current_audio]


def test_completion_finishes_the_audio_mirror_before_the_ebook(mirror_cycle):
    """Live 2026-11-30: BookOrbit's read-along sync does not move the audio when the ebook
    gets a bare 100%, so completion must write the mirror too. It goes first: its end can
    pull the ebook back to the narrated end, and the ebook's 100% must land last."""
    manager, book, audio, ebook, reader = mirror_cycle
    # Ebook first in the client order, so only the deliberate ordering puts the audio first.
    manager.sync_clients = {"BookOrbit": ebook, "BookOrbitAudio": audio, "KoSync": reader}
    order = []
    for name, client in (("BookOrbit", ebook), ("BookOrbitAudio", audio)):
        client.update_progress.side_effect = (
            lambda _book, request, _name=name, _ret=client.update_progress.return_value:
            (order.append((_name, request.locator_result.percentage)), _ret)[1]
        )
    manager._completion_propagation_enabled.return_value = True
    manager._normalize_for_cross_format_comparison = Mock(return_value=None)
    manager.database_service.get_states_for_book.return_value = [
        State(abs_id=book.abs_id, client_name="kosync", percentage=0.90, last_updated=1.0)
    ]
    manager._fetch_states_parallel = Mock(return_value={
        "BookOrbitAudio": _state({"pct": 0.29, "ts": 2900.0}, previous_pct=0.29, threshold=60.0),
        "BookOrbit": _state({"pct": 0.30}, previous_pct=0.30),
        "KoSync": _state({"pct": 1.0}, previous_pct=0.90, delta=0.10),
    })

    manager._sync_cycle_internal(target_abs_id=book.abs_id)

    assert order == [("BookOrbitAudio", 1.0), ("BookOrbit", 1.0)]
