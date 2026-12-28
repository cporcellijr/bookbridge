"""Linking a book to another Hardcover or StoryGraph book replaces the wrong one there too (#722)."""

import calendar
import re
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlparse

import pytest
from flask import Flask, g

from src.api import hardcover_routes, storygraph_routes
from src.api.hardcover_client import HardcoverClient
from src.api.storygraph_client import StorygraphClient
from src.db.database_service import DatabaseService
from src.db.models import Book, HardcoverDetails, StorygraphDetails
from src.sync_clients.storygraph_sync_client import StorygraphSyncClient


class FakeStorygraph:
    """The site as seen on 2026-12-28: lists, reads, and a switch that ignores two different books."""

    STATUSES = {"to-read": "To read", "currently-reading": "Currently reading", "read": "Read",
                "paused": "Paused", "did-not-finish": "Did not finish"}

    def __init__(self, works, **books):
        self.works = works
        self.books = {book: {"status": None, "percent": 0, "reads": []} for work in works for book in work}
        for book, state in books.items():
            self.books[book].update(state)
        self.broken, self.ignored, self.posts, self.next_id = set(), set(), [], 100

    def add_read(self, book, dates):
        self.next_id += 1
        self.books[book]["reads"].insert(0, (str(self.next_id), dates))

    def __call__(self, path, method="GET", data=None, **_):
        url, query = urlparse(path), {key: value[0] for key, value in parse_qs(urlparse(path).query).items()}
        if url.path in self.broken:
            return SimpleNamespace(status_code=500, text="", headers={}, url=path)
        status, text = (self.post(url.path, query, data) if method == "POST" else self.page(url.path, query))
        return SimpleNamespace(status_code=status, headers={}, url=f"https://app.thestorygraph.com{path}",
                               text='<meta name="csrf-token" content="token">' + text)

    def page(self, path, query):
        if path.endswith("/editions"):
            work = next(work for work in self.works if path.split("/")[2] in work)
            return 200, "".join(f'<div class="book-pane" data-book-id="{book}"></div>' for book in work)
        if path == "/read_instances/new":
            rows = "".join(f'<div><span class="font-semibold">{dates}</span><div id="edit_{read}"></div></div>'
                           for read, dates in self.books[query["book_id"]]["reads"])
            return 200, f'<div id="reading-summary">{rows}</div><form id="new_read_instance"></form>'
        book = self.books[path.split("/")[2]]
        label = f'<button class="read-status-label">{self.STATUSES[book["status"]]}</button>' if book["status"] else ""
        return 200, f'{label}<input class="read-status-last-reached-percent" value="{book["percent"]}">'

    def post(self, path, query, data):
        assert data["authenticity_token"] == "token"
        self.posts.append(path)
        if path in self.ignored:
            return 302, ""
        if path == "/update-status.js":
            book = self.books[query["book_id"]]
            book["status"] = query["status"]
            if query["status"] == "read" and not any(dates == "No date" for _, dates in book["reads"]):
                self.add_read(query["book_id"], "No date")
        elif path == "/update-progress":
            self.books[data["book_id"]].update(status="currently-reading", percent=int(data["read_status[progress_number]"]))
        elif path == "/read_instances":
            def shown(prefix):
                day, month, year = (data[f"new_read_instance[{prefix}{unit}]"] for unit in ("day", "month", "year"))
                return " ".join(filter(None, (day, calendar.month_name[int(month or 0)], year)))
            self.add_read(data["book_id"], " to ".join(filter(None, (shown("start_"), shown("")))))
        elif path == "/remove-reread":
            assert data["_method"] == "delete"
            book = self.books[query["book_id"]]
            book["reads"] = [read for read in book["reads"] if read[0] != query["read_instance_id"]]
        elif path == "/switch-editions":
            old, new = data["from_book_id"], data["to_book_id"]
            if any(old in work and new in work for work in self.works):
                self.books[new], self.books[old] = self.books[old], {"status": None, "percent": 0, "reads": []}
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


