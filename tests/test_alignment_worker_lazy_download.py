"""Tests for lazy audio downloading in src/alignment_worker.py."""

import threading
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from src.alignment_worker import AlignmentWorker, LeaseLost, WorkerAudioSource
from src.utils.transcriber import TranscriptionCancelled
from src.utils.transcription_cancel import CancellationToken


def _make_manifest(epub_name="novel.epub", audio_exts=("m4b", "m4b"), settings=None):
    files = [{"index": 0, "role": "epub", "name": epub_name, "size": 10, "sha256": "0" * 64}]
    for i, ext in enumerate(audio_exts, start=1):
        files.append({"index": i, "role": "audio", "ext": ext, "size": 11, "sha256": f"{i}" * 64})
    return {
        "lease_id": "lease-12345678",
        "files": files,
        "chapters": [{"start": 0.0, "end": 120.0, "title": "Ch 1"}],
        "settings": dict(settings or {}),
        "book": {
            "abs_id": "book-1",
            "abs_title": "Test Novel",
            "ebook_filename": epub_name,
            "audio_source": "ABS",
            "audio_source_id": "book-1",
            "duration": 120.0,
        },
    }


def test_worker_audio_source_lazy_downloads_once_and_not_on_get_chapters(tmp_path):
    p1 = tmp_path / "001.m4b"
    p2 = tmp_path / "002.mp3"
    entries = [
        {"index": 1, "role": "audio", "ext": "m4b", "size": 11},
        {"index": 2, "role": "audio", "ext": "mp3", "size": 11},
    ]
    downloaded = []

    def fake_download(entry, dest):
        downloaded.append(entry["index"])
        dest.write_bytes(b"audio-bytes")

    chapters = [{"start": 0.0, "end": 60.0, "title": "Ch 1"}]
    adapter = WorkerAudioSource(
        [p1, p2],
        ["m4b", "mp3"],
        chapters,
        audio_entries=entries,
        download_fn=fake_download,
    )

    # Reading chapters must not trigger audio downloads and must isolate mutations.
    got_chapters = adapter.get_chapters("book-1")
    assert got_chapters == [{"start": 0.0, "end": 60.0, "title": "Ch 1"}]
    got_chapters[0]["title"] = "MUTATED"
    chapters[0]["title"] = "MUTATED_INPUT"
    assert adapter.get_chapters("book-1")[0]["title"] == "Ch 1"
    assert downloaded == []
    assert not p1.exists() and not p2.exists()

    # First get_audio_files downloads both parts; second call reuses them.
    first = adapter.get_audio_files("book-1")
    assert p1.is_file() and p2.is_file()
    second = adapter.get_audio_files("book-1")
    assert downloaded == [1, 2]
    assert first == [{"local_path": str(p1), "ext": "m4b"}, {"local_path": str(p2), "ext": "mp3"}]
    assert second == first

    # Removing or truncating p1 triggers re-download of only p1 (p2 stays cached).
    p1.unlink()
    adapter.get_audio_files("book-1")
    assert downloaded == [1, 2, 1]

    p1.write_bytes(b"short")
    adapter.get_audio_files("book-1")
    assert downloaded == [1, 2, 1, 1]
    assert p1.stat().st_size == 11


def test_worker_audio_source_recovers_from_partial_failure_and_failed_redownload(tmp_path):
    p1 = tmp_path / "001.m4b"
    p2 = tmp_path / "002.m4b"
    entries = [{"index": 1, "role": "audio", "size": 10}, {"index": 2, "role": "audio", "size": 10}]
    calls = []
    state = {"fail_p2_once": True, "fail_p1_redownload_once": False}

    def flaky_download(entry, dest):
        calls.append(entry["index"])
        if entry["index"] == 2 and state["fail_p2_once"]:
            state["fail_p2_once"] = False
            raise RuntimeError("transient network error")
        if entry["index"] == 1 and state["fail_p1_redownload_once"]:
            state["fail_p1_redownload_once"] = False
            dest.write_bytes(b"PARTIAL")
            raise RuntimeError("dropped mid-redownload")
        dest.write_bytes(b"0123456789")

    adapter = WorkerAudioSource(
        [p1, p2], ["m4b", "m4b"], [], audio_entries=entries, download_fn=flaky_download
    )

    with pytest.raises(RuntimeError, match="transient network error"):
        adapter.get_audio_files("book-1")
    assert calls == [1, 2]

    # Second call skips part 1 (already on disk) and downloads only part 2.
    result = adapter.get_audio_files("book-1")
    assert calls == [1, 2, 2]
    assert len(result) == 2
    assert p1.is_file() and p2.is_file()

    # If part 1 is deleted and a re-download leaves partial bytes before failing,
    # the next call must NOT treat the partial file as complete.
    p1.unlink()
    state["fail_p1_redownload_once"] = True
    with pytest.raises(RuntimeError, match="dropped mid-redownload"):
        adapter.get_audio_files("book-1")
    assert p1.read_bytes() == b"PARTIAL"

    adapter.get_audio_files("book-1")
    assert calls == [1, 2, 2, 1, 1]
    assert p1.read_bytes() == b"0123456789"


