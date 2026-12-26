"""StoryGraph's bot protection refusing BookBridge (#720)."""

import unittest
from unittest.mock import Mock, patch

import requests
from flask import Flask

from src.api import storygraph_routes
from src.api.storygraph_client import StorygraphClient
from src.services.integration_connection_probes import _test_storygraph
from src.utils.logging_utils import get_persistent_condition_logger

BOOK_ID = "3f52c921-5f2f-48ea-9837-cfb55d053c1e"
SEARCH_PAGE = f"""
<div class="book-title-author-and-series">
  <a href="/books/{BOOK_ID}">Dune</a><a href="/authors/frank-herbert">Frank Herbert</a>
</div>"""
BOOK_PAGE = """<meta name="csrf-token" content="tok">
<div class="book-title-author-and-series"><h3>Dune</h3><a href="/authors/frank-herbert">Frank Herbert</a></div>"""
CREDENTIALS = {
    "STORYGRAPH_ENABLED": "true",
    "STORYGRAPH_SESSION_COOKIE": "session",
    "STORYGRAPH_REMEMBER_USER_TOKEN": "remember",
    "__allow_global_fallback__": False,
}


def _response(status, text="", **headers):
    resp = requests.Response()
    resp.status_code = status
    resp._content = text.encode("utf-8")
    resp.headers.update({name.replace("_", "-"): value for name, value in headers.items()})
    return resp


CHALLENGE = _response(403, "<title>Just a moment...</title>", Server="cloudflare", cf_mitigated="challenge")


class FakeStoryGraph:
    """Answers as the live site did on 2026-12-26: browser user agents get Cloudflare's challenge."""

    def __init__(self, blocked_paths=()):
        self.blocked_paths = tuple(blocked_paths)
        self.signed_in = True

    def __call__(self, url, headers=None, **_kwargs):
        path = url.split("thestorygraph.com", 1)[1]
        if "Mozilla" in headers["User-Agent"] or path.startswith(self.blocked_paths):
            return CHALLENGE
        if path.startswith("/users/sign_in"):
            return _response(302, Location="/books/x") if self.signed_in else _response(200, "sign in")
        if path.startswith("/browse"):
            return _response(200, SEARCH_PAGE)
        if path.startswith("/books/"):
            return _response(200, BOOK_PAGE)
        return _response(200)


class StorygraphBlockedTestCase(unittest.TestCase):
    def setUp(self):
        condition = get_persistent_condition_logger()
        condition.reset()
        self.addCleanup(condition.reset)
        self.site = FakeStoryGraph()
        for method in ("get", "post"):
            patcher = patch(f"src.api.storygraph_client.requests.{method}", side_effect=lambda *a, **k: self.site(*a, **k))
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = StorygraphClient(CREDENTIALS)

    def block_everything(self):
        self.site = FakeStoryGraph(blocked_paths=("/",))


class TestStorygraphRequests(StorygraphBlockedTestCase):
    def test_storygraph_answers_the_way_bookbridge_identifies_itself(self):
        self.assertEqual(self.client.resolve_book_from_input("dune herbert")["book_id"], BOOK_ID)
        self.assertEqual(
            self.client.resolve_book_from_input(f"https://app.thestorygraph.com/books/{BOOK_ID}")["title"], "Dune")
        self.assertTrue(self.client.update_progress(BOOK_ID, 0.499))
        self.assertIsNone(self.client.block_message())

    def test_a_block_is_logged_with_its_status_once_until_it_lifts(self):
        self.block_everything()
        with self.assertLogs("src.api.storygraph_client", "INFO") as logs:
            self.assertFalse(self.client.update_progress(BOOK_ID, 0.499))
            self.assertFalse(self.client.update_progress(BOOK_ID, 0.6))
            self.site = FakeStoryGraph()
            self.assertTrue(self.client.update_progress(BOOK_ID, 0.6))

        self.assertEqual([r.getMessage() for r in logs.records], [
            "⚠️ StoryGraph is blocking BookBridge (HTTP 403): progress and linking wait until it stops",
            "✅ StoryGraph is accepting requests again (recovered after 2 occurrences)",
        ])

    def test_rate_limiting_counts_as_a_block_but_a_missing_book_does_not(self):
        for status, blocked in ((429, True), (404, False), (500, False)):
            with self.subTest(status=status):
                self.site = lambda *a, status=status, **k: _response(status)
                self.assertIsNone(self.client.get_book_details(BOOK_ID))
                self.assertEqual(bool(self.client.block_message()), blocked)


