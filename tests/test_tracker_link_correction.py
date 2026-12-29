"""Linking a book to another Hardcover or StoryGraph book replaces the wrong one there too (#722)."""

import calendar
import copy
import re
import threading
import unittest
from itertools import count
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlparse

import pytest
from flask import Flask, g

from src.api import hardcover_routes, storygraph_routes
from src.api.hardcover_client import HardcoverClient
from src.api.storygraph_client import StorygraphClient
from src.db.database_service import DatabaseService
from src.db.models import Book, HardcoverDetails, State, StorygraphDetails
from src.services.storygraph_rating_backfill import StorygraphRatingBackfill
from src.sync_clients.hardcover_sync_client import HardcoverSyncClient
from src.sync_clients.storygraph_sync_client import StorygraphSyncClient
from src.utils.user_context import reset_current_user_id, set_current_user_id


class FakeStorygraph:
    """The site as seen on 2026-12-28: lists, reads, and a switch that ignores two different books."""

    STATUSES = {"to-read": "To read", "currently-reading": "Currently reading", "read": "Read",
                "paused": "Paused", "did-not-finish": "Did not finish"}

    def __init__(self, works, **books):
        self.works = works
        self.books = {book: {"status": None, "percent": 0, "reads": [], "pages": 0} for work in works for book in work}
        for book, state in books.items():
            self.books[book].update(copy.deepcopy(state))
        self.broken, self.ignored, self.posts, self.next_id = set(), set(), [], 100
        self.reads_page = lambda html: html
        self.posts_left, self.answer_lost = None, False

    def add_read(self, book, dates):
        self.next_id += 1
        self.books[book]["reads"].insert(0, (str(self.next_id), dates))

    def __call__(self, path, method="GET", data=None, **_):
        url, query = urlparse(path), {key: value[0] for key, value in parse_qs(urlparse(path).query).items()}
        if self.posts_left == 0:
            return None
        if {path, url.path} & self.broken:
            return SimpleNamespace(status_code=500, text="", headers={}, url=path)
        if method == "POST" and self.posts_left:
            self.posts_left -= 1
            if not self.posts_left:  # the connection drops here, before or after the site did the work
                if self.answer_lost:
                    self.post(url.path, query, data)
                return None
        status, text = (self.post(url.path, query, data) if method == "POST" else self.page(url.path, query))
        return SimpleNamespace(status_code=status, headers={}, url=f"https://app.thestorygraph.com{path}",
                               text='<meta name="csrf-token" content="token">' + text)

    def page(self, path, query):
        if path.endswith("/editions"):
            edition = path.split("/")[2]
            work = next(work for work in self.works if edition in work)
            listed = [edition, *(book for book in work if book != edition)]
            more = f'<a id="next_link" href="/books/{edition}/editions?page=2"></a>' if len(work) > 11 else ""
            return 200, "".join(f'<div class="book-pane" data-book-id="{book}"></div>' for book in listed[:11]) + more
        if path == "/read_instances/new":
            book = query["book_id"]
            rows = "".join(
                f'<div><div><span class="text-sm font-semibold"><span>{dates}</span></span><span>'
                f'<a href="/read_instances/{read}/edit?book_id={book}"></a>'
                f'<a href="/remove-reread?book_id={book}&amp;read_instance_id={read}"></a></span></div>'
                f'<div id="edit_{read}"></div></div>' for read, dates in self.books[book]["reads"])
            summary = f"<p><i>You have read this book once in .</i></p>{'<p>This edition:</p>' if rows else ''}{rows}"
            return 200, self.reads_page(f'<div id="reading-summary">{summary}</div><form id="new_read_instance"></form>')
        book = self.books[path.split("/")[2]]
        label = f'<button class="read-status-label">{self.STATUSES[book["status"]]}</button>' if book["status"] else ""
        return 200, (f'{label}<input class="read-status-last-reached-percent" value="{book["percent"]}">'
                     f'<input class="read-status-book-num-of-pages" name="read_status[book_num_of_pages]" value="{book["pages"]}">')

    def post(self, path, query, data):
        assert data["authenticity_token"] == "token"
        self.posts.append(path)
        if path in self.ignored:
            return 302, ""
        if path == "/update-status.js":
            book = self.books[query["book_id"]]
            if query["status"] == "read" and book["status"] != "read":
                self.add_read(query["book_id"], "No date")
            book["status"] = query["status"]
        elif path == "/update-progress":
            number, pages = int(data["read_status[progress_number]"]), self.books[data["book_id"]]["pages"]
            percent = number if data["read_status[progress_type]"] == "percentage" else number * 100 // pages
            self.books[data["book_id"]].update(status="currently-reading", percent=percent)
        elif path == "/read_instances":
            def shown(prefix):
                day, month, year = (data[f"new_read_instance[{prefix}{unit}]"] for unit in ("day", "month", "year"))
                return " ".join(filter(None, (day, calendar.month_name[int(month or 0)], year)))
            self.add_read(data["book_id"], " to ".join(filter(None, (shown("start_"), shown("")))) or "No date")
        elif path == "/remove-reread":
            assert data["_method"] == "delete"
            book = self.books[query["book_id"]]
            book["reads"] = [read for read in book["reads"] if read[0] != query["read_instance_id"]]
        elif path == "/switch-editions":
            old, new = data["from_book_id"], data["to_book_id"]
            if any(old in work and new in work for work in self.works):
                self.books[new], self.books[old] = self.books[old], {"status": None, "percent": 0, "reads": [], "pages": 0}
        elif path.startswith("/remove-book/"):
            assert query == {"remove_tags": "true"}
            self.books[path.split("/")[2]].update(status=None, percent=0, reads=[])
        else:
            raise AssertionError(path)
        return 302, ""

    def state(self, book):
        book = self.books[book]
        return book["status"], book["percent"], [dates for _, dates in book["reads"]]


