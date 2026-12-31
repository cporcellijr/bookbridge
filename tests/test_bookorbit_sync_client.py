"""Tests for the BookOrbit ebook + audio sync clients."""

import logging
import os
import sys
from unittest.mock import MagicMock, patch

import pytest

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from src.api.bookorbit_client import BookOrbitClient
from src.services import write_tracker
from src.sync_clients.bookorbit_sync_client import BookOrbitSyncClient
from src.sync_clients.bookorbit_audio_sync_client import BookOrbitAudioSyncClient
from src.sync_clients.sync_client_interface import LocatorResult, UpdateProgressRequest
from src.utils.logging_utils import get_persistent_condition_logger


def _book(**kw):
    b = MagicMock()
    for k, v in kw.items():
        setattr(b, k, v)
    return b


# ---- ebook sync client ----

def test_ebook_supports_book_by_source():
    client = MagicMock()
    sc = BookOrbitSyncClient(client, ebook_parser=None)
    assert sc.supports_book(_book(ebook_source="BookOrbit")) is True


def test_ebook_resolves_by_source_id_fast_path():
    client = MagicMock()
    client.get_book_by_id.return_value = {"id": 7, "title": "X"}
    client.get_ebook_progress.return_value = (0.4, "cfi1")
    sc = BookOrbitSyncClient(client, ebook_parser=None)
    book = _book(ebook_source="BookOrbit", ebook_source_id="7",
                 original_ebook_filename=None, ebook_filename="X.epub")
    state = sc.get_service_state(book, prev_state=None)
    assert state is not None
    assert state.current["pct"] == 0.4
    client.get_book_by_id.assert_called_once_with(7)


def test_ebook_update_records_write():
    client = MagicMock()
    client.get_book_by_id.return_value = {"id": 7}
    client.update_ebook_progress.return_value = True
    sc = BookOrbitSyncClient(client, ebook_parser=None)
    book = _book(ebook_source="BookOrbit", ebook_source_id="7", abs_id="abs1",
                 original_ebook_filename=None, ebook_filename="X.epub")
    req = UpdateProgressRequest(locator_result=LocatorResult(percentage=0.5, cfi="cfiZ"))
    res = sc.update_progress(book, req)
    assert res.success is True
    assert res.updated_state["pct"] == 0.5
    assert res.updated_state["cfi"] == "cfiZ"


def test_ebook_update_passes_edited_at_from_current_state():
    from src.sync_clients.sync_client_interface import ServiceState
    client = MagicMock()
    client.get_book_by_id.return_value = {"id": 7}
    client.update_ebook_progress.return_value = True
    sc = BookOrbitSyncClient(client, ebook_parser=None)
    book = _book(ebook_source="BookOrbit", ebook_source_id="7", abs_id="abs1",
                 original_ebook_filename=None, ebook_filename="X.epub")
    current_state = ServiceState(current={"pct": 0.4, "service_updated_at": 1761645600.123}, previous_pct=0.0, delta=0.4, threshold=0.01, is_configured=True, display=("BookOrbit", ""), value_formatter=lambda v: f"{v}")
    req = UpdateProgressRequest(locator_result=LocatorResult(percentage=0.5, cfi="cfiZ"), current_state=current_state)
    res = sc.update_progress(book, req)
    assert res.success is True
    client.update_ebook_progress.assert_called_once()
    _, kwargs = client.update_ebook_progress.call_args
    assert kwargs["edited_at"] == 1761645600.123


def test_ebook_update_edited_at_none_when_no_current_state():
    client = MagicMock()
    client.get_book_by_id.return_value = {"id": 7}
    client.update_ebook_progress.return_value = True
    sc = BookOrbitSyncClient(client, ebook_parser=None)
    book = _book(ebook_source="BookOrbit", ebook_source_id="7", abs_id="abs1",
                 original_ebook_filename=None, ebook_filename="X.epub")
    req = UpdateProgressRequest(locator_result=LocatorResult(percentage=0.5, cfi="cfiZ"), current_state=None)
    res = sc.update_progress(book, req)
    assert res.success is True
    client.update_ebook_progress.assert_called_once()
    _, kwargs = client.update_ebook_progress.call_args
    assert kwargs["edited_at"] is None


