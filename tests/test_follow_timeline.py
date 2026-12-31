"""Follow Mode's sentence timeline: KOReader ranges and which sentences are trusted."""
import re
from types import SimpleNamespace

import pytest

from src.services.follow_timeline import FollowSentence, FollowTimeline, build_timeline, chapter_ranges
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


def test_sentences_the_map_only_guesses_at_are_left_out(book):
    """Between 15 and 20 no word was aligned for 40 seconds of audio."""
    points = [{"char": book.at(n), "ts": float(n)} for n in range(10, 16)]
    points += [{"char": book.at(n), "ts": 35.0 + n} for n in range(20, 30)] + [{"char": len(book.text), "ts": 65.0}]
    timeline = build_timeline(book.parser, book.path, _alignment(points, len(book.text)), "b")
    assert [s.start for s in timeline.window(0, 100)] == [10, 11, 12, 13, 14, *range(55, 65)]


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
