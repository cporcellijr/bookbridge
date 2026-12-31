"""Tests for the device word-map export (src/services/word_map_service.py).

The export's promise is that each CFI lands on the word its map point names, in
the EPUB the app actually renders. These tests check that end to end: they
resolve every exported CFI against the chapter parsed as XML with lxml (the way
a browser parses XHTML, not the html.parser BookBridge uses internally) and
compare the text found there with the word at the point's character offset.
"""
import os
import re
import tempfile
import zipfile
from bisect import bisect_right
from pathlib import Path
from types import SimpleNamespace
from typing import Dict, List
from unittest.mock import MagicMock, patch

from bs4 import BeautifulSoup
from lxml import etree

from src.services.word_map_service import (
    WORD_MAP_FORMAT_VERSION,
    SentenceIndex,
    WordMapService,
    build_word_map,
    build_xpath_word_map,
    text_node_cfi_path,
    word_map_etag,
)
from src.utils.ebook_utils import EbookParser

_XHTML_NS = "http://www.w3.org/1999/xhtml"

_CONTAINER_XML = (
    '<?xml version="1.0"?><container version="1.0" '
    'xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles>'
    '<rootfile full-path="OEBPS/content.opf" '
    'media-type="application/oebps-package+xml"/></rootfiles></container>'
)


def _parser(tmp: Path) -> EbookParser:
    books = tmp / "books"
    cache = tmp / "cache"
    books.mkdir(parents=True, exist_ok=True)
    cache.mkdir(parents=True, exist_ok=True)
    return EbookParser(books_dir=str(books), epub_cache_dir=str(cache))


def _write_epub(path: Path, items: Dict[str, bytes]) -> None:
    manifest = "".join(
        f'<item id="{iid}" href="{iid}.xhtml" media-type="application/xhtml+xml"/>' for iid in items
    )
    spine = "".join(f'<itemref idref="{iid}"/>' for iid in items)
    opf = (
        '<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" '
        'version="2.0" unique-identifier="id"><metadata '
        'xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>T</dc:title>'
        '<dc:identifier id="id">x</dc:identifier></metadata>'
        f'<manifest>{manifest}</manifest><spine>{spine}</spine></package>'
    )
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("mimetype", "application/epub+zip")
        z.writestr("META-INF/container.xml", _CONTAINER_XML)
        z.writestr("OEBPS/content.opf", opf)
        for item_id, content in items.items():
            z.writestr(f"OEBPS/{item_id}.xhtml", content)


def _xhtml(body: str) -> bytes:
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        f'<html xmlns="{_XHTML_NS}">\n<head><title>Chapter</title></head>\n'
        f'<body>{body}</body>\n</html>'
    ).encode("utf-8")


