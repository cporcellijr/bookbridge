import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

from src.services.alignment_service import AlignmentService
from src.services.annotation_sync_service import _highlight_sync_scheduled
from src.services.audio_cache_ownership import TOMBSTONE_PREFIX
from src.services import map_quality
from src.sync_manager import SyncManager
from src.utils.config_loader import MERGED_SETTINGS
from src.utils.forced_aligner import ForcedAligner
from src.utils.quartznet_aligner import QuartzNetAligner
from src.utils.transcription_providers import LocalWhisperProvider
from src.web import background_tasks


def test_local_whisper_provider_honors_align_threads(monkeypatch):
    monkeypatch.setenv("ALIGN_THREADS", "2")
    monkeypatch.setenv("WHISPER_DEVICE", "cpu")
    provider = LocalWhisperProvider()

    captured = {}

    class _FakeWhisperModel:
        def __init__(self, size, **kwargs):
            captured.update(kwargs)

    fake_mod = SimpleNamespace(WhisperModel=_FakeWhisperModel)
    with patch.dict("sys.modules", {"faster_whisper": fake_mod}):
        provider._get_model()

    assert captured["cpu_threads"] == 2


def test_forced_aligner_and_alignment_service_release():
    aligner = ForcedAligner()
    aligner._model = object()
    aligner._dict = {"a": 1}

    svc = AlignmentService(database_service=Mock(), polisher=Mock())
    svc._forced_aligner = aligner

    svc.release_forced_aligner()
    assert aligner._model is None
    assert aligner._dict is None
    assert svc._forced_aligner is None


def test_background_tasks_executor_bounds_concurrency(monkeypatch):
    monkeypatch.setenv("BOOKBRIDGE_MAX_BACKGROUND_THREADS", "2")
    old_exec = background_tasks._BG_EXECUTOR
    background_tasks._BG_EXECUTOR = None

    active = 0
    max_active = 0
    lock = threading.Lock()
    done = threading.Event()
    completed = 0

    def work():
        nonlocal active, max_active, completed
        with lock:
            active += 1
            max_active = max(max_active, active)
        time.sleep(0.05)
        with lock:
            active -= 1
            completed += 1
            if completed == 5:
                done.set()

    fake_web = SimpleNamespace(
        _VISIBLE_BATCH_LABELS={},
        _BACKGROUND_TASKS_SYNCHRONOUS=False,
        uc=lambda: None,
        current_user=lambda: None,
        get_current_user_id=lambda: None,
        get_current_user_credentials=lambda: None,
        _active_bundle=SimpleNamespace(set=lambda v: None, reset=lambda t: None),
        set_current_user_id=lambda v: None,
        reset_current_user_id=lambda t: None,
        set_current_user_credentials=lambda v: None,
        reset_current_user_credentials=lambda t: None,
        threading=threading,
        logger=Mock(),
    )

    try:
        with patch.object(background_tasks, "_web_server", return_value=fake_web):
            for _ in range(5):
                background_tasks._spawn_user_background(work, label="test-bg")
            assert done.wait(timeout=3.0)
        assert max_active <= 2
    finally:
        if background_tasks._BG_EXECUTOR is not None:
            background_tasks._BG_EXECUTOR.shutdown(wait=True)
        background_tasks._BG_EXECUTOR = old_exec


def test_highlight_sync_scheduled_ignores_readest_when_disabled(monkeypatch):
    monkeypatch.setenv("READEST_ENABLED", "false")
    monkeypatch.setenv("BOOKORBIT_ANNOTATION_SYNC_MINUTES", "0")
    monkeypatch.setenv("BOOKLORE_ANNOTATION_SYNC_MINUTES", "0")
    monkeypatch.setenv("HARDCOVER_ANNOTATION_SYNC_MINUTES", "0")
    monkeypatch.setenv("READEST_ANNOTATION_SYNC_MINUTES", "15")

    assert _highlight_sync_scheduled() is False

    monkeypatch.setenv("READEST_ENABLED", "true")
    assert _highlight_sync_scheduled() is True


