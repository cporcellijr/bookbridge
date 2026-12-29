"""Issue #719 - a rewind made in the Audiobookshelf ebook reader was always overwritten.

The rewind rule needs to see a reader carry on from the earlier spot, and it only
knew about positions the poller, the ABS socket and KoSync PUTs had recorded. None
of them watches the ABS ebook reader, so its trail stayed empty ("trail=0 obs") and
every cycle wrote the audiobook position back over the reader's own.

These run real cycles over a real database, with the reporter's own positions.
"""

import json
import time
from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from src.db.database_service import DatabaseService
from src.db.models import Book, State
from src.services import observation_trail
from src.sync_clients.abs_ebook_sync_client import ABSEbookSyncClient
from src.sync_clients.abs_sync_client import ABSSyncClient
from src.sync_clients.sync_client_interface import LocatorResult
from tests.test_leader_normalized_ts_write import _base_manager

ABS_ID = "audio-item"
EPUB_ITEM = "epub-item"
DURATION = 49836.1
AUDIO_TS = 37563.9
TEXT_LEN = 1_000_000
# Text and audio percentages of one place differ slightly: 75.5869% is 37563.9s here.
TEXT_AHEAD = 0.7558686654518605 - AUDIO_TS / DURATION


class _FakeABS:
    """The two Audiobookshelf items of the report: the audiobook and the EPUB."""

    def __init__(self):
        self.audio_ts = AUDIO_TS
        self.ebook = (0.7558686654518605, "epubcfi(/6/122!/4/220/1:204)")
        self.audio_saved_at = self.ebook_saved_at = time.time() - 60

    def is_configured(self):
        return True

    def get_progress_with_status(self, item_id):
        return self.get_progress(item_id), 200

    def get_progress(self, item_id, **_kwargs):
        if item_id == EPUB_ITEM:
            return {"ebookProgress": self.ebook[0], "ebookLocation": self.ebook[1],
                    "lastUpdate": int(self.ebook_saved_at * 1000)}
        return {"currentTime": self.audio_ts, "duration": DURATION, "isFinished": False,
                "lastUpdate": int(self.audio_saved_at * 1000)}

    def listen_to(self, ts):
        self.audio_ts, self.audio_saved_at = ts, time.time()

    def update_progress(self, _item_id, ts, _listened, **_kwargs):
        self.listen_to(ts)
        return {"success": True}

    def update_ebook_progress(self, _item_id, pct, location):
        self.ebook, self.ebook_saved_at = (pct, location), time.time()
        return True

    def turn_page(self, pct, scale_gap=0.009, read_at=None):
        """AudioBooth saves its place: its own percentage plus a Readium locator."""
        self.ebook_saved_at = read_at or time.time()
        self.ebook = (pct, json.dumps({
            "href": "text.xhtml", "locations": {"progression": pct - scale_gap, "totalProgression": pct},
        }))


@pytest.fixture
def cycle(tmp_path, monkeypatch):
    monkeypatch.setenv("SYNC_ABS_EBOOK", "true")
    monkeypatch.setenv("SYNC_TRUST_CORROBORATED_REWIND", "true")
    monkeypatch.setenv("SYNC_PERIOD_MINS", "5")
    monkeypatch.delenv("SYNC_OBSERVATION_TRAIL_SECONDS", raising=False)
    abs_api = _FakeABS()
    db = DatabaseService(str(tmp_path / "rewind.db"))
    db.create_user("reader", "test-password", role="admin")
    db.save_book(Book(
        abs_id=ABS_ID, abs_title="Rewind", status="active", ebook_filename=f"{EPUB_ITEM}_abs.epub",
        ebook_source="ABS", ebook_source_id=EPUB_ITEM, transcript_file="DB_MANAGED", duration=DURATION,
    ))
    for client, pct, ts in (("abs", AUDIO_TS / DURATION, AUDIO_TS), ("absebook", abs_api.ebook[0], None)):
        db.save_state(State(abs_id=ABS_ID, client_name=client, percentage=pct, timestamp=ts, last_updated=time.time()))

    manager = _base_manager()
    manager.database_service = db
    manager._write_retries = {}
    manager.ebook_parser.extract_text_and_map.return_value = (
        "a" * TEXT_LEN, [{"href": "text.xhtml", "start": 0, "end": TEXT_LEN}])
    manager.ebook_parser.resolve_cfi_to_index.side_effect = (
        lambda *_args: int(abs_api.ebook[0] * TEXT_LEN))
    manager.alignment_service = MagicMock()
    manager.alignment_service.get_time_for_text.side_effect = (
        lambda _abs_id, _text, char_offset_hint: (char_offset_hint / TEXT_LEN - TEXT_AHEAD) * DURATION)
    manager._resolve_alignment_locator_from_abs_timestamp = lambda _book, ts: (
        LocatorResult(percentage=ts / DURATION + TEXT_AHEAD, cfi="epubcfi(/6/122!/4/220/1:204)", match_index=1),
        "anchor")
    manager._get_alignment_epub_filename = lambda _book: None
    manager._get_local_epub = lambda filename: Path(filename)
    manager.sync_clients = {
        "ABS": ABSSyncClient(abs_api, MagicMock(), manager.ebook_parser, alignment_service=manager.alignment_service),
        "ABSEbook": ABSEbookSyncClient(abs_api, manager.ebook_parser),
    }
    return manager, abs_api


