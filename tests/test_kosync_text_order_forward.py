"""A push whose percentage is lower than the stored one, but whose XPointer is not
behind it in the text, is forward movement: readers use different percentage scales
(KOReader pages, Readest locations, BookBridge's normalized timeline)."""
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from src.api import kosync_server


class TestPutNotBehindInText(unittest.TestCase):
    def setUp(self):
        self.parser = MagicMock()
        self.container = MagicMock()
        self.container.ebook_parser.return_value = self.parser
        self.book = SimpleNamespace(ebook_filename="book.epub", original_ebook_filename=None)

    def _check(self, new, old, indexes):
        self.parser.resolve_xpath_to_index.side_effect = lambda _f, xp: indexes.get(xp)
        with patch.object(kosync_server, "_container", self.container):
            return kosync_server._put_not_behind_in_text(self.book, new, old)

    def test_forward_in_text_is_not_behind(self):
        self.assertTrue(self._check("/body/p[28]/text().1197", "/body/p[28]/text().1100",
                                    {"/body/p[28]/text().1197": 5197, "/body/p[28]/text().1100": 5100}))

    def test_same_place_is_not_behind(self):
        self.assertTrue(self._check("/body/a", "/body/b", {"/body/a": 10, "/body/b": 10}))

    def test_behind_in_text_is_behind(self):
        self.assertFalse(self._check("/body/a", "/body/b", {"/body/a": 9, "/body/b": 10}))

    def test_unresolvable_positions_keep_the_percentage_rule(self):
        self.assertFalse(self._check("/body/a", "/body/b", {"/body/a": 12}))
        self.assertFalse(self._check("/body/a", None, {"/body/a": 12}))
        self.assertFalse(self._check("12", "/body/b", {"/body/b": 1}))

    def test_without_a_local_ebook_keeps_the_percentage_rule(self):
        with patch.object(kosync_server, "_container", self.container), \
             patch.object(kosync_server, "_database_service", None):
            self.assertFalse(kosync_server._put_not_behind_in_text(
                SimpleNamespace(linked_abs_id=None), "/body/a", "/body/b"))

    def test_linked_document_resolves_its_book(self):
        doc = SimpleNamespace(linked_abs_id="abs-1")
        db = MagicMock()
        db.get_book.return_value = self.book
        self.parser.resolve_xpath_to_index.side_effect = lambda _f, xp: {"/body/a": 20, "/body/b": 10}[xp]
        with patch.object(kosync_server, "_container", self.container), \
             patch.object(kosync_server, "_database_service", db):
            self.assertTrue(kosync_server._put_not_behind_in_text(doc, "/body/a", "/body/b"))
        db.get_book.assert_called_once_with("abs-1")


if __name__ == "__main__":
    unittest.main()