def test_ebook_update_sends_koreader_xpointer_through_to_bookorbit():
    """The KOReader XPointer must survive the sync-client -> API-client hop (#415).

    BookOrbit hands `koreaderProgress` back to KOReader as the pull position; when
    it is missing BookOrbit derives a chapter-root xpointer from the CFI and the
    device opens at the top of the chapter instead of the synced position.
    """
    captured = {}
    with patch.dict(os.environ, {
        "BOOKORBIT_SERVER": "http://mock",
        "BOOKORBIT_USER": "u",
        "BOOKORBIT_PASSWORD": "p",
    }):
        client = BookOrbitClient()
    client._reading_progress_api = False
    client.get_book_by_id = MagicMock(return_value={"id": 7, "ebookFileId": 12, "title": "X"})
    client.get_book_detail = MagicMock(return_value={"files": [
        {"id": 12, "filename": "X.epub", "format": "epub", "role": "primary"},
    ]})

    sc = BookOrbitSyncClient(client, ebook_parser=None)
    book = _book(ebook_source="BookOrbit", ebook_source_id="7", abs_id="abs1",
                 original_ebook_filename=None, ebook_filename="X.epub")
    req = UpdateProgressRequest(locator_result=LocatorResult(
        percentage=0.5,
        cfi="epubcfi(/6/24!/4/2/2)",
        perfect_ko_xpath="/body/DocFragment[12]/body/p[7]/text().0",
    ))

    with patch.object(
        client, "_make_request",
        side_effect=lambda m, e, p=None: captured.update(endpoint=e, payload=p)
        or MagicMock(status_code=204),
    ):
        res = sc.update_progress(book, req)

    assert res.success is True
    assert captured["endpoint"] == "/api/v1/books/files/12/progress"
    assert captured["payload"]["percentage"] == pytest.approx(50.0)
    assert captured["payload"]["cfi"] == "epubcfi(/6/24!/4/2/2)"
    assert captured["payload"]["koreaderProgress"] == "/body/DocFragment[12]/body/p[7]/text().0"


# ---- audio sync client ----

def test_audio_supports_only_bookorbit_source():
    sc = BookOrbitAudioSyncClient(MagicMock(), ebook_parser=None)
    assert sc.supports_book(_book(audio_source="BookOrbit")) is True
    assert sc.supports_book(_book(audio_source="ABS")) is False


def test_audio_get_service_state_uses_position_seconds():
    client = MagicMock()
    client.get_audiobook_progress.return_value = {"pct": 0.25, "position_seconds": 3600.0, "current_file_id": 11}
    sc = BookOrbitAudioSyncClient(client, ebook_parser=None)
    book = _book(audio_source="BookOrbit", audio_source_id="5",
                 audio_provider_book_id=None, audio_duration=14400, duration=14400)
    state = sc.get_service_state(book, prev_state=None)
    assert state.current["ts"] == 3600.0
    assert state.current["pct"] == 0.25


def test_audio_update_resolves_file_id_and_writes():
    client = MagicMock()
    client.get_audiobook_info.return_value = {"primary_file_id": 11, "duration_seconds": 14400}
    client.update_audiobook_progress.return_value = True
    sc = BookOrbitAudioSyncClient(client, ebook_parser=None)
    book = _book(audio_source="BookOrbit", audio_source_id="5", abs_id="abs1",
                 audio_provider_book_id=None, audio_duration=14400, duration=14400,
                 transcript_file=None)
    req = UpdateProgressRequest(locator_result=LocatorResult(percentage=0.5))
    res = sc.update_progress(book, req)
    assert res.success is True
    # 50% of 14400s = 7200s
    assert res.location == pytest.approx(7200.0)
    _, kwargs = client.update_audiobook_progress.call_args
    assert kwargs["current_file_id"] == 11
    assert kwargs["position_seconds"] == pytest.approx(7200.0)


# ---- multi-file (track-per-chapter) semantics ----
# Verified against the BookOrbit player: positionSeconds is WITHIN the
# currentFileId track, percentage is whole-book. Mirrors a real library book
# ("A Children's Bible", 5 mp3 tracks).

