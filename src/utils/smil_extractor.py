import json
import logging
import math
import re
import unicodedata
import zipfile
import urllib.parse
from pathlib import Path
from typing import Optional, List, Dict, Tuple
from bs4 import BeautifulSoup
from bs4.element import NavigableString, Tag
from defusedxml import ElementTree as ET
from defusedxml.common import DefusedXmlException

logger = logging.getLogger(__name__)

# Archive entry where an audio-stripped copy keeps each audio file's length in
# seconds, keyed by its path in the archive.
AUDIO_DURATIONS_ENTRY = "META-INF/bookbridge-audio-durations.json"

# A read-along's last clip in each audio file ends at, or shortly before, the end of
# that file: within 0.1 s in most StoryAlign builds, and 32 s at most in the ones
# measured. An audio file is placed with a length only when its clips end no more
# than UNTIMED_TAIL_SECONDS before that length (the last file excepted) and no more
# than OVERRUN_SECONDS past it.
UNTIMED_TAIL_SECONDS = 60.0
OVERRUN_SECONDS = 2.0
# Each audio file a read-along builder re-encodes comes out a little longer than the
# part of the audiobook it holds: 0 to 0.22 s per file in the books measured, 10 s
# over A Naked Singularity's 45 files. Recorded lengths may add up to that much past
# the audiobook's end, but never fall short of it.
PADDING_PER_FILE_SECONDS = 0.25

