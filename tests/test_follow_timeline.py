"""Follow Mode's sentence timeline: KOReader ranges and which sentences are trusted."""
import re
from types import SimpleNamespace

import pytest

from src.services.follow_timeline import FollowSentence, FollowTimeline, build_timeline, chapter_ranges, finer_clips
from src.services.readalong_segments import SentenceClip
from tests.test_word_map_service import _parser, _write_epub, _xhtml


def _ranges(body, *sentences):
    """The KOReader ranges of ``sentences`` in a one-chapter book, with DocFragment left out."""
    content = _xhtml(body)
    text = " ".join(re.sub(r"<[^>]+>", " ", body).split())
    spans = [(text.index(s), text.index(s) + len(s)) for s in sentences]
    found = chapter_ranges(3, content, text, spans)
    return found and [tuple(p.replace("/body/DocFragment[3]", "") for p in pair) for pair in found]


# Each expectation was checked against KOReader's own engine (crengine, KOReader v2026.07.1).
@pytest.mark.parametrize("body, sentence, expected", [
    ("<p>One here. Two there.</p>", "Two there.", ("/body/p/text().10", "/body/p/text().20")),
    ("<p>One.</p><p>Two.</p>", "Two.", ("/body/p[2]/text().0", "/body/p[2]/text().4")),
    ("<p>\n   Spaced    out here. Then\n  this.</p>", "Then this.", ("/body/p/text().18", "/body/p/text().28")),
    ("<p> One.</p>\n<p><i>  Two.</i></p>", "Two.", ("/body/p[2]/i/text().1", "/body/p[2]/i/text().5")),
    ("<p>Say <i>it</i> loud. Go.</p>", "Say it loud.", ("/body/p/text().0", "/body/p/text()[2].6")),
    ("<p><b>All</b> <i>of it</i>. End.</p>", "All of it .", ("/body/p/b/text().0", "/body/p/text()[2].1")),
    ("<p>One <!-- a note --> two.</p>", "two.", ("/body/p/text()[2].1", "/body/p/text()[2].5")),
    ("<p> <!-- a note --> One two.</p>", "One two.", ("/body/p/text().1", "/body/p/text().9")),
    ("<p><!-- a note --> <i>One</i> two.</p>", "two.", ("/body/p/text().1", "/body/p/text().5")),
    ("<p>One<!-- a note --> <!-- another -->two.</p>", "two.", ("/body/p/text()[3].0", "/body/p/text()[3].4")),
    ('<p>One <?page n="1"?> <?page n="2"?> two.</p>', "two.", ("/body/p/text()[3].1", "/body/p/text()[3].5")),
    ("<div><p>One</p> <i>two</i> three.</div>", "three.", ("/body/div/text().1", "/body/div/text().7")),
    ("<div><i>One</i> <p>two</p> three.</div>", "three.", ("/body/div/text().1", "/body/div/text().7")),
    ("<div><i>One</i> <!-- a note --> <p>two</p> three.</div>", "three.",
     ("/body/div/text()[2].1", "/body/div/text()[2].7")),
    ("<div>One<!-- a note --> <p>two</p> three.</div>", "three.", ("/body/div/text()[2].1", "/body/div/text()[2].7")),
])
def test_ranges_are_the_ones_koreader_counts(body, sentence, expected):
    assert _ranges(body, sentence) == [expected]


def test_a_chapter_saved_in_the_windows_encoding_gets_its_ranges(tmp_path):
    epub = tmp_path / "books" / "old.epub"
    parser = _parser(tmp_path)
    _write_epub(epub, {"one": _xhtml("<p>One@two ~ three.</p>").replace(b"@", b"\x97").replace(b"~", b"\x85")})
    text, (chapter,) = parser.extract_text_and_map(epub)
    assert text == "One\u2014two \u2026 three."
    assert chapter_ranges(1, chapter["content"], text, [(text.index("three"), len(text))]) == [
        ("/body/DocFragment[1]/body/p/text().10", "/body/DocFragment[1]/body/p/text().16")]


def test_a_chapter_whose_text_differs_gets_no_ranges():
    assert chapter_ranges(1, _xhtml("<p>Another text.</p>"), "One text.", [(0, 9)]) is None