GONE = (None, 0, [])
READ_ONCE = {"status": "read", "reads": [("1", "9 March 2021")]}
READING = {"status": "currently-reading", "percent": 40}


class StorygraphReplaceTests(unittest.TestCase):
    def start(self, wrong, right=None, works=(("wrong",), ("right",))):
        self.site = FakeStorygraph(works, wrong=wrong, right=right or {})
        self.client = StorygraphClient({"STORYGRAPH_SESSION_COOKIE": "cookie", "STORYGRAPH_ENABLED": "true"})
        self.enterContext(patch.object(self.client, "_request", self.site))

    def replace(self, wrong, right=None, works=(("wrong",), ("right",)), broken=(), ignored=()):
        self.start(wrong, right, works)
        self.site.broken, self.site.ignored = set(broken), set(ignored)
        return self.client.replace_book("wrong", "right")

    def test_a_finished_book_moves_with_its_read_dates(self):
        reads = [("3", "2019"), ("2", "9 March 2021"), ("1", "1 February 2020 to 10 February 2020")]
        self.assertTrue(self.replace({"status": "read", "reads": reads}))
        self.assertEqual(self.site.state("right")[:2], ("read", 0))
        self.assertCountEqual(self.site.state("right")[2], [dates for _, dates in reads])
        self.assertEqual(self.site.state("wrong"), GONE)

    def test_status_and_progress_move_and_the_wrong_book_goes(self):
        for right in ({}, {"status": "to-read"}):
            for state in ({"status": "to-read"}, READING, {"status": "paused", "percent": 50},
                          {"status": "did-not-finish"}, {"status": "read", "reads": [("1", "No date")]},
                          {"status": "currently-reading", "reads": [("1", "No date")]},
                          {"status": "read", "reads": [("2", "No date"), ("1", "No date")]}):
                with self.subTest(state=state, right=right):
                    self.assertTrue(self.replace(state, right))
                    self.assertEqual(self.site.state("right"), (
                        state["status"], state.get("percent", 0), [dates for _, dates in state.get("reads", [])]))
                    self.assertEqual(self.site.state("wrong"), GONE)

    def test_progress_kept_in_pages_may_come_back_rounded(self):
        self.assertTrue(self.replace(READING, {"pages": 63}))  # 40% is page 25.2, shown as 39%
        self.assertEqual(self.site.state("right"), ("currently-reading", 39, []))

    def test_a_right_book_already_on_the_lists_keeps_its_status_and_gains_the_missing_reads(self):
        own = {"status": "currently-reading", "percent": 70, "reads": [("5", "9 March 2021"), ("4", "2 May 2018")]}
        self.assertTrue(self.replace({"status": "read", "reads": [("2", "9 March 2021"), ("1", "1 June 2020")]}, own))
        status, percent, reads = self.site.state("right")
        self.assertEqual((status, percent), ("currently-reading", 70))
        self.assertCountEqual(reads, ["9 March 2021", "2 May 2018", "1 June 2020"])
        self.assertEqual(self.site.state("wrong"), GONE)
        # A read without a date says nothing that a right book with a read of its own doesn't.
        self.assertTrue(self.replace({"status": "read", "reads": [("1", "No date")]}, READ_ONCE))
        self.assertEqual(self.site.state("right"), ("read", 0, ["9 March 2021"]))

    def test_progress_further_on_the_wrong_book_is_not_lost(self):
        self.assertTrue(self.replace(READING, {"status": "currently-reading", "percent": 10}))
        self.assertEqual(self.site.state("right"), READING_STATE)
        self.assertTrue(self.replace({"status": "paused", "percent": 40}, {"status": "currently-reading"}))
        self.assertEqual(self.site.state("right"), READING_STATE)
        self.assertTrue(self.replace(READING, {"status": "currently-reading", "percent": 70}))
        self.assertEqual(self.site.state("right"), ("currently-reading", 70, []))

    def test_another_edition_of_the_same_book_is_switched_not_removed(self):
        works = (("wrong", "right"),)
        self.assertTrue(self.replace({"status": "paused", "percent": 50}, works=works))
        self.assertEqual(self.site.posts, ["/switch-editions"])
        self.assertEqual(self.site.state("right"), ("paused", 50, []))
        self.assertTrue(self.replace(READ_ONCE, {"status": "to-read"}, works=works))
        self.assertEqual((self.site.posts, self.site.state("wrong")), ([], ("read", 0, ["9 March 2021"])))

    def test_two_editions_of_a_book_with_very_many_are_still_seen_as_one_book(self):
        works = ((*(f"edition-{i}" for i in range(70)), "wrong", "right"),)
        self.assertTrue(self.replace(READ_ONCE, {"status": "to-read"}, works=works))
        self.assertEqual((self.site.posts, self.site.state("wrong")), ([], ("read", 0, ["9 March 2021"])))

    def test_the_wrong_book_stays_when_its_history_could_not_be_copied(self):
        for state, broken in ((READING, "/books/wrong"), (READING, "/books/wrong/editions"), (READING, "/books/right"),
                              (READING, "/books/right/editions"), (READING, "/update-progress"),
                              ({"status": "paused", "percent": 50}, "/update-progress"),
                              (READING, "/read_instances/new"), (READ_ONCE, "/read_instances/new?book_id=right"),
                              ({"status": "to-read"}, "/update-status.js"), (READ_ONCE, "/read_instances"),
                              ({"status": "read", "reads": [("1", "sometime in spring")]}, None)):
            with self.subTest(state=state, broken=broken):
                self.assertFalse(self.replace(state, broken=[broken] if broken else []))
                self.assertNotIn("/remove-book/wrong", self.site.posts)
                self.assertEqual(self.site.state("wrong")[0], state["status"])
        # Reads added without knowing the ones already there would be there twice.
        self.start(READ_ONCE, READ_ONCE)
        with patch.object(self.client, "get_reads", side_effect=[self.client.get_reads("wrong"), None]):
            self.assertFalse(self.client.replace_book("wrong", "right"))
        self.assertEqual(self.site.posts, [])

    def test_an_ok_from_storygraph_that_changed_nothing_is_not_trusted(self):
        for state, ignored in (({"status": "to-read"}, "/update-status.js"), (READ_ONCE, "/read_instances"),
                               (READING, "/update-progress"), ({"status": "to-read"}, "/remove-book/wrong")):
            with self.subTest(ignored=ignored):
                self.assertFalse(self.replace(state, ignored=[ignored]))
                self.assertEqual(self.site.state("wrong")[0], state["status"])

    def test_reads_in_an_unknown_layout_are_not_taken_for_no_reads(self):
        for change in (("edit_", "row_"), ("font-semibold", "font-bold"), ("/remove-reread", "/drop-read"),
                       ('id="reading-summary"', 'id="reads"'), ("<span>9 March 2021</span>", "")):
            with self.subTest(change=change):
                self.start(READ_ONCE)
                self.site.reads_page = lambda html, change=change: html.replace(*change)
                self.assertFalse(self.client.replace_book("wrong", "right"))
                self.assertEqual((self.site.state("wrong"), self.site.posts), (("read", 0, ["9 March 2021"]), []))
        self.start(READ_ONCE)
        self.site.reads_page = lambda html: re.sub('edit_|font-semibold|/remove-reread', "x", html)
        self.assertIsNone(self.client.get_reads("wrong"))

    def test_a_move_cut_off_at_any_point_loses_nothing_and_can_be_finished(self):
        dated = {"status": "read", "reads": [("2", "9 March 2021"), ("1", "1 June 2020")]}
        for state in (dated, READING, {"status": "paused", "percent": 50}, {"status": "to-read"}):
            for answer_lost in (False, True):
                for posts in range(1, 9):
                    with self.subTest(state=state, answer_lost=answer_lost, posts=posts):
                        self.start(state)
                        self.site.posts_left, self.site.answer_lost = posts, answer_lost
                        done = self.client.replace_book("wrong", "right")
                        cut_off, self.site.posts_left = self.site.posts_left == 0, None
                        if cut_off and self.site.state("wrong") != GONE:
                            self.assertFalse(done)
                            self.assertEqual(self.site.state("wrong")[0], state["status"])
                        self.assertTrue(self.client.replace_book("wrong", "right"))
                        self.assertEqual(self.site.state("wrong"), GONE)
                        status, percent, reads = self.site.state("right")
                        self.assertIn(status, (state["status"], "currently-reading"))
                        self.assertEqual(percent, state.get("percent", 0))
                        self.assertCountEqual([dates for dates in reads if dates != "No date"],
                                              [dates for _, dates in state.get("reads", [])])

    def test_nothing_happens_when_the_wrong_book_is_not_on_the_lists_or_is_the_right_one(self):
        self.assertTrue(self.replace({}))
        self.assertEqual(self.site.posts, [])
        self.start(READ_ONCE)
        self.assertTrue(self.client.replace_book("wrong", "WRONG"))
        self.assertEqual((self.site.posts, self.site.state("wrong")[0]), ([], "read"))


