"""A reader searches their own library for a requested copy the automatic check could not find."""
import unittest
from datetime import timedelta
from unittest.mock import patch

from src.services.acquisition_library_catalog import _ebook
from src.services.acquisition_service import READER_SEARCH_REASON, _BOOKORBIT_REVIEW_PREFIX
from src.services.job_queue_view import acquisition_job_needs_choice, acquisition_unfound_deliveries
from src.utils.time_utils import utcnow
from tests.test_acquisition_review_fixes import Base

# Filed under a tagline title: the automatic check offers it only after a delivery names nothing.
UPLOADED = dict(source="BookOrbit", source_id="7279", filename="Ignite.epub", title="Ignite: Flames of the Fallen",
                authors="Chase Kilgore", series_name="", series_index=None)
EXACT = dict(UPLOADED, source_id="7300", filename="Ignite (2024).epub", title="Ignite")
AUDIO = dict(source="BookOrbit", source_id="31", title="Ignite: Flames of the Fallen",
             authors="Chase Kilgore", series_name="", series_index=None)
PICK = {"source": "BookOrbit", "source_id": "7279", "filename": "Ignite.epub"}


class TestReaderLibrarySearch(Base):
    def setUp(self):
        super().setUp()
        self.hits = {"ebook": [UPLOADED], "audiobook": [AUDIO]}
        self.errors = {}
        self.queries = []

        def search(_clients, kind, query):
            self.queries.append(query)
            return list(self.hits[kind]), dict(self.errors)

        patcher = patch("src.services.acquisition_service.search_reader_library", side_effect=search)
        patcher.start()
        self.addCleanup(patcher.stop)

    def make(self, formats=("ebook",)):
        # Uploaded straight into BookOrbit: no provider request names the copy.
        self._job_id = self.db.create_acquisition_job(
            self.reader.id, "Ignite", list(formats), authors="Chase Kilgore")["id"]

    def search(self, kind="ebook", query=None):
        return self.service.search_library_for_half(self.reader.id, self._job_id, kind, query, self.clients)

    def choose(self, kind="ebook", selection=PICK):
        return self.service.choose_review_candidate(self.reader.id, self._job_id, kind, selection, self.clients)

    def test_a_copy_filed_under_a_tagline_title_is_found_by_searching_and_stays_confirmed(self):
        self.make()
        self.refresh()
        self.assertEqual(self.job()["ebook_library_state"], "waiting_import")
        job, offered, error = self.search()
        self.assertEqual((offered, error), (1, None))
        self.assertEqual((job["ebook_library_state"], job["ebook_library_reason"]), ("needs_review", READER_SEARCH_REASON))
        self.refresh()
        self.refresh()
        self.assertEqual(self.job()["review_candidates"]["ebook"][0]["source_id"], "7279")
        saved, error = self.choose()
        self.assertIsNone(error)
        self.assertEqual((saved["ebook_library_state"], saved["ebook_source_id"]), ("indexed", "7279"))
        self.refresh()
        self.refresh()
        self.assertEqual((self.job()["ebook_library_state"], self.job()["ebook_source_id"]), ("indexed", "7279"))

    def test_the_pick_is_rechecked_under_the_copys_own_title(self):
        self.make()
        self.search(query="Kilgore")
        self.choose()
        self.assertEqual(self.queries, ["Kilgore", "Ignite: Flames of the Fallen"])

    def test_copies_that_do_not_match_the_request_are_not_offered(self):
        """Review 2026-12-01: a pick that skipped the edition check was undone by the next refresh."""
        self.make()
        self.hits["ebook"] = [dict(UPLOADED, authors="Someone Else")]
        job, offered, error = self.search()
        self.assertEqual((offered, error), (0, "no_matching_copy"))
        self.assertEqual(job["review_candidates"]["ebook"], [])

    def test_a_search_pick_never_credits_the_book_bookorbit_named(self):
        """Review 2026-12-01: BookOrbit named another copy (its receipt waits in review); the
        reader's search pick must not be recorded as what that request delivered."""
        self.make()
        named = self.db.add_acquisition_request_to_job(self.reader.id, self._job_id, {
            "service": "BookOrbit", "media_kind": "ebook", "remote_kind": "request", "remote_id": "req-22",
            "status": "needs_look", "remote_status": "available",
            "status_detail": f"{_BOOKORBIT_REVIEW_PREFIX}its metadata conflicts with the request"})
        self.search()
        saved, error = self.choose()
        self.assertIsNone(error)
        self.assertEqual(saved["ebook_source_id"], "7279")
        receipt = self.db.get_acquisition_request(self.reader.id, named["id"])
        self.assertEqual((receipt["status"], receipt["arrived_source_id"]), ("needs_look", None))

    def test_a_different_book_under_the_offered_id_is_refused(self):
        """Review 2026-12-01: the title search missed the offer and its ID now holds another audiobook."""
        self.make(("audiobook",))
        self.search("audiobook")
        self.hits["audiobook"] = []
        other = dict(AUDIO, title="Unrelated", authors="Someone Else")
        with patch("src.services.acquisition_service.lookup_bookorbit_book", return_value=(other, None)):
            _saved, error = self.choose("audiobook", {"source": "BookOrbit", "source_id": "31"})
        self.assertEqual(error, "candidate_metadata_conflict")
        self.assertIsNone(self.job()["audio_source_id"])

    def test_an_exact_copy_arriving_later_still_pairs_while_an_offer_waits(self):
        """Review 2026-12-01: an unpicked offer blocked the automatic match."""
        self.make()
        self.search()
        self.hits["ebook"] = [EXACT]
        self.refresh()
        self.assertEqual((self.job()["ebook_library_state"], self.job()["ebook_source_id"]), ("indexed", "7300"))

    def test_both_halves_picked_after_failed_requests_pair(self):
        """Review 2026-12-01: a job whose requests all failed skipped pairing even after the picks."""
        self.make(("ebook", "audiobook"))
        for kind in ("ebook", "audiobook"):
            self.db.add_acquisition_request_to_job(self.reader.id, self._job_id, {
                "service": "Shelfmark", "media_kind": kind, "remote_kind": "download",
                "remote_id": f"failed-{kind}", "status": "failed", "remote_status": "error"})
        self.search("ebook")
        self.search("audiobook")
        self.choose()
        self.choose("audiobook", {"source": "BookOrbit", "source_id": "31"})
        self.refresh()
        self.assertTrue(self.job()["linked_abs_id"])

    def test_a_search_never_overwrites_a_copy_confirmed_meanwhile(self):
        """Review 2026-12-01: a confirmation landing during the catalog read was replaced by the offer."""
        self.make()

        def confirm_then_answer(_clients, _kind, _query):
            self.db.confirm_acquisition_arrival(self.reader.id, self._job_id, "ebook", {
                "source": "BookOrbit", "source_id": "7300", "filename": "Ignite (2024).epub"})
            return [UPLOADED], {}

        with patch("src.services.acquisition_service.search_reader_library", side_effect=confirm_then_answer):
            _job, offered, error = self.search()
        self.assertEqual((offered, error), (0, "already_found"))
        self.assertEqual((self.job()["ebook_library_state"], self.job()["ebook_source_id"]), ("indexed", "7300"))

    def test_a_pick_present_on_a_capped_page_is_confirmed(self):
        """Review 2026-12-01: a capped BookOrbit page answered 503 although the picked copy was on it."""
        self.make()
        self.search()
        self.errors = {"BookOrbit": "catalog_page_limit_reached"}
        saved, error = self.choose()
        self.assertIsNone(error)
        self.assertEqual(saved["ebook_source_id"], "7279")

    def test_nothing_found_leaves_the_half_waiting(self):
        self.make()
        self.refresh()
        self.hits["ebook"] = []
        job, offered, error = self.search(query="Nothing")
        self.assertEqual((offered, error), (0, None))
        self.assertEqual(job["ebook_library_state"], "waiting_import")

    def test_an_unreachable_library_is_reported_not_treated_as_empty(self):
        self.make()
        self.hits["ebook"] = []
        self.errors = {"BookOrbit": "unreachable"}
        _job, offered, error = self.search()
        self.assertEqual((offered, error), (0, "catalog_unavailable"))

    def test_a_half_already_found_is_not_searched(self):
        self.make()
        self.db.confirm_acquisition_arrival(self.reader.id, self._job_id, "ebook", PICK)
        self.queries.clear()
        _job, _offered, error = self.search()
        self.assertEqual(error, "already_found")
        self.assertEqual(self.queries, [])

    def test_a_copy_not_in_the_search_results_cannot_be_confirmed(self):
        self.make()
        self.search()
        _saved, error = self.choose(selection={"source": "BookOrbit", "source_id": "9999", "filename": "Other.epub"})
        self.assertEqual(error, "candidate_not_offered")

    def test_delivery_time_is_stamped_once(self):
        """Review 2026-12-01: created_at dated the request, not its delivery."""
        self.make()
        receipt = self.db.add_acquisition_request_to_job(self.reader.id, self._job_id, {
            "service": "Shelfmark", "media_kind": "ebook", "remote_kind": "download", "remote_id": "d-1",
            "status": "in_progress", "remote_status": "downloading"})
        self.assertIsNone(receipt["delivered_at"])
        delivered = self.db.update_acquisition_request(self.reader.id, receipt["id"],
                                                       status="arrived", remote_status="complete")
        self.assertIsNotNone(delivered["delivered_at"])
        later = self.db.update_acquisition_request(self.reader.id, receipt["id"], last_checked_at=utcnow())
        self.assertEqual(later["delivered_at"], delivered["delivered_at"])


