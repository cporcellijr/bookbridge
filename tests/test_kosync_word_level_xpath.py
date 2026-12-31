"""Word-level KOReader XPointers (KOSYNC_WORD_LEVEL_XPATH).

The builder adds a character offset inside a block's own first text node; the
KoSync writer accepts it only inside the validated block anchor and only when it
round-trips close to the target.
"""
import os
import unittest
import zipfile
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from lxml import html

from src.sync_clients.kosync_sync_client import KoSyncSyncClient
from src.sync_clients.sync_client_interface import LocatorResult, UpdateProgressRequest
from src.utils.ebook_utils import EbookParser


def _paragraphs(body_inner):
    tree = html.fromstring(f"<html><body>{body_inner}</body></html>")
    return tree.find(".//body").findall("p")


class TestBuildWordOffsetXPath(unittest.TestCase):
    def setUp(self):
        self.parser = EbookParser(books_dir=".")

    def test_offset_snaps_back_to_word_start(self):
        p = _paragraphs("<p>Alpha beta gamma delta</p>")[0]
        # offset 13 is inside "gamma" (starts at 11)
        xp = self.parser._build_word_offset_xpath(p, p, False, p.text, 13, 4)
        self.assertEqual(xp, "/body/DocFragment[4]/body/p/text().11")

    def test_whitespace_runs_are_counted_collapsed(self):
        p = _paragraphs("<p>\n  Alpha\n   beta    gamma</p>")[0]
        stripped = p.text.strip()
        xp = self.parser._build_word_offset_xpath(p, p, False, p.text, stripped.index("gamma"), 4)
        self.assertEqual(xp, "/body/DocFragment[4]/body/p/text().11")

    def test_paragraph_start_defers_to_existing_builder(self):
        p = _paragraphs("<p>Alpha beta gamma</p>")[0]
        self.assertIsNone(self.parser._build_word_offset_xpath(p, p, False, p.text, 3, 4))

    def test_tail_text_uses_indexed_text_node(self):
        p = _paragraphs("<p>Before <i>italic</i> after the span words</p>")[0]
        i = p.find("i")
        xp = self.parser._build_word_offset_xpath(p, i, True, i.tail, len("after the "), 4)
        self.assertEqual(xp, "/body/DocFragment[4]/body/p/text()[2].11")

    def test_non_anchor_owner_falls_back(self):
        p = _paragraphs("<p>Before <span>inside the span text</span> after</p>")[0]
        span = p.find("span")
        self.assertIsNone(
            self.parser._build_word_offset_xpath(span, span, False, span.text, 7, 4))

    def test_through_inline_names_the_inline_elements(self):
        p = _paragraphs("<p>Before <span>inside the span text</span> after</p>")[0]
        span = p.find("span")
        xp = self.parser._build_word_offset_xpath(span, span, False, span.text, 7, 4, through_inline=True)
        self.assertEqual(xp, "/body/DocFragment[4]/body/p/span/text().7")
        # The first word of the inline element is its own position, not the block's.
        start = self.parser._build_word_offset_xpath(span, span, False, span.text, 0, 4, through_inline=True)
        self.assertEqual(start, "/body/DocFragment[4]/body/p/span/text().0")

    def test_through_inline_indexes_repeated_and_nested_elements(self):
        p = _paragraphs("<p>a <em>one</em> b <em>two words</em> c <span>x <i>deep</i></span></p>")[0]
        second = p.findall("em")[1]
        xp = self.parser._build_word_offset_xpath(second, second, False, second.text, 4, 4, through_inline=True)
        self.assertEqual(xp, "/body/DocFragment[4]/body/p/em[2]/text().4")
        deep = p.find("span").find("i")
        xp = self.parser._build_word_offset_xpath(deep, deep, False, deep.text, 0, 4, through_inline=True)
        self.assertEqual(xp, "/body/DocFragment[4]/body/p/span/i/text().0")

    def test_through_inline_does_not_enter_ruby(self):
        p = _paragraphs("<p>Before <ruby>base<rt>note</rt></ruby> after</p>")[0]
        ruby = p.find("ruby")
        self.assertIsNone(
            self.parser._build_word_offset_xpath(ruby, ruby, False, ruby.text, 0, 4, through_inline=True))


