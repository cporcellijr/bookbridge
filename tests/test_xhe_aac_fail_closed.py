"""Whisper and read-along decodes refuse xHE-AAC that FFmpeg cannot fully decode (#729).

The fixture is 4 s of synthetic speech encoded to xHE-AAC with speech-coded (LPD)
frames. FFmpeg drops those frames, writes damaged audio and still exits 0.
"""
import shutil
import subprocess
from pathlib import Path

import pytest

from src.services.readalong_builder import _transcode_audio_for_embed
from src.utils.forced_aligner import _compute_timeline_filter, strict_decode_args
from src.utils.transcriber import AudioTranscriber

FIXTURE = Path(__file__).parent / "fixtures" / "xhe_aac_speech.m4a"
needs_ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not on PATH -- decodes real audio")


def _source(tmp_path: Path) -> Path:
    return Path(shutil.copy(FIXTURE, tmp_path / "part_000.m4a"))


@needs_ffmpeg
def test_fixture_decodes_damaged_with_exit_zero():
    assert subprocess.run(
        ["ffmpeg", "-nostdin", "-loglevel", "quiet", "-i", str(FIXTURE), "-f", "null", "-"]
    ).returncode == 0


@needs_ffmpeg
def test_whisper_normalise_rejects_it_and_keeps_the_source(tmp_path):
    source = _source(tmp_path)
    assert AudioTranscriber.__new__(AudioTranscriber).normalize_audio_to_wav(source) is None
    assert source.exists()


@needs_ffmpeg
def test_readalong_transcode_rejects_it(tmp_path):
    assert not _transcode_audio_for_embed([_source(tmp_path)], "64k", tmp_path / "out.m4a")


@needs_ffmpeg
def test_readalong_transcode_rejects_it_among_other_parts(tmp_path):
    tone = tmp_path / "tone.m4a"
    subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i", "sine=duration=1",
                    "-c:a", "aac", str(tone)], check=True)
    assert strict_decode_args([tone]) == []
    assert not _transcode_audio_for_embed([tone, _source(tmp_path)], "64k", tmp_path / "out.m4a")


@pytest.mark.parametrize("samples_per_frame", [1024, 2048, 4096])
def test_xhe_frame_size_is_read_from_the_header(samples_per_frame):
    fields = {"codec_name": "aac", "profile": "xHE-AAC", "sample_rate": "48000", "time_base": "1/48000",
              "nb_frames": "1000", "duration_ts": str(1000 * samples_per_frame - 700)}
    assert _compute_timeline_filter(fields, "book.m4b") is None
    fields["duration_ts"] = str(1000 * samples_per_frame + 48000 // 2)
    assert _compute_timeline_filter(fields, "book.m4b")
