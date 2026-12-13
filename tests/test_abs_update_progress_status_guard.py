"""Tests for ABSSyncClient.update_progress transient-error guard using get_progress_with_status."""

import os
from types import SimpleNamespace
from unittest.mock import MagicMock, create_autospec, patch

import pytest

from src.api.api_clients import ABSClient
from src.sync_clients.abs_sync_client import ABSSyncClient
from src.sync_clients.sync_client_interface import LocatorResult, ServiceState, UpdateProgressRequest


def _make_book(abs_id="abs-item-1", duration=1000.0):
    return SimpleNamespace(
        abs_id=abs_id,
        abs_title="Test Book",
        audio_source="ABS",
        duration=duration,
        transcript_file=None,
    )


def _make_request(target_audio_ts=200.0, allow_rewind=False, current_ts=None, listening_seconds=60.0):
    current_state = (
        ServiceState(
            current={"ts": current_ts, "pct": current_ts / 1000.0},
            previous_pct=0.0,
            delta=0.0,
            threshold=0.0,
            is_configured=True,
            display=("ABS", "{}"),
            value_formatter=str,
        )
        if current_ts is not None
        else None
    )
    return UpdateProgressRequest(
        locator_result=LocatorResult(percentage=target_audio_ts / 1000.0),
        txt="",
        target_audio_ts=target_audio_ts,
        allow_rewind=allow_rewind,
        current_state=current_state,
        listening_seconds=listening_seconds,
    )


def _abs_client():
    """A mock ABS client whose get_progress runs the real strict read over get_progress_with_status."""
    abs_client = MagicMock()
    abs_client.get_progress.side_effect = (
        lambda item_id, strict=False: ABSClient.get_progress(abs_client, item_id, strict=strict)
    )
    return abs_client


def _make_sync_client(abs_client):
    return ABSSyncClient(
        abs_client=abs_client,
        transcriber=MagicMock(),
        ebook_parser=MagicMock(),
    )


@pytest.mark.parametrize(
    "status_pair",
    [
        (None, 500),
        (None, 502),
        (None, 503),
        (None, 401),
        (None, 403),
        (None, 429),
        (None, None),
        (None, 200),
        ("not-a-dict", 200),
        ({}, True),
        (None, False),
        ({"currentTime": 950.0, "isFinished": True}, 404),
        [None, 500],
        None,
        (None,),
        (None, 200, "extra"),
    ],
)
def test_update_progress_aborts_on_transient_or_invalid_status(status_pair):
    abs_client = _abs_client()
    abs_client.get_progress_with_status.return_value = status_pair
    abs_client.update_progress.return_value = {"success": True}

    client = _make_sync_client(abs_client)
    result = client.update_progress(_make_book(), _make_request(target_audio_ts=200.0, current_ts=150.0))

    assert result.success is False
    assert result.location is None
    assert result.skipped is False
    abs_client.get_progress_with_status.assert_called_once_with("abs-item-1")
    abs_client.update_progress.assert_not_called()


def test_update_progress_aborts_on_transient_error_even_with_allow_rewind():
    abs_client = _abs_client()
    abs_client.get_progress_with_status.return_value = (None, 503)
    abs_client.update_progress.return_value = {"success": True}

    client = _make_sync_client(abs_client)
    result = client.update_progress(
        _make_book(),
        _make_request(target_audio_ts=200.0, allow_rewind=True, current_ts=500.0),
    )

    assert result.success is False
    assert result.location is None
    assert result.skipped is False
    abs_client.update_progress.assert_not_called()


def test_update_progress_aborts_when_progress_fetch_raises():
    abs_client = _abs_client()
    abs_client.get_progress_with_status.side_effect = RuntimeError("network boom")
    abs_client.update_progress.return_value = {"success": True}

    client = _make_sync_client(abs_client)
    result = client.update_progress(_make_book(), _make_request(target_audio_ts=200.0))

    assert result.success is False
    assert result.location is None
    abs_client.update_progress.assert_not_called()

    legacy_mock = MagicMock()
    legacy_mock.get_progress.side_effect = RuntimeError("legacy boom")
    legacy_client = _make_sync_client(legacy_mock)
    legacy_result = legacy_client.update_progress(_make_book(), _make_request(target_audio_ts=200.0))

    assert legacy_result.success is False
    assert legacy_result.location is None
    legacy_mock.update_progress.assert_not_called()


def test_update_progress_proceeds_on_http_404_unstarted_ignoring_stale_current_state():
    abs_client = _abs_client()
    abs_client.get_progress_with_status.return_value = (None, 404)
    abs_client.update_progress.return_value = {"success": True}

    client = _make_sync_client(abs_client)
    # Stale current_state at 500s must not block writing to a verified 404 unstarted item.
    result = client.update_progress(
        _make_book(),
        _make_request(target_audio_ts=200.0, allow_rewind=False, current_ts=500.0, listening_seconds=60.0),
    )

    assert result.success is True
    assert result.skipped is False
    assert result.location == 200.0
    abs_client.get_progress_with_status.assert_called_once_with("abs-item-1")
    abs_client.update_progress.assert_called_once()
    call_args, call_kwargs = abs_client.update_progress.call_args
    assert call_args[0] == "abs-item-1"
    assert call_args[1] == 200.0
    assert call_args[2] == 60.0


def test_update_progress_proceeds_on_http_200_normal_progression():
    abs_client = _abs_client()
    abs_client.get_progress_with_status.return_value = (
        {"currentTime": 150.0, "duration": 1000.0, "isFinished": False},
        200,
    )
    abs_client.update_progress.return_value = {"success": True}

    client = _make_sync_client(abs_client)
    result = client.update_progress(
        _make_book(duration=None),
        _make_request(target_audio_ts=200.0, listening_seconds=120.0),
    )

    assert result.success is True
    assert result.skipped is False
    assert result.location == 200.0
    abs_client.get_progress_with_status.assert_called_once_with("abs-item-1")
    abs_client.update_progress.assert_called_once()
    call_args, call_kwargs = abs_client.update_progress.call_args
    assert call_args[0] == "abs-item-1"
    assert call_args[1] == 200.0
    assert call_args[2] == 50.0


def test_update_progress_respects_is_finished_on_http_200():
    abs_client = _abs_client()
    abs_client.get_progress_with_status.return_value = (
        {"currentTime": 950.0, "duration": 1000.0, "isFinished": True},
        200,
    )
    abs_client.update_progress.return_value = {"success": True}

    client = _make_sync_client(abs_client)
    result = client.update_progress(_make_book(), _make_request(target_audio_ts=200.0, allow_rewind=False))

    assert result.success is True
    assert result.skipped is True
    assert result.location == 1000.0
    abs_client.get_progress_with_status.assert_called_once_with("abs-item-1")
    abs_client.update_progress.assert_not_called()