def test_worker_audio_source_validation_and_backwards_compatibility(tmp_path):
    p1 = tmp_path / "001.m4b"
    p1.write_bytes(b"ready")
    legacy = WorkerAudioSource([p1], ["m4b"], [{"start": 0.0, "end": 10.0}])
    assert legacy.get_audio_files("book-1") == [{"local_path": str(p1), "ext": "m4b"}]

    with pytest.raises(ValueError, match="same length"):
        WorkerAudioSource([p1], ["m4b", "mp3"], [])
    with pytest.raises(ValueError, match="provided together"):
        WorkerAudioSource([p1], ["m4b"], [], audio_entries=[{"index": 1}])
    with pytest.raises(ValueError, match="provided together"):
        WorkerAudioSource([p1], ["m4b"], [], download_fn=lambda e, d: None)
    with pytest.raises(ValueError, match="same length"):
        WorkerAudioSource([p1], ["m4b"], [], audio_entries=[], download_fn=lambda e, d: None)


def test_prepare_inputs_downloads_only_epub_and_defers_audio_without_collision(tmp_path):
    client = MagicMock()
    downloaded = []

    def fake_download(lease_id, entry, dest, lost):
        downloaded.append((lease_id, entry["index"], dest))
        dest.write_bytes(b"epub-bytes" if entry["role"] == "epub" else b"audio-bytes")

    client.download.side_effect = fake_download
    worker = AlignmentWorker(client, name="w1", data_dir=tmp_path)
    files_dir = tmp_path / "files"
    files_dir.mkdir()
    lost = threading.Event()
    token = CancellationToken("book-1")

    # Even if epub_name matches an audio filename ("001.m4b") and EPUB is not at index 0,
    # audio is stored under files_dir/audio so there is zero collision.
    manifest = _make_manifest(epub_name="001.m4b", audio_exts=("m4b", "mp3"))
    manifest["files"] = [
        {"index": 1, "role": "audio", "ext": "m4b", "size": 11, "sha256": "1" * 64},
        {"index": 0, "role": "epub", "name": "001.m4b", "size": 10, "sha256": "0" * 64},
        {"index": 2, "role": "audio", "ext": "mp3", "size": 11, "sha256": "2" * 64},
        {"index": 3, "role": "cover", "ext": "jpg", "size": 11, "sha256": "3" * 64},
    ]

    epub_path, adapter = worker._prepare_inputs(manifest, files_dir, token, lost)

    assert epub_path == files_dir / "001.m4b"
    assert epub_path.read_bytes() == b"epub-bytes"
    assert not (files_dir / "000.epub").exists()
    assert [(lid, idx) for lid, idx, _ in downloaded] == [("lease-12345678", 0)]

    # Audio is downloaded into files_dir/audio only when get_audio_files() is called,
    # and unknown roles ("cover") are excluded.
    audio_files = adapter.get_audio_files("book-1")
    assert [(lid, idx) for lid, idx, _ in downloaded] == [
        ("lease-12345678", 0),
        ("lease-12345678", 1),
        ("lease-12345678", 2),
    ]
    assert [Path(f["local_path"]) for f in audio_files] == [
        files_dir / "audio" / "001.m4b",
        files_dir / "audio" / "002.mp3",
    ]
    assert all(Path(f["local_path"]).read_bytes() == b"audio-bytes" for f in audio_files)
    # EPUB on disk remains untouched.
    assert epub_path.read_bytes() == b"epub-bytes"


