"""#697 follow-up: a chapter-level KOReader locator resolves to that chapter's start.

Reported on dev c898dc5c after a restart, once per never-opened book:

    Could not resolve XPath in <book>.epub:  (occurrence N; ...)

Kavita's default locator ``/body/DocFragment[1].0`` names only a DocFragment,
so the path left to query was empty and lxml rejected it.
"""
from tests.test_sync_locator_real_chain import _RealChainCase, _write_epub


class TestFragmentStartLocator(_RealChainCase):
    def setUp(self) -> None:
        super().setUp()
        self.filename = "two.epub"
        _write_epub(self.books / self.filename, [
            ("c1.xhtml", "<p>The first chapter opens with a plain sentence of words.</p>"),
            ("c2.xhtml", "<p>The second chapter begins somewhere later in the book.</p>"),
        ])
        self.text, self.spine = self.parser.extract_text_and_map(self.filename)

    def test_fragment_level_locator_resolves_to_chapter_start_without_warning(self):
        with self.assertNoLogs("src.utils.ebook_utils", level="WARNING"):
            first = self.parser.resolve_xpath_to_index(self.filename, "/body/DocFragment[1].0")
            second = self.parser.resolve_xpath_to_index(self.filename, "/body/DocFragment[2].0")
        self.assertEqual(first, self.spine[0]["start"])
        self.assertEqual(second, self.spine[1]["start"])
        self.assertTrue(self.text[second:].lstrip().startswith("The second chapter"))