READING_STATE = ("currently-reading", 40, [])


class FakeShelf:
    """Hardcover's shelf as seen on 2026-12-28: a new status starts a read dated today, and Read ends open ones."""

    def __init__(self, *entries):
        self.entries, self.sent, self.ids = copy.deepcopy(list(entries)), [], count(500)
        self.refused, self.queries_left, self.answer_lost = set(), None, False

    def __call__(self, query, variables=None):
        name = re.search(r"(?:query|mutation) (\w+)", query)[1]
        self.sent.append(name)
        if self.queries_left is not None:
            self.queries_left -= 1
            if self.queries_left < 0:
                return None
            if self.queries_left == 0:  # the connection drops here, before or after the work was done
                if self.answer_lost and "mutation" in query:
                    self.answer(name, query, variables)
                return None
        return None if name in self.refused else copy.deepcopy(self.answer(name, query, variables))

    def answer(self, name, query, variables):
        if name == "GetShelfEntries":
            return {"user_books": [e for e in self.entries if e["book_id"] in variables["book_ids"]]}
        if name == "AddUserBook":
            entry = {**variables["object"], "id": 77, "user_book_reads": []}
            self.entries.append(entry)
            return {"insert_user_book": {"error": None, "user_book": entry}}
        if name == "DeleteUserBook":
            self.entries = [e for e in self.entries if e["id"] != variables["id"]]
            return {"delete_user_book": {"id": variables["id"]}}
        assert name == "ChangeShelf"
        return {alias: {"error": "refused" if action in self.refused else self.change(action, int(target), body, variables)}
                for alias, action, target, body in re.findall(r"(c\d+): (\w+)\(\w+: (\d+)(.*?)\) \{ error \}", query)}

    def change(self, action, target, body, variables):
        dates = {key: None if value == "null" else value.strip('"')
                 for key, value in re.findall(r'(started_at|finished_at): ("[^"]*"|null)', body)}
        if action == "insert_user_book_read":
            self.entry(target)["user_book_reads"].append({"id": next(self.ids), **dates})
        elif action == "update_user_book":
            entry, fields = self.entry(target), variables["fields"]
            for read in entry["user_book_reads"] if fields.get("status_id") == 3 else []:
                read["finished_at"] = read["finished_at"] or "today"
            if fields.get("status_id") in (2, 3):
                today = ("today", None) if fields["status_id"] == 2 else (None, "today")
                entry["user_book_reads"].append({"id": next(self.ids), "started_at": today[0], "finished_at": today[1]})
            entry.update(fields, has_review=entry.get("has_review") or "review_slate" in fields)
        else:
            for entry in self.entries:
                for read in [read for read in entry["user_book_reads"] if read["id"] == target]:
                    read.update(dates) if action == "update_user_book_read" else entry["user_book_reads"].remove(read)

    def entry(self, entry_id):
        return next(entry for entry in self.entries if entry["id"] == entry_id)