def test_prepare_inputs_lease_lost_propagates_and_synchronizes_flags(tmp_path):
    client = MagicMock()

    def fake_download(lease_id, entry, dest, lost):
        if entry["role"] == "epub":
            dest.write_bytes(b"epub")
            return
        raise LeaseLost("409 revoked")

    client.download.side_effect = fake_download
    worker = AlignmentWorker(client, name="w1", data_dir=tmp_path)
    files_dir = tmp_path / "files"
    files_dir.mkdir()
    lost = threading.Event()
    token = CancellationToken("book-1")

    _epub_path, adapter = worker._prepare_inputs(_make_manifest(), files_dir, token, lost)
    assert not lost.is_set()
    assert not token.is_cancelled()

    with pytest.raises(LeaseLost, match="409 revoked") as exc_info:
        adapter.get_audio_files("book-1")
    assert isinstance(exc_info.value, TranscriptionCancelled)
    assert lost.is_set()
    assert token.is_cancelled()

    # Pre-cancelled token alone (lost unset) raises immediately and sets lost.
    lost2 = threading.Event()
    token2 = CancellationToken("book-1")
    token2.cancel()
    _epub2, adapter2 = worker._prepare_inputs(_make_manifest(), files_dir, token2, lost2)
    calls_before = client.download.call_count
    with pytest.raises(LeaseLost, match="before audio download"):
        adapter2.get_audio_files("book-1")
    assert client.download.call_count == calls_before
    assert lost2.is_set()

    # Pre-set lost alone (token uncancelled) raises immediately and cancels token.
    lost3 = threading.Event()
    token3 = CancellationToken("book-1")
    _epub3, adapter3 = worker._prepare_inputs(_make_manifest(), files_dir, token3, lost3)
    lost3.set()
    calls_before3 = client.download.call_count
    with pytest.raises(LeaseLost, match="before audio download"):
        adapter3.get_audio_files("book-1")
    assert client.download.call_count == calls_before3
    assert token3.is_cancelled()


@pytest.mark.parametrize(
    "raw_ext, expected",
    [
        ("m4b", "m4b"),
        (".m4b", "m4b"),
        (" FLAC ", "flac"),
        ("..ogg", "ogg"),
        ("../m4b", "mp3"),
        ("a/b", "mp3"),
        ("a\\b", "mp3"),
        ("mp3\x00.txt", "mp3"),
        ("mp3\nfoo", "mp3"),
        ("mp3;id", "mp3"),
        (".   ", "mp3"),
        ("", "mp3"),
        (None, "mp3"),
        (True, "mp3"),
        (["m4b"], "mp3"),
    ],
)
def test_safe_audio_ext_normalizes_and_sanitizes(raw_ext, expected):
    assert AlignmentWorker._safe_audio_ext(raw_ext) == expected


@pytest.mark.parametrize(
    "raw_name, expected",
    [
        ("..", "book.epub"),
        (".", "book.epub"),
        ("", "book.epub"),
        ("   ", "book.epub"),
        ("book\x00.epub", "book.epub"),
        ("book\n.epub", "book.epub"),
        ("..\\..\\evil.epub", "evil.epub"),
        ("000.epub", "000.epub"),
        (123, "book.epub"),
    ],
)
def test_prepare_inputs_sanitizes_epub_names(tmp_path, raw_name, expected):
    client = MagicMock()
    client.download.side_effect = lambda lease_id, entry, dest, lost: dest.write_bytes(b"epub")
    worker = AlignmentWorker(client, name="w1", data_dir=tmp_path)
    files_dir = tmp_path / "files"
    files_dir.mkdir()
    epub_path, _adapter = worker._prepare_inputs(
        _make_manifest(epub_name=raw_name), files_dir, CancellationToken("book-1"), threading.Event()
    )
    assert epub_path == files_dir / expected
    assert epub_path.is_file()


