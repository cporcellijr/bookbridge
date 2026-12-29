#!/usr/bin/env python3
"""Regression tests: Readium locators whose href is percent-encoded.

Live-measured against a real Audiobookshelf ebook item read in AudioBooth. The
reader stored:

    {"href":"Peter%20F.%20Hamilton%20-%20The%20Night's%20Dawn%20Trilogy%2003%20-%20The%20Naked%20God_split_016.htm",
     "locations":{"position":563,"progression":0.5955},"title":"Chapter 13", ...}

while the EPUB's spine lists the raw name with real spaces. Compared as-is the two
never matched, so the position fell through to the whole-book percentage
(``source=percent_fallback``). On that book the percentage landed 14,747 characters
(about eight pages) past the reader's real position.
"""

import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).parent.parent))

from src.sync_clients.sync_client_interface import LocatorResult
from src.sync_manager import SyncManager
from src.utils.ebook_utils import EbookParser, build_readium_locator, normalize_href

RAW = "Peter F. Hamilton - The Night's Dawn Trilogy 03 - The Naked God_split_016.htm"
ENCODED = "Peter%20F.%20Hamilton%20-%20The%20Night's%20Dawn%20Trilogy%2003%20-%20The%20Naked%20God_split_016.htm"


def _parser_with(full_text, spine_map):
    parser = EbookParser(books_dir=".")
    parser.resolve_book_path = lambda filename: "/fake/book.epub"
    parser.extract_text_and_map = lambda path: (full_text, spine_map)
    return parser


class TestNormalizeHref(unittest.TestCase):
    def test_decodes_percent_escapes(self):
        self.assertEqual(normalize_href(ENCODED), RAW)

    def test_plain_href_is_unchanged(self):
        self.assertEqual(normalize_href("OEBPS/c2.xhtml"), "OEBPS/c2.xhtml")

    def test_none_and_whitespace(self):
        self.assertEqual(normalize_href(None), "")
        self.assertEqual(normalize_href("  OEBPS/c2.xhtml \n"), "OEBPS/c2.xhtml")


class TestEncodedHrefResolution(unittest.TestCase):
    def setUp(self):
        self.full_text = ("A" * 100) + ("B" * 100) + ("C" * 100)
        self.spine = [
            {"start": 0, "end": 100, "char_len": 100, "spine_index": 1,
             "href": "intro.htm", "content": b"<html></html>"},
            {"start": 100, "end": 200, "char_len": 100, "spine_index": 2,
             "href": RAW, "content": b"<html></html>"},
            {"start": 200, "end": 300, "char_len": 100, "spine_index": 3,
             "href": "end.htm", "content": b"<html></html>"},
        ]
        self.parser = _parser_with(self.full_text, self.spine)

    def test_resolve_href_progression_matches_encoded_href(self):
        txt = self.parser.resolve_href_progression("book.epub", ENCODED, 0.5)
        self.assertEqual(txt, ("B" * 50) + ("C" * 100))

    def test_resolve_href_progression_matches_encoded_spine_entry(self):
        """Some EPUBs list the encoded name in the spine; the raw href must still match."""
        self.spine[1]["href"] = ENCODED
        txt = self.parser.resolve_href_progression("book.epub", RAW, 0.5)
        self.assertEqual(txt, ("B" * 50) + ("C" * 100))

    def test_resolve_locator_id_matches_encoded_href_or_spine_entry(self):
        self.spine[1]["content"] = b'<html><body><p id="anchor">' + b"B" * 100 + b'</p></body></html>'
        for locator_href, spine_href in ((ENCODED, RAW), (RAW, ENCODED)):
            with self.subTest(locator_href=locator_href):
                self.spine[1]["href"] = spine_href
                self.assertEqual(
                    self.parser.resolve_locator_id("book.epub", locator_href, "anchor"),
                    ("B" * 100) + ("C" * 100),
                )

    def test_sync_manager_offset_uses_the_chapter_not_the_percentage(self):
        fake_self = SimpleNamespace(
            ebook_parser=self.parser,
            _completion_threshold=lambda: 0.99,
        )
        offset, source = SyncManager._resolve_href_to_char_offset(
            fake_self, "book.epub", ENCODED, chapter_progress=0.5,
            pct=0.9, total_text_len=len(self.full_text),
        )
        self.assertEqual(source, "href_progression")
        self.assertEqual(offset, 150)


class TestWrittenHrefResolvesToItsOwnChapter(unittest.TestCase):
    """What build_readium_locator writes must lead back to the same chapter (#726)."""

    def _assert_chapters_resolve(self, names, href_for):
        full_text = "".join(chr(65 + i) * 100 for i in range(len(names)))
        spine = [
            {"start": i * 100, "end": (i + 1) * 100, "char_len": 100, "spine_index": i + 1,
             "href": name,
             "content": f'<html><body><p id="anchor">{chr(65 + i) * 100}</p></body></html>'.encode()}
            for i, name in enumerate(names)
        ]
        parser = _parser_with(full_text, spine)
        fake_self = SimpleNamespace(ebook_parser=parser, _completion_threshold=lambda: 0.99)
        for i, name in enumerate(names):
            href = href_for(name)
            with self.subTest(name=name, href=href):
                expected = full_text[i * 100:]
                self.assertEqual(parser.resolve_href_progression("book.epub", href, 0.0), expected)
                self.assertEqual(parser.resolve_locator_id("book.epub", href, "anchor"), expected)
                offset, _source = SyncManager._resolve_href_to_char_offset(
                    fake_self, "book.epub", href, chapter_progress=0.0)
                self.assertEqual(offset, i * 100)

    @staticmethod
    def _written(name):
        return json.loads(build_readium_locator(LocatorResult(
            percentage=0.5, href=name, chapter_progress=0.0)))["href"]

    def test_a_literal_percent_escape_is_not_confused_with_a_space(self):
        self._assert_chapters_resolve(
            ["OEBPS/a b.xhtml", "OEBPS/a%20b.xhtml", "OEBPS/100%.xhtml", "OEBPS/c#1.xhtml"],
            self._written)

    def test_an_already_decoded_href_with_a_literal_percent_escape_resolves(self):
        self._assert_chapters_resolve(["OEBPS/a%20b.xhtml", "OEBPS/c.xhtml"], lambda name: name)

    def test_an_exact_name_beats_an_earlier_partial_match(self):
        self._assert_chapters_resolve(["1.xhtml", "11.xhtml"], self._written)


if __name__ == "__main__":
    unittest.main()
