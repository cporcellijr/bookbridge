import shutil
import subprocess
import unittest
from pathlib import Path


@unittest.skipUnless(shutil.which("node"), "Node.js required for JS behavioral check")
class TestHardcoverModal(unittest.TestCase):
    def test_unavailable_linked_edition_requires_a_choice(self):
        script = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const element = () => ({
  style: {},
  dataset: {},
  children: [],
  replaceChildren() { this.children.length = 0; },
  appendChild(child) { this.children.push(child); },
  classList: { add() {}, remove() {} },
});
const elements = new Map();
const getElementById = id => {
  if (!elements.has(id)) elements.set(id, element());
  return elements.get(id);
};
const picker = vm.createContext({
  document: { getElementById, createElement: element, querySelectorAll: () => [] },
  bbT: key => key,
});
for (const file of ['tracker-link', 'hardcover-modal'])
  vm.runInContext(fs.readFileSync(`static/js/${file}.js`, 'utf8'), picker);

const editions = [{id: 9, format: 'Hardcover'}, {id: 7, format: 'Paperback'}];
const rows = () => getElementById('hc-editions').children;
const link = getElementById('hc-link-btn');

// Reopen the same modal after a previously selectable edition has disappeared.
picker.displayBookWithEditions({editions, linked_edition_id: '7'});
assert.deepEqual(rows().map(row => String(row.dataset.editionId)), ['9', '7', '']);
assert.match(rows()[1].className, /selected/);
assert.equal(link.disabled, false);

picker.displayBookWithEditions({editions, linked_edition_id: '42'});
assert.equal(picker.hardcoverModalState.selectedEditionId, null, 'No other edition should be preselected.');
assert.equal(link.disabled, true, 'Linking requires an explicit choice if the stored edition is absent.');
assert.equal(rows().some(row => row.className.includes('selected')), false);
rows()[0].onclick();
assert.equal(picker.hardcoverModalState.selectedEditionId, 9);
assert.equal(link.disabled, false);

picker.displayBookWithEditions({editions: [], linked_edition_id: '42'});
assert.equal(link.disabled, true);
rows()[0].onclick();
assert.equal(picker.hardcoverModalState.selectedEditionId, null);
assert.equal(link.disabled, false);

picker.displayBookWithEditions({editions, linked_edition_id: null});
assert.equal(picker.hardcoverModalState.selectedEditionId, 9);
assert.equal(link.disabled, false);

picker.displayBookWithEditions({editions: [], linked_edition_id: null});
assert.match(rows()[0].className, /selected/);
assert.equal(link.disabled, false);
"""
        result = subprocess.run(
            ["node", "-e", script],
            cwd=Path(__file__).resolve().parents[1],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
