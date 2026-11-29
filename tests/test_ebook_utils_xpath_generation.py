import logging
import unittest
from unittest.mock import patch

from bs4 import BeautifulSoup
from lxml import html

from src.utils.ebook_utils import EbookParser
from src.utils.logging_utils import get_persistent_condition_logger


def _lxml_paragraphs(body_inner: str):
    tree = html.fromstring(f"<html><body>{body_inner}</body></html>")
    body = tree.find(".//body")
    return body, body.findall("p")


class TestKOReaderXPathFragileParagraphAnchor(unittest.TestCase):
    """A <p> with inline children (<i>, <span>, <cite>...) anchors ITSELF.

    It used to be swapped for the nearest clean sibling, which sent every
    position in a run of styled paragraphs to the same earlier one (#634).
    """

    def setUp(self):
        self.parser = EbookParser(books_dir=".")

    def _xpath(self, doc, index):
        _, paragraphs = _lxml_paragraphs(doc)
        return self.parser._build_crengine_safe_text_xpath(paragraphs[index], 17, doc)

    def test_fragile_target_after_clean_paragraphs_keeps_its_own_paragraph(self):
        doc = (
            "<p>First clean paragraph with plenty of readable text content.</p>"
            "<p>Second clean paragraph with plenty of readable text content.</p>"
            "<p>Third clean paragraph with plenty of readable text content.</p>"
            "<p>Fourth fragile paragraph with <i>italic</i> word here.</p>"
            "<p>Target fragile paragraph with <i>another</i> italic span.</p>"
        )
        self.assertEqual(self._xpath(doc, 4), "/body/DocFragment[17]/body/p[5]/text().0")

    def test_fragile_target_before_a_clean_paragraph_keeps_its_own_paragraph(self):
        doc = (
            "<p>Fragile <i>first</i> paragraph here for sure.</p>"
            "<p>Fragile <i>target</i> paragraph here for sure.</p>"
            "<p>Clean third paragraph with plenty of readable content.</p>"
        )
        self.assertEqual(self._xpath(doc, 1), "/body/DocFragment[17]/body/p[2]/text().0")

    def test_all_paragraphs_fragile(self):
        doc = (
            "<p>Fragile <i>first</i> paragraph here for sure.</p>"
            "<p>Fragile <i>target</i> paragraph here for sure.</p>"
            "<p>Fragile <i>third</i> paragraph here for sure.</p>"
        )
        self.assertEqual(self._xpath(doc, 1), "/body/DocFragment[17]/body/p[2]/text().0")

    def test_clean_target_unchanged(self):
        doc = (
            "<p>First clean paragraph with plenty of readable text content.</p>"
            "<p>Second clean paragraph with plenty of readable text content.</p>"
            "<p>Third clean paragraph with plenty of readable text content.</p>"
        )
        self.assertEqual(self._xpath(doc, 2), "/body/DocFragment[17]/body/p[3]/text().0")

    def test_cite_child_counts_as_fragmenting(self):
        doc = (
            "<p>Clean opener paragraph with plenty of readable content.</p>"
            "<p>Quote citation: <cite>Cicero</cite> says hello.</p>"
        )
        self.assertEqual(self._xpath(doc, 1), "/body/DocFragment[17]/body/p[2]/text().0")


class TestSplitXpathCharOffset(unittest.TestCase):
    """KOReader offsets must be stripped for both /text() and bare-element forms."""

    def test_text_node_offset(self):
        self.assertEqual(EbookParser._split_xpath_char_offset("/body/p[169]/text().0"), ("/body/p[169]", 0))

    def test_indexed_text_node_offset(self):
        self.assertEqual(EbookParser._split_xpath_char_offset("/body/p[167]/text()[2].5"), ("/body/p[167]", 5))

    def test_bare_element_offset_is_stripped(self):
        # Regression: "p[167].0" previously left ".0" in the xpath -> lxml "Invalid expression".
        self.assertEqual(EbookParser._split_xpath_char_offset("/body/p[167].0"), ("/body/p[167]", 0))

    def test_no_offset_unchanged(self):
        self.assertEqual(EbookParser._split_xpath_char_offset("/body/p[167]"), ("/body/p[167]", 0))

    def test_stripped_xpath_is_valid_lxml(self):
        # The whole point: the cleaned path must parse as XPath.
        clean, _ = EbookParser._split_xpath_char_offset("/body/p[167].0")
        tree = html.fromstring("<html><body><p>a</p><p>b</p></body></html>")
        tree.xpath("." + clean)  # must not raise

    def _resolve_unresolvable(self):
        """Drive one unresolvable XPath through the resolver, returning its log records."""
        parser = EbookParser(books_dir=".")
        spine_map = [{
            "spine_index": 1,
            "content": "<html><body><p>Only paragraph</p></body></html>",
        }]

        with self.assertLogs("src.utils.ebook_utils", level="DEBUG") as captured:
            result = parser._resolve_xpath_target_node(
                "book.epub", spine_map, 1, "./body/aside/p[99]"
            )

        self.assertEqual(result, (None, None, None))
        return [r for r in captured.records if "Could not resolve XPath" in r.getMessage()]

    def test_first_unresolvable_xpath_warns_verbatim(self):
        get_persistent_condition_logger().reset()

        records = self._resolve_unresolvable()

        self.assertEqual(len(records), 1)
        self.assertEqual(records[0].levelno, logging.WARNING)
        self.assertEqual(
            records[0].getMessage(),
            "Could not resolve XPath in book.epub: ./body/aside/p[99]",
        )

    def test_repeat_unresolvable_xpaths_drop_to_debug(self):
        get_persistent_condition_logger().reset()
        self._resolve_unresolvable()

        for _ in range(3):
            records = self._resolve_unresolvable()
            self.assertEqual(len(records), 1)
            self.assertEqual(records[0].levelno, logging.DEBUG)


