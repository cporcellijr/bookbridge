"""Both interfaces use the same reset dialog and only confirmation sends a POST."""

import shutil
import subprocess
from pathlib import Path

import pytest
from jinja2 import Environment, FileSystemLoader

ROOT = Path(__file__).resolve().parents[1]


def test_both_interfaces_share_the_reset_dialog():
    for path in ("index.html", "next/_book_scripts.html"):
        source = (ROOT / "templates" / path).read_text(encoding="utf-8")
        assert source.count('{% include "next/_reset_confirmation_script.html" %}') == 1
        assert "function clearPosition(" not in source


def test_reset_dialog_cancel_and_confirm():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js required for confirmation behavior check")
    env = Environment(loader=FileSystemLoader(ROOT / "templates"),
                      extensions=["jinja2.ext.i18n"], autoescape=True)
    env.install_null_translations(newstyle=True)
    script = env.get_template("next/_reset_confirmation_script.html").render()
    harness = r"""
const assert = require('node:assert/strict');
let requests = [], posts = [], dialogs = [], alerts = [], savedMode = 'progress', linked = true;
class Element {
    constructor(tag) {
        this.tag = tag;
        this.style = {};
        this.children = [];
        this.listeners = {};
    }
    setAttribute() {}
    addEventListener(name, callback) { this.listeners[name] = callback; }
    append(...children) { this.children.push(...children); }
    appendChild(child) { this.append(child); }
    showModal() { dialogs.push(this); }
    focus() {}
    close() { this.listeners.close?.(); }
    remove() { this.removed = true; }
    submit() {
        posts.push({action: this.action, method: this.method,
                    fields: this.children.map(c => [c.name, c.value])});
    }
}
const document = {createElement: tag => new Element(tag), body: new Element('body')};
const alert = message => alerts.push(message);
const fetch = async (url, options) => {
    requests.push([url, options]);
    return {ok: savedMode !== 'unavailable', json: async () => ({mode: savedMode, bookorbit_linked: linked})};
};
(async () => {
    await clearPosition('bookorbit:123');
    assert.equal(requests[0][0], '/api/books/bookorbit%3A123/reset-preview');
    assert.equal(requests[0][1].cache, 'no-store');
    assert.match(dialogs[0].children[0].textContent, /won't request deletion/);
    assert.deepEqual(dialogs[0].children.slice(1).map(el => el.textContent), ['Cancel', 'Reset']);
    dialogs[0].children[1].listeners.click();
    assert.equal(posts.length, 0);
    assert.equal(dialogs[0].removed, true);

    savedMode = 'state';
    await clearPosition('bookorbit:123');
    assert.match(dialogs[1].children[0].textContent, /delete your progress, reading sessions, page statistics and reading history/);
    assert.deepEqual(dialogs[1].children.slice(1).map(el => el.textContent), ['Cancel', 'Reset']);
    dialogs[1].children[2].listeners.click();
    dialogs[1].children[2].listeners.click();
    assert.deepEqual(posts, [{action: '/clear-progress/bookorbit%3A123', method: 'POST',
                              fields: [['confirmed_bookorbit_mode', 'state']]}]);

    linked = false;
    for (const choice of ['progress', 'state']) {
        savedMode = choice;
        await clearPosition('bookorbit:123');
        assert.equal(dialogs.at(-1).children[0].textContent, 'Clear all progress for this book?');
        dialogs.at(-1).children[1].listeners.click();
    }
    linked = undefined;
    await clearPosition('bookorbit:123');
    assert.equal(dialogs.length, 4);
    assert.equal(posts.length, 1);
    assert.equal(alerts.length, 1);

    savedMode = 'unavailable';
    await clearPosition('bookorbit:123');
    assert.equal(dialogs.length, 4);
    assert.equal(posts.length, 1);
    assert.equal(alerts.length, 2);
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
    result = subprocess.run([node, "-e", script + "\n" + harness],
                            capture_output=True, text=True, encoding="utf-8", timeout=15)
    assert result.returncode == 0, result.stdout + result.stderr
