"""When each sentence of a book is narrated, and where KOReader shows it.

Follow Mode needs, for any moment of the audiobook, the sentence being read out as
a KOReader range. The times come from ``readalong_segments.build_sentence_clips``
(the stored alignment map, with its wrong-EPUB guard). This module adds the KOReader
start and end pointers and leaves out the sentences the map only guesses at.

``utils.sentence_range`` answers the same question for a single sentence; it parses
the chapter several times per call, which a rolling window of sentences cannot afford.
"""

import logging
import re
from bisect import bisect_left, bisect_right
from dataclasses import dataclass, replace
from itertools import accumulate, chain, dropwhile, groupby
from pathlib import Path
from typing import TYPE_CHECKING, Dict, List, Optional, Tuple, Union

from lxml import etree

from src.services.readalong_segments import SentenceClip, build_sentence_clips
from src.utils.bookfusion_offsets import BookFusionOffsetMapper
from src.utils.ebook_dom_map import _BLOCK_TAGS, INLINE_TEXT_JOINER

if TYPE_CHECKING:
    from src.services.alignment_service import AlignmentService
    from src.utils.ebook_utils import EbookParser

logger = logging.getLogger(__name__)

# A sentence is timed by the aligned words around it. Against a word-by-word map of the
# same book, anchors within 10 s of each other put 98% of positions within 1 s, within
# 20 s 80% (96% within 2 s), and further apart 69%: past this, the time is a guess.
_MAX_ANCHOR_GAP_SECONDS = 20.0
# A book aligned from a transcript has wider stretches every few minutes (15% of Gardens of the
# Moon's sentences), and the reader would stand still through each, page turns included. Where the
# text is read out at the book's usual pace, a time in between is at most about a sentence off
# (98% within 5 s at 60 s apart, 97% within 10 s at 300 s), which is the smaller harm. At any other
# pace some of the text is not narrated or some of the audio is not in the book: no guess there.
_MAX_WIDE_GAP_SECONDS = 300.0
_USUAL_PACE = (0.7, 1.4)

# What crengine treats as space. A no-break space is a character to it.
_SPACE = " \t\r\n"
_SPACE_RUN = re.compile(f"[{_SPACE}]+")
# In a chapter saved as Windows-1252 but labelled UTF-8, the text extraction reads byte 0x97 as
# a dash, as meant, and lxml as a control character.
_WINDOWS_CHARS = {code: char for code in range(0x80, 0xA0) if (char := bytes([code]).decode("cp1252", "ignore"))}
_UNREAD_TAGS = frozenset({"script", "style", "template", "head", "rt", "rp"})


@dataclass(frozen=True)
class _TextNode:
    """One text node as crengine keeps it: ``path`` ends in ``text()`` or ``text()[n]``."""

    text: str
    path: str

    def pointer(self, index: int) -> str:
        """The KOReader pointer to ``index`` in the source text, spaces counted collapsed."""
        return f"{self.path}.{len(_SPACE_RUN.sub(' ', self.text[:index]))}"


def _text_nodes(mapper: BookFusionOffsetMapper) -> List[_TextNode]:
    """The chapter's text nodes in reading order, numbered the way crengine numbers them.

    crengine drops a node of nothing but spaces when it opens a block. Where text and
    blocks share a parent it also drops the ones before each stretch of text, and one
    after it. A comment is gone but the text on its two sides stays two nodes; a
    processing instruction counts as inline markup.
    """
    nodes: List[_TextNode] = []

    def is_block(part) -> bool:
        return not isinstance(part, str) and mapper._tag_name(part).lower() in _BLOCK_TAGS

    def is_space(part) -> bool:
        return isinstance(part, str) and not part.strip(_SPACE)

    def walk(element) -> None:
        if mapper._tag_name(element).lower() in _UNREAD_TAGS:
            return
        parts: list = []
        for part in (element.text, *chain.from_iterable((child, child.tail) for child in element)):
            if part in (None, "") or getattr(part, "tag", None) is etree.Comment:
                continue
            if parts or not is_space(part) or not is_block(element):
                parts.append(part)
        if any(map(is_block, parts)):
            stretches = [list(group) for _, group in groupby(parts, is_block)]
            parts = []
            for stretch in stretches:
                stretch = list(dropwhile(is_space, stretch))
                parts += stretch[:-1] if stretch and is_space(stretch[-1]) else stretch
        path = None
        ordinal = 0
        for part in parts:
            if isinstance(part, str):
                ordinal += 1
                path = path or f"/body/DocFragment[{mapper.docfragment_index}]/{mapper._element_path(element)}"
                nodes.append(_TextNode(part.translate(_WINDOWS_CHARS),
                                       f"{path}/text()" + (f"[{ordinal}]" if ordinal > 1 else "")))
            elif isinstance(part.tag, str):
                walk(part)

    walk(mapper.body)
    return nodes