_MULTI_TRACK_INFO = {
    "primary_file_id": 9378,
    "duration_seconds": 20049,
    "chapters": [],
    "tracks": [
        {"id": 9378, "filename": "t1.mp3", "format": "mp3", "duration_seconds": 3806},
        {"id": 9379, "filename": "t2.mp3", "format": "mp3", "duration_seconds": 4287},
        {"id": 9380, "filename": "t3.mp3", "format": "mp3", "duration_seconds": 4543},
        {"id": 9381, "filename": "t4.mp3", "format": "mp3", "duration_seconds": 2929},
        {"id": 9382, "filename": "t5.mp3", "format": "mp3", "duration_seconds": 4484},
    ],
}


def _multi_track_book():
    return _book(audio_source="BookOrbit", audio_source_id="4345", abs_id="bookorbit:4345",
                 audio_provider_book_id=None, audio_duration=20049, duration=20049,
                 transcript_file=None)


def test_audio_read_reconstructs_absolute_ts_from_track():
    client = MagicMock()
    client.get_audiobook_info.return_value = dict(_MULTI_TRACK_INFO)
    # 194s into track 2 (which starts at 3806s) => 4000s absolute
    client.get_audiobook_progress.return_value = {
        "pct": 0.1995, "position_seconds": 194.0, "current_file_id": 9379,
    }
    sc = BookOrbitAudioSyncClient(client, ebook_parser=None)
    state = sc.get_service_state(_multi_track_book(), prev_state=None)
    assert state.current["ts"] == pytest.approx(4000.0)
    assert state.current["pct"] == pytest.approx(0.1995)


def test_audio_read_reconstructs_absolute_ts_from_v2_asset():
    client = MagicMock()
    client.get_audiobook_info.return_value = {
        **_MULTI_TRACK_INFO,
        "playback_tracks": [
            {"id": "aud_a", "duration_seconds": 3806.0},
            {"id": "aud_b", "duration_seconds": 4287.0},
            {"id": "aud_c", "duration_seconds": 4472.0},
            {"id": "aud_d", "duration_seconds": 4484.0},
        ],
    }
    client.get_audiobook_progress.return_value = {
        "pct": 0.1995, "position_seconds": 194.0, "current_file_id": "aud_b",
    }
    sc = BookOrbitAudioSyncClient(client, ebook_parser=None)

    state = sc.get_service_state(_multi_track_book(), prev_state=None)

    assert state.current["ts"] == pytest.approx(4000.0)


def test_audio_read_unknown_file_id_falls_back_to_percentage():
    client = MagicMock()
    client.get_audiobook_info.return_value = dict(_MULTI_TRACK_INFO)
    client.get_audiobook_progress.return_value = {
        "pct": 0.5, "position_seconds": 100.0, "current_file_id": 99999,
    }
    sc = BookOrbitAudioSyncClient(client, ebook_parser=None)
    state = sc.get_service_state(_multi_track_book(), prev_state=None)
    # A within-track position on an unknown track is ambiguous — pct wins.
    assert state.current["ts"] == pytest.approx(0.5 * 20049)


def test_audio_write_targets_containing_track_not_primary():
    client = MagicMock()
    client.get_audiobook_info.return_value = dict(_MULTI_TRACK_INFO)
    client.update_audiobook_progress.return_value = True
    sc = BookOrbitAudioSyncClient(client, ebook_parser=None)
    # 50% of 20049s = 10024.5s absolute -> track 3 (starts 8093s, id 9380)
    req = UpdateProgressRequest(locator_result=LocatorResult(percentage=0.5))
    res = sc.update_progress(_multi_track_book(), req)
    assert res.success is True
    assert res.location == pytest.approx(10024.5)
    _, kwargs = client.update_audiobook_progress.call_args
    assert kwargs["current_file_id"] == 9380
    assert kwargs["position_seconds"] == pytest.approx(10024.5 - 8093.0)