def test_find_slips_detects_japanese_paced_slip():
    pts = []
    idx = 0
    for t in range(0, 1000, 20):
        pts.append({"char": t * 5, "ts": float(t), "t_idx": idx})
        idx += 1
    for k in range(1, 11):
        pts.append({"char": 5000 + k * 150, "ts": 1000.0 + k, "t_idx": idx})
        idx += 1
    pts.append({"char": 6510, "ts": 1250.0, "t_idx": idx})
    idx += 1
    for t in range(1270, 2000, 20):
        pts.append({"char": 6510 + (t - 1250) * 5, "ts": float(t), "t_idx": idx})
        idx += 1

    slips = map_quality.find_slips(pts)
    assert len(slips) >= 1


def test_cjk_aware_text_overlap_distinguishes_matching_and_mismatched_japanese():
    ja_book = "吾輩は猫である。名前はまだ無い。どこで生れたかとんと見当がつかぬ。" * 30
    ja_other = "国境の長いトンネルを抜けると雪国であった。夜の底が白くなった。" * 30

    diag_ok = {}
    score_ok = map_quality.cjk_aware_text_overlap(ja_book, ja_book, diagnostics=diag_ok)
    assert diag_ok.get("sampled", 0) > 0
    assert score_ok >= 0.9

    diag_bad = {}
    score_bad = map_quality.cjk_aware_text_overlap(ja_book, ja_other, diagnostics=diag_bad)
    assert diag_bad.get("sampled", 0) > 0
    assert score_bad < 0.1


def test_cleanup_cache_prunes_active_source_tracks_and_orphan_audio_dirs(tmp_path):
    data_dir = tmp_path / "data"
    epub_cache = data_dir / "epub_cache"
    audio_cache = data_dir / "audio_cache"
    epub_cache.mkdir(parents=True)

    active_src = audio_cache / "book-active" / "source_tracks"
    active_src.mkdir(parents=True)
    (active_src / "track1.m4b").write_bytes(b"audio")

    pending_src = audio_cache / "book-pending" / "source_tracks"
    pending_src.mkdir(parents=True)
    (pending_src / "track1.m4b").write_bytes(b"audio")

    orphan_dir = audio_cache / "book-deleted"
    orphan_dir.mkdir(parents=True)
    (orphan_dir / "transcript.json").write_text("{}")

    db = Mock()
    db.get_all_books.return_value = [
        SimpleNamespace(abs_id="book-active", status="active", ebook_filename="a.epub", original_ebook_filename=None),
        SimpleNamespace(abs_id="book-pending", status="pending", ebook_filename="b.epub", original_ebook_filename=None),
    ]
    db.get_all_pending_suggestions.return_value = []
    db.get_all_jobs.return_value = []
    db.get_book.return_value = None

    mgr = SyncManager.__new__(SyncManager)
    mgr.data_dir = data_dir
    mgr.epub_cache_dir = epub_cache
    mgr.database_service = db

    mgr.cleanup_cache()

    assert not active_src.exists()
    assert pending_src.exists()
    assert not orphan_dir.exists()


def test_cleanup_cache_runs_audio_cleanup_when_epub_cache_missing_and_respects_live_book(tmp_path):
    data_dir = tmp_path / "data"
    epub_cache = data_dir / "epub_cache"  # intentionally NOT created
    audio_cache = data_dir / "audio_cache"

    orphan_dir = audio_cache / "orphan-1"
    orphan_dir.mkdir(parents=True)
    (orphan_dir / "blob.bin").write_bytes(b"x" * 2048)

    raced_dir = audio_cache / "newly-created"
    raced_dir.mkdir(parents=True)
    (raced_dir / "blob.bin").write_bytes(b"y" * 2048)

    db = Mock()
    db.get_all_books.return_value = []
    db.get_all_jobs.return_value = []
    db.get_book.side_effect = lambda bid: (
        SimpleNamespace(abs_id="newly-created", status="pending") if bid == "newly-created" else None
    )

    mgr = SyncManager.__new__(SyncManager)
    mgr.data_dir = data_dir
    mgr.epub_cache_dir = epub_cache
    mgr.database_service = db

    mgr.cleanup_cache()

    assert not orphan_dir.exists()
    assert raced_dir.exists()