def chapter_ranges(spine_index: int, content: bytes, item_text: str,
                   spans: List[Tuple[int, int]]) -> Optional[List[Optional[Tuple[str, str]]]]:
    """KOReader ``(pos0, pos1)`` for each half-open ``spans`` entry of one chapter.

    ``item_text`` is the chapter's slice of ``extract_text_and_map``'s text and
    ``spans`` are offsets into it. Both that text and the chapter's own text nodes
    hold the same visible characters in the same order, so the n-th visible
    character of one is the n-th of the other. None when they do not, since every
    pointer would then be a guess.
    """
    item_text = item_text.translate(_WINDOWS_CHARS)
    nodes = _text_nodes(BookFusionOffsetMapper(spine_index - 1, content))
    places = [(node, index) for node in nodes for index, char in enumerate(node.text) if _visible(char)]
    if "".join(node.text[index] for node, index in places) != "".join(filter(_visible, item_text)):
        return None
    rank = [0, *accumulate(map(_visible, item_text))]
    ranges: List[Optional[Tuple[str, str]]] = []
    for start, end in spans:
        first, last = rank[start], rank[end] - 1
        if last < first:
            ranges.append(None)
            continue
        opening, closing = places[first], places[last]
        ranges.append((opening[0].pointer(opening[1]), closing[0].pointer(closing[1] + 1)))
    return ranges


# Speech that is cut off ends in a dash and the closing quote, with no full stop for the
# sentence splitter to see. Its sentence numbers are stored, so the finer cut is made here.
_CUT_OFF = re.compile(r"(?:[—–]|--)[’']?[”\"]\s+(?=[“\"‘'(\[]*[A-Z])")
# A closing quote that a space keeps apart from the end of its own sentence: ".’ ”".
_LATE_QUOTE = re.compile(r"[”’]+(?=\s)")
_SENTENCE_END = re.compile(r"[.!?…][’'”\"]*\s*$")


def finer_clips(clips: List[SentenceClip], text: str, time_for_char) -> List[SentenceClip]:
    """One spine item's clips, cut where the reader sees a sentence end and the splitter does not.

    ``time_for_char`` gives the audio second of an offset into ``text``, or None.
    """
    finer: List[SentenceClip] = []
    for clip in clips:
        start, ts_start = clip.char_start, clip.ts_start
        late = _LATE_QUOTE.match(text, start, clip.char_end)
        before = finer[-1] if finer else None
        if (late and before and before.char_end <= start and not text[before.char_end:start].strip()
                and _SENTENCE_END.search(text, before.char_start, start)):
            # The quote belongs to the sentence before it.
            finer[-1] = replace(before, char_end=late.end())
            rest = text[late.end():clip.char_end]
            start = clip.char_end - len(rest.lstrip())
        for cut in _CUT_OFF.finditer(text, start, clip.char_end):
            ts = time_for_char(cut.end())
            if ts is None or not ts_start < ts < clip.ts_end:
                continue
            finer.append(replace(clip, char_start=start, char_end=cut.end(), ts_start=ts_start, ts_end=ts))
            start, ts_start = cut.end(), ts
        if start < clip.char_end:
            finer.append(replace(clip, char_start=start, ts_start=ts_start))
    return finer


def _visible(char: str) -> bool:
    return not char.isspace() and char != INLINE_TEXT_JOINER


@dataclass(frozen=True)
class FollowSentence:
    """One narrated sentence: audio seconds, KOReader range, and its visible length."""

    start: float
    end: float
    pos0: str
    pos1: str
    length: int


