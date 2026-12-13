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
        (None, 404.0),
        ({"currentTime": 100.0}, 200.0),
        [None, 500],
        None,
        (None,),
        (None, 200, "extra"),
    ],
)
def test_update_progress_aborts_on_transient_or_invalid_status(status_pair):
    abs_client = MagicMock()
    abs_client.get_progress_with_status.return_value = status_pair
    abs_client.update_progress.return_value = {"success": True}

    client = _make_sync_client(abs_client)
    result = client.update_progress(_make_book(), _make_request(target_audio_ts=200.0, current_ts=150.0))

    assert result.success is False
    assert result.location is None
    assert result.skipped is False
    abs_client.get_progress_with_status.assert_called_once_with("abs-item-1")
    abs_client.get_progress.assert_not_called()
    abs_client.update_progress.assert_not_called()


def test_update_progress_aborts_on_transient_error_even_with_allow_rewind():
    abs_client = MagicMock()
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
    abs_client = MagicMock()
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


@pytest.mark.parametrize("bad_id", ["", "   ", True, False])
def test_update_progress_aborts_on_invalid_item_id(bad_id):
    abs_client = MagicMock()
    abs_client.get_progress_with_status.return_value = (None, 404)
    abs_client.update_progress.return_value = {"success": True}

    client = _make_sync_client(abs_client)
    result = client.update_progress(_make_book(abs_id=bad_id), _make_request(target_audio_ts=200.0))

    assert result.success is False
    assert result.location is None
    abs_client.get_progress_with_status.assert_not_called()
    abs_client.update_progress.assert_not_called()


def test_update_progress_proceeds_on_http_404_unstarted_ignoring_stale_current_state():
    abs_client = MagicMock()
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
    abs_client.get_progress.assert_not_called()
    abs_client.update_progress.assert_called_once()
    call_args, call_kwargs = abs_client.update_progress.call_args
    assert call_args[0] == "abs-item-1"
    assert call_args[1] == 200.0
    assert call_args[2] == 60.0


def test_update_progress_proceeds_on_http_200_normal_progression():
    abs_client = MagicMock()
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
    abs_client.get_progress.assert_not_called()
    abs_client.update_progress.assert_called_once()
    call_args, call_kwargs = abs_client.update_progress.call_args
    assert call_args[0] == "abs-item-1"
    assert call_args[1] == 200.0
    assert call_args[2] == 50.0


def test_update_progress_respects_is_finished_on_http_200():
    abs_client = MagicMock()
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
    abs_client.get_progress.assert_not_called()
    abs_client.update_progress.assert_not_called()


def test_update_progress_falls_back_to_get_progress_for_legacy_mocks_and_autospec():
    class LegacyABSClient:
        def __init__(self):
            self.updated = []

        def get_progress(self, item_id):
            return {"currentTime": 100.0, "duration": 1000.0, "isFinished": False}

        def update_progress(self, item_id, timestamp, time_listened=0.0, duration=None, **kwargs):
            self.updated.append((item_id, timestamp, time_listened, duration))
            return {"success": True}

    legacy = LegacyABSClient()
    client = _make_sync_client(legacy)
    result = client.update_progress(_make_book(), _make_request(target_audio_ts=250.0))

    assert result.success is True
    assert result.location == 250.0
    assert len(legacy.updated) == 1

    # Bare MagicMock with only get_progress configured must not call get_progress_with_status.
    bare_mock = MagicMock()
    bare_mock.get_progress.return_value = {"currentTime": 100.0, "duration": 1000.0}
    bare_mock.update_progress.return_value = {"success": True}
    mock_client = _make_sync_client(bare_mock)
    mock_result = mock_client.update_progress(_make_book(), _make_request(target_audio_ts=250.0))
    assert mock_result.success is True
    assert mock_result.location == 250.0
    bare_mock.get_progress.assert_called_once_with("abs-item-1")
    bare_mock.get_progress_with_status.assert_not_called()

    # create_autospec(ABSClient, instance=True) with only get_progress configured.
    spec_mock = create_autospec(ABSClient, instance=True)
    spec_mock.get_progress.return_value = {"currentTime": 100.0, "duration": 1000.0}
    spec_mock.update_progress.return_value = {"success": True}
    spec_client = _make_sync_client(spec_mock)
    spec_result = spec_client.update_progress(_make_book(), _make_request(target_audio_ts=250.0))
    assert spec_result.success is True
    assert spec_result.location == 250.0
    spec_mock.get_progress.assert_called_once_with("abs-item-1")
    spec_mock.get_progress_with_status.assert_not_called()


def test_update_progress_honors_instance_class_and_subclass_get_progress_overrides():
    with patch.dict(os.environ, {"ABS_SERVER": "http://mock-abs", "ABS_KEY": "k"}):
        real_abs = ABSClient()

    # 1. Instance-level patch on get_progress only.
    with patch.object(real_abs, "get_progress", return_value={"currentTime": 100.0, "duration": 1000.0}) as gp_inst, \
         patch.object(real_abs, "update_progress", return_value={"success": True}), \
         patch.object(real_abs.session, "get", side_effect=AssertionError("must not hit network")):
        client = _make_sync_client(real_abs)
        res = client.update_progress(_make_book(), _make_request(target_audio_ts=250.0))
        assert res.success is True
        assert res.location == 250.0
        gp_inst.assert_called_once_with("abs-item-1")

    # 2. Instance-level patch on BOTH get_progress and get_progress_with_status -> status method wins.
    with patch.object(real_abs, "get_progress", side_effect=AssertionError("should not call get_progress")), \
         patch.object(real_abs, "get_progress_with_status", return_value=(None, 503)) as gws_inst, \
         patch.object(real_abs, "update_progress", return_value={"success": True}) as upd_inst:
        client = _make_sync_client(real_abs)
        res = client.update_progress(_make_book(), _make_request(target_audio_ts=250.0))
        assert res.success is False
        gws_inst.assert_called_once_with("abs-item-1")
        upd_inst.assert_not_called()

    # 3. Class-level patch.object(ABSClient, "get_progress", ...).
    with patch.object(ABSClient, "get_progress", return_value={"currentTime": 100.0, "duration": 1000.0}) as gp_cls, \
         patch.object(real_abs, "update_progress", return_value={"success": True}), \
         patch.object(real_abs.session, "get", side_effect=AssertionError("must not hit network")):
        client = _make_sync_client(real_abs)
        res = client.update_progress(_make_book(), _make_request(target_audio_ts=250.0))
        assert res.success is True
        assert res.location == 250.0
        gp_cls.assert_called_once_with("abs-item-1")

    # 4. Subclass of ABSClient overriding only get_progress.
    class SubABS(ABSClient):
        def __init__(self):
            self.updated = False

        def get_progress(self, item_id):
            return {"currentTime": 100.0, "duration": 1000.0}

        def update_progress(self, item_id, timestamp, time_listened=0.0, duration=None, **kwargs):
            self.updated = True
            return {"success": True}

    sub = SubABS()
    sub_client = _make_sync_client(sub)
    sub_res = sub_client.update_progress(_make_book(), _make_request(target_audio_ts=250.0))
    assert sub_res.success is True
    assert sub_res.location == 250.0
    assert sub.updated is True

    # 5. Instance-level patch on get_progress_with_status on SubABS overrides subclass get_progress.
    with patch.object(sub, "get_progress_with_status", return_value=(None, 503)) as sub_gws:
        sub_res_err = sub_client.update_progress(_make_book(), _make_request(target_audio_ts=250.0))
        assert sub_res_err.success is False
        sub_gws.assert_called_once_with("abs-item-1")
