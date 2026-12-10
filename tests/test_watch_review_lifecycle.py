"""Watch suggestion lifecycle: consumed approvals, arrivals, ordinary mappings, throttles."""

import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock

from src.db.database_service import DatabaseService
from src.db.models import Book, PendingSuggestion
from src.services.shelf_watch_service import ShelfWatchService, clear_shelf_watch_throttle

KEY = "watch:bookorbit:2680"


def _match(bid: int) -> dict:
    return {"bridge_key": f"bookorbit:{bid}", "audio_source": "BookOrbit", "audio_source_id": str(bid),
            "audio_provider_book_id": str(bid), "audio_title": "T", "score": 80.0}


def _row(origin: str = "shelf_watch", matches=(5387, 5388), **meta) -> PendingSuggestion:
    base = {"source_name": "BookOrbit", "grimmory_id": "2680", "grimmory_filename": "T.epub", "ebook_file_id": 26801}
    return PendingSuggestion(
        source_id=KEY, title="T", origin=origin, matches_json=json.dumps([_match(m) for m in matches]),
        origin_metadata_json=json.dumps({**base, **meta}),
    )


class WatchLifecycleBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.db = DatabaseService(os.path.join(self.tmp, "t.db"))
        self.user = self.db.create_user("reader", "pw", role="user")
        self.other = self.db.create_user("other", "pw", role="user")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def book(self, abs_id="bookorbit:5387", ebook_id="2680", file_id="26801") -> Book:
        return self.db.save_book(Book(
            abs_id=abs_id, abs_title="T", user_id=self.user.id, audio_source="BookOrbit",
            audio_source_id=abs_id.split(":")[1], audio_provider_book_id=abs_id.split(":")[1],
            ebook_source="BookOrbit", ebook_source_id=ebook_id, ebook_source_file_id=file_id,
            ebook_filename="T.epub", kosync_doc_id="hash", status="active"))


class TestConsumedApproval(WatchLifecycleBase):
    def test_consumed_approval_does_not_block_a_fresh_suggestion(self):
        self.assertTrue(self.db.save_watch_suggestion(_row(), user_id=self.user.id))
        self.assertTrue(self.db.set_watch_suggestion_status(
            KEY, "dismissed", user_id=self.user.id, approved={"bridge_key": "bookorbit:5387"}))
        consumed = self.db.get_watch_suggestion(KEY, user_id=self.user.id)
        self.assertTrue(consumed.approval_consumed)
        self.assertFalse(self.db.promote_watch_suggestion(KEY, "Up Next", "Kobo", user_id=self.user.id))
        self.assertTrue(self.db.save_watch_suggestion(_row(), user_id=self.user.id))
        self.assertEqual(self.db.get_watch_suggestion(KEY, user_id=self.user.id).status, "pending")

    def test_consumed_approval_still_blocks_while_its_ebook_is_mapped(self):
        self.db.save_watch_suggestion(_row("reading_watch"), user_id=self.user.id)
        self.db.set_watch_suggestion_status(
            KEY, "dismissed", user_id=self.user.id, approved={"bridge_key": "bookorbit:5387"})
        self.book()
        arrival = _row("reading_watch", matches=(6001,), acquisition_request_id=7)
        self.assertFalse(self.db.save_watch_suggestion(arrival, user_id=self.user.id))
        kept = self.db.get_watch_suggestion(KEY, user_id=self.user.id)
        self.assertTrue(kept.approval_consumed)
        self.assertEqual(kept.origin_metadata["watch_approval"]["bridge_key"], "bookorbit:5387")

    def test_user_dismissal_still_blocks(self):
        self.db.save_watch_suggestion(_row(), user_id=self.user.id)
        self.assertTrue(self.db.set_watch_suggestion_status(KEY, "dismissed", user_id=self.user.id))
        self.assertFalse(self.db.get_watch_suggestion(KEY, user_id=self.user.id).approval_consumed)
        self.assertTrue(self.db.promote_watch_suggestion(KEY, "Up Next", "Kobo", user_id=self.user.id))
        self.assertFalse(self.db.save_watch_suggestion(_row(), user_id=self.user.id))


