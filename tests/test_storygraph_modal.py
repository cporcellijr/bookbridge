import shutil
import subprocess
import unittest
from pathlib import Path


@unittest.skipUnless(shutil.which("node"), "Node.js required for JS behavioral check")
class TestStorygraphModal(unittest.TestCase):
    def run_js(self, body):
        script = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const element = () => ({
    style: {}, dataset: {}, children: [], className: '',
    replaceChildren() { this.children.length = 0; },
    appendChild(child) { this.children.push(child); },
    classList: { add() {}, remove() {} },
    focus() {},
});
const elements = new Map();
const getElementById = id => {
    if (!elements.has(id)) elements.set(id, element());
    return elements.get(id);
};
let requests = [];
const picker = vm.createContext({
    document: {getElementById, createElement: element, querySelectorAll: () => []},
    bbT: (key, vals = {}) => key.replace(/\{(\w+)\}/g, (_, k) => vals[k] ?? '{' + k + '}'), bbPlural: (key, n) => key.replace('{count}', n),
    fetch: url => new Promise(resolve => requests.push({url, resolve})),
});
vm.runInContext(fs.readFileSync('static/js/storygraph-modal.js', 'utf8'), picker);
const state = picker.storygraphModalState;
const rows = () => getElementById('sg-editions').children;
const link = getElementById('sg-link-btn');
const more = getElementById('sg-load-more');
const book = (saved, editions = [{id: 'first', title: 'First', format: 'Digital'}]) =>
    ({found: true, book_id: 'book-1', linked_edition_id: saved, editions, has_more: true});
const reply = (data, ok = true) => requests.shift().resolve({ok, json: async () => data});
(async () => {
""" + body + """
})().catch(e => { console.error(e); process.exitCode = 1; });
"""
        result = subprocess.run(
            ["node", "-e", script], cwd=Path(__file__).resolve().parents[1],
            capture_output=True, text=True, timeout=15, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_saved_edition_on_second_page(self):
        self.run_js("""
picker.displayStorygraphBook(book('saved'));
assert.equal(link.disabled, true);
assert.equal(state.selectedEditionId, null);
assert(!rows().some(row => row.className.includes('selected')));
const pending = picker.loadMoreStorygraphEditions();
assert(requests[0].url.includes('page=2'));
reply({editions: [{id: 'first'}, {id: 'saved', title: 'Saved'}], has_more: false});
await pending;
assert.deepEqual(rows().map(row => row.dataset.editionId), ['first', 'saved', '']);
assert.equal(state.selectedEditionId, 'saved');
assert.equal(link.disabled, false);
assert.equal(more.style.display, 'none');
""")

    def test_explicit_none_and_failure_retry(self):
        self.run_js("""
picker.displayStorygraphBook(book('saved'));
rows()[1].onclick();
assert.equal(link.disabled, false);
let pending = picker.loadMoreStorygraphEditions();
reply({}, false);
await pending;
assert.equal(state.selectedEditionId, null);
assert.equal(more.disabled, false);
pending = picker.loadMoreStorygraphEditions();
assert(requests[0].url.includes('page=2'));
reply({editions: [{id: 'saved'}], has_more: true});
await pending;
assert.equal(state.selectedEditionId, null);
assert(rows()[2].className.includes('selected'));
pending = picker.loadMoreStorygraphEditions();
reply({editions: [{id: 'first'}, {id: 'saved'}], has_more: true});
await pending;
assert.equal(more.style.display, 'none');
""")

    def test_reopen_and_manual_lookup_ignore_old_pages(self):
        self.run_js("""