def test_cleanup_cache_preserves_colon_normalized_bookorbit_and_active_worker(tmp_path):
    audio_cache = tmp_path / "audio_cache"
    bo_dir = audio_cache / "bookorbit_5"
    (bo_dir / "source_tracks").mkdir(parents=True)
    (bo_dir / "source_tracks" / "track.m4b").write_bytes(b"audio")
    (bo_dir / "keep.json").write_text("{}")

    busy_dir = audio_cache / "book-busy"
    (busy_dir / "source_tracks").mkdir(parents=True)
    (busy_dir / "source_tracks" / "track.m4b").write_bytes(b"busy-audio")

    db = MagicMock()
    db.get_all_books.return_value = [
        SimpleNamespace(abs_id="bookorbit:5", status="active", transcript_file=None, ebook_filename=None, original_ebook_filename=None),
        SimpleNamespace(abs_id="book-busy", status="active", transcript_file=None, ebook_filename=None, original_ebook_filename=None),
    ]
    db.get_all_jobs.return_value = []
    db.get_book.return_value = None

    sm = SyncManager.__new__(SyncManager)
    sm.data_dir = tmp_path
    sm.epub_cache_dir = tmp_path / "epub_cache"
    sm.epub_cache_dir.mkdir()
    sm.transcripts_dir = tmp_path / "transcripts"
    sm.transcripts_dir.mkdir()
    sm.database_service = db

    with patch("src.services.audio_cache_ownership.book_cache_in_use", side_effect=lambda bid: bid == "book-busy"):
        sm.cleanup_cache()

    assert bo_dir.exists()
    assert (bo_dir / "keep.json").exists()
    assert not (bo_dir / "source_tracks").exists()
    assert (busy_dir / "source_tracks" / "track.m4b").exists()


def test_readest_annotation_schedule_enabled_by_default_when_unset(monkeypatch):
    for k in MERGED_SETTINGS["ALL_APPS_ANNOTATION_SYNC_MINUTES"]:
        monkeypatch.setenv(k, "0")
    monkeypatch.delenv("READEST_ENABLED", raising=False)
    monkeypatch.setenv("READEST_ANNOTATION_SYNC_MINUTES", "15")
    assert _highlight_sync_scheduled() is True
    monkeypatch.setenv("READEST_ENABLED", "false")
    assert _highlight_sync_scheduled() is False


def test_ctc_releases_forced_aligner_on_early_return_after_emissions(tmp_path):
    db = MagicMock()
    svc = AlignmentService(db, polisher=MagicMock())

    class DummyAligner:
        released = False

        @classmethod
        def is_available(cls):
            return True

        def can_single_pass(self, *args, **kwargs):
            return False

        def emissions_for(self, *args, **kwargs):
            return None

        def release(self):
            DummyAligner.released = True

    db.get_alignment.return_value = None
    with patch.object(svc, "_ctc_aligner_class", return_value=DummyAligner), \
         patch.object(svc, "_get_segments", return_value=None), \
         patch.object(svc, "_get_alignment", return_value=None), \
         patch.object(svc, "ctc_model", return_value="mms_fa"):
        ok = svc.align_forced_and_store(
            "book-1",
            str(tmp_path / "dummy.m4b"),
            "Some long ebook text " * 100,
            spine_chapters=[{"char_start": 0, "char_end": 100, "title": "Ch1"}],
            audio_duration=3600.0,
        )
    assert ok is False
    assert DummyAligner.released is True


