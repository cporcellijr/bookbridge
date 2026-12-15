"""#693: a BookOrbit audiobook mapping stores BookOrbit's whole-book duration.

A match that carries no duration (or 0) used to save the mapping without one, and a
0 overwrote a good stored value on rematch. Writers now ask BookOrbit for the total
and keep the stored duration when nothing usable comes back.
"""

import math
from unittest.mock import MagicMock

from src.db.models import Book
from src.services.book_mapping_service import BookMappingService
from src.utils.audio_duration import mapping_audio_duration


def _bookorbit(duration):
    client = MagicMock()
    client.is_configured.return_value = True
    client.get_audiobook_info.return_value = {"duration_seconds": duration}
    return client


class TestMappingAudioDuration:
    def test_positive_supplied_duration_wins_without_a_lookup(self):
        client = _bookorbit(9999.0)
        assert mapping_audio_duration(3600.0, "BookOrbit", "7264", lambda: client) == 3600.0
        client.get_audiobook_info.assert_not_called()

    def test_missing_zero_or_invalid_duration_reads_the_bookorbit_total(self):
        for supplied in (None, 0, 0.0, "", "abc", -5, math.nan, math.inf):
            client = _bookorbit(41234.5)
            assert mapping_audio_duration(supplied, "BookOrbit", "7264", lambda: client) == 41234.5, supplied
            client.get_audiobook_info.assert_called_once_with("7264")

    def test_source_name_is_case_insensitive(self):
        assert mapping_audio_duration(None, "bookorbit", 7264, lambda: _bookorbit(10.0)) == 10.0

    def test_nothing_usable_returns_none_so_the_stored_value_is_kept(self):
        for duration in (None, 0, 0.0, "bad"):
            assert mapping_audio_duration(0.0, "BookOrbit", "7264", lambda: _bookorbit(duration)) is None
        empty = MagicMock()
        empty.is_configured.return_value = True
        empty.get_audiobook_info.return_value = None
        assert mapping_audio_duration(None, "BookOrbit", "7264", lambda: empty) is None

    def test_unconfigured_missing_or_failing_client_returns_none(self, caplog):
        unconfigured = _bookorbit(10.0)
        unconfigured.is_configured.return_value = False
        assert mapping_audio_duration(None, "BookOrbit", "7264", lambda: unconfigured) is None
        unconfigured.get_audiobook_info.assert_not_called()
        assert mapping_audio_duration(None, "BookOrbit", "7264", lambda: None) is None
        failing = _bookorbit(10.0)
        failing.get_audiobook_info.side_effect = RuntimeError("boom")
        assert mapping_audio_duration(None, "BookOrbit", "7264", lambda: failing) is None
        assert "Could not read the BookOrbit duration for audiobook 7264" in caplog.text

    def test_other_sources_never_look_anything_up(self):
        get_client = MagicMock()
        assert mapping_audio_duration(0.0, "ABS", "ab-1", get_client) is None
        assert mapping_audio_duration(None, "BookLore", "12", get_client) is None
        get_client.assert_not_called()


def _service(bookorbit_client, existing=None):
    db = MagicMock()
    db.get_book.return_value = existing
    db.get_book_by_audio_source.return_value = None
    db.get_book_by_kosync_id.return_value = None
    db.save_book.side_effect = lambda b: b
    abs_client = MagicMock()
    sync_clients = {name: MagicMock(**{"is_configured.return_value": False}) for name in ("Hardcover", "StoryGraph")}
    svc = BookMappingService(
        database_service=db, booklore_client=MagicMock(), ebook_parser=MagicMock(),
        abs_client=abs_client, sync_clients=sync_clients, bookorbit_client=bookorbit_client,
    )
    return svc, db


def _match(svc, duration):
    return svc.create_audio_mapping_from_match(
        audio_source="BookOrbit", audio_source_id="7264", audio_title="Example",
        ebook_filename="example.epub", audio_duration=duration,
        ebook_source="BookOrbit", ebook_source_id="7263", kosync_doc_id="hash-693",
    )


class TestMappingServiceDuration:
    def test_match_without_a_duration_stores_the_bookorbit_total(self):
        svc, _db = _service(_bookorbit(41234.5))
        saved = _match(svc, None)
        assert (saved.audio_duration, saved.duration) == (41234.5, 41234.5)

    def test_match_with_a_zero_duration_stores_the_bookorbit_total(self):
        svc, _db = _service(_bookorbit(41234.5))
        saved = _match(svc, 0.0)
        assert (saved.audio_duration, saved.duration) == (41234.5, 41234.5)

    def test_rematch_takes_the_fresh_bookorbit_total(self):
        existing = Book(abs_id="bookorbit:7264", audio_source="BookOrbit", audio_source_id="7264",
                        sync_mode="audiobook", audio_duration=100.0, duration=100.0)
        svc, _db = _service(_bookorbit(41234.5), existing)
        saved = _match(svc, None)
        assert (saved.audio_duration, saved.duration) == (41234.5, 41234.5)

    def test_rematch_keeps_the_stored_duration_when_bookorbit_has_none(self):
        existing = Book(abs_id="bookorbit:7264", audio_source="BookOrbit", audio_source_id="7264",
                        sync_mode="audiobook", audio_duration=5000.0, duration=5000.0)
        svc, _db = _service(_bookorbit(None), existing)
        saved = _match(svc, 0.0)
        assert (saved.audio_duration, saved.duration) == (5000.0, 5000.0)