class SmilExtractor:
    """
    Extracts transcript data from EPUB3 media overlays.
    Matches Storyteller/Whisper JSON format.
    
    VERSION 4 - Simplified approach:
    - Detect if SMIL uses absolute or relative timestamps
    - If absolute: use timestamps directly (most common for professionally produced audiobooks)
    - If relative: stack chapters sequentially
    - Don't skip any SMIL files (front/back matter filtering was causing data loss)
    """
    
    def __init__(self):
        self._xhtml_cache = {}
        self._overlay_ids = {}

    _TAG_TOKEN_RE = re.compile(r'<(?![!?])/?(?:[^<>"\']|"[^"]*"|\'[^\']*\')*>')
    _NAME_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.-:")

    def _strip_namespaces(self, xml_string: str) -> str:
        name_chars = self._NAME_CHARS

        def _clean_tag(match: re.Match) -> str:
            tag = match.group(0)
            n = len(tag)
            is_close = tag.startswith('</')
            i = 2 if is_close else 1

            # Read tag name and strip any namespace prefix
            name_start = i
            while i < n and tag[i] in name_chars:
                i += 1
            raw_name = tag[name_start:i]
            colon = raw_name.find(':')
            clean_name = raw_name[colon + 1:] if colon != -1 else raw_name

            if is_close:
                return '</' + clean_name + tag[i:]

            out = ['<', clean_name]
            # Strictly O(N) linear scan of attributes inside the opening tag
            while i < n:
                ws_start = i
                while i < n and tag[i].isspace():
                    i += 1
                ws = tag[ws_start:i]

                if i >= n:
                    out.append(ws)
                    break

                if not ws or tag[i] not in name_chars:
                    out.append(ws)
                    out.append(tag[i])
                    i += 1
                    continue

                attr_start = i
                while i < n and tag[i] in name_chars:
                    i += 1
                attr_name = tag[attr_start:i]

                eq_pos = i
                while eq_pos < n and tag[eq_pos].isspace():
                    eq_pos += 1
                if eq_pos < n and tag[eq_pos] == '=':
                    val_pos = eq_pos + 1
                    while val_pos < n and tag[val_pos].isspace():
                        val_pos += 1
                    if val_pos < n and tag[val_pos] in ('"', "'"):
                        quote = tag[val_pos]
                        close_q = tag.find(quote, val_pos + 1)
                        if close_q != -1:
                            val_end = close_q + 1
                            if attr_name == 'xmlns' or attr_name.startswith('xmlns:'):
                                i = val_end
                                continue
                            attr_colon = attr_name.find(':')
                            if attr_colon != -1:
                                out.append(ws)
                                out.append(attr_name[attr_colon + 1:])
                                out.append(tag[i:val_end])
                            else:
                                out.append(ws)
                                out.append(tag[attr_start:val_end])
                            i = val_end
                            continue

                out.append(ws)
                out.append(attr_name)

            return ''.join(out)

        return self._TAG_TOKEN_RE.sub(_clean_tag, xml_string)

    def has_media_overlays(self, epub_path: str) -> bool:
        """Check if an EPUB has media overlay (SMIL) files."""
        try:
            with zipfile.ZipFile(epub_path, 'r') as zf:
                opf_path = self._find_opf_path(zf)
                if not opf_path: return False
                
                opf_content = zf.read(opf_path).decode('utf-8')
                root = ET.fromstring(opf_content)
                manifest = root.find('.//{http://www.idpf.org/2007/opf}manifest')
                if manifest is None: return False
                
                for item in manifest.findall('{http://www.idpf.org/2007/opf}item'):
                    if item.get('media-type') == 'application/smil+xml':
                        return True
                return False
        except Exception as e:
            logger.debug(f"Error checking media overlays: {e}")
            return False

    def extract_transcript(self, epub_path: str, abs_chapters: List[Dict] = None, audio_offset: float = 0.0,
                           *, verified_single_track: bool = False) -> List[Dict]:
        """
        Extract transcript from EPUB SMIL files.
        
        Strategy:
        1. First, detect timestamp mode by sampling SMIL files
        2. If absolute timestamps: use them directly
        3. If relative timestamps: calculate offsets from ABS chapters or stack sequentially
        """
        transcript = []
        self._xhtml_cache = {}
        self._overlay_ids = {}
        
        try:
            with zipfile.ZipFile(epub_path, 'r') as zf:
                opf_path = self._find_opf_path(zf)
                if not opf_path:
                    logger.error(f"❌ Could not find OPF file in EPUB: '{epub_path}'")
                    return []
                
                opf_dir = str(Path(opf_path).parent)
                if opf_dir == '.': opf_dir = ''
                
                opf_content = zf.read(opf_path).decode('utf-8')
                smil_files = self._get_smil_files_in_order(opf_content, opf_dir, zf)
                
                if not smil_files:
                    logger.debug(f"No SMIL files found in EPUB: {epub_path}")
                    return []
                
                logger.info(f"📖 Found {len(smil_files)} SMIL files in EPUB")
                if abs_chapters:
                    logger.info(f"📖 Audio source has {len(abs_chapters)} chapters")

                # Another overlay file can time a span nested in this file's spans, so
                # every file's ids must be known before any text is read.
                self._register_all_overlay_ids(zf, smil_files)

                # Detect timestamp mode
                file_lengths: Dict[str, float] = {}
                file_offsets = None if verified_single_track else self._audio_file_offsets(zf, smil_files, abs_chapters, out_lengths=file_lengths)
                timestamp_mode = 'absolute' if verified_single_track else 'per_audio_file' if file_offsets else self._detect_timestamp_mode(zf, smil_files)
                logger.info(f"⚙️ Detected timestamp mode: {timestamp_mode}")
                
                if timestamp_mode == 'per_audio_file':
                    for smil_path in smil_files:
                        transcript.extend(self._process_smil_with_offset(zf, smil_path, 0.0, file_offsets, file_lengths=file_lengths))
                elif timestamp_mode == 'absolute':
                    # Process all SMIL files with absolute timestamps
                    for idx, smil_path in enumerate(smil_files):
                        segments = self._process_smil_absolute(zf, smil_path)
                        transcript.extend(segments)
                        
                        if logger.isEnabledFor(logging.DEBUG):
                            if idx < 3 or idx == len(smil_files) - 1:
                                if segments:
                                    logger.debug(f"   ✓ {Path(smil_path).name}: {len(segments)} segments ({segments[0]['start']:.1f}s - {segments[-1]['end']:.1f}s)")
                elif timestamp_mode == 'relative':
                    if abs_chapters:
                        logger.info(f"   Using Smart Duration Mapping (Files: {len(smil_files)}, Chapters: {len(abs_chapters)})")
                        transcript = self._process_relative_with_chapters(zf, smil_files, abs_chapters)
                    else:
                        logger.info(f"   Using Sequential Stacking (No audio chapters provided)")
                        transcript = self._process_relative_sequential(zf, smil_files, audio_offset)
                else:
                    # Auto/Smart mode
                    transcript = self._process_auto_sequence(zf, smil_files, abs_chapters, audio_offset)
                
                # Sort and deduplicate
                transcript.sort(key=lambda x: (x['start'], x['end']))
                
                # Remove exact duplicates
                seen = set()
                unique_transcript = []
                for seg in transcript:
                    key = (seg['start'], seg['end'], seg['text'])
                    if key not in seen:
                        seen.add(key)
                        unique_transcript.append(seg)
                transcript = unique_transcript
                
                # Post-processing: Clamp to audiobook duration if known
                valid_chapters = self._valid_abs_chapters(abs_chapters)
                if valid_chapters:
                    abs_end = valid_chapters[-1]['end']
                    if abs_end > 0:
                        original_count = len(transcript)
                        transcript = [s for s in transcript if s['start'] < abs_end]
                        removed = original_count - len(transcript)
                        if removed > 0:
                            logger.debug(f"   Removed {removed} segments starting after audiobook end ({abs_end:.0f}s)")
                        
                        for s in transcript:
                            if s['end'] > abs_end:
                                s['end'] = min(s['end'], abs_end)
                
                total_segments = len(transcript)
                logger.info(f"📖 SMIL extraction complete: {total_segments} segments from {len(smil_files)} files")
                
                # Diagnostic: check for gaps
                if transcript:
                    self._log_gap_analysis(transcript, abs_chapters)
                
                return transcript
                
        except Exception as e:
            logger.error(f"❌ Error extracting SMIL transcript: {e}", exc_info=True)
            return []

    def _audio_file_offsets(self, zf: zipfile.ZipFile, smil_files: List[str],
                            abs_chapters: Optional[List[Dict]],
                            out_lengths: Optional[Dict[str, float]] = None) -> Dict[str, float]:
        """
        Map each audio file to its start in the audiobook.
        
        Clip times count from the start of their own audio file. A read-along made by
        splitting the audiobook at its chapters has one numbered file per chapter, and
        each file starts at its chapter, on the audiobook's own clock. Otherwise, when
        the archive records every file's length, each file starts where the files
        before it end. Files the aligner gave no clips still take up their place, so
        they're counted from the archive too. Either placement is used only when every
        file's clips fit the length it gives that file. Returns an empty dict when
        neither does.
        """
        ordered_referenced: List[str] = []
        referenced_set = set()
        folders, suffixes = set(), set()
        clip_ends: Dict[str, float] = {}
        max_omitted_begin: Dict[str, float] = {}
        for smil_path in smil_files:
            try:
                root = ET.fromstring(self._strip_namespaces(zf.read(smil_path).decode('utf-8')))
            except (KeyError, UnicodeDecodeError, ET.ParseError, DefusedXmlException):
                continue
            smil_dir = str(Path(smil_path).parent)
            if smil_dir == '.': smil_dir = ''
            for audio_elem in root.iter('audio'):
                name = self._audio_file_path(smil_dir, audio_elem)
                if name:
                    if name not in referenced_set:
                        referenced_set.add(name)
                        ordered_referenced.append(name)
                    folders.add(str(Path(name).parent))
                    suffixes.add(Path(name).suffix.lower())
                    clip_begin = self._parse_timestamp(audio_elem.get('clipBegin', '0s'))
                    clip_end = self._parse_optional_timestamp(audio_elem.get('clipEnd'))
                    if clip_end is None or clip_end < clip_begin:
                        max_omitted_begin[name] = max(max_omitted_begin.get(name, -1.0), clip_begin)
                        clip_end = clip_begin
                    clip_ends[name] = max(clip_ends.get(name, 0.0), clip_end)
        recorded = self._recorded_audio_lengths(zf)
        candidate_entries = set()
        for raw_entry in zf.namelist():
            if raw_entry.endswith('/') or raw_entry.endswith('\\'):
                continue
            norm_entry = self._normalize_archive_path(raw_entry)
            if norm_entry:
                candidate_entries.add(norm_entry)
        candidate_entries.update(recorded.keys())
        extra_unreferenced = {
            entry for entry in candidate_entries
            if entry not in referenced_set
            and str(Path(entry).parent) in folders
            and Path(entry).suffix.lower() in suffixes
        }
        if not extra_unreferenced:
            audio_files = ordered_referenced
        elif ordered_referenced == sorted(ordered_referenced, key=self._natural_sort_key):
            audio_files = sorted(referenced_set | extra_unreferenced, key=self._natural_sort_key)
        else:
            audio_files = ordered_referenced + sorted(extra_unreferenced, key=self._natural_sort_key)
        if len(audio_files) < 2:
            return {}
        valid_chapters = self._valid_abs_chapters(abs_chapters)
        audiobook_end = valid_chapters[-1]['end'] if valid_chapters else None

        placements = []
        if valid_chapters and len(audio_files) == len(valid_chapters):
            starts = [chapter['start'] for chapter in valid_chapters]
            ends = [chapter['end'] for chapter in valid_chapters]
            if abs(starts[0]) <= 1.0 and all(abs(end - start) <= 1.0 for end, start in zip(ends, starts[1:])):
                placements.append(("one file per chapter", dict(zip(audio_files, starts)),
                                   {name: end - start for name, start, end in zip(audio_files, starts, ends)}))
        if all(name in recorded for name in audio_files):
            offsets, start = {}, 0.0
            for name in audio_files:
                offsets[name] = start
                start += recorded[name]
            placements.append(("recorded lengths", offsets, {name: recorded[name] for name in audio_files}))

        fitting = []
        for method, offsets, lengths in placements:
            effective_clip_ends = {
                name: (
                    lengths[name]
                    if name in max_omitted_begin and max_omitted_begin[name] >= end and end <= lengths[name]
                    else end
                )
                for name, end in clip_ends.items()
            }
            problems = self._placement_problems(audio_files, offsets, lengths, effective_clip_ends, audiobook_end)
            if not problems:
                fitting.append((method, offsets, lengths, sum(lengths.values()) - sum(effective_clip_ends.values())))
                continue
            logger.info(f"⚠️ Not placing audio files by {method}: {'; '.join(problems[:3])}"
                        + (f" (and {len(problems) - 3} more)" if len(problems) > 3 else ""))
        if len(fitting) == 2:
            # Chapter marks can sit away from where the files really start, while recorded
            # lengths only drift by their padding, so chapters win only where they agree.
            drift = max(abs(fitting[0][1][name] - fitting[1][1][name]) for name in audio_files)
            if drift > OVERRUN_SECONDS + PADDING_PER_FILE_SECONDS * len(audio_files):
                logger.info(f"⚠️ Not placing audio files by {fitting[0][0]}: "
                            f"its starts are up to {drift:.0f}s from the recorded lengths'")
                fitting = fitting[1:]
        if not fitting:
            return {}
        method, offsets, lengths, untimed = fitting[0]
        if out_lengths is not None:
            out_lengths.update(lengths)
        logger.info(f"📖 Placed {len(audio_files)} audio files by {method} ({untimed:.0f}s of audio has no clips)")
        return offsets

    @staticmethod
    def _placement_problems(audio_files: List[str], offsets: Dict[str, float], lengths: Dict[str, float],
                            clip_ends: Dict[str, float], audiobook_end: Optional[float]) -> List[str]:
        """Why a placement contradicts the clip times; an empty list when it doesn't.

        Files sit back to back, so a file whose clips run past its length overlaps the
        next one, and a file whose clips end well before its length leaves audio that
        nothing times, as a wrong pairing of files and chapters does.
        """
        problems = []
        padding = OVERRUN_SECONDS + PADDING_PER_FILE_SECONDS * len(audio_files)
        last = audio_files[-1]
        for name in audio_files:
            if name not in clip_ends:
                continue
            spare = lengths[name] - clip_ends[name]
            # The last length can end at the audiobook's recorded length, which can fall
            # short of the decoded audio; clips past it can't move another file.
            if spare < -(padding if name == last else OVERRUN_SECONDS):
                problems.append(f"{name} has clips {-spare:.0f}s past its {lengths[name]:.0f}s")
            # The last file often closes with music or credits that have no text, and no
            # file comes after it to move; the audiobook-end check after this loop still applies.
            elif spare > UNTIMED_TAIL_SECONDS and name != last:
                problems.append(f"{name} ends {spare:.0f}s before its {lengths[name]:.0f}s")
        # Files with no clips can't be checked one by one, but a wrong length for one
        # of them still moves the files' end away from the audiobook's.
        if audiobook_end:
            past_end = offsets[last] + lengths[last] - audiobook_end
            if past_end < -OVERRUN_SECONDS:
                problems.append(f"the files end {-past_end:.0f}s before the {audiobook_end:.0f}s audiobook")
            elif past_end > padding:
                problems.append(f"the files run {past_end:.0f}s past the {audiobook_end:.0f}s audiobook")
        return problems

    def _normalize_archive_path(self, path: str) -> str:
        """Canonicalize an EPUB archive path (unquote, NFC, forward slashes, collapse ./..)."""
        if not path:
            return ''
        return unicodedata.normalize('NFC', self._resolve_path('', urllib.parse.unquote(str(path))))

    def _recorded_audio_lengths(self, zf: zipfile.ZipFile) -> Dict[str, float]:
        """Audio file lengths an audio-stripped copy recorded, keyed by normalized archive path."""
        try:
            recorded = json.loads(zf.read(AUDIO_DURATIONS_ENTRY))
        except (KeyError, ValueError):
            return {}
        if not isinstance(recorded, dict):
            return {}
        lengths = {}
        for path, seconds in recorded.items():
            if isinstance(seconds, bool):
                continue
            try:
                val = float(seconds)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(val) or val <= 0.0:
                continue
            norm_path = self._normalize_archive_path(path)
            if norm_path:
                lengths[norm_path] = val
        return lengths

    @staticmethod
    def _coerce_nonneg_float(value) -> Optional[float]:
        if isinstance(value, bool) or value is None:
            return None
        try:
            num = float(value)
        except (TypeError, ValueError):
            return None
        return num if math.isfinite(num) and num >= 0.0 else None

    @classmethod
    def _valid_abs_chapters(cls, abs_chapters: Optional[List[Dict]]) -> List[Dict[str, float]]:
        if not abs_chapters:
            return []
        valid: List[Dict[str, float]] = []
        for chapter in abs_chapters:
            if not isinstance(chapter, dict):
                continue
            start = cls._coerce_nonneg_float(chapter.get('start', 0))
            end = cls._coerce_nonneg_float(chapter.get('end', 0))
            if start is None or end is None:
                continue
            valid.append({'start': start, 'end': end})
        return valid

    def _audio_file_path(self, smil_dir: str, audio_elem) -> str:
        """The archive path of a clip's audio file; two parts' "01.mp3" are different files."""
        src = urllib.parse.unquote(audio_elem.get('src', ''))
        if not src:
            return ''
        norm_dir = self._normalize_archive_path(smil_dir) if smil_dir else ''
        return unicodedata.normalize('NFC', self._resolve_path(norm_dir, src))

    def _detect_timestamp_mode(self, zf: zipfile.ZipFile, smil_files: List[str]) -> str:
        """
        Detect whether SMIL files use absolute or relative timestamps.
        
        Absolute: timestamps are positions in the full audiobook
        Relative: timestamps start near 0 for each chapter/file
        
        Strategy: Sample multiple SMIL files and look at their timestamp ranges.
        If files have non-overlapping, sequential timestamp ranges → absolute
        If files all start near 0 → relative
        """
        sample_ranges = []  # List of (min_ts, max_ts) for each file
        sample_audio_srcs = set()
        per_src_starts: dict[str, list[float]] = {}
        has_multi_src_smil = False

        for smil_path in smil_files:  # Inspect all SMIL files so multi-part audio resets are never missed
            try:
                smil_content = zf.read(smil_path).decode('utf-8')
                smil_content = self._strip_namespaces(smil_content)
                smil_dir = str(Path(smil_path.replace('\\', '/')).parent)
                if smil_dir == '.':
                    smil_dir = ''

                root = ET.fromstring(smil_content)

                timestamps = []
                file_src_mins: dict[str, float] = {}
                prev_src = None
                running_max_end = 0.0
                for par in root.iter('par'):
                    audio_elem = par.find('audio')
                    if audio_elem is not None:
                        audio_path = self._audio_file_path(smil_dir, audio_elem)
                        clip_begin = self._parse_timestamp(audio_elem.get('clipBegin', '0s'))
                        clip_end = self._parse_optional_timestamp(audio_elem.get('clipEnd'))
                        if audio_path:
                            sample_audio_srcs.add(audio_path)
                            if prev_src is not None and audio_path != prev_src:
                                if clip_begin < running_max_end - 1.0 or clip_begin == 0.0:
                                    has_multi_src_smil = True
                            prev_src = audio_path
                            if audio_path not in file_src_mins or clip_begin < file_src_mins[audio_path]:
                                file_src_mins[audio_path] = clip_begin
                        timestamps.append(clip_begin)
                        if clip_end is not None and clip_end >= clip_begin:
                            timestamps.append(clip_end)
                            running_max_end = max(running_max_end, clip_end)
                        running_max_end = max(running_max_end, clip_begin)

                if timestamps:
                    min_ts, max_ts = min(timestamps), max(timestamps)
                    sample_ranges.append((min_ts, max_ts))
                    for src_key, src_min in file_src_mins.items():
                        per_src_starts.setdefault(src_key, []).append(src_min)
            except Exception:
                continue

        if has_multi_src_smil:
            return 'auto'

        if len(sample_ranges) < 2:
            return 'absolute'  # Default to absolute (safer - no offset applied)
        
        # Check how many files start near 0
        files_starting_near_zero = sum(1 for min_ts, _ in sample_ranges if min_ts < 30)
        
        # Check if timestamp ranges are sequential (non-overlapping)
        sorted_ranges = sorted(sample_ranges, key=lambda x: x[0])
        sequential_count = 0
        strictly_non_overlapping = True
        for i in range(1, len(sorted_ranges)):
            if sorted_ranges[i][0] >= sorted_ranges[i-1][1] - 10:  # 10s tolerance
                sequential_count += 1
            if sorted_ranges[i][0] < sorted_ranges[i-1][1] - 1.0:
                strictly_non_overlapping = False
        
        # Single audio file with advancing sequential ranges shares one audio clock
        # and is absolute even when short front-matter SMILs start < 30s or chapters
        # have small (>1s) boundary overlaps.
        min_sequential = max(1, len(sorted_ranges) - 2)
        if (
            len(sample_audio_srcs) <= 1
            and (strictly_non_overlapping or sequential_count >= min_sequential)
            and sorted_ranges[-1][0] > sorted_ranges[0][0]
        ):
            return 'absolute'
        
        # Multi-part audio where multiple SMILs share a part file with advancing
        # timestamps (within-part absolute) needs 'auto' so offsets stack per-part
        # rather than per-SMIL.
        if len(sample_audio_srcs) > 1 and any(
            len(starts) > 1 and max(starts) > min(starts)
            for starts in per_src_starts.values()
        ):
            return 'auto'
        
        # If most files start near 0 → relative
        if files_starting_near_zero >= len(sample_ranges) * 0.7:
            return 'relative'
        
        # Mixed case - use auto/smart sequence
        logger.info(f"   Mixed timestamp patterns: {files_starting_near_zero}/{len(sample_ranges)} start near 0")
        return 'auto'

    def _get_raw_info(self, zf: zipfile.ZipFile, smil_path: str) -> Tuple[float, float, Optional[str]]:
        """Get the min start, max end, and audio src from a SMIL file."""
        try:
            smil_content = zf.read(smil_path).decode('utf-8')
            smil_dir = str(Path(smil_path).parent)
            if smil_dir == '.':
                smil_dir = ''
            # Strip namespaces
            smil_content = self._strip_namespaces(smil_content)
            
            root = ET.fromstring(smil_content)
            starts = []
            ends = []
            audio_src = None
            
            audio_durations = self._recorded_audio_lengths(zf)
            parsed_pars = self._collect_par_clips(root, smil_dir)
            for idx, (_, audio, clip_begin, clip_end, audio_path) in enumerate(parsed_pars):
                if audio_src is None:
                    audio_src = audio_path or audio.get('src')
                resolved_end = self._resolve_omitted_clip_end(
                    parsed_pars, idx, clip_begin, clip_end, audio_path, audio_durations=audio_durations
                )
                starts.append(clip_begin)
                ends.append(resolved_end)
            
            if starts:
                return min(starts), max(ends), audio_src
        except Exception as e:
            logger.warning(f"⚠️ Error parsing raw info for '{smil_path}': {e}", exc_info=True)
            pass
        return 0.0, 0.0, None

    def _process_smil_absolute(self, zf: zipfile.ZipFile, smil_path: str) -> List[Dict]:
        """Process SMIL file using timestamps directly (absolute mode)."""
        segments = []
        try:
            smil_content = zf.read(smil_path).decode('utf-8')
            smil_dir = str(Path(smil_path).parent)
            if smil_dir == '.': smil_dir = ''
            
            smil_content = self._strip_namespaces(smil_content)
            
            root = ET.fromstring(smil_content)
            self._register_overlay_ids(root, smil_dir)
            
            audio_durations = self._recorded_audio_lengths(zf)
            parsed_pars = self._collect_par_clips(root, smil_dir)
            for idx, (text_elem, audio_elem, clip_begin, clip_end, audio_path) in enumerate(parsed_pars):
                if text_elem is None:
                    continue
                resolved_end = self._resolve_omitted_clip_end(
                    parsed_pars, idx, clip_begin, clip_end, audio_path, audio_durations=audio_durations
                )
                text_src = urllib.parse.unquote(text_elem.get('src', ''))
                text_content = self._get_text_content(zf, smil_dir, text_src)
                
                if text_content:
                    segments.append({
                        'start': round(clip_begin, 3),
                        'end': round(resolved_end, 3),
                        'text': text_content
                    })
                else:
                    logger.debug(f"       🔍 Text content empty for '{text_src}' (decoded)")

        except Exception as e:
            logger.warning(f"⚠️ Error processing SMIL '{smil_path}': {e}", exc_info=True)
            import traceback
            logger.debug(traceback.format_exc())
        
        return segments

    def _process_relative_with_chapters(self, zf: zipfile.ZipFile, smil_files: List[str], 
                                         abs_chapters: List[Dict]) -> List[Dict]:
        """Process SMIL files with relative timestamps using Smart Duration Mapping."""
        transcript = []
        
        content_smil_files = list(smil_files)

        last_matched_abs_idx = -1
        current_sequential_offset = 0.0
        
        for idx, smil_path in enumerate(content_smil_files):
            # 1. Get SMIL duration
            start_raw, end_raw, _ = self._get_raw_info(zf, smil_path)
            if end_raw <= 0.0 or end_raw <= start_raw:
                continue
            smil_duration = end_raw - start_raw
            
            best_match_idx = -1
            best_offset = current_sequential_offset
            smallest_diff = float('inf')
            
            # 2. Search strictly forward in ABS chapters for a duration match
            # Look ahead up to 6 chapters to account for skipped intro/prologue tracks
            search_start = last_matched_abs_idx + 1
            search_end = min(len(abs_chapters), search_start + 6)
            
            for abs_idx in range(search_start, search_end):
                ch = abs_chapters[abs_idx]
                ch_start = float(ch.get('start', 0))
                ch_end = float(ch.get('end', 0))
                ch_duration = ch_end - ch_start
                
                diff = abs(ch_duration - smil_duration)
                
                # If duration matches within 15 seconds, it's a solid hit
                if diff < 15.0 and diff < smallest_diff:
                    smallest_diff = diff
                    best_match_idx = abs_idx
                    best_offset = ch_start

            # 3. Apply the offset
            if best_match_idx != -1:
                if last_matched_abs_idx != -1 and best_match_idx > last_matched_abs_idx + 1:
                    logger.info(f"   ⏭️ Skipped {best_match_idx - last_matched_abs_idx - 1} ABS tracks to find match.")
                
                logger.debug(f"   🔗 Matched SMIL {Path(smil_path).name} ({smil_duration:.1f}s) to Audio Ch {best_match_idx} ({abs_chapters[best_match_idx].get('start', 0):.1f}s) - diff: {smallest_diff:.1f}s")
                last_matched_abs_idx = best_match_idx
                offset = best_offset
                current_sequential_offset = float(abs_chapters[best_match_idx].get('end', 0))
            else:
                logger.warning(f"   ⚠️ No duration match for {Path(smil_path).name} ({smil_duration:.1f}s). Falling back to sequential offset {current_sequential_offset:.1f}s")
                offset = current_sequential_offset
                # Advance by end_raw (not end_raw - start_raw) so leading silence
                # included in clip_end + offset is not dropped across chapters.
                current_sequential_offset += end_raw

            segments = self._process_smil_with_offset(zf, smil_path, offset)
            transcript.extend(segments)
            
            if idx < 3 or idx == len(content_smil_files) - 1:
                if segments:
                    logger.debug(f"   ✓ {Path(smil_path).name}: offset={offset:.1f}s, {len(segments)} segments")
        
        return transcript

    def _process_relative_sequential(self, zf: zipfile.ZipFile, smil_files: List[str], 
                                      initial_offset: float) -> List[Dict]:
        """Process SMIL files with relative timestamps, stacking sequentially."""
        transcript = []
        current_offset = initial_offset
        
        for idx, smil_path in enumerate(smil_files):
            segments = self._process_smil_with_offset(zf, smil_path, current_offset)
            
            if segments:
                transcript.extend(segments)
                current_offset = max(s['end'] for s in segments)
            
            if idx < 3 or idx == len(smil_files) - 1:
                if segments:
                    logger.debug(f"   ✓ {Path(smil_path).name}: {len(segments)} segments")
        
        return transcript

    @staticmethod
    def _extract_chapter_boundaries(abs_chapters: Optional[List[Dict]]) -> List[float]:
        """Return sorted unique positive finite chapter boundary timestamps from ABS chapters."""
        if not abs_chapters:
            return []
        boundaries = set()
        for ch in abs_chapters:
            if not isinstance(ch, dict):
                continue
            for key in ('start', 'end'):
                raw = ch.get(key, 0.0)
                if isinstance(raw, bool):
                    continue
                try:
                    val = float(raw)
                except (TypeError, ValueError):
                    continue
                if math.isfinite(val) and val > 0.0:
                    boundaries.add(val)
        return sorted(boundaries)

    @staticmethod
    def _valid_recorded_part_length(
        prev_src: Optional[str],
        part_max_end: float,
        recorded_lengths: Dict[str, float],
    ) -> Optional[float]:
        if not prev_src or prev_src not in recorded_lengths:
            return None
        raw = recorded_lengths[prev_src]
        if isinstance(raw, bool):
            return None
        try:
            recorded_len = float(raw)
        except (TypeError, ValueError):
            return None
        if (
            math.isfinite(recorded_len)
            and recorded_len > 0.0
            and part_max_end - OVERRUN_SECONDS <= recorded_len <= part_max_end + UNTIMED_TAIL_SECONDS
        ):
            return recorded_len
        return None

    @staticmethod
    def _resolve_auto_part_end(
        prev_src: Optional[str],
        part_start: float,
        part_max_end: float,
        recorded_lengths: Dict[str, float],
        chapter_boundaries: List[float],
    ) -> float:
        """Estimate the true end of a finished audio part to prevent trailing-silence drift.

        Prefers validated recorded archive durations when present, then snaps to the
        earliest ABS chapter boundary within ``UNTIMED_TAIL_SECONDS`` (capped at half
        the containing chapter span to avoid jumping over short chapters), and otherwise
        falls back to ``part_start + part_max_end``.
        """
        raw_end = part_start + part_max_end
        recorded_len = SmilExtractor._valid_recorded_part_length(prev_src, part_max_end, recorded_lengths)
        if recorded_len is not None:
            return part_start + recorded_len

        if chapter_boundaries and part_max_end > 0.0:
            prev_boundary = part_start
            for boundary in chapter_boundaries:
                if boundary <= part_start:
                    continue
                if boundary < raw_end - OVERRUN_SECONDS:
                    prev_boundary = boundary
                    continue
                gap = boundary - raw_end
                max_forward_snap = min(UNTIMED_TAIL_SECONDS, (boundary - prev_boundary) * 0.5)
                if gap <= max_forward_snap and (
                    prev_boundary <= part_start or gap <= (raw_end - prev_boundary)
                ):
                    return boundary
                break

        return raw_end

    def _advance_auto_audio_state(
        self,
        smil_name: str,
        audio_src: Optional[str],
        clip_end: float,
        state: Dict,
        recorded_lengths: Dict[str, float],
        chapter_boundaries: List[float],
    ) -> float:
        current_src = state['current_audio_src']
        part_offsets = state['part_offsets']
        part_max_ends = state['part_max_ends']

        if audio_src:
            if current_src is None:
                state['current_audio_src'] = audio_src
                part_offsets[audio_src] = state['timeline_high_water']
            elif audio_src != current_src:
                prev_end = self._resolve_auto_part_end(
                    current_src,
                    part_offsets.get(current_src, 0.0),
                    part_max_ends.get(current_src, 0.0),
                    recorded_lengths,
                    chapter_boundaries,
                )
                state['timeline_high_water'] = max(state['timeline_high_water'], prev_end)
                if audio_src not in part_offsets:
                    logger.info(
                        f"   🔄 Audio source changed at {smil_name} "
                        f"({current_src} -> {audio_src}). Stacking at {state['timeline_high_water']:.1f}s."
                    )
                    part_offsets[audio_src] = state['timeline_high_water']
                state['current_audio_src'] = audio_src

            par_offset = part_offsets[audio_src]
            part_max_ends[audio_src] = max(part_max_ends.get(audio_src, 0.0), clip_end)
            return par_offset

        if current_src:
            part_max_ends[current_src] = max(part_max_ends.get(current_src, 0.0), clip_end)
            return part_offsets.get(current_src, state['timeline_high_water'])
        return state['timeline_high_water']

    def _extract_auto_smil_segments(
        self,
        zf: zipfile.ZipFile,
        smil_path: str,
        state: Dict,
        recorded_lengths: Dict[str, float],
        chapter_boundaries: List[float],
    ) -> List[Dict]:
        smil_segments: List[Dict] = []
        smil_content = self._strip_namespaces(zf.read(smil_path).decode('utf-8'))
        smil_dir = str(Path(smil_path).parent)
        if smil_dir == '.':
            smil_dir = ''
        root = ET.fromstring(smil_content)
        self._register_overlay_ids(root, smil_dir)

        smil_name = Path(smil_path).name
        for par in root.iter('par'):
            audio_elem = par.find('audio')
            if audio_elem is None:
                continue
            text_elem = par.find('text')

            audio_src = self._audio_file_path(smil_dir, audio_elem) or None
            clip_begin = self._parse_timestamp(audio_elem.get('clipBegin', '0s'))
            raw_clip_end = audio_elem.get('clipEnd')
            if raw_clip_end is None:
                fallback_end = recorded_lengths.get(audio_src, clip_begin) if audio_src else clip_begin
                clip_end = max(clip_begin, fallback_end)
            else:
                clip_end = max(clip_begin, self._parse_timestamp(raw_clip_end))

            par_offset = self._advance_auto_audio_state(
                smil_name, audio_src, clip_end, state, recorded_lengths, chapter_boundaries
            )
            if text_elem is None:
                continue
            text_src = urllib.parse.unquote(text_elem.get('src', ''))
            text_content = self._get_text_content(zf, smil_dir, text_src)
            if text_content:
                smil_segments.append({
                    'start': round(clip_begin + par_offset, 3),
                    'end': round(clip_end + par_offset, 3),
                    'text': text_content,
                })
        return smil_segments

    def _process_auto_sequence(
        self,
        zf: zipfile.ZipFile,
        smil_files: List[str],
        abs_chapters: Optional[List[Dict]] = None,
        audio_offset: float = 0.0,
    ) -> List[Dict]:
        """Process SMIL files clip-by-clip using Smart Sequence logic.

        Tracks ``<audio src>`` changes at the individual ``<par>`` level (supporting
        multiple audio sources within a single SMIL file) and absorbs trailing silence
        at part transitions using recorded durations or ABS chapter boundaries.
        """
        transcript: List[Dict] = []
        recorded_lengths = self._recorded_audio_lengths(zf)
        chapter_boundaries = self._extract_chapter_boundaries(abs_chapters)
        state = {
            'current_audio_src': None,
            'part_offsets': {},
            'part_max_ends': {},
            'timeline_high_water': self._coerce_nonneg_float(audio_offset) or 0.0,
        }

        for idx, smil_path in enumerate(smil_files):
            try:
                smil_segments = self._extract_auto_smil_segments(
                    zf, smil_path, state, recorded_lengths, chapter_boundaries
                )
            except Exception as e:
                logger.warning(f"⚠️ Error processing SMIL '{smil_path}': {e}", exc_info=True)
                continue

            transcript.extend(smil_segments)
            if idx < 3 or idx == len(smil_files) - 1:
                logger.debug(
                    f"   ✓ {Path(smil_path).name}: {len(smil_segments)} segs "
                    f"(active src {state['current_audio_src']}, high_water={state['timeline_high_water']:.1f}s)"
                )

        return transcript

    def _process_smil_with_offset(self, zf: zipfile.ZipFile, smil_path: str, 
                                   offset: float, file_offsets: Optional[Dict[str, float]] = None,
                                   file_lengths: Optional[Dict[str, float]] = None) -> List[Dict]:
        """Process SMIL file adding an offset to all timestamps, or each audio file's own offset."""
        segments = []
        try:
            smil_content = zf.read(smil_path).decode('utf-8')
            smil_dir = str(Path(smil_path).parent)
            if smil_dir == '.': smil_dir = ''
            
            smil_content = self._strip_namespaces(smil_content)
            
            root = ET.fromstring(smil_content)
            self._register_overlay_ids(root, smil_dir)
            
            audio_durations = dict(file_lengths or {})
            audio_durations.update(self._recorded_audio_lengths(zf))
            parsed_pars = self._collect_par_clips(root, smil_dir)
            for idx, (text_elem, audio_elem, clip_begin, clip_end, audio_path) in enumerate(parsed_pars):
                if text_elem is None:
                    continue
                resolved_end = self._resolve_omitted_clip_end(
                    parsed_pars, idx, clip_begin, clip_end, audio_path, audio_durations=audio_durations
                )
                par_offset = file_offsets.get(audio_path, offset) if file_offsets else offset
                
                text_src = urllib.parse.unquote(text_elem.get('src', ''))
                text_content = self._get_text_content(zf, smil_dir, text_src)
                
                if text_content:
                    segments.append({
                        'start': round(clip_begin + par_offset, 3),
                        'end': round(resolved_end + par_offset, 3),
                        'text': text_content
                    })
        
        except Exception as e:
            logger.warning(f"⚠️ Error processing SMIL '{smil_path}': {e}", exc_info=True)
            import traceback
            logger.debug(traceback.format_exc())
        
        return segments

    def _log_gap_analysis(self, transcript: List[Dict], abs_chapters: List[Dict] = None):
        """Log analysis of gaps in the transcript."""
        if not transcript:
            return
        
        # Find gaps > 100 seconds
        gaps = []
        for i in range(1, len(transcript)):
            gap = transcript[i]['start'] - transcript[i-1]['end']
            if gap > 100:
                gaps.append((transcript[i-1]['end'], transcript[i]['start'], gap))
        
        if gaps:
            logger.warning(f"⚠️ Found {len(gaps)} gaps > 100s in transcript")
            for end_t, start_t, gap in gaps[:5]:  # Show first 5
                logger.debug(f"   Gap: {end_t:.0f}s - {start_t:.0f}s ({gap:.0f}s)")
        
        # Check coverage
        valid_chapters = self._valid_abs_chapters(abs_chapters)
        if valid_chapters:
            abs_end = valid_chapters[-1]['end']
            transcript_end = transcript[-1]['end']
            coverage = (transcript_end / abs_end * 100) if abs_end > 0 else 0
            
            if coverage < 90:
                logger.warning(f"⚠️ Low transcript coverage: {coverage:.1f}% (ends at {transcript_end:.0f}s, audiobook ends at {abs_end:.0f}s)")
            elif coverage > 105:
                logger.warning(f"⚠️ Transcript exceeds audiobook: {coverage:.1f}% (ends at {transcript_end:.0f}s, audiobook ends at {abs_end:.0f}s)")


    def _find_opf_path(self, zf: zipfile.ZipFile) -> Optional[str]:
        try:
            container = zf.read('META-INF/container.xml').decode('utf-8')
            root = ET.fromstring(container)
            for rootfile in root.iter():
                if rootfile.tag.endswith('rootfile'):
                    return rootfile.get('full-path')
        except (KeyError, UnicodeDecodeError, ET.ParseError, DefusedXmlException) as e:
            logger.debug(f"Failed to read OPF path from container.xml: {e}")
        return None

    def _natural_sort_key(self, s):
        return [int(text) if text.isdigit() else text.lower()
                for text in re.split(r'(\d+)', s)]

    def _get_smil_files_in_order(self, opf_content: str, opf_dir: str, zf: zipfile.ZipFile) -> List[str]:
        root = ET.fromstring(opf_content)
        manifest = root.find('.//{http://www.idpf.org/2007/opf}manifest')
        spine = root.find('.//{http://www.idpf.org/2007/opf}spine')
        if manifest is None: return []
        
        smil_items = {}
        content_to_overlay = {}
        
        for item in manifest.findall('{http://www.idpf.org/2007/opf}item'):
            if item.get('media-type') == 'application/smil+xml':
                smil_items[item.get('id')] = item.get('href')
            if item.get('media-overlay'):
                content_to_overlay[item.get('id')] = item.get('media-overlay')
        
        smil_files = []
        seen_smil = set()
        
        if spine is not None:
            for itemref in spine.findall('{http://www.idpf.org/2007/opf}itemref'):
                idref = itemref.get('idref')
                if idref in content_to_overlay:
                    smil_id = content_to_overlay[idref]
                    if smil_id in smil_items and smil_id not in seen_smil:
                        raw_href = smil_items[smil_id] or ''
                        smil_path = self._resolve_path(opf_dir, urllib.parse.unquote(raw_href))
                        smil_files.append((smil_path, self._resolve_path(opf_dir, raw_href)))
                        seen_smil.add(smil_id)
        
        if not smil_files and smil_items:
            logger.warning("⚠️ Spine media-overlay lookup failed, falling back to natural sort")
            all_smil = [
                (self._resolve_path(opf_dir, urllib.parse.unquote(href or '')),
                 self._resolve_path(opf_dir, href or ''))
                for href in smil_items.values()
            ]
            smil_files = sorted(all_smil, key=lambda pair: self._natural_sort_key(pair[0]))
        
        valid_files = []
        for decoded_path, raw_path in smil_files:
            candidates = [
                decoded_path, decoded_path.lstrip('/'), decoded_path.replace('\\', '/'),
                raw_path, raw_path.lstrip('/'), raw_path.replace('\\', '/'),
            ]
            for path_variant in dict.fromkeys(candidates):
                try:
                    zf.getinfo(path_variant)
                    valid_files.append(path_variant)
                    break
                except KeyError:
                    continue
        return valid_files
    
    def _resolve_path(self, base_dir: str, relative_path: str) -> str:
        rel = relative_path.replace('\\', '/')
        if not base_dir or rel.startswith('/'):
            full = rel
        else:
            base = base_dir.replace("\\", "/")
            full = f"{base}/{rel}"
        parts = []
        for part in full.split('/'):
            if part == '..':
                if parts:
                    parts.pop()
            elif part and part != '.':
                parts.append(part)
        return '/'.join(parts)
    
    def _collect_par_clips(self, root, smil_dir: str):
        parsed = []
        for par in root.iter('par'):
            audio_elem = par.find('audio')
            if audio_elem is None:
                continue
            text_elem = par.find('text')
            clip_begin = self._parse_timestamp(audio_elem.get('clipBegin', '0s'))
            clip_end = self._parse_optional_timestamp(audio_elem.get('clipEnd'))
            audio_path = self._audio_file_path(smil_dir, audio_elem)
            parsed.append((text_elem, audio_elem, clip_begin, clip_end, audio_path))
        return parsed

    @staticmethod
    def _resolve_omitted_clip_end(
        parsed_pars,
        idx: int,
        clip_begin: float,
        clip_end: Optional[float],
        audio_path: Optional[str],
        audio_durations: Optional[Dict[str, float]] = None,
    ) -> float:
        if clip_end is not None and clip_end >= clip_begin:
            return clip_end
        for _, _, next_begin, _, next_audio_path in parsed_pars[idx + 1:]:
            if next_audio_path != audio_path:
                break
            if next_begin < clip_begin:
                break
            if next_begin > clip_begin:
                return next_begin
        if audio_durations and audio_path and audio_path in audio_durations:
            dur = audio_durations[audio_path]
            if isinstance(dur, (int, float)) and math.isfinite(dur) and dur >= clip_begin:
                return float(dur)
        return clip_begin

    def _parse_optional_timestamp(self, ts_str: Optional[str]) -> Optional[float]:
        if ts_str is None:
            return None
        raw = str(ts_str).strip()
        if not raw:
            return None
        lower = raw.lower()
        try:
            if ':' in raw:
                colon_body = raw[:-1].strip() if lower.endswith('s') else raw
                parts = [p.strip() for p in colon_body.split(':')]
                if len(parts) > 3:
                    return None
                if any(not p.isdigit() for p in parts[:-1]):
                    return None
                nums = [float(int(p)) for p in parts[:-1]] + [float(parts[-1])]
                if any(not math.isfinite(n) or n < 0.0 for n in nums):
                    return None
                val = sum(n * (60 ** i) for i, n in enumerate(reversed(nums)))
            elif lower.endswith('ms'):
                val = float(raw[:-2].strip()) / 1000.0
            elif lower.endswith('min'):
                val = float(raw[:-3].strip()) * 60.0
            elif lower.endswith('h'):
                val = float(raw[:-1].strip()) * 3600.0
            elif lower.endswith('s'):
                val = float(raw[:-1].strip())
            else:
                val = float(raw)
        except ValueError:
            return None
        if not math.isfinite(val) or val < 0.0:
            return None
        return 0.0 if val == 0.0 else val

    def _parse_timestamp(self, ts_str: str) -> float:
        parsed = self._parse_optional_timestamp(ts_str)
        return 0.0 if parsed is None else parsed
    
    def _get_text_content(self, zf: zipfile.ZipFile, smil_dir: str, 
                          text_src: str) -> Optional[str]:
        if not text_src: return None
        if '#' in text_src: file_path, fragment_id = text_src.split('#', 1)
        else: file_path, fragment_id = text_src, None
        
        full_path = self._resolve_path(smil_dir, file_path)
        
        if full_path not in self._xhtml_cache:
            for variant in [full_path, full_path.lstrip('/'), full_path.replace('\\', '/')]:
                try:
                    content = zf.read(variant).decode('utf-8')
                    self._xhtml_cache[full_path] = self._index_ids(BeautifulSoup(content, 'html.parser'))
                    break
                except KeyError: continue
        
        elements_by_id = self._xhtml_cache.get(full_path)
        if not elements_by_id: return None
        
        if fragment_id:
            element = elements_by_id.get(fragment_id)
            if element:
                # Some aligners nest each word's span inside the next one's, so an
                # element's full text repeats words that other pars already time.
                overlay_ids = self._overlay_ids.get(full_path) or set()
                text = ' '.join(self._own_strings(element, overlay_ids))
                return re.sub(r'\s+', ' ', text).strip()
        
        return None

    def _index_ids(self, soup) -> Dict[str, object]:
        """Map each id to its first element, so lookups don't search the whole chapter."""
        elements_by_id = {}
        for element in soup.find_all(id=True):
            elements_by_id.setdefault(element['id'], element)
        return elements_by_id

    def _own_strings(self, element, nested_ids: set) -> List[str]:
        """Return the element's text pieces, leaving out elements with their own timing."""
        string_types = element.interesting_string_types or element.MAIN_CONTENT_STRING_TYPES
        # bs4 4.12 gives some elements, such as <rt>, a single class instead of a set.
        if isinstance(string_types, type):
            string_types = (string_types,)
        pieces = []
        stack = list(reversed(element.contents))
        while stack:
            node = stack.pop()
            if isinstance(node, NavigableString):
                if type(node) in string_types and node.strip():
                    pieces.append(node.strip())
            elif isinstance(node, Tag) and (node.name or '').lower() not in {'rt', 'rp', 'rtc'} and node.get('id') not in nested_ids:
                stack.extend(reversed(node.contents))
        return pieces

    def _register_overlay_ids(self, root, smil_dir: str) -> None:
        """Record which element ids in each text file have their own overlay timing."""
        for text_elem in root.iter('text'):
            text_src = urllib.parse.unquote(text_elem.get('src', ''))
            if '#' not in text_src:
                continue
            file_path, fragment_id = text_src.split('#', 1)
            full_path = self._resolve_path(smil_dir, file_path)
            self._overlay_ids.setdefault(full_path, set()).add(fragment_id)

    def _register_all_overlay_ids(self, zf: zipfile.ZipFile, smil_files: List[str]) -> None:
        """Record the timed element ids from every overlay file."""
        for smil_path in smil_files:
            try:
                root = ET.fromstring(self._strip_namespaces(zf.read(smil_path).decode('utf-8')))
            except (KeyError, UnicodeDecodeError, ET.ParseError, DefusedXmlException):
                continue
            smil_dir = str(Path(smil_path).parent)
            if smil_dir == '.': smil_dir = ''
            self._register_overlay_ids(root, smil_dir)


def extract_transcript_from_epub(epub_path: str, abs_chapters: List[Dict] = None, 
                               output_path: str = None) -> Optional[str]:
    extractor = SmilExtractor()
    if not extractor.has_media_overlays(epub_path): return None
    
    transcript = extractor.extract_transcript(epub_path, abs_chapters)
    if not transcript: return None
    
    if output_path is None:
        output_path = str(Path(epub_path).with_suffix('.transcript.json'))
    
    with open(output_path, 'w', encoding='utf-8') as f:
        json.dump(transcript, f, ensure_ascii=False)
    
    return output_path


if __name__ == '__main__':
    import sys
    logging.basicConfig(level=logging.DEBUG)
    if len(sys.argv) < 2:
        print("Usage: python smil_extractor.py <epub_file>")
        sys.exit(1)
    extract_transcript_from_epub(sys.argv[1])