def test_ctc_forced_aligner_lock_serializes_concurrent_calls(tmp_path):
    db = MagicMock()
    db.get_alignment.return_value = None
    db.get_alignment_method.return_value = ""
    svc = AlignmentService(db, polisher=MagicMock())

    in_flight = 0
    max_in_flight = 0
    counter_lock = threading.Lock()

    class SlowAligner:
        @classmethod
        def is_available(cls):
            return True

        def can_single_pass(self, *args, **kwargs):
            return True

        def align(self, *args, **kwargs):
            nonlocal in_flight, max_in_flight
            with counter_lock:
                in_flight += 1
                max_in_flight = max(max_in_flight, in_flight)
            time.sleep(0.05)
            with counter_lock:
                in_flight -= 1
            return None

        def release(self):
            pass

    with patch.object(svc, "_ctc_aligner_class", return_value=SlowAligner), \
         patch.object(svc, "_get_segments", return_value=None), \
         patch.object(svc, "_get_alignment", return_value=None), \
         patch.object(svc, "ctc_model", return_value="mms_fa"):
        threads = [
            threading.Thread(
                target=svc.align_forced_and_store,
                args=(f"book-{i}", str(tmp_path / "a.m4b"), "Some text " * 50),
                kwargs={"audio_duration": 60.0},
            )
            for i in range(3)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5.0)

    assert max_in_flight == 1
    assert svc._forced_aligner is None


def test_cleanup_cache_fails_closed_on_jobs_error_and_skips_collisions_and_tombstones(tmp_path):
    audio_cache = tmp_path / "audio_cache"
    (audio_cache / "orphan-dir").mkdir(parents=True)
    (audio_cache / "orphan-dir" / "a.bin").write_bytes(b"1")

    db = MagicMock()
    db.get_all_books.return_value = []
    db.get_all_jobs.side_effect = RuntimeError("db locked")
    db.get_book.return_value = None
    sm = SyncManager.__new__(SyncManager)
    sm.data_dir = tmp_path
    sm.epub_cache_dir = tmp_path / "epub_cache"
    sm.epub_cache_dir.mkdir()
    sm.database_service = db
    sm.cleanup_cache()
    assert (audio_cache / "orphan-dir").exists()

    colliding = audio_cache / "book_a"
    (colliding / "source_tracks").mkdir(parents=True)
    (colliding / "source_tracks" / "t.m4b").write_bytes(b"x")
    tomb = audio_cache / f"{TOMBSTONE_PREFIX}12345678-old"
    tomb.mkdir(parents=True)
    (tomb / "t.m4b").write_bytes(b"y")

    db.get_all_jobs.side_effect = None
    db.get_all_jobs.return_value = []
    db.get_all_books.return_value = [
        SimpleNamespace(abs_id="book:a", status="active", ebook_filename=None, original_ebook_filename=None),
        SimpleNamespace(abs_id="book_a", status="pending", ebook_filename=None, original_ebook_filename=None),
    ]
    sm.cleanup_cache()
    assert (colliding / "source_tracks" / "t.m4b").exists()
    assert tomb.exists()
    assert not (audio_cache / "orphan-dir").exists()


def test_quartznet_aligner_release_clears_onnx_session():
    aligner = QuartzNetAligner.__new__(QuartzNetAligner)
    aligner._model = object()
    aligner._dict = {"a": 1}
    aligner._session = object()
    aligner.release()
    assert aligner._model is None
    assert aligner._dict is None
    assert aligner._session is None


def test_cjk_aware_text_overlap_populates_real_quartiles():
    ja_text = "吾輩は猫である名前はまだ無いどこで生れたかとんと見当がつかぬ何でも薄暗いじめじめした所でニャーニャー泣いていた事だけは記憶している" * 4
    diagnostics = {}
    score = map_quality.cjk_aware_text_overlap(ja_text, ja_text, diagnostics=diagnostics)
    assert score >= 0.95
    assert diagnostics["mode"] == "cjk_shingle"
    assert len(diagnostics["quartiles"]) == 4
    assert all(q is not None and q >= 0.9 for q in diagnostics["quartiles"])
