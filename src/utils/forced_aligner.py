"""CTC forced alignment via torchaudio MMS_FA (issue #426, Phase B).

Aligns an audiobook directly against the *known* ebook text and emits dense
per-word ``{char, ts}`` anchors — no transcription and no lexical n-gram matching.
The output slots straight into the same alignment map the lexical pipeline
produces, in the canonical ``full_text`` character space that
``EbookParser.get_locator_from_char_offset`` re-parses.

torch/torchaudio are heavy and ship only in the opt-in ``-ctc`` image, so every
import here is lazy: on the standard image ``ForcedAligner.is_available()`` is
False and callers fall back to the Whisper/lexical pipeline. Any failure inside
``align`` returns ``None`` for the same reason — a broken alignment must never be
worse than the existing path.

MMS_FA facts (verified against torchaudio 2.11): the token vocabulary is lowercase
``a``–``z`` plus apostrophe (blank ``-`` = index 0, star ``*`` = last index), at a
16 kHz sample rate. Words are normalized to that character set; anything else
(digits, punctuation) is dropped, and a word left empty is skipped — its char
offset simply does not appear as an anchor, which the dense remaining anchors and
linear interpolation absorb.
"""

from __future__ import annotations

import bisect
import errno
import logging
import math
import os
import re
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Tuple, Union

logger = logging.getLogger(__name__)

# Called with the seconds of audio the emissions pass has covered so far.
AudioProgressCallback = Callable[[float], None]


def report_audio_progress(progress_callback: Optional[AudioProgressCallback], seconds: float) -> None:
    """Hand ``seconds`` to ``progress_callback``. Progress is informational, so a
    failing callback is logged and never fails the alignment pass."""
    if progress_callback is None:
        return
    try:
        progress_callback(seconds)
    except Exception:
        logger.debug("CTC progress callback failed", exc_info=True)

# MMS_FA accepts lowercase latin + apostrophe only.
_MMS_CHARS_RE = re.compile(r"[^a-z']")
# Emission is computed in windows of this many seconds to bound peak memory on the
# model forward pass for long audiobooks; the log-prob frames are concatenated.
_EMIT_WINDOW_SECONDS = 30
# Consecutive full-length windows are grouped into one forward call of up to this
# many rows; fewer, larger forward calls cut Python/kernel-launch overhead on GPU.
_EMIT_BATCH_WINDOWS = 4
# Decode on the container's timeline. An m4b stitched from separately encoded
# chapters declares longer durations on the packets at the joins than they decode
# to: What Lies in the Woods' 41 such packets add 1.57 s that players, seeks and
# copied audio honour but a plain decode drops, so every timestamp after a join
# ran early (1.3 s by the end against Whisper word times). This fills each gap
# over 10 ms with silence. 60 of 761 AAC books on the reference install have such
# gaps.
CONTAINER_TIMELINE_FILTER = "aresample=async=1:min_hard_comp=0.01:first_pts=0"
# The opposite defect -- packets stamped shorter than the audio they hold (Dark
# Resurrection: 5,235 one-sample durations, 121 s) -- would make the same filter
# DROP real audio, so it is applied only when the container declares more time
# than the frames decode to, by more than this.
_CONTAINER_GAP_MIN_SECONDS = 0.05


def _probe_audio_stream(path: Union[str, os.PathLike]) -> Optional[Dict[str, str]]:
    """Probe the first audio stream (a:0) once, returning all relevant fields.

    Returns None if the probe fails.
    """
    import subprocess

    try:
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries",
             "stream=codec_name,profile,sample_rate,duration,duration_ts,nb_frames,time_base",
             "-of", "default=nw=1", str(path)],
            capture_output=True, text=True, timeout=60, check=True,
        )
        out = result.stdout or ""
        return dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
    except (subprocess.SubprocessError, OSError, ValueError) as e:
        logger.debug("Could not probe the container timeline of '%s': %s", path, e)
        return None


def _compute_timeline_filter(fields: Dict[str, str], path: Union[str, os.PathLike]) -> Optional[str]:
    """Compute the container timeline filter from probe fields, logging if applied."""
    if fields.get("codec_name") != "aac":
        return None
    try:
        num, den = (int(x) for x in fields["time_base"].split("/"))
        declared = int(fields["duration_ts"]) * num / den
        rate, frames = int(fields["sample_rate"]), int(fields["nb_frames"])
        profile = fields.get("profile", "")
        samples_per_frame = 2048 if profile.startswith("HE-AAC") else 1024
        if profile.startswith("xHE-AAC"):
            # USAC frames hold 1024, 2048 or 4096 samples; the header's own ratio says which.
            samples_per_frame *= max(1, round(declared * rate / (frames * 1024)))
        decoded = frames * samples_per_frame / rate
    except (KeyError, ValueError, ZeroDivisionError):
        return None
    if declared - decoded > _CONTAINER_GAP_MIN_SECONDS:
        logger.info(
            "⏱️ Audio '%s' declares %.2fs more than its frames hold; decoding on the "
            "container timeline", path, declared - decoded,
        )
        return CONTAINER_TIMELINE_FILTER
    return None


def container_timeline_filter(path: Union[str, os.PathLike]) -> Optional[str]:
    """The ffmpeg ``-af`` filter that keeps ``path``'s decode on its container
    timeline, or ``None`` when it needs none (or cannot be probed).

    Reads only the stream header: an AAC track whose declared duration exceeds
    ``nb_frames`` x samples-per-frame has timestamp gaps a plain decode would
    drop (see :data:`CONTAINER_TIMELINE_FILTER`). Anything else decodes as before.
    """
    fields = _probe_audio_stream(path)
    if not fields:
        return None
    return _compute_timeline_filter(fields, path)


class _AudioStreamInfo(NamedTuple):
    """First audio stream metadata and ffmpeg decode args for CTC alignment."""
    codec_name: str
    profile: str
    stream_duration: Optional[float]
    ffmpeg_args: List[str]


