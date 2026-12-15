"""Tests for BookOrbit textUpdatedAt compare-and-set and freshness timestamp handling."""

import logging
import math
import os
import sys
import unittest
from unittest.mock import MagicMock, patch

_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from src.api.bookorbit_client import BookOrbitClient
from src.sync_clients.bookorbit_sync_client import BookOrbitSyncClient
from src.sync_clients.sync_client_interface import LocatorResult, ServiceState, UpdateProgressRequest
from src.utils.progress_metadata import parse_service_timestamp


class _Resp:
    def __init__(self, data=None, status_code=200):
        self._data = data
        self.status_code = status_code

    def json(self):
        return self._data


def _make_client():
    return BookOrbitClient(
        credentials={
            "BOOKORBIT_ENABLED": "true",
            "BOOKORBIT_SERVER": "http://mock-bookorbit",
            "BOOKORBIT_USER": "reader",
            "BOOKORBIT_PASSWORD": "secret",
        }
    )


def _make_book(**kwargs):
    book = MagicMock()
    defaults = {
        "abs_id": "abs-1",
        "ebook_source": "BookOrbit",
        "ebook_source_id": "42",
        "original_ebook_filename": None,
        "ebook_filename": "book.epub",
        "ebook_file_id": None,
    }
    defaults.update(kwargs)
    for k, v in defaults.items():
        setattr(book, k, v)
    return book