@pytest.mark.parametrize("read, listener_moves_to, expected_base", [
    ({"assetId": "aud_1", "positionMs": 60000, "percentage": 10.0, "revision": 4}, 5, 4),
    (None, 1, 0),
])
def test_audio_write_is_based_on_the_cycles_own_read_not_the_pollers(read, listener_moves_to, expected_base):
    """The poller shares this client. If it reads a move the running cycle has not seen, the
    cycle's write must still be refused by BookOrbit instead of overwriting that move."""
    client = BookOrbitClient(credentials={})
    client.get_audiobook_info = MagicMock(return_value={
        "duration_seconds": 600, "primary_playback_id": "aud_1",
        "tracks": [{"id": 11, "duration_seconds": 600}], "playback_tracks": [{"id": "aud_1", "duration_seconds": 600}],
    })
    client._get_audiobook_manifest = MagicMock(return_value={
        "revision": "m", "assets": [{"assetId": "aud_1", "sequence": 0}]})
    sync = BookOrbitAudioSyncClient(client, ebook_parser=None)
    book = _multi_track_book()
    moved = {"assetId": "aud_1", "positionMs": 90000, "percentage": 15.0, "revision": listener_moves_to}

    def response(payload):
        resp = MagicMock(status_code=200)
        resp.json.return_value = payload
        return resp

    with patch.object(client, "_make_request", side_effect=[response(read), response(moved), response(None)]) as request:
        cycle = sync.get_service_state(book, prev_state=None)
        sync.get_service_state(book, prev_state=None)  # the poller, meanwhile
        sync.update_progress(book, UpdateProgressRequest(
            locator_result=LocatorResult(percentage=0.5), current_state=cycle))
    assert request.call_args.args[0] == "PUT"
    assert request.call_args.args[2]["baseRevision"] == expected_base


@pytest.mark.parametrize("fill, expected", [(False, True), (True, False)])
def test_marking_complete_right_after_listening_is_not_refused(fill, expected, caplog):
    """The listener's app saved again since BookBridge last looked. Mark complete and a reset are
    the reader's own choice and still go through; filling in a new follower does not overwrite it."""
    client = BookOrbitClient(credentials={})
    client.get_audiobook_info = MagicMock(return_value={
        "duration_seconds": 600, "primary_playback_id": "aud_1",
        "tracks": [{"id": 11, "duration_seconds": 600}], "playback_tracks": [{"id": "aud_1", "duration_seconds": 600}],
    })
    client._get_audiobook_manifest = MagicMock(return_value={
        "revision": "m", "assets": [{"assetId": "aud_1", "sequence": 0}]})
    stored = {"assetId": "aud_1", "positionMs": 570000, "percentage": 95.0, "revision": 7}

    def server(method, _endpoint, payload=None):
        if method == "PUT":
            if payload["baseRevision"] != stored["revision"]:
                return MagicMock(status_code=409)
            stored.update(positionMs=payload["positionMs"], revision=stored["revision"] + 1)
        return MagicMock(status_code=200, json=lambda: dict(stored))

    sync, book = BookOrbitAudioSyncClient(client, ebook_parser=None), _multi_track_book()
    book.audio_duration = book.duration = 600
    with patch.object(client, "_make_request", side_effect=server), caplog.at_level(logging.INFO):
        sync.get_service_state(book, prev_state=None)
        stored["revision"] = 8  # the app, meanwhile
        result = sync.update_progress(book, UpdateProgressRequest(
            locator_result=LocatorResult(percentage=1.0), fill_if_absent=fill))
    assert result.success is expected
    assert stored["positionMs"] == (600000 if expected else 570000)
    # A refusal is the protection at work, not a fault to report.
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_audio_write_is_marked_with_the_moment_bookorbit_stores_with_it():
    """BookOrbit keeps the moment a client gives with a position until the next save. Its revision would
    not do: resetting a book's progress there starts the numbers again."""
    client = MagicMock()
    client.get_audiobook_info.return_value = dict(_MULTI_TRACK_INFO)
    held = {"pct": 0.1, "position_seconds": 5.0, "current_file_id": 9380, "revision": 1,
            "updated_at": "2026-12-30T20:58:09.123Z"}
    client.get_audiobook_progress.side_effect = lambda book_id: dict(held)
    client.update_audiobook_progress.return_value = True
    sync, book = BookOrbitAudioSyncClient(client, ebook_parser=None), _multi_track_book()

    def verdict():
        return write_tracker.marker_echo_verdict(
            write_tracker.get_recent_write("BookOrbitAudio", book.abs_id),
            sync.get_service_state(book, prev_state=None).current.get("_position_marker"))

    write_tracker._recent_writes.clear()
    try:
        result = sync.update_progress(book, UpdateProgressRequest(
            locator_result=LocatorResult(percentage=0.5), current_state=sync.get_service_state(book, prev_state=None)))
        sent = client.update_audiobook_progress.call_args.kwargs["captured_at"]
        assert verdict() is False
        held.update(revision=2, updated_at=sent)
        assert verdict() is True
        assert result.updated_state["_position_marker"] == sync.get_service_state(
            book, prev_state=None).current["_position_marker"]
        # Reset in BookOrbit and played again from elsewhere: the same number, another save.
        held.update(updated_at="2026-12-30T21:00:11.000Z")
        assert verdict() is False
        # A BookOrbit before 3.2 stamps saves with its own clock: compared by percentage, as before.
        del held["revision"]
        assert verdict() is None
    finally:
        write_tracker._recent_writes.clear()