def _probe_first_audio_stream(path: Union[str, os.PathLike]) -> Optional[_AudioStreamInfo]:
    """Probe the first audio stream (a:0) and return metadata + ffmpeg decode args.

    Returns None if the stream cannot be probed. The ffmpeg args include:
      - ``-xerror`` to stop on errors
      - ``-map 0:a:0`` to explicitly select the first audio stream
      - ``-af <timeline_filter>`` when the container has AAC timestamp gaps

    The duration is the declared audio-stream duration in seconds, when available.
    """
    fields = _probe_audio_stream(path)
    if not fields:
        return None

    # Prefer the stream's direct duration; duration_ts * time_base is a fallback.
    stream_duration: Optional[float] = None
    try:
        direct_duration = float(fields.get("duration", "nan"))
        if math.isfinite(direct_duration) and direct_duration > 0:
            stream_duration = direct_duration
    except (TypeError, ValueError):
        pass
    if stream_duration is None:
        try:
            duration_ts = int(fields.get("duration_ts", "0") or 0)
            num, den = (int(x) for x in fields["time_base"].split("/"))
            if duration_ts > 0 and den > 0:
                stream_duration = duration_ts * num / den
                if not (math.isfinite(stream_duration) and stream_duration > 0):
                    stream_duration = None
        except (KeyError, ValueError, ZeroDivisionError):
            stream_duration = None

    return _AudioStreamInfo(
        codec_name=fields.get("codec_name", ""),
        profile=fields.get("profile", ""),
        stream_duration=stream_duration,
        ffmpeg_args=_build_ffmpeg_decode_args(_compute_timeline_filter(fields, path)),
    )


def _build_ffmpeg_decode_args(timeline_filter: Optional[str]) -> List[str]:
    """Build the base ffmpeg decode arguments for CTC alignment.

    Always includes ``-xerror`` and ``-map 0:a:0``. Adds ``-af`` with the
    timeline filter when provided.
    """
    args = ["-xerror", "-map", "0:a:0"]
    if timeline_filter:
        args.extend(["-af", timeline_filter])
    return args


def _codec_shortfall_hint(codec_name: str, profile: str) -> str:
    """Return a hint for codec/profile shortfall errors.

    For xHE-AAC/USAC, suggests converting to AAC-LC using an xHE-AAC-capable
    decoder. For HE-AAC, suggests converting to AAC-LC. Other codecs return
    an empty string.
    """
    if codec_name == "aac":
        if profile.startswith("xHE-AAC") or profile.startswith("USAC"):
            return " (xHE-AAC/USAC: convert to AAC-LC using an xHE-AAC-capable decoder)"
        if profile.startswith("HE-AAC"):
            return " (HE-AAC: convert to AAC-LC)"
    return ""


def strict_decode_args(paths: List[Union[str, os.PathLike]]) -> List[str]:
    """``["-xerror"]`` when any of ``paths`` is xHE-AAC, else ``[]``.

    FFmpeg lacks parts of USAC and can write damaged audio with exit code 0. Other
    codecs stay lenient, so a book with one bad frame keeps working.
    """
    for path in paths:
        if (_probe_audio_stream(path) or {}).get("profile", "").startswith("xHE-AAC"):
            return ["-xerror"]
    return []


XHE_AAC_HINT = _codec_shortfall_hint("aac", "xHE-AAC")


def _validate_decoded_track(
    path: Union[str, os.PathLike], samples: int, sample_rate: int, stream: Optional[_AudioStreamInfo],
) -> None:
    """Reject empty PCM and material per-track duration loss."""
    if samples == 0:
        raise AudioDecodeError(f"ffmpeg produced no audio samples for {path}")
    if stream is None or stream.stream_duration is None:
        return
    decoded_duration = samples / sample_rate
    shortfall = stream.stream_duration - decoded_duration
    if shortfall > 2.0 and shortfall > stream.stream_duration * 0.05:
        raise AudioDecodeError(
            f"ffmpeg decoded only {decoded_duration:.2f}s of {stream.stream_duration:.2f}s "
            f"{_decode_error_detail(f'for {path}', stream)}"
        )


def _decode_error_detail(errors: str, stream: Optional[_AudioStreamInfo]) -> str:
    """Add probed codec details to an FFmpeg failure when available."""
    if stream is None or not stream.codec_name:
        return errors
    codec = "/".join(filter(None, (stream.codec_name, stream.profile)))
    hint = _codec_shortfall_hint(stream.codec_name, stream.profile)
    return f"({codec}){hint} {errors}"


class AudioDecodeError(RuntimeError):
    """ffmpeg could not decode a source audio file (a damaged or unsupported file)."""