def _reads(entry):
    return [(read["started_at"], read["finished_at"]) for read in entry["user_book_reads"]]


class HardcoverReplaceTests(unittest.TestCase):
    WRONG = {"id": 7, "book_id": 1, "status_id": 3, "privacy_setting_id": 3, "date_added": "2020-01-02", "rating": 3.5,
             "private_notes": "highlights", "has_review": True, "review_slate": {"document": {}},
             "review_has_spoilers": True, "reviewed_at": "2021-03-10T00:00:00",
             "user_book_reads": [{"id": 1, "started_at": "2020-02-01", "finished_at": "2020-02-10"},
                                 {"id": 2, "started_at": "2021-03-01", "finished_at": None}]}
    COPIED = ("status_id", "privacy_setting_id", "date_added", "rating", "private_notes", "review_slate",
              "review_has_spoilers", "reviewed_at")

    def start(self, *entries):
        self.shelf = FakeShelf(*entries)
        self.client = HardcoverClient({"HARDCOVER_TOKEN": "token", "HARDCOVER_ENABLED": "true"})
        self.client.user_id, self.client.query = 5, self.shelf
        self.pauses = self.enterContext(patch("src.api.hardcover_client.time.sleep"))

    def replace(self, *entries, refused=()):
        self.start(*entries)
        self.shelf.refused = set(refused)
        return self.client.replace_user_book("1", 2, "20")

    def test_the_entry_and_its_reads_move_and_the_wrong_book_goes(self):
        for status in (1, 2, 3, 4, 5):
            for reads in (self.WRONG["user_book_reads"], []):
                with self.subTest(status=status, reads=len(reads)):
                    wrong = {**self.WRONG, "status_id": status, "user_book_reads": reads}
                    self.assertTrue(self.replace(wrong))
                    [entry] = self.shelf.entries
                    self.assertEqual({key: entry[key] for key in self.COPIED}, {key: wrong[key] for key in self.COPIED})
                    self.assertEqual((entry["book_id"], entry["edition_id"]), (2, 20))
                    self.assertCountEqual(_reads(entry), _reads(wrong))

    def test_a_right_book_already_on_the_shelf_keeps_its_own_and_gains_what_it_lacks(self):
        right = {"id": 8, "book_id": 2, "status_id": 2, "rating": 5, "private_notes": None, "has_review": False,
                 "user_book_reads": [{"id": 3, "started_at": "2019-01-01", "finished_at": "2019-01-09"},
                                     {"id": 4, "started_at": "2021-03-05", "finished_at": None}]}
        self.assertTrue(self.replace(self.WRONG, right))
        [entry] = self.shelf.entries
        self.assertEqual((entry["id"], entry["status_id"], entry["rating"]), (8, 2, 5))
        self.assertEqual((entry["private_notes"], entry["has_review"]), ("highlights", True))
        # The unfinished read is on both books: it stays one read and keeps the earlier start.
        self.assertEqual(_reads(entry), [("2019-01-01", "2019-01-09"), ("2021-03-01", None), ("2020-02-01", "2020-02-10")])

    def test_reads_the_right_book_has_are_not_added_twice(self):
        self.assertTrue(self.replace(self.WRONG, {**self.WRONG, "id": 8, "book_id": 2}))
        self.assertEqual(self.shelf.sent, ["GetShelfEntries", "DeleteUserBook"])
        self.assertEqual(_reads(self.shelf.entries[0]), _reads(self.WRONG))

    def test_a_right_book_on_want_to_read_takes_over_the_status(self):
        right = {"id": 8, "book_id": 2, "status_id": 1, "user_book_reads": []}
        self.assertTrue(self.replace(self.WRONG, right))
        [entry] = self.shelf.entries
        self.assertEqual((entry["id"], entry["status_id"]), (8, 3))
        self.assertCountEqual(_reads(entry), _reads(self.WRONG))
        self.assertEqual(self.pauses.call_count, len(self.shelf.sent))
        # Hardcover ends the right book's own unfinished read with the new status; that read is not dropped.
        right["user_book_reads"] = [{"id": 3, "started_at": "2022-05-01", "finished_at": None}]
        self.assertTrue(self.replace({**self.WRONG, "user_book_reads": self.WRONG["user_book_reads"][:1]}, right))
        self.assertCountEqual(_reads(self.shelf.entries[0]), [("2020-02-01", "2020-02-10"), ("2022-05-01", "today")])

    def test_the_wrong_book_stays_when_anything_was_refused(self):
        for refused in ("GetShelfEntries", "AddUserBook", "ChangeShelf", "insert_user_book_read", "update_user_book"):
            with self.subTest(refused=refused):
                self.assertFalse(self.replace(self.WRONG, refused=[refused]))
                self.assertIn(self.WRONG, self.shelf.entries)
                self.assertNotIn("DeleteUserBook", self.shelf.sent)
                self.shelf.refused = set()
                self.assertTrue(self.client.replace_user_book(1, 2, 20))
                [entry] = self.shelf.entries
                self.assertEqual(entry["status_id"], 3)
                self.assertEqual({*_reads(self.WRONG)} - {*_reads(entry)}, set())

    def test_a_move_cut_off_at_any_point_loses_nothing_and_can_be_finished(self):
        for answer_lost in (False, True):
            for queries in range(1, 10):
                with self.subTest(answer_lost=answer_lost, queries=queries):
                    self.start(self.WRONG)
                    self.shelf.queries_left, self.shelf.answer_lost = queries, answer_lost
                    if not self.client.replace_user_book(1, 2, 20) and 7 in [e["id"] for e in self.shelf.entries]:
                        self.assertIn(self.WRONG, self.shelf.entries)
                    self.shelf.queries_left = None
                    self.assertTrue(self.client.replace_user_book(1, 2, 20))
                    [entry] = self.shelf.entries
                    self.assertEqual({key: entry[key] for key in self.COPIED}, {key: self.WRONG[key] for key in self.COPIED})
                    self.assertCountEqual([read for read in _reads(entry) if "today" not in read], _reads(self.WRONG))

    def test_nothing_happens_when_the_wrong_book_is_not_on_the_shelf(self):
        self.assertTrue(self.replace())
        self.assertEqual(self.shelf.sent, ["GetShelfEntries"])

    def test_a_book_is_never_deleted_in_favor_of_itself(self):
        self.start(self.WRONG)
        self.assertTrue(self.client.replace_user_book("1", "01"))
        self.assertEqual((self.shelf.entries, self.shelf.sent), ([self.WRONG], []))