@pytest.mark.parametrize("scale_gap", [0.009, 0.015])
def test_719_reading_on_from_an_earlier_spot_moves_the_audiobook_back(cycle, caplog, scale_gap):
    """71.56% -> 71.97% -> 72.07%, whether or not the app's percentage matches the text's."""
    manager, abs_api = cycle
    caplog.set_level("INFO", logger="src.sync_manager")

    abs_api.turn_page(0.7156, scale_gap)
    manager.sync_cycle()
    assert "Ignoring single-client delta from 'ABSEbook' (material rollback on normalized timeline" in caplog.text
    assert abs_api.audio_ts == AUDIO_TS, "one jump backwards must not move the audiobook"
    assert abs_api.ebook[0] == pytest.approx(0.7558686654518605)

    abs_api.turn_page(0.7197, scale_gap)
    manager.sync_cycle()
    assert "Keeping 'ABSEbook' as leader: corroborated rewind" in caplog.text
    assert abs_api.ebook[0] == 0.7197
    assert abs_api.audio_ts == pytest.approx((0.7197 - scale_gap - TEXT_AHEAD) * DURATION, abs=1)

    abs_api.turn_page(0.7307, scale_gap)
    manager.sync_cycle()
    assert abs_api.ebook[0] == 0.7307, "reading on after the rewind is ordinary progress"
    assert abs_api.audio_ts == pytest.approx((0.7307 - scale_gap - TEXT_AHEAD) * DURATION, abs=1)


def test_an_app_that_only_repeats_its_old_place_never_moves_the_audiobook(cycle):
    manager, abs_api = cycle
    for _ in range(3):
        abs_api.turn_page(0.7156)
        manager.sync_cycle()
        assert abs_api.audio_ts == AUDIO_TS
        assert abs_api.ebook[0] == pytest.approx(0.7558686654518605)


def test_offline_reading_handed_in_late_never_moves_the_audiobook(cycle):
    """Audiobookshelf keeps the date an app sends, so old reading arrives after newer listening."""
    manager, abs_api = cycle
    for minutes_ago, pct in ((120, 0.7156), (110, 0.7197), (100, 0.7207)):
        abs_api.turn_page(pct, read_at=time.time() - minutes_ago * 60)
        manager.sync_cycle()
        assert abs_api.audio_ts == AUDIO_TS


def test_listening_on_in_between_starts_the_proof_again(cycle):
    manager, abs_api = cycle
    abs_api.turn_page(0.7156)
    manager.sync_cycle()
    abs_api.listen_to(AUDIO_TS + 600)
    manager.sync_cycle()

    abs_api.turn_page(0.7197)
    manager.sync_cycle()
    assert abs_api.audio_ts == AUDIO_TS + 600, "one report since the listening proves nothing"

    abs_api.turn_page(0.7207)
    manager.sync_cycle()
    assert abs_api.ebook[0] == 0.7207, "reading on after the listening does"


def test_the_proof_of_one_rewind_does_not_prove_the_next(cycle):
    """Back at the old listening place, one stale report must not repeat the approved rewind."""
    manager, abs_api = cycle
    for pct in (0.7156, 0.7197):
        abs_api.turn_page(pct)
        manager.sync_cycle()
    assert abs_api.ebook[0] == 0.7197
    abs_api.listen_to(AUDIO_TS)
    manager.sync_cycle()

    abs_api.turn_page(0.7200)
    manager.sync_cycle()

    assert abs_api.audio_ts == AUDIO_TS


def test_a_rewind_that_could_not_be_written_keeps_its_proof(cycle):
    manager, abs_api = cycle
    abs_api.turn_page(0.7156)
    manager.sync_cycle()
    abs_api.turn_page(0.7197)
    with patch.object(abs_api, "update_progress", return_value={"success": False}):
        manager.sync_cycle()
    assert abs_api.audio_ts == AUDIO_TS

    manager.sync_cycle()

    assert abs_api.ebook[0] == 0.7197
    assert abs_api.audio_ts == pytest.approx((0.7197 - 0.009 - TEXT_AHEAD) * DURATION, abs=1)