class FollowTimeline:
    """A book's narrated sentences in audio order."""

    def __init__(self, sentences: List[FollowSentence]) -> None:
        self._sentences = sorted(sentences, key=lambda sentence: sentence.start)
        self._starts = [sentence.start for sentence in self._sentences]

    def __len__(self) -> int:
        return len(self._sentences)

    def window(self, begin: float, end: float) -> List[FollowSentence]:
        """The sentences narrated between two moments, the one under way at ``begin`` included."""
        first = max(bisect_right(self._starts, begin) - 1, 0)
        return [s for s in self._sentences[first:bisect_left(self._starts, end)] if s.end > begin]

    def in_fragment(self, index: int) -> List[FollowSentence]:
        """The sentences of one of KOReader's DocFragments (a spine item, counted from 1)."""
        prefix = f"/body/DocFragment[{index}]/"
        return [s for s in self._sentences if s.pos0.startswith(prefix)]


def build_timeline(parser: "EbookParser", epub: Union[str, Path], alignment_service: "AlignmentService",
                   abs_id: str) -> Optional[FollowTimeline]:
    """The whole book's timeline, or None when the map was not made for this EPUB.

    Takes up to a few seconds, so callers keep the result.
    """
    built = build_sentence_clips(parser, epub, alignment_service, abs_id)
    if built is None:
        return None
    anchors = sorted((alignment_service._point_char(point), float(point["ts"]))
                     for point in alignment_service._get_alignment(abs_id) or [])
    anchor_chars = [char for char, _ in anchors]
    pace = _pace(anchors)
    by_item: Dict[int, List[SentenceClip]] = {}
    guessed = 0
    for clip in built.clips:
        if clip.ts_end > clip.ts_start and _anchored(clip, anchors, anchor_chars, pace):
            by_item.setdefault(clip.spine_index, []).append(clip)
        else:
            guessed += 1

    text, spine_map = parser.extract_text_and_map(epub)
    sentences: List[FollowSentence] = []
    unplaced = 0
    for item in spine_map:
        clips = by_item.get(item["spine_index"])
        if not clips:
            continue
        clips = finer_clips(clips, text, lambda char: alignment_service.get_time_for_char(abs_id, char)
                            if _sound(bisect_right(anchor_chars, char) - 1, anchors, pace) else None)
        spans = [(clip.char_start - item["start"], clip.char_end - item["start"]) for clip in clips]
        ranges = chapter_ranges(item["spine_index"], item["content"], text[item["start"]:item["end"]], spans)
        if ranges is None:
            unplaced += len(clips)
            continue
        for clip, place in zip(clips, ranges):
            if place is not None:
                length = sum(map(_visible, text[clip.char_start:clip.char_end]))
                sentences.append(FollowSentence(clip.ts_start, clip.ts_end, *place, length))
    logger.info(
        "🎧 Follow timeline for '%s': %d sentences, %d left out for loose timing, %d without a place in the EPUB",
        abs_id, len(sentences), guessed, unplaced,
    )
    return FollowTimeline(sentences)


def _pace(anchors: List[Tuple[int, float]]) -> float:
    """Characters of text per second of audio where the anchors are close, or 0 when none are."""
    close = [(b[0] - a[0], b[1] - a[1]) for a, b in zip(anchors, anchors[1:]) if 0 < b[1] - a[1] <= _MAX_ANCHOR_GAP_SECONDS]
    return sum(chars for chars, _ in close) / sum(seconds for _, seconds in close) if close else 0.0


def _anchored(clip: SentenceClip, anchors: List[Tuple[int, float]], anchor_chars: List[int], pace: float) -> bool:
    """Whether aligned words on both sides of the sentence pin its time down."""
    before = bisect_right(anchor_chars, clip.char_start) - 1
    after = bisect_left(anchor_chars, clip.char_end)
    if before < 0 or after >= len(anchors):
        return False
    # Only the unanchored stretches at its two ends are guesswork, not a long sentence itself.
    return all(_sound(left, anchors, pace) for left in {before, after - 1})


def _sound(left: int, anchors: List[Tuple[int, float]], pace: float) -> bool:
    """Whether times between anchor ``left`` and the next one can be trusted."""
    if not 0 <= left < len(anchors) - 1:
        return False
    gap = anchors[left + 1][1] - anchors[left][1]
    if 0 <= gap <= _MAX_ANCHOR_GAP_SECONDS:
        return True
    chars = anchors[left + 1][0] - anchors[left][0]
    return 0 < gap <= _MAX_WIDE_GAP_SECONDS and _USUAL_PACE[0] * pace <= chars / gap <= _USUAL_PACE[1] * pace
