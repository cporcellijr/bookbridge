"""
Polisher Utility for Text Normalization and Rebuilding.
Handles cleanup of ebook text and reconstruction of fragmented audio sentences.
"""

import re
import unicodedata
from typing import Dict, List

# CJK scripts written without spaces between words: Han ideographs (incl. Ext A-H),
# Hiragana, Katakana, iteration/closing marks ('々', '〆', '〇', '〻', '〼'),
# and halfwidth Katakana letters. Excludes Katakana punctuation ('・', '゠', '･'),
# standalone voiced/semi-voiced marks ('゛', '゜', combining marks), and space-
# delimited Korean Hangul.
_CJK_CHAR_RANGE = (
    r"\u3005-\u3007\u303b\u303c"
    r"\u3041-\u3096\u309d-\u309f"
    r"\u30a1-\u30fa\u30fc-\u30ff"
    r"\u31f0-\u31ff"
    r"\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff"
    r"\uff66-\uff9d"
    r"\U00020000-\U000323af"
)
_CJK_CHAR_RE = re.compile(f"[{_CJK_CHAR_RANGE}]")
_WORD_CHAR_RE = re.compile(r"[^\W_]")
# Invisible format/variation characters stripped during NFKC compaction
# (EPUB inline joiner, soft hyphen, ZWSP, variation selectors, IVS).
_INVISIBLE_AND_WS_RE = re.compile(
    r"[\s\u00ad\u200b-\u200d\u2060\u2063\ufe00-\ufe0f\ufeff\U000e0100-\U000e01ef]+"
)
# Matches either:
#   1. A single unspaced CJK base character together with any trailing voiced/
#      semi-voiced sound marks (halfwidth ﾞ/ﾟ or combining \u3099/\u309a) so
#      NFKC composes e.g. 'ｶﾞ' -> 'ガ' and 'か\u3099' -> 'が' at the base offset.
#   2. A contiguous non-CJK word run (Latin, digits, Cyrillic, etc.) allowing
#      word-internal invisible joiners/combining marks/apostrophes so tokens like
#      "EP\u2063UB3", "Media\u00adOverlays", "don't", and NFD "u\u0308ber" stay
#      whole and normalize consistently with Polisher.normalize().
_NON_CJK_WORD = f"[^\\W_{_CJK_CHAR_RANGE}]"
_CJK_MIXED_TOKEN_RE = re.compile(
    f"[{_CJK_CHAR_RANGE}][\u3099\u309a\uff9e\uff9f]*"
    f"|{_NON_CJK_WORD}(?:(?:['\u2019\u00ad\u200b-\u200d\u2060\u2063\ufeff\u0300-\u036f]*{_NON_CJK_WORD})*)[\u0300-\u036f]*"
)
_CJK_SENTENCE_END_RE = re.compile(r'[.?!。！？．…」』】》〉”）’"]$')
_CJK_BOUNDARY_RE = re.compile(
    f"[{_CJK_CHAR_RANGE}\u3000-\u303f\uff01-\uff0f\uff1a-\uff20\uff3b-\uff40\uff5b-\uff9f]"
)
_CJK_SAMPLE_CHARS = 8000
_CJK_SAMPLE_WINDOWS = 10


def has_cjk_chars(text: str) -> bool:
    """Return True when `text` contains at least one unspaced CJK letter."""
    if not text or text.isascii():
        return False
    return _CJK_CHAR_RE.search(text) is not None


