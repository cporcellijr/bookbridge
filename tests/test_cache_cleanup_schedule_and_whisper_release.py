"""Tests for periodic cache_cleanup scheduling and LocalWhisperProvider model release."""

import tempfile
import unittest
import weakref
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

from src.utils.transcription_providers import LocalWhisperProvider, TranscriptionProvider
from src.web import sync_daemon as sync_daemon_mod


class _FakeJobBuilder:
    def __init__(self, registry, interval):
        self._registry = registry
        self._interval = interval
        self._unit = None

    @property
    def seconds(self):
        self._unit = "seconds"
        return self

    @property
    def minutes(self):
        self._unit = "minutes"
        return self

    @property
    def hours(self):
        self._unit = "hours"
        return self

    def do(self, fn):
        self._registry.append((self._interval, self._unit, fn))
        return self


class _FakeSchedule:
    def __init__(self):
        self.jobs = []

    def every(self, interval):
        return _FakeJobBuilder(self.jobs, interval)

    def run_pending(self):
        for _, _, fn in self.jobs:
            fn()


class TestSyncDaemonCacheCleanupSchedule(unittest.TestCase):
    def test_sync_daemon_runs_cleanup_at_startup_and_schedules_every_24_hours(self):
        sched = _FakeSchedule()
        cleanup_mock = Mock()
        fake_web = SimpleNamespace(
            SYNC_PERIOD_MINS=5,
            schedule=sched,
            manager=SimpleNamespace(
                run_sync_for_all_users=Mock(),
                check_pending_jobs=Mock(),
                flush_reading_sessions_for_all_users=Mock(),
                cleanup_cache=cleanup_mock,
            ),
            _mirror_kosync_logins_from_grimmory=Mock(),
            _suggestions_auto_scan_tick=Mock(),
            _reconcile_aligned_shelf=Mock(),
            _run_diagnostics_send=Mock(),
            _run_storyteller_library_hourly=Mock(),
            logger=Mock(),
            time=SimpleNamespace(sleep=Mock(side_effect=KeyboardInterrupt)),
        )

        with patch.object(sync_daemon_mod, "_WEB_MODULE", fake_web), \
             patch.object(sync_daemon_mod, "dispatch_audio_links", Mock()), \
             patch.object(sync_daemon_mod, "_reconcile_abs_collection", Mock()):
            with self.assertRaises(KeyboardInterrupt):
                sync_daemon_mod.sync_daemon()

        daily_jobs = [(interval, unit, fn) for interval, unit, fn in sched.jobs if interval == 24 and unit == "hours"]
        self.assertEqual(len(daily_jobs), 1)
        # Called once during startup and once via _FakeSchedule.run_pending()
        self.assertEqual(cleanup_mock.call_count, 2)

    def test_sync_daemon_tolerates_manager_without_cleanup_cache(self):
        sched = _FakeSchedule()
        fake_web = SimpleNamespace(
            SYNC_PERIOD_MINS=5,
            schedule=sched,
            manager=SimpleNamespace(
                run_sync_for_all_users=Mock(),
                check_pending_jobs=Mock(),
                flush_reading_sessions_for_all_users=Mock(),
            ),
            _mirror_kosync_logins_from_grimmory=Mock(),
            _suggestions_auto_scan_tick=Mock(),
            _reconcile_aligned_shelf=Mock(),
            _run_diagnostics_send=Mock(),
            _run_storyteller_library_hourly=Mock(),
            logger=Mock(),
            time=SimpleNamespace(sleep=Mock(side_effect=KeyboardInterrupt)),
        )

        with patch.object(sync_daemon_mod, "_WEB_MODULE", fake_web), \
             patch.object(sync_daemon_mod, "dispatch_audio_links", Mock()), \
             patch.object(sync_daemon_mod, "_reconcile_abs_collection", Mock()):
            with self.assertRaises(KeyboardInterrupt):
                sync_daemon_mod.sync_daemon()

        daily_jobs = [j for j in sched.jobs if j[0] == 24 and j[1] == "hours"]
        self.assertEqual(daily_jobs, [])