def test_prepare_inputs_rejects_malformed_manifests(tmp_path):
    client = MagicMock()
    worker = AlignmentWorker(client, name="w1", data_dir=tmp_path)
    files_dir = tmp_path / "files"
    files_dir.mkdir()
    token = CancellationToken("book-1")
    lost = threading.Event()

    with pytest.raises(RuntimeError, match="must be a dict"):
        worker._prepare_inputs([], files_dir, token, lost)
    with pytest.raises(RuntimeError, match="valid lease_id"):
        worker._prepare_inputs({"lease_id": "", "files": []}, files_dir, token, lost)
    with pytest.raises(RuntimeError, match="list of dicts"):
        worker._prepare_inputs({"lease_id": "l", "files": [None]}, files_dir, token, lost)
    with pytest.raises(RuntimeError, match="chapters must be a list"):
        worker._prepare_inputs(
            {"lease_id": "l", "files": [{"index": 0, "role": "epub"}], "chapters": {}},
            files_dir,
            token,
            lost,
        )
    with pytest.raises(RuntimeError, match="exactly one epub"):
        worker._prepare_inputs(
            {"lease_id": "l", "files": [{"index": 1, "role": "audio"}]}, files_dir, token, lost
        )

    dup_epub = _make_manifest()
    dup_epub["files"].append({"index": 9, "role": "epub", "name": "second.epub"})
    with pytest.raises(RuntimeError, match="exactly one epub"):
        worker._prepare_inputs(dup_epub, files_dir, token, lost)

    dup_idx = _make_manifest(audio_exts=("m4b", "m4b"))
    dup_idx["files"][2]["index"] = 1
    with pytest.raises(RuntimeError, match="duplicate file index"):
        worker._prepare_inputs(dup_idx, files_dir, token, lost)

    for bad_idx in (True, -1, "1"):
        bad_audio = _make_manifest(audio_exts=("m4b",))
        bad_audio["files"][1]["index"] = bad_idx
        with pytest.raises(RuntimeError, match="invalid index"):
            worker._prepare_inputs(bad_audio, files_dir, token, lost)


def test_smil_only_alignment_with_smil_skip_ctc_enabled_skips_audio_download(tmp_path, monkeypatch):
    """End-to-end: with CTC_ENABLED=true and SMIL_SKIP_CTC=true, trusted SMIL downloads 0 audio files."""
    from src.services.alignment_service import AlignmentService
    from src.utils.ebook_utils import EbookParser
    from src.utils.transcriber import AudioTranscriber

    monkeypatch.delenv("CTC_ENABLED", raising=False)
    monkeypatch.delenv("SMIL_SKIP_CTC", raising=False)
    client = MagicMock()
    downloaded_roles = []

    def fake_download(lease_id, entry, dest, lost):
        downloaded_roles.append(entry["role"])
        dest.write_bytes(b"fake-epub-bytes")

    client.download.side_effect = fake_download
    worker = AlignmentWorker(client, name="w1", data_dir=tmp_path)
    manifest = _make_manifest(settings={"CTC_ENABLED": "true", "SMIL_SKIP_CTC": "true"})

    book_text = ("word " * 120).strip()
    smil_segments = [{"start": 0.0, "end": 120.0, "text": book_text, "timed_bounds": True}]
    preview = [{"char": 0, "ts": 0.0, "t_idx": 0}, {"char": len(book_text), "ts": 120.0, "t_idx": 1}]

    def fake_align_and_store(self, abs_id, transcript, text, spine_chapters=None):
        return self._publish_map(
            abs_id,
            [{"char": 0, "ts": 0.0}, {"char": len(text), "ts": 120.0}],
            "lexical",
            total_chars=len(text),
        )

    job_dir = tmp_path / "job"
    job_dir.mkdir()
    with patch.object(EbookParser, "extract_text_and_map", return_value=(book_text, [])), \
            patch.object(AudioTranscriber, "transcribe_from_smil", return_value=smil_segments), \
            patch.object(AudioTranscriber, "process_audio", side_effect=AssertionError("Whisper must not run")), \
            patch.object(AlignmentService, "ctc_supports_text", return_value=True), \
            patch.object(AlignmentService, "preview_alignment_map", return_value=preview), \
            patch("src.sync_manager.find_slips", return_value=[]), \
            patch.object(AlignmentService, "align_and_store", fake_align_and_store):
        payload = worker._align(
            manifest, job_dir, CancellationToken("book-1"), threading.Event(), {"value": 0.0, "db": None}
        )

    assert downloaded_roles == ["epub"]
    assert payload["transcript_source"] == "smil"
    assert len(payload["alignment_map"]) == 2