def _resolve_with_lxml(xhtml: bytes, path: str) -> str:
    """Follow an in-document CFI path the way a browser DOM would; return the text from there.

    Like a DOM offset, the character offset counts UTF-16 units.
    """
    steps_part, offset = path.rsplit(":", 1)
    steps = [int(s) for s in steps_part.strip("/").split("/")]
    node = etree.fromstring(xhtml)
    for step in steps[:-1]:
        assert step % 2 == 0, path
        node = list(node)[step // 2 - 1]
    text_step = steps[-1]
    assert text_step % 2 == 1, path
    children = list(node)
    chunk = node.text if text_step == 1 else children[(text_step - 1) // 2 - 1].tail
    return (chunk or "").encode("utf-16-le")[2 * int(offset):].decode("utf-16-le")


def _word_points(text: str, start_ts: float = 0.0) -> List[dict]:
    """One map point per word start, one second apart."""
    points, ts, previous = [], start_ts, " "
    for i, ch in enumerate(text):
        if not ch.isspace() and previous.isspace():
            points.append({"char": i, "ts": ts})
            ts += 1.0
        previous = ch
    return points


def test_text_node_path_counts_elements_and_text_chunks():
    soup = BeautifulSoup(
        "<html><head><title>x</title></head><body><p>Hello <em>brave</em> world</p></body></html>",
        "html.parser",
    )
    hello, brave, world = [s for s in soup.find_all(string=True) if s.parent.name in ("p", "em")]
    assert text_node_cfi_path(hello, 0) == "/4/2/1:0"
    assert text_node_cfi_path(brave, 2) == "/4/2/2/1:2"
    assert text_node_cfi_path(world, 1) == "/4/2/3:1"


def test_text_node_path_adds_earlier_strings_in_the_same_chunk():
    soup = BeautifulSoup("<html><body><p>one <!-- note --> two</p></body></html>", "html.parser")
    two = [s for s in soup.find_all(string=True) if "two" in s][0]
    # No <head>, so <body> is /2 and <p> is /2. "one " (4 characters) shares the
    # chunk; the comment is not text in a DOM.
    assert text_node_cfi_path(two, 1) == "/2/2/1:5"


def test_every_exported_point_lands_on_its_word():
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        parser = _parser(tmp)
        chapters = {
            "ch1": _xhtml(
                "<h1>One</h1>\n<p>It was a <em>bright</em> cold 🌞 day in April,</p>\n"
                "<p>and the clocks were <b>striking</b> thirteen.</p>"
            ),
            # The emoji is two UTF-16 units, so every later offset in its text chunk
            # is one more than its Python string index.
            "ch2": _xhtml("<div><p>Winston Smith, 📖 his chin nuzzled into his breast.</p></div>"),
        }
        epub_path = tmp / "books" / "book.epub"
        _write_epub(epub_path, chapters)

        text, _ = parser.extract_text_and_map(str(epub_path))
        points = _word_points(text)
        exported = build_word_map(parser, str(epub_path), points)

        assert exported["skipped"] == 0
        assert [c["href"] for c in exported["chapters"]] == ["OEBPS/ch1.xhtml", "OEBPS/ch2.xhtml"]
        assert [c["spine_step"] for c in exported["chapters"]] == [
            c["spine_index"] * 2 for c in exported["chapters"]
        ]
        assert len(exported["points"]) == len(points)

        hrefs = {"OEBPS/ch1.xhtml": chapters["ch1"], "OEBPS/ch2.xhtml": chapters["ch2"]}
        for (ts, chapter, path), point in zip(exported["points"], points):
            word = text[point["char"]:].split()[0]
            found = _resolve_with_lxml(hrefs[exported["chapters"][chapter]["href"]], path)
            assert found.startswith(word.rstrip(",.")), (word, path, found)
            assert ts == point["ts"]


def test_points_come_out_in_audio_order_and_gaps_snap_forward():
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        parser = _parser(tmp)
        chapter = _xhtml("<p>alpha beta</p><p>gamma</p>")
        epub_path = tmp / "books" / "book.epub"
        _write_epub(epub_path, {"ch1": chapter})
        text, _ = parser.extract_text_and_map(str(epub_path))
        gap = text.index("beta") + len("beta")  # the joining space before "gamma"

        exported = build_word_map(parser, str(epub_path), [
            {"char": gap, "ts": 5.0},
            {"char": 0, "ts": 1.0},
        ])

        assert [p[0] for p in exported["points"]] == [1.0, 5.0]
        assert _resolve_with_lxml(chapter, exported["points"][1][2]).startswith("gamma")


def test_service_reports_progress_before_a_map_exists_and_caches_after():
    book = SimpleNamespace(abs_id="abs-1", status="forging", audio_duration=120.0)

    db = MagicMock()
    db.get_alignment_meta.return_value = None
    db.get_latest_job.return_value = SimpleNamespace(progress=0.42, stage="aligning", last_error=None)
    service = WordMapService(db, MagicMock(), MagicMock())

    status, body = service.get_word_map(book, "book.epub")
    assert status == 202
    assert body == {"status": "not_ready", "book_status": "forging", "progress": 0.42, "stage": "aligning"}

    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        parser = _parser(tmp)
        epub_path = tmp / "books" / "book.epub"
        _write_epub(epub_path, {"ch1": _xhtml("<p>alpha beta</p>")})
        alignment = MagicMock()
        alignment._get_alignment.return_value = [{"char": 0, "ts": 0.0}, {"char": 6, "ts": 0.5}]
        db.get_alignment_meta.return_value = {"last_updated": None, "align_method": "lexical", "quality_score": 0.9}
        service = WordMapService(db, alignment, parser)

        status, body = service.get_word_map(book, str(epub_path))
        assert status == 200
        assert body["status"] == "ready"
        assert body["duration"] == 120.0
        assert len(body["epub"]["sha256"]) == 64
        assert len(body["points"]) == 2

        service.get_word_map(book, str(epub_path))
        assert alignment._get_alignment.call_count == 1  # second call served from cache
        assert word_map_etag(body) == word_map_etag(dict(body))

        # Grimmory-audio books often have no duration on record: report the last
        # matched word's time rather than 0.
        unknown = SimpleNamespace(abs_id="abs-2", status="active", audio_duration=None, duration=0.0)
        status, body = service.get_word_map(unknown, str(epub_path))
        assert status == 200
        assert body["duration"] == 0.5


def test_offsets_count_utf16_units_like_a_browser():
    soup = BeautifulSoup("<html><body><p>a😀 b <!-- c --> two</p></body></html>", "html.parser")
    first, two = [s for s in soup.find_all(string=True) if s.parent.name == "p" and "c" != s.strip()][:2]
    # "a😀 " is 3 characters in Python but 4 UTF-16 units, so "b" sits at 4.
    assert text_node_cfi_path(first, 3) == "/2/2/1:4"
    # "two" follows "a😀 b " (6 units) in the same chunk, plus its own leading space.
    assert text_node_cfi_path(two, 1) == "/2/2/1:7"


def test_each_text_node_path_is_computed_once():
    import src.services.word_map_service as word_map_service

    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        parser = _parser(tmp)
        epub_path = tmp / "books" / "book.epub"
        _write_epub(epub_path, {"ch1": _xhtml("<p>one two three four</p><p>five six seven</p>")})
        text, _ = parser.extract_text_and_map(str(epub_path))
        points = _word_points(text)

        with patch.object(word_map_service, "_text_chunk_base", wraps=word_map_service._text_chunk_base) as base:
            exported = build_word_map(parser, str(epub_path), points)

        assert len(exported["points"]) == 7
        assert base.call_count == 2  # one per paragraph's text node, not one per word


def _ready_service(parser, alignment_points):
    db = MagicMock()
    db.get_alignment_meta.return_value = {"last_updated": None, "align_method": "ctc", "quality_score": 1.0}
    alignment = MagicMock()
    alignment._get_alignment.return_value = alignment_points
    return WordMapService(db, alignment, parser), db


def test_a_missing_epub_answers_409_instead_of_raising():
    with tempfile.TemporaryDirectory() as tmp_str:
        service, _db = _ready_service(_parser(Path(tmp_str)), [{"char": 0, "ts": 0.0}])

        status, body = service.get_word_map(SimpleNamespace(abs_id="abs-gone", status="active"), "gone.epub")

        assert status == 409
        assert body["status"] == "unsupported"


def test_an_unreadable_epub_is_not_served_as_an_empty_ready_map():
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        parser = _parser(tmp)
        epub_path = tmp / "books" / "broken.epub"
        epub_path.write_bytes(b"not a zip file")
        service, _db = _ready_service(parser, [{"char": 0, "ts": 0.0}])

        status, body = service.get_word_map(SimpleNamespace(abs_id="abs-broken", status="active"), str(epub_path))

        assert status == 409
        assert body["status"] == "unsupported"


def test_an_ebook_only_book_answers_no_audio_instead_of_not_ready():
    service, db = _ready_service(MagicMock(), [])
    db.get_alignment_meta.return_value = None
    book = SimpleNamespace(abs_id="abs-ebook", status="active", sync_mode="ebook_only")

    status, body = service.get_word_map(book, "book.epub")

    assert status == 409
    assert body["status"] == "no_audio"


def test_a_slow_build_for_one_book_does_not_block_another_book():
    """Pre-release review #5: builds ran under one service-wide lock, serializing every reader."""
    import threading
    from unittest.mock import patch

    from src.services import word_map_service

    release_a = threading.Event()
    a_started = threading.Event()

    def fake_build(parser, epub_filename, map_points):
        if epub_filename == "a.epub":
            a_started.set()
            assert release_a.wait(10)
        return {"chapters": [], "points": [[0.0, 0, "/6/2!/4/2/1:0"]], "skipped": 0}

    db = MagicMock()
    db.get_alignment_meta.return_value = {"last_updated": None, "align_method": "ctc", "quality_score": 1.0}
    parser = MagicMock()
    parser.resolve_book_path.return_value = None
    service = WordMapService(db, MagicMock(), parser)
    book_a = SimpleNamespace(abs_id="abs-a", status="active", duration=10.0)
    book_b = SimpleNamespace(abs_id="abs-b", status="active", duration=10.0)
    results = {}
    with patch.object(word_map_service, "build_word_map", side_effect=fake_build):
        slow = threading.Thread(target=lambda: results.setdefault("a", service.get_word_map(book_a, "a.epub")))
        slow.start()
        try:
            assert a_started.wait(5)
            fast = threading.Thread(target=lambda: results.setdefault("b", service.get_word_map(book_b, "b.epub")))
            fast.start()
            fast.join(2)
            b_done = not fast.is_alive()
        finally:
            release_a.set()
            slow.join(10)
            fast.join(10)
    assert b_done, "book B's word map waited for book A's build"
    assert results["a"][0] == 200 and results["b"][0] == 200
    assert service._build_locks == {}


def test_xpath_locator_matches_one_position_at_a_time():
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        parser = _parser(tmp)
        chapters = {
            "ch1": _xhtml(
                "<h1>One</h1>\n<p>It was a <em>bright</em> cold day in April,</p>\n"
                "<p>and the clocks were <b>striking</b> thirteen.</p>"
            ),
            # The same sentence twice: the anchor search has to pick the right one.
            "ch2": _xhtml("<div><p>Winston Smith.</p><p>Winston Smith.</p><p>His chin nuzzled.</p></div>"),
        }
        epub_path = tmp / "books" / "book.epub"
        _write_epub(epub_path, chapters)

        text, _ = parser.extract_text_and_map(str(epub_path))
        points = _word_points(text)
        # One call per position, each with its own parse, outside any batch.
        expected = [
            parser._compute_xpath_at_position(str(epub_path), p["char"], word_level=True, inline_words=True)
            for p in points
        ]
        assert all(expected)
        # Outside inline markup that is exactly what the KoSync writer sends.
        writer = [parser.get_perfect_ko_xpath(str(epub_path), p["char"], word_level=True) for p in points]
        plain = [i for i, xpath in enumerate(expected) if "/em/" not in xpath and "/b/" not in xpath]
        assert plain and all(expected[i] == writer[i] for i in plain)

        exported = build_xpath_word_map(parser, str(epub_path), points)

        assert exported["skipped"] == 0
        assert [c["href"] for c in exported["chapters"]] == ["OEBPS/ch1.xhtml", "OEBPS/ch2.xhtml"]
        assert [xpath for _ts, _chapter, xpath in exported["points"]] == expected
        assert exported["points"][0][2].startswith("/body/DocFragment[")
        assert [ts for ts, _chapter, _xpath in exported["points"]] == [p["ts"] for p in points]
        # The chapter parses are dropped when the batch ends.
        assert getattr(parser._xpath_batch_local, "cache", None) is None


def test_xpath_batch_parses_each_chapter_once():
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        parser = _parser(tmp)
        epub_path = tmp / "books" / "book.epub"
        _write_epub(epub_path, {"ch1": _xhtml("<p>alpha beta gamma delta</p>"), "ch2": _xhtml("<p>epsilon zeta</p>")})
        text, _ = parser.extract_text_and_map(str(epub_path))

        with patch("src.utils.ebook_utils.content_string_nodes",
                   wraps=__import__("src.utils.ebook_utils", fromlist=["x"]).content_string_nodes) as walk:
            build_xpath_word_map(parser, str(epub_path), _word_points(text))
        assert walk.call_count == 2  # six words, two chapters


def test_service_keeps_cfi_and_xpath_maps_apart():
    book = SimpleNamespace(abs_id="abs-1", status="active", audio_duration=120.0)
    db = MagicMock()
    db.get_alignment_meta.return_value = {"last_updated": None, "align_method": "lexical", "quality_score": 0.9}
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        parser = _parser(tmp)
        epub_path = tmp / "books" / "book.epub"
        _write_epub(epub_path, {"ch1": _xhtml("<p>alpha beta</p>")})
        alignment = MagicMock()
        alignment._get_alignment.return_value = [{"char": 0, "ts": 0.0}, {"char": 6, "ts": 0.5}]
        service = WordMapService(db, alignment, parser)

        status, cfi = service.get_word_map(book, str(epub_path))
        assert status == 200 and "locator" not in cfi

        status, xpath = service.get_word_map(book, str(epub_path), locator="xpath")
        assert status == 200
        assert xpath["locator"] == "xpath"
        assert [p[2] for p in xpath["points"]] == [
            parser.get_perfect_ko_xpath(str(epub_path), 0, word_level=True),
            parser.get_perfect_ko_xpath(str(epub_path), 6, word_level=True),
        ]
        assert xpath["points"][1][2].endswith("/p/text().6")
        assert [p[2] for p in cfi["points"]] != [p[2] for p in xpath["points"]]
        assert word_map_etag(cfi) != word_map_etag(xpath)

        # Each is cached under its own key; asking again builds nothing.
        service.get_word_map(book, str(epub_path), locator="xpath")
        service.get_word_map(book, str(epub_path))
        assert alignment._get_alignment.call_count == 2

        status, body = service.get_word_map(book, str(epub_path), locator="smil")
        assert status == 400 and body["status"] == "bad_locator"


def test_xpath_locator_points_inside_inline_markup():
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        parser = _parser(tmp)
        epub_path = tmp / "books" / "book.epub"
        _write_epub(epub_path, {"ch1": _xhtml(
            "<p>What a waste! she cursed. <em>No, not like this!</em></p>"
            "<p>Plain <span>one <i>deep thought</i></span> and <em>first</em> or <em>second</em> end.</p>"
        )})
        text, _ = parser.extract_text_and_map(str(epub_path))
        exported = build_xpath_word_map(parser, str(epub_path), _word_points(text))
        by_word = {text[p["char"]:].split()[0]: xpath
                   for p, (_ts, _chapter, xpath) in zip(_word_points(text), exported["points"])}

        assert exported["skipped"] == 0
        assert len(exported["points"]) == len(_word_points(text))
        # The italic sentence starts at its own first character, not at the paragraph's.
        assert by_word["No,"].endswith("/p[1]/em/text().0")
        assert by_word["like"].endswith("/p[1]/em/text().8")
        assert by_word["deep"].endswith("/p[2]/span/i/text().0")
        assert by_word["thought"].endswith("/p[2]/span/i/text().5")
        assert by_word["first"].endswith("/p[2]/em[1]/text().0")
        assert by_word["second"].endswith("/p[2]/em[2]/text().0")
        # The KoSync writer is unchanged: it still answers with the block start there.
        char = text.index("No, not")
        assert parser.get_perfect_ko_xpath(str(epub_path), char, word_level=True).endswith("/p[1]/text().0")


def test_xpath_locator_leaves_out_a_word_that_would_step_back_to_its_block_start():
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        parser = _parser(tmp)
        epub_path = tmp / "books" / "book.epub"
        # Ruby text is not given an inline path, so its word can only be placed at the block start.
        _write_epub(epub_path, {"ch1": _xhtml("<p>alpha beta <ruby>gamma<rt>g</rt></ruby> delta</p>")})
        text, _ = parser.extract_text_and_map(str(epub_path))
        points = _word_points(text)
        exported = build_xpath_word_map(parser, str(epub_path), points)

        offsets = [xpath for _ts, _chapter, xpath in exported["points"]]
        assert exported["skipped"] >= 1
        assert len(exported["points"]) + exported["skipped"] == len(points)
        # Nothing after "beta" goes back to the start of the paragraph.
        beta = next(i for i, xpath in enumerate(offsets) if xpath.endswith("/p/text().6"))
        assert not any(xpath.endswith("/p/text().0") or xpath.endswith("/p.0") for xpath in offsets[beta + 1:])


def test_xpath_locator_keeps_a_word_that_starts_a_later_text_node():
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        parser = _parser(tmp)
        epub_path = tmp / "books" / "book.epub"
        # "delta" opens the paragraph's second text node: offset 0, but not the block start.
        _write_epub(epub_path, {"ch1": _xhtml("<p>alpha beta<br/>delta epsilon</p>")})
        text, _ = parser.extract_text_and_map(str(epub_path))
        points = _word_points(text)
        exported = build_xpath_word_map(parser, str(epub_path), points)

        assert exported["skipped"] == 0
        assert len(exported["points"]) == len(points)
        assert exported["points"][2][2].endswith("/p/text()[2].0")


def test_xpath_batch_keeps_only_the_last_few_chapters():
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        parser = _parser(tmp)
        epub_path = tmp / "books" / "book.epub"
        _write_epub(epub_path, {"ch%d" % n: _xhtml("<p>word%d other%d</p>" % (n, n)) for n in range(1, 8)})
        text, _ = parser.extract_text_and_map(str(epub_path))
        sizes = []
        real = parser._trim_xpath_batch

        def watch(cache):
            real(cache)
            sizes.append(len(cache))

        with patch.object(parser, "_trim_xpath_batch", side_effect=watch):
            xpaths = parser.get_ko_xpaths(str(epub_path), [p["char"] for p in _word_points(text)])
        assert all(xpaths)
        assert max(sizes) <= parser._XPATH_BATCH_CHAPTERS * 2


def test_service_builds_the_xpath_map_in_the_background_when_asked():
    import time as _time

    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        parser = _parser(tmp)
        epub_path = tmp / "books" / "book.epub"
        _write_epub(epub_path, {"ch1": _xhtml("<p>alpha beta</p>")})
        book = SimpleNamespace(abs_id="abs-1", status="active", audio_duration=120.0)
        db = MagicMock()
        db.get_alignment_meta.return_value = {"last_updated": None, "align_method": "lexical", "quality_score": 0.9}
        alignment = MagicMock()
        alignment._get_alignment.return_value = [{"char": 0, "ts": 0.0}, {"char": 6, "ts": 0.5}]
        service = WordMapService(db, alignment, parser)

        status, body = service.get_word_map(book, str(epub_path), locator="xpath", background=True)
        assert status == 202 and body["status"] == "building" and body["retry_after"] > 0
        for _ in range(100):
            status, body = service.get_word_map(book, str(epub_path), locator="xpath", background=True)
            if status == 200:
                break
            _time.sleep(0.05)
        assert status == 200 and body["locator"] == "xpath"


# ---- sentence positions

_SENTENCE_CHAPTERS = {
    "ch1": _xhtml(
        "<h1>One</h1>\n<p>It was a bright cold day in April. The clocks were striking thirteen. "
        "<em>Winston Smith slipped quickly through the glass doors.</em> Nobody saw him go in at all.</p>"
    ),
    "ch2": _xhtml("<p>The hallway smelt of boiled cabbage. At one end a poster had been tacked up.</p>"),
}


def _sentence_fixture(tmp: Path):
    parser = _parser(tmp)
    epub_path = tmp / "books" / "book.epub"
    _write_epub(epub_path, _SENTENCE_CHAPTERS)
    text, _ = parser.extract_text_and_map(str(epub_path))
    # one map point per word, a quarter of a second apart
    points = [{"char": m.start(), "ts": round(0.25 * i, 2)} for i, m in enumerate(re.finditer(r"\S+", text))]
    return parser, epub_path, text, points


def _time_lookup(points):
    """char -> seconds, the way a word-level map answers: the word at or before it."""
    chars = [p["char"] for p in points]

    def lookup(char):
        i = max(0, bisect_right(chars, char) - 1)
        return points[i]["ts"]
    return lookup


def test_sentence_index_uses_the_read_along_sentences():
    from src.services.readalong_segments import split_sentences
    from src.utils.ebook_dom_map import block_break_offsets

    with tempfile.TemporaryDirectory() as tmp_str:
        parser, epub_path, text, points = _sentence_fixture(Path(tmp_str))
        index = SentenceIndex(parser, str(epub_path), _time_lookup(points))

        _text, spine_map = parser.extract_text_and_map(str(epub_path))
        expected = []
        for entry in spine_map:
            item = text[entry["start"]:entry["end"]]
            expected += [entry["start"] + a for a, _b in split_sentences(item, block_break_offsets(entry["content"], item))]
        assert [char for _ts, char in index._narrated] == expected

        starts = [text[c:c + 12] for c in expected]
        assert starts[0].startswith("One")                 # the heading is a sentence of its own
        assert any(s.startswith("The clocks") for s in starts)
        assert any(s.startswith("Winston Smit") for s in starts)
        assert any(s.startswith("At one end") for s in starts)
        # a sentence starts on a word, so its time is that word's
        by_char = {p["char"]: p["ts"] for p in points}
        assert all(ts == by_char[char] for ts, char in index._narrated if char in by_char)


def test_sentence_window_gives_word_positions_in_reading_order():
    with tempfile.TemporaryDirectory() as tmp_str:
        parser, epub_path, text, points = _sentence_fixture(Path(tmp_str))
        index = SentenceIndex(parser, str(epub_path), _time_lookup(points))

        whole = index.window(parser, 0.0, 1000.0)
        assert len(whole) == len(index) >= 6
        assert [ts for ts, _ in whole] == sorted(ts for ts, _ in whole)
        assert all(xpath.startswith("/body/DocFragment[") for _, xpath in whole)
        # the italic sentence has a position of its own, inside the inline element
        assert any("/em/" in xpath for _, xpath in whole)
        # and so has the one after it, in the paragraph's second text node
        assert any("/text()[2]." in xpath for _, xpath in whole)
        # each is what a single uncached call gives
        chars = {ts: char for ts, char in index._narrated}
        for ts, xpath in whole:
            assert xpath == parser._compute_xpath_at_position(
                str(epub_path), chars[ts], word_level=True, inline_words=True)

        # a stretch in the middle: the sentence being narrated at its start, through the first after its end
        t = whole[2][0]
        part = index.window(parser, t + 0.1, t + 0.2)
        assert part[0] == whole[2]
        assert part[-1] == whole[3]


def test_sentence_after_inline_markup_is_not_dropped():
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        parser = _parser(tmp)
        epub_path = tmp / "books" / "book.epub"
        _write_epub(epub_path, {"ch1": _xhtml("<p>One two. Three <em>x</em> four. Eight nine.</p>")})
        text, _ = parser.extract_text_and_map(str(epub_path))
        points = [{"char": m.start(), "ts": float(i)} for i, m in enumerate(re.finditer(r"\S+", text))]
        index = SentenceIndex(parser, str(epub_path), _time_lookup(points))

        whole = index.window(parser, 0.0, 100.0)
        # "Eight" is at offset 7 of the paragraph's second text node: later on the page than
        # offset 9 of the first, where the sentence before it starts
        assert [xpath.rsplit("/body/", 1)[1] for _ts, xpath in whole] == [
            "p/text().0", "p/text().9", "p/text()[2].7"]


def test_sentences_follow_the_narration_when_it_is_out_of_reading_order():
    """A segmented map: the second chapter is narrated before the first."""
    with tempfile.TemporaryDirectory() as tmp_str:
        parser, epub_path, text, points = _sentence_fixture(Path(tmp_str))
        _text, spine_map = parser.extract_text_and_map(str(epub_path))
        second = spine_map[1]["start"]
        lookup = _time_lookup(points)
        index = SentenceIndex(parser, str(epub_path),
                              lambda char: lookup(char) + (0.0 if char >= second else 1000.0))

        whole = index.window(parser, 0.0, 5000.0)
        assert len(whole) == len(index)
        assert [ts for ts, _ in whole] == sorted(ts for ts, _ in whole)
        assert "DocFragment[2]" in whole[0][1] and "DocFragment[1]" in whole[-1][1]
        # a sentence the map cannot time is left out, not guessed
        index = SentenceIndex(parser, str(epub_path), lambda char: None if char >= second else lookup(char))
        assert all("DocFragment[1]" in xpath for _ts, xpath in index.window(parser, 0.0, 5000.0))


def test_service_sentences_answers_like_the_word_map():
    book = SimpleNamespace(abs_id="abs-1", status="active", audio_duration=120.0)
    db = MagicMock()
    db.get_alignment_meta.return_value = {"last_updated": None, "align_method": "lexical", "quality_score": 0.9}
    with tempfile.TemporaryDirectory() as tmp_str:
        parser, epub_path, _text, points = _sentence_fixture(Path(tmp_str))
        alignment = MagicMock()
        lookup = _time_lookup(points)
        alignment.get_time_for_char.side_effect = lambda abs_id, char: lookup(char)
        service = WordMapService(db, alignment, parser)

        status, body = service.get_sentences(book, str(epub_path), 0.0, 5.0)
        assert status == 200
        assert body["locator"] == "xpath" and body["points"]
        assert body["points"][0][0] == 0.0
        assert body["format"] == WORD_MAP_FORMAT_VERSION
        assert body["epub"]["filename"] == "book.epub" and len(body["epub"]["sha256"]) == 64

        timed = alignment.get_time_for_char.call_count
        service.get_sentences(book, str(epub_path), 5.0, 10.0)
        assert alignment.get_time_for_char.call_count == timed   # the index is kept

        # the EPUB rewritten in place (a metadata edit): indexed afresh
        os.utime(epub_path, ns=(1, 1))
        service.get_sentences(book, str(epub_path), 5.0, 10.0)
        assert alignment.get_time_for_char.call_count == 2 * timed

        status, body = service.get_sentences(book, str(epub_path), 10.0, 5.0)
        assert status == 400 and body["status"] == "bad_range"
        status, body = service.get_sentences(book, None, 0.0, 5.0)
        assert status == 409 and body["status"] == "no_ebook"
        db.get_alignment_meta.return_value = None
        db.get_latest_job.return_value = None
        status, body = service.get_sentences(book, str(epub_path), 0.0, 5.0)
        assert status == 202 and body["status"] == "not_ready"
