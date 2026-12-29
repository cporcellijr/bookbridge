"""Finding another book in the Hardcover and StoryGraph link windows (#722)."""

import re
import shutil
import subprocess
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from flask import Flask

from src.api import hardcover_routes, storygraph_routes
from src.api.hardcover_client import HardcoverClient

ROOT = Path(__file__).resolve().parents[1]
SG_ID = "e7155880-3ac5-4d00-a8d4-50be463fcb5c"


def _hit(book_id, title, author="Neil Gaiman", slug="slug", year=2001, series=()):
    return {"document": {"id": str(book_id), "title": title, "author_names": [author, "Someone Else"],
                         "slug": slug, "release_year": year, "series_names": list(series)}}


class FakeHardcover:
    """Answers the client's queries from a small shelf; a search returns `hits` in ranked order."""

    def __init__(self, books, hits=()):
        self.books, self.hits, self.calls = books, list(hits), []

    def __call__(self, query, variables=None):
        self.calls.append((query, variables))
        if "search(" in query:
            return {"search": {"results": {"hits": self.hits}}}
        if "$slug" in query:
            return {"books": [book for book in self.books if book["slug"] == variables["slug"]]}
        if "editions(" in query:
            return {"editions": [{"id": 5, "edition_format": "ebook"}]}
        book_id = variables.get("id", variables.get("bookId"))
        return {"books_by_pk": next((book for book in self.books if book["id"] == book_id), None)}