def test_audio_write_past_end_clamps_to_last_track():
    client = MagicMock()
    client.get_audiobook_info.return_value = dict(_MULTI_TRACK_INFO)
    client.update_audiobook_progress.return_value = True
    sc = BookOrbitAudioSyncClient(client, ebook_parser=None)
    book = _multi_track_book()
    book.audio_duration = 30000  # stale/oversized duration on the Book row
    book.duration = 30000
    req = UpdateProgressRequest(locator_result=LocatorResult(percentage=1.0))
    res = sc.update_progress(book, req)
    assert res.success is True
    _, kwargs = client.update_audiobook_progress.call_args
    assert kwargs["current_file_id"] == 9382
    # clamped to the final track's duration
    assert kwargs["position_seconds"] <= 4484.0


# #601: a 48-hour, 6-part MP3 book whose files BookOrbit never measured. The
# manifest's durationMs is null for every asset, so every track reads as 0s long.
_UNMEASURED_INFO = {
    "primary_file_id": 501,
    "duration_seconds": 48 * 3600.0,
    "tracks": [{"id": 500 + i, "duration_seconds": 0.0} for i in range(1, 7)],
    "playback_tracks": [{"id": f"aud_{i}", "duration_seconds": 0.0} for i in range(1, 7)],
}


def test_audio_write_skips_book_with_unmeasured_tracks(caplog):
    """The ebook was at 13.1% and BookBridge resolved 22128.82s, but the write went
    into Part 6 at 6:08:48 (the epilogue). Skip it instead."""
    # The warning is first-occurrence-only; another test may already have raised this key.
    get_persistent_condition_logger().reset()
    caplog.set_level(logging.WARNING, logger="src.sync_clients.bookorbit_audio_sync_client")
    client = MagicMock()
    client.get_audiobook_info.return_value = dict(_UNMEASURED_INFO)
    sc = BookOrbitAudioSyncClient(client, ebook_parser=None)
    book = _multi_track_book()
    book.abs_title = "Six Part Book"
    req = UpdateProgressRequest(locator_result=LocatorResult(percentage=0.131),
                                target_audio_ts=22128.82)

    res = sc.update_progress(book, req)

    assert res.success is False
    client.update_audiobook_progress.assert_not_called()
    assert "BookOrbitAudio: skipping 'Six Part Book'" in caplog.text


def test_audio_read_skips_book_with_unmeasured_tracks():
    """Listening in Part 2+ mapped back as 0 + position; report no state instead."""
    client = MagicMock()
    client.get_audiobook_info.return_value = dict(_UNMEASURED_INFO)
    client.get_audiobook_progress.return_value = {
        "pct": 0.3, "position_seconds": 1200.0, "current_file_id": "aud_3",
    }
    sc = BookOrbitAudioSyncClient(client, ebook_parser=None)

    assert sc.get_service_state(_multi_track_book(), prev_state=None) is None


def test_audio_single_unmeasured_file_still_syncs():
    """One file has no track boundaries to place, so a missing duration is harmless."""
    client = MagicMock()
    client.get_audiobook_info.return_value = {
        "primary_file_id": 11, "duration_seconds": 14400,
        "tracks": [{"id": 11, "duration_seconds": 0.0}],
    }
    client.update_audiobook_progress.return_value = True
    sc = BookOrbitAudioSyncClient(client, ebook_parser=None)
    req = UpdateProgressRequest(locator_result=LocatorResult(percentage=0.5),
                                target_audio_ts=7200.0)

    res = sc.update_progress(_multi_track_book(), req)

    assert res.success is True
    _, kwargs = client.update_audiobook_progress.call_args
    assert kwargs["current_file_id"] == 11
    assert kwargs["position_seconds"] == pytest.approx(7200.0)
