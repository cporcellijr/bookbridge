"""Tests for ABS AudioFile schema handling and two-step finished rewind."""

import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from src.api.api_clients import ABSClient
from src.services import write_tracker
from src.sync_clients.abs_sync_client import ABSSyncClient
from src.sync_clients.sync_client_interface import LocatorResult, UpdateProgressRequest


def _make_abs_client():
    client = ABSClient.__new__(ABSClient)
    client._creds = {"ABS_SERVER": "http://abs.local:13378", "ABS_KEY": "tok"}
    client.timeout = 10
    client.session = MagicMock()
    client.is_configured = lambda: True
    client._update_session_headers = lambda: None
    return client


class TestABSAudioFileSchema(unittest.TestCase):
    def test_excludes_excluded_files_orders_by_index_and_uses_metadata_ext(self):
        client = _make_abs_client()
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = {
            "media": {
                "audioFiles": [
                    {
                        "ino": "30",
                        "index": 3,
                        "exclude": "false",
                        "metadata": {"ext": ".M4B", "filename": "part3.m4b"},
                    },
                    {
                        "ino": "99",
                        "index": 2,
                        "exclude": True,
                        "metadata": {"ext": ".mp3", "filename": "bonus.mp3"},
                    },
                    {
                        "ino": "10",
                        "index": 1,
                        "exclude": False,
                        "metadata": {"ext": ".m4b", "filename": "part1.m4b"},
                    },
                    "not-a-dict",
                    {"ino": "   ", "index": 4, "metadata": {"ext": ".mp3"}},
                    {"ino": 0, "index": 0, "exclude": "0", "metadata": {"path": "/audio/intro.m4a?v=1"}},
                ]
            }
        }
        client.session.get.return_value = resp

        files = client.get_audio_files("item-1")
        self.assertEqual(len(files), 3)
        self.assertIn("/file/0?", files[0]["stream_url"])
        self.assertEqual(files[0]["ext"], "m4a")
        self.assertIn("/file/10?", files[1]["stream_url"])
        self.assertEqual(files[1]["ext"], "m4b")
        self.assertIn("/file/30?", files[2]["stream_url"])
        self.assertEqual(files[2]["ext"], "m4b")

    def test_duplicate_index_tie_breaks_by_disc_and_track(self):
        client = _make_abs_client()
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = {
            "media": {
                "audioFiles": [
                    {"ino": "b", "index": 1, "discNumFromMeta": 2, "trackNumFromMeta": 1},
                    {"ino": "a", "index": 1, "discNumFromMeta": 1, "trackNumFromMeta": 2},
                ]
            }
        }
        client.session.get.return_value = resp

        files = client.get_audio_files("item-dup")
        self.assertEqual(
            [f["stream_url"].split("/file/")[1].split("?")[0] for f in files],
            ["a", "b"],
        )

    def test_fallback_sort_uses_disc_and_track_and_places_missing_index_last(self):
        client = _make_abs_client()
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = {
            "media": {
                "audioFiles": [
                    {"ino": "no-idx", "disc": 1, "track": 1, "metadata": {"ext": ". ."}},
                    {"ino": "d2t1", "discNumFromMeta": 2, "trackNumFromMeta": 1, "metadata": {"filename": "disc2_track1.opus?tok=1"}},
                    {"ino": "d1t2", "disc": 1, "track": 2, "ext": ".ogg"},
                    {"ino": "d1t1-idx1", "discNumFromFilename": 1, "trackNumFromFilename": 1, "index": 1},
                ]
            }
        }
        client.session.get.return_value = resp

        files = client.get_audio_files("item-2")
        self.assertEqual(
            [f["stream_url"].split("/file/")[1].split("?")[0] for f in files],
            ["d1t1-idx1", "no-idx", "d1t2", "d2t1"],
        )
        self.assertEqual([f["ext"] for f in files], ["mp3", "mp3", "ogg", "opus"])

    def test_clear_finished_patches_progress_endpoint_with_position(self):
        client = _make_abs_client()
        resp = MagicMock()
        resp.status_code = 204
        client.session.patch.return_value = resp

        self.assertTrue(client.clear_finished("item-fin", current_time=250.0, duration=1000.0))
        client.session.patch.assert_called_once_with(
            "http://abs.local:13378/api/me/progress/item-fin",
            json={
                "isFinished": False,
                "hideFromContinueListening": False,
                "currentTime": 250.0,
                "progress": 0.25,
            },
            headers={"Authorization": "Bearer tok"},
            timeout=10,
        )

    def test_clear_finished_handles_unconfigured_error_and_exception(self):
        client = _make_abs_client()
        client.is_configured = lambda: False
        self.assertFalse(client.clear_finished("item-fin"))
        client.session.patch.assert_not_called()

        client.is_configured = lambda: True
        resp = MagicMock(status_code=500, text="server error")
        client.session.patch.return_value = resp
        self.assertFalse(client.clear_finished("item-fin"))

        client.session.patch.side_effect = RuntimeError("boom")
        self.assertFalse(client.clear_finished("item-fin"))