@pytest.fixture
def linked(tmp_path):
    """A reader's book linked to the wrong tracker books, and the two link routes on a real database."""
    db = DatabaseService(str(tmp_path / "links.db"))
    reader = db.create_user("reader", "password", role="user")
    for abs_id in ("mine", "also-mine", "not-mine"):
        db.save_book(Book(abs_id=abs_id, abs_title=abs_id))
    db.unlink_user_book(reader.id, "not-mine")  # saving a new book claims it for the first user
    db.save_hardcover_details(HardcoverDetails(abs_id="mine", hardcover_book_id="1", hardcover_slug="wrong",
                                               hardcover_edition_id="10", hardcover_pages=300, hardcover_audio_seconds=9))
    db.save_storygraph_details(StorygraphDetails(abs_id="mine", storygraph_book_id="wrong", storygraph_pages=300,
                                                 storygraph_edition_id="wrong-paperback", storygraph_rating=4.5))
    clients = Mock()
    clients.storygraph_client.get_book_rating.return_value = {}
    clients.storygraph_client.book_url.return_value = "url"
    clients.storygraph_client.resolve_book_from_input.return_value = {"book_id": "right", "url": "url"}
    clients.hardcover_client.resolve_book_from_input.return_value = {"book_id": 2, "slug": "right"}
    clients.abs_client.get_item_details.return_value = {"media": {"metadata": {}}}
    container = Mock()
    container.user_client_registry.return_value.get_clients.return_value = clients
    app = Flask(__name__)
    app.secret_key = "test"
    app.add_url_rule("/", "index", lambda: "")
    app.before_request(lambda: setattr(g, "current_user", reader))
    app.register_blueprint(hardcover_routes.hardcover_bp)
    app.register_blueprint(storygraph_routes.storygraph_bp)
    with patch.object(hardcover_routes, "_database_service", db), patch.object(hardcover_routes, "_container", container), \
            patch.object(storygraph_routes, "_database_service", db), patch.object(storygraph_routes, "_container", container):
        yield SimpleNamespace(db=db, reader=reader, http=app.test_client(), hardcover=clients.hardcover_client,
                              storygraph=clients.storygraph_client)
    db.db_manager.close()