class TestBookOrbitTextUpdatedAt(unittest.TestCase):
    def test_get_ebook_progress_rich_exposes_text_updated_at(self):
        client = _make_client()
        payload = [
            {
                "fileId": 11,
                "cfi": "epubcfi(/6/8!/4/2:0)",
                "pageNumber": 24,
                "percentage": 47.73,
                "updatedAt": "2026-12-04T05:01:19.123Z",
                "textUpdatedAt": "2026-12-05T18:11:58.822Z",
                "koreaderProgress": "/body/DocFragment[2]/body/p[1]/text()[1].0",
            }
        ]
        with patch.object(client, "_make_request", return_value=_Resp(payload, 200)), \
             patch.object(client, "_resolve_primary_file_id", return_value=11):
            rich = client.get_ebook_progress_rich(42)

        self.assertIsNotNone(rich)
        self.assertAlmostEqual(rich["pct"], 0.4773)
        self.assertEqual(rich["updated_at"], "2026-12-04T05:01:19.123Z")
        self.assertEqual(rich["text_updated_at"], "2026-12-05T18:11:58.822Z")

    def test_get_ebook_progress_rich_defaults_text_updated_at_to_none_on_old_server_and_baseline(self):
        client = _make_client()
        old_payload = [
            {
                "fileId": 11,
                "cfi": None,
                "percentage": 12.5,
                "updatedAt": "2026-07-02T14:21:55.822Z",
            }
        ]
        with patch.object(client, "_make_request", return_value=_Resp(old_payload, 200)), \
             patch.object(client, "_resolve_primary_file_id", return_value=11):
            rich = client.get_ebook_progress_rich(42)
        self.assertIn("text_updated_at", rich)
        self.assertIsNone(rich["text_updated_at"])

        with patch.object(client, "_make_request", return_value=_Resp(None, 204)):
            baseline = client.get_ebook_progress_rich(42)
        self.assertIn("text_updated_at", baseline)
        self.assertIsNone(baseline["text_updated_at"])
        self.assertIsNone(baseline["updated_at"])

    def test_sync_client_uses_newer_text_updated_at_over_updated_at(self):
        bo = MagicMock()
        bo.is_configured.return_value = True
        bo.get_book_by_id.return_value = {"id": 42, "title": "Test"}
        bo.get_ebook_progress_rich.return_value = {
            "pct": 0.4773,
            "cfi": "epubcfi(/6/8!)",
            "updated_at": "2026-12-04T05:01:19.123Z",
            "text_updated_at": "2026-12-05T18:11:58.822Z",
            "file_id": 11,
            "page_number": 24,
            "koreader_progress": "/body/DocFragment[2]/body/p[1]/text()[1].0",
        }
        sc = BookOrbitSyncClient(bo, ebook_parser=None)
        state = sc.get_service_state(_make_book(), prev_state=None)

        self.assertIsNotNone(state)
        expected = parse_service_timestamp("2026-12-05T18:11:58.822Z")
        self.assertAlmostEqual(state.current["service_updated_at"], expected, places=3)

    def test_sync_client_uses_updated_at_when_newer_than_text_updated_at(self):
        bo = MagicMock()
        bo.is_configured.return_value = True
        bo.get_book_by_id.return_value = {"id": 42, "title": "Test"}
        bo.get_ebook_progress_rich.return_value = {
            "pct": 0.60,
            "cfi": "epubcfi(/6/10!)",
            "updated_at": "2026-12-06T09:00:00.500Z",
            "text_updated_at": "2026-12-05T18:11:58.822Z",
            "file_id": 11,
        }
        sc = BookOrbitSyncClient(bo, ebook_parser=None)
        state = sc.get_service_state(_make_book(), prev_state=None)

        expected = parse_service_timestamp("2026-12-06T09:00:00.500Z")
        self.assertAlmostEqual(state.current["service_updated_at"], expected, places=3)

    def test_sync_client_uses_text_updated_at_when_updated_at_is_none(self):
        bo = MagicMock()
        bo.is_configured.return_value = True
        bo.get_book_by_id.return_value = {"id": 42, "title": "Test"}
        bo.get_ebook_progress_rich.return_value = {
            "pct": 0.30,
            "cfi": None,
            "updated_at": None,
            "text_updated_at": "2026-12-05T18:11:58.001Z",
            "file_id": 11,
        }
        sc = BookOrbitSyncClient(bo, ebook_parser=None)
        state = sc.get_service_state(_make_book(), prev_state=None)

        expected = parse_service_timestamp("2026-12-05T18:11:58.001Z")
        self.assertAlmostEqual(state.current["service_updated_at"], expected, places=3)

    def test_sync_client_handles_missing_malformed_equal_and_timezone_timestamps(self):
        bo = MagicMock()
        bo.is_configured.return_value = True
        bo.get_book_by_id.return_value = {"id": 42, "title": "Test"}
        sc = BookOrbitSyncClient(bo, ebook_parser=None)

        # Older mock dict without text_updated_at key
        bo.get_ebook_progress_rich.return_value = {
            "pct": 0.25,
            "cfi": None,
            "updated_at": "2026-12-04T05:01:19.000Z",
        }
        state = sc.get_service_state(_make_book(), prev_state=None)
        self.assertAlmostEqual(
            state.current["service_updated_at"],
            parse_service_timestamp("2026-12-04T05:01:19.000Z"),
            places=3,
        )

        # Non-vacuous bool rejection: only bool present -> service_updated_at must be omitted
        for bad_pair in (
            {"updated_at": None, "text_updated_at": True},
            {"updated_at": True, "text_updated_at": None},
            {"updated_at": math.inf, "text_updated_at": "inf"},
            {"updated_at": math.nan, "text_updated_at": "NaN"},
            {"updated_at": None, "text_updated_at": "not-a-timestamp"},
        ):
            bo.get_ebook_progress_rich.return_value = {"pct": 0.25, "cfi": None, **bad_pair}
            state = sc.get_service_state(_make_book(), prev_state=None)
            self.assertNotIn("service_updated_at", state.current, f"Failed for {bad_pair}")

        # Timezone offsets compared in UTC epoch (+09:00 is 9h behind UTC wall clock)
        bo.get_ebook_progress_rich.return_value = {
            "pct": 0.5,
            "cfi": None,
            "updated_at": "2026-12-05T10:00:00.000Z",
            "text_updated_at": "2026-12-05T18:00:00.000+09:00",  # 09:00:00Z -> older
        }
        state = sc.get_service_state(_make_book(), prev_state=None)
        self.assertAlmostEqual(
            state.current["service_updated_at"],
            parse_service_timestamp("2026-12-05T10:00:00.000Z"),
            places=3,
        )

        # Equal instants across different timezones
        bo.get_ebook_progress_rich.return_value = {
            "pct": 0.5,
            "cfi": None,
            "updated_at": "2026-12-05T10:00:00.000Z",
            "text_updated_at": "2026-12-05T19:00:00.000+09:00",  # 10:00:00Z -> equal
        }
        state = sc.get_service_state(_make_book(), prev_state=None)
        self.assertAlmostEqual(
            state.current["service_updated_at"],
            parse_service_timestamp("2026-12-05T10:00:00.000Z"),
            places=3,
        )

    def test_parse_service_timestamp_rejects_bool_non_finite_epoch_zero_and_accepts_lowercase_z(self):
        for bad in (None, True, False, 0, -1, float("nan"), float("inf"), float("-inf"), "nan", "Infinity", 10**400, "1970-01-01T00:00:00Z", "1969-12-31T23:59:59Z"):
            self.assertIsNone(parse_service_timestamp(bad), f"Expected None for {bad!r}")

        lower_z = parse_service_timestamp("2026-12-05T18:11:58.123z")
        upper_z = parse_service_timestamp("2026-12-05T18:11:58.123Z")
        self.assertIsNotNone(lower_z)
        self.assertEqual(lower_z, upper_z)

    def test_end_to_end_edited_at_uses_text_updated_at_and_preserves_service_updated_at(self):
        client = _make_client()
        captured = {}

        def fake_request(method, endpoint, payload=None):
            if method == "GET" and endpoint == "/api/v1/books/42/progress":
                return _Resp(
                    [
                        {
                            "fileId": 11,
                            "cfi": "epubcfi(/6/8!)",
                            "percentage": 47.73,
                            "updatedAt": "2026-12-04T05:01:19.123Z",
                            "textUpdatedAt": "2026-12-05T18:11:58.999Z",
                        }
                    ],
                    200,
                )
            if method == "PUT" and endpoint == "/api/v1/reading-progress":
                captured["payload"] = payload
                return _Resp(
                    {
                        "results": [
                            {
                                "status": "saved",
                                "progress": {
                                    "percentage": 55.0,
                                    "updatedAt": "2026-12-05T18:12:00.250Z",
                                    "text": {"updatedAt": "2026-12-05T18:12:00.500Z"},
                                },
                            }
                        ]
                    },
                    200,
                )
            raise AssertionError(f"Unexpected request: {method} {endpoint}")

        client.get_book_by_id = MagicMock(return_value={"id": 42, "ebookFileId": 11, "title": "Dune"})
        client._resolve_primary_file_id = MagicMock(return_value=11)
        client._make_request = MagicMock(side_effect=fake_request)

        sc = BookOrbitSyncClient(client, ebook_parser=None)
        book = _make_book()
        state = sc.get_service_state(book, prev_state=None)
        self.assertTrue(state.is_configured)
        req = UpdateProgressRequest(
            locator_result=LocatorResult(percentage=0.55, cfi="epubcfi(/6/12!)"),
            current_state=state,
        )
        with patch("src.services.write_tracker.record_write"):
            res = sc.update_progress(book, req)

        self.assertTrue(res.success)
        self.assertFalse(res.skipped)
        write = captured["payload"]["writes"][0]
        self.assertEqual(write["editedAt"], "2026-12-05T18:11:58.999Z")
        self.assertAlmostEqual(
            res.updated_state["service_updated_at"],
            parse_service_timestamp("2026-12-05T18:12:00.500Z"),
            places=3,
        )

    def test_edited_at_truncates_sub_millisecond_without_overshooting_bookorbit(self):
        client = _make_client()
        captured = {}

        def fake_request(method, endpoint, payload=None):
            captured["payload"] = payload
            return _Resp({"results": [{"status": "saved"}]}, 200)

        sub_ms_ts = parse_service_timestamp("2026-12-05T18:11:58.123999Z")
        with patch.object(client, "_resolve_primary_file_id", return_value=11), \
             patch.object(client, "_make_request", side_effect=fake_request):
            ok = client.update_ebook_progress(
                {"id": 42, "ebookFileId": 11, "title": "Dune"},
                0.5,
                None,
                edited_at=sub_ms_ts,
            )

        self.assertTrue(ok)
        self.assertEqual(captured["payload"]["writes"][0]["editedAt"], "2026-12-05T18:11:58.123Z")

    def test_superseded_logs_nested_and_flat_text_updated_at_and_returns_skipped_sync_result(self):
        client = _make_client()
        client.get_book_by_id = MagicMock(return_value={"id": 42, "ebookFileId": 11, "title": "Dune"})
        edited_ts = parse_service_timestamp("2026-12-04T05:10:00.000Z")

        # 1. Nested progress.text.updatedAt newer than progress.updatedAt
        superseded_nested = {
            "results": [
                {
                    "fileId": 11,
                    "status": "superseded",
                    "progress": {
                        "percentage": "62.5",
                        "updatedAt": "2026-12-04T05:01:19.000Z",
                        "text": {
                            "cfi": "epubcfi(/6/14!)",
                            "page": 88,
                            "updatedAt": "2026-12-05T18:11:58.000Z",
                        },
                    },
                }
            ]
        }
        sc = BookOrbitSyncClient(client, ebook_parser=None)
        book = _make_book()
        current_state = ServiceState(
            current={"pct": 0.4, "service_updated_at": edited_ts},
            previous_pct=0.0,
            delta=0.4,
            threshold=0.01,
            is_configured=True,
            display=("BookOrbit", ""),
            value_formatter=str,
        )
        req = UpdateProgressRequest(
            locator_result=LocatorResult(percentage=0.5, cfi="epubcfi(/6/8!)"),
            current_state=current_state,
        )
        with patch.object(client, "_resolve_primary_file_id", return_value=11), \
             patch.object(client, "_make_request", return_value=_Resp(superseded_nested, 200)), \
             self.assertLogs("src.api.bookorbit_client", level=logging.INFO) as cm:
            res = sc.update_progress(book, req)

        self.assertTrue(res.success)
        self.assertTrue(res.skipped)
        self.assertIsNone(res.location)
        self.assertEqual(res.updated_state, {})
        joined = "\n".join(cm.output)
        self.assertIn("2026-12-05T18:11:58.000Z", joined)
        self.assertIn("62.5%", joined)
        self.assertIn("2026-12-04T05:10:00.000Z", joined)

        # 2. Empty text dict alongside flat textUpdatedAt still picks textUpdatedAt
        superseded_flat = {
            "results": [
                {
                    "fileId": 11,
                    "status": "superseded",
                    "progress": {
                        "percentage": 70.0,
                        "updatedAt": "2026-12-04T05:01:19.000Z",
                        "text": {},
                        "textUpdatedAt": "2026-12-05T19:00:00.000Z",
                    },
                }
            ]
        }
        with patch.object(client, "_resolve_primary_file_id", return_value=11), \
             patch.object(client, "_make_request", return_value=_Resp(superseded_flat, 200)), \
             self.assertLogs("src.api.bookorbit_client", level=logging.INFO) as cm2:
            ok = client.update_ebook_progress(
                {"id": 42, "ebookFileId": 11, "title": "Dune"},
                0.5,
                None,
                edited_at=edited_ts,
            )
        self.assertFalse(ok)
        self.assertIn("2026-12-05T19:00:00.000Z", "\n".join(cm2.output))

    def test_edited_at_guards_overflow_non_positive_bool_and_malformed_superseded_progress(self):
        client = _make_client()

        for bad_edited in (math.nan, math.inf, -math.inf, True, False, 0, -1.0, 1e12, 1e15, 1e308, 253402300800.0, 10**400, "12345"):
            captured = {}

            def fake_request(method, endpoint, payload=None):
                captured["payload"] = payload
                return _Resp({"results": [{"status": "superseded", "progress": None}]}, 200)

            with patch.object(client, "_resolve_primary_file_id", return_value=11), \
                 patch.object(client, "_make_request", side_effect=fake_request), \
                 self.assertLogs("src.api.bookorbit_client", level=logging.INFO) as cm:
                ok = client.update_ebook_progress(
                    {"id": 42, "ebookFileId": 11, "title": "Dune"},
                    0.5,
                    None,
                    edited_at=bad_edited,
                )

            self.assertFalse(ok)
            self.assertNotIn("editedAt", captured["payload"]["writes"][0], f"Failed for {bad_edited!r}")
            joined = "\n".join(cm.output)
            self.assertIn("0.0%", joined)
            self.assertIn("at None", joined)
            self.assertIn("read it at None", joined)

    def test_latest_timestamp_str_edge_cases_and_non_dict_current_state(self):
        # Unparseable fallback, whitespace/bool/nan/list/huge-int skipping, and equal-instant tie-breaking
        self.assertEqual(BookOrbitClient._latest_timestamp_str("raw-ts", None), "raw-ts")
        self.assertEqual(BookOrbitClient._latest_timestamp_str("   ", True, float("nan"), [], {}, 10**400, "raw-ts"), "raw-ts")
        self.assertEqual(
            BookOrbitClient._latest_timestamp_str("raw-ts", "2026-12-05T10:00:00.000Z"),
            "2026-12-05T10:00:00.000Z",
        )
        self.assertEqual(
            BookOrbitClient._latest_timestamp_str("2026-12-05T10:00:00.000Z", "2026-12-05T19:00:00.000+09:00"),
            "2026-12-05T10:00:00.000Z",
        )
        self.assertIsNone(BookOrbitClient._latest_timestamp_str(None, True, float("nan"), float("inf"), [], "   "))

        # SyncClient.update_progress handles current_state.current=None safely
        bo = MagicMock()
        bo.get_book_by_id.return_value = {"id": 42, "title": "Dune"}
        bo.update_ebook_progress.return_value = True
        sc = BookOrbitSyncClient(bo, ebook_parser=None)
        req = UpdateProgressRequest(
            locator_result=LocatorResult(percentage=0.5),
            current_state=ServiceState(
                current=None,
                previous_pct=0.0,
                delta=0.0,
                threshold=0.01,
                is_configured=True,
                display=("BookOrbit", ""),
                value_formatter=str,
            ),
        )
        with patch("src.services.write_tracker.record_write"):
            res = sc.update_progress(_make_book(), req)
        self.assertTrue(res.success)
        _, kwargs = bo.update_ebook_progress.call_args
        self.assertIsNone(kwargs["edited_at"])


if __name__ == "__main__":
    unittest.main()