class TestFragileWrapperKeptAboveAnchor(unittest.TestCase):
    """#514: a fragile tag that WRAPS blocks is a real step; only tags below the anchor are skipped."""

    PARAS = "".join(f"<p>Paragraph number {i} with readable text.</p>" for i in range(1, 51))

    def _parser(self) -> EbookParser:
        return EbookParser.__new__(EbookParser)

    def _chapter(self, inner: str) -> str:
        return f"<html><body>{inner}</body></html>"

    def test_build_xpath_keeps_span_wrapping_blocks(self):
        content = self._chapter(f"<span>{self.PARAS}</span>")
        tree = html.fromstring(content)
        target = tree.xpath("./body/span/p[43]")[0]
        xpath = self._parser()._build_xpath(target)
        self.assertEqual(xpath, "body/span/p[43]")
        self.assertTrue(tree.xpath(f"./{xpath}"))

    def test_bs4_position_xpath_keeps_span_wrapper_and_resolves(self):
        content = self._chapter(f"<span>{self.PARAS}</span>")
        full_text = BeautifulSoup(content, "html.parser").body.get_text(strip=True)
        item = {"start": 0, "end": len(full_text), "char_len": len(full_text),
                "spine_index": 17, "href": "c.xhtml", "content": content}
        offset = sum(len(f"Paragraph number {i} with readable text.") + 1 for i in range(1, 43)) + 3
        with patch.object(EbookParser, "resolve_book_path", return_value="b.epub"),                 patch.object(EbookParser, "extract_text_and_map", return_value=(full_text, [item])):
            xpath = self._parser()._compute_xpath_at_position("b.epub", offset)
        self.assertIn("/body/span/p[43]", xpath)
        rel = xpath.split("/body/DocFragment[17]/")[1].rsplit("/text()", 1)[0]
        self.assertTrue(html.fromstring(content).xpath(f"./{rel}"))

    def test_bs4_fallback_loop_keeps_span_wrapper(self):
        content = self._chapter("<span><p>first line</p><p><![CDATA[second line]]></p></span>")
        full_text = BeautifulSoup(content, "html.parser").body.get_text(strip=True)
        item = {"start": 0, "end": len(full_text), "char_len": len(full_text),
                "spine_index": 3, "href": "c.xhtml", "content": content}
        offset = len("first line") + 2
        with patch.object(EbookParser, "resolve_book_path", return_value="b.epub"),                 patch.object(EbookParser, "extract_text_and_map", return_value=(full_text, [item])),                 self.assertLogs("src.utils.ebook_utils", level="WARNING") as logs:
            xpath = self._parser()._compute_xpath_at_position("b.epub", offset)
        self.assertTrue(any("Falling back to BS4 structural path" in m for m in logs.output))
        self.assertIn("/body/span[1]/p[2]", xpath)

    def test_inline_span_inside_p_still_anchors_to_p(self):
        content = self._chapter("<p>Plain.</p><p>Some <span>inline words</span> here.</p>")
        tree = html.fromstring(content)
        span = tree.xpath("./body/p[2]/span")[0]
        self.assertEqual(self._parser()._build_xpath(span.getparent()), "body/p[2]")
        self.assertEqual(self._parser()._build_xpath(span), "body/p[2]")


if __name__ == "__main__":
    unittest.main()
