import unittest
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import MagicMock, patch, ANY
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

# Add project root to path
sys.path.insert(0, str(Path(__file__).parent.parent))

from src.db.models import Book
from src.services.forge_service import ForgeService
from src.utils.transcriber import AudioRejected
from tests._streamed_downloads import streams


class TestForgeService(unittest.TestCase):
    def setUp(self):
        self.mock_db = MagicMock()
        self.mock_abs = MagicMock()
        self.mock_booklore = MagicMock()
        self.mock_bookorbit = MagicMock()
        self.mock_storyteller = MagicMock()
        self.mock_library = MagicMock()
        self.mock_cwa = MagicMock()
        self.mock_library.cwa_client = self.mock_cwa
        self.mock_ebook_parser = MagicMock()
        self.mock_transcriber = MagicMock()
        self.mock_alignment = MagicMock()
        
        self.service = ForgeService(
            database_service=self.mock_db,
            abs_client=self.mock_abs,
            booklore_client=self.mock_booklore,
            storyteller_client=self.mock_storyteller,
            library_service=self.mock_library,
            ebook_parser=self.mock_ebook_parser,
            transcriber=self.mock_transcriber,
            alignment_service=self.mock_alignment,
            bookorbit_client=self.mock_bookorbit
        )
        
        # Suppress logging during tests
        self.logger_patch = patch('src.services.forge_service.logger')
        self.mock_logger = self.logger_patch.start()

    def tearDown(self):
        patch.stopall()

    def test_start_manual_forge(self):
        """Test starting a manual forge process."""
        # We process start_manual_forge which creates a thread targeting _forge_background_task
        with patch('threading.Thread') as mock_thread_cls:
            mock_thread_instance = MagicMock()
            mock_thread_cls.return_value = mock_thread_instance
            
            self.service.start_manual_forge(
                abs_id="abs456",
                text_item={"path": "other.epub"},
                title="Test Book 2",
                author="Test Author 2"
            )
            
            mock_thread_cls.assert_called_with(
                target=self.service._forge_background_task,
                args=("abs456", {"path": "other.epub"}, "Test Book 2", "Test Author 2"),
                daemon=True
            )
            mock_thread_instance.start.assert_called_once()

    def test_manual_forge_stops_before_staging_when_storyteller_is_unconfigured(self):
        self.mock_storyteller.is_configured.return_value = False

        with patch.object(self.service, "_copy_audio_files") as copy_audio:
            self.service._forge_background_task(
                abs_id="abs-1",
                text_item={"source": "Local File", "path": "unused.epub"},
                title="Unavailable Storyteller",
                author="Author",
            )

        copy_audio.assert_not_called()
        self.mock_storyteller.upload_epub.assert_not_called()
        self.assertFalse(any(
            call.args and "Storyteller is not configured" in str(call.args[0])
            for call in self.mock_logger.error.call_args_list
        ))

    def test_auto_forge_stops_before_staging_when_storyteller_is_unconfigured(self):
        self.mock_storyteller.is_configured.return_value = False
        db_book = MagicMock()
        self.mock_db.get_book.return_value = db_book

        with patch.object(self.service, "_copy_audio_files") as copy_audio:
            self.service._auto_forge_background_task(
                abs_id="abs-1",
                text_item={"source": "Local File", "path": "unused.epub"},
                title="Unavailable Storyteller",
                author="Author",
                original_filename="unused.epub",
                original_hash="hash",
            )

        copy_audio.assert_not_called()
        self.mock_storyteller.upload_epub.assert_not_called()
        self.assertEqual(db_book.status, "error")
        self.assertTrue(any(
            call.kwargs.get("last_error") == "Storyteller is not configured"
            for call in self.mock_db.update_latest_job.call_args_list
        ))
        self.assertFalse(any(
            call.args and "Storyteller is not configured" in str(call.args[0])
            for call in self.mock_logger.error.call_args_list
        ))

    def test_start_manual_forge_hardlink_passes_stage_mode_kwargs(self):
        with patch('threading.Thread') as mock_thread_cls:
            mock_thread_instance = MagicMock()
            mock_thread_cls.return_value = mock_thread_instance

            self.service.start_manual_forge(
                abs_id="abs456",
                text_item={"path": "other.epub"},
                title="Test Book 2",
                author="Test Author 2",
                stage_mode="hardlink",
            )

            mock_thread_cls.assert_called_with(
                target=self.service._forge_background_task,
                args=("abs456", {"path": "other.epub"}, "Test Book 2", "Test Author 2"),
                kwargs={"stage_mode": "hardlink"},
                daemon=True
            )
            mock_thread_instance.start.assert_called_once()

    def test_start_manual_forge_uses_client_bundle_worker(self):
        user_abs = MagicMock()
        user_booklore = MagicMock()
        user_storyteller = MagicMock()
        bundle = SimpleNamespace(
            abs_client=user_abs,
            booklore_client=user_booklore,
            storyteller_client=user_storyteller,
            library_service=self.mock_library,
            bookorbit_client=self.mock_bookorbit,
            sync_clients={"ABS": MagicMock()},
        )

        with patch('threading.Thread') as mock_thread_cls:
            self.service.start_manual_forge(
                abs_id="abs456",
                text_item={"path": "other.epub"},
                title="Test Book 2",
                author="Test Author 2",
                client_bundle=bundle,
            )

        target = mock_thread_cls.call_args.kwargs["target"]
        worker = target.__self__
        self.assertIs(worker.abs_client, user_abs)
        self.assertIs(worker.booklore_client, user_booklore)
        self.assertIs(worker.storyteller_client, user_storyteller)
        self.assertIs(worker.active_tasks, self.service.active_tasks)

    def test_start_manual_forge_booklore_audio_passes_audio_kwargs(self):
        with patch('threading.Thread') as mock_thread_cls:
            mock_thread_instance = MagicMock()
            mock_thread_cls.return_value = mock_thread_instance

            self.service.start_manual_forge(
                abs_id="booklore:42",
                text_item={"path": "other.epub"},
                title="BookLore Audio",
                author="Test Author 2",
                audio_source="BookLore",
                audio_source_id="42",
            )

            mock_thread_cls.assert_called_with(
                target=self.service._forge_background_task,
                args=("booklore:42", {"path": "other.epub"}, "BookLore Audio", "Test Author 2"),
                kwargs={"audio_source": "BookLore", "audio_source_id": "42"},
                daemon=True
            )
            mock_thread_instance.start.assert_called_once()

    def test_start_auto_forge_match(self):
        """Test starting auto forge match."""
        # Using mock threading
        with patch('threading.Thread') as mock_thread_cls:
            mock_thread_instance = MagicMock()
            mock_thread_cls.return_value = mock_thread_instance
            
            self.service.start_auto_forge_match(
                abs_id="abs789",
                text_item={"booklore_id": 1},
                title="Auto Book",
                author="Auto Author",
                original_filename="orig.epub",
                original_hash="hash123"
            )
            
            mock_thread_cls.assert_called_with(
                target=self.service._auto_forge_background_task,
                args=("abs789", {"booklore_id": 1}, "Auto Book", "Auto Author", "orig.epub", "hash123",
                      None, None),
                daemon=True
            )
            mock_thread_instance.start.assert_called_once()

    def test_start_auto_forge_match_hardlink_passes_stage_mode_kwargs(self):
        with patch('threading.Thread') as mock_thread_cls:
            mock_thread_instance = MagicMock()
            mock_thread_cls.return_value = mock_thread_instance

            self.service.start_auto_forge_match(
                abs_id="abs789",
                text_item={"booklore_id": 1},
                title="Auto Book",
                author="Auto Author",
                original_filename="orig.epub",
                original_hash="hash123",
                stage_mode="hardlink",
            )

            mock_thread_cls.assert_called_with(
                target=self.service._auto_forge_background_task,
                args=("abs789", {"booklore_id": 1}, "Auto Book", "Auto Author", "orig.epub", "hash123",
                      None, None),
                kwargs={"stage_mode": "hardlink"},
                daemon=True
            )
            mock_thread_instance.start.assert_called_once()

    def test_stage_local_file_prefers_hardlink_when_requested(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            source = tmp_path / "source.epub"
            dest = tmp_path / "dest.epub"
            source.write_bytes(b"source")

            with patch("src.services.forge_service.hardlink_file_to_path") as mock_link, patch(
                "src.services.forge_service.copy_file_to_path"
            ) as mock_copy:
                result = self.service._stage_local_file(source, dest, "hardlink", "Forge")

            self.assertEqual(result, "hardlink")
            mock_link.assert_called_once_with(source, dest)
            mock_copy.assert_not_called()

    def test_stage_local_file_hardlink_falls_back_to_copy(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            source = tmp_path / "source.epub"
            dest = tmp_path / "dest.epub"
            source.write_bytes(b"source")

            with patch(
                "src.services.forge_service.hardlink_file_to_path",
                side_effect=OSError("no hardlink"),
            ), patch("src.services.forge_service.copy_file_to_path") as mock_copy:
                result = self.service._stage_local_file(source, dest, "hardlink", "Forge")

            self.assertEqual(result, "copy")
            mock_copy.assert_called_once_with(source, dest)

    def test_booklore_hardlink_uses_local_exact_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            source = tmp_path / "exact.m4b"
            source.write_bytes(b"audio")
            dest_folder = tmp_path / "dest"
            self.service.ABS_AUDIO_ROOT = tmp_path
            self.mock_booklore.get_audiobook_info.return_value = {
                "tracks": [{"index": 0, "fileName": source.name, "extension": "m4b"}]
            }
            self.mock_booklore.get_book_by_id.return_value = {
                "id": "bl-1",
                "alternativeFormats": [
                    {"bookType": "AUDIOBOOK", "fileName": source.name, "filePath": str(source)}
                ],
            }

            with patch.object(self.service, "_stage_local_file", return_value="hardlink") as mock_stage:
                result = self.service._copy_booklore_audio_files("bl-1", dest_folder, stage_mode="hardlink")

            self.assertTrue(result)
            mock_stage.assert_called_once_with(
                source,
                dest_folder / "track_000.m4b",
                "hardlink",
                "Grimmory audio",
            )
            self.mock_booklore.download_book_to_path.assert_not_called()
            self.mock_booklore.download_audiobook_track.assert_not_called()

    def test_booklore_hardlink_uses_suffix_matched_local_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            local_root = tmp_path / "audiobooks"
            source = local_root / "Author" / "Series" / "suffix.m4b"
            source.parent.mkdir(parents=True, exist_ok=True)
            source.write_bytes(b"audio")
            dest_folder = tmp_path / "dest"
            self.service.ABS_AUDIO_ROOT = local_root
            self.mock_booklore.get_audiobook_info.return_value = {
                "tracks": [{"index": 0, "fileName": source.name, "extension": "m4b"}]
            }
            self.mock_booklore.get_book_by_id.return_value = {
                "id": "bl-1",
                "alternativeFormats": [
                    {
                        "bookType": "AUDIOBOOK",
                        "fileName": source.name,
                        "filePath": "/srv/booklore/Author/Series/suffix.m4b",
                    }
                ],
            }

            with patch.object(self.service, "_stage_local_file", return_value="hardlink") as mock_stage:
                result = self.service._copy_booklore_audio_files("bl-1", dest_folder, stage_mode="hardlink")

            self.assertTrue(result)
            mock_stage.assert_called_once_with(
                source,
                dest_folder / "track_000.m4b",
                "hardlink",
                "Grimmory audio",
            )
            self.mock_booklore.download_audiobook_track.assert_not_called()

    def test_booklore_hardlink_uses_filename_glob_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            local_root = tmp_path / "audiobooks"
            source = local_root / "nested" / "globbed.m4b"
            source.parent.mkdir(parents=True, exist_ok=True)
            source.write_bytes(b"audio")
            dest_folder = tmp_path / "dest"
            self.service.ABS_AUDIO_ROOT = local_root
            self.mock_booklore.get_audiobook_info.return_value = {
                "tracks": [{"index": 0, "fileName": source.name, "extension": "m4b"}]
            }
            self.mock_booklore.get_book_by_id.return_value = {
                "id": "bl-1",
                "alternativeFormats": [
                    {
                        "bookType": "AUDIOBOOK",
                        "fileName": source.name,
                        "filePath": "/missing/location/not-the-same.m4b",
                    }
                ],
            }

            with patch.object(self.service, "_stage_local_file", return_value="hardlink") as mock_stage:
                result = self.service._copy_booklore_audio_files("bl-1", dest_folder, stage_mode="hardlink")

            self.assertTrue(result)
            mock_stage.assert_called_once_with(
                source,
                dest_folder / "track_000.m4b",
                "hardlink",
                "Grimmory audio",
            )
            self.mock_booklore.download_audiobook_track.assert_not_called()

    def test_booklore_hardlink_falls_back_to_copy_when_link_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            source = tmp_path / "copy-fallback.m4b"
            source.write_bytes(b"audio")
            dest_folder = tmp_path / "dest"
            self.service.ABS_AUDIO_ROOT = tmp_path
            self.mock_booklore.get_audiobook_info.return_value = {
                "tracks": [{"index": 0, "fileName": source.name, "extension": "m4b"}]
            }
            self.mock_booklore.get_book_by_id.return_value = {
                "id": "bl-1",
                "alternativeFormats": [
                    {"bookType": "AUDIOBOOK", "fileName": source.name, "filePath": str(source)}
                ],
            }

            with patch(
                "src.services.forge_service.hardlink_file_to_path",
                side_effect=OSError("no hardlink"),
            ), patch("src.services.forge_service.copy_file_to_path") as mock_copy:
                result = self.service._copy_booklore_audio_files("bl-1", dest_folder, stage_mode="hardlink")

            self.assertTrue(result)
            mock_copy.assert_called_once_with(source, dest_folder / "track_000.m4b")
            self.mock_booklore.download_book_to_path.assert_not_called()
            self.mock_booklore.download_audiobook_track.assert_not_called()

    def test_booklore_hardlink_falls_back_to_download_when_local_resolution_incomplete(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            local_root = tmp_path / "audiobooks"
            existing = local_root / "track_a.m4b"
            existing.parent.mkdir(parents=True, exist_ok=True)
            existing.write_bytes(b"a")
            dest_folder = tmp_path / "dest"
            self.service.ABS_AUDIO_ROOT = local_root
            self.mock_booklore.get_audiobook_info.return_value = {
                "tracks": [
                    {"index": 0, "fileName": "track_a.m4b", "extension": "m4b"},
                    {"index": 1, "fileName": "track_b.m4b", "extension": "m4b"},
                ]
            }
            self.mock_booklore.get_book_by_id.return_value = {
                "id": "bl-1",
                "alternativeFormats": [
                    {"bookType": "AUDIOBOOK", "fileName": "track_a.m4b", "filePath": str(existing)},
                    {"bookType": "AUDIOBOOK", "fileName": "track_b.m4b", "filePath": "/missing/track_b.m4b"},
                ],
            }
            self.mock_booklore.download_audiobook_track.return_value = True

            result = self.service._copy_booklore_audio_files("bl-1", dest_folder, stage_mode="hardlink")

            self.assertTrue(result)
            self.assertEqual(self.mock_booklore.download_audiobook_track.call_count, 2)

    def test_booklore_single_stream_local_file_stages_as_track_000(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            source = tmp_path / "single-stream.m4b"
            source.write_bytes(b"audio")
            dest_folder = tmp_path / "dest"
            self.service.ABS_AUDIO_ROOT = tmp_path
            self.mock_booklore.get_audiobook_info.return_value = {
                "chapters": [{"title": "Chapter 1"}],
                "mimeType": "audio/mp4",
            }
            self.mock_booklore.get_book_by_id.return_value = {
                "id": "bl-1",
                "alternativeFormats": [
                    {"bookType": "AUDIOBOOK", "fileName": source.name, "filePath": str(source)}
                ],
            }

            result = self.service._copy_booklore_audio_files("bl-1", dest_folder, stage_mode="cleanup")

            self.assertTrue(result)
            self.assertEqual((dest_folder / "track_000.m4b").read_bytes(), b"audio")
            self.mock_booklore.download_book_to_path.assert_not_called()

    def test_manual_forge_uses_booklore_audio_staging_for_booklore_jobs(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            source_epub = tmp_path / "source.epub"
            source_epub.write_bytes(b"ebook")

            self.mock_storyteller.upload_epub.return_value = True
            self.mock_storyteller.upload_audio_file.return_value = True
            self.mock_storyteller.get_book_details.return_value = None

            with patch.object(self.service, "_copy_booklore_audio_files", return_value=False) as mock_booklore_copy, patch.object(
                self.service, "_copy_audio_files", return_value=True
            ) as mock_abs_copy, patch("src.services.forge_service.time.sleep", return_value=None):
                self.service._forge_background_task(
                    abs_id="booklore:42",
                    text_item={"source": "Local File", "path": str(source_epub)},
                    title="Auto Book",
                    author="Author",
                    audio_source="BookLore",
                    audio_source_id="42",
                )

            mock_booklore_copy.assert_called_once()
            mock_abs_copy.assert_not_called()

    def test_manual_forge_uploads_via_tus(self):
        """Manual forge should upload epub and audio files via TUS."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            patch.dict(os.environ, {"BOOKS_DIR": tmp}).start()
            source_epub = tmp_path / "source.epub"
            source_epub.write_bytes(b"ebook")

            def _copy_audio(_abs_id, dest_path, stage_mode="cleanup"):
                dest = Path(dest_path)
                dest.mkdir(parents=True, exist_ok=True)
                (dest / "audio.mp3").write_bytes(b"audio")
                return True

            self.mock_storyteller.upload_epub.return_value = True
            self.mock_storyteller.upload_audio_file.return_value = True
            self.mock_storyteller.get_book_details.return_value = None

            with patch.object(self.service, "_copy_audio_files", side_effect=_copy_audio), patch(
                "src.services.forge_service.time.sleep", return_value=None
            ):
                self.service._forge_background_task(
                    abs_id="abs-1",
                    text_item={"source": "Local File", "path": str(source_epub)},
                    title="Auto Book",
                    author="Author",
                )

            self.mock_storyteller.upload_epub.assert_called_once()
            self.mock_storyteller.upload_audio_file.assert_called_once()

    def test_manual_forge_accepts_grimmory_text_source_alias(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)

            def _copy_audio(_abs_id, dest_path, stage_mode="cleanup"):
                dest = Path(dest_path)
                dest.mkdir(parents=True, exist_ok=True)
                (dest / "audio.mp3").write_bytes(b"audio")
                return True

            self.mock_booklore.download_book.return_value = b"ebook"
            self.mock_storyteller.upload_epub.return_value = True
            self.mock_storyteller.upload_audio_file.return_value = True
            self.mock_storyteller.get_book_details.return_value = None

            with patch.object(self.service, "_copy_audio_files", side_effect=_copy_audio), patch(
                "src.services.forge_service.time.sleep", return_value=None
            ):
                self.service._forge_background_task(
                    abs_id="abs-1",
                    text_item={"source": "Grimmory", "booklore_id": "42"},
                    title="Auto Book",
                    author="Author",
                )

            self.mock_booklore.download_book.assert_called_once_with("42")
            logged_errors = " ".join(
                str(call.args[0]) for call in self.mock_logger.error.call_args_list if call.args
            )
            self.assertNotIn("Unknown text source", logged_errors)

    def test_manual_forge_still_accepts_booklore_text_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)

            def _copy_audio(_abs_id, dest_path, stage_mode="cleanup"):
                dest = Path(dest_path)
                dest.mkdir(parents=True, exist_ok=True)
                (dest / "audio.mp3").write_bytes(b"audio")
                return True

            self.mock_booklore.download_book.return_value = b"ebook"
            self.mock_storyteller.upload_epub.return_value = True
            self.mock_storyteller.upload_audio_file.return_value = True
            self.mock_storyteller.get_book_details.return_value = None

            with patch.object(self.service, "_copy_audio_files", side_effect=_copy_audio), patch(
                "src.services.forge_service.time.sleep", return_value=None
            ):
                self.service._forge_background_task(
                    abs_id="abs-1",
                    text_item={"source": "Booklore", "booklore_id": "77"},
                    title="Auto Book",
                    author="Author",
                )

            self.mock_booklore.download_book.assert_called_once_with("77")

    def _write_storyteller_manifest(self, base_dir: Path) -> str:
        manifest_dir = base_dir / "storyteller_manifest"
        manifest_dir.mkdir(parents=True, exist_ok=True)
        chapter_file = manifest_dir / "00000-00001.json"
        chapter_payload = {
            "transcript": "hello world",
            "wordTimeline": [
                {
                    "startTime": 0.0,
                    "endTime": 0.5,
                    "startOffsetUtf16": 0,
                    "endOffsetUtf16": 5
                }
            ]
        }
        chapter_file.write_text(json.dumps(chapter_payload), encoding="utf-8")
        manifest = {
            "format": "storyteller_manifest",
            "duration": 10.0,
            "chapters": [
                {
                    "index": 0,
                    "file": chapter_file.name,
                    "start": 0.0,
                    "end": 10.0
                }
            ]
        }
        manifest_path = manifest_dir / "manifest.json"
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        return str(manifest_path)

    def _run_auto_forge_pipeline(
        self,
        text_item: dict,
        stage_mode: str = "cleanup",
        ingest_manifest: str = None,
        storyteller_alignment_ok: bool = False,
        smil_transcript=None,
        whisper_transcript=None,
        audio_source: str = None,
        audio_source_id: str = None,
        staged_audio: bool = True,
        patch_ingest: bool = True,
        owner_user_id=None,
    ):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            epub_cache_dir = tmp_path / "epub_cache"
            # The staging dir stands in for the library: a local source outside
            # the configured roots is refused (see test_forge_local_path_containment).
            patch.dict(os.environ, {"BOOKS_DIR": tmp}).start()

            title = "Auto Book"

            source_epub = tmp_path / "source.epub"
            source_epub.write_bytes(b"source")
            if text_item.get("source") == "Local File" and not text_item.get("path"):
                text_item["path"] = str(source_epub)

            def _copy_audio(_abs_id, dest_path, stage_mode="cleanup"):
                dest = Path(dest_path)
                dest.mkdir(parents=True, exist_ok=True)
                if staged_audio:
                    (dest / "part_001.mp3").write_bytes(b"audio")
                return True

            self.service._copy_audio_files = MagicMock(side_effect=_copy_audio)
            self.mock_ebook_parser.epub_cache_dir = epub_cache_dir
            self.mock_ebook_parser.extract_text_and_map.return_value = ("full text", {})
            self.mock_alignment.align_storyteller_and_store.return_value = storyteller_alignment_ok
            self.mock_alignment.align_and_store.return_value = True
            if smil_transcript is None:
                self.mock_transcriber.transcribe_from_smil.return_value = [{"ts": 0.0, "char": 0}]
            else:
                self.mock_transcriber.transcribe_from_smil.return_value = smil_transcript
            self.mock_transcriber.process_audio.return_value = whisper_transcript

            self.mock_abs.get_item_details.return_value = {
                "media": {"chapters": [{"start": 0.0, "end": 5.0}]}
            }
            self.mock_abs.get_audio_files.return_value = [{"stream_url": "http://audio.test/1.mp3", "ext": "mp3"}]
            self.mock_abs.add_to_collection.return_value = True
            self.mock_booklore.add_to_shelf.return_value = True

            self.mock_storyteller.upload_epub.return_value = True
            self.mock_storyteller.upload_audio_file.return_value = True
            self.mock_storyteller.trigger_processing.return_value = True
            self.mock_storyteller.get_book_details.return_value = {
                "title": title,
                "ebook": {"filepath": "/storyteller/library/Auto Book/Auto Book.epub", "missing": 0},
                "audiobook": {"filepath": "/storyteller/library/Auto Book", "missing": 0},
                "readaloud": {
                    "status": "ALIGNED",
                    "currentStage": "SYNC_CHAPTERS",
                    "stageProgress": 1,
                },
                "alignedAt": "2026-03-25T17:28:56.000Z",
            }
            self.mock_storyteller.add_to_collection_by_uuid.return_value = True
            self.mock_storyteller.add_to_collection.return_value = True

            def _download_storyteller_book(_uuid, output_path, polling=False):
                output = Path(output_path)
                output.parent.mkdir(parents=True, exist_ok=True)
                output.write_bytes(b"artifact")
                return True

            self.mock_storyteller.download_book.side_effect = _download_storyteller_book

            db_book = MagicMock()
            db_book.user_id = owner_user_id
            self.mock_db.get_book.return_value = db_book
            self.mock_db.save_book.return_value = db_book

            with ExitStack() as stack:
                stack.enter_context(
                    patch.dict(
                        os.environ,
                        {
                            "ABS_COLLECTION_NAME": "Synced with KOReader",
                            "BOOKLORE_SHELF_NAME": "Kobo",
                        },
                        clear=False,
                    )
                )
                stack.enter_context(patch("src.services.forge_service.time.sleep", return_value=None))
                if patch_ingest:
                    stack.enter_context(
                        patch(
                            "src.services.forge_service.ingest_storyteller_transcripts",
                            return_value=ingest_manifest,
                        )
                    )
                self.service._auto_forge_background_task(
                    abs_id="abs-1",
                    text_item=text_item,
                    title=title,
                    author="Auto Author",
                    original_filename="orig.epub",
                    original_hash="hash123",
                    audio_source=audio_source,
                    audio_source_id=audio_source_id,
                    stage_mode=stage_mode,
                )

            return db_book

    def test_auto_forge_cwa_falls_back_to_cwa_id_lookup(self):
        """Auto-forge should use CWA ID lookup when no direct download URL is provided."""
        def _download_cwa(url, output_path):
            Path(output_path).write_bytes(b"source")
            return True

        self.mock_cwa.download_ebook.side_effect = _download_cwa
        self.mock_cwa.get_book_by_id.return_value = {"download_url": "http://example.test/book.epub"}

        self._run_auto_forge_pipeline(
            text_item={"source": "CWA", "cwa_id": "123", "download_url": ""},
            ingest_manifest=None,
            storyteller_alignment_ok=False,
        )

        self.mock_cwa.get_book_by_id.assert_called_once_with("123")
        self.mock_cwa.download_ebook.assert_any_call("http://example.test/book.epub", ANY)

    def test_auto_forge_accepts_grimmory_text_source_alias(self):
        self.mock_booklore.download_book.return_value = b"source"

        self._run_auto_forge_pipeline(
            text_item={"source": "Grimmory", "booklore_id": "123"},
            ingest_manifest=None,
            storyteller_alignment_ok=False,
        )

        self.mock_booklore.download_book.assert_called_once_with("123")

    def test_auto_forge_accepts_bookorbit_text_source(self):
        self.mock_bookorbit.download_ebook_to_path.side_effect = streams(b"source")

        self._run_auto_forge_pipeline(
            text_item={"source": "BookOrbit", "bookorbit_id": "42"},
            ingest_manifest=None,
            storyteller_alignment_ok=False,
        )

        self.mock_bookorbit.download_ebook_to_path.assert_called_once_with("42", None, ANY)

    def test_auto_forge_uses_storyteller_uuid_collection_path(self):
        """Auto-forge should add Storyteller books to collection by UUID when available."""
        self._run_auto_forge_pipeline(
            text_item={"source": "Local File"},
            ingest_manifest=None,
            storyteller_alignment_ok=False,
        )

        self.mock_storyteller.add_to_collection_by_uuid.assert_called_once()
        self.mock_storyteller.add_to_collection.assert_not_called()

    def test_auto_forge_uses_the_owners_collection_name_not_the_admins(self):
        """The forge thread has no ambient user, so the owner's own name must be read directly."""
        self.mock_db.get_user_credentials.return_value = {"ABS_COLLECTION_NAME": "Reader Shelf"}

        self._run_auto_forge_pipeline(
            text_item={"source": "Local File"},
            ingest_manifest=None,
            storyteller_alignment_ok=False,
            owner_user_id=2,
        )

        self.mock_db.get_user_credentials.assert_called_with(2)
        self.mock_abs.add_to_collection.assert_called_once_with("abs-1", "Reader Shelf")

    def test_auto_forge_uses_storyteller_alignment_before_smil(self):
        """Storyteller transcript alignment should run first; SMIL is fallback only."""
        with tempfile.TemporaryDirectory() as tmp:
            manifest_path = self._write_storyteller_manifest(Path(tmp))
            with patch("src.services.forge_service.ingest_storyteller_transcripts", return_value=manifest_path) as mock_ingest:
                self._run_auto_forge_pipeline(
                    text_item={"source": "Local File"},
                    ingest_manifest=manifest_path,
                    storyteller_alignment_ok=True,
                    patch_ingest=False,
                )

        self.mock_alignment.align_storyteller_and_store.assert_called_once()
        self.mock_transcriber.transcribe_from_smil.assert_not_called()
        self.mock_alignment.align_and_store.assert_not_called()
        self.assertEqual(mock_ingest.call_args.kwargs["storyteller_title"], "Auto Book")

    def test_auto_forge_falls_back_to_whisper_when_smil_rejected(self):
        """Auto-forge should run Whisper fallback if SMIL returns no transcript."""
        with patch("src.services.forge_service.ebook_language_hint", return_value="ru"):
            self._run_auto_forge_pipeline(
                text_item={"source": "Local File"},
                ingest_manifest=None,
                storyteller_alignment_ok=False,
                smil_transcript=[],
                whisper_transcript=[{"start": 0.0, "end": 1.0, "text": "hello"}],
            )

        self.mock_abs.get_audio_files.assert_not_called()
        self.mock_transcriber.process_audio.assert_called_once()
        self.assertEqual(self.mock_transcriber.process_audio.call_args.kwargs["language"], "ru")  # #617
        self.mock_alignment.align_and_store.assert_called_once()

    def test_auto_forge_uses_smil_and_skips_whisper_when_smil_available(self):
        """Auto-forge should not call Whisper when SMIL transcript is valid."""
        self._run_auto_forge_pipeline(
            text_item={"source": "Local File"},
            ingest_manifest=None,
            storyteller_alignment_ok=False,
            smil_transcript=[{"start": 0.0, "end": 1.0, "text": "from smil"}],
            whisper_transcript=[{"start": 0.0, "end": 1.0, "text": "from whisper"}],
        )

        self.mock_transcriber.process_audio.assert_not_called()
        self.mock_alignment.align_and_store.assert_called_once()

    def test_auto_forge_sets_error_status_on_pipeline_failure(self):
        """Auto-forge should set book status to error when pipeline fails."""
        db_book = self._run_auto_forge_pipeline(
            text_item={"source": "Local File"},
            ingest_manifest=None,
            storyteller_alignment_ok=False,
            smil_transcript=[],
            whisper_transcript=[],
        )

        self.assertEqual(db_book.status, "error")

    def test_auto_forge_completion_fires_readalong_hook_on_success(self):
        """Wires _maybe_generate_readalong_epub into the real completion path
        (Phase 6b) -- the same place _automatch_progress_trackers already
        runs, right after the successful DB write."""
        with patch.object(self.service, "_maybe_generate_readalong_epub") as mock_hook:
            db_book = self._run_auto_forge_pipeline(
                text_item={"source": "Local File"},
                ingest_manifest=None,
                storyteller_alignment_ok=False,
                smil_transcript=[{"start": 0.0, "end": 1.0, "text": "from smil"}],
                whisper_transcript=None,
            )
        mock_hook.assert_called_once_with(db_book)

    def test_auto_forge_completion_does_not_fire_readalong_hook_on_pipeline_failure(self):
        with patch.object(self.service, "_maybe_generate_readalong_epub") as mock_hook:
            self._run_auto_forge_pipeline(
                text_item={"source": "Local File"},
                ingest_manifest=None,
                storyteller_alignment_ok=False,
                smil_transcript=[],
                whisper_transcript=[],
            )
        mock_hook.assert_not_called()

    def test_auto_forge_booklore_hardlink_mode_forwards_to_booklore_staging(self):
        with patch.object(self.service, "_copy_booklore_audio_files", return_value=True) as mock_copy_booklore, patch.object(
            self.service, "_copy_audio_files", return_value=True
        ) as mock_copy_abs:
            self._run_auto_forge_pipeline(
                text_item={"source": "Local File"},
                stage_mode="hardlink",
                ingest_manifest=None,
                storyteller_alignment_ok=False,
                audio_source="BookLore",
                audio_source_id="bl-1",
            )

        mock_copy_booklore.assert_called_once()
        self.assertEqual(mock_copy_booklore.call_args.args[0], "bl-1")
        self.assertEqual(mock_copy_booklore.call_args.kwargs["stage_mode"], "hardlink")
        mock_copy_abs.assert_not_called()

    def test_poll_auto_forge_completion_api_metadata_does_not_mark_complete(self):
        """Metadata readiness alone should not mark auto-forge complete."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            epub_cache = tmp_path / "epub_cache"
            epub_cache.mkdir(parents=True, exist_ok=True)

            st_client = MagicMock()
            st_client.get_book_details.return_value = {
                "readaloud": {"filepath": "/storyteller/output/readaloud.epub"}
            }

            result = self.service._poll_auto_forge_completion(
                st_client=st_client,
                book_uuid="uuid-1",
                title="Auto Book",
                chapters=[],
                epub_cache=epub_cache,
                processing_triggered=True,
                poll_count=1,
            )

            self.assertIsNone(result["completion_method"])
            self.assertIsNone(result["readaloud_status"])
            self.assertFalse(result["terminal_error"])
            st_client.download_book.assert_not_called()

    def test_poll_auto_forge_completion_does_not_trigger_before_processing_ready(self):
        """Auto-forge should delay /process until Storyteller exposes linked ebook and audiobook."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            epub_cache = tmp_path / "epub_cache"
            epub_cache.mkdir(parents=True, exist_ok=True)

            st_client = MagicMock()
            st_client.get_book_details.return_value = {
                "ebook": {"filepath": "/storyteller/library/Auto Book/Auto Book.epub", "missing": 0}
            }

            result = self.service._poll_auto_forge_completion(
                st_client=st_client,
                book_uuid="uuid-1",
                title="Auto Book",
                chapters=[],
                epub_cache=epub_cache,
                processing_triggered=False,
                poll_count=4,
            )

            st_client.trigger_processing.assert_not_called()
            self.assertFalse(result["processing_triggered"])

    def test_poll_auto_forge_completion_triggers_when_processing_ready(self):
        """Auto-forge should trigger processing once Storyteller reports both links ready."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            epub_cache = tmp_path / "epub_cache"
            epub_cache.mkdir(parents=True, exist_ok=True)

            st_client = MagicMock()
            st_client.get_book_details.return_value = {
                "ebook": {"filepath": "/storyteller/library/Auto Book/Auto Book.epub", "missing": 0},
                "audiobook": {"filepath": "/storyteller/library/Auto Book", "missing": 0},
            }

            result = self.service._poll_auto_forge_completion(
                st_client=st_client,
                book_uuid="uuid-1",
                title="Auto Book",
                chapters=[],
                epub_cache=epub_cache,
                processing_triggered=False,
                poll_count=4,
            )

            st_client.trigger_processing.assert_called_once_with("uuid-1")
            self.assertTrue(result["processing_triggered"])

    def test_poll_auto_forge_completion_marks_complete_when_aligned_even_if_transcripts_incomplete(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            epub_cache = tmp_path / "epub_cache"
            epub_cache.mkdir(parents=True, exist_ok=True)

            st_client = MagicMock()
            st_client.get_book_details.return_value = {
                "title": "Auto Book",
                "ebook": {"filepath": "/storyteller/library/Auto Book/Auto Book.epub", "missing": 0},
                "audiobook": {"filepath": "/storyteller/library/Auto Book", "missing": 0},
                "readaloud": {
                    "filepath": "/storyteller/library/Auto Book/Auto Book (readaloud).epub",
                    "status": "ALIGNED",
                    "currentStage": "SYNC_CHAPTERS",
                    "stageProgress": 1,
                },
                "alignedAt": "2026-03-25T17:28:56.000Z",
            }

            result = self.service._poll_auto_forge_completion(
                st_client=st_client,
                book_uuid="uuid-1",
                title="Auto Book",
                chapters=[],
                epub_cache=epub_cache,
                processing_triggered=True,
                poll_count=4,
            )

            self.assertEqual(result["completion_method"], "storyteller_aligned")
            self.assertEqual(result["readaloud_status"], "ALIGNED")
            self.assertEqual(result["aligned_at"], "2026-03-25T17:28:56.000Z")
            self.assertFalse(result["terminal_error"])
            st_client.download_book.assert_not_called()

    def test_poll_auto_forge_completion_requires_aligned_at(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            epub_cache = tmp_path / "epub_cache"
            epub_cache.mkdir(parents=True, exist_ok=True)

            st_client = MagicMock()
            st_client.get_book_details.return_value = {
                "ebook": {"filepath": "/storyteller/library/Auto Book/Auto Book.epub", "missing": 0},
                "audiobook": {"filepath": "/storyteller/library/Auto Book", "missing": 0},
                "readaloud": {
                    "status": "ALIGNED",
                    "currentStage": "SYNC_CHAPTERS",
                    "stageProgress": 1,
                },
            }

            result = self.service._poll_auto_forge_completion(
                st_client=st_client,
                book_uuid="uuid-1",
                title="Auto Book",
                chapters=[],
                epub_cache=epub_cache,
                processing_triggered=True,
                poll_count=4,
            )

            self.assertIsNone(result["completion_method"])
            self.assertEqual(result["readaloud_status"], "ALIGNED")
            self.assertIsNone(result["aligned_at"])
            self.assertFalse(result["terminal_error"])
            st_client.download_book.assert_not_called()

    def test_poll_auto_forge_completion_error_returns_terminal_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            epub_cache = tmp_path / "epub_cache"
            epub_cache.mkdir(parents=True, exist_ok=True)

            st_client = MagicMock()
            st_client.get_book_details.return_value = {
                "ebook": {"filepath": "/storyteller/library/Auto Book/Auto Book.epub", "missing": 0},
                "audiobook": {"filepath": "/storyteller/library/Auto Book", "missing": 0},
                "readaloud": {
                    "status": "ERROR",
                    "currentStage": "SYNC_CHAPTERS",
                    "stageProgress": 1.25,
                },
            }

            result = self.service._poll_auto_forge_completion(
                st_client=st_client,
                book_uuid="uuid-1",
                title="Auto Book",
                chapters=[],
                epub_cache=epub_cache,
                processing_triggered=True,
                poll_count=4,
            )

            self.assertIsNone(result["completion_method"])
            self.assertEqual(result["readaloud_status"], "ERROR")
            self.assertTrue(result["terminal_error"])
            self.assertEqual(result["terminal_error_reason"], "readaloud_error")
            st_client.download_book.assert_not_called()

    def test_poll_auto_forge_completion_non_aligned_status_does_not_complete(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            epub_cache = tmp_path / "epub_cache"
            epub_cache.mkdir(parents=True, exist_ok=True)

            st_client = MagicMock()
            st_client.get_book_details.return_value = {
                "ebook": {"filepath": "/storyteller/library/Auto Book/Auto Book.epub", "missing": 0},
                "audiobook": {"filepath": "/storyteller/library/Auto Book", "missing": 0},
                "readaloud": {
                    "status": "PROCESSING",
                    "currentStage": "SYNC_CHAPTERS",
                    "stageProgress": 0.87,
                },
                "alignedAt": "2026-03-25T17:28:56.000Z",
            }

            result = self.service._poll_auto_forge_completion(
                st_client=st_client,
                book_uuid="uuid-1",
                title="Auto Book",
                chapters=[],
                epub_cache=epub_cache,
                processing_triggered=True,
                poll_count=4,
            )

            self.assertIsNone(result["completion_method"])
            self.assertEqual(result["readaloud_status"], "PROCESSING")
            self.assertFalse(result["terminal_error"])
            st_client.download_book.assert_not_called()

    def test_auto_forge_waits_for_storyteller_processing_readiness_before_trigger(self):
        """Auto-forge should poll readiness instead of triggering immediately on UUID discovery."""
        responses = [
            None,
            {
                "ebook": {"filepath": "/storyteller/library/Auto Book/Auto Book.epub", "missing": 0}
            },
            {
                "title": "Auto Book",
                "ebook": {"filepath": "/storyteller/library/Auto Book/Auto Book.epub", "missing": 0},
                "audiobook": {"filepath": "/storyteller/library/Auto Book", "missing": 0},
                "readaloud": {
                    "status": "ALIGNED",
                    "currentStage": "SYNC_CHAPTERS",
                    "stageProgress": 1,
                },
                "alignedAt": "2026-03-25T17:28:56.000Z",
            },
        ]

        def _next_details(*_args, **_kwargs):
            if len(responses) > 1:
                return responses.pop(0)
            return responses[0]

        self.mock_storyteller.get_book_details.side_effect = _next_details

        self._run_auto_forge_pipeline(
            text_item={"source": "Local File"},
            ingest_manifest=None,
            storyteller_alignment_ok=False,
        )

        self.assertGreaterEqual(self.mock_storyteller.get_book_details.call_count, 3)
        self.mock_storyteller.trigger_processing.assert_called_once()

    def test_auto_forge_uploads_epub_and_audio_via_tus(self):
        """Auto-forge should call upload_epub and upload_audio_file via TUS."""
        self._run_auto_forge_pipeline(
            text_item={"source": "Local File"},
            ingest_manifest=None,
            storyteller_alignment_ok=False,
        )

        self.mock_storyteller.upload_epub.assert_called_once()
        self.mock_storyteller.upload_audio_file.assert_called_once()

    def test_auto_forge_persists_wait_state_and_storyteller_uuid(self):
        """Forge & Match should leave durable wait state before the long Storyteller poll."""
        db_book = self._run_auto_forge_pipeline(
            text_item={"source": "Local File"},
            ingest_manifest=None,
            storyteller_alignment_ok=False,
        )

        book_uuid = self.mock_storyteller.upload_epub.call_args.args[1]
        self.assertEqual(db_book.storyteller_uuid, book_uuid)
        self.assertEqual(db_book.status, "active")

        progress_values = [
            call.kwargs.get("progress")
            for call in self.mock_db.update_latest_job.call_args_list
            if call.args and call.args[0] == "abs-1" and "progress" in call.kwargs
        ]
        self.assertIn(0.25, progress_values)
        self.assertIn(0.35, progress_values)
        self.assertIn(1.0, progress_values)

    def test_auto_forge_times_out_when_completion_never_confirmed(self):
        """Auto-forge should enter recovery and eventually time out if completion is never confirmed."""
        with patch.object(
            self.service,
            "_poll_auto_forge_completion",
            return_value={
                "processing_triggered": True,
                "completion_method": None,
                "readaloud_status": "PROCESSING",
                "aligned_at": None,
                "terminal_error": False,
                "terminal_error_reason": None,
                "storyteller_title": "Auto Book",
            },
        ), patch.dict(
            os.environ,
            {"STORYTELLER_RECOVERY_MAX_WAIT_SECONDS": "0"},
            clear=False,
        ):
            self.service.storyteller_recovery_max_wait_seconds = 0
            db_book = self._run_auto_forge_pipeline(
                text_item={"source": "Local File"},
                ingest_manifest=None,
                storyteller_alignment_ok=False,
                smil_transcript=[],
                whisper_transcript=[],
            )

        self.assertEqual(db_book.status, "forging")

    def test_auto_forge_fails_fast_when_storyteller_reports_error(self):
        with patch.object(
            self.service,
            "_poll_auto_forge_completion",
            return_value={
                "processing_triggered": True,
                "completion_method": None,
                "readaloud_status": "ERROR",
                "aligned_at": None,
                "terminal_error": True,
                "terminal_error_reason": "readaloud_error",
                "storyteller_title": "Auto Book",
            },
        ):
            db_book = self._run_auto_forge_pipeline(
                text_item={"source": "Local File"},
                ingest_manifest=None,
                storyteller_alignment_ok=False,
            )

        self.assertEqual(db_book.status, "error")
        self.mock_storyteller.download_book.assert_not_called()

    def test_auto_forge_whisper_fallback_prefers_staged_audio(self):
        self._run_auto_forge_pipeline(
            text_item={"source": "Local File"},
            ingest_manifest=None,
            storyteller_alignment_ok=False,
            smil_transcript=[],
            whisper_transcript=[{"start": 0.0, "end": 1.0, "text": "hello"}],
        )

        audio_inputs = self.mock_transcriber.process_audio.call_args.args[1]
        self.assertTrue(audio_inputs)
        self.assertIn("local_path", audio_inputs[0])
        self.mock_abs.get_audio_files.assert_not_called()

    def test_auto_forge_whisper_fallback_uses_booklore_source_for_booklore_jobs(self):
        def _copy_booklore(_book_id, dest_path, stage_mode="cleanup"):
            dest = Path(dest_path)
            dest.mkdir(parents=True, exist_ok=True)
            if "whisper_source_audio" in str(dest):
                (dest / "part_001.m4b").write_bytes(b"audio")
            return True

        with patch.object(self.service, "_copy_booklore_audio_files", side_effect=_copy_booklore):
            self._run_auto_forge_pipeline(
                text_item={"source": "Local File"},
                ingest_manifest=None,
                storyteller_alignment_ok=False,
                smil_transcript=[],
                whisper_transcript=[{"start": 0.0, "end": 1.0, "text": "hello"}],
                audio_source="BookLore",
                audio_source_id="bl-1",
                staged_audio=False,
            )

        audio_inputs = self.mock_transcriber.process_audio.call_args.args[1]
        self.assertTrue(audio_inputs)
        self.assertIn("local_path", audio_inputs[0])
        self.mock_abs.get_audio_files.assert_not_called()

    def test_auto_forge_whisper_fallback_uses_abs_audio_for_abs_jobs(self):
        self.mock_abs.get_audio_files.return_value = [{"stream_url": "http://audio.test/1.mp3", "ext": "mp3"}]

        self._run_auto_forge_pipeline(
            text_item={"source": "Local File"},
            ingest_manifest=None,
            storyteller_alignment_ok=False,
            smil_transcript=[],
            whisper_transcript=[{"start": 0.0, "end": 1.0, "text": "hello"}],
            staged_audio=False,
        )

        self.mock_abs.get_audio_files.assert_called_once_with("abs-1")


class TestShelveForgedEbook(unittest.TestCase):
    def setUp(self):
        env = {k: v for k, v in os.environ.items()
               if k not in ("BOOKLORE_SHELF_NAME", "BOOKORBIT_SHELF_NAME")}
        env_patcher = patch.dict(os.environ, env, clear=True)
        env_patcher.start()
        self.addCleanup(env_patcher.stop)
        self.mock_booklore = MagicMock()
        self.mock_booklore._creds = {"BOOKLORE_SHELF_NAME": "Reading"}
        self.mock_bookorbit = MagicMock()
        self.service = ForgeService(
            database_service=MagicMock(),
            abs_client=MagicMock(),
            booklore_client=self.mock_booklore,
            storyteller_client=MagicMock(),
            library_service=MagicMock(),
            ebook_parser=MagicMock(),
            transcriber=MagicMock(),
            alignment_service=MagicMock(),
            bookorbit_client=self.mock_bookorbit,
        )

    def _book(self, ebook_source=None, ebook_source_id=None):
        book = MagicMock()
        book.ebook_source = ebook_source
        book.ebook_source_id = ebook_source_id
        return book

    def test_skips_grimmory_when_not_configured(self):
        self.mock_booklore.is_configured.return_value = False
        self.service._shelve_forged_ebook(self._book(), "book.epub")
        self.mock_booklore.add_to_shelf.assert_not_called()
        self.mock_bookorbit.add_to_shelf.assert_not_called()
        self.mock_bookorbit.add_book_id_to_shelf.assert_not_called()

    def test_shelves_on_grimmory_when_configured(self):
        # The explicit per-user shelf is resolved before the API is called.
        self.mock_booklore.is_configured.return_value = True
        self.service._shelve_forged_ebook(self._book(ebook_source="Booklore"), "book.epub")
        self.mock_booklore.add_to_shelf.assert_called_once_with("book.epub", "Reading")
        self.mock_bookorbit.add_book_id_to_shelf.assert_not_called()

    def test_blank_grimmory_forge_shelf_is_disabled(self):
        self.mock_booklore._creds = {"BOOKLORE_SHELF_NAME": ""}
        self.service._shelve_forged_ebook(self._book(ebook_source="Booklore", ebook_source_id="42"), "book.epub")
        self.mock_booklore.add_to_shelf.assert_not_called()
        self.mock_booklore.add_book_id_to_shelf.assert_not_called()

    def test_grimmory_forge_defers_for_mapping_reader_not_ambient_reader(self):
        from src.utils.user_context import set_current_user_id, reset_current_user_id
        book = self._book(ebook_source="Booklore", ebook_source_id="42")
        book.user_id = 7
        token = set_current_user_id(99)
        try:
            with patch("src.services.forge_service.defer_shelf_add", return_value=True) as defer:
                self.service._shelve_forged_ebook(book, "book.epub")
                defer.assert_called_once_with(self.service.database_service, book, 7)
        finally:
            reset_current_user_id(token)

    def test_bookorbit_source_uses_bookorbit_by_id(self):
        self.mock_bookorbit.is_configured.return_value = True
        self.service._shelve_forged_ebook(
            self._book(ebook_source="BookOrbit", ebook_source_id="42"), "book.epub"
        )
        self.mock_bookorbit.add_book_id_to_shelf.assert_called_once_with("42")
        self.mock_booklore.add_to_shelf.assert_not_called()

    def test_bookorbit_source_falls_back_to_filename(self):
        self.mock_bookorbit.is_configured.return_value = True
        self.service._shelve_forged_ebook(self._book(ebook_source="BookOrbit"), "book.epub")
        self.mock_bookorbit.add_to_shelf.assert_called_once_with("book.epub")
        self.mock_booklore.add_to_shelf.assert_not_called()

    def test_bookorbit_source_skipped_when_not_configured(self):
        self.mock_bookorbit.is_configured.return_value = False
        self.mock_booklore.is_configured.return_value = True
        self.service._shelve_forged_ebook(
            self._book(ebook_source="BookOrbit", ebook_source_id="42"), "book.epub"
        )
        self.mock_bookorbit.add_book_id_to_shelf.assert_not_called()
        self.mock_bookorbit.add_to_shelf.assert_not_called()
        self.mock_booklore.add_to_shelf.assert_not_called()

    def test_logs_when_forge_shelf_add_returns_false(self):
        self.mock_bookorbit.is_configured.return_value = True
        self.mock_booklore.is_configured.return_value = True
        self.mock_bookorbit.add_book_id_to_shelf.return_value = False
        self.mock_bookorbit.add_to_shelf.return_value = False
        self.mock_booklore.add_to_shelf.return_value = False

        with patch("src.services.forge_service.logger") as mock_logger:
            self.service._shelve_forged_ebook(
                self._book(ebook_source="BookOrbit", ebook_source_id="42"), "book.epub"
            )
            self.service._shelve_forged_ebook(self._book(ebook_source="BookOrbit"), "book.epub")
            self.service._shelve_forged_ebook(self._book(ebook_source="BookLore"), "book.epub")

        self.assertEqual(mock_logger.warning.call_count, 3)


class TestForgeAutomatchProgressTrackers(unittest.TestCase):
    def _service(self, sync_clients):
        return ForgeService(
            database_service=MagicMock(),
            abs_client=MagicMock(),
            booklore_client=MagicMock(),
            storyteller_client=MagicMock(),
            library_service=MagicMock(),
            ebook_parser=MagicMock(),
            transcriber=MagicMock(),
            alignment_service=MagicMock(),
            sync_clients=sync_clients,
        )

    def test_runs_configured_trackers(self):
        hardcover = MagicMock()
        hardcover.is_configured.return_value = True
        storygraph = MagicMock()
        storygraph.is_configured.return_value = True
        service = self._service({"Hardcover": hardcover, "StoryGraph": storygraph})
        book = MagicMock()
        service._automatch_progress_trackers(book)
        hardcover._automatch_hardcover.assert_called_once_with(book)
        storygraph._automatch_storygraph.assert_called_once_with(book)

    def test_skips_unconfigured_trackers(self):
        storygraph = MagicMock()
        storygraph.is_configured.return_value = False
        service = self._service({"StoryGraph": storygraph})
        service._automatch_progress_trackers(MagicMock())
        storygraph._automatch_storygraph.assert_not_called()

    def test_no_sync_clients_is_noop(self):
        service = self._service(None)
        service._automatch_progress_trackers(MagicMock())

    def test_tracker_failure_does_not_block_other(self):
        hardcover = MagicMock()
        hardcover.is_configured.return_value = True
        hardcover._automatch_hardcover.side_effect = RuntimeError("boom")
        storygraph = MagicMock()
        storygraph.is_configured.return_value = True
        service = self._service({"Hardcover": hardcover, "StoryGraph": storygraph})
        book = MagicMock()
        service._automatch_progress_trackers(book)
        storygraph._automatch_storygraph.assert_called_once_with(book)


class TestMaybeGenerateReadalongEpub(unittest.TestCase):
    """The post-forge hook
    that fires read-along generation when a new match was queued with that
    intent. `_maybe_generate_readalong_epub` is the decision layer (consume the
    once-only intent, check cheap eligibility, hand off); the actual work is
    Phase 6a's own `_readalong_epub_worker`, exercised separately in
    tests/test_readalong_epub_action.py -- not duplicated here."""

    def _service(self):
        mock_db = MagicMock()
        service = ForgeService(
            database_service=mock_db,
            abs_client=MagicMock(),
            booklore_client=MagicMock(),
            storyteller_client=MagicMock(),
            library_service=MagicMock(),
            ebook_parser=MagicMock(),
            transcriber=MagicMock(),
            alignment_service=MagicMock(),
        )
        service.readalong_generation_admitter = lambda _abs_id: True
        service.readalong_generation_releaser = lambda _abs_id: None
        return service, mock_db

    def _book(self, **overrides):
        book = SimpleNamespace(
            abs_id="abs-1",
            audio_source="BookOrbit",
            user_id=7,
            ebook_filename="original.epub",
            original_ebook_filename="original.epub",
        )
        for key, value in overrides.items():
            setattr(book, key, value)
        return book

    def test_job_row_is_tagged_with_the_readalong_kind(self):
        """The Job this hook saves must carry JOB_KIND_READALONG.

        Untagged it defaults to JOB_KIND_ALIGNMENT, which breaks the row twice
        over: SyncManager._promote_alignment_backed_book marks it complete on an
        ordinary sync without the worker ever running, and the worker's own
        kind-scoped update_latest_job calls never match it, so real progress and
        failures silently no-op. This gap survived the Job-kind fix because
        forge_service.py was owned by a different agent at the time.
        """
        from src.db.models import JOB_KIND_READALONG

        service, mock_db = self._service()
        mock_db.consume_readalong_epub_intent.return_value = True
        mock_db.get_alignment_method.return_value = "ctc"

        with patch.object(service, "_run_readalong_epub_after_forge"),                 patch("threading.Thread"):
            service._maybe_generate_readalong_epub(self._book())

        mock_db.save_job.assert_called_once()
        saved = mock_db.save_job.call_args[0][0]
        self.assertEqual(saved.kind, JOB_KIND_READALONG)

    def test_noop_when_no_intent_recorded(self):
        """The common case: most forges never had the checkbox ticked."""
        service, mock_db = self._service()
        mock_db.consume_readalong_epub_intent.return_value = False
        with patch("src.services.forge_service.threading.Thread") as mock_thread:
            service._maybe_generate_readalong_epub(self._book())
        mock_db.consume_readalong_epub_intent.assert_called_once_with("abs-1")
        mock_thread.assert_not_called()
        mock_db.save_job.assert_not_called()

    def test_postforge_shares_manual_admission_reservation(self):
        """The post-forge hook observes the same reservation as the route."""
        import src.web_server as ws

        with ws._READALONG_GENERATION_LOCK:
            ws._ACTIVE_READALONG_GENERATIONS.clear()
        self.assertTrue(ws._claim_readalong_generation("abs-1"))
        service, mock_db = self._service()
        service.readalong_generation_admitter = ws._claim_readalong_generation
        service.readalong_generation_releaser = ws._release_readalong_generation
        mock_db.consume_readalong_epub_intent.return_value = True
        mock_db.get_alignment_method.return_value = "ctc"
        with patch("src.services.forge_service.threading.Thread") as mock_thread:
            service._maybe_generate_readalong_epub(self._book())
        mock_db.consume_readalong_epub_intent.assert_not_called()
        mock_thread.assert_not_called()
        ws._release_readalong_generation("abs-1")
        mock_db.get_alignment_method.assert_not_called()

    def test_noop_when_audio_source_not_bookorbit(self):
        service, mock_db = self._service()
        mock_db.consume_readalong_epub_intent.return_value = True
        with patch("src.services.forge_service.threading.Thread") as mock_thread:
            service._maybe_generate_readalong_epub(self._book(audio_source="ABS"))
        mock_thread.assert_not_called()
        mock_db.get_alignment_method.assert_not_called()

    def test_noop_when_alignment_method_not_eligible(self):
        service, mock_db = self._service()
        mock_db.consume_readalong_epub_intent.return_value = True
        mock_db.get_alignment_method.return_value = "whisper"
        with patch("src.services.forge_service.threading.Thread") as mock_thread:
            service._maybe_generate_readalong_epub(self._book())
        mock_thread.assert_not_called()
        mock_db.save_job.assert_not_called()

    def test_eligible_for_ctc_lexical_and_lexical_timed(self):
        """Word-timed lexical alignment is eligible alongside ctc and lexical."""
        for method in ("ctc", "lexical", "lexical_timed"):
            with self.subTest(method=method):
                service, mock_db = self._service()
                mock_db.consume_readalong_epub_intent.return_value = True
                mock_db.get_alignment_method.return_value = method
                mock_db.save_job.return_value = MagicMock(id=55)
                with patch("src.services.forge_service.threading.Thread") as mock_thread:
                    service._maybe_generate_readalong_epub(self._book())
                mock_thread.assert_called_once()
                _, kwargs = mock_thread.call_args
                self.assertEqual(kwargs["target"], service._run_readalong_epub_after_forge)
                # Forward the created row id for unambiguous status writes.
                self.assertEqual(kwargs["args"], ("abs-1", 7, 55))
                self.assertTrue(kwargs["daemon"])
                mock_thread.return_value.start.assert_called_once()

    def test_eligible_saves_job_row_before_spawning(self):
        """Pre-creating a Job row mirrors the interactive route
        (generate_readalong_epub) so the read-along attempt gets its OWN
        latest-job row rather than overwriting the forge's own just-recorded
        completion job (progress=1.0, last_error=None) if generation later
        fails."""
        service, mock_db = self._service()
        mock_db.consume_readalong_epub_intent.return_value = True
        mock_db.get_alignment_method.return_value = "ctc"
        with patch("src.services.forge_service.threading.Thread"):
            service._maybe_generate_readalong_epub(self._book())
        mock_db.save_job.assert_called_once()
        job = mock_db.save_job.call_args[0][0]
        self.assertEqual(job.abs_id, "abs-1")
        self.assertEqual(job.progress, 0.0)
        self.assertIsNone(job.last_error)

    def test_thread_start_failure_marks_its_job_failed(self):
        service, mock_db = self._service()
        mock_db.consume_readalong_epub_intent.return_value = True
        mock_db.get_alignment_method.return_value = "ctc"
        mock_db.save_job.return_value = MagicMock(id=55)
        with patch("src.services.forge_service.threading.Thread", side_effect=RuntimeError("thread failed")):
            service._maybe_generate_readalong_epub(self._book())
        mock_db.update_job_by_id.assert_called_once_with(
            55, last_error="Read-along generation failed to start: thread failed",
        )

    def test_missing_abs_id_is_noop(self):
        service, mock_db = self._service()
        with patch("src.services.forge_service.threading.Thread") as mock_thread:
            service._maybe_generate_readalong_epub(self._book(abs_id=None))
        mock_db.consume_readalong_epub_intent.assert_not_called()
        mock_thread.assert_not_called()

    def test_consume_intent_exception_is_swallowed(self):
        """Never fail the forge: a DB error while checking/consuming the
        intent must not raise out of this method."""
        service, mock_db = self._service()
        mock_db.consume_readalong_epub_intent.side_effect = RuntimeError("db down")
        with patch("src.services.forge_service.threading.Thread") as mock_thread:
            service._maybe_generate_readalong_epub(self._book())  # must not raise
        mock_thread.assert_not_called()

    def test_never_touches_ebook_filename_fields(self):
        """KOReader must keep receiving the original EPUB on every path."""
        service, mock_db = self._service()
        mock_db.consume_readalong_epub_intent.return_value = True
        mock_db.get_alignment_method.return_value = "ctc"
        book = self._book()
        with patch("src.services.forge_service.threading.Thread"):
            service._maybe_generate_readalong_epub(book)
        self.assertEqual(book.ebook_filename, "original.epub")
        self.assertEqual(book.original_ebook_filename, "original.epub")


class TestRunReadalongEpubAfterForge(unittest.TestCase):
    """The thread body `_maybe_generate_readalong_epub` hands off to: binds the
    owning user's ambient context (forge's own background thread has none --
    CLAUDE.md failure mode #5), calls Phase 6a's `_readalong_epub_worker`, and
    always resets the context, even if the worker raises."""

    def _service(self):
        mock_db = MagicMock()
        service = ForgeService(
            database_service=mock_db,
            abs_client=MagicMock(),
            booklore_client=MagicMock(),
            storyteller_client=MagicMock(),
            library_service=MagicMock(),
            ebook_parser=MagicMock(),
            transcriber=MagicMock(),
            alignment_service=MagicMock(),
        )
        return service, mock_db

    def test_binds_and_resets_user_context_around_worker_call(self):
        service, mock_db = self._service()
        mock_db.get_user_credentials.return_value = {"BOOKORBIT_URL": "http://bo.example"}
        mock_db.get_user.return_value = MagicMock(id=7)

        from src.utils.user_context import get_current_user_id, get_current_user_credentials
        import src.web_server as ws

        before_uid = get_current_user_id()
        before_creds = get_current_user_credentials()
        observed = {}

        def fake_worker(abs_id, job_id=None):
            observed['abs_id'] = abs_id
            observed['job_id'] = job_id
            observed['user_id'] = get_current_user_id()
            observed['creds'] = dict(get_current_user_credentials() or {})

        with patch.object(ws, "_readalong_epub_worker", side_effect=fake_worker) as mock_worker, \
                patch("src.utils.user_config.global_fallback_allowed", return_value=True):
            service.readalong_epub_worker = mock_worker
            service.readalong_generation_releaser = lambda _abs_id: None
            service._run_readalong_epub_after_forge("abs-1", 7, 99)

        # The created row id is forwarded unchanged to the worker.
        mock_worker.assert_called_once_with("abs-1", 99)
        self.assertEqual(observed['abs_id'], "abs-1")
        self.assertEqual(observed['job_id'], 99)
        self.assertEqual(observed['user_id'], 7)
        self.assertEqual(observed['creds'].get("BOOKORBIT_URL"), "http://bo.example")
        self.assertTrue(observed['creds'].get("__allow_global_fallback__"))
        # Ambient context must not leak past this call, regardless of what it
        # was set to beforehand (tests run in any order).
        self.assertEqual(get_current_user_id(), before_uid)
        self.assertEqual(get_current_user_credentials(), before_creds)

    def test_worker_exception_does_not_propagate_and_context_still_resets(self):
        service, mock_db = self._service()
        mock_db.get_user_credentials.return_value = {}
        mock_db.get_user.return_value = None

        import src.web_server as ws
        from src.utils.user_context import get_current_user_id

        before_uid = get_current_user_id()
        with patch.object(ws, "_readalong_epub_worker", side_effect=RuntimeError("boom")):
            service.readalong_epub_worker = ws._readalong_epub_worker
            service.readalong_generation_releaser = lambda _abs_id: None
            service._run_readalong_epub_after_forge("abs-1", 7)  # must not raise

        self.assertEqual(get_current_user_id(), before_uid)

    def test_wrapper_does_not_release_a_new_reservation_after_worker_handoff(self):
        """Worker cleanup must not erase a later request's reservation."""
        import src.web_server as ws

        with ws._READALONG_GENERATION_LOCK:
            ws._ACTIVE_READALONG_GENERATIONS.clear()
        service, mock_db = self._service()
        service.readalong_generation_releaser = ws._release_readalong_generation

        def worker(abs_id, _job_id=None):
            ws._release_readalong_generation(abs_id)
            self.assertTrue(ws._claim_readalong_generation(abs_id))

        service.readalong_epub_worker = worker
        service._run_readalong_epub_after_forge("abs-1", None)

        self.assertFalse(ws._claim_readalong_generation("abs-1"))
        ws._release_readalong_generation("abs-1")

    def test_no_owning_user_runs_without_binding_credentials(self):
        """A book with no owner (user_id NULL = default/admin) runs the worker
        without a per-user credential lookup, mirroring how the rest of the
        codebase treats an absent user_id as the global/admin bundle."""
        service, mock_db = self._service()
        import src.web_server as ws

        with patch.object(ws, "_readalong_epub_worker") as mock_worker:
            service.readalong_epub_worker = mock_worker
            service.readalong_generation_releaser = lambda _abs_id: None
            service._run_readalong_epub_after_forge("abs-1", None)

        # job_id defaults to None -- ForgeService's own best-effort save_job
        # can fail without ever reaching this call.
        mock_worker.assert_called_once_with("abs-1", None)
        mock_db.get_user_credentials.assert_not_called()


class TestForgeResume(unittest.TestCase):
    def setUp(self):
        self.mock_db = MagicMock()
        self.mock_abs = MagicMock()
        self.mock_ebook_parser = MagicMock()
        self.service = ForgeService(
            database_service=self.mock_db,
            abs_client=self.mock_abs,
            booklore_client=MagicMock(),
            storyteller_client=MagicMock(),
            library_service=MagicMock(),
            ebook_parser=self.mock_ebook_parser,
            transcriber=MagicMock(),
            alignment_service=MagicMock(),
            bookorbit_client=MagicMock(),
        )
        self.logger_patch = patch('src.services.forge_service.logger')
        self.logger_patch.start()

    def tearDown(self):
        patch.stopall()

    def test_resume_spawns_completion_watcher_for_uuid_book(self):
        book = SimpleNamespace(abs_id="abs-1", abs_title="Title", storyteller_uuid="uuid-1")
        self.mock_db.get_books_by_status.return_value = [book]

        with patch("src.services.forge_service.threading.Thread") as mock_thread:
            count = self.service.resume_pending_forge_matches()

        self.assertEqual(count, 1)
        self.mock_db.get_books_by_status.assert_called_once_with('forging')
        self.assertEqual(mock_thread.call_args.kwargs["target"], self.service._resume_forge_match_background_task)
        self.assertEqual(mock_thread.call_args.kwargs["args"], ("abs-1", "uuid-1"))
        mock_thread.return_value.start.assert_called_once()

    def test_resume_full_reforges_book_without_uuid(self):
        book = SimpleNamespace(
            abs_id="abs-2", abs_title="T2", storyteller_uuid=None,
            original_ebook_filename="orig.epub", ebook_filename="orig.epub",
            kosync_doc_id="hash123", ebook_source="Booklore", ebook_source_id="55",
            audio_source=None, audio_source_id=None,
        )
        self.mock_db.get_books_by_status.return_value = [book]

        with patch.object(self.service, "_auto_forge_background_task") as mock_task, \
                patch("src.services.forge_service.threading.Thread") as mock_thread:
            count = self.service.resume_pending_forge_matches()
            # Re-forges are now wrapped in a semaphore-guarded closure so concurrent
            # restart recovery is bounded (default 1). Invoke the thread target
            # (inside the patch scope) to verify it forwards the reconstructed
            # args to _auto_forge_background_task.
            target = mock_thread.call_args.kwargs["target"]
            target()

        self.assertEqual(count, 1)
        self.assertTrue(mock_task.called)
        args = mock_task.call_args.args
        # (abs_id, text_item, title, author, original_filename, original_hash)
        self.assertEqual(args[0], "abs-2")
        self.assertEqual(args[2], "T2")
        self.assertIsNone(args[3])
        self.assertEqual(args[4], "orig.epub")
        self.assertEqual(args[5], "hash123")
        self.assertEqual(args[1]["source"], "Booklore")
        self.assertEqual(args[1]["booklore_id"], "55")

    def test_resume_skips_active_and_idless_books(self):
        self.service.active_tasks.add("Busy")
        active_book = SimpleNamespace(abs_id="abs-3", abs_title="Busy", storyteller_uuid="u")
        idless = SimpleNamespace(abs_id=None, abs_title="x", storyteller_uuid="u")
        self.mock_db.get_books_by_status.return_value = [active_book, idless]

        with patch("src.services.forge_service.threading.Thread") as mock_thread:
            count = self.service.resume_pending_forge_matches()

        self.assertEqual(count, 0)
        mock_thread.assert_not_called()

    def test_resume_uses_owner_bundle_for_user_scoped_book(self):
        book = SimpleNamespace(abs_id="abs-9", abs_title="Owned", storyteller_uuid="uuid-9", user_id=7)
        self.mock_db.get_books_by_status.return_value = [book]

        registry = MagicMock()
        user_bundle = MagicMock()
        registry.get_clients.return_value = user_bundle
        worker = MagicMock()

        with patch.object(self.service, "_for_client_bundle", return_value=worker) as mock_bundle, \
                patch("src.services.forge_service.threading.Thread") as mock_thread:
            count = self.service.resume_pending_forge_matches(user_client_registry=registry)

        self.assertEqual(count, 1)
        registry.get_clients.assert_called_once_with(7)
        mock_bundle.assert_called_once_with(user_bundle)
        self.assertEqual(mock_thread.call_args.kwargs["target"], worker._resume_forge_match_background_task)
        self.assertEqual(mock_thread.call_args.kwargs["args"], ("abs-9", "uuid-9"))

    def test_resume_uses_global_bundle_when_book_has_no_owner(self):
        book = SimpleNamespace(abs_id="abs-10", abs_title="NoOwner", storyteller_uuid="uuid-10", user_id=None)
        self.mock_db.get_books_by_status.return_value = [book]
        registry = MagicMock()

        with patch.object(self.service, "_for_client_bundle") as mock_bundle, \
                patch("src.services.forge_service.threading.Thread") as mock_thread:
            count = self.service.resume_pending_forge_matches(user_client_registry=registry)

        self.assertEqual(count, 1)
        registry.get_clients.assert_not_called()
        mock_bundle.assert_not_called()
        self.assertEqual(mock_thread.call_args.kwargs["target"], self.service._resume_forge_match_background_task)

    def test_resume_falls_back_to_global_when_owner_bundle_unavailable(self):
        book = SimpleNamespace(abs_id="abs-11", abs_title="OwnerErr", storyteller_uuid="uuid-11", user_id=3)
        self.mock_db.get_books_by_status.return_value = [book]
        registry = MagicMock()
        registry.get_clients.side_effect = RuntimeError("no creds")

        with patch.object(self.service, "_for_client_bundle") as mock_bundle, \
                patch("src.services.forge_service.threading.Thread") as mock_thread:
            count = self.service.resume_pending_forge_matches(user_client_registry=registry)

        self.assertEqual(count, 1)
        registry.get_clients.assert_called_once_with(3)
        mock_bundle.assert_not_called()
        self.assertEqual(mock_thread.call_args.kwargs["target"], self.service._resume_forge_match_background_task)

    def test_resume_reforge_uses_owner_bundle(self):
        book = SimpleNamespace(abs_id="abs-12", abs_title="ReforgeOwned", storyteller_uuid=None, user_id=4)
        self.mock_db.get_books_by_status.return_value = [book]
        registry = MagicMock()
        user_bundle = MagicMock()
        registry.get_clients.return_value = user_bundle
        worker = MagicMock()
        worker._reforge_pending_book.return_value = True

        with patch.object(self.service, "_for_client_bundle", return_value=worker):
            count = self.service.resume_pending_forge_matches(user_client_registry=registry)

        self.assertEqual(count, 1)
        registry.get_clients.assert_called_once_with(4)
        worker._reforge_pending_book.assert_called_once_with(book, semaphore=ANY)

    def test_resume_completion_task_reconstructs_and_runs_completion(self):
        book = SimpleNamespace(
            abs_id="abs-4", abs_title="T4", storyteller_uuid="uuid-4",
            original_ebook_filename="orig.epub", ebook_filename="orig.epub",
            kosync_doc_id="forging_abs-4",  # placeholder -> original_hash discarded
            ebook_source="BookOrbit", ebook_source_id="9",
            audio_source=None, audio_source_id=None,
        )
        self.mock_db.get_book.return_value = book
        self.mock_abs.get_item_details.return_value = {"media": {"chapters": [{"start": 0}]}}

        with patch.object(self.service, "_run_forge_match_completion") as mock_complete:
            self.service._resume_forge_match_background_task("abs-4", "uuid-4")

        kw = mock_complete.call_args.kwargs
        self.assertEqual(kw["abs_id"], "abs-4")
        self.assertEqual(kw["book_uuid"], "uuid-4")
        self.assertEqual(kw["title"], "T4")
        self.assertIsNone(kw["temp_dir"])
        self.assertTrue(kw["processing_triggered"])
        self.assertIsNone(kw["original_hash"])
        self.assertEqual(kw["chapters"], [{"start": 0}])
        self.assertEqual(kw["text_item"]["source"], "BookOrbit")
        self.assertEqual(kw["text_item"]["bookorbit_id"], "9")
        self.assertNotIn("T4", self.service.active_tasks)

    def test_auto_forge_completion_measures_before_whisper_audio_request(self):
        """Actual Forge completion fallback measures without acquiring Whisper audio."""
        from src.db.models import Book
        sample = "A synthetic narrated passage with enough words."
        book = Book(abs_id="forge528", abs_title="Forge 528",
                    audio_source="ABS", audio_source_id="forge528",
                    ebook_filename="sample.epub", audio_duration=3600)
        self.mock_db.get_book.return_value = book
        self.mock_db.get_book_user_ids.return_value = [4]
        self.mock_ebook_parser.extract_text_and_map.return_value = (sample, [])
        self.service.transcriber.transcribe_from_smil.return_value = None
        self.service.storyteller_cleanup_grace_seconds = 0
        poll = {
            "processing_triggered": True, "completion_method": "readaloud",
            "readaloud_status": "ready", "aligned_at": None,
            "storyteller_title": None, "terminal_error": None,
        }
        seen = []

        def acquire_audio(*_args, **_kwargs):
            assert self.mock_db.save_transcription_preflight.call_count == 1
            seen.append("preflight-before-audio")
            return ["staged-audio"]

        def transcribe(*_args, **_kwargs):
            assert seen == ["preflight-before-audio"]
            seen.append("whisper")
            raise RuntimeError("stop after verifying ordering")

        self.service.transcriber.process_audio.side_effect = transcribe
        with tempfile.TemporaryDirectory() as directory:
            self.mock_ebook_parser.epub_cache_dir = Path(directory)
            with patch("src.services.forge_service.time.sleep"), \
                 patch("src.services.forge_service.ingest_storyteller_transcripts", return_value=None), \
                 patch("src.utils.config_loader.env_truthy", return_value=False), \
                 patch.object(self.service, "_poll_auto_forge_completion", return_value=poll), \
                 patch.object(self.service, "_get_whisper_audio_inputs", side_effect=acquire_audio):
                self.service._run_forge_match_completion(
                    abs_id="forge528", book_uuid="uuid-528",
                    title="Forge 528", text_item={"source": "Local File"},
                    item_details={}, chapters=[], original_filename=None,
                    original_ebook_filename=None, original_hash=None,
                    audio_source="ABS", audio_source_id="forge528",
                )
        self.assertEqual(seen, ["preflight-before-audio", "whisper"])
        evidence = self.mock_db.save_transcription_preflight.call_args.kwargs["evidence"]
        self.assertEqual(evidence["assessment"], "uncalibrated")

    def _run_whisper_fallback(self, book, item_details, *, error=None, inputs=None):
        """Finish a forge whose Storyteller and SMIL transcripts are missing; returns the audio cache folder."""
        self.mock_db.get_book.return_value = book
        self.mock_db.get_book_user_ids.return_value = []
        self.service.storyteller_client.download_book.side_effect = lambda _uuid, path, **_: bool(Path(path).write_bytes(b"x"))
        self.mock_ebook_parser.extract_text_and_map.return_value = ("a few words", {})
        self.service.transcriber.transcribe_from_smil.return_value = None
        self.service.transcriber.process_audio.side_effect = error
        poll = {"ready": True, "timed_out": False, "processing_triggered": True, "completion_method": "readaloud",
                "readaloud_status": "ready", "aligned_at": None, "storyteller_title": None, "terminal_error": None}
        directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, directory, ignore_errors=True)
        self.mock_ebook_parser.epub_cache_dir = Path(directory)
        cached = Path(directory) / "whisper_source_audio" / "bookorbit_7"
        cached.mkdir(parents=True)
        (cached / "track_000.mp3").write_bytes(b"audio")
        with patch("src.services.forge_service.time.sleep"), \
             patch("src.services.forge_service.ingest_storyteller_transcripts", return_value=None), \
             patch.object(self.service, "_poll_auto_forge_completion", return_value=poll), \
             patch.object(self.service, "_get_whisper_audio_inputs", **(
                 {"return_value": inputs} if inputs else {"wraps": self.service._get_whisper_audio_inputs})):
            self.service._run_forge_match_completion(
                abs_id=book.abs_id, book_uuid="uuid-1", title="Forge", text_item={"source": "Local File"},
                item_details=item_details, chapters=[], original_filename=None, original_ebook_filename=None,
                original_hash=None, audio_source=book.audio_source, audio_source_id=book.audio_source_id,
            )
        return cached

    def test_whisper_fallback_is_told_the_known_runtime(self):
        """Without it, audio cut short passed as the whole book (diagnostics 10415)."""
        orbit = Book(abs_id="bookorbit:7", audio_source="BookOrbit", audio_source_id="7", audio_duration=36000,
                     status="forging")
        self._run_whisper_fallback(orbit, None)
        self.assertEqual(self.service.transcriber.process_audio.call_args.kwargs["expected_duration"], 36000)
        shelf = Book(abs_id="abs-1", audio_source="ABS", audio_source_id="abs-1", status="forging")
        self.mock_abs.get_audio_files.return_value = [{"stream_url": "http://audio.test/1.mp3", "ext": "mp3"}]
        self._run_whisper_fallback(shelf, {"media": {"duration": 7200}})
        self.assertEqual(self.service.transcriber.process_audio.call_args.kwargs["expected_duration"], 7200)

    def test_rejected_audio_is_fetched_again_on_the_next_try(self):
        """Keeping the short copy would fail every retry the same way."""
        book = Book(abs_id="bookorbit:7", audio_source="BookOrbit", audio_source_id="7", audio_duration=36000,
                    status="forging")
        cached = self._run_whisper_fallback(
            book, None, error=AudioRejected("TRANSCRIPT REJECTED: Coverage too low (10.0%). Expected 36000s, got 3600s"))
        self.assertFalse(cached.exists())
        self.assertEqual(book.status, "error")
        self.service.alignment_service.align_and_store.assert_not_called()

    def test_a_failure_that_is_not_the_audio_keeps_the_copy(self):
        """Whisper finding no speech, or a rejected staged file, says nothing about the cached copy."""
        def book():
            return Book(abs_id="bookorbit:7", audio_source="BookOrbit", audio_source_id="7", audio_duration=36000,
                        status="forging")
        self.assertTrue(self._run_whisper_fallback(
            book(), None, error=ValueError("Transcription completed without any segments")).exists())
        self.assertTrue(self._run_whisper_fallback(
            book(), None, error=AudioRejected("too short"),
            inputs=[{"local_path": "/data/forge/staged/track_000.mp3", "ext": "mp3"}]).exists())

    def test_a_wrong_stored_runtime_does_not_fail_complete_audio(self):
        """Ten hours of audio with a stored runtime of twelve was rejected on every try."""
        def expected(tracks, audio_source="BookOrbit"):
            client = self.service.bookorbit_client if audio_source == "BookOrbit" else self.service.booklore_client
            client.get_audiobook_info.return_value = {"tracks": tracks}
            with patch.object(self.service, "_copy_booklore_audio_files", return_value=False):
                self._run_whisper_fallback(
                    Book(abs_id="b:7", audio_source=audio_source, audio_source_id="7", audio_duration=43200,
                         status="forging"), None, inputs=[{"local_path": "/x.mp3", "ext": "mp3"}])
            return self.service.transcriber.process_audio.call_args.kwargs["expected_duration"]
        self.assertEqual(expected([{"duration_seconds": 18000.0}, {"duration_seconds": 18000.0}]), 36000)
        self.assertEqual(expected([{"durationMs": 18000000}, {"durationMs": 18000000}], "BookLore"), 36000)
        # A length that is missing or higher than the stored one never loosens or tightens the check.
        self.assertEqual(expected([{"duration_seconds": 18000.0}, {"duration_seconds": 0.0}]), 43200)
        self.assertEqual(expected([{"duration_seconds": 90000.0}]), 43200)
        self.assertEqual(expected([]), 43200)

    def test_resume_completion_task_noops_when_book_missing(self):
        self.mock_db.get_book.return_value = None
        with patch.object(self.service, "_run_forge_match_completion") as mock_complete:
            self.service._resume_forge_match_background_task("gone", "uuid")
        mock_complete.assert_not_called()

    def test_reconstruct_text_item_local_file_resolves_path(self):
        book = SimpleNamespace(
            ebook_source=None, ebook_source_id=None,
            original_ebook_filename="book.epub", ebook_filename="book.epub",
        )
        self.mock_ebook_parser.resolve_book_path.return_value = Path("/books/book.epub")
        item = self.service._reconstruct_forge_text_item(book)
        self.assertEqual(item["source"], "Local File")
        self.assertEqual(item["path"], str(Path("/books/book.epub")))


if __name__ == '__main__':
    unittest.main()