class TestAcquisitionArrival(WatchLifecycleBase):
    def test_arrival_missing_from_the_snapshot_joins_it(self):
        self.db.save_watch_suggestion(_row("reading_watch"), user_id=self.user.id)
        arrival = _row("reading_watch", matches=(6001,), acquisition_request_id=7)
        self.assertTrue(self.db.save_watch_suggestion(arrival, user_id=self.user.id))
        saved = self.db.get_watch_suggestion(KEY, user_id=self.user.id)
        self.assertEqual([m["audio_source_id"] for m in saved.matches], ["5387", "5388", "6001"])
        self.assertEqual(saved.matches[2]["acquisition_request_id"], 7)
        self.assertEqual(saved.origin_metadata["acquisition_review_audio"]["7"], ["bookorbit:6001"])

    def test_merge_logs_an_accurate_line_not_the_dismissed_one(self):
        self.db.save_watch_suggestion(_row("reading_watch"), user_id=self.user.id)
        svc = ShelfWatchService(
            booklore_client=MagicMock(), database_service=self.db, book_mapping_service=MagicMock(),
            source_name="BookOrbit", env_prefix="BOOKORBIT")
        with self.assertLogs("src.services.shelf_watch_service", level="INFO") as logs:
            saved = svc._create_pending_suggestion(
                {"title": "T"}, "T.epub", "2680", [_match(6001)], origin="reading_watch",
                user_id=self.user.id, acquisition_request_id=7)
        self.assertTrue(saved)
        self.assertFalse(any("dismissed earlier" in line for line in logs.output))
        self.assertTrue(any("arrival added to the pending suggestion" in line for line in logs.output))

    def test_missing_watch_identity_has_its_own_log(self):
        svc = ShelfWatchService(
            booklore_client=MagicMock(), database_service=self.db, book_mapping_service=MagicMock(),
            source_name="BookOrbit", env_prefix="BOOKORBIT")
        with self.assertLogs("src.services.shelf_watch_service", level="WARNING") as logs:
            self.assertFalse(svc._create_pending_suggestion({"title": "T"}, "T.epub", "", [_match(1)]))
        self.assertFalse(any("no bridge key" in line for line in logs.output))
        self.assertTrue(any("no usable BookOrbit id" in line for line in logs.output))


class TestOrdinaryMappingRetiresWatch(WatchLifecycleBase):
    def test_mapping_the_exact_watched_ebook_retires_the_card(self):
        self.db.save_watch_suggestion(_row(), user_id=self.user.id)
        book = self.book()
        self.db.dismiss_suggestion(book.abs_id, user_id=self.user.id)
        row = self.db.get_watch_suggestion(KEY, user_id=self.user.id)
        self.assertEqual(row.status, "dismissed")
        self.assertTrue(row.approval_consumed)

    def test_other_ebooks_and_other_readers_are_untouched(self):
        self.db.save_watch_suggestion(_row(), user_id=self.user.id)
        self.db.save_watch_suggestion(_row(), user_id=self.other.id)
        other_book = self.book("bookorbit:5388", ebook_id="2681", file_id="26811")
        self.db.dismiss_suggestion(other_book.abs_id, user_id=self.user.id)
        wrong_file = self.book("bookorbit:5389", file_id="99999")
        self.db.dismiss_suggestion(wrong_file.abs_id, user_id=self.user.id)
        self.assertEqual(self.db.get_watch_suggestion(KEY, user_id=self.user.id).status, "pending")
        exact = self.book("bookorbit:5387")
        self.db.dismiss_suggestion(exact.abs_id, user_id=self.user.id)
        self.assertEqual(self.db.get_watch_suggestion(KEY, user_id=self.other.id).status, "pending")

    def test_a_watch_approval_in_progress_is_not_retired_early(self):
        self.db.save_watch_suggestion(_row(), user_id=self.user.id)
        book = self.book()
        with self.db.watch_approval_scope():
            self.db.dismiss_suggestion(book.abs_id, user_id=self.user.id)
        self.assertEqual(self.db.get_watch_suggestion(KEY, user_id=self.user.id).status, "pending")


class TestThrottleAcrossReaders(WatchLifecycleBase):
    def test_clearing_a_deleted_mapping_resets_every_readers_throttle(self):
        for uid in (self.user.id, self.other.id):
            self.db.upsert_shelf_watch_scan("bookorbit:2680", "T.epub", 50.0, "suggested", user_id=uid)
        self.db.upsert_shelf_watch_scan("bookorbit:2681", "U.epub", 50.0, "suggested", user_id=self.other.id)
        self.assertTrue(clear_shelf_watch_throttle(self.db, self.book()))
        for uid in (self.user.id, self.other.id):
            self.assertIsNone(self.db.get_shelf_watch_scan("bookorbit:2680", user_id=uid))
        self.assertIsNotNone(self.db.get_shelf_watch_scan("bookorbit:2681", user_id=self.other.id))


if __name__ == "__main__":
    unittest.main()