def _alignment(points, total_chars, segments=None):
    from src.services.alignment_service import AlignmentService
    database = SimpleNamespace(get_alignment_total_chars=lambda abs_id: total_chars,
                               get_alignment_method=lambda abs_id: "lexical")
    service = AlignmentService(database, None)
    service._get_alignment = lambda abs_id: points
    service._get_segments = lambda abs_id: segments
    return service


@pytest.fixture
def book(tmp_path):
    parser = _parser(tmp_path)
    path = tmp_path / "books" / "b.epub"
    sentences = [f"Sentence number {n} is right here." for n in range(10, 30)]
    _write_epub(path, {"one": _xhtml(f"<p>{' '.join(sentences[:10])}</p>"),
                       "two": _xhtml(f"<p>{' '.join(sentences[10:])}</p>")})
    text, _ = parser.extract_text_and_map(path)
    return SimpleNamespace(parser=parser, path=path, text=text,
                           at=lambda n: text.index(f"Sentence number {n} "))


def test_sentences_come_with_their_times_ranges_and_lengths(book):
    points = [{"char": book.at(n), "ts": float(n)} for n in range(10, 30)] + [{"char": len(book.text), "ts": 30.0}]
    timeline = build_timeline(book.parser, book.path, _alignment(points, len(book.text)), "b")
    assert len(timeline) == 20
    first, second = timeline.window(19.5, 20.5)
    assert (first.pos0, first.start) == ("/body/DocFragment[1]/body/p/text().306", 19.0)
    assert (second.pos0, second.start) == ("/body/DocFragment[2]/body/p/text().0", 20.0)
    assert second.length == len("Sentencenumber20isrighthere.")


@pytest.mark.parametrize("silence, kept", [
    (40.0, True),    # read out at the book's pace, as in a transcript that missed some words
    (100.0, False),  # audio that is not in the book
    (22.0, False),   # text that is not narrated
])
def test_sentences_between_far_apart_anchors_are_kept_where_the_text_is_read_at_the_books_pace(book, silence, kept):
    """Every sentence takes 8 seconds, and between 15 and 20 no word was aligned.

    Gardens of the Moon, aligned from a Whisper transcript, has a stretch like the first every few
    minutes: 3,161 of its 21,204 sentences. Left out, the reader stood still through each one."""
    points = [{"char": book.at(n), "ts": 8.0 * n} for n in range(10, 16)]
    points += [{"char": book.at(n), "ts": 120.0 + silence + 8.0 * (n - 20)} for n in range(20, 30)]
    points.append({"char": len(book.text), "ts": 200.0 + silence})
    starts = [s.start for s in build_timeline(book.parser, book.path, _alignment(points, len(book.text)), "b").window(0, 1000)]
    between = [start for start in starts if 120.0 <= start < 120.0 + silence]
    assert len(starts) - len(between) == 15 and len(between) == (5 if kept else 0)


@pytest.mark.parametrize("last_before, kept", [(12, True), (11, False)])
def test_no_pace_makes_up_for_anchors_more_than_five_minutes_apart(book, last_before, kept):
    """20 seconds a sentence: 300 seconds without an anchor, or 320."""
    points = [{"char": book.at(n), "ts": 20.0 * n} for n in (*range(10, last_before + 1), 27, 28, 29)]
    points.append({"char": len(book.text), "ts": 600.0})
    starts = [s.start for s in build_timeline(book.parser, book.path, _alignment(points, len(book.text)), "b").window(0, 1000)]
    assert any(20.0 * last_before < start < 540.0 for start in starts) == kept


def test_a_map_made_for_another_epub_gives_no_timeline(book):
    points = [{"char": 0, "ts": 0.0}, {"char": 9000, "ts": 100.0}]
    assert build_timeline(book.parser, book.path, _alignment(points, 9000), "b") is None


def test_chapters_narrated_out_of_order_are_found_at_their_own_time(book):
    split = book.at(20)
    points = [{"char": book.at(n), "ts": n + 90.0} for n in range(10, 20)] + [{"char": split - 1, "ts": 110.0}]
    points += [{"char": book.at(n), "ts": n - 20.0} for n in range(20, 30)] + [{"char": len(book.text), "ts": 10.0}]
    segments = [{"char_start": 0, "char_end": split - 1, "ts_start": 100.0, "ts_end": 110.0},
                {"char_start": split, "char_end": len(book.text), "ts_start": 0.0, "ts_end": 10.0}]
    timeline = build_timeline(book.parser, book.path, _alignment(points, len(book.text), segments), "b")
    assert timeline.window(0.5, 0.6)[0].pos0.startswith("/body/DocFragment[2]/")
    assert timeline.window(100.5, 100.6)[0].pos0.startswith("/body/DocFragment[1]/")


