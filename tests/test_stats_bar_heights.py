"""Stats bar charts (Time of day, Year in review) give each bar a parent of known height.

A bar's height is a percentage. Its column used to be only as tall as its content
(the row's ``align-items: flex-end`` stops it stretching), so the percentage had
nothing to resolve against and every bar fell back to its 2px minimum.
"""

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "templates" / "next" / "_stats_scripts.html"
PAGES = [ROOT / "templates" / "next" / "stats.html", ROOT / "templates" / "stats.html"]


def _rule(css: str, selector: str) -> str:
    match = re.search(re.escape(selector) + r"\s*\{([^}]*)\}", css)
    return match.group(1) if match else ""


class TestStatsBarHeights(unittest.TestCase):
    def test_bars_sit_in_a_track_that_fills_the_column(self):
        for page in PAGES:
            with self.subTest(page=page.name):
                css = page.read_text(encoding="utf-8")
                self.assertIn("align-self: stretch", _rule(css, ".bar-col"))
                track = _rule(css, ".bar-track")
                self.assertIn("flex: 1", track)
                self.assertIn("min-height: 0", track)
                label = _rule(css, ".bar-label")
                self.assertIn("flex-shrink: 0", label)
                # Every label takes the same height, empty or not, so all bars share a baseline.
                self.assertIn("height: 14px", label)
                # Empty months/hours use the theme's line colour, not white.
                self.assertNotIn("255,255,255", _rule(css, ".bar-fill.muted"))

    def test_every_bar_is_wrapped_in_a_track(self):
        source = SCRIPT.read_text(encoding="utf-8")
        fills = re.findall(r'<div class="bar-fill\b', source)
        wrapped = re.findall(r'<div class="bar-track"><div class="bar-fill\b', source)
        self.assertGreaterEqual(len(fills), 1)
        self.assertEqual(len(wrapped), len(fills))


if __name__ == "__main__":
    unittest.main()