class StorygraphReplaceTests(unittest.TestCase):
    def replace(self, wrong, right=None, works=(("wrong",), ("right",)), broken=(), ignored=()):
        self.site = FakeStorygraph(works, wrong=wrong, right=right or {})
        self.site.broken, self.site.ignored = set(broken), set(ignored)
        client = StorygraphClient({"STORYGRAPH_SESSION_COOKIE": "cookie", "STORYGRAPH_ENABLED": "true"})
        with patch.object(client, "_request", self.site):
            return client.replace_book("wrong", "right")

    def test_a_finished_book_moves_with_its_read_dates(self):
        reads = [("2", "9 March 2021"), ("1", "1 February 2020 to 10 February 2020")]
        self.assertTrue(self.replace({"status": "read", "reads": reads}))
        self.assertEqual(self.site.state("right"), ("read", 0, [dates for _, dates in reads]))
        self.assertEqual(self.site.state("wrong"), GONE)

    def test_status_and_progress_move_and_the_wrong_book_goes(self):
        for state in ({"status": "to-read"}, {"status": "currently-reading", "percent": 40},
                      {"status": "paused", "percent": 50}, {"status": "did-not-finish"},
                      {"status": "read", "reads": [("1", "No date")]}):
            with self.subTest(state=state):
                self.assertTrue(self.replace(state))
                self.assertEqual(self.site.state("right"), (
                    state["status"], state.get("percent", 0), [dates for _, dates in state.get("reads", [])]))
                self.assertEqual(self.site.state("wrong"), GONE)

    def test_a_right_book_already_on_the_lists_keeps_its_own_history(self):
        self.assertTrue(self.replace({"status": "to-read"}, {"status": "currently-reading", "percent": 70}))
        self.assertEqual(self.site.state("right"), ("currently-reading", 70, []))
        self.assertEqual(self.site.state("wrong"), GONE)
        self.assertEqual(self.site.posts, ["/remove-book/wrong"])

    def test_another_edition_of_the_same_book_is_switched_not_removed(self):
        works = (("wrong", "right"),)
        self.assertTrue(self.replace({"status": "paused", "percent": 50}, works=works))
        self.assertEqual(self.site.posts, ["/switch-editions"])
        self.assertEqual(self.site.state("right"), ("paused", 50, []))
        self.assertTrue(self.replace({"status": "read"}, {"status": "to-read"}, works=works))
        self.assertEqual((self.site.posts, self.site.state("wrong")), ([], ("read", 0, [])))

    def test_the_wrong_book_stays_when_its_history_could_not_be_copied(self):
        reading = {"status": "currently-reading", "percent": 40}
        for state, broken in ((reading, "/books/wrong"), (reading, "/books/wrong/editions"), (reading, "/books/right"),
                              (reading, "/read_instances/new"), ({"status": "to-read"}, "/update-status.js"),
                              ({"status": "read", "reads": [("1", "9 March 2021")]}, "/read_instances"),
                              ({"status": "read", "reads": [("1", "sometime in spring")]}, None)):
            with self.subTest(broken=broken):
                self.assertFalse(self.replace(state, broken=[broken] if broken else []))
                self.assertNotIn("/remove-book/wrong", self.site.posts)
                self.assertEqual(self.site.state("wrong")[0], state["status"])

    def test_an_ok_from_storygraph_that_changed_nothing_is_not_trusted(self):
        read = {"status": "read", "reads": [("1", "9 March 2021")]}
        for state, ignored in (({"status": "to-read"}, "/update-status.js"), (read, "/read_instances"),
                               (read, "/remove-reread")):
            with self.subTest(ignored=ignored):
                self.assertFalse(self.replace(state, ignored=[ignored]))
                self.assertEqual(self.site.state("wrong")[0], state["status"])
        self.assertFalse(self.replace({"status": "to-read"}, ignored=["/remove-book/wrong"]))

    def test_nothing_happens_when_the_wrong_book_is_not_on_the_lists(self):
        self.assertTrue(self.replace({}))
        self.assertEqual(self.site.posts, [])