def test_the_window_holds_the_sentence_under_way_and_nothing_outside():
    timeline = FollowTimeline([FollowSentence(float(t), t + 0.9, "", "", 1) for t in range(100)])
    assert [s.start for s in timeline.window(10.5, 13.0)] == [10, 11, 12]
    assert [s.start for s in timeline.window(10.95, 12.0)] == [11]
    assert timeline.window(500, 800) == [] and FollowTimeline([]).window(0, 10) == []


def _clips(text, *pieces):
    """Clips for ``pieces`` of ``text`` in order, one second of audio per character."""
    clips, at = [], 0
    for index, piece in enumerate(pieces):
        start = text.index(piece, at)
        at = start + len(piece)
        clips.append(SentenceClip(f"s{index}", 1, "c.xhtml", start, at, float(start), float(at)))
    return clips


def test_speech_that_is_cut_off_ends_its_sentence():
    """Gardens of the Moon: no full stop, so the splitter took the speech and what followed as one."""
    text = "“Not even Tayschrenn—” She stopped, pursing her lips. He nodded."
    clips = _clips(text, "“Not even Tayschrenn—” She stopped, pursing her lips.", "He nodded.")

    finer = finer_clips(clips, text, float)

    assert [text[c.char_start:c.char_end].strip() for c in finer] == [
        "“Not even Tayschrenn—”", "She stopped, pursing her lips.", "He nodded."]
    assert [(c.ts_start, c.ts_end) for c in finer[:2]] == [(0.0, 23.0), (23.0, 53.0)]
    # The stored numbering is the splitter's: both halves keep the sentence they came from.
    assert [c.sentence_id for c in finer] == ["s0", "s0", "s1"]


@pytest.mark.parametrize("silence, sentences", [(3.0, 3), (100.0, 2), (340.0, 2)])
def test_speech_is_not_cut_off_at_a_moment_that_is_a_guess(tmp_path, silence, sentences):
    """Both ends of the sentence are pinned down, but audio that is not in the book lies inside it."""
    parser, path = _parser(tmp_path), tmp_path / "books" / "b.epub"
    text = "“Not even Tayschrenn—” She stopped, pursing her lips. He nodded."
    _write_epub(path, {"one": _xhtml(f"<p>{text}</p>")})
    text, _ = parser.extract_text_and_map(path)
    before, after = text.index("Tays"), text.index("pursing")
    points = [{"char": 0, "ts": 0.0}, {"char": before, "ts": before / 10}]
    points += [{"char": char, "ts": before / 10 + silence + (char - after) / 10} for char in (after, text.index("He"), len(text))]
    assert len(build_timeline(parser, path, _alignment(points, len(text)), "b")) == sentences


def test_a_dash_inside_speech_or_before_a_small_letter_cuts_nothing():
    text = "“Wait—” he said. “I—I mean it—” and then nothing."
    clips = _clips(text, "“Wait—” he said.", "“I—I mean it—” and then nothing.")
    assert finer_clips(clips, text, float) == clips
    # Without a time for the cut the sentence stays whole.
    text = "“No—” She left."
    assert finer_clips(_clips(text, text), text, lambda char: None) == _clips(text, text)


def test_a_closing_quote_set_apart_by_a_space_stays_with_its_sentence():
    text = "“He said ‘maybe.’ ” Dujek nodded."
    clips = _clips(text, "“He said ‘maybe.’", "” Dujek nodded.")

    finer = finer_clips(clips, text, float)

    assert [text[c.char_start:c.char_end] for c in finer] == ["“He said ‘maybe.’ ”", "Dujek nodded."]
    # A quote that opens a sentence in its own right is left where it is.
    text = "He left. ’Twas late."
    clips = _clips(text, "He left.", "’Twas late.")
    assert finer_clips(clips, text, float) == clips


def test_one_chapter_of_the_timeline_is_told_apart_by_its_number():
    timeline = FollowTimeline([FollowSentence(float(n), n + 0.5, f"/body/DocFragment[{n}]/body/p/text().0", "", 1)
                               for n in (1, 2, 12, 2)])
    assert [s.start for s in timeline.in_fragment(2)] == [2.0, 2.0]
    assert [s.start for s in timeline.in_fragment(1)] == [1.0]