def test_linking_the_right_book_replaces_the_wrong_one_and_its_saved_edition(linked):
    assert linked.http.post("/link-hardcover/mine", json={"book_id": 2, "slug": "right"}).status_code == 200
    linked.hardcover.replace_user_book.assert_called_once_with("1", 2, None)
    saved = linked.db.get_hardcover_details("mine")
    assert (saved.hardcover_book_id, saved.hardcover_slug) == ("2", "right")
    assert (saved.hardcover_edition_id, saved.hardcover_pages, saved.hardcover_audio_seconds) == (None, None, None)

    assert linked.http.post("/link-storygraph/mine", json={"book_id": "right"}).status_code == 200
    linked.storygraph.replace_book.assert_called_once_with("wrong-paperback", "right")
    linked.storygraph.switch_edition.assert_not_called()
    saved = linked.db.get_storygraph_details("mine")
    assert saved.storygraph_book_id == "right"
    assert (saved.storygraph_edition_id, saved.storygraph_pages, saved.storygraph_rating) == (None, None, None)


def test_the_plain_form_replaces_the_wrong_book_too(linked):
    linked.http.post("/link-hardcover/mine", data={"hardcover_url": "right"})
    linked.http.post("/link-storygraph/mine", data={"storygraph_url": "right"})
    linked.hardcover.replace_user_book.assert_called_once_with("1", 2, None)
    linked.storygraph.replace_book.assert_called_once_with("wrong-paperback", "right")


