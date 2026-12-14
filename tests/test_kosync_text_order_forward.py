"""A push whose percentage is lower than the stored one, but whose XPointer is not
behind it in the text, is forward movement: readers use different percentage scales
(KOReader pages, Readest locations, BookBridge's normalized timeline)."""
import os
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from src.api import kosync_server

P_1100 = "/body/DocFragment[3]/body/p[28]/text().1100"
P_1197 = "/body/DocFragment[3]/body/p[28]/text().1197"


class TestPutNotBehindInText(unittest.TestCase):
    def setUp(self):
        self.parser = MagicMock()
        self.container = MagicMock()
        self.container.ebook_parser.return_value = self.parser
        self.db = MagicMock()
        self.db.get_kosync_document.return_value = SimpleNamespace(filename="book.epub")
        self.book = SimpleNamespace(ebook_filename="book.epub", original_ebook_filename=None)
        for name, value in (("_container", self.container), ("_database_service", self.db)):
            patcher = patch.object(kosync_server, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        env = patch.dict(os.environ, {"KOSYNC_XPATH_ORDER_ENABLED": "true"})
        env.start()
        self.addCleanup(env.stop)

    def _check(self, new, old, indexes, book=None, new_pct=0.8803, old_pct=0.8811):
        self.parser.resolve_xpath_to_index.side_effect = lambda _f, xp: indexes.get(xp)
        return kosync_server._put_not_behind_in_text(
            "doc-1", book or self.book, new, old, new_pct, old_pct)

    def test_forward_in_text_is_not_behind(self):
        self.assertTrue(self._check(P_1197, P_1100, {P_1197: 5197, P_1100: 5100}))

    def test_same_place_is_not_behind(self):
        self.assertTrue(self._check("/body/a/text().4", "/body/b/text().9",
                                    {"/body/a/text().4": 10, "/body/b/text().9": 10}))

    def test_behind_in_text_is_behind(self):
        self.assertFalse(self._check("/body/a", "/body/b", {"/body/a": 9, "/body/b": 10}))

    def test_setting_off_keeps_the_percentage_rule_without_opening_the_book(self):
        with patch.dict(os.environ, {"KOSYNC_XPATH_ORDER_ENABLED": "false"}):
            self.assertFalse(self._check(P_1197, P_1100, {P_1197: 5197, P_1100: 5100}))
        self.parser.resolve_xpath_to_index.assert_not_called()

    def test_setting_on_spelling(self):
        with patch.dict(os.environ, {"KOSYNC_XPATH_ORDER_ENABLED": "on"}):
            self.assertTrue(self._check(P_1197, P_1100, {P_1197: 5197, P_1100: 5100}))

    def test_large_percentage_gap_keeps_the_percentage_rule(self):
        self.assertFalse(self._check(P_1197, P_1100, {P_1197: 5197, P_1100: 5100},
                                     new_pct=0.40, old_pct=0.88))

    def test_block_start_baseline_does_not_prove_a_push_inside_that_block(self):
        # BookBridge stores p[28].0 for a position later in p[28]; a stale reader at
        # text().100 of the same block is not provably ahead of it.
        block = "/body/DocFragment[3]/body/p[28].0"
        inside = "/body/DocFragment[3]/body/p[28]/text().100"
        nested = "/body/DocFragment[3]/body/p[28]/span/text().5"
        self.assertFalse(self._check(inside, block, {inside: 5100, block: 5000}))
        self.assertFalse(self._check(nested, block, {nested: 5100, block: 5000}))
        later = "/body/DocFragment[3]/body/p[29]/text().4"
        self.assertTrue(self._check(later, block, {later: 6000, block: 5000}))

    def test_document_file_must_be_the_books_own_file(self):
        indexes = {P_1197: 5197, P_1100: 5100}
        self.db.get_kosync_document.return_value = SimpleNamespace(filename="kindle-copy.epub")
        self.assertFalse(self._check(P_1197, P_1100, indexes))
        self.db.get_kosync_document.return_value = None
        self.assertFalse(self._check(P_1197, P_1100, indexes))
        self.parser.resolve_xpath_to_index.assert_not_called()

    def test_original_ebook_file_counts_as_the_books_file(self):
        self.db.get_kosync_document.return_value = SimpleNamespace(filename="orig.epub")
        book = SimpleNamespace(ebook_filename="book.epub", original_ebook_filename="orig.epub")
        self.assertTrue(self._check(P_1197, P_1100, {P_1197: 5197, P_1100: 5100}, book=book))

    def test_unresolvable_positions_keep_the_percentage_rule(self):
        self.assertFalse(self._check("/body/a", "/body/b", {"/body/a": 12}))
        self.assertFalse(self._check("/body/a", None, {"/body/a": 12}))
        self.assertFalse(self._check("12", "/body/b", {"/body/b": 1}))

    def test_without_a_linked_book_keeps_the_percentage_rule(self):
        self.assertFalse(kosync_server._put_not_behind_in_text(
            "doc-1", SimpleNamespace(linked_abs_id=None), P_1197, P_1100, 0.88, 0.89))

    def test_linked_document_resolves_its_book(self):
        self.db.get_book.return_value = self.book
        self.assertTrue(self._check(P_1197, P_1100, {P_1197: 5197, P_1100: 5100},
                                    book=SimpleNamespace(linked_abs_id="abs-1")))
        self.db.get_book.assert_called_once_with("abs-1")


if __name__ == "__main__":
    unittest.main()
