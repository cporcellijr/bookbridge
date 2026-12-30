"""
Audio Transcriber for abs-kosync-enhanced

UPDATED VERSION with:
- WAV normalization fix for ctranslate2/faster-whisper codec compatibility
- LRU transcript cache
- Long file splitting
- Configurable fuzzy match threshold
- Context gathering for text matching
- Dependency Injection for SmilExtractor
"""

import json
import requests
import logging
import os
import shutil
import subprocess
import gc
from pathlib import Path
from typing import Dict, List, Optional
import math
import re
from bisect import bisect_right
from collections import OrderedDict

from src.utils.forced_aligner import XHE_AAC_HINT, strict_decode_args
from src.utils.logging_utils import sanitize_log_data, time_execution
from src.utils.transcription_providers import get_transcription_provider
from src.utils.polisher import (
    Polisher,
    compact_nfkc,
    has_cjk_chars,
    is_cjk_dominant,
)
from src.utils.storyteller_transcript import StorytellerTranscript
from src.utils.file_transfers import (
    copy_file_to_path,
    response_declares_size,
    stream_response_to_path,
)
from src.utils.transcription_cancel import CancellationToken, is_cancelled
from src.services.audio_cache_ownership import book_cache_in_use, prune_cache_children, remove_owned
# We keep the import for type hinting, but we don't instantiate it directly anymore

logger = logging.getLogger(__name__)

# faster-whisper word times overhang their segment by up to ~0.1 s (measured live, #527).
WORD_SEGMENT_TOLERANCE_S = 0.5


class TranscriptionCancelled(Exception):
    """Raised inside a transcription worker when its mapping has been deleted."""


class AudioRejected(ValueError):
    """The source audio is short, empty or unreadable, so the same copy would fail again."""