def test_listening_on_ends_a_proof_that_was_not_carried_out(cycle):
    """Reading and listening both moved, so no single app is judged against its earlier reports."""
    manager, abs_api = cycle
    abs_api.turn_page(0.7156)
    manager.sync_cycle()
    abs_api.turn_page(0.7197)
    with patch.object(abs_api, "update_progress", return_value={"success": False}):
        manager.sync_cycle()

    abs_api.listen_to(AUDIO_TS + 600)
    abs_api.turn_page(0.7207)
    manager.sync_cycle()

    assert abs_api.audio_ts == AUDIO_TS + 600


def test_listening_on_slowly_in_between_starts_the_proof_again(cycle, monkeypatch):
    """No step is large on its own, but the listener is still listening."""
    monkeypatch.setenv("SYNC_REWIND_CORROBORATION_COUNT", "3")
    manager, abs_api = cycle
    for listened, pct in ((0, 0.7156), (20, 0.7197), (40, 0.7207)):
        abs_api.listen_to(AUDIO_TS + listened)
        manager.sync_cycle()
        abs_api.turn_page(pct)
        manager.sync_cycle()

    assert abs_api.audio_ts == AUDIO_TS + 40


@pytest.mark.parametrize("sync_after_listening", [True, False])
def test_listening_on_ends_the_proof_of_a_polled_client_too(cycle, sync_after_listening):
    """The poller records the reports, so the sync has to tie them to the listening place."""
    manager, abs_api = cycle

    def polled_page(pct):
        abs_api.turn_page(pct)
        observation_trail.record_observation("ABSEbook", ABS_ID, pct, source="poll")
        manager.sync_cycle()

    polled_page(0.7156)
    abs_api.listen_to(AUDIO_TS + 600)
    if sync_after_listening:
        manager.sync_cycle()
    polled_page(0.7197)
    assert abs_api.audio_ts == AUDIO_TS + 600, "one report since the listening proves nothing"

    polled_page(0.7207)
    assert abs_api.ebook[0] == 0.7207, "reading on after the listening does"


def test_reports_no_sync_has_seen_are_not_voided_by_earlier_listening(cycle):
    """A stray report, then listening, then a rewind the poller only hands over once it settles."""
    manager, abs_api = cycle
    abs_api.turn_page(0.7100)
    observation_trail.record_observation("ABSEbook", ABS_ID, 0.7100, source="poll")
    manager.sync_cycle()
    abs_api.listen_to(AUDIO_TS + 600)
    manager.sync_cycle()

    for pct in (0.7156, 0.7197, 0.7207):
        abs_api.turn_page(pct)
        observation_trail.record_observation("ABSEbook", ABS_ID, pct, source="poll")
    manager.sync_cycle()

    assert abs_api.ebook[0] == 0.7207
    assert abs_api.audio_ts == pytest.approx((0.7207 - 0.009 - TEXT_AHEAD) * DURATION, abs=1)


@pytest.mark.parametrize("again", [0.71560001, 0.71563])
def test_the_same_page_rounded_differently_is_not_reading_on(cycle, again):
    manager, abs_api = cycle
    for pct in (0.7156, again):
        abs_api.turn_page(pct)
        manager.sync_cycle()

    assert abs_api.audio_ts == AUDIO_TS


def test_the_same_page_with_another_percentage_is_not_reading_on(cycle):
    """The app counts the page differently, but its place in the text has not moved."""
    manager, abs_api = cycle
    for pct, scale_gap in ((0.7156, 0.009), (0.7166, 0.010)):
        abs_api.turn_page(pct, scale_gap)
        manager.sync_cycle()

    assert abs_api.audio_ts == AUDIO_TS


def test_a_rewind_is_still_recognised_when_syncs_are_15_minutes_apart(cycle, monkeypatch):
    """Two cycles are the least evidence there is, so the first report must outlive the gap."""
    manager, abs_api = cycle
    monkeypatch.setenv("SYNC_PERIOD_MINS", "15")
    abs_api.turn_page(0.7156)
    manager.sync_cycle()
    for entries in observation_trail._trails.values():
        entries[:] = [replace(entry, timestamp=entry.timestamp - 15 * 60) for entry in entries]

    abs_api.turn_page(0.7197)
    manager.sync_cycle()

    assert abs_api.ebook[0] == 0.7197


@pytest.mark.parametrize(("client", "earlier", "recorded"), [
    ("Storyteller", None, ["cycle"]),
    ("Storyteller", "poll", ["poll"]),
    ("KoSync", None, []),
])
def test_the_cycle_only_speaks_for_clients_nothing_else_watches(client, earlier, recorded):
    """A second reading of a polled move would look like the reader carrying on."""
    if earlier:
        observation_trail.record_observation(client, ABS_ID, 0.31, source=earlier)

    _base_manager()._record_cycle_rewind(ABS_ID, client, 0.3101, 0.3101 * DURATION, AUDIO_TS)

    assert [entry.source for entry in observation_trail.get_trail(client, ABS_ID)] == recorded