@pytest.mark.parametrize("failure", [{"return_value": False}, {"side_effect": RuntimeError("down")}])
def test_the_link_waits_until_the_old_book_was_replaced(linked, failure):
    """Saving it anyway left the wrong book behind for good: the next try saw nothing left to correct."""
    linked.hardcover.replace_user_book.configure_mock(**failure)
    linked.storygraph.replace_book.configure_mock(**failure)
    for path, right in (("/link-hardcover/mine", 2), ("/link-storygraph/mine", "right")):
        answer = linked.http.post(path, json={"book_id": right})
        assert (answer.status_code, answer.get_json()) == (
            502, {"error": hardcover_routes.MOVE_FAILED, "not_moved": True})
    linked.http.post("/link-hardcover/mine", data={"hardcover_url": "right"})
    linked.http.post("/link-storygraph/mine", data={"storygraph_url": "right"})
    with linked.http.session_transaction() as session:
        assert session["_flashes"] == [("error", hardcover_routes.MOVE_FAILED)] * 2
    assert linked.db.get_hardcover_details("mine").hardcover_book_id == "1"
    assert linked.db.get_storygraph_details("mine").storygraph_book_id == "wrong"
    linked.hardcover.get_or_add_user_book.assert_not_called()
    linked.storygraph.add_to_read_if_untracked.assert_not_called()

    linked.hardcover.replace_user_book.configure_mock(return_value=True, side_effect=None)
    linked.storygraph.replace_book.configure_mock(return_value=True, side_effect=None)
    assert linked.http.post("/link-hardcover/mine", json={"book_id": 2}).get_json()["success"]
    assert linked.http.post("/link-storygraph/mine", json={"book_id": "right"}).get_json()["success"]
    assert linked.hardcover.replace_user_book.call_args.args == ("1", 2, None)
    assert linked.storygraph.replace_book.call_args.args == ("wrong-paperback", "right")
    assert linked.db.get_hardcover_details("mine").hardcover_book_id == "2"


def test_linking_still_works_while_hardcover_is_switched_off(linked):
    linked.hardcover.is_configured.return_value = False
    assert linked.http.post("/link-hardcover/mine", json={"book_id": 2}).status_code == 200
    linked.hardcover.replace_user_book.assert_not_called()


def test_the_position_is_posted_again_for_the_right_hardcover_book_only(linked):
    token = set_current_user_id(linked.reader.id)
    try:
        for book_id, kept in ((1, True), (2, False)):
            linked.db.save_state(State(abs_id="mine", client_name="hardcover", last_updated=1.0, percentage=0.4))
            linked.http.post("/link-hardcover/mine", json={"book_id": book_id, "edition_id": 11})
            assert (linked.db.get_state("mine", "hardcover") is not None) is kept
    finally:
        reset_current_user_id(token)


def test_a_hardcover_id_written_another_way_is_the_same_book(linked):
    for book_id in ("01", " 1 ", 1):
        assert linked.http.post("/link-hardcover/mine", json={"book_id": book_id}).status_code == 200
    linked.hardcover.replace_user_book.assert_not_called()
    assert linked.db.get_hardcover_details("mine").hardcover_book_id == "1"
    for book_id in ("", None, "one", "-1", 0.5):
        assert linked.http.post("/link-hardcover/mine", json={"book_id": book_id}).status_code == 400
    linked.db.save_hardcover_details(HardcoverDetails(abs_id="also-mine", hardcover_book_id="01"))
    linked.http.post("/link-hardcover/mine", json={"book_id": 2})
    linked.hardcover.replace_user_book.assert_not_called()


def _during(call, other, answer=True):
    """Run `other` on its own thread while `call` is under way; returns (still waiting, thread)."""
    seen = []

    def busy(*_):
        if not seen:
            thread = threading.Thread(target=other)
            thread.start()
            thread.join(0.4)
            seen.append((thread.is_alive(), thread))
        return answer

    call.side_effect = busy
    return seen


def test_a_second_request_waits_and_finds_nothing_left_to_correct(linked):
    app = linked.http.application
    for path, correction, right in (("/link-hardcover/mine", linked.hardcover.replace_user_book, 2),
                                    ("/link-storygraph/mine", linked.storygraph.replace_book, "right")):
        seen = _during(correction, lambda: app.test_client().post(path, json={"book_id": right}))
        assert linked.http.post(path, json={"book_id": right}).status_code == 200
        [(waited, thread)] = seen
        thread.join(10)
        assert waited and not thread.is_alive()
        correction.assert_called_once()


def test_a_sync_during_a_correction_waits_and_writes_to_the_right_book(linked):
    book, request = linked.db.get_book("mine"), Mock()
    request.locator_result.percentage = 0.5
    for sync, path, correction, right in (
            (HardcoverSyncClient(linked.hardcover, Mock(), Mock(), linked.db), "/link-hardcover/mine",
             linked.hardcover.replace_user_book, 2),
            (StorygraphSyncClient(linked.storygraph, Mock(), Mock(), linked.db), "/link-storygraph/mine",
             linked.storygraph.replace_book, "right")):
        seen = _during(correction, lambda: sync.update_progress(book, request))
        assert linked.http.post(path, json={"book_id": right}).status_code == 200
        [(waited, thread)] = seen
        thread.join(10)
        assert waited and not thread.is_alive()
    assert {call.args[0] for call in linked.hardcover.get_or_add_user_book.call_args_list} == {2, "2"}
    assert {call.args[0] for call in linked.storygraph.update_progress.call_args_list} == {"right"}