class TestKoSyncWordLevelRefinement(unittest.TestCase):
    BLOCK = "/body/DocFragment[11]/body/div/p[10].0"

    def _client(self, word_xpath, resolved):
        """resolved: where the parser resolves the word pointer back to."""
        parser = MagicMock()
        parser.get_perfect_ko_xpath.return_value = word_xpath
        parser.resolve_xpath_to_index.return_value = resolved
        client = KoSyncSyncClient.__new__(KoSyncSyncClient)
        client.ebook_parser = parser
        return client

    def _refine(self, client, match_index=5000):
        locator = SimpleNamespace(match_index=match_index, percentage=0.5)
        return client._word_level_xpath("book.epub", locator, 0.5, self.BLOCK)

    def test_accepts_offset_inside_the_same_block(self):
        word = "/body/DocFragment[11]/body/div/p[10]/text().1104"
        client = self._client(word, 4996)
        self.assertEqual(self._refine(client), word)
        client.ebook_parser.get_perfect_ko_xpath.assert_called_once_with("book.epub", 5000, word_level=True)

    def test_rejects_pointer_in_a_different_block(self):
        word = "/body/DocFragment[11]/body/div/p[11]/text().40"
        self.assertIsNone(self._refine(self._client(word, 5000)))

    def test_rejects_indexed_text_nodes(self):
        word = "/body/DocFragment[11]/body/div/p[10]/text()[2].40"
        self.assertIsNone(self._refine(self._client(word, 5000)))

    def test_rejects_pointer_that_does_not_round_trip(self):
        word = "/body/DocFragment[11]/body/div/p[10]/text().1104"
        self.assertIsNone(self._refine(self._client(word, 5000 + 200)))
        self.assertIsNone(self._refine(self._client(word, None)))

    def test_rejects_offset_zero(self):
        word = "/body/DocFragment[11]/body/div/p[10]/text().0"
        self.assertIsNone(self._refine(self._client(word, 5000)))


class TestWordLevelSetting(unittest.TestCase):
    BLOCK = "/body/DocFragment[4]/body/p[1].0"
    WORD = "/body/DocFragment[4]/body/p[1]/text().120"

    def _sent_xpath(self, setting):
        api = MagicMock()
        api.update_progress.return_value = True
        parser = MagicMock()
        parser.get_sentence_level_ko_xpath.return_value = "/body/DocFragment[4]/body/p[1]/text().0"
        client = KoSyncSyncClient(api, parser)
        book = SimpleNamespace(kosync_doc_id="doc-1", ebook_filename="book.epub", abs_title="Book")
        request = UpdateProgressRequest(locator_result=LocatorResult(percentage=0.4, match_index=400))
        with patch.dict(os.environ, {"KOSYNC_WORD_LEVEL_XPATH": setting, "KOSYNC_XPATH_ORDER_ENABLED": "false"}), \
             patch.object(client, "_generated_xpath_exists_in_epub", return_value=True), \
             patch.object(client, "_word_level_xpath", return_value=self.WORD):
            client.update_progress(book, request)
        return api.update_progress.call_args.args[2]

    def test_off_sends_the_block_anchor(self):
        self.assertEqual(self._sent_xpath("false"), self.BLOCK)

    def test_on_sends_the_word(self):
        self.assertEqual(self._sent_xpath("true"), self.WORD)
        self.assertEqual(self._sent_xpath("on"), self.WORD)


def _write_epub(path: Path, paragraph: str) -> None:
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("mimetype", "application/epub+zip")
        zf.writestr(
            "META-INF/container.xml",
            '<?xml version="1.0"?><container version="1.0" '
            'xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
            '<rootfiles><rootfile full-path="content.opf" '
            'media-type="application/oebps-package+xml"/></rootfiles></container>',
        )
        zf.writestr(
            "content.opf",
            '<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" '
            'version="3.0" unique-identifier="id"><metadata '
            'xmlns:dc="http://purl.org/dc/elements/1.1/">'
            '<dc:identifier id="id">word-level</dc:identifier>'
            "<dc:title>Test</dc:title></metadata>"
            '<manifest><item id="c1" href="c1.xhtml" '
            'media-type="application/xhtml+xml"/></manifest>'
            '<spine><itemref idref="c1"/></spine></package>',
        )
        zf.writestr(
            "c1.xhtml",
            '<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml">'
            f"<body><p>Opening line.</p><p>{paragraph}</p></body></html>",
        )


class TestSharedLocatorStaysBlockLevel(unittest.TestCase):
    """Other clients (BookOrbit's koreader field, Storyteller) get the block anchor;
    only the opted-in KoSync writer asks for the word."""

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        books = Path(tmp.name)
        _write_epub(books / "book.epub", " ".join(f"word{i}" for i in range(400)))
        self.parser = EbookParser(books, epub_cache_dir=books / "cache")
        full_text, _ = self.parser.extract_text_and_map(self.parser.resolve_book_path("book.epub"))
        self.target = full_text.index("word250")

    def test_default_output_is_the_block_anchor(self):
        self.assertTrue(self.parser.get_perfect_ko_xpath("book.epub", self.target).endswith("/p[2]/text().0"))
        locator = self.parser.get_locator_from_char_offset("book.epub", self.target)
        self.assertTrue(locator.perfect_ko_xpath.endswith("/p[2]/text().0"))

    def test_word_level_points_at_the_word_and_round_trips(self):
        xp = self.parser.get_perfect_ko_xpath("book.epub", self.target, word_level=True)
        self.assertRegex(xp, r"/p\[2\]/text\(\)\.[1-9]\d*$")
        self.assertEqual(self.parser.resolve_xpath_to_index("book.epub", xp), self.target)


if __name__ == "__main__":
    unittest.main()