class TestStorygraphSettingsTest(StorygraphBlockedTestCase):
    def check(self):
        return _test_storygraph(True, "session", "remember")

    def test_passes_when_sign_in_and_search_both_load(self):
        self.assertEqual(self.check(), {"ok": True, "message": "StoryGraph session accepted"})

    def test_fails_when_only_the_sign_in_page_gets_through(self):
        self.site = FakeStoryGraph(blocked_paths=("/browse",))
        with self.assertRaisesRegex(Exception, r"^StoryGraph is blocking BookBridge \(HTTP 403\)"):
            self.check()

    def test_a_block_is_not_reported_as_bad_cookies(self):
        self.block_everything()
        with self.assertRaisesRegex(Exception, r"^StoryGraph is blocking BookBridge \(HTTP 403\)"):
            self.check()

    def test_cookies_that_do_not_sign_in_are_invalid(self):
        self.site.signed_in = False
        self.assertEqual(self.check(), {"ok": False, "message": "Invalid StoryGraph session cookies"})

    def test_missing_cookies(self):
        self.assertEqual(_test_storygraph(True, "", "remember"),
                         {"ok": False, "message": "Missing StoryGraph session cookies"})

    def test_cookies_can_be_tested_before_storygraph_is_switched_on(self):
        with patch.dict("os.environ", {"STORYGRAPH_ENABLED": "false"}):
            self.assertTrue(self.check()["ok"])


class TestStorygraphLinkWindow(StorygraphBlockedTestCase):
    def setUp(self):
        super().setUp()
        database = Mock()
        database.get_storygraph_details.return_value = None
        container = Mock()
        container.storygraph_client.return_value = self.client
        container.abs_client.return_value.get_item_details.return_value = {
            "media": {"metadata": {"title": "Dune", "authorName": "Frank Herbert"}}}
        for name, value in (("_database_service", database), ("_container", container)):
            patcher = patch.object(storygraph_routes, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        app = Flask(__name__)
        app.register_blueprint(storygraph_routes.storygraph_bp)
        self.http = app.test_client()

    def resolve(self, text):
        return self.http.get("/api/storygraph/resolve", query_string={"abs_id": "book", "input": text})

    def test_a_block_is_named_instead_of_could_not_find_book(self):
        self.block_everything()
        for text in ("dune herbert", BOOK_ID, f"https://app.thestorygraph.com/books/{BOOK_ID}", ""):
            with self.subTest(input=text):
                resp = self.resolve(text)
                self.assertEqual(resp.status_code, 502)
                self.assertEqual(
                    resp.get_json()["message"],
                    "StoryGraph is blocking BookBridge (HTTP 403). New cookies won't help; try again later.")

    def test_a_block_while_loading_editions_is_named(self):
        self.site = FakeStoryGraph(blocked_paths=(f"/books/{BOOK_ID}/editions",))
        resp = self.resolve("dune herbert")
        self.assertEqual(resp.status_code, 502)
        self.assertIn("StoryGraph is blocking BookBridge (HTTP 403)", resp.get_json()["message"])

    def test_a_search_with_no_results_still_says_so(self):
        self.site = lambda *a, **k: _response(200, "<html></html>")
        resp = self.resolve("no such book")
        self.assertEqual(resp.status_code, 404)
        self.assertIn("Could not find book", resp.get_json()["message"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
