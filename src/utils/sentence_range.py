"""Resolve the sentence at an extracted-text character offset to a KOReader range."""

import logging
import re
from bisect import bisect_left
from typing import TYPE_CHECKING, Optional

from src.services.readalong_segments import split_sentences
from src.utils.bookfusion_offsets import BookFusionOffsetMapper, codeunit_to_py_index, utf16_len
from src.utils.ebook_dom_map import (
    block_break_offsets,
    strip_inline_joiner_with_map,
)

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from src.utils.ebook_utils import EbookParser

_MAX_SENTENCE_CHARS = 600


def _squash(value: str) -> str:
    return re.sub(r"\s+", "", value or "")


def _clip_window(sentence: str, local: int) -> tuple[str, int]:
    """Trim a long sentence around ``local`` and return its original bounds."""
    if len(sentence) <= _MAX_SENTENCE_CHARS:
        return sentence, 0
    half = _MAX_SENTENCE_CHARS // 2
    start = max(0, min(local - half, len(sentence) - _MAX_SENTENCE_CHARS))
    end = min(len(sentence), start + _MAX_SENTENCE_CHARS)
    if start > 0:
        gap = sentence.find(" ", start, local)
        if gap >= 0:
            start = gap + 1
    if end < len(sentence):
        gap = sentence.rfind(" ", start, end)
        if gap > local:
            end = gap
    left_trim = len(sentence[start:end]) - len(sentence[start:end].lstrip())
    right_trim = len(sentence[start:end].rstrip())
    start += left_trim
    end = min(end, start + right_trim - left_trim)
    if not start <= local < end:
        start = max(0, local - half)
        end = min(len(sentence), max(start + _MAX_SENTENCE_CHARS, local + 1))
    return sentence[start:end], start


def sentence_range(ebook_parser: "EbookParser", filename: str, char_offset: int) -> Optional[dict]:
    """Return ``{"pos0","pos1","text","chapter_index"}`` for the sentence at ``char_offset``.

    ``char_offset`` is in ``extract_text_and_map``'s combined text. None on any
    ambiguity: no spine item, no sentence, sentence not found in the chapter's
    own text, or a collapsed range.
    """
    try:
        full_text, spine_map = ebook_parser.extract_text_and_map(ebook_parser.resolve_book_path(filename))
    except Exception as e:
        logger.debug("Sentence range: could not parse %s: %s", filename, e, exc_info=True)
        return None
    if not full_text or not spine_map:
        return None
    entry = next((i for i in spine_map if i["start"] <= char_offset < i["end"]), None)
    if entry is None:
        return None
    raw_item_text = full_text[entry["start"]:entry["end"]]
    item_text, raw_indices = strip_inline_joiner_with_map(raw_item_text)
    raw_local = char_offset - entry["start"]
    local = bisect_left(raw_indices, raw_local)
    raw_breaks = block_break_offsets(entry["content"], raw_item_text)
    breaks = ([bisect_left(raw_indices, offset) for offset in raw_breaks]
              if raw_breaks else None)
    spans = split_sentences(item_text, breaks)
    span = next(((s, e) for s, e in spans if s <= local < e), None)
    if span is None:
        return None
    original_sentence = item_text[span[0]:span[1]]
    sentence, clip_start = _clip_window(original_sentence, local - span[0])
    if not sentence.strip():
        return None

    chapter_index = int(entry["spine_index"]) - 1
    try:
        mapper = BookFusionOffsetMapper(chapter_index, entry["content"])
    except Exception as e:
        logger.debug("Sentence range: could not parse chapter content for %s: %s", filename, e,
                     exc_info=True)
        return None
    chapter_text = "".join(s.text for s in mapper.spans)
    # Reconcile the full extracted spine text before transferring its character rank.
    # Whitespace and comments may differ, but substantive text must match exactly.

    item_compact = _squash(item_text)
    chapter_compact = _squash(chapter_text)
    if not item_compact or item_compact != chapter_compact:
        return None
    sentence_compact = _squash(sentence)
    sentence_rank = len(_squash(item_text[:span[0] + clip_start]))
    if (not sentence_compact
            or chapter_compact[sentence_rank:sentence_rank + len(sentence_compact)] != sentence_compact):
        return None
    compact_start = sentence_rank
    # Convert compacted chapter positions back to Python indexes while preserving
    # the original whitespace in the returned KOReader range.
    chapter_indices = [index for index, ch in enumerate(chapter_text) if not ch.isspace()]
    start_py = chapter_indices[compact_start]
    end_py = chapter_indices[compact_start + len(sentence_compact) - 1] + 1
    for endpoint_py in (start_py, end_py - 1):
        endpoint_units = utf16_len(chapter_text[:endpoint_py])
        endpoint_span = next((candidate for candidate in mapper.spans
                              if candidate.start_units <= endpoint_units < candidate.end_units), None)
        if endpoint_span is None:
            return None
        local_endpoint = codeunit_to_py_index(endpoint_span.text, endpoint_units - endpoint_span.start_units)
        if re.search(r"[ \r\n\t]{2,}|\t", endpoint_span.text[:local_endpoint + 1]):
            return None
    start_units = utf16_len(chapter_text[:start_py])
    end_units = utf16_len(chapter_text[:end_py])
    text = mapper.text_between(start_units, end_units)
    if not text.strip() or _squash(text) != _squash(sentence):
        return None
    pos0 = mapper.offset_to_xpointer(start_units)
    # The end pointer sits just past the last character, in that character's own text node.
    last = mapper.offset_to_xpointer(utf16_len(chapter_text[:end_py - 1]))
    tail = re.match(r"^(.*\.)(\d+)$", last or "")
    if not pos0 or not tail:
        return None
    pos1 = f"{tail.group(1)}{int(tail.group(2)) + 1}"
    if pos0 == pos1:
        return None
    return {"pos0": pos0, "pos1": pos1, "text": text, "chapter_index": chapter_index}
