"""The Last 12 months heatmap gets a full-width row and theme-coloured empty days.

Sharing a row with Recent sessions left it about 22 of its 53 weeks wide, scrolled
to the current week with no visible hint, and its empty days were near-transparent
white, invisible on the day theme.
"""

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = (ROOT / "templates" / "next" / "_stats_scripts.html").read_text(encoding="utf-8")
PAGES = [ROOT / "templates" / "next" / "stats.html", ROOT / "templates" / "stats.html"]


def _rule(css: str, selector: str) -> str:
    match = re.search(re.escape(selector) + r"\s*\{([^}]*)\}", css)
    return match.group(1) if match else ""


class TestStatsHeatmapLayout(unittest.TestCase):
    def test_classic_stats_tracks_shrink_to_the_viewport(self):
        css = (ROOT / "templates" / "stats.html").read_text(encoding="utf-8")
        self.assertIn("grid-template-columns: minmax(0, 1fr)", _rule(css, ".dashboard-shell"))
        narrow_css = css.split("@media (max-width: 1100px)", 1)[1]
        self.assertIn("grid-template-columns: minmax(0, 1fr)", _rule(narrow_css, ".insights-grid"))

    def test_heatmap_has_its_own_row(self):
        self.assertIn('<div class="insights-grid">${heatmap(dataset)}</div>', SCRIPT)
        self.assertIn('<div class="insights-grid">${hourPanel}${recentSessions(dataset)}</div>', SCRIPT)
        # The reading tab keeps Recent sessions beside its calendar.
        self.assertIn('${recentSessions(dataset)}${calendarPanelSkeleton()}', SCRIPT)

    def test_lone_panel_spans_the_row_and_cells_follow_the_theme(self):
        for page in PAGES:
            with self.subTest(page=page.name):
                css = page.read_text(encoding="utf-8")
                self.assertIn("grid-column: 1 / -1", _rule(css, ".insights-grid > :only-child"))
                cell = _rule(css, ".heatmap-cell")
                self.assertIn("background: var(--border)", cell)
                self.assertNotIn("255,255,255", cell)
                self.assertNotIn("255,255,255", _rule(css, ".heatmap-cell.is-clickable:focus-visible"))
                # Recent sessions now sits in the narrower column: long titles truncate inside the panel.
                self.assertIn("minmax(0, 1fr)", _rule(css, ".recent-list"))
                self.assertIn("flex: 1 1 0", _rule(css, ".recent-main"))
                # The list scrolls inside a panel as tall as its neighbour.
                self.assertIn("overflow-y: auto", _rule(css, ".recent-panel .recent-list"))
                # Phones stack the card; wrapping there let a long title set the card's width.
                self.assertIn("flex-wrap: nowrap", css)


if __name__ == "__main__":
    unittest.main()
