"""#634: audio -> KOReader kept writing the same earlier paragraph.

Reported (7.14.0, Calibre-style EPUB where most paragraphs carry inline
markup):

    KOReader XPath: <p> in DocFragment[5] has fragmenting inline children; substituting nearest clean <p> sibling
    KoSync Updated: 21.0% with progress '/body/DocFragment[5]/body/p[27].0'

The generator swapped a paragraph containing <span>/<i> for the nearest
"clean" sibling, searching backward without limit. Every position inside a run
of such paragraphs therefore produced the same earlier XPath, and KOReader
answered "The progress has already been synchronized." The KoSync client
collapses the XPath to the block (`p[N].0`) anyway, so the paragraph itself is
always a safe anchor.
"""
import logging
import unittest
from unittest.mock import MagicMock, patch

from lxml import html

from src.sync_clients.kosync_sync_client import KoSyncSyncClient
from src.sync_clients.sync_client_interface import LocatorResult, UpdateProgressRequest
from tests.test_sync_locator_real_chain import _RealChainCase, _write_epub

_CLEAN = "A clean opening paragraph with ordinary narrative words and nothing inline at all."
_STYLED = [
    f"Styled paragraph {n} has <span class=\"calibre3\">inline</span> markup "
    f"and keeps going with <i>ordinary</i> words for a while longer."
    for n in range(2, 9)
]
# Paragraph 9 has no direct text node at all, so a raw p[9]/text().0 would miss.
_WRAPPED = "<span class=\"calibre3\">Styled paragraph 9 sits wholly inside one span from its first word to its last.</span>"
_BODY = "".join(f"<p>{t}</p>" for t in [_CLEAN, *_STYLED, _WRAPPED])


class TestAudioToKoreaderStaysInTheTargetParagraph(_RealChainCase):
    def setUp(self) -> None:
        super().setUp()
        self.filename = "styled.epub"
        _write_epub(self.books / self.filename, [("c1.xhtml", _BODY)])
        self.text, _spine = self.parser.extract_text_and_map(self.filename)
        self.kosync_api = MagicMock()
        self.kosync_api.update_progress.return_value = True
        self.client = KoSyncSyncClient(self.kosync_api, self.parser)
        self.book = MagicMock(
            abs_id="b634", abs_title="t", kosync_doc_id="doc634",
            ebook_filename=self.filename, original_ebook_filename=None,
            ebook_source=None, ebook_source_id=None,
        )

    def _pct_inside(self, n: int) -> float:
        start = self.text.index(f"Styled paragraph {n} ")
        return (start + 20) / len(self.text)

    def _written_progress(self, pct: float) -> str:
        self.kosync_api.update_progress.reset_mock()
        result = self.client.update_progress(
            self.book, UpdateProgressRequest(locator_result=LocatorResult(percentage=pct))
        )
        self.assertTrue(result.success)
        return self.kosync_api.update_progress.call_args.args[2]

    def test_each_position_writes_its_own_paragraph(self) -> None:
        with _no_substitution(self):
            fourth = self._written_progress(self._pct_inside(4))
            eighth = self._written_progress(self._pct_inside(8))
        self.assertEqual(fourth, "/body/DocFragment[1]/body/p[4].0")
        self.assertEqual(eighth, "/body/DocFragment[1]/body/p[8].0")

    def test_paragraph_wrapped_in_one_span_is_written_as_its_block(self) -> None:
        with _no_substitution(self):
            ninth = self._written_progress(self._pct_inside(9))
        self.assertEqual(ninth, "/body/DocFragment[1]/body/p[9].0")

    def test_generated_xpath_round_trips_into_its_paragraph(self) -> None:
        pct = self._pct_inside(6)
        xpath = self.parser.get_sentence_level_ko_xpath(self.filename, pct)
        offset = self.parser.resolve_xpath_to_index(self.filename, xpath)
        self.assertEqual(offset, self.text.index("Styled paragraph 6 "))

    def test_bs4_fallback_also_keeps_the_target_paragraph(self) -> None:
        """The structural BS4 path (reached when the lxml text anchor misses)
        had the same substitution."""
        empty_tree = html.fromstring("<html><body></body></html>")
        with patch("src.utils.ebook_utils.html.fromstring", return_value=empty_tree):
            xpath = self.parser.get_sentence_level_ko_xpath(self.filename, self._pct_inside(6))
        self.assertEqual(xpath, "/body/DocFragment[1]/body/p[6]/text().0")


class _no_substitution:
    """Fail if the generator still logs the sibling substitution."""

    def __init__(self, case: unittest.TestCase) -> None:
        self.case = case

    def __enter__(self):
        self._cm = self.case.assertLogs("src.utils.ebook_utils", level=logging.DEBUG)
        self._logs = self._cm.__enter__()
        logging.getLogger("src.utils.ebook_utils").debug("sentinel")
        return self

    def __exit__(self, *exc):
        self._cm.__exit__(*exc)
        hits = [m for m in self._logs.output if "substituting nearest clean <p> sibling" in m]
        self.case.assertEqual(hits, [], "generator substituted a different paragraph")
        return False


if __name__ == "__main__":
    unittest.main()
