"""Audiobookshelf podcast episodes stay out of the listening stats (#715)."""

import os
import unittest
from unittest.mock import MagicMock, patch

from src.api import api_clients
from src.api.api_clients import ABSClient
from src.web.reading_stats import _fetch_abs_stats_sessions


def _session(number, kind, seconds, date="2026-12-20"):
    podcast = kind == "podcast"
    return {
        "id": f"s{number}", "libraryItemId": "show" if podcast else "book", "mediaType": kind,
        "episodeId": f"e{number}" if podcast else None, "displayTitle": "A Show" if podcast else "A Book",
        "mediaMetadata": {"title": "A Show", "feedUrl": None} if podcast else {"title": "A Book", "authors": []},
        "date": date, "timeListening": seconds, "startedAt": 1_000_000, "updatedAt": 2_000_000 - number,
    }


def _stats(sessions):
    """What ABS answers for these sessions: every media type added up together."""
    stats = {"totalTime": 0, "items": {}, "days": {}, "recentSessions": sessions[:10]}
    for session in sessions:
        seconds = session["timeListening"]
        item = stats["items"].setdefault(
            session["libraryItemId"], {"id": session["libraryItemId"], "timeListening": 0,
                                       "mediaMetadata": session["mediaMetadata"]})
        item["timeListening"] += seconds
        stats["days"][session["date"]] = stats["days"].get(session["date"], 0) + seconds
        stats["totalTime"] += seconds
    return stats


class TestABSPodcastStats(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {"ABS_SERVER": "http://abs.example", "ABS_KEY": "token"})
        env.start()
        self.addCleanup(env.stop)
        page_size = patch.object(api_clients, "_ALL_SESSIONS_PAGE_SIZE", 4)
        page_size.start()
        self.addCleanup(page_size.stop)
        self.client = ABSClient()
        self.client.session = MagicMock()

    def _serve(self, sessions, sessions_status=200):
        def get(url, params=None, timeout=None):
            response = MagicMock(status_code=200, text="")
            if url.endswith("/listening-stats"):
                response.json.return_value = _stats(sessions)
            else:
                response.status_code = sessions_status
                start = params["page"] * params["itemsPerPage"]
                response.json.return_value = {"sessions": sessions[start:start + params["itemsPerPage"]]}
            return response
        self.client.session.get.side_effect = get

    def test_totals_days_books_and_recent_sessions_hold_audiobooks_only(self):
        # The newest page is all podcast, so the book sessions are only found by reading on.
        self._serve([_session(n, "podcast", 3600) for n in range(4)] + [
            _session(4, "book", 600), _session(5, "podcast", 60, date="2026-12-19"), _session(6, "book", 300, date="2026-12-18"),
        ])

        stats = self.client.get_listening_stats()

        self.assertEqual(stats["totalTime"], 900)
        self.assertEqual(stats["days"], {"2026-12-20": 600, "2026-12-18": 300})
        self.assertEqual({key: item["timeListening"] for key, item in stats["items"].items()}, {"book": 900})
        self.assertEqual([s["id"] for s in stats["recentSessions"]], ["s4", "s6"])

    def test_a_session_repeated_on_the_next_page_counts_once(self):
        # A listen that lands between two page reads pushes the last row onto the next page.
        rows = [_session(0, "podcast", 60)] + [_session(n, "book", 100) for n in (1, 2, 3, 3, 4)]
        self._serve(rows)

        self.assertEqual(self.client.get_listening_stats()["totalTime"], 400)

    def test_a_server_that_ignores_the_page_number_does_not_loop(self):
        rows = [_session(0, "podcast", 60)] + [_session(n, "book", 100) for n in (1, 2, 3)]
        self._serve(rows)
        serve = self.client.session.get.side_effect
        self.client.session.get.side_effect = lambda url, params=None, timeout=None: serve(
            url, params={**params, "page": 0} if params else None, timeout=timeout)

        self.assertEqual(self.client.get_listening_stats()["totalTime"], 300)

    def test_without_podcasts_the_abs_totals_are_used_as_they_are(self):
        sessions = [_session(n, "book", 600) for n in range(6)]
        self._serve(sessions)

        self.assertEqual(self.client.get_listening_stats(), _stats(sessions))
        self.assertEqual(self.client.session.get.call_count, 1)

    def test_unreadable_sessions_give_no_stats_rather_than_podcast_hours(self):
        self._serve([_session(0, "podcast", 3600), _session(1, "book", 600)], sessions_status=500)

        self.assertIsNone(self.client.get_listening_stats())


class TestStatsSessionPages(unittest.TestCase):
    def test_podcasts_are_dropped_without_ending_the_paging_early(self):
        client = MagicMock()
        client.get_listening_sessions.side_effect = [
            [_session(0, "podcast", 60), _session(1, "podcast", 60)], [_session(2, "book", 60)],
        ]

        self.assertEqual([s["id"] for s in _fetch_abs_stats_sessions(client, per_page=2, max_pages=5)], ["s2"])


if __name__ == "__main__":
    unittest.main()