class AudioTranscriber:
    # Accept the SMIL extractor and polisher as dependencies.
    def __init__(self, data_dir, smil_extractor, polisher: Polisher, ollama_client=None):
        self.data_dir = data_dir
        self.ollama_client = ollama_client
        self.cache_root = data_dir / "audio_cache"
        self.cache_root.mkdir(parents=True, exist_ok=True)

        self._transcript_cache = OrderedDict()
        self._cache_capacity = 3

        # Unified threshold logic
        self.match_threshold = int(os.environ.get("TRANSCRIPT_MATCH_THRESHOLD", os.environ.get("FUZZY_MATCH_THRESHOLD", 80)))

        # Use the injected instances.
        self.smil_extractor = smil_extractor
        self.polisher = polisher

    def invalidate_transcript_cache(self, abs_id: str) -> bool:
        """Delete a book's persisted Whisper transcript so the next run re-transcribes.

        The completed transcript is cached in ``_progress.json`` and reused to skip
        Whisper on a rebuild. A transcript captured before word-level timing shipped
        holds no per-word times, so Remap-to-word-level must drop it to force a fresh,
        word-timestamped transcription. Returns True if a cached transcript was removed.
        """
        progress_file = self.cache_root / str(abs_id) / "_progress.json"
        try:
            removed = progress_file.exists() and remove_owned(progress_file, self.cache_root, book_id=abs_id)
            if removed:
                logger.info(f"🗑️ Invalidated cached transcript for {abs_id} (Remap)")
            return removed
        except OSError as e:
            logger.warning(
                f"⚠️ Could not invalidate transcript cache for {abs_id}: {e}", exc_info=True
            )
            return False

    def has_word_timed_transcript(self, abs_id: str) -> bool:
        """Whether a completed cache contains usable word timings for re-alignment."""
        try:
            progress = json.loads((self.cache_root / str(abs_id) / '_progress.json').read_text())
            return bool(
                progress.get('done') and progress.get('chunks_completed', 0) > 0
                and self._valid_word_timed_segments(progress.get('transcript'))
            )
        except (OSError, ValueError, TypeError, AttributeError):
            return False

    def _valid_word_timed_segments(self, segments: object) -> bool:
        """Require complete, ordered word timings bounded by each segment."""
        if not isinstance(segments, list) or not segments:
            return False
        previous_word_start = 0.0
        for segment in segments:
            if not isinstance(segment, dict):
                return False
            start, end, text, words = (
                segment.get('start'), segment.get('end'), segment.get('text'),
                segment.get('words'),
            )
            if (not isinstance(start, (int, float)) or isinstance(start, bool)
                    or not isinstance(end, (int, float)) or isinstance(end, bool)
                    or not math.isfinite(start) or not math.isfinite(end)
                    or start < 0 or end < start or not isinstance(text, str)
                    or not isinstance(words, list) or not words):
                return False

            expected = self.polisher.normalize(text).replace(' ', '')
            actual = []
            for word in words:
                if not isinstance(word, dict) or not isinstance(word.get('word'), str):
                    return False
                word_start, word_end = word.get('start'), word.get('end')
                if (not word['word'].strip()
                        or not isinstance(word_start, (int, float)) or isinstance(word_start, bool)
                        or not isinstance(word_end, (int, float)) or isinstance(word_end, bool)
                        or not math.isfinite(word_start) or not math.isfinite(word_end)
                        or word_start < 0
                        or word_start < previous_word_start or word_end < word_start
                        or word_start < start - WORD_SEGMENT_TOLERANCE_S
                        or word_end > end + WORD_SEGMENT_TOLERANCE_S):
                    return False
                previous_word_start = word_start
                actual.append(word['word'])
            # Providers split words at hyphens and number punctuation ("$1" ",700."), so
            # compare the words' characters, not where the word boundaries fall.
            if self.polisher.normalize(' '.join(actual)).replace(' ', '') != expected:
                return False
        return True

    def get_cached_word_timed_transcript(
        self, abs_id: str, expected_duration: float
    ) -> Optional[List[Dict]]:
        """Return a completed cached word transcript with adequate duration coverage."""
        try:
            progress = json.loads(
                (self.cache_root / str(abs_id) / "_progress.json").read_text(encoding="utf-8")
            )
            segments = progress.get("transcript")
            if (not progress.get("done") or progress.get("chunks_completed", 0) <= 0
                    or not self._valid_word_timed_segments(segments)):
                return None
            duration = float(expected_duration)
            if not math.isfinite(duration) or duration <= 0:
                return None
            final_word_end = max(
                word["end"]
                for segment in segments
                for word in segment["words"]
            )
            actual_duration = (
                progress.get("cumulative_duration")
                if progress.get("vad_filter") is True else final_word_end
            )
            actual_duration = float(actual_duration)
            if not math.isfinite(actual_duration):
                return None
            try:
                self._check_audio_coverage(actual_duration, duration, stage="cached transcript")
            except ValueError:
                return None
            return segments
        except (OSError, ValueError, TypeError, AttributeError):
            return None

    @property
    def split_duration(self) -> int:
        """Local audio chunk length in seconds (lower for smaller GPUs).

        Read per access rather than cached in ``__init__``: the transcriber is a
        DI singleton, so a cached value would ignore settings changes until the
        next restart.
        """
        raw = os.environ.get("AUDIO_SPLIT_DURATION_MINUTES", "45")
        try:
            minutes = int(raw)
        except (TypeError, ValueError):
            logger.warning(f"⚠️ Invalid AUDIO_SPLIT_DURATION_MINUTES '{raw}', using 45", exc_info=True)
            minutes = 45
        return max(1, minutes) * 60

    @property
    def min_coverage(self) -> float:
        """Minimum fraction of the audiobook a transcript must span to be usable.

        A transcript that covers only part of the audio still aligns cleanly against
        the ebook, so nothing downstream notices — every position derived from that
        map is then silently wrong by 1/coverage. Read per access (DI singleton, so a
        cached value would ignore settings changes until restart). 0 disables.
        """
        raw = os.environ.get("TRANSCRIPT_MIN_COVERAGE", "0.85")
        try:
            coverage = float(raw)
        except (TypeError, ValueError):
            logger.warning(f"⚠️ Invalid TRANSCRIPT_MIN_COVERAGE '{raw}', using 0.85", exc_info=True)
            coverage = 0.85
        return min(max(0.0, coverage), 1.0)

    def _check_audio_coverage(self, actual_duration: float, expected_duration: Optional[float],
                              stage: str = "") -> None:
        """Raise when the audio/transcript we have falls short of the known runtime.

        Mirrors the SMIL fast-path failsafe (see transcribe_from_smil), which has
        always rejected a short transcript. The Whisper path had no equivalent, so a
        truncated download or a partial split was accepted as a complete book.
        """
        threshold = self.min_coverage
        if not threshold or not expected_duration or expected_duration <= 0:
            return
        if actual_duration is None or actual_duration <= 0:
            raise AudioRejected(
                f"TRANSCRIPT REJECTED: no audio duration resolved (expected {expected_duration:.0f}s)"
            )

        coverage = actual_duration / expected_duration
        if coverage < threshold:
            raise AudioRejected(
                f"TRANSCRIPT REJECTED: Coverage too low ({coverage:.1%}). "
                f"Expected {expected_duration:.0f}s, got {actual_duration:.0f}s"
                + (f" [{stage}]" if stage else "")
            )

    def _audio_covers_runtime(self, actual_duration: Optional[float], expected_duration: Optional[float]) -> bool:
        """Return True when the decoded audio meets the coverage bar for a known runtime.

        A falsy or zero expected_duration means there is nothing to judge against, so
        we return True (no basis for rejection). A falsy min_coverage also returns
        True (guard disabled). Otherwise we require actual_duration to be truthy and
        at least expected_duration * min_coverage.
        """
        threshold = self.min_coverage
        if not threshold or not expected_duration or expected_duration <= 0:
            return True
        if not actual_duration or actual_duration <= 0:
            return False
        return actual_duration >= expected_duration * threshold

    @staticmethod
    def _transcript_extent(transcript: Optional[list]) -> float:
        """Last timestamp covered by a transcript, or 0.0 when it is unusable."""
        if not transcript:
            return 0.0
        try:
            return float(transcript[-1].get('end', 0.0) or 0.0)
        except (AttributeError, TypeError, ValueError):
            return 0.0

    @staticmethod
    def _verify_download_size(response, local_path: Path, display_name: str = "") -> None:
        """Raise when a streamed download is shorter than its declared Content-Length.

        `requests.iter_content` stops silently when the connection closes early, so a
        truncated body used to land on disk as a "successful" download. A length that
        cannot be compared — absent, malformed, or describing a compressed body that
        requests decoded — is no length to check against, so verification is skipped.
        """
        expected_bytes = response_declares_size(response)
        if not expected_bytes or expected_bytes <= 0:
            return

        actual_bytes = local_path.stat().st_size if local_path.exists() else 0
        if actual_bytes != expected_bytes:
            raise ValueError(
                f"Truncated download for {display_name or local_path.name}: got {actual_bytes} bytes, "
                f"expected {expected_bytes}"
            )

    def validate_smil(self, smil_segments: list, ebook_text: str) -> tuple[bool, float]:
        """
        Robustly validate SMIL alignment using text similarity.
        
        1. Overlap Check: Basic sanity check.
        2. Content Match: Normalize both texts and calculate similarity ratio.
           This allows SMIL to be slightly off but still accepted if it largely matches.
        
        Returns:
            (is_valid, score) - score is overlap_ratio (if failed overlap) or match_percentage (if passed overlap)
        """
        if not smil_segments or len(smil_segments) < 2:
             return True, 1.0

        # 1. Overlap Check (Basic) - Allow up to 15% overlap noise
        overlap_count = 0
        for i in range(1, len(smil_segments)):
            if smil_segments[i]['start'] < smil_segments[i-1]['end']:
                overlap_count += 1
        
        overlap_ratio = overlap_count / len(smil_segments)
        if overlap_ratio > 0.15: # 15% threshold
            logger.warning(f"⚠️ SMIL contains explicit overlaps ({overlap_ratio:.1%}) — Might be invalid")
            # Don't fail just on overlap if text match is perfect (e.g. concurrent audio layers in SMIL)
            # But usually high overlap means bad SMIL.
        
        # 2. Content Validation (The "Swift Rejects" Fix)
        # We need to see if the SMIL text actually plausibly exists in the ebook text.
        # This prevents accepting "Page 1", "Page 2" type SMILs that don't match audio content.
        
        # Construct full SMIL text
        smil_text_raw = " ".join([s['text'] for s in smil_segments])
        smil_norm = self.polisher.normalize(smil_text_raw)
        
        ebook_norm = self.polisher.normalize(ebook_text)

        if not smil_norm:
            return False, 0.0

        # Using simple token overlap ratio for speed
        # Levenshtein on huge strings is slow.
        if is_cjk_dominant(smil_norm) or is_cjk_dominant(ebook_norm):
            smil_cjk_tokens = self.polisher.tokenize_cjk(smil_text_raw)
            ebook_cjk_tokens = self.polisher.tokenize_cjk(ebook_text)
            if not smil_cjk_tokens or not ebook_cjk_tokens:
                return False, 0.0
            # Reject trivially short CJK SMIL (< 4 tokens) against a normal-sized book
            # so 2-3 char common kana fragments cannot false-positive at 100%.
            if len(smil_cjk_tokens) < 4 and len(ebook_cjk_tokens) >= 20:
                return False, 0.0
            ngram_size = min(4, len(smil_cjk_tokens), len(ebook_cjk_tokens))
            ebook_ngrams = {
                "\x1f".join(ebook_cjk_tokens[i:i + ngram_size])
                for i in range(len(ebook_cjk_tokens) - ngram_size + 1)
            }
            total_ngrams = len(smil_cjk_tokens) - ngram_size + 1
            if total_ngrams <= 0:
                return False, 0.0
            # Frequency-weighted 4-token containment: 4-char n-grams on pure CJK,
            # 4-word n-grams on embedded Latin so unrelated English cannot collide.
            matched_ngrams = sum(
                1 for i in range(total_ngrams)
                if "\x1f".join(smil_cjk_tokens[i:i + ngram_size]) in ebook_ngrams
            )
            match_ratio = matched_ngrams / total_ngrams
        else:
            smil_tokens = set(smil_norm.split())
            ebook_tokens = set(ebook_norm.split())

            common = smil_tokens.intersection(ebook_tokens)
            if not smil_tokens:
                return False, 0.0

            match_ratio = len(common) / len(smil_tokens)
        
        # Acceptance Criteria: 
        # Must have significant text overlap (proving it aligns to THIS book)
        # Threshold is configurable via SMIL_VALIDATION_THRESHOLD (default 60%)
        smil_threshold = float(os.getenv("SMIL_VALIDATION_THRESHOLD", "60")) / 100.0
        logger.info(f"   📊 SMIL Validation: Overlap={overlap_ratio:.1%}, Token Match={match_ratio:.1%} (threshold={smil_threshold:.0%})")
        if match_ratio < smil_threshold:
             return False, match_ratio

        return True, match_ratio

    def transcribe_from_smil(self, abs_id: str, epub_path: Path, abs_chapters: list, full_book_text: str = None,
                             progress_callback=None, *, verified_single_track: bool = False) -> Optional[list]:
        """
        Attempts to extract a transcript directly from the EPUB's SMIL overlay data.
        Returns RAW SEGMENTS (list of dicts) if successful, None otherwise.
        """
        if progress_callback: progress_callback(0.0)

        if not self.smil_extractor.has_media_overlays(str(epub_path)):
            return None

        logger.info(f"⚡ Fast-Path: Extracting transcript from SMIL for {abs_id}...")

        try:
            kwargs = {"verified_single_track": True} if verified_single_track else {}
            transcript = self.smil_extractor.extract_transcript(str(epub_path), abs_chapters, **kwargs)
            if not transcript:
                return None

            # [FAILSAFE] Check Duration / Coverage
            # If the SMIL transcript is significantly shorter than the audiobook, reject it.
            if abs_chapters and len(abs_chapters) > 0:
                expected_duration = float(abs_chapters[-1].get('end', 0))
                if expected_duration > 0:
                    transcript_duration = transcript[-1]['end']
                    coverage = transcript_duration / expected_duration
                    
                    # Reject if coverage is less than 85%
                    if coverage < 0.85:
                        logger.warning(f"⚠️ SMIL REJECTED: Coverage too low ({coverage:.1%}). Expected {expected_duration:.0f}s, got {transcript_duration:.0f}s — Falling back to transcriber")
                        return None

            # Validate the transcript against the book text.
            # We require full_book_text for this validation.
            if full_book_text:
                is_valid, score = self.validate_smil(transcript, full_book_text)
                
                if not is_valid:
                    logger.warning(f"⚠️ SMIL validation failed: Match score {score:.1%} too low")
                    logger.info(f"🔄 Falling back to Whisper transcription for {abs_id}")
                    return None
                else:
                    logger.info(f"✅ SMIL Validated (Match: {score:.1%})")
            else:
                logger.warning("⚠️ Skipping detailed SMIL validation (no ebook text provided)")

            # Each clip's start and end are times the read-along measured, so the
            # sentence rebuild must not merge clips that split a sentence.
            for segment in transcript:
                segment['timed_bounds'] = True
            logger.info(f"✅ SMIL Extraction complete: {len(transcript)} segments")
            return transcript # Return raw data!
        except Exception as e:
            logger.error(f"❌ Failed to extract SMIL transcript: {e}", exc_info=True)
            return None

    def _get_cached_transcript(self, path):
        """Load transcript with LRU caching."""
        # A book that has never been transcribed (or whose transcription failed)
        # resolves to a None path. Return quietly instead of letting open(None)
        # raise a TypeError that gets logged as a spurious transcript-load error.
        if path is None:
            return None
        path_str = str(path)
        if path_str in self._transcript_cache:
            self._transcript_cache.move_to_end(path_str)
            return self._transcript_cache[path_str]

        try:
            with open(path, 'r', encoding='utf-8') as f:
                data = json.load(f)
            data_format = self._detect_transcript_format(data)
            if data_format == "storyteller_manifest":
                loaded = StorytellerTranscript(path, cache_capacity=self._cache_capacity)
            else:
                loaded = data
            self._transcript_cache[path_str] = loaded
            self._transcript_cache.move_to_end(path_str)
            if len(self._transcript_cache) > self._cache_capacity:
                self._transcript_cache.popitem(last=False)
            return loaded
        except Exception as e:
            logger.error(f"❌ Error loading transcript '{path}': {e}", exc_info=True)
            return None

    def _detect_transcript_format(self, data):
        """Detect storyteller-rich vs legacy segment transcript formats."""
        if isinstance(data, dict) and data.get("format") == "storyteller_manifest":
            return "storyteller_manifest"
        if isinstance(data, dict) and (
            isinstance(data.get("wordTimeline"), list) or isinstance(data.get("timeline"), list)
        ):
            return "storyteller_word_timeline"
        if isinstance(data, list) and data and isinstance(data[0], dict) and 'start' in data[0]:
            return "segment_list"
        return "unknown"

    @staticmethod
    def _get_storyteller_timeline(data):
        if not isinstance(data, dict):
            return []
        timeline = data.get("wordTimeline")
        if isinstance(timeline, list):
            return timeline
        timeline = data.get("timeline")
        if isinstance(timeline, list):
            return timeline
        return []

    @staticmethod
    def _storyteller_floor(values, target):
        if not values:
            return None
        idx = bisect_right(values, target) - 1
        if idx < 0:
            return 0
        if idx >= len(values):
            return len(values) - 1
        return idx

    @staticmethod
    def _storyteller_context(transcript_text, offset, target_len=800):
        if not transcript_text:
            return ""
        half = target_len // 2
        start = max(0, int(offset) - half)
        end = min(len(transcript_text), start + target_len)
        if end - start < target_len and start > 0:
            start = max(0, end - target_len)
        return re.sub(r'\s+', ' ', transcript_text[start:end]).strip()

    def _storyteller_text_at_time(self, data, timestamp):
        timeline = self._get_storyteller_timeline(data)
        if not timeline:
            return None
        start_times = [float(w.get("startTime", 0.0) or 0.0) for w in timeline]
        idx = self._storyteller_floor(start_times, float(timestamp))
        if idx is None:
            return None
        offset = int(timeline[idx].get("startOffsetUtf16", 0) or 0)
        return self._storyteller_context(data.get("transcript", ""), offset)

    def _storyteller_time_for_offset(self, data, offset):
        timeline = self._get_storyteller_timeline(data)
        if not timeline:
            return None
        start_offsets = [int(w.get("startOffsetUtf16", 0) or 0) for w in timeline]
        idx = self._storyteller_floor(start_offsets, int(offset))
        if idx is None:
            return None
        return float(timeline[idx].get("startTime", 0.0) or 0.0)

    def _clean_text(self, text):
        """Aggressive text cleaner to boost fuzzy match scores."""
        if not text:
            return ""
        return re.sub(r'\s+', ' ', text).strip()

    def get_audio_duration(self, file_path):
        """Get duration of audio file using ffprobe."""
        cmd = [
            'ffprobe', '-v', 'error', '-show_entries', 'format=duration',
            '-of', 'default=noprint_wrappers=1:nokey=1', str(file_path)
        ]
        try:
            result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            return float(result.stdout.strip())
        except (ValueError, subprocess.CalledProcessError) as e:
            logger.error(f"❌ Could not determine duration for '{file_path}': {e}", exc_info=True)
            return 0.0

    def normalize_audio_to_wav(self, input_path: Path) -> Optional[Path]:
        """
        Convert any audio file to a standardized WAV format that faster-whisper can reliably decode.

        This fixes codec compatibility issues with ctranslate2/faster-whisper by ensuring
        we always feed it a known-good format: 16kHz mono 16-bit PCM WAV.

        Args:
            input_path: Path to the input audio file (any format FFmpeg supports)

        Returns:
            Path to the normalized WAV file, or None on failure
        """
        output_path = input_path.with_suffix('.wav')

        # If input is already a WAV, still convert to ensure proper format
        if input_path.suffix.lower() == '.wav':
            output_path = input_path.with_name(f"{input_path.stem}_normalized.wav")

        logger.info(f"   🔄 Normalizing: {input_path.name} → WAV")

        cmd = [
            'ffmpeg', '-y',
            '-i', str(input_path),
            '-ar', '16000',      # 16kHz sample rate (optimal for Whisper)
            '-ac', '1',          # Mono
            '-c:a', 'pcm_s16le', # 16-bit PCM (most compatible)
            '-f', 'wav',         # Force WAV container
            # RIFF size fields are 32-bit, so a book past ~37h overflows them and
            # ffmpeg warns the output "will be broken". Current builds still read
            # it, but don't rely on that: RF64 is the standard answer and kicks in
            # only when the file actually grows past the limit.
            '-rf64', 'auto',
            '-loglevel', 'error',
        ]
        strict = strict_decode_args([input_path])
        cmd += [*strict, str(output_path)]

        try:
            subprocess.run(cmd, check=True, capture_output=True, text=True)

            # Remove original if different from output to save space
            if input_path != output_path and input_path.exists():
                input_path.unlink()

            logger.debug(f"   ✓ Normalized: {output_path.name}")
            return output_path

        except subprocess.CalledProcessError as e:
            hint = XHE_AAC_HINT if strict else ""
            logger.error(f"❌ FFmpeg conversion failed for '{input_path}': {e.stderr}{hint}", exc_info=True)
            return None

    def split_audio_file(self, file_path, target_max_duration_sec=2700):
        """Split long audio files into smaller chunks, outputting as WAV."""
        duration = self.get_audio_duration(file_path)
        if duration <= target_max_duration_sec:
            return [file_path]

        logger.info(f"⚠️ File '{file_path.name}' is {duration/60:.1f}m — Splitting")
        num_parts = math.ceil(duration / target_max_duration_sec)
        segment_duration = duration / num_parts
        new_files = []
        base_name = file_path.stem.replace('_normalized', '')  # Clean up name

        for i in range(num_parts):
            start_time = i * segment_duration
            # Output as WAV for consistency
            new_filename = f"{base_name}_split_{i+1:03d}.wav"
            new_path = file_path.parent / new_filename
            # -ss BEFORE -i seeks the input. After -i, ffmpeg decoded the whole
            # file up to start_time for every chunk: per-chunk time grew from
            # 0.7s to 16.7s on a 22h book (4.4 min for 30 chunks). Seeking a PCM
            # WAV is sample-exact, so the chunks are identical either way.
            cmd = [
                'ffmpeg', '-y',
                '-ss', str(start_time),
                '-i', str(file_path),
                '-t', str(segment_duration),
                '-ar', '16000',      # 16kHz
                '-ac', '1',          # Mono
                '-c:a', 'pcm_s16le', # PCM WAV
                '-f', 'wav',
                '-rf64', 'auto',     # see normalize_audio_to_wav
                '-loglevel', 'error',
                str(new_path)
            ]
            try:
                subprocess.run(cmd, check=True)
                new_files.append(new_path)
                logger.info(f"      Created chunk {i+1}/{num_parts}: {new_filename}")
            except subprocess.CalledProcessError as e:
                logger.error(f"❌ Failed to create chunk {i+1}: {e}", exc_info=True)

        # Remove original file after splitting
        if new_files:
            try:
                file_path.unlink()
            except OSError as e:
                logger.debug(f"Failed to remove original file after splitting: {e}")

        return new_files if new_files else [file_path]

    @staticmethod
    def _prune_audio_cache(book_cache_dir: Path, remove_directories: bool = False,
                           cache_root: Optional[Path] = None,
                           own_token: Optional[CancellationToken] = None) -> bool:
        """Remove heavy audio but retain `_progress.json` for later re-alignment.

        Source-track directories remain reusable after success; permanent failure
        can remove them too without discarding the transcript. The directory must
        be a direct, link-free child of ``cache_root`` (default: its parent) and
        outside every mounted source library, and no live worker other than
        ``own_token`` may own it, or nothing is touched. Returns True if it ran.
        """
        if not book_cache_dir.exists():
            return False
        return prune_cache_children(book_cache_dir, cache_root or book_cache_dir.parent,
                                    remove_directories=remove_directories, own_token=own_token)

    def _discard_progress(self, abs_id, progress_file: Path, token: Optional[CancellationToken]) -> bool:
        """Delete a book's progress marker unless another live worker owns the cache."""
        return remove_owned(progress_file, self.cache_root, book_id=abs_id, own_token=token)

    # Names a track without a mounted original in the saved progress.
    _TRACK_KEY = "track "

    def _discard_progress_from_other_audio(
        self, abs_id: str, book_cache_dir: Path, progress_file: Path,
        source_fingerprints: dict, token: Optional[CancellationToken] = None,
    ) -> None:
        """Drop saved progress and derived audio parts not made from these sources.

        Progress records the fingerprints of the mounted originals it was built from, and
        the sizes of other tracks. Progress with no record (written before this existed)
        keeps resuming. Recorded progress that differs from the freshly acquired
        sources is discarded together with the cached parts decoded from the old audio.
        With no progress file at all, parts of unknown origin are dropped for mounted
        sources.
        """
        if progress_file.exists():
            try:
                recorded = json.loads(progress_file.read_text()).get('source_fingerprints')
            except (OSError, ValueError):
                return
            if recorded is None or recorded == source_fingerprints:
                return
        elif all(key.startswith(self._TRACK_KEY) for key in source_fingerprints):
            return
        logger.info(
            f"♻️ Cached transcription for {abs_id} was not made from the current source audio; "
            f"discarding it and re-transcribing"
        )
        # Files only: source_tracks may hold tracks downloaded for this very run.
        self._prune_audio_cache(book_cache_dir, cache_root=self.cache_root, own_token=token)
        self._discard_progress(abs_id, progress_file, token)

    _CHUNK_NAME = re.compile(r"part_(\d+)(?:_normalized)?(?:_split_(\d+))?\.wav")

    @classmethod
    def _cached_chunks(cls, book_cache_dir: Path, part_count: int) -> Optional[List[Path]]:
        """The cached WAV chunks of all ``part_count`` parts in transcription order, or None.

        A part under the split length stays whole (``part_NNN.wav``, or
        ``part_NNN_normalized.wav`` from a WAV source); a longer one becomes
        ``part_NNN_split_XXX.wav``. Each step deletes its input only after its output is
        complete, so a leftover source file, two whole files, or a whole file beside its
        pieces means the cache was interrupted mid-step and can't be trusted.
        """
        parts: Dict[int, List[tuple]] = {}
        for path in book_cache_dir.glob("part_*"):
            match = cls._CHUNK_NAME.fullmatch(path.name)
            if not match:
                return None
            piece = int(match.group(2)) if match.group(2) else None
            parts.setdefault(int(match.group(1)), []).append((piece, path))
        for pieces in parts.values():
            if None in (piece for piece, _ in pieces) and len(pieces) > 1:
                return None
        if set(parts) != set(range(part_count)):
            return None
        return [path for idx in sorted(parts) for _, path in sorted(parts[idx], key=lambda p: p[0] or 0)]

    @time_execution
    def process_audio(
        self,
        abs_id,
        audio_urls,
        full_book_text=None,
        progress_callback=None,
        cancellation_token: Optional[CancellationToken] = None,
        expected_duration: Optional[float] = None,
        language: Optional[str] = None,
    ) -> Optional[list]:
        """
        Main transcription pipeline.
        ``language`` is the ebook's language code, passed to the provider as a hint.
        Returns: List of segment dicts [{'start': 0.0, 'end': 1.0, 'text': 'foo'}, ...]
        """
        # Note: We no longer check for 'output_file.exists()' here as the primary cache check.
        # The Orchestrator (SyncManager) should check the DB (AlignmentService) before calling this.
        # However, we CAN check our local cache to resume/skip work if we crashed mid-transcription.
        
        def raise_if_cancelled() -> None:
            if is_cancelled(abs_id, cancellation_token):
                logger.info(f"🛑 Transcription cancelled for {abs_id} (mapping deleted); stopping cleanly")
                raise TranscriptionCancelled(abs_id)

        raise_if_cancelled()
        if book_cache_in_use(abs_id, cancellation_token):
            raise RuntimeError(f"Audio cache for {abs_id} is in use by another live worker; refusing to share it")
        book_cache_dir = self.cache_root / str(abs_id)
        # Clean up if not resuming? For now, we assume if we are called, we need to run.
        book_cache_dir.mkdir(parents=True, exist_ok=True)

        progress_file = book_cache_dir / "_progress.json"
        source_fingerprints = {}
        for idx, source in enumerate(audio_urls):
            path = source.get("local_path")
            if path and source.get("source_fingerprint"):
                source_fingerprints[path] = list(source["source_fingerprint"])
                continue
            # A download is dated anew each time, so only the size tells one release from another.
            size = os.path.getsize(path) if path and os.path.isfile(path) else source.get("size")
            if size:
                source_fingerprints[f"{self._TRACK_KEY}{idx}"] = [size]
        self._discard_progress_from_other_audio(
            abs_id, book_cache_dir, progress_file, source_fingerprints, cancellation_token)

        # If we have a fully completed progress file, we can just return the result!
        if progress_file.exists():
             try:
                with open(progress_file, 'r') as f:
                    progress = json.load(f)
                # If it looks like a complete run?
                if progress.get('chunks_completed', 0) > 0 and progress.get('done', False):
                    cached_transcript = progress.get('transcript', [])
                    if cached_transcript:
                        # A cache written before the coverage guard existed can hold a
                        # silently truncated transcript, and _prune_audio_cache keeps
                        # this file forever. Re-check it here or the book never heals.
                        try:
                            self._check_audio_coverage(
                                (progress.get('cumulative_duration') if progress.get('vad_filter') is True
                                 else self._transcript_extent(cached_transcript)), expected_duration
                            )
                        except ValueError as coverage_err:
                            self._discard_progress(abs_id, progress_file, cancellation_token)
                            logger.warning(
                                f"⚠️ {coverage_err} — discarding cached transcript for {abs_id} "
                                f"and re-transcribing",
                            )
                        else:
                            logger.info(f"⚡ Resuming from completed local cache for {abs_id}")
                            return cached_transcript
                    else:
                        self._discard_progress(abs_id, progress_file, cancellation_token)
                        logger.info(f"Invalidated empty completed transcript cache for {abs_id}")
             except (json.JSONDecodeError, OSError) as e:
                 logger.debug(f"Failed to read progress cache file: {e}")

        MAX_DURATION_SECONDS = self.split_duration

        provider = get_transcription_provider()
        raw_audio = getattr(provider, 'supports_raw_audio', False)

        downloaded_files = []
        decoded_durations = []
        full_transcript = []
        chunks_completed = 0
        cumulative_duration = 0.0
        resuming = False
        vad_used = False

        try:
            # Check for partial resumption
            if progress_file.exists():
                try:
                    with open(progress_file, 'r') as f:
                        progress = json.load(f)
                    chunks_completed = progress.get('chunks_completed', 0)
                    cumulative_duration = progress.get('cumulative_duration', 0.0)
                    full_transcript = progress.get('transcript', [])
                    vad_used = progress.get('vad_filter') is True

                    cached_files = self._cached_chunks(book_cache_dir, len(audio_urls))

                    if cached_files and chunks_completed > 0:
                        downloaded_files = cached_files
                        resuming = True
                        logger.info(f"♻️ Resuming transcription: {chunks_completed} chunks previously done")
                except Exception as e:
                    logger.warning(f"⚠️ Could not resume (will start fresh): {e}", exc_info=True)
                    if book_cache_dir.exists() and not remove_owned(
                            book_cache_dir, self.cache_root, direct_child=True,
                            book_id=abs_id, own_token=cancellation_token):
                        raise RuntimeError(
                            f"Audio cache for {abs_id} could not be reset safely (in use or protected); failing this run")
                    book_cache_dir.mkdir(parents=True, exist_ok=True)
                    resuming = False

            # Phase 1: Download and Normalize (if not resuming)
            if not resuming:
                # Skip the download only when every part is cached.
                existing_files = self._cached_chunks(book_cache_dir, len(audio_urls))
                if existing_files and not self._audio_covers_runtime(
                        sum(self.get_audio_duration(f) for f in existing_files), expected_duration):
                    # Trusting short chunks would fail the coverage check on every retry.
                    logger.warning(
                        f"⚠️ Cached audio for '{abs_id}' is shorter than the runtime the library "
                        f"reports; discarding it and downloading again"
                    )
                    if not self._prune_audio_cache(book_cache_dir, remove_directories=True,
                                                   cache_root=self.cache_root, own_token=cancellation_token):
                        raise RuntimeError(
                            f"Audio cache for {abs_id} could not be reset safely (in use or protected); failing this run")
                    existing_files = None

                if existing_files:
                    logger.info(f"♻️ Found valid cache ({len(existing_files)} files covering all {len(audio_urls)} parts). Skipping download.")
                    downloaded_files = existing_files
                else:
                    stale_files = list(book_cache_dir.glob("part_*"))
                    if stale_files:
                        logger.warning(f"⚠️ Found {len(stale_files)} cached files but some parts are missing. Wiping cache to start fresh")
                        # Keep `_progress.json`: its chunks were transcribed from complete
                        # audio, and the re-download reproduces the same chunks.
                        self._prune_audio_cache(book_cache_dir, remove_directories=True, cache_root=self.cache_root,
                                                own_token=cancellation_token)

                    # Original logic: Wipe and Start Fresh
                    book_cache_dir.mkdir(parents=True, exist_ok=True)
                    if source_fingerprints and not progress_file.exists():
                        # Parts prepared by a run that stops before its first chunk must say whose they are.
                        progress_file.write_text(json.dumps({'source_fingerprints': source_fingerprints}))
                    downloaded_files = []

                    logger.info(f"📥 Phase 1: {'Queuing' if raw_audio else 'Downloading'} {len(audio_urls)} audio file(s)...")
                    for idx, audio_data in enumerate(audio_urls):
                        raise_if_cancelled()
                        stream_url = audio_data.get('stream_url')
                        local_source_path = audio_data.get('local_path')
                        extension = audio_data.get('ext', '.mp3')
                        if not extension.startswith('.'): extension = f".{extension}"

                        if raw_audio:
                            # Raw-audio provider: pass the original source through — no
                            # WAV normalization or local splitting; the server decodes
                            # and chunks the audio itself.
                            source = local_source_path or stream_url
                            if not source:
                                raise ValueError(f"No source URL or local path for part {idx + 1}")
                            downloaded_files.append(source)
                            logger.info(f"   Part {idx + 1}/{len(audio_urls)}: {'local' if local_source_path else 'stream'} → sent as-is to provider")
                        else:
                            local_path = book_cache_dir / f"part_{idx:03d}{extension}"
                            if local_source_path:
                                logger.info(f"   Copying Part {idx + 1}/{len(audio_urls)} from local cache...")
                                # Publish only a complete copy: a source still being
                                # written must not become a cached transcription input.
                                copy_file_to_path(local_source_path, local_path)
                            else:
                                logger.info(f"   Downloading Part {idx + 1}/{len(audio_urls)}...")
                                # identity encoding keeps Content-Length comparable.
                                headers = {"Accept-Encoding": "identity"}
                                with requests.get(stream_url, headers=headers, stream=True, timeout=300) as r:
                                    r.raise_for_status()
                                    stream_response_to_path(
                                        r,
                                        local_path,
                                        on_chunk=raise_if_cancelled,
                                        validator=lambda staged: self._verify_download_size(
                                            r, staged, local_path.name
                                        ),
                                    )

                            if not local_path.exists() or local_path.stat().st_size == 0:
                                raise AudioRejected(f"File {local_path} is empty or missing.")

                            # Measure what actually arrived. When a book comes out
                            # short, this is what says whether the source was already
                            # short or whether a later stage lost the audio.
                            source_seconds = self.get_audio_duration(local_path)
                            logger.info(
                                f"   Part {idx + 1}/{len(audio_urls)}: "
                                f"{local_path.stat().st_size:,} bytes, {source_seconds / 60:.1f} min"
                            )

                            # Single-file books can be judged immediately, which skips
                            # a normalization pass that runs for minutes on a long
                            # book. Multi-file books are only meaningful in total, so
                            # they are checked once the loop finishes.
                            if len(audio_urls) == 1:
                                self._check_audio_coverage(
                                    source_seconds, expected_duration,
                                    stage="source audio as downloaded",
                                )

                            # Normalize to WAV
                            raise_if_cancelled()
                            normalized_path = self.normalize_audio_to_wav(local_path)
                            if not normalized_path:
                                raise AudioRejected(f"Normalization failed for part {idx+1}")

                            # Container metadata (ffprobe on MP3) is a declaration, not a
                            # measurement, and can be wildly wrong. A shortfall is fatal
                            # only when the decoded audio also falls short of the runtime
                            # the library reports, or when there is no runtime to compare
                            # against. The decoded WAV duration is the only real measurement.
                            normalized_seconds = self.get_audio_duration(normalized_path)
                            if source_seconds > 0 and normalized_seconds < source_seconds * 0.99:
                                msg = (
                                    f"Normalization lost audio for part {idx + 1}: source "
                                    f"{source_seconds:.0f}s -> WAV {normalized_seconds:.0f}s"
                                )
                                # Raise when there is no expected_duration to judge against,
                                # OR when this is a single-part book (the WAV is the whole
                                # book) and the decoded audio fails the coverage check
                                # against the library runtime.
                                if not expected_duration or (
                                    len(audio_urls) == 1
                                    and not self._audio_covers_runtime(normalized_seconds, expected_duration)
                                ):
                                    raise AudioRejected(msg)
                                logger.warning(
                                    f"⚠️ Part {idx + 1}/{len(audio_urls)}: container claims {source_seconds:.0f}s "
                                    f"but decoded audio is {normalized_seconds:.0f}s — MP3 header is a declaration "
                                    f"not a measurement; book will be judged on decoded audio against library runtime"
                                )

                            # Track the decoded duration for the aggregate source-stage check
                            decoded_durations.append(normalized_seconds)

                            # Split if needed
                            downloaded_files.extend(self.split_audio_file(normalized_path, MAX_DURATION_SECONDS))

                    # Every part above either adds a file or raises, so only an empty track list lands here.
                    if not downloaded_files:
                        raise ValueError(
                            "No audio files were successfully downloaded and normalized: "
                            "the audio source listed no tracks for this book"
                        )

                    # Attribute a shortfall to the source before any later stage can be
                    # blamed for it: this fires when the audio the library served is
                    # already shorter than the runtime it reports. The sum is decoded
                    # audio: an MP3 container duration is a declaration, not a
                    # measurement, so a part whose header lied is judged on what
                    # actually came out of the decoder.
                    if decoded_durations:
                        self._check_audio_coverage(
                            sum(decoded_durations), expected_duration,
                            stage="source audio as downloaded",
                        )

                if not downloaded_files:
                    raise ValueError("No audio files were successfully downloaded and normalized")

            # Phase 2: Transcribe
            logger.info(f"✅ All parts cached. Starting transcription ({len(downloaded_files)} chunks)...")
            logger.info(f"🧠 Phase 2: Transcribing using {provider.get_name()}...")

            total_chunks = len(downloaded_files)
            # Calculate total audio duration for progress reporting
            total_audio_duration = sum(self.get_audio_duration(f) for f in downloaded_files)

            # Coverage is checked BEFORE transcribing: a truncated download otherwise
            # costs hours of Whisper before producing a map that is wrong anyway.
            try:
                self._check_audio_coverage(
                    total_audio_duration, expected_duration, stage="normalized/split audio",
                )
            except ValueError as coverage_err:
                # Wipe the chunks too — otherwise the retry "finds a valid cache" and
                # re-checks the same short audio forever instead of re-downloading.
                # `_progress.json` stays: chunks are transcribed only after this check
                # passes, so a resume misreading the cache costs a download, not hours.
                cleared = not raw_audio and self._prune_audio_cache(
                    book_cache_dir, remove_directories=True, cache_root=self.cache_root,
                    own_token=cancellation_token)
                outcome = ("Cleared the audio cache; the job will retry with a fresh download." if cleared
                           else "The audio cache could not be cleared (in use, protected or raw audio).")
                logger.error(
                    f"❌ '{abs_id}' {coverage_err} — the audio BookBridge fetched is shorter "
                    f"than the runtime the library reports. {outcome}",
                    exc_info=True,
                )
                raise

            for idx, local_path in enumerate(downloaded_files):
                # Skip already-completed chunks when resuming
                if idx < chunks_completed:
                    continue

                # Cooperative cancellation: if the mapping was deleted while we
                # were transcribing, stop before doing more work or writing into
                # a cache directory the delete path may have already removed.
                raise_if_cancelled()

                duration = self.get_audio_duration(local_path)
                pct = (cumulative_duration / total_audio_duration * 100) if total_audio_duration > 0 else 0
                logger.info(f"   [{pct:.0f}%] Transcribing chunk {idx + 1}/{total_chunks} ({duration/60:.1f} min)...")

                try:
                    # Use the transcription provider
                    segments = provider.transcribe(local_path, language=language)
                    vad_used = vad_used or getattr(provider, 'last_vad_filter', False) is True
                    raise_if_cancelled()
                    
                    for segment in segments:
                        timed_segment = {
                            "start": segment["start"] + cumulative_duration,
                            "end": segment["end"] + cumulative_duration,
                            "text": segment["text"]
                        }
                        if segment.get("words"):
                            timed_segment["words"] = [
                                {**word,
                                 "start": word["start"] + cumulative_duration,
                                 "end": word["end"] + cumulative_duration}
                                for word in segment["words"]
                            ]
                        full_transcript.append(timed_segment)

                except TranscriptionCancelled:
                    raise
                except Exception as e:
                    # Raw-audio providers get stream URLs (plain strings) here, not Paths.
                    source_label = getattr(local_path, 'name', local_path)
                    logger.error(f"   ❌ Transcription failed for {source_label}: {e}", exc_info=True)
                    raise

                cumulative_duration += duration
                chunks_completed = idx + 1
                raise_if_cancelled()

                # Save progress after each chunk for resumption. Guard against the
                # cache directory having been removed by a concurrent mapping
                # delete — treat a vanished directory as a cancellation signal
                # rather than crashing with FileNotFoundError.
                try:
                    with open(progress_file, 'w') as f:
                        json.dump({
                            'chunks_completed': chunks_completed,
                            'cumulative_duration': cumulative_duration,
                            'transcript': full_transcript,
                            'vad_filter': vad_used,
                            'done': (chunks_completed == total_chunks),
                            **({'source_fingerprints': source_fingerprints} if source_fingerprints else {}),
                        }, f)
                except (FileNotFoundError, NotADirectoryError):
                    logger.info(f"🛑 Progress cache for {abs_id} vanished (mapping deleted); stopping cleanly")
                    raise TranscriptionCancelled(abs_id)

                if progress_callback:
                    # Report progress for this phase (handled by SyncManager logic)
                    progress_callback(chunks_completed / total_chunks)

                gc.collect()

            if not full_transcript:
                self._discard_progress(abs_id, progress_file, cancellation_token)
                raise ValueError("Transcription completed without any segments")

            # Belt-and-braces: chunks can individually fail to decode, so the
            # transcript can still fall short of audio that measured fine above.
            try:
                # VAD can omit trailing music; decoded/processed duration still proves audio coverage.
                self._check_audio_coverage(
                    cumulative_duration if vad_used else self._transcript_extent(full_transcript), expected_duration
                )
            except ValueError as coverage_err:
                self._discard_progress(abs_id, progress_file, cancellation_token)
                logger.error(f"❌ '{abs_id}' {coverage_err}", exc_info=True)
                # The audio itself measured long enough above, so it is not what was rejected.
                raise ValueError(str(coverage_err)) from coverage_err

            # Clean up cache only on success. Keep `_progress.json` (it holds the finished
            # transcript) so a later re-align can reuse it via the resume check above and
            # skip re-downloading/re-running Whisper — only the heavy audio is removed.
            self._prune_audio_cache(book_cache_dir, cache_root=self.cache_root, own_token=cancellation_token)

            return full_transcript

        except TranscriptionCancelled:
            # Mapping deleted mid-run — not a failure. Propagate so the caller
            # can skip the terminal DB write without logging a scary error.
            raise
        except Exception as e:
            logger.error(f"❌ Transcription failed: {e}", exc_info=True)
            # Don't delete cache dir - allows resume on retry
            raise e
        finally:
            release = getattr(provider, "release", None)
            if callable(release):
                try:
                    release()
                except Exception as rel_err:
                    logger.warning(f"⚠️ Failed to release transcription provider: {rel_err}", exc_info=True)

    def _is_low_quality_text(self, text: str, min_word_count: int = 3) -> bool:
        """
        Check if transcript segment text is low-quality for sync purposes.
        
        Low quality includes:
        - Very short segments (< min_word_count words)
        - Audio markers like [Music], [Applause], etc.
        - Empty or whitespace-only text
        - Single-word utterances (often "um", "uh", chapter numbers)
        
        Returns:
            True if the text is considered low quality
        """
        if not text:
            return True
        
        cleaned = text.strip()
        if not cleaned:
            return True
        
        # Check for common audio markers (case-insensitive)
        markers = ['[music]', '[applause]', '[laughter]', '[silence]', '[sound]', 
                   '[inaudible]', '[noise]', '[background]', '♪', '🎵']
        lower_text = cleaned.lower()
        for marker in markers:
            if marker in lower_text:
                return True
        
        # Check word count (for text containing unspaced CJK, count CJK/word tokens
        # consistently without a 30% dominance cliff; require >= min_word_count + 1
        # on CJK-dominant text so 3-char chapter labels like "第一章" stay filtered).
        if has_cjk_chars(cleaned):
            min_cjk_tokens = min_word_count + 1 if is_cjk_dominant(cleaned) else min_word_count
            if len(self.polisher.tokenize_cjk(cleaned)) < min_cjk_tokens:
                return True
        else:
            words = cleaned.split()
            if len(words) < min_word_count:
                return True
        
        return False

    def get_text_at_time(self, transcript_path, timestamp):
        """
        Get text context around a specific timestamp.
        Returns ~800 characters of context for better matching.
        
        Uses look-ahead/look-behind when the exact timestamp falls on
        low-quality content (pauses, music, short utterances).
        """
        try:
            data = self._get_cached_transcript(transcript_path)
            if not data:
                return None

            if isinstance(data, StorytellerTranscript):
                return data.get_text_at_time(timestamp)
            if isinstance(data, dict) and self._get_storyteller_timeline(data):
                return self._storyteller_text_at_time(data, timestamp)

            # Find segment containing timestamp
            target_idx = -1
            for i, seg in enumerate(data):
                if seg['start'] <= timestamp <= seg['end']:
                    target_idx = i
                    break

            # Fallback: find closest segment
            if target_idx == -1:
                closest_dist = float('inf')
                for i, seg in enumerate(data):
                    dist = min(abs(timestamp - seg['start']), abs(timestamp - seg['end']))
                    if dist < closest_dist:
                        closest_dist = dist
                        target_idx = i

            if target_idx == -1:
                return None

            # Look-ahead/look-behind: If current segment has low-quality text,
            # search nearby segments for better content
            original_idx = target_idx
            if self._is_low_quality_text(data[target_idx]['text']):
                # Prefer forward (look-ahead) slightly, but also check behind
                # Offsets in segments: try +1, +2, -1, +3, -2, +4, -3, etc.
                offsets = [1, 2, -1, 3, -2, 4, -3, 5]
                for offset in offsets:
                    alt_idx = target_idx + offset
                    if 0 <= alt_idx < len(data):
                        if not self._is_low_quality_text(data[alt_idx]['text']):
                            logger.debug(f"🔍 Look-ahead: Skipped low-quality segment at {data[original_idx]['start']:.1f}s, using segment at {data[alt_idx]['start']:.1f}s instead")
                            target_idx = alt_idx
                            break

            # Gather surrounding context (~800 chars)
            segments_indices = [target_idx]
            current_len = len(data[target_idx]['text'])
            left, right = target_idx - 1, target_idx + 1
            TARGET_LEN = 800

            while current_len < TARGET_LEN:
                added = False
                if left >= 0:
                    segments_indices.insert(0, left)
                    current_len += len(data[left]['text'])
                    left -= 1
                    added = True
                if current_len >= TARGET_LEN:
                    break
                if right < len(data):
                    segments_indices.append(right)
                    current_len += len(data[right]['text'])
                    right += 1
                    added = True
                if not added:
                    break

            raw_text = " ".join([data[i]['text'] for i in segments_indices])
            return self._clean_text(raw_text)

        except Exception as e:
            logger.error(f"❌ Error reading transcript '{transcript_path}': {e}", exc_info=True)
        return None

    def get_previous_segment_text(self, transcript_path, timestamp):
        """
        Get the text of the segment immediately preceding the one at timestamp.
        """
        try:
            data = self._get_cached_transcript(transcript_path)
            if not data:
                return None

            if isinstance(data, StorytellerTranscript):
                previous_ts = max(0.0, float(timestamp) - 0.5)
                return data.get_text_at_time(previous_ts)
            if isinstance(data, dict) and self._get_storyteller_timeline(data):
                previous_ts = max(0.0, float(timestamp) - 0.5)
                return self._storyteller_text_at_time(data, previous_ts)

            # Find segment containing timestamp
            target_idx = -1
            for i, seg in enumerate(data):
                if seg['start'] <= timestamp <= seg['end']:
                    target_idx = i
                    break
            
            # If explicit match not found, find closest
            if target_idx == -1:
                closest_dist = float('inf')
                for i, seg in enumerate(data):
                    dist = min(abs(timestamp - seg['start']), abs(timestamp - seg['end']))
                    if dist < closest_dist:
                        closest_dist = dist
                        target_idx = i

            if target_idx > 0:
                prev_text = data[target_idx - 1]['text']
                return self._clean_text(prev_text)
            
            return None

        except Exception as e:
            logger.error(f"❌ Error getting previous segment '{transcript_path}': {e}", exc_info=True)
            return None

    def _ollama_align_fallback(self, clean_search, windows, hint_percentage, data, title_prefix="") -> Optional[float]:
        """Optional semantic rescue when lexical fuzzy matching fails.

        Embeds the search text and candidate windows via Ollama and returns the
        timestamp of the most semantically similar window above a configured
        cosine threshold. Returns None if disabled, unavailable, or below threshold.
        """
        client = self.ollama_client
        if not client or not client.is_configured():
            return None
        from src.api.llm_settings import llm_setting_truthy, llm_setting_value
        if not llm_setting_truthy("OLLAMA_ALIGN_FALLBACK", "false"):
            return None
        if not clean_search or not windows:
            return None

        try:
            threshold = float(llm_setting_value("OLLAMA_ALIGN_SIM_THRESHOLD", "0.72"))
        except (TypeError, ValueError):
            threshold = 0.72

        # Bound the candidate set: prefer the hint neighborhood, else cap to a window budget.
        candidates = windows
        if hint_percentage is not None and data:
            try:
                total_duration = data[-1]['end']
                hint_start = max(0, hint_percentage - 0.15) * total_duration
                hint_end = min(1.0, hint_percentage + 0.15) * total_duration
                nearby = [w for w in windows if hint_start <= w['start'] <= hint_end]
                if nearby:
                    candidates = nearby
            except Exception:
                candidates = windows
        max_windows = 40
        if len(candidates) > max_windows:
            candidates = candidates[:max_windows]

        from src.services.llm_matching import best_semantic_window

        texts = [w['text'] for w in candidates]
        best = best_semantic_window(client, clean_search, texts, threshold)
        if best is not None:
            best_window = candidates[best[0]]
            logger.info(
                f"🧠 {title_prefix}Semantic alignment rescue at {best_window['start']:.1f}s "
                f"(cosine {best[1]:.2f}) - '{sanitize_log_data(clean_search)}'"
            )
            return best_window['start']
        return None

    @time_execution
    def find_time_for_text(self, transcript_path, search_text, hint_percentage=None, char_offset=None, book_title=None) -> Optional[float]:
        """
        Find timestamp for given text using windowed fuzzy matching or pre-computed alignment map.
        """
        from rapidfuzz import fuzz
        title_prefix = f"[{sanitize_log_data(book_title)}] " if book_title else ""

        try:
            # NOTE: Alignment map lookups are now handled by AlignmentService (database-backed).
            # The synchronization layer (ABSSyncClient) should use alignment_service.find_time_for_position()
            # for precise char_offset to timestamp conversion.
            # This method now only handles fallback fuzzy text matching for legacy paths.
            
            # Fuzzy text matching (fallback when alignment map not available)
            data = self._get_cached_transcript(transcript_path)
            if not data:
                return None

            if isinstance(data, StorytellerTranscript):
                chapter_index = None
                local_offset = None

                if isinstance(char_offset, dict):
                    chapter_index = char_offset.get("chapter")
                    local_offset = char_offset.get("offset")
                elif isinstance(char_offset, (list, tuple)) and len(char_offset) == 2:
                    chapter_index, local_offset = char_offset[0], char_offset[1]

                if chapter_index is None or local_offset is None:
                    synthetic_data = []
                    for idx, meta in enumerate(data.chapters):
                        try:
                            chapter = data._load_chapter(idx)
                            chapter_start = float(meta.get("start", 0.0) or 0.0)
                            transcript_text = chapter.get("transcript", "")
                            timeline = chapter.get("word_timeline", [])
                            if not timeline:
                                continue

                            seg_start = chapter_start + float(timeline[0].get("startTime", 0.0) or 0.0)
                            seg_text_words = []

                            for i, word in enumerate(timeline):
                                ts = chapter_start + float(word.get("startTime", 0.0) or 0.0)
                                word_text = word.get("word")
                                if not word_text:
                                    py_start = chapter["start_offsets_py"][i] if i < len(chapter["start_offsets_py"]) else 0
                                    py_end = chapter["start_offsets_py"][i + 1] if i + 1 < len(chapter["start_offsets_py"]) else len(transcript_text)
                                    word_text = transcript_text[py_start:py_end]

                                cleaned_word = self._clean_text(word_text)
                                if cleaned_word:
                                    seg_text_words.append(cleaned_word)

                                if ts - seg_start > 5.0 or i == len(timeline) - 1:
                                    segment_text = " ".join(seg_text_words).strip()
                                    if segment_text:
                                        synthetic_data.append({
                                            "start": seg_start,
                                            "end": ts + 0.5,
                                            "text": segment_text
                                        })
                                    seg_start = ts
                                    seg_text_words = []
                        except Exception:
                            continue

                    data = synthetic_data
                    if not synthetic_data:
                        return None
                else:
                    local_ts = data.char_offset_to_timestamp(int(local_offset), int(chapter_index))
                    if local_ts is None:
                        return None

                    chapter_meta = data.chapters[int(chapter_index)] if int(chapter_index) < len(data.chapters) else {}
                    chapter_start = float(chapter_meta.get("start", 0.0) or 0.0)
                    return chapter_start + float(local_ts)

            if isinstance(data, dict) and self._get_storyteller_timeline(data):
                if char_offset is not None:
                    return self._storyteller_time_for_offset(data, int(char_offset))

                transcript_text = self._clean_text(data.get("transcript", ""))
                clean_search = self._clean_text(search_text)
                if not clean_search or not transcript_text:
                    return None
                search_idx = transcript_text.lower().find(clean_search.lower())
                if search_idx < 0:
                    return None
                return self._storyteller_time_for_offset(data, search_idx)

            clean_search = self._clean_text(search_text)

            # Build windows for searching
            windows = []
            window_size = 12

            for i in range(0, len(data), window_size // 2):
                window_segments = data[i:min(i + window_size, len(data))]
                window_text = " ".join([seg['text'] for seg in window_segments])
                windows.append({
                    'start': data[i]['start'],
                    'end': window_segments[-1]['end'],
                    'text': self._clean_text(window_text),
                    'index': i
                })

            if not windows:
                return None

            best_match = None
            best_score = 0
            cjk_search = is_cjk_dominant(clean_search) or is_cjk_dominant(
                " ".join(w['text'] for w in windows[:20])
            )
            search_key = compact_nfkc(self.polisher.normalize(clean_search)) if cjk_search else clean_search

            def _score_window(window: dict) -> float:
                if cjk_search:
                    w_key = window.get('_cjk_key')
                    if w_key is None:
                        w_key = compact_nfkc(self.polisher.normalize(window['text']))
                        window['_cjk_key'] = w_key
                    if not search_key or not w_key:
                        return 0.0
                    # partial_ratio is symmetric; guard genuinely short/sparse
                    # trailing windows (< 24 compact chars) with full ratio so a
                    # short suffix cannot hijack the match at 100%, while still
                    # letting full 12-segment windows match 800-char CJK queries.
                    if len(w_key) < min(len(search_key), 24):
                        return fuzz.ratio(search_key, w_key)
                    return fuzz.partial_ratio(search_key, w_key)
                return fuzz.token_set_ratio(search_key, window['text'])

            # First: search near hint if provided
            if hint_percentage is not None:
                total_duration = data[-1]['end']
                hint_start = max(0, hint_percentage - 0.15) * total_duration
                hint_end = min(1.0, hint_percentage + 0.15) * total_duration
                nearby_windows = [w for w in windows if w['start'] >= hint_start and w['start'] <= hint_end]

                for window in nearby_windows:
                    score = _score_window(window)
                    if score > best_score:
                        best_score = score
                        best_match = window

                if best_score >= self.match_threshold:
                    logger.info(f"✅ {title_prefix}Match found at {best_match['start']:.1f}s | Confidence: {best_score}% - '{sanitize_log_data(clean_search)}'")
                    return best_match['start']

            # Second: search all windows
            for window in windows:
                score = _score_window(window)
                if score > best_score:
                    best_score = score
                    best_match = window

            if best_match and best_score >= self.match_threshold:
                logger.info(f"✅ {title_prefix}Match found at {best_match['start']:.1f}s | Confidence: {best_score}% - '{sanitize_log_data(clean_search)}'")
                return best_match['start']
            else:
                rescue = self._ollama_align_fallback(clean_search, windows, hint_percentage, data, title_prefix)
                if rescue is not None:
                    return rescue
                logger.warning(f"⚠️ {title_prefix}No good match found (best: {best_score}% < {self.match_threshold}%)")
                return None

        except Exception as e:
            logger.error(f"❌ {title_prefix}Error searching transcript '{transcript_path}': {e}", exc_info=True)
        return None