class TestLocalWhisperProviderRelease(unittest.TestCase):
    def test_release_clears_loaded_model_and_triggers_gc(self):
        provider = LocalWhisperProvider()
        provider._model = object()

        with patch("src.utils.transcription_providers.gc.collect") as gc_mock:
            provider.release()

        self.assertIsNone(provider._model)
        gc_mock.assert_called_once_with()

    def test_release_is_noop_when_model_not_loaded(self):
        provider = LocalWhisperProvider()
        self.assertIsNone(provider._model)

        with patch("src.utils.transcription_providers.gc.collect") as gc_mock:
            provider.release()

        gc_mock.assert_not_called()

    def test_base_provider_release_is_noop(self):
        class _DummyProvider(TranscriptionProvider):
            def transcribe(self, audio_path, progress_callback=None, language=None):
                return []

            def get_name(self):
                return "Dummy"

        _DummyProvider().release()

    def test_transcribe_clears_local_model_ref_on_exception(self):
        def _raise_boom(*args, **kwargs):
            raise RuntimeError("boom")

        class _FailingModel:
            supported_languages = ("en",)
            transcribe = staticmethod(_raise_boom)

        provider = LocalWhisperProvider()
        model = _FailingModel()
        provider._model = model
        ref = weakref.ref(model)
        del model

        try:
            provider.transcribe(Path("dummy.wav"))
        except RuntimeError:
            provider.release()
            self.assertIsNone(ref())

    def test_process_audio_releases_provider_and_ignores_release_error(self):
        from src.utils.transcriber import AudioTranscriber

        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            transcriber = AudioTranscriber(
                data_dir=data_dir,
                smil_extractor=Mock(),
                polisher=Mock(),
            )
            fake_chunk = data_dir / "audio_cache" / "whisper-release-book" / "part_000.wav"
            fake_chunk.parent.mkdir(parents=True, exist_ok=True)
            fake_chunk.write_bytes(b"RIFF0000WAVE")

            # Success path even if release() raises
            ok_provider = MagicMock()
            ok_provider.supports_raw_audio = False
            ok_provider.last_vad_filter = False
            ok_provider.transcribe.return_value = [
                {"start": 0.0, "end": 10.0, "text": "hello world", "words": [{"word": "hello", "start": 0.0, "end": 5.0}, {"word": "world", "start": 5.0, "end": 10.0}]}
            ]
            ok_provider.release.side_effect = RuntimeError("release boom")

            with patch("src.utils.transcriber.get_transcription_provider", return_value=ok_provider), \
                 patch.object(transcriber, "_cached_chunks", return_value=[fake_chunk]), \
                 patch.object(transcriber, "get_audio_duration", return_value=10.0), \
                 patch.object(transcriber, "_check_audio_coverage", return_value=None), \
                 patch.object(transcriber, "_prune_audio_cache", return_value=True):
                result = transcriber.process_audio("whisper-release-book", [{"stream_url": "http://x/1.m4b"}])

            self.assertEqual(len(result), 1)
            ok_provider.release.assert_called_once_with()

            # Failure path preserves original exception even if release() raises
            fail_provider = MagicMock()
            fail_provider.supports_raw_audio = False
            fail_provider.transcribe.side_effect = ValueError("decode boom")
            fail_provider.release.side_effect = RuntimeError("release boom")

            with patch("src.utils.transcriber.get_transcription_provider", return_value=fail_provider), \
                 patch.object(transcriber, "_cached_chunks", return_value=[fake_chunk]), \
                 patch.object(transcriber, "get_audio_duration", return_value=10.0):
                with self.assertRaisesRegex(ValueError, "decode boom"):
                    transcriber.process_audio("book-2", [{"stream_url": "http://x/1.m4b"}])

            fail_provider.release.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