class HardcoverSearchTests(unittest.TestCase):
    ORWELL = {"id": 379760, "title": "1984", "slug": "1984", "cached_contributors": []}
    BY_ID = {"id": 1984, "title": "A Matter of Conscience", "slug": "a-matter-of-conscience",
             "cached_contributors": [{"author": {"name": "Some Author"}}]}

    def setUp(self):
        self.client = HardcoverClient({"HARDCOVER_TOKEN": "token", "HARDCOVER_ENABLED": "true"})
        self.database = Mock()
        self.database.get_hardcover_details.return_value = None
        self.database.get_book.side_effect = AssertionError("typed text must not fall back to the automatic match")
        container = Mock()
        container.hardcover_client.return_value = self.client
        for name, value in (("_database_service", self.database), ("_container", container)):
            patcher = patch.object(hardcover_routes, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        app = Flask(__name__)
        app.register_blueprint(hardcover_routes.hardcover_bp)
        self.http = app.test_client()

    def get(self, hardcover, **params):
        self.client.query = hardcover
        with patch.object(self.client, "is_configured", return_value=True):
            return self.http.get("/api/hardcover/resolve", query_string={"abs_id": "book", **params})

    def test_text_is_searched_as_typed_and_listed_in_ranked_order(self):
        hardcover = FakeHardcover([], [_hit(9, "American Gods: My Ainsel #1", year=None, series=["American Gods"]),
                                       _hit(3, "American Gods")])
        data = self.get(hardcover, input="American Gods: My Ainsel #1").get_json()
        self.assertFalse(data["found"])
        self.assertEqual([book["book_id"] for book in data["results"]], [9, 3])
        self.assertEqual(data["results"][0], {
            "book_id": 9, "title": "American Gods: My Ainsel #1", "author": "Neil Gaiman",
            "slug": "slug", "year": None, "series": "American Gods"})
        # "American Gods" alone is what the automatic match searched for, and it found the novel.
        self.assertEqual(hardcover.calls[0][1], {"query": "American Gods: My Ainsel #1"})
        self.assertEqual(len(hardcover.calls), 1)

    def test_a_number_offers_both_the_book_id_and_the_title(self):
        hardcover = FakeHardcover([self.BY_ID], [_hit(379760, "1984", "George Orwell")])
        results = self.get(hardcover, input="1984").get_json()["results"]
        self.assertEqual([(book["book_id"], book["author"]) for book in results],
                         [(1984, "Some Author"), (379760, "George Orwell")])

    def test_a_slug_comes_first_and_is_not_listed_twice(self):
        hardcover = FakeHardcover([{"id": 657, "title": "American Gods", "slug": "american-gods"}],
                                  [_hit(1, "Deuses Americanos"), _hit(657, "American Gods")])
        results = self.get(hardcover, input="american-gods").get_json()["results"]
        self.assertEqual([book["book_id"] for book in results], [657, 1])

    def test_a_single_match_and_a_picked_result_open_their_editions(self):
        shelf = [{"id": 9, "title": "My Ainsel", "slug": "my-ainsel", "cached_contributors": []}]
        for params in ({"input": "my ainsel comic"}, {"book_id": "9"}):
            with self.subTest(params=params):
                data = self.get(FakeHardcover(shelf, [_hit(9, "My Ainsel")]), **params).get_json()
                self.assertEqual((data["found"], data["book_id"], data["title"]), (True, 9, "My Ainsel"))
                self.assertEqual([edition["id"] for edition in data["editions"]], [5])

    def test_links_open_the_book_they_name(self):
        shelf = [self.ORWELL, self.BY_ID]
        for link, book_id in (("https://hardcover.app/books/1984", 379760),
                              ("https://hardcover.app/books/1984/editions/55?tab=x", 379760),
                              ("hardcover.app/books/a-matter-of-conscience", 1984),
                              ("https://hardcover.app/books/379760", 379760)):
            with self.subTest(link=link):
                self.assertEqual(self.get(FakeHardcover(shelf), input=link).get_json().get("book_id"), book_id)

    def test_no_match_says_so(self):
        response = self.get(FakeHardcover([]), input="no such book")
        self.assertEqual(response.status_code, 404)
        self.assertIn("Could not find book", response.get_json()["message"])


class StorygraphSearchTests(unittest.TestCase):
    def setUp(self):
        self.storygraph = Mock()
        self.storygraph.is_configured.return_value = True
        self.storygraph.block_message.return_value = None
        self.storygraph.get_book_rating.return_value = {}
        self.storygraph.get_book_editions_page.return_value = {"editions": [{"id": "ed"}], "has_more": False}
        self.storygraph.book_url.side_effect = lambda book_id: f"https://app.thestorygraph.com/books/{book_id}"
        self.database = Mock()
        self.database.get_storygraph_details.return_value = None
        container = Mock()
        container.storygraph_client.return_value = self.storygraph
        container.abs_client.return_value.get_item_details.return_value = {
            "media": {"metadata": {"title": "Automatic match"}}}
        for name, value in (("_database_service", self.database), ("_container", container)):
            patcher = patch.object(storygraph_routes, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        app = Flask(__name__)
        app.register_blueprint(storygraph_routes.storygraph_bp)
        self.http = app.test_client()

    def get(self, **params):
        return self.http.get("/api/storygraph/resolve", query_string={"abs_id": "book", **params})

    def test_several_matches_are_listed_instead_of_taking_the_first(self):
        found = [{"book_id": "a", "title": "Dune", "author": "Frank Herbert"},
                 {"book_id": "b", "title": "Dune Messiah", "author": "Frank Herbert"}]
        self.storygraph.search_books.return_value = found
        for text in ("Dune", "11/22/63"):
            with self.subTest(text=text):
                self.assertEqual(self.get(input=text).get_json(), {"found": False, "results": found})
        self.storygraph.resolve_book_from_input.assert_not_called()

    def test_a_single_match_opens_its_editions(self):
        self.storygraph.search_books.return_value = [{"book_id": SG_ID, "title": "My Ainsel", "author": "Neil Gaiman"}]
        data = self.get(input="my ainsel").get_json()
        self.assertEqual((data["found"], data["book_id"], data["editions"]), (True, SG_ID, [{"id": "ed"}]))
        self.assertEqual(data["url"], f"https://app.thestorygraph.com/books/{SG_ID}")

    def test_links_ids_and_picked_results_are_opened_directly(self):
        self.storygraph.resolve_book_from_input.return_value = {"book_id": SG_ID, "title": "My Ainsel"}
        for params in ({"input": SG_ID}, {"input": f"app.thestorygraph.com/books/{SG_ID}"}, {"book_id": SG_ID}):
            with self.subTest(params=params):
                self.assertTrue(self.get(**params).get_json()["found"])
        self.storygraph.search_books.assert_not_called()

    def test_text_without_a_match_does_not_show_the_automatic_match(self):
        self.storygraph.search_books.return_value = []
        self.storygraph.resolve_book.return_value = {"book_id": "auto", "title": "Automatic match"}
        self.assertEqual(self.get(input="no such book").status_code, 404)
        self.assertEqual(self.get().get_json()["book_id"], "auto")


class LinkWindowMarkupTests(unittest.TestCase):
    def test_both_interfaces_have_the_same_windows_with_the_search_above_the_scrolling_part(self):
        windows = []
        for path in ("templates/index.html", "templates/next/_book_scripts.html"):
            source = (ROOT / path).read_text(encoding="utf-8")
            for name, prefix in (("hardcover", "hc"), ("storygraph", "sg")):
                window = source.split(f'<div id="{name}-modal"', 1)[1].split("<script", 1)[0]
                order = [window.index(part) for part in (
                    f'id="{prefix}-input"', 'class="hc-modal-body"', f'id="{prefix}-filter"',
                    f'id="{prefix}-editions"', f'id="{prefix}-results-list"', 'class="hc-modal-footer"')]
                self.assertEqual(order, sorted(order), (path, name))
                windows.append(window)
            self.assertLess(source.index("tracker-link.js"), source.index("hardcover-modal.js"))
        self.assertEqual(windows[:2], windows[2:])

    def test_only_the_middle_of_a_window_scrolls(self):
        for path in ("templates/index.html", "static/css/next.css"):
            css = re.sub(r"\s+", " ", (ROOT / path).read_text(encoding="utf-8"))
            with self.subTest(path=path):
                self.assertRegex(css, r"\.hc-modal > \.hc-modal-content \{ display: flex; flex-direction: column;")
                self.assertRegex(css, r"\.hc-modal-content > \.hc-modal-body \{ flex: 0 1 auto; min-height: 0;")


@unittest.skipUnless(shutil.which("node"), "Node.js required for JS behavioral check")
class LinkWindowScriptTests(unittest.TestCase):
    def run_js(self, name, prefix, body):
        script = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const element = () => ({
    style: {}, dataset: {}, children: [], className: '', value: '', own: '',
    set textContent(text) { this.own = String(text); },
    get textContent() { return this.own + this.children.map(child => child.textContent).join(' '); },
    replaceChildren() { this.children.length = 0; },
    appendChild(child) { this.children.push(child); },
    matches(selector) { return selector.split(',').some(one => this.className.split(' ').includes(one.trim().slice(1))); },
    classList: { add() {}, remove() {} },
});
const elements = new Map();
const el = id => { if (!elements.has(id)) elements.set(id, element()); return elements.get(id); };
const requests = [], blocks = [];
const page = vm.createContext({
    document: { getElementById: el, createElement: element, createElementNS: () => ({ setAttribute() {}, appendChild() {} }),
        createTextNode: text => ({ textContent: text }),
        querySelectorAll: selector => el(selector.startsWith('#') ? selector.slice(1).split(' ')[0] : 'hc-editions').children },
    bbT: key => key, bbPlural: key => key,
    fetch: (url, options) => new Promise(resolve => (url.includes('/block/') ? blocks : requests).push({ url, options, resolve })),
});
for (const file of ['tracker-link', '""" + name + r"""-modal'])
    vm.runInContext(fs.readFileSync(`static/js/${file}.js`, 'utf8'), page);
const reply = (request, data, ok = true) => request.resolve({ ok, json: async () => data });
const shown = () => ['loading', 'found', 'results', 'error'].filter(state => el('""" + prefix + r"""-' + state).style.display === 'block');
const open = () => page.link""" + name.capitalize() + r"""({ stopPropagation() {}, currentTarget: { dataset: { absId: 'my book' } } });
(async () => {
""" + body.replace("{p}", prefix).replace("{Name}", name.capitalize()) + """
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
        result = subprocess.run(["node", "-e", script], cwd=ROOT, capture_output=True, text=True,
                                encoding="utf-8", timeout=15, check=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def each_window(self, body):
        for name, prefix in (("hardcover", "hc"), ("storygraph", "sg")):
            with self.subTest(window=name):
                self.run_js(name, prefix, body)

    def test_keeping_a_book_off_hardcover_shows_and_saves_the_readers_choice(self):
        self.run_js("hardcover", "hc", """
const settle = () => new Promise(resolve => setImmediate(resolve));
open();
assert.equal(el('hc-block').style.display, 'none');
assert.equal(blocks[0].url, '/api/hardcover/block/my%20book');
reply(blocks[0], { blocked: true });
await settle();
assert.deepEqual([el('hc-block').style.display, el('hc-blocked').checked], ['flex', true]);
for (const [saved, left] of [[true, false], [false, true]]) {
    const box = { checked: false };
    page.setHardcoverBlocked(box);
    const sent = blocks.at(-1);
    assert.deepEqual([sent.options.method, JSON.parse(sent.options.body), box.disabled], ['POST', { blocked: false }, true]);
    reply(sent, {}, saved);
    await settle();
    assert.deepEqual([box.checked, box.disabled], [left, false]);
}
open();
reply(blocks.at(-1), {}, false);
await settle();
assert.equal(el('hc-block').style.display, 'none');
""")

    def test_search_lists_books_and_a_pick_opens_its_editions(self):
        self.each_window("""
open();
reply(requests[0], { found: true, book_id: 1, title: 'Novel', linked_edition_id: null, editions: [{ id: 'n' }] });
await new Promise(setImmediate);
assert.deepEqual(shown(), ['found']);
el('{p}-input').value = ' My Ainsel ';
const search = page.search{Name}Books();
assert(requests[1].url.endsWith('abs_id=my%20book&input=My%20Ainsel'), requests[1].url);
reply(requests[1], { found: false, results: [
    { book_id: 9, title: 'My Ainsel #1', author: 'Neil Gaiman', year: 2017, series: 'American Gods' }, { book_id: 3 }] });
await search;
assert.deepEqual(shown(), ['results']);
assert.equal(el('{p}-link-btn').disabled, true);
const rows = el('{p}-results-list').children;
assert.deepEqual(rows.map(row => row.textContent), ['My Ainsel #1 Neil Gaiman 2017 American Gods', 'Unknown Title ']);
rows[0].onclick();
assert(requests[2].url.endsWith('&book_id=9'), requests[2].url);
reply(requests[2], { found: true, book_id: 9, title: 'My Ainsel #1', linked_edition_id: null, editions: [{ id: 'c' }] });
await new Promise(setImmediate);
assert.deepEqual(shown(), ['found']);
assert.equal(el('{p}-title').textContent, 'My Ainsel #1');
assert.equal(el('{p}-link-btn').disabled, false);
""")

    def test_a_slow_automatic_match_does_not_replace_the_search(self):
        self.each_window("""
open();
el('{p}-input').value = 'comic';
const search = page.search{Name}Books();
reply(requests[1], { found: false, results: [{ book_id: 9 }, { book_id: 3 }] });
await search;
reply(requests[0], { found: true, book_id: 1, title: 'Novel', editions: [] });
await new Promise(setImmediate);
assert.deepEqual(shown(), ['results']);
""")

    def test_filter_keeps_matching_editions_the_selected_one_and_no_edition(self):
        self.each_window("""
const editions = [['a', 'Hardcover', 'English'], ['b', 'Ebook', 'German'], ['c', 'Ebook', 'English'],
    ['d', 'Audiobook', 'French'], ['e', 'Paperback', 'English'], ['f', 'Ebook', 'French']]
    .map(([id, format, language]) => ({ id, format, language }));
const visible = () => el('{p}-editions').children.filter(row => row.style.display !== 'none').map(row => row.dataset.editionId);
open();
reply(requests[0], { found: true, book_id: 1, linked_edition_id: null, editions, has_more: true });
await new Promise(setImmediate);
assert.equal(el('{p}-filter').style.display, '');
el('{p}-filter').value = 'ebook english';
page.filterTrackerEditions('{p}');
assert.deepEqual(visible(), ['a', 'c', '']);
if ('{p}' === 'sg') {
    const more = page.loadMoreStorygraphEditions();
    reply(requests[1], { editions: [{ id: 'g', format: 'Ebook', language: 'English' }, { id: 'h', format: 'Audio' }], has_more: false });
    await more;
    assert.deepEqual(visible(), ['a', 'c', 'g', '']);
}
el('{p}-input').value = 'other';
const search = page.search{Name}Books();
reply(requests.at(-1), { found: true, book_id: 2, linked_edition_id: null, editions: editions.slice(0, 2) });
await search;
assert.equal(el('{p}-filter').value, '');
assert.equal(el('{p}-filter').style.display, 'none');
assert.deepEqual(visible(), ['a', 'b', '']);
""")

    def test_editions_can_be_chosen_from_the_keyboard_and_changes_are_announced(self):
        self.each_window("""
const rows = () => el('{p}-editions').children;
open();
assert.equal(el('{p}-status').textContent, 'Loading...');
reply(requests[0], { found: true, book_id: 1, title: 'Novel', linked_edition_id: null, editions: [{ id: 'a' }, { id: 'b' }] });
await new Promise(setImmediate);
assert.equal(el('{p}-status').textContent, 'Novel');
assert.deepEqual(rows().map(row => [row.type, row.ariaPressed]), [['button', 'true'], ['button', 'false'], ['button', 'false']]);
rows()[1].onclick();
assert.equal(rows()[1].ariaPressed, 'true');
assert.deepEqual([rows()[0].ariaPressed, rows()[2].ariaPressed], ['false', 'false']);
el('{p}-input').value = 'other';
let search = page.search{Name}Books();
reply(requests[1], { found: false, results: [{ book_id: 9 }, { book_id: 3 }] });
await search;
assert.equal(el('{p}-status').textContent, 'Choose a book');
search = page.search{Name}Books();
reply(requests[2], { found: false, message: 'Nothing there' });
await search;
assert.equal(el('{p}-status').textContent, 'Nothing there');
""")

    def test_linking_is_sent_once_and_says_why_it_failed(self):
        self.each_window("""
open();
reply(requests[0], { found: true, book_id: 1, title: 'Novel', linked_edition_id: null, editions: [{ id: 'a' }] });
await new Promise(setImmediate);
const button = el('{p}-link-btn');
const link = '{p}' === 'hc' ? page.linkSelectedEdition : page.linkSelectedStorygraphBook;
const linking = link();
assert.deepEqual([button.disabled, button.textContent], [true, 'Linking...']);
reply(requests[1], { error: 'The old book stays', not_moved: true }, false);
await linking;
assert.deepEqual(shown(), ['error']);
assert.match(el('{p}-error-msg').textContent, /^Your reading history could not be moved/);
assert.equal(el('{p}-status').textContent, el('{p}-error-msg').textContent);
assert.equal(button.textContent, 'Link Book');
""")


if __name__ == "__main__":
    unittest.main(verbosity=2)