def test_whisper_fallback_on_worker_lazily_downloads_audio_end_to_end(tmp_path, monkeypatch):
    """End-to-end: when SMIL returns None, Whisper triggers lazy audio download on demand."""
    from src.services.alignment_service import AlignmentService
    from src.utils.ebook_utils import EbookParser
    from src.utils.transcriber import AudioTranscriber

    monkeypatch.delenv("CTC_ENABLED", raising=False)
    client = MagicMock()
    downloaded_roles = []

    def fake_download(lease_id, entry, dest, lost):
        downloaded_roles.append(entry["role"])
        dest.write_bytes(b"epub-bytes" if entry["role"] == "epub" else b"audio-bytes")

    client.download.side_effect = fake_download
    worker = AlignmentWorker(client, name="w1", data_dir=tmp_path)
    manifest = _make_manifest(settings={"CTC_ENABLED": "false"})
    book_text = ("word " * 120).strip()

    def fake_process_audio(self, abs_id, audio_files, **kwargs):
        assert len(audio_files) == 2
        assert all(Path(f["local_path"]).read_bytes() == b"audio-bytes" for f in audio_files)
        return [{"start": 0.0, "end": 120.0, "text": book_text}]

    def fake_align_and_store(self, abs_id, transcript, text, spine_chapters=None):
        return self._publish_map(
            abs_id,
            [{"char": 0, "ts": 0.0}, {"char": len(text), "ts": 120.0}],
            "lexical",
            total_chars=len(text),
        )

    job_dir = tmp_path / "job"
    job_dir.mkdir()
    with patch.object(EbookParser, "extract_text_and_map", return_value=(book_text, [])), \
            patch.object(AudioTranscriber, "transcribe_from_smil", return_value=None), \
            patch.object(AudioTranscriber, "process_audio", fake_process_audio), \
            patch.object(AlignmentService, "align_and_store", fake_align_and_store):
        payload = worker._align(
            manifest, job_dir, CancellationToken("book-1"), threading.Event(), {"value": 0.0, "db": None}
        )

    assert downloaded_roles == ["epub", "audio", "audio"]
    assert payload["transcript_source"] == "whisper"
    assert len(payload["alignment_map"]) == 2


def test_lease_lost_during_ctc_lazy_download_aborts_immediately_without_smil_fallback(tmp_path, monkeypatch):
    """LeaseLost during CTC pre-pass lazy download must not be swallowed into SMIL/preflight."""
    from src.services.alignment_service import AlignmentService
    from src.utils.ebook_utils import EbookParser
    from src.utils.transcriber import AudioTranscriber

    monkeypatch.delenv("CTC_ENABLED", raising=False)
    monkeypatch.delenv("SMIL_SKIP_CTC", raising=False)
    client = MagicMock()

    def fake_download(lease_id, entry, dest, lost):
        if entry["role"] == "epub":
            dest.write_bytes(b"fake-epub")
            return
        raise LeaseLost("409 revoked during CTC download")

    client.download.side_effect = fake_download
    worker = AlignmentWorker(client, name="w1", data_dir=tmp_path)
    manifest = _make_manifest(settings={"CTC_ENABLED": "true", "SMIL_SKIP_CTC": "false"})
    lost = threading.Event()
    token = CancellationToken("book-1")
    job_dir = tmp_path / "job"
    job_dir.mkdir()

    with patch.object(EbookParser, "extract_text_and_map", return_value=("word " * 120, [])), \
            patch.object(AlignmentService, "ctc_supports_text", return_value=True), \
            patch.object(
                AudioTranscriber,
                "transcribe_from_smil",
                side_effect=AssertionError("SMIL must not run after LeaseLost"),
            ):
        with pytest.raises(LeaseLost):
            worker._align(manifest, job_dir, token, lost, {"value": 0.0, "db": None})

    assert lost.is_set()
    assert token.is_cancelled()


@pytest.mark.parametrize("reserved_name", ["audio", "AUDIO", "Audio"])
def test_prepare_inputs_avoids_audio_dir_collision_for_epub_name(tmp_path, reserved_name):
    client = MagicMock()

    def fake_download(lease_id, entry, dest, lost):
        dest.write_bytes(b"epub-bytes" if entry["role"] == "epub" else b"audio-bytes")

    client.download.side_effect = fake_download
    worker = AlignmentWorker(client, name="w1", data_dir=tmp_path)
    manifest = _make_manifest(epub_name=reserved_name)
    files_dir = tmp_path / "files"
    files_dir.mkdir()

    epub_path, audio_source = worker._prepare_inputs(
        manifest, files_dir, CancellationToken("book-1"), threading.Event()
    )

    assert epub_path == files_dir / "book.epub"
    assert epub_path.read_bytes() == b"epub-bytes"
    assert (files_dir / "audio").is_dir()
    audio_files = audio_source.get_audio_files("book-1")
    assert len(audio_files) == 2
    assert all(Path(f["local_path"]).parent == files_dir / "audio" for f in audio_files)