def test_a_correction_waits_for_a_sync_that_is_already_writing_to_the_old_book(linked):
    book, request, app = linked.db.get_book("mine"), Mock(), linked.http.application
    request.locator_result.percentage = 0.5
    for sync, write, path, correction, right in (
            (HardcoverSyncClient(linked.hardcover, Mock(), Mock(), linked.db), linked.hardcover.get_or_add_user_book,
             "/link-hardcover/mine", linked.hardcover.replace_user_book, 2),
            (StorygraphSyncClient(linked.storygraph, Mock(), Mock(), linked.db), linked.storygraph.update_status,
             "/link-storygraph/mine", linked.storygraph.replace_book, "right")):
        seen = _during(write, lambda: app.test_client().post(path, json={"book_id": right}), answer={})
        sync.update_progress(book, request)
        [(waited, thread)] = seen
        thread.join(10)
        assert waited and not thread.is_alive()
        correction.assert_called_once()


def test_a_rating_fetched_for_the_old_book_does_not_bring_its_link_back(linked):
    linked.db.save_storygraph_details(StorygraphDetails(abs_id="also-mine", storygraph_book_id="other"))

    def rating(book_id):
        if book_id == "wrong":
            linked.http.post("/link-storygraph/mine", json={"book_id": "right"})
        return {"rating": 4.0, "review_count": 9} if book_id != "right" else {}

    linked.storygraph.get_book_rating.side_effect = rating
    StorygraphRatingBackfill(linked.db, linked.storygraph, request_delay_sec=0).run()
    saved = linked.db.get_storygraph_details("mine")
    assert (saved.storygraph_book_id, saved.storygraph_edition_id, saved.storygraph_rating) == ("right", None, None)
    saved = linked.db.get_storygraph_details("also-mine")
    assert (saved.storygraph_rating, saved.storygraph_review_count) == (4.0, 9)
    assert saved.storygraph_rating_updated_at


def test_another_edition_of_the_linked_book_replaces_nothing(linked):
    linked.http.post("/link-hardcover/mine", json={"book_id": 1, "edition_id": 11})
    linked.http.post("/link-storygraph/mine", json={"book_id": "wrong", "edition_id": "wrong-ebook"})
    linked.hardcover.replace_user_book.assert_not_called()
    linked.storygraph.replace_book.assert_not_called()
    linked.storygraph.switch_edition.assert_called_once_with("wrong-paperback", "wrong-ebook")
    # An empty field still keeps what is saved for the same book.
    assert linked.db.get_hardcover_details("mine").hardcover_pages == 300


def test_the_old_book_stays_when_another_of_the_readers_books_is_linked_to_it(linked):
    linked.db.save_hardcover_details(HardcoverDetails(abs_id="also-mine", hardcover_book_id="1"))
    linked.db.save_storygraph_details(StorygraphDetails(abs_id="also-mine", storygraph_book_id="wrong-paperback"))
    assert linked.http.post("/link-hardcover/mine", json={"book_id": 2}).status_code == 200
    assert linked.http.post("/link-storygraph/mine", json={"book_id": "right"}).status_code == 200
    linked.hardcover.replace_user_book.assert_not_called()
    linked.storygraph.replace_book.assert_not_called()


def test_correcting_a_blocked_books_link_leaves_the_shelf_alone(linked):
    linked.db.set_hardcover_blocked("mine", True, linked.reader.id)
    assert linked.http.post("/link-hardcover/mine", json={"book_id": 2}).status_code == 200
    linked.hardcover.replace_user_book.assert_not_called()
    linked.hardcover.get_or_add_user_book.assert_not_called()
    assert linked.db.get_hardcover_details("mine").hardcover_book_id == "2"


def test_an_admin_correcting_someone_elses_book_keeps_their_own_shelf(linked):
    linked.reader.role = "admin"
    linked.db.save_hardcover_details(HardcoverDetails(abs_id="not-mine", hardcover_book_id="3"))
    linked.db.save_storygraph_details(StorygraphDetails(abs_id="not-mine", storygraph_book_id="other"))
    assert linked.http.post("/link-hardcover/not-mine", json={"book_id": 2}).status_code == 200
    assert linked.http.post("/link-storygraph/not-mine", json={"book_id": "right"}).status_code == 200
    linked.hardcover.replace_user_book.assert_not_called()
    linked.storygraph.replace_book.assert_not_called()


def test_sync_follows_a_corrected_storygraph_link_without_a_restart(linked):
    sync = StorygraphSyncClient(Mock(), Mock(), Mock(), linked.db)
    sync._book_id_cache["mine"] = "wrong-paperback"
    linked.http.post("/link-storygraph/mine", json={"book_id": "right", "edition_id": "right-ebook"})
    assert sync._resolve_book_id(linked.db.get_book("mine")) == "right-ebook"
    linked.storygraph.replace_book.assert_called_once_with("wrong-paperback", "right-ebook")
    linked.storygraph.switch_edition.assert_not_called()


if __name__ == "__main__":
    unittest.main(verbosity=2)
