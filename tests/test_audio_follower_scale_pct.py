"""An audio follower stores and records its own percentage, not the ebook leader's.

Live 2026-12-09: a Kindle leader at 86.5595% wrote 13078.143s to BookOrbit audio, whose own
percentage there is 87.7139%. The follower stored 86.5595%, so the next cycle read the
unmoved audio as a 1.15% move, two clients "moved", and the Kindle's next page turns
were demoted and rewound ("Kindle moved back to 86.12%").
"""

import unittest
from unittest.mock import MagicMock

from src.db.models import Book
from src.services import write_tracker
from src.sync_clients.booklore_audio_sync_client import BookLoreAudioSyncClient
from src.sync_clients.bookorbit_audio_sync_client import BookOrbitAudioSyncClient
from src.sync_clients.sync_client_interface import LocatorResult, UpdateProgressRequest

LEADER_PCT = 0.8655907454596934
TARGET_TS = 13078.143
DURATION = 14909.97
AUDIO_PCT_READ_BACK = 0.877139  # what BookOrbit audio reported for 13078.143s
ECHO_MARGIN = 0.005  # sync_delta_between_clients, Guard 3's same-value margin


def _request() -> UpdateProgressRequest:
    return UpdateProgressRequest(
        locator_result=LocatorResult(percentage=LEADER_PCT, match_index=171200),
        txt="anchor text",
        target_audio_ts=TARGET_TS,
    )


class AudioFollowerScaleTests(unittest.TestCase):
    def setUp(self):
        saved = dict(write_tracker._recent_writes)
        write_tracker._recent_writes.clear()
        self.addCleanup(lambda: (write_tracker._recent_writes.clear(), write_tracker._recent_writes.update(saved)))

    def _assert_audio_scale(self, result, client_name: str, abs_id: str) -> None:
        self.assertTrue(result.success)
        self.assertAlmostEqual(result.updated_state["pct"], TARGET_TS / DURATION, places=6)
        self.assertLess(abs(result.updated_state["pct"] - AUDIO_PCT_READ_BACK), ECHO_MARGIN)
        recorded = write_tracker.get_recent_write(client_name, abs_id)
        self.assertLess(abs(recorded["pct"] - AUDIO_PCT_READ_BACK), ECHO_MARGIN)

    def test_bookorbit_audio_stores_and_records_its_own_percentage(self):
        api = MagicMock()
        api.get_audiobook_info.return_value = {"primary_file_id": 11, "duration_seconds": DURATION}
        api.update_audiobook_progress.return_value = True
        book = MagicMock(audio_source="BookOrbit", audio_source_id="5198", abs_id="bookorbit:5198",
                         audio_provider_book_id=None, audio_duration=DURATION, duration=DURATION,
                         transcript_file="DB_MANAGED")
        client = BookOrbitAudioSyncClient(api, ebook_parser=None, alignment_service=MagicMock())
        self._assert_audio_scale(client.update_progress(book, _request()), "BookOrbitAudio", "bookorbit:5198")

    def test_grimmory_audio_stores_and_records_its_own_percentage(self):
        api = MagicMock()
        api.get_audiobook_info.return_value = {"bookFileId": 10157, "folderBased": False, "tracks": []}
        api.update_audiobook_progress.return_value = True
        book = Book(abs_id="abs-1", abs_title="Audio", audio_source="BookLore", audio_source_id="bl-1",
                    audio_duration=DURATION, duration=DURATION, ebook_filename="test.epub",
                    status="active", transcript_file="DB_MANAGED")
        client = BookLoreAudioSyncClient(api, MagicMock(), alignment_service=MagicMock())
        self._assert_audio_scale(client.update_progress(book, _request()), "BookLoreAudio", "abs-1")

    def test_without_a_duration_the_leader_percentage_is_kept(self):
        api = MagicMock()
        api.get_audiobook_info.return_value = {"primary_file_id": 11}
        api.update_audiobook_progress.return_value = True
        book = MagicMock(audio_source="BookOrbit", audio_source_id="5", abs_id="abs1",
                         audio_provider_book_id=None, audio_duration=None, duration=None,
                         transcript_file="DB_MANAGED")
        client = BookOrbitAudioSyncClient(api, ebook_parser=None, alignment_service=MagicMock())
        result = client.update_progress(book, _request())
        self.assertEqual(result.updated_state["pct"], LEADER_PCT)


if __name__ == "__main__":
    unittest.main()