picker.displayStorygraphBook(book(null));
let pending = picker.loadMoreStorygraphEditions();
picker.closeStorygraphModal();
picker.openStorygraphModal();
picker.displayStorygraphBook({...book(null), book_id: 'new'});
reply({editions: [{id: 'old'}], has_more: false});
await pending;
assert.deepEqual(rows().map(row => row.dataset.editionId), ['first', '']);
pending = picker.loadMoreStorygraphEditions();
picker.showStorygraphManualInput();
getElementById('sg-input').value = 'other';
const lookup = picker.resolveStorygraphManualInput();
reply({editions: [{id: 'old'}], has_more: false});
await pending;
reply({...book(null, [{id: 'other'}]), book_id: 'other'});
await lookup;
assert.deepEqual(rows().map(row => row.dataset.editionId), ['other', '']);
""")

    def test_initial_defaults_and_metadata(self):
        self.run_js("""
const editions = [{id: 'first', title: 'Translated title', format: 'Paperback', language: 'French',
    pages: 321, publisher: 'Publisher', publication_date: '5 May 2025', isbn: '9781234567890'},
    {id: 'audio', title: 'Audio title', format: 'Audio', is_audio: true, audio_seconds: 3720}];
picker.displayStorygraphBook(book(null, editions));
assert.equal(state.selectedEditionId, 'first');
assert.equal(link.disabled, false);
assert.equal(rows()[0].children[1].children[0].textContent, 'Translated title');
assert.deepEqual(rows()[0].children[1].children[1].children.map(el => el.textContent),
    ['Paperback', 'French', '321 pages', 'Publisher', '5 May 2025', 'ISBN/UID: 9781234567890']);
assert.deepEqual(rows()[1].children[1].children[1].children.map(el => el.textContent), ['Audio', '1h 2m']);
picker.displayStorygraphBook(book('audio', editions));
assert.equal(state.selectedEditionId, 'audio');
assert.equal(link.disabled, false);
picker.displayStorygraphBook(book('missing', []));
assert.equal(link.disabled, true);
assert(!rows()[0].className.includes('selected'));
picker.displayStorygraphBook(book(null, []));
assert.equal(link.disabled, false);
assert(rows()[0].className.includes('selected'));
""")

    def test_explicit_edition_survives_page_and_duplicate_click(self):
        self.run_js("""
picker.displayStorygraphBook(book('saved'));
const pending = picker.loadMoreStorygraphEditions();
await picker.loadMoreStorygraphEditions();
assert.equal(requests.length, 1);
rows()[0].onclick();
reply({editions: [{id: 'saved'}, {id: 'later'}], has_more: true});
await pending;
assert.equal(state.selectedEditionId, 'first');
assert(rows()[0].className.includes('selected'));
assert.equal(link.disabled, false);
""")

    def test_stale_resolve_after_manual_lookup(self):
        self.run_js("""
const auto = picker.autoResolveStorygraphBook();
picker.showStorygraphManualInput();
getElementById('sg-input').value = 'new';
const manual = picker.resolveStorygraphManualInput();
requests[1].resolve({ok: true, json: async () => book(null, [{id: 'new'}])});
await manual;
reply(book(null, [{id: 'old'}]));
await auto;
assert.deepEqual(rows().map(row => row.dataset.editionId), ['new', '']);
""")

    def test_first_page_failure_is_translated_in_both_lookup_paths(self):
        self.run_js("""
const key = 'Failed to load StoryGraph editions';
const originalTranslate = picker.bbT;
picker.bbT = (text, vals) => text === key ? 'Localized edition error' : originalTranslate(text, vals);
const error = {found: false, message: key};
const auto = picker.autoResolveStorygraphBook();
reply(error, false);
await auto;
assert.equal(getElementById('sg-error-msg').textContent, 'Localized edition error');
assert.equal(getElementById('sg-error').style.display, 'block');
assert.equal(link.disabled, true);
picker.showStorygraphManualInput();
getElementById('sg-input').value = 'other';
const manual = picker.resolveStorygraphManualInput();
reply(error, false);
await manual;
assert.equal(getElementById('sg-error-msg').textContent, 'Localized edition error');
assert.equal(getElementById('sg-error').style.display, 'block');
assert.equal(link.disabled, true);
""")