class FakeShelf:
    """Hardcover's shelf: adding a finished or current book starts a read dated today."""

    def __init__(self, *entries, fail=""):
        self.entries, self.fail, self.sent = list(entries), fail, []

    def __call__(self, query, variables=None):
        name = re.search(r"(?:query|mutation) (\w+)", query)[1]
        self.sent.append(name)
        if name == self.fail:
            return None
        if name == "GetBooksToSwap":
            return {"user_books": [e for e in self.entries if e["book_id"] in variables["book_ids"]]}
        if name == "CopyUserBook":
            entry = {**variables["object"], "id": 77}
            entry["user_book_reads"] = [{"id": 500, "finished_at": "today"}] if entry["status_id"] in (2, 3) else []
            self.entries.append(entry)
            return {"insert_user_book": {"error": None, "user_book": entry}}
        if name == "CopyReads":
            self.reads = re.findall(r"r\d+: (\w+)\((.*?)\) \{ error \}", query)
            return {f"r{i}": {"error": "no" if self.fail == "read error" else None} for i in range(len(self.reads))}
        self.entries = [e for e in self.entries if e["id"] != variables["id"]]
        return {"delete_user_book": {"id": variables["id"]}}


class HardcoverReplaceTests(unittest.TestCase):
    WRONG = {"id": 7, "book_id": 1, "status_id": 3, "privacy_setting_id": 3, "date_added": "2020-01-02", "rating": 3.5,
             "private_notes": "highlights", "has_review": True, "review_slate": {"document": {}},
             "review_has_spoilers": True, "reviewed_at": "2021-03-10T00:00:00",
             "user_book_reads": [{"started_at": "2020-02-01", "finished_at": "2020-02-10"},
                                 {"started_at": "2021-03-01", "finished_at": None}]}

    def replace(self, *entries, fail=""):
        self.shelf = FakeShelf(*entries, fail=fail)
        client = HardcoverClient({"HARDCOVER_TOKEN": "token", "HARDCOVER_ENABLED": "true"})
        client.user_id, client.query = 5, self.shelf
        return client.replace_user_book("1", 2, "20")

    def test_the_entry_and_its_reads_move_and_the_wrong_book_goes(self):
        self.assertTrue(self.replace(self.WRONG))
        [entry] = self.shelf.entries
        copied = ("status_id", "privacy_setting_id", "date_added", "rating", "private_notes", "review_slate",
                  "review_has_spoilers", "reviewed_at")
        self.assertEqual({key: entry[key] for key in copied}, {key: self.WRONG[key] for key in copied})
        self.assertEqual((entry["book_id"], entry["edition_id"]), (2, 20))
        self.assertEqual(self.shelf.reads, [
            ("update_user_book_read", 'id: 500, object: {started_at: "2020-02-01", finished_at: "2020-02-10"}'),
            ("insert_user_book_read", 'user_book_id: 77, user_book_read: {started_at: "2021-03-01", finished_at: null}')])

    def test_a_read_the_wrong_book_never_had_is_not_left_behind(self):
        self.assertTrue(self.replace({**self.WRONG, "user_book_reads": []}))
        self.assertEqual(self.shelf.reads, [("delete_user_book_read", "id: 500")])

    def test_a_right_book_already_on_the_shelf_keeps_its_own_entry(self):
        right = {"id": 8, "book_id": 2, "status_id": 2}
        self.assertTrue(self.replace(self.WRONG, right))
        self.assertEqual(self.shelf.entries, [right])
        self.assertEqual(self.shelf.sent, ["GetBooksToSwap", "DeleteUserBook"])

    def test_the_wrong_book_stays_when_it_could_not_be_copied(self):
        for fail in ("GetBooksToSwap", "CopyUserBook", "CopyReads", "read error"):
            with self.subTest(fail=fail):
                self.assertFalse(self.replace(self.WRONG, fail=fail))
                self.assertIn(self.WRONG, self.shelf.entries)

    def test_nothing_happens_when_the_wrong_book_is_not_on_the_shelf(self):
        self.assertTrue(self.replace())
        self.assertEqual(self.shelf.sent, ["GetBooksToSwap"])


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


def test_a_failed_replacement_still_links_the_right_book(linked):
    linked.hardcover.replace_user_book.side_effect = RuntimeError("down")
    linked.storygraph.replace_book.side_effect = RuntimeError("down")
    assert linked.http.post("/link-hardcover/mine", json={"book_id": 2}).get_json()["success"]
    assert linked.http.post("/link-storygraph/mine", json={"book_id": "right"}).get_json()["success"]
    linked.hardcover.get_or_add_user_book.assert_called_once_with(2, None)
    linked.storygraph.add_to_read_if_untracked.assert_called_once_with("right")
    assert linked.db.get_hardcover_details("mine").hardcover_book_id == "2"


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