def is_cjk_dominant(text: str, threshold: float = 0.3) -> bool:
    """Return True when at least `threshold` of word characters are unspaced CJK.

    Samples a bounded window on large documents to avoid multi-megabyte list
    allocations while remaining representative across start, middle, and end.
    """
    if not text or text.isascii():
        return False
    if len(text) > _CJK_SAMPLE_CHARS:
        win = _CJK_SAMPLE_CHARS // _CJK_SAMPLE_WINDOWS
        span = len(text) - win
        sample = "".join(
            text[(i * span) // (_CJK_SAMPLE_WINDOWS - 1):(i * span) // (_CJK_SAMPLE_WINDOWS - 1) + win]
            for i in range(_CJK_SAMPLE_WINDOWS)
        )
    else:
        sample = text
    sample = unicodedata.normalize("NFC", sample)
    cjk_count = sum(1 for _ in _CJK_CHAR_RE.finditer(sample))
    if not cjk_count:
        return False
    word_chars = sum(1 for _ in _WORD_CHAR_RE.finditer(sample))
    if not word_chars:
        return False
    return (cjk_count / word_chars) >= threshold


def compact_nfkc(text: str) -> str:
    """Normalize text with NFKC and remove whitespace and invisible format chars."""
    if not text:
        return ""
    return _INVISIBLE_AND_WS_RE.sub("", unicodedata.normalize("NFKC", text))


class Polisher:
    """
    Polishes text for alignment and rebuilds fragmented sentences.
    """

    def __init__(self):
        # Roman numeral pattern (I to X, simplistic for chapter numbers)
        self.roman_pattern = re.compile(r'^(?=[MDCLXVI])M*(C[MD]|D?C{0,3})(X[CL]|L?X{0,3})(I[XV]|V?I{0,3})$', re.IGNORECASE)
        # Spelled out numbers mapping (0-100 covering most common cases)
        self.number_map = {
            'zero': 0, 'one': 1, 'two': 2, 'three': 3, 'four': 4, 'five': 5,
            'six': 6, 'seven': 7, 'eight': 8, 'nine': 9, 'ten': 10,
            'eleven': 11, 'twelve': 12, 'thirteen': 13, 'fourteen': 14,
            'fifteen': 15, 'sixteen': 16, 'seventeen': 17, 'eighteen': 18,
            'nineteen': 19, 'twenty': 20, 'thirty': 30, 'forty': 40,
            'fifty': 50, 'sixty': 60, 'seventy': 70, 'eighty': 80,
            'ninety': 90
        }

    def clean_punctuation(self, text: str) -> str:
        """
        Removes punctuation to standardize text for comparison.
        Keeps alphanumerics and spaces.
        """
        # Replace dashes/underscores with spaces to avoid merging words
        text = re.sub(r'[-_]', ' ', text)
        # Remove non-alphanumeric (except spaces)
        text = re.sub(r'[^\w\s]', '', text)
        return text

    def roman_to_int(self, text: str) -> str:
        """
        Converts Roman numerals to digits if the entire token is a Roman numeral.
        Useful for chapter headers like "Chapter IV" -> "Chapter 4".
        """
        token = text.strip().upper()
        if not token or not self.roman_pattern.match(token):
            return text

        # Simple conversion logic
        roman_values = {'I': 1, 'V': 5, 'X': 10, 'L': 50, 'C': 100, 'D': 500, 'M': 1000}
        total = 0
        prev_value = 0

        for char in reversed(token):
            value = roman_values.get(char, 0)
            if value >= prev_value:
                total += value
            else:
                total -= value
            prev_value = value

        return str(total)

    def text_to_digits(self, text: str) -> str:
        """
        Converts spelled-out numbers to digits ("twenty five" -> "25").
        Handles 0-100 logic primarily for chapter numbers.
        """
        words = text.split()
        new_words = []
        i = 0
        while i < len(words):
            word = words[i].lower()
            if word in self.number_map:
                value = self.number_map[word]
                # Check for compound (twenty one)
                if i + 1 < len(words):
                    next_word = words[i+1].lower()
                    if next_word in self.number_map:
                        next_val = self.number_map[next_word]
                        # Only combined distinct magnitudes (20 + 1)
                        if value >= 20 and next_val < 10:
                            value += next_val
                            i += 1
                new_words.append(str(value))
            else:
                new_words.append(words[i])
            i += 1

        return " ".join(new_words)

    def collapse_whitespace(self, text: str) -> str:
        """Reduces multiple spaces to a single space and strips ends."""
        return re.sub(r'\s+', ' ', text).strip()

    def normalize(self, text: str) -> str:
        """
        Master normalization function.
        1. Compose NFD sequences (NFC) so combining marks (e.g. Japanese dakuten) survive punctuation cleanup
        2. Collapse whitespace
        3. Punctuation removal & lowercase
        4. Spelled-out number conversion
        """
        if not text:
            return ""

        if not text.isascii():
            text = unicodedata.normalize("NFC", text)

        # 1. Basic Clean
        text = self.collapse_whitespace(text)

        # 2. Punctuation Removal (aggressive for matching)
        cleaned = self.clean_punctuation(text)

        # 3. Lowercase
        cleaned = cleaned.lower()

        # 4. Spelled numbers (helps match "Chapter 1" to "Chapter One" in audio)
        cleaned = self.text_to_digits(cleaned)

        result = self.collapse_whitespace(cleaned)

        return result

    def tokenize_cjk_with_offsets(self, text: str) -> list[tuple[str, int]]:
        """Tokenize CJK-dominant text into (token, char_offset) pairs.

        Each unspaced CJK character (including trailing voiced/semi-voiced marks)
        is normalized via NFKC and emitted per resulting character at the base
        character's original offset, while contiguous non-CJK alphanumeric runs
        (e.g. embedded English words or numbers) stay intact as normalized word
        tokens. Character offsets always refer to the original `text`.
        """
        if not text:
            return []
        tokens: list[tuple[str, int]] = []
        for match in _CJK_MIXED_TOKEN_RE.finditer(text):
            raw = match.group()
            start = match.start()
            if len(raw) == 1 and (
                "\u4e00" <= raw <= "\u9fff"
                or "\u3041" <= raw <= "\u3096"
                or "\u30a1" <= raw <= "\u30fa"
            ):
                tokens.append((raw, start))
            elif _CJK_CHAR_RE.match(raw[0]):
                composed = unicodedata.normalize("NFKC", raw)
                for ch in composed:
                    if _WORD_CHAR_RE.match(ch):
                        tokens.append((ch.lower(), start))
            else:
                norm = self.normalize(unicodedata.normalize("NFKC", raw))
                if norm:
                    for part in norm.split():
                        tokens.append((part, start))
        return tokens

    def tokenize_cjk(self, text: str) -> list[str]:
        """Tokenize CJK-dominant text into normalized character/word tokens."""
        return [tok for tok, _ in self.tokenize_cjk_with_offsets(text)]

    def rebuild_fragmented_sentences(self, segments: List[Dict], ebook_full_text: str) -> List[Dict]:
        """
        Rejoins broken sentences in the transcript (e.g., [start, end, "Mr."], [start, end, "Smith"]).

        Args:
            segments: List of dicts {'start': float, 'end': float, 'text': str}
            ebook_full_text: The source truth text to validate against.

        Returns:
            New list of merged segments.
        """
        if not segments:
            return []

        merged_segments = []
        current_segment = segments[0]
        parts = None
        cur_tail = (current_segment.get('text') or '').strip()

        for next_segment in segments[1:]:
            # Check gap
            gap = next_segment['start'] - current_segment['end']

            # Timed segments already locate their words, and a read-along's clips
            # have measured bounds; merging would discard those timings (or mix
            # them with an untimed neighbour).
            if (gap < 2.0
                    and not any(seg.get('words') or seg.get('timed_bounds')
                                for seg in (current_segment, next_segment))):
                next_raw = next_segment.get('text') or ''
                next_text = next_raw.strip()
                # If it ends with ASCII or CJK sentence-ending punctuation, likely a real sentence end.
                if cur_tail and not _CJK_SENTENCE_END_RE.search(cur_tail[-1]):
                    if not next_text:
                        # Absorb interspersed blank segments into the active sentence span
                        # without disturbing cur_tail so the true boundary character is preserved.
                        if parts is None:
                            parts = [current_segment.get('text') or '']
                            current_segment = {
                                'start': current_segment['start'],
                                'end': next_segment['end'],
                                'text': '',
                            }
                        else:
                            current_segment['end'] = next_segment['end']
                        continue
                    # Omit ASCII space only when either side of the join boundary is CJK/CJK-punctuation
                    # so adjacent Latin/Hangul words never fuse and merging stays O(1) per segment.
                    sep = (
                        ""
                        if (_CJK_BOUNDARY_RE.match(cur_tail[-1]) or _CJK_BOUNDARY_RE.match(next_text[0]))
                        else " "
                    )
                    if parts is None:
                        parts = [current_segment.get('text') or '']
                        current_segment = {
                            'start': current_segment['start'],
                            'end': next_segment['end'],
                            'text': '',
                        }
                    else:
                        current_segment['end'] = next_segment['end']
                    if sep:
                        parts.append(sep)
                    parts.append(next_raw)
                    cur_tail = next_text
                    continue

            # If not merged, flush buffered parts and move to next
            if parts is not None:
                current_segment['text'] = "".join(parts)
                parts = None
            merged_segments.append(current_segment)
            current_segment = next_segment
            cur_tail = (current_segment.get('text') or '').strip()

        if parts is not None:
            current_segment['text'] = "".join(parts)
        merged_segments.append(current_segment)
        return merged_segments
