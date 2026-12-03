"""The Stats activity chart takes its text colours from the theme.

Hard-coded white axis labels, legend text and gridlines vanished on the day theme,
leaving only the legend's colour boxes floating above the bars.
"""

import re
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "templates" / "next" / "_stats_scripts.html"


class TestStatsChartTheme(unittest.TestCase):
    def setUp(self):
        source = SCRIPT.read_text(encoding="utf-8")
        start = source.index("function renderChart(")
        self.render_chart = source[start:source.index("\n    }\n", start)]
        self.source = source

    def test_chart_text_and_grid_follow_the_theme(self):
        self.assertNotRegex(self.render_chart, r"rgba\(255,\s*255,\s*255")
        for option in ("legend: { labels: { color: colors.text } }",
                       "ticks: { color: colors.text }",
                       "grid: { color: colors.grid }"):
            self.assertIn(option, self.render_chart)
        self.assertRegex(self.source, r'getPropertyValue\(name\)')
        self.assertRegex(self.source, r'read\("--text-2"')
        self.assertRegex(self.source, r'read\("--line"')

    def test_chart_redraws_when_the_theme_changes(self):
        self.assertTrue(re.search(
            r'observe\(document\.documentElement, \{ attributes: true, attributeFilter: \["data-theme"\] \}\)',
            self.source,
        ))
        self.assertIn('state.chart.update("none")', self.source)


if __name__ == "__main__":
    unittest.main()