class TestUnfoundDeliveryNeedsChoice(unittest.TestCase):
    def _job(self, delivered_ago, **fields):
        receipt = {"media_kind": "ebook", "status": "arrived", "remote_status": "complete", "dismissed": False,
                   "created_at": utcnow() - timedelta(hours=5), "delivered_at": utcnow() - delivered_ago}
        return {"id": "j", "formats": ["ebook", "audiobook"], "review_candidates": {},
                "ebook_library_state": "waiting_import", "requests": [receipt], **fields}

    def test_a_delivered_copy_unfound_after_an_hour_asks_the_reader(self):
        job = self._job(timedelta(hours=2))
        self.assertTrue(acquisition_job_needs_choice(job))
        self.assertEqual(acquisition_unfound_deliveries(job), ["ebook"])

    def test_no_prompt_while_the_import_may_still_be_running_or_once_found(self):
        # Requested five hours ago, delivered ten minutes ago.
        self.assertFalse(acquisition_job_needs_choice(self._job(timedelta(minutes=10))))
        self.assertFalse(acquisition_job_needs_choice(self._job(timedelta(hours=2), ebook_source_id="1")))
        self.assertFalse(acquisition_job_needs_choice(self._job(timedelta(hours=2), ebook_library_state="indexed")))

    def test_no_prompt_while_an_audiobook_scan_runs(self):
        job = self._job(timedelta(hours=2), audio_library_state="waiting_import", ebook_library_state="indexed",
                        ebook_source_id="1", scan_state="accepted")
        job["requests"][0]["media_kind"] = "audiobook"
        self.assertFalse(acquisition_job_needs_choice(job))
        # Waiting for a scheduled scan can last forever when no scan destination is set.
        job["scan_state"] = "scheduled"
        self.assertTrue(acquisition_job_needs_choice(job))


class TestGeneratedReadalongIsNeverAnEbook(unittest.TestCase):
    def test_a_grimmory_readalong_is_not_offered_as_the_ebook(self):
        self.assertIsNone(_ebook("BookLore", {"id": 1, "fileName": "Title.readalong.epub", "title": "Title"}))
        self.assertIsNotNone(_ebook("BookLore", {"id": 1, "fileName": "Title.epub", "title": "Title"}))


if __name__ == "__main__":
    unittest.main()
