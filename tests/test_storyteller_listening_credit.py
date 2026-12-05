"""Storyteller advances credit ABS listening time only for time that passed.

Crediting the whole forward move as listening time is wrong when ABS is far behind.
On the first sync after a book is mapped, Storyteller can be at 96% and ABS at the
start, and ABS then records a listening session as long as the book, dated that day.
"""

import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from src.sync_clients.sync_client_interface import LocatorResult, UpdateProgressRequest
from tests.test_abs_reading_checkpoints import abs_sync  # noqa: F401 (fixture)
from tests.test_leader_normalized_ts_write import (
    _base_manager,
    _state,
    _StubClient,
    _wire_database,
)

DURATION = 36000.0


def _cycle(monkeypatch, *, previous_pct, current_pct, seconds_ago, leader="Storyteller", setting=None):
    """Run one cycle where ``leader`` moves; return the ABS write request."""
    if setting is not None:
        monkeypatch.setenv("STORYTELLER_LISTENING_SESSIONS", setting)
    manager = _base_manager()
    abs_client = _StubClient({"audiobook"})
    leader_client = _StubClient({"audiobook", "ebook"})
    manager.sync_clients = {"ABS": abs_client, leader: leader_client}
    manager._get_primary_audio_client_name = MagicMock(return_value="ABS")
    manager._determine_leader = MagicMock(return_value=(leader, current_pct))
    manager._resolve_alignment_locator_from_abs_timestamp = MagicMock(return_value=(
        LocatorResult(percentage=current_pct, match_index=500, cfi="epubcfi(/6/4!/4/2:0)"),
        "anchor text",
    ))
    book = SimpleNamespace(
        abs_id="abs-1", abs_title="Listening Credit", status="active",
        duration=DURATION, transcript_file="DB_MANAGED",
        ebook_filename="book.epub", original_ebook_filename="book.epub",
        audio_source="ABS", sync_mode="audiobook",
    )
    _wire_database(manager, book)
    if seconds_ago is not None:
        manager.database_service.get_states_for_book.return_value = [SimpleNamespace(
            client_name=leader.lower(), percentage=previous_pct,
            last_updated=time.time() - seconds_ago, timestamp=None, xpath=None, cfi=None,
        )]
    manager._fetch_states_parallel = MagicMock(return_value={
        "ABS": _state({"pct": 0.0, "ts": 36.0}, previous_pct=0.0, threshold=60.0),
        leader: _state(
            {"pct": current_pct, "_normalized_ts": current_pct * DURATION},
            previous_pct=previous_pct, delta=current_pct - previous_pct, threshold=0.005,
        ),
    })

    manager._sync_cycle_internal(target_abs_id="abs-1")

    abs_client.update_progress.assert_called_once()
    return abs_client.update_progress.call_args[0][1]


def test_first_sighting_credits_no_listening(monkeypatch):
    request = _cycle(monkeypatch, previous_pct=0.0, current_pct=0.963, seconds_ago=None)

    assert request.listening_seconds == 0.0


def test_an_advance_is_credited(monkeypatch):
    request = _cycle(monkeypatch, previous_pct=0.50, current_pct=0.51, seconds_ago=600)

    assert request.listening_seconds == pytest.approx(360.0)


def test_a_jump_after_a_short_gap_is_capped_at_the_gap(monkeypatch):
    request = _cycle(monkeypatch, previous_pct=0.10, current_pct=0.96, seconds_ago=120)

    assert request.listening_seconds == pytest.approx(120.0, abs=5.0)


def test_another_leader_credits_no_listening(monkeypatch):
    request = _cycle(monkeypatch, previous_pct=0.50, current_pct=0.51, seconds_ago=600, leader="KoSync")

    assert request.listening_seconds == 0.0


def test_the_setting_off_credits_no_listening(monkeypatch):
    request = _cycle(
        monkeypatch, previous_pct=0.50, current_pct=0.51, seconds_ago=600, setting="false",
    )

    assert request.listening_seconds == 0.0


@pytest.mark.parametrize("listening_seconds,target,expected", [
    (0.0, 127688.0, 0.0),  # first sighting: ABS far behind credits nothing
    (600.0, 127688.0, 600.0),  # ABS lagging cannot add time
    (300.0, 200.0, 100.0),  # never more than ABS moves
    (300.0, 50.0, 0.0),  # rewind
])
def test_abs_credits_at_most_the_measured_listening(abs_sync, listening_seconds, target, expected):  # noqa: F811
    client, api, book = abs_sync
    book.duration = 130000.0

    result = client.update_progress(book, UpdateProgressRequest(
        LocatorResult(percentage=target / book.duration), target_audio_ts=target,
        allow_rewind=True, listening_seconds=listening_seconds,
    ))

    assert result.success
    assert api.session.post.call_args.kwargs["json"]["timeListened"] == pytest.approx(expected)