class ForcedAligner:
    """Lazily-loaded torchaudio MMS_FA forced aligner (see module docstring)."""

    def __init__(self):
        self._model = None
        self._dict: Optional[Dict[str, int]] = None
        self._device = None
        self._sample_rate = 16000
        # Temp decoded-audio files to unlink after each align (see _load_audio).
        self._tmp_audio_files: List[str] = []

    # -- availability -------------------------------------------------------- #

    @staticmethod
    def is_available() -> bool:
        """True when torch + torchaudio are importable (i.e. on the -ctc image)."""
        import importlib.util
        try:
            return bool(
                importlib.util.find_spec("torch")
                and importlib.util.find_spec("torchaudio")
            )
        except (ImportError, ValueError):
            return False

    def _resolve_device(self) -> str:
        pref = os.environ.get("CTC_DEVICE", "auto").strip().lower()
        import torch
        if pref == "cuda":
            return "cuda" if torch.cuda.is_available() else "cpu"
        if pref == "cpu":
            return "cpu"
        return "cuda" if torch.cuda.is_available() else "cpu"

    def _load(self):
        """Load and cache the MMS_FA model + token dictionary."""
        if self._model is not None:
            return
        import torch  # noqa: F401
        import torchaudio

        bundle = torchaudio.pipelines.MMS_FA
        self._sample_rate = bundle.sample_rate
        self._device = self._resolve_device()
        model = os.environ.get("CTC_MODEL", "mms_fa").strip().lower()
        if model not in ("", "mms_fa"):
            logger.warning(
                f"⚠️ CTC: unknown CTC_MODEL '{model}', using mms_fa (the only supported bundle)"
            )
        if self._device == "cpu":
            raw_threads = os.environ.get("ALIGN_THREADS", "").strip()
            if raw_threads:
                try:
                    n_threads = max(1, int(raw_threads))
                    torch.set_num_threads(n_threads)
                except (TypeError, ValueError):
                    pass
        logger.info(f"⚙️ CTC: loading MMS_FA forced aligner on {self._device}")
        self._model = bundle.get_model(with_star=False).to(self._device).eval()
        self._dict = bundle.get_dict()

    def release(self) -> None:
        """Release cached CTC model weights/sessions to reclaim RAM on memory-constrained hosts."""
        had_session = getattr(self, "_session", None) is not None
        if self._model is not None or self._dict is not None or had_session:
            self._model = None
            self._dict = None
            if hasattr(self, "_session"):
                self._session = None
            import gc
            gc.collect()

    # -- pure helpers (unit-tested without torch) ---------------------------- #

    @staticmethod
    def _book_words(full_text: str) -> List[Tuple[str, int]]:
        """Return ``[(mms_word, char_offset)]`` for each whitespace token.

        ``char_offset`` indexes into ``full_text`` (the canonical coordinate space
        the locator resolver re-parses). Words that hold no MMS-alignable character
        are dropped, so every entry can be tokenized and aligned.
        """
        words: List[Tuple[str, int]] = []
        for match in re.finditer(r"\S+", full_text):
            mms = _MMS_CHARS_RE.sub("", match.group().lower())
            if mms:
                words.append((mms, match.start()))
        return words

    @staticmethod
    def _build_map(
        entries: List[Tuple[str, int]],
        word_start_times: List[float],
        full_text: str,
    ) -> List[Dict]:
        """Assemble the ``[{char, ts}]`` map from aligned word start times.

        ``entries`` and ``word_start_times`` are parallel and already in reading
        order, so the anchors are monotonic by construction. A ``(0, 0.0)`` head
        and a ``(len(full_text), last_ts)`` tail are added so interpolation covers
        the whole book.
        """
        if not entries or len(entries) != len(word_start_times):
            return []
        anchors: List[Dict] = []
        if entries[0][1] > 0:
            anchors.append({"char": 0, "ts": 0.0})
        for (_word, char), ts in zip(entries, word_start_times):
            anchors.append({"char": int(char), "ts": round(float(ts), 3)})
        last_ts = anchors[-1]["ts"]
        if anchors[-1]["char"] < len(full_text):
            anchors.append({"char": len(full_text), "ts": last_ts})
        return anchors

    # -- alignment ----------------------------------------------------------- #

    def _emissions(self, waveform, progress_callback: Optional[AudioProgressCallback] = None):
        """Model forward in batches of equal-length windows; concatenate log-prob
        frames into a single ``[1, T, C]`` tensor.

        ``progress_callback``, when given, receives the seconds of audio covered
        after each window (see `report_audio_progress`).

        Consecutive full-length ``_EMIT_WINDOW_SECONDS`` windows are grouped into
        batches of up to ``_EMIT_BATCH_WINDOWS`` and run as one ``[B, window]``
        forward call; the final window (usually shorter) is never batched or
        padded and always runs alone as ``[1, len]``, so the per-window frame
        counts stay exactly what an unbatched loop would produce. On CUDA every
        forward runs under ``torch.autocast(..., dtype=torch.float16)`` and the
        emission is cast back to float32 before it is stored; on CPU precision is
        unchanged. A batched forward that raises ``torch.cuda.OutOfMemoryError``
        is logged once, clears the CUDA cache, retries that batch's windows one at
        a time, and disables further batching for the rest of this call.
        """
        import torch

        window = int(_EMIT_WINDOW_SECONDS * self._sample_rate)
        total = waveform.size(1)
        use_amp = getattr(self._device, "type", self._device) == "cuda"
        num_full = total // window
        tail_len = total - num_full * window

        def forward(batch):
            batch = batch.to(self._device)
            if use_amp:
                with torch.autocast(device_type="cuda", dtype=torch.float16):
                    emission, _ = self._model(batch)
                # forced_align/merge_tokens need float32; autocast output may be fp16.
                return emission.float()
            emission, _ = self._model(batch)
            return emission

        chunks = []
        processed = 0
        logged = 0
        batching_disabled = False

        def maybe_log():
            nonlocal logged
            report_audio_progress(progress_callback, processed / self._sample_rate)
            if processed - logged >= 300 * self._sample_rate or processed >= total:
                logger.info(
                    "⚙️ CTC: emissions %.0f/%.0fs on %s",
                    processed / self._sample_rate, total / self._sample_rate, self._device,
                )
                logged = processed

        with torch.inference_mode():
            for batch_start in range(0, num_full, _EMIT_BATCH_WINDOWS):
                indices = range(batch_start, min(batch_start + _EMIT_BATCH_WINDOWS, num_full))
                pieces = [waveform[:, idx * window : (idx + 1) * window].squeeze(0) for idx in indices]
                emission = None
                if not batching_disabled:
                    try:
                        emission = forward(torch.stack(pieces, dim=0))
                    except torch.cuda.OutOfMemoryError:
                        logger.warning(
                            "⚠️ CTC: batched emissions forward ran out of GPU memory; "
                            "falling back to single-window forwards for the rest of this call",
                            exc_info=True,
                        )
                        torch.cuda.empty_cache()
                        batching_disabled = True
                        emission = None
                if emission is not None:
                    # forced_align dispatches on the emission device.
                    for row in range(emission.size(0)):
                        chunks.append(emission[row : row + 1])
                        processed += window
                        maybe_log()
                else:
                    for piece in pieces:
                        chunks.append(forward(piece.unsqueeze(0)))
                        processed += window
                        maybe_log()

            if tail_len > 0:
                chunks.append(forward(waveform[:, num_full * window : total]))
                processed = total
                maybe_log()

        return torch.cat(chunks, dim=1)

    def _load_audio(self, audio_paths):
        """Decode one or more parts to a mono float32 waveform at the model rate.

        Decoding goes through the ffmpeg CLI (already required by the image for audio
        normalization) rather than ``torchaudio.load``: it accepts every audiobook
        container (m4b/mp3/…), downmixes and resamples in one pass, and avoids
        torchaudio's torchcodec backend and its strict FFmpeg-version coupling.

        All parts are streamed sequentially into a single temp file on disk and the
        returned waveform is a memory-map of it, so RAM stays bounded to the windows
        ``_emissions`` actually touches. Decoding a multi-hour book straight into a RAM
        buffer (subprocess PIPE + numpy copy) peaked at several GB and OOM-killed the
        container (#426). The temp file is unlinked by ``align`` after use.
        """
        import torch

        return torch.from_numpy(self._decode_to_memmap(audio_paths)).unsqueeze(0)

    def _decode_to_memmap(self, audio_paths):
        """Decode ``audio_paths`` (see `_load_audio`) into a temp file and return a
        ``[samples]`` float32 memory-map of it; the file is unlinked after `align`.

        Validates the decoded PCM: rejects empty output, and rejects a shortfall
        greater than both 2 seconds AND 5% of the expected stream duration with
        an ``AudioDecodeError`` that includes the codec, expected/decoded durations,
        and an xHE-AAC/USAC conversion hint when applicable.
        """
        import subprocess
        import tempfile

        import numpy as np

        if isinstance(audio_paths, (str, os.PathLike)):
            audio_paths = [audio_paths]

        tmp = tempfile.NamedTemporaryFile(suffix=".f32le", delete=False)
        tmp_path = tmp.name
        tmp.close()
        try:
            with open(tmp_path, "wb") as out:
                for path in audio_paths:
                    stream_info = _probe_first_audio_stream(path)
                    ffmpeg_args = stream_info.ffmpeg_args if stream_info else _build_ffmpeg_decode_args(None)
                    start_pos = out.tell()
                    try:
                        subprocess.run(
                            ["ffmpeg", "-nostdin", "-loglevel", "error", "-i", str(path), *ffmpeg_args,
                             "-f", "f32le", "-ac", "1", "-ar", str(self._sample_rate), "pipe:1"],
                            stdout=out, stderr=subprocess.PIPE, check=True,
                        )
                    except subprocess.CalledProcessError as e:
                        errors = (e.stderr or b"").decode("utf-8", "replace").strip()[-300:]
                        # A signal (OOM kill, shutdown) or a full disk is not a damaged file.
                        if e.returncode <= 0 or os.strerror(errno.ENOSPC) in errors:
                            raise
                        errors = _decode_error_detail(errors, stream_info)
                        raise AudioDecodeError(f"ffmpeg could not decode {path}: {errors}") from e
                    _validate_decoded_track(path, (out.tell() - start_pos) // 4, self._sample_rate, stream_info)

            num_samples = os.path.getsize(tmp_path) // 4
            if num_samples == 0:
                raise AudioDecodeError("ffmpeg produced no audio samples")
        except Exception:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise

        self._tmp_audio_files.append(tmp_path)
        return np.memmap(tmp_path, dtype="<f4", mode="r", shape=(num_samples,))

    def _cleanup_tmp_audio(self):
        while self._tmp_audio_files:
            path = self._tmp_audio_files.pop()
            try:
                os.unlink(path)
            except OSError:
                pass

    def _target_tokens(self, full_text: str, text_range: Optional[Tuple[int, int]] = None,
                       exclude_spans: Optional[List[Tuple[int, int]]] = None
                       ) -> Tuple[List[List[int]], List[Tuple[str, int]]]:
        """Build per-word CTC token ids for the words `align()` would actually target.

        Re-derives the same ``word_tokens``/``kept`` pair `align()` builds: words from
        `_book_words` within ``text_range``, with any word inside `exclude_spans`
        dropped, each converted to token ids via `self._dict`. This is the single
        implementation of that bookkeeping — `align()` and `can_single_pass` both call
        it, so a doomed pass's target-token count is always derived the same way it
        will actually be counted.

        Requires `self._dict` to already be loaded (call `self._load()` first).
        Returns ``([], [])`` when ``text_range`` is invalid or no word survives.
        """
        start, end = text_range if text_range is not None else (0, len(full_text))
        if not 0 <= start < end <= len(full_text):
            return [], []
        spans: List[Tuple[int, int]] = []
        for lo, hi in sorted(exclude_spans or []):
            lo, hi = max(start, lo), min(end, hi)
            if lo >= hi:
                continue
            if spans and lo <= spans[-1][1]:
                spans[-1] = (spans[-1][0], max(spans[-1][1], hi))
            else:
                spans.append((lo, hi))
        entries = [(word, char + start) for word, char in self._book_words(full_text[start:end])]
        word_tokens: List[List[int]] = []
        kept: List[Tuple[str, int]] = []
        span_idx = 0
        for word, char in entries:
            while span_idx < len(spans) and spans[span_idx][1] <= char:
                span_idx += 1
            if span_idx < len(spans) and spans[span_idx][0] <= char < spans[span_idx][1]:
                continue
            ids = [self._dict[c] for c in word if c in self._dict]
            if not ids:
                continue
            word_tokens.append(ids)
            kept.append((word, char))
        return word_tokens, kept

    def can_single_pass(self, audio_duration_seconds: float, full_text: str,
                        text_range: Optional[Tuple[int, int]] = None,
                        exclude_spans: Optional[List[Tuple[int, int]]] = None) -> bool:
        """Decode-free pre-flight: would a single forced_align pass fit this book?

        Mirrors the sizing check `align()` only discovers after paying for a full
        audio decode (issue #426: a 106,703s/846 MB book cost ~59s of pure waste
        decoding once just to learn it needed the chunked path, then decoded again
        for that path). Frames are estimated from ``audio_duration_seconds`` exactly
        as `align()` estimates them from a decoded waveform
        (``waveform.size(1) // 320`` — the MMS/wav2vec2 downsample factor already
        assumed there), so ``int(audio_duration_seconds * self._sample_rate) // 320``
        reproduces the same estimate without decoding anything. Loads the model
        (`self._load()`) since the sizing decision needs `self._dict` (to count
        target tokens via `_target_tokens`) and `self._device`, but never touches
        audio.

        Returns False when the aligner is unavailable, the model fails to load, or
        the text yields no alignable tokens in range — all of these already mean
        `align()` itself would fail, so it is always safe to skip a decode over them.
        """
        if not self.is_available():
            return False
        try:
            self._load()
            word_tokens, _kept = self._target_tokens(full_text, text_range, exclude_spans)
            if not word_tokens:
                return False
            num_targets = sum(len(ids) for ids in word_tokens)
            est_frames = max(1, int(audio_duration_seconds * self._sample_rate) // 320)
            return self._single_pass_fits(self._device, est_frames, num_targets)
        except Exception:
            logger.error("❌ CTC pre-flight sizing check failed", exc_info=True)
            return False

    def align(self, audio_paths: str | os.PathLike | List[str | os.PathLike], full_text: str,
              text_range: Optional[Tuple[int, int]] = None,
              boundaries: Optional[List[Dict]] = None,
              exclude_spans: Optional[List[Tuple[int, int]]] = None,
              precomputed: Optional[Tuple[Any, float]] = None,
              progress_callback: Optional[AudioProgressCallback] = None) -> Optional[List[Dict]]:
        """Force-align audio (one path or a list of parts) to ``full_text``.

        A single forced_align pass costs ~frames x tokens and only fits short books.
        When ``boundaries`` (an existing ``[{char, ts}]`` lexical map) is supplied and
        a single pass would be too large, the book is aligned in text-partitioned
        chunks whose audio windows come from those boundaries — so any length fits.
        Half-open ``exclude_spans`` contain unnarrated text: omit their words and
        break chunks at each gap, leaving the final map to interpolate across it.

        ``precomputed`` is ``(emission, seconds_per_frame)`` from `emissions_for`, so a
        caller that already ran the model (to build a chapter-search prior) does not
        decode and run it again.

        ``progress_callback`` receives the seconds of audio the emissions pass has
        covered (not called when ``precomputed`` skips that pass).

        Returns a ``{char, ts}`` map, or ``None`` on any failure (missing deps,
        decode error, empty text) so the caller can fall back to the lexical pipeline.
        """
        if not self.is_available():
            return None
        start, end = text_range if text_range is not None else (0, len(full_text))
        if not 0 <= start < end <= len(full_text):
            return None
        spans: List[Tuple[int, int]] = []
        for lo, hi in sorted(exclude_spans or []):
            lo, hi = max(start, lo), min(end, hi)
            if lo >= hi:
                continue
            if spans and lo <= spans[-1][1]:
                spans[-1] = (spans[-1][0], max(spans[-1][1], hi))
            else:
                spans.append((lo, hi))
        if spans and (not boundaries or len(boundaries) < 2):
            logger.warning("⚠️ CTC: unnarrated spans require lexical boundaries; falling back to lexical")
            return None
        entries = [(word, char + start) for word, char in self._book_words(full_text[start:end])]
        if not entries:
            logger.warning("⚠️ CTC: no alignable words in ebook text; skipping")
            return None
        try:
            F, torch = self._alignment_backend()

            self._load()

            word_tokens, kept = self._target_tokens(full_text, text_range, exclude_spans)
            if not word_tokens:
                return None
            num_targets = sum(len(ids) for ids in word_tokens)

            if precomputed is not None:
                emission, seconds_per_frame = precomputed
                num_frames = self._frames(emission)
            else:
                emission, seconds_per_frame = self._decode_and_emit(
                    audio_paths, boundaries, num_targets,
                    progress_callback=progress_callback,
                )
                if emission is None:
                    return None
                num_frames = self._frames(emission)

            # forced_align allocates a work buffer that grows ~with frames x tokens.
            # An oversized single pass does not raise a catchable error — it aborts
            # the whole process (CPU: 32-bit back-pointer overflow; GPU: the CUDA
            # kernel exceeds device memory and aborts, taking the container down, #426).
            device = getattr(emission, "device", self._device)
            if not spans and self._single_pass_fits(device, num_frames, num_targets):
                logger.info(
                    "⚙️ CTC: forced_align on %s (%s frames, %s tokens)",
                    device, num_frames, num_targets,
                )
                word_times = self._segment_word_times(
                    F, torch, emission, word_tokens, seconds_per_frame,
                )
                if word_times is None:
                    return None
                char_times = [(kept[i][1], word_times[i]) for i in range(len(kept))]
            elif boundaries and len(boundaries) >= 2:
                logger.info(
                    "⚙️ CTC: chunked forced_align (%s frames, %s tokens, %s words) against "
                    "%s lexical boundary points",
                    num_frames, num_targets, len(kept), len(boundaries),
                )
                char_times = self._chunked_word_times(
                    F, torch, emission, kept, word_tokens, seconds_per_frame, boundaries,
                    exclude_spans=spans,
                )
            else:
                # Too large for one pass and no prior map to chunk against.
                if getattr(device, "type", device) == "cpu":
                    logger.warning(
                        "⚠️ CTC: CPU alignment exceeds the safe back-pointer limit "
                        "(%s frames, %s tokens); falling back to lexical alignment",
                        num_frames, num_targets,
                    )
                else:
                    logger.warning(
                        "⚠️ CTC: alignment too large for a single GPU pass and no prior "
                        "map to chunk against (%s frames, %s tokens); falling back to lexical",
                        num_frames, num_targets,
                    )
                return None

            anchors = self._stitch_char_times(char_times)
            if len(anchors) < 2:
                logger.warning("⚠️ CTC: too few aligned anchors; falling back to lexical")
                return None
            # Keep canonical EPUB offsets, but do not map the end of narration to
            # the end of an unnarrated bonus excerpt.
            alignment_map = self._build_map(
                [(None, ch) for ch, _ts in anchors],
                [ts for _ch, ts in anchors],
                full_text[:end],
            )
            logger.info(
                f"🎯 CTC: forced-aligned {len(anchors)} words -> {len(alignment_map)} anchors "
                f"({num_frames} frames, {seconds_per_frame * num_frames:.0f}s audio)"
            )
            return alignment_map or None

        except AudioDecodeError as e:
            # A damaged audio file is a data problem the reader fixes, not a bridge fault.
            logger.warning(f"⚠️ CTC forced alignment failed: {e}", exc_info=True)
            return None
        except Exception as e:
            logger.error(f"❌ CTC forced alignment failed: {e}", exc_info=True)
            return None
        finally:
            self._cleanup_tmp_audio()

    def emissions_for(self, audio_paths,
                      progress_callback: Optional[AudioProgressCallback] = None) -> Optional[Tuple[Any, float]]:
        """Decode ``audio_paths`` and run the model once: ``(emission, seconds_per_frame)``.

        ``emission`` is the ``[1, T, C]`` log-prob tensor `align` consumes; pass the
        pair back as ``align(..., precomputed=...)`` to reuse it. Returns ``None`` on
        any failure. Temp decode files are removed before returning.
        ``progress_callback`` receives the seconds of audio covered so far.
        """
        if not self.is_available():
            return None
        try:
            self._load()
            logger.info("⚙️ CTC: decoding audio at %s Hz", self._sample_rate)
            waveform = self._load_audio(audio_paths)
            logger.info(
                "⚙️ CTC: decoded %.0fs audio; computing emissions on %s",
                self._frames(waveform) / self._sample_rate, self._device,
            )
            emission = self._emissions(waveform, progress_callback=progress_callback)  # [1, T, C], log-probs
            return emission, self._frames(waveform) / self._frames(emission) / self._sample_rate
        except AudioDecodeError as e:
            logger.warning(f"⚠️ CTC emissions failed: {e}", exc_info=True)
            return None
        except Exception as e:
            logger.error(f"❌ CTC emissions failed: {e}", exc_info=True)
            return None
        finally:
            self._cleanup_tmp_audio()

    def _decode_and_emit(self, audio_paths, boundaries: Optional[List[Dict]],
                         num_targets: int,
                         progress_callback: Optional[AudioProgressCallback] = None) -> Tuple[Optional[Any], float]:
        """`align`'s own decode + emissions pass, refusing before the GPU forward
        when a single pass could not fit and there is no prior to chunk against."""
        logger.info("⚙️ CTC: decoding audio at %s Hz", self._sample_rate)
        waveform = self._load_audio(audio_paths)

        # Skip the expensive emissions pass when a single forced_align could not fit
        # anyway and there is no prior map to chunk against (a new long book on its
        # first attempt): estimate frames from the sample count (MMS/wav2vec2 downsample
        # ~320 samples/frame) so the doomed pass costs only a decode, not a GPU forward.
        est_frames = max(1, self._frames(waveform) // 320)
        can_chunk = bool(boundaries and len(boundaries) >= 2)
        if not can_chunk and not self._single_pass_fits(self._device, est_frames, num_targets):
            if getattr(self._device, "type", self._device) == "cpu":
                logger.warning(
                    "⚠️ CTC: CPU alignment exceeds the safe back-pointer limit "
                    "(~%s frames, %s tokens); falling back to lexical alignment",
                    est_frames, num_targets,
                )
            else:
                logger.warning(
                    "⚠️ CTC: alignment too large for a single GPU pass and no prior map "
                    "to chunk against (~%s frames, %s tokens); falling back to lexical",
                    est_frames, num_targets,
                )
            return None, 0.0

        logger.info(
            "⚙️ CTC: decoded %.0fs audio; computing emissions on %s",
            self._frames(waveform) / self._sample_rate, self._device,
        )
        emission = self._emissions(waveform, progress_callback=progress_callback)  # [1, T, C], log-probs
        return emission, self._frames(waveform) / self._frames(emission) / self._sample_rate

    def ctc_vocab(self) -> Tuple[int, Dict[int, str]]:
        """``(blank_id, {token_id: char})`` for greedy-decoding this model's emissions."""
        self._load()
        return 0, {token_id: char for char, token_id in self._dict.items()}

    @staticmethod
    def _frames(x: Any) -> int:
        """Length of dim 1 of a torch tensor (``size(1)``) or numpy array (``shape[1]``)."""
        size = getattr(x, "size", None)
        return int(size(1)) if callable(size) else int(x.shape[1])

    def _alignment_backend(self) -> Tuple[Any, Any]:
        """``(torchaudio.functional, torch)``, handed to `_segment_word_times`."""
        import torch
        import torchaudio.functional as F

        return F, torch

    # -- single-pass sizing + chunked alignment ------------------------------ #

    # Text is partitioned into chunks of at most this many CTC tokens; each chunk's
    # forced_align then costs ~chunk_frames x chunk_tokens, tiny regardless of book
    # length. ~8000 chars of a normal narration is a few minutes of audio.
    _MAX_CHUNK_TOKENS = 8000
    # Extra audio kept on each side of a chunk so a slightly-off lexical boundary
    # still contains the chunk's true speech (edge audio is absorbed by forced_align).
    _CHUNK_MARGIN_SECONDS = 15.0
    # Bound total second-pass native work as well as each call's memory footprint.
    _MAX_RECOVERY_CELLS = 2**38

    def _single_pass_fits(self, device, num_frames: int, num_targets: int) -> bool:
        """Whether one forced_align over the whole book is safe on this device."""
        cost = num_frames * (2 * num_targets + 1)
        if getattr(device, "type", device) == "cpu":
            return cost <= 2**31 - 1  # torchaudio's CPU back-pointer index is int32
        import torch
        try:
            free_bytes, _total = torch.cuda.mem_get_info()
        except Exception:
            free_bytes = 0
        # ~0.6 B per frame*token observed on a 12 GB card (Buy a Bullet ~2e10 fit; a
        # 5.7 h book ~5e11 aborted); keep a safety margin.
        return bool(free_bytes and cost * 0.6 < free_bytes * 0.7)

    def _segment_word_times(self, F, torch, emission, word_tokens: List[List[int]],
                            seconds_per_frame: float, frame_offset: int = 0):
        """forced_align one emission (slice) against ``word_tokens``.

        Returns per-word start times (parallel to ``word_tokens``, offset by
        ``frame_offset`` frames), or None if the token/span counts disagree.
        """
        targets = [tok for ids in word_tokens for tok in ids]
        if not targets:
            return None
        targets_t = torch.tensor([targets], dtype=torch.int32, device=emission.device)
        aligned, scores = F.forced_align(emission, targets_t, blank=0)
        # merge_tokens is a Python loop; move the small per-frame tensors to CPU once.
        spans = F.merge_tokens(aligned[0].cpu(), scores[0].cpu(), blank=0)
        if len(spans) != len(targets):
            logger.warning("⚠️ CTC: token/span mismatch (%s vs %s)", len(spans), len(targets))
            return None
        times: List[float] = []
        cursor = 0
        for ids in word_tokens:
            times.append((frame_offset + spans[cursor].start) * seconds_per_frame)
            cursor += len(ids)
        return times

    @staticmethod
    def _interp_ts(boundaries: List[Dict], char: int) -> float:
        """Linear-interpolate a timestamp at ``char`` from a ``[{char, ts}]`` map."""
        chars = [b.get("char", b.get("global_char", 0)) for b in boundaries]
        ts = [b["ts"] for b in boundaries]
        i = bisect.bisect_right(chars, char) - 1
        i = max(0, min(i, len(boundaries) - 2))
        c0, c1, t0, t1 = chars[i], chars[i + 1], ts[i], ts[i + 1]
        if c1 == c0:
            return float(t0)
        return float(t0 + (t1 - t0) * (char - c0) / (c1 - c0))

    def _recover_skipped_spans(self, F, torch, emission, kept: List[Tuple[str, int]],
                                word_tokens: List[List[int]], seconds_per_frame: float,
                                boundaries: List[Dict], word_ts: List[Optional[float]],
                                total_frames: int, exclude_spans: List[Tuple[int, int]]
                                ) -> List[Optional[float]]:
        """Recover missing words once, within CTC anchors and hard exclusion edges."""
        kept_chars = [char for _word, char in kept]
        breaks = {bisect.bisect_left(kept_chars, lo): hi for lo, hi in exclude_spans}
        edges = [0] + sorted(index for index in breaks if 0 < index < len(kept)) + [len(kept)]
        frames = [0] + [int(self._interp_ts(boundaries, breaks[index]) / seconds_per_frame)
                        for index in edges[1:-1]] + [total_frames]
        margin = max(1, int(round(self._CHUNK_MARGIN_SECONDS / seconds_per_frame)))
        # Prefix sums keep splitting linear in the word count, even for long gaps.
        offsets = [0]
        for tokens in word_tokens:
            offsets.append(offsets[-1] + len(tokens))
        work_left = self._MAX_RECOVERY_CELLS

        for region_start, region_end, audio_lo, audio_hi in zip(
                edges, edges[1:], frames, frames[1:]):
            i = region_start
            while i < region_end:
                if word_ts[i] is not None:
                    i += 1
                    continue
                j = i + 1
                while j < region_end and word_ts[j] is None:
                    j += 1
                # Only an exclusion edge can substitute for a missing CTC anchor.
                # At the book's outer edges we still leave the run interpolated.
                if (i == 0 or j == len(kept)):
                    i = j
                    continue
                fa = audio_lo if i == region_start else word_ts[i - 1] / seconds_per_frame
                fb = audio_hi if j == region_end else word_ts[j] / seconds_per_frame
                total_tokens = offsets[j] - offsets[i]
                if fb - fa <= total_tokens:
                    logger.debug("CTC recovery: words[%s:%s] have too little bracketing "
                                 "audio (%s frames for %s tokens); leaving gap",
                                 i, j, int(fb - fa), total_tokens)
                    i = j
                    continue

                p = i
                last_ts = fa * seconds_per_frame
                while p < j:
                    q = p
                    while q < j and offsets[q + 1] - offsets[p] <= self._MAX_CHUNK_TOKENS:
                        q += 1
                    if q == p:  # An individual word over the token limit cannot be split.
                        p += 1
                        continue
                    while True:
                        c0, c1 = offsets[p] - offsets[i], offsets[q] - offsets[i]
                        wlo = max(audio_lo, int(fa + (fb - fa) * c0 / total_tokens) - margin)
                        whi = min(audio_hi, int(fa + (fb - fa) * c1 / total_tokens) + margin)
                        token_count = c1 - c0
                        fits = (whi - wlo > token_count and
                                self._single_pass_fits(getattr(emission, "device", self._device),
                                                       whi - wlo, token_count))
                        if fits or q == p + 1:
                            break
                        q = p + (q - p) // 2
                    if not fits:
                        p = q
                        continue
                    cost = (whi - wlo) * (2 * token_count + 1)
                    if cost > work_left:
                        logger.warning("CTC recovery: work budget exhausted; leaving remaining gaps")
                        return word_ts
                    work_left -= cost
                    try:
                        times = self._segment_word_times(
                            F, torch, emission[:, wlo:whi], word_tokens[p:q],
                            seconds_per_frame, frame_offset=wlo,
                        )
                    except RuntimeError:
                        logger.debug("CTC recovery: words[%s:%s] failed; leaving gap",
                                     p, q, exc_info=True)
                        times = None
                    if times is not None:
                        for k, ts in enumerate(times):
                            # Overlapping windows can select an earlier occurrence.
                            # Preserve both bracketing anchors and previous recovery.
                            if last_ts <= ts <= fb * seconds_per_frame:
                                word_ts[p + k] = ts
                                last_ts = ts
                    p = q
                i = j
        return word_ts

    def _chunked_word_times(self, F, torch, emission, kept: List[Tuple[str, int]],
                            word_tokens: List[List[int]], seconds_per_frame: float,
                            boundaries: List[Dict],
                            exclude_spans: Optional[List[Tuple[int, int]]] = None):
        """Align text-partitioned chunks whose audio windows come from ``boundaries``.

        Each chunk holds a disjoint slice of words (so every word gets exactly one
        time); the audio window per chunk overlaps its neighbours by a margin so the
        chunk's true speech is fully contained. Returns ``[(char, ts)]`` for the words
        that aligned (failed chunks are skipped and covered by interpolation).
        """
        total_frames = self._frames(emission)
        margin = max(1, int(round(self._CHUNK_MARGIN_SECONDS / seconds_per_frame)))
        kept_chars = [char for _word, char in kept]
        breaks = {bisect.bisect_left(kept_chars, lo): hi for lo, hi in (exclude_spans or [])}
        break_indices = sorted(index for index in breaks if 0 < index < len(kept))
        break_frames = [int(self._interp_ts(boundaries, breaks[index]) / seconds_per_frame)
                        for index in break_indices]
        word_ts: List[Optional[float]] = [None] * len(kept)
        n = len(kept)
        i = 0
        skipped_chunks = skipped_words = failed_chunks = failed_words = 0
        while i < n:
            j, tok = i, 0
            while j < n and tok + len(word_tokens[j]) <= self._MAX_CHUNK_TOKENS:
                if j > i and j in breaks:
                    break
                tok += len(word_tokens[j])
                j += 1
            if j == i:
                j = i + 1
            last_chunk = j >= n
            char_lo = kept[i][1]
            char_hi = kept[n - 1][1] if last_chunk else kept[j][1]
            if j in breaks:
                char_hi = breaks[j]
            f_lo = max(0, int(self._interp_ts(boundaries, char_lo) / seconds_per_frame) - margin)
            tail_margin = margin * 2 if last_chunk else margin
            f_hi = min(total_frames,
                       int(self._interp_ts(boundaries, char_hi) / seconds_per_frame) + tail_margin)
            # There is no audio for an excluded span. Meet at the right matched
            # word's onset: the left anchor starts a whole n-gram earlier. Keeping
            # the ordinary 15s overlap here drags the left phrase into the right
            # narration and stitching then discards valid words at the seam.
            region = bisect.bisect_right(break_indices, i)
            if region:
                f_lo = max(f_lo, break_frames[region - 1])
            if region < len(break_frames):
                f_hi = min(f_hi, break_frames[region])
            seg_tokens = sum(len(word_tokens[k]) for k in range(i, j))
            if f_hi - f_lo <= seg_tokens:
                logger.debug("CTC: chunk words[%s:%s] has too few frames (%s) for %s "
                             "tokens; skipping", i, j, f_hi - f_lo, seg_tokens)
                skipped_chunks += 1
                skipped_words += j - i
                i = j
                continue
            times = self._segment_word_times(
                F, torch, emission[:, f_lo:f_hi], word_tokens[i:j], seconds_per_frame,
                frame_offset=f_lo,
            )
            if times is not None:
                for k, ts in enumerate(times):
                    word_ts[i + k] = ts
            else:
                logger.debug("CTC: chunk words[%s:%s] failed; leaving a gap", i, j)
                failed_chunks += 1
                failed_words += j - i
            i = j

        word_ts = self._recover_skipped_spans(
            F, torch, emission, kept, word_tokens, seconds_per_frame, boundaries,
            word_ts, total_frames, exclude_spans or [],
        )

        if skipped_chunks or failed_chunks:
            remaining = sum(ts is None for ts in word_ts)
            recovered = skipped_words + failed_words - remaining
            logger.log(
                logging.WARNING if remaining else logging.INFO,
                "⚠️ CTC: %d chunk(s)/%d words skipped for too few frames and %d chunk(s)/%d "
                "words failed to align in first pass; recovery aligned %d words; "
                "%d words remain interpolated (usually compressed lexical timing in the source map)",
                skipped_chunks, skipped_words, failed_chunks, failed_words, recovered, remaining,
            )

        results: List[Tuple[int, float]] = [
            (kept[k][1], word_ts[k]) for k in range(len(kept)) if word_ts[k] is not None
        ]
        return results

    @staticmethod
    def _stitch_char_times(char_times: List[Tuple[int, float]]) -> List[Tuple[int, float]]:
        """Order by char and drop timestamp inversions at chunk seams (monotonic)."""
        out: List[Tuple[int, float]] = []
        last_ts = -1.0
        for ch, ts in sorted(char_times, key=lambda ct: ct[0]):
            if ts >= last_ts:
                out.append((int(ch), float(ts)))
                last_ts = ts
        return out
