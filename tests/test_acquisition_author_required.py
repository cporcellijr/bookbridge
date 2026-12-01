"""The request dialog asks for an author: without one (or an ISBN) an arriving copy
can never be recognised, as a request titled with the search text "Ignite  Chase Kilgore" showed."""

import shutil
import subprocess
from pathlib import Path

import pytest

TEMPLATE = Path(__file__).parent.parent / "templates" / "next" / "_acquisition_scripts.html"


def _missing_author(authors, isbn):
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js not installed")
    text = TEMPLATE.read_text(encoding="utf-8")
    start = text.index("function acqMissingAuthor")
    fn = text[start:text.index("function acqSelection")]
    script = f"{fn}\nconsole.log(JSON.stringify(acqMissingAuthor({authors!r}, {isbn!r})));"
    out = subprocess.run([node, "-e", script], capture_output=True, text=True, timeout=15)
    assert out.returncode == 0, out.stdout + out.stderr
    return out.stdout.strip() == "true"


def test_request_without_author_or_isbn_is_held_back():
    assert _missing_author("", "")
    assert _missing_author("   ", "")


def test_author_or_isbn_is_enough():
    assert not _missing_author("Chase Kilgore", "")
    assert not _missing_author("", "9781234567897")


def test_both_submit_paths_check_the_author():
    text = TEMPLATE.read_text(encoding="utf-8")
    for start in ("async function submitAcq", "async function submitShelfmark"):
        body = text[text.index(start):]
        assert "acqMissingAuthor(" in body[:body.index("fetch(")], start