class TestABSFinishedRewind(unittest.TestCase):
    def setUp(self):
        writes_patch = patch.dict("src.services.write_tracker._recent_writes", clear=True)
        writes_patch.start()
        self.addCleanup(writes_patch.stop)

    def _make_sync_client(self, abs_client):
        sync_client = ABSSyncClient.__new__(ABSSyncClient)
        sync_client.abs_client = abs_client
        sync_client.transcriber = MagicMock()
        sync_client.ebook_parser = MagicMock()
        sync_client.alignment_service = None
        sync_client.abs_progress_offset = 0.0
        sync_client._abs_to_percentage = MagicMock(return_value=0.25)
        sync_client._stale_item_error_code = MagicMock(return_value=None)
        return sync_client

    def test_finished_rewind_clears_finished_before_session_update_without_credit(self):
        call_order = []
        abs_client = MagicMock()
        abs_client.get_progress.return_value = {
            "currentTime": 1000.0,
            "duration": 1000.0,
            "isFinished": True,
        }
        abs_client.clear_finished.side_effect = lambda item_id, **kw: (
            call_order.append(("clear", item_id, kw.get("current_time"), kw.get("duration"))),
            True,
        )[1]
        abs_client.update_progress.side_effect = lambda abs_id, ts, tl, **kw: (
            call_order.append(("update", abs_id, ts, tl)),
            {"success": True},
        )[1]

        sync_client = self._make_sync_client(abs_client)
        book = SimpleNamespace(abs_id="book-1", abs_title="Book", duration=1000.0, audio_source="ABS", transcript_file=None)
        req = UpdateProgressRequest(
            locator_result=LocatorResult(percentage=0.25),
            target_audio_ts=250.0,
            allow_rewind=True,
            listening_seconds=120.0,
        )

        with patch("src.sync_clients.abs_sync_client.user_preference_enabled", return_value=True):
            result = sync_client.update_progress(book, req)

        self.assertTrue(result.success)
        self.assertEqual(result.updated_state, {"ts": 250.0, "pct": 0.25})
        self.assertEqual(
            call_order,
            [("clear", "book-1", 250.0, 1000.0), ("update", "book-1", 250.0, 0.0)],
        )

    def test_finished_rewind_aborts_and_propagates_stale_error_if_clear_fails(self):
        abs_client = MagicMock()
        abs_client.get_progress.return_value = {
            "currentTime": 1000.0,
            "duration": 1000.0,
            "isFinished": True,
        }
        abs_client.clear_finished.return_value = False

        sync_client = self._make_sync_client(abs_client)
        sync_client._stale_item_error_code = MagicMock(return_value="ABS_ITEM_NOT_FOUND")
        book = SimpleNamespace(abs_id="book-1", abs_title="Book", duration=1000.0, audio_source="ABS", transcript_file=None)
        req = UpdateProgressRequest(
            locator_result=LocatorResult(percentage=0.25),
            target_audio_ts=250.0,
            allow_rewind=True,
        )

        result = sync_client.update_progress(book, req)
        self.assertFalse(result.success)
        self.assertEqual(result.error_code, "ABS_ITEM_NOT_FOUND")
        abs_client.update_progress.assert_not_called()
        self.assertEqual(write_tracker._recent_writes, {})

    def test_finished_at_end_does_not_clear_finished(self):
        abs_client = MagicMock()
        abs_client.get_progress.return_value = {
            "currentTime": 1000.0,
            "duration": 1000.0,
            "isFinished": True,
        }
        abs_client.update_progress.return_value = {"success": True}

        sync_client = self._make_sync_client(abs_client)
        book = SimpleNamespace(abs_id="book-1", abs_title="Book", duration=1000.0, audio_source="ABS", transcript_file=None)
        req = UpdateProgressRequest(
            locator_result=LocatorResult(percentage=1.0),
            target_audio_ts=1000.0,
            allow_rewind=True,
        )

        with patch("src.sync_clients.abs_sync_client.user_preference_enabled", return_value=False):
            result = sync_client.update_progress(book, req)

        self.assertTrue(result.success)
        abs_client.clear_finished.assert_not_called()

    def test_unfinished_rewind_does_not_clear_finished(self):
        abs_client = MagicMock()
        abs_client.get_progress.return_value = {
            "currentTime": 500.0,
            "duration": 1000.0,
            "isFinished": False,
        }
        abs_client.update_progress.return_value = {"success": True}

        sync_client = self._make_sync_client(abs_client)
        book = SimpleNamespace(abs_id="book-1", abs_title="Book", duration=1000.0, audio_source="ABS", transcript_file=None)
        req = UpdateProgressRequest(
            locator_result=LocatorResult(percentage=0.25),
            target_audio_ts=250.0,
            allow_rewind=True,
        )

        with patch("src.sync_clients.abs_sync_client.user_preference_enabled", return_value=False):
            result = sync_client.update_progress(book, req)

        self.assertTrue(result.success)
        abs_client.clear_finished.assert_not_called()

    def test_finished_without_allow_rewind_skips_without_clearing(self):
        abs_client = MagicMock()
        abs_client.get_progress.return_value = {
            "currentTime": 1000.0,
            "duration": 1000.0,
            "isFinished": True,
        }

        sync_client = self._make_sync_client(abs_client)
        book = SimpleNamespace(abs_id="book-1", abs_title="Book", duration=1000.0, audio_source="ABS", transcript_file=None)
        req = UpdateProgressRequest(
            locator_result=LocatorResult(percentage=0.25),
            target_audio_ts=250.0,
            allow_rewind=False,
        )

        result = sync_client.update_progress(book, req)
        self.assertTrue(result.skipped)
        abs_client.clear_finished.assert_not_called()
        abs_client.update_progress.assert_not_called()


    def test_rewind_from_manually_finished_without_duration_clears_finished(self):
        abs_client = MagicMock()
        abs_client.get_progress.return_value = {
            "currentTime": 0.0,
            "duration": 0,
            "isFinished": True,
        }
        abs_client.clear_finished.return_value = True
        abs_client.update_progress.return_value = {"success": True}

        sync_client = self._make_sync_client(abs_client)
        book = SimpleNamespace(abs_id="book-1", abs_title="Book", duration=None, audio_source="ABS", transcript_file=None)
        req = UpdateProgressRequest(
            locator_result=LocatorResult(percentage=0.25),
            target_audio_ts=250.0,
            allow_rewind=True,
            listening_seconds=45.0,
        )

        with patch("src.sync_clients.abs_sync_client.user_preference_enabled", return_value=True):
            result = sync_client.update_progress(book, req)

        self.assertTrue(result.success)
        abs_client.clear_finished.assert_called_once_with("book-1", current_time=250.0, duration=None)
        self.assertEqual(abs_client.update_progress.call_args.args[2], 0.0)


if __name__ == "__main__":
    unittest.main()
