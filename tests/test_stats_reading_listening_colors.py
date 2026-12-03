"""Stats charts tell reading from listening.

Time of day gains listening (from ABS sessions, or the bridge's own when ABS is not
configured), and Combined keeps each hour's reading and listening apart. The Year in
review and Time of day bars stack the two like Weekly activity, and the heatmap
blends reading blue into listening purple by each day's share.
"""

import re
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

from src.web import reading_stats

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = (ROOT / "templates" / "next" / "_stats_scripts.html").read_text(encoding="utf-8")
PAGES = [ROOT / "templates" / "next" / "stats.html", ROOT / "templates" / "stats.html"]
UTC = timezone.utc


def _epoch(text, tz=UTC):
    return int(datetime.fromisoformat(text).replace(tzinfo=tz).timestamp())


def _seconds_by_hour(buckets):
    return {row["hour"]: row["seconds"] for row in buckets if row["seconds"]}


class TestListeningHours(unittest.TestCase):
    def test_session_is_split_at_each_hour_it_runs_past(self):
        buckets = reading_stats._listening_hours([(_epoch("2026-04-07T10:30:00"), 3600)], UTC)
        self.assertEqual(_seconds_by_hour(buckets), {10: 1800, 11: 1800})

    def test_session_past_midnight_wraps_to_hour_zero(self):
        buckets = reading_stats._listening_hours([(_epoch("2026-04-07T23:45:00"), 1800)], UTC)
        self.assertEqual(_seconds_by_hour(buckets), {23: 900, 0: 900})

    def test_hours_are_local_to_the_stats_timezone(self):
        tz = ZoneInfo("America/New_York")
        buckets = reading_stats._listening_hours([(_epoch("2026-04-07T21:00:00", tz), 600)], tz)
        self.assertEqual(_seconds_by_hour(buckets), {21: 600})

    def test_undated_and_runaway_sessions(self):
        buckets = reading_stats._listening_hours(
            [(0, 600), (_epoch("2026-04-07T00:00:00"), 3 * 86400)], UTC,
        )
        self.assertEqual(sum(row["seconds"] for row in buckets), 86400)

    def test_abs_sessions_page_until_a_short_page(self):
        client = MagicMock()
        client.get_listening_sessions.side_effect = [
            [{"startedAt": 1_000_000, "timeListening": 60}, "junk"],
            [{"startedAt": 2_000_000, "timeListening": 30.5}, {"startedAt": 3_000_000}],
            [{"startedAt": 0, "timeListening": 99}],  # short page: undated, so skipped
        ]
        sessions = reading_stats._fetch_abs_stats_sessions(client, per_page=2, max_pages=5)
        intervals = reading_stats._abs_listening_intervals(sessions)
        self.assertEqual(intervals, [(1000, 60.0), (2000, 30.5), (3000, 0.0)])
        self.assertEqual(client.get_listening_sessions.call_count, 3)

    def test_abs_sessions_stop_at_the_page_cap_and_on_errors(self):
        capped = MagicMock()
        capped.get_listening_sessions.return_value = [{"startedAt": 1_000_000, "timeListening": 1}]
        reading_stats._fetch_abs_stats_sessions(capped, per_page=1, max_pages=3)
        self.assertEqual(capped.get_listening_sessions.call_count, 3)
        broken = MagicMock()
        broken.get_listening_sessions.return_value = None
        self.assertEqual(reading_stats._fetch_abs_stats_sessions(broken), [])

    def test_a_failure_leaves_an_empty_chart(self):
        web = MagicMock()
        web.database_service.get_listening_intervals.side_effect = RuntimeError("boom")
        with patch.object(reading_stats, "_web_server", return_value=web):
            buckets = reading_stats._build_listening_hour_histogram(None, UTC)
        self.assertEqual(len(buckets), 24)
        self.assertFalse(any(row["seconds"] for row in buckets))
        web.logger.warning.assert_called_once()

    def test_combined_keeps_reading_and_listening_apart(self):
        merged = reading_stats._merge_hour_histograms(
            [{"hour": 21, "seconds": 600}],
            [{"hour": 21, "seconds": 300, "pages": 4}, {"hour": 7, "seconds": 120, "pages": 1}, {"hour": 99, "seconds": 5}],
        )
        self.assertEqual(len(merged), 24)
        self.assertEqual(merged[21], {"hour": 21, "seconds": 900, "pages": 4, "readingSeconds": 300, "listeningSeconds": 600})
        self.assertEqual(merged[7]["listeningSeconds"], 0)
        self.assertEqual(merged[7]["seconds"], 120)
        self.assertEqual(reading_stats._merge_hour_histograms(None, None)[0]["seconds"], 0)


def _rule(css, selector):
    match = re.search(re.escape(selector) + r"\s*\{([^}]*)\}", css)
    return match.group(1) if match else ""


class TestChartColours(unittest.TestCase):
    def test_time_of_day_shows_on_every_tab(self):
        self.assertIn("const hourPanel = hourHistogramPanel(dataset);", SCRIPT)

    def test_heatmap_shows_on_every_tab(self):
        # Outside the per-tab branch, so Reading gets it too (beneath its calendar).
        self.assertIn(': `<div class="insights-grid">${hourPanel}${recentSessions(dataset)}</div>`}\n'
                      '                <div class="insights-grid">${heatmap(dataset)}</div>', SCRIPT)
        # The calendar fills its placeholder by marker, not by being the last panel on the page.
        self.assertIn('<section class="panel" data-calendar-panel>', SCRIPT)
        self.assertIn('querySelector("[data-calendar-panel]")', SCRIPT)
        self.assertNotIn(".insights-grid:last-child", SCRIPT)

    def test_both_bar_charts_and_the_heatmap_use_the_split(self):
        self.assertEqual(SCRIPT.count("${activityBar(h, max)}"), 1)
        self.assertEqual(SCRIPT.count("${activityBar(mo, max)}"), 1)
        self.assertIn('style="--mix:${cell.mix}%"', SCRIPT)
        self.assertIn("mix: listeningMix(entry)", SCRIPT)
        # The bars stack like Weekly activity: listening at the bottom, reading on top.
        self.assertIn('${seg("reading", reading)}${seg("listening", listening)}', SCRIPT)

    def test_colours_come_from_the_theme(self):
        for page in PAGES:
            with self.subTest(page=page.name):
                css = page.read_text(encoding="utf-8")
                self.assertIn("var(--reading)", _rule(css, ".bar-seg.reading"))
                self.assertIn("var(--listening)", _rule(css, ".bar-seg.listening"))
                cell = _rule(css, '.heatmap-cell[class*="level-"]')
                self.assertIn("var(--listening) var(--mix, 0%), var(--reading)", cell)
                self.assertIn("@supports not (color: color-mix(", css)
                self.assertIn("opacity: var(--strength)", css)
                for level in range(1, 5):
                    rule = _rule(css, f".heatmap-cell.level-{level}")
                    self.assertIn("--strength", rule)
                    # The old shades were fixed indigo and purple whatever the activity.
                    self.assertNotIn("rgba(", rule.split("box-shadow")[0])


if __name__ == "__main__":
    unittest.main()
