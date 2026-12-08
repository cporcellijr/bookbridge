"""Phase D: durable library arrival/pairing and safe post-Shelfmark scans.

Every provider result is synthetic; databases are real temporary SQLite files.
"""
import json
import os
import tempfile
import threading
import unittest
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from src.db.database_service import DatabaseService
from src.db.models import Book
from src.services.acquisition_service import AcquisitionService
from src.utils.time_utils import utcnow


def ebook(source="BookOrbit", id="13", filename="Title.epub"):
    return dict(source=source, source_id=id, filename=filename,
                title="Title", authors="Author", series_name="Series", series_index=2)


def audio(source="ABS", id="aud-14"):
    return dict(source=source, source_id=id,
                title="Title", authors="Author", series_name="Series", series_index=2)


class Pairer:
    def __init__(self, db):
        self.db = db
        self.calls = []

    def create_audio_mapping_from_match(self, **kwargs):
        self.calls.append(kwargs)
        audio_source, audio_id = kwargs["audio_source"], kwargs["audio_source_id"]
        abs_id = audio_id if audio_source == "ABS" else f"{audio_source.lower()}:{audio_id}"
        book = Book(abs_id=abs_id, abs_title=kwargs["audio_title"], status="active",
                    sync_mode="audiobook", audio_source=audio_source,
                    audio_source_id=audio_id,
                    ebook_source=kwargs["ebook_source"],
                    ebook_source_id=kwargs["ebook_source_id"],
                    ebook_filename=kwargs["ebook_filename"])
        self.db.save_book(book)
        self.db.link_user_book(kwargs["user_id"], abs_id)
        return book


class TestPhaseDArrivals(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "phase_d.db")
        self.db = DatabaseService(self.path)
        self.addCleanup(lambda: self.db.db_manager.close())
        self.reader = self.db.create_user("reader", "pw", role="user")
        self.other = self.db.create_user("other", "pw", role="user")
        self.pairer = Pairer(self.db)
        self.service = AcquisitionService(self.db, self.pairer)
        self.service.job_reconcile_interval = timedelta(0)
        self.bo = MagicMock()
        self.bo.is_configured.return_value = True
        self.bo.get_libraries.return_value = [{"id": 7, "name": "Audio"}]
        self.bo.get_scan_history.return_value = ([], None)
        self.bo.start_library_scan_tracked.return_value = {"state": "accepted", "job_id": "123", "reason": None}
        self.clients = SimpleNamespace(bookorbit_client=self.bo)
        self.candidates = {"ebook": [ebook()], "audiobook": [audio()]}
        self.errors = {"ebook": {}, "audiobook": {}}
        patcher = patch(
            "src.services.acquisition_service.search_reader_library",
            side_effect=lambda _clients, kind, _query: (self.candidates[kind], self.errors[kind]),
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def make_job(self, *, formats=("ebook", "audiobook"), ebook_identity=None, audio_identity=None):
        return self.db.create_acquisition_job(
            self.reader.id, "Title", list(formats), authors="Author",
            series_name="Series", series_index=2,
            ebook=ebook_identity, audiobook=audio_identity,
        )

    def refresh(self):
        self.service.refresh_user(self.reader.id, None, None, library_clients=self.clients)

    def add_receipt(self, job, kind, service="Shelfmark", status="arrived",
                    remote_status="complete", remote_id=None, remote_kind=None):
        return self.db.add_acquisition_request_to_job(self.reader.id, job["id"], {
            "service": service, "media_kind": kind,
            "remote_kind": remote_kind or ("download" if service == "Shelfmark" else "request"),
            "remote_id": remote_id or f"{service}-{kind}", "status": status, "remote_status": remote_status,
        })

    def test_already_owned_halves_without_provider_receipts_pair_and_link(self):
        job = self.make_job()
        self.refresh()
        saved = self.db.get_acquisition_job(self.reader.id, job["id"])
        self.assertEqual(saved["linked_abs_id"], "aud-14")
        self.assertEqual((saved["ebook_source"], saved["ebook_source_id"], saved["ebook_filename"]),
                         ("BookOrbit", "13", "Title.epub"))
        self.assertEqual((saved["audio_source"], saved["audio_source_id"]), ("ABS", "aud-14"))
        self.assertEqual(saved["requests"], [])
        self.assertTrue(self.db.is_user_linked(self.reader.id, "aud-14"))

    def test_title_only_present_copy_is_offered_for_review(self):
        job = self.db.create_acquisition_job(
            self.reader.id, "Title", ["audiobook"],
        )
        self.candidates["audiobook"] = [audio()]
        self.service._reconcile_job(self.reader.id, job, self.clients)
        saved = self.db.get_acquisition_job(self.reader.id, job["id"])
        self.assertEqual(saved["audio_library_state"], "needs_review")
        self.assertEqual(len(saved["review_candidates"]["audiobook"]), 1)
        self.assertIsNone(saved["audio_source_id"])

    def test_unverified_bookorbit_does_not_auto_confirm_healthy_abs_copy(self):
        from src.api.bookorbit_client import BookOrbitClient
        from src.services.acquisition_library_catalog import search_reader_library
        from src.services.audio_source_adapters import AudioResult

        job = self.db.create_acquisition_job(
            self.reader.id, "Title", ["audiobook"], authors="Author",
        )
        bookorbit = BookOrbitClient()
        bookorbit.is_configured = MagicMock(return_value=True)
        abs_client = MagicMock()
        abs_client.is_configured.return_value = True
        clients = SimpleNamespace(bookorbit_client=bookorbit, abs_client=abs_client)
        unavailable = MagicMock(status_code=503)
        with (
            patch.object(bookorbit, "_get_fresh_token", return_value="token"),
            patch.object(bookorbit, "_get_base_url", return_value="https://orbit.example"),
            patch.object(bookorbit, "_get_api_key", return_value=None),
            patch.object(bookorbit.session, "get", return_value=unavailable),
            patch("src.services.acquisition_library_catalog.ABSAudioSourceAdapter") as abs_adapter,
            patch(
                "src.services.acquisition_service.search_reader_library",
                side_effect=lambda bundle, kind, title: search_reader_library(bundle, kind, title),
            ),
        ):
            abs_adapter.return_value.catalog_incomplete = False
            abs_adapter.return_value.search.return_value = [AudioResult(
                source="ABS", source_id="abs-1", title="Title", authors="Author",
            )]
            self.service._reconcile_job(self.reader.id, job, clients)
        saved = self.db.get_acquisition_job(self.reader.id, job["id"])
        self.assertEqual(saved["audio_library_state"], "catalog_unavailable")
        self.assertIsNone(saved["audio_source_id"])

    def test_shelfmark_completion_confirms_one_exact_unabridged_candidate_without_receipt_provenance(self):
        job = self.make_job()
        receipt = self.add_receipt(job, "audiobook")
        delivered = audio("BookLore", "31")
        delivered["title"] = "Title: A Novel (Unabridged)"
        self.candidates["audiobook"] = [delivered]

        self.refresh()

        saved = self.db.get_acquisition_job(self.reader.id, job["id"])
        arrived = self.db.get_acquisition_request(self.reader.id, receipt["id"])
        self.assertEqual((saved["audio_source"], saved["audio_source_id"]), ("BookLore", "31"))
        self.assertEqual(saved["linked_abs_id"], "booklore:31")
        self.assertIsNone(arrived["arrived_source_id"])

    def test_ambiguous_shelfmark_unabridged_candidates_are_selectable(self):
        job = self.make_job()
        self.add_receipt(job, "audiobook")
        first = audio("BookLore", "31")
        first["title"] = "Title: A Novel (Unabridged)"
        second = audio("ABS", "32")
        second["title"] = "Title: A Novel (Unabridged)"
        self.candidates["audiobook"] = [first, second]

        self.refresh()

        saved = self.db.get_acquisition_job(self.reader.id, job["id"])
        self.assertEqual(saved["audio_library_state"], "needs_review")
        self.assertEqual(len(saved["review_candidates"]["audiobook"]), 2)
        chosen, error = self.service.choose_review_candidate(
            self.reader.id, job["id"], "audiobook", {"source": "BookLore", "source_id": "31"}, self.clients,
        )
        self.assertIsNone(error)
        self.assertEqual((chosen["audio_source"], chosen["audio_source_id"]), ("BookLore", "31"))
        self.refresh()
        refreshed = self.db.get_acquisition_job(self.reader.id, job["id"])
        self.assertEqual((refreshed["audio_library_state"], refreshed["linked_abs_id"]),
                         ("indexed", "booklore:31"))

    def test_verified_ebook_author_can_support_shelfmark_audio_suffix_match(self):
        job = self.db.create_acquisition_job(
            self.reader.id, "Title", ["ebook", "audiobook"],
            ebook={"source": "BookOrbit", "source_id": "13", "filename": "Title.epub"},
        )
        self.add_receipt(job, "audiobook")
        verified_ebook = ebook()
        verified_ebook["authors"] = "Judd Trichter"
        self.candidates["ebook"] = [verified_ebook]
        delivered = audio("BookLore", "31")
        delivered["title"] = "Title: A Novel (Unabridged)"
        delivered["authors"] = "Judd Trichter"
        self.candidates["audiobook"] = [delivered]

        self.refresh()

        saved = self.db.get_acquisition_job(self.reader.id, job["id"])
        self.assertEqual((saved["audio_source"], saved["audio_source_id"]), ("BookLore", "31"))
        self.assertEqual(saved["linked_abs_id"], "booklore:31")

    def test_verified_ebook_author_keeps_exact_and_suffixed_shelfmark_copies_ambiguous(self):
        job = self.db.create_acquisition_job(
            self.reader.id, "Title", ["ebook", "audiobook"],
            ebook={"source": "BookOrbit", "source_id": "13", "filename": "Title.epub"},
        )
        self.add_receipt(job, "audiobook")
        verified_ebook = ebook()
        verified_ebook["authors"] = "Judd Trichter"
        self.candidates["ebook"] = [verified_ebook]
        exact = audio("ABS", "abs-15")
        exact["authors"] = "Judd Trichter"
        delivered = audio("BookOrbit", "31")
        delivered["title"] = "Title: A Novel (Unabridged)"
        delivered["authors"] = "Judd Trichter"
        self.candidates["audiobook"] = [exact, delivered]

        self.refresh()

        saved = self.db.get_acquisition_job(self.reader.id, job["id"])
        self.assertEqual(saved["audio_library_state"], "needs_review")
        self.assertIsNone(saved["audio_source_id"])
        self.assertIsNone(saved["linked_abs_id"])
        self.assertEqual(
            {(hit["source"], hit["source_id"]) for hit in saved["review_candidates"]["audiobook"]},
            {("ABS", "abs-15"), ("BookOrbit", "31")},
        )

    def test_conflicting_suffixed_shelfmark_copy_does_not_enable_exact_title_match(self):
        job = self.db.create_acquisition_job(
            self.reader.id, "Title", ["ebook", "audiobook"], series_name="Series", series_index=2,
            ebook={"source": "BookOrbit", "source_id": "13", "filename": "Title.epub"},
        )
        self.add_receipt(job, "audiobook")
        verified_ebook = ebook()
        verified_ebook["authors"] = "Judd Trichter"
        self.candidates["ebook"] = [verified_ebook]
        exact = audio("ABS", "abs-15")
        exact["authors"] = "Judd Trichter"
        delivered = audio("BookOrbit", "31")
        delivered["title"] = "Title: A Novel (Unabridged)"
        delivered["authors"] = "Judd Trichter"
        delivered["series_name"] = "Different Series"
        self.candidates["audiobook"] = [exact, delivered]

        self.refresh()

        saved = self.db.get_acquisition_job(self.reader.id, job["id"])
        self.assertEqual(saved["audio_library_state"], "needs_review")
        self.assertIsNone(saved["audio_source_id"])
        self.assertEqual(
            [(hit["source"], hit["source_id"]) for hit in saved["review_candidates"]["audiobook"]],
            [("ABS", "abs-15")],
        )

    def test_fulfilled_shelfmark_request_can_match_unabridged_audio_suffix(self):
        job = self.make_job(formats=("audiobook",))
        self.add_receipt(job, "audiobook", remote_kind="request")
        delivered = audio("BookLore", "31")
        delivered["title"] = "Title: A Novel (Unabridged)"
        self.candidates["audiobook"] = [delivered]

        self.refresh()

        saved = self.db.get_acquisition_job(self.reader.id, job["id"])
        self.assertEqual((saved["audio_source"], saved["audio_source_id"]), ("BookLore", "31"))

    def test_delivered_audio_title_variants_match_like_discover(self):
        # Suffixes seen in the live BookOrbit audiobook catalog (2026-11-20).
        job = self.make_job(formats=("audiobook",))
        for title, expected in (
            ("Title (Unabridged)", True),
            ("Title: A Novel", True),
            ("Title: A Novel (Unabridged)", True),
            ("Title (Audiobook, Unabridged)", True),
            ("title [unabridged]", True),
            ("Title (Dramatized Adaptation)", False),
            ("Title (Abridged)", False),
            ("Title, Book 2", False),
            ("Title (Book 2)", False),
            ("Title: A Novel of Monster Horror", False),
            ("Title Two (Unabridged)", False),
            ("Title (Unabridged): A Novel", True),
            ("Title (Part 2)", False),
            ("Title (Part Two)", False),
            ("Title (Movie Tie-In)", False),
            ("Title [Microsoft Reader]", False),
        ):
            with self.subTest(title=title):
                candidate = {**audio("BookLore", "31"), "title": title}
                # One rule for every flow (owner 2026-11-25): no provider confirmation needed.
                self.assertEqual(AcquisitionService._candidate_matches(job, candidate), expected)

    def test_audio_title_restating_its_own_series_pairs_with_the_requested_ebook(self):
        # Live 2026-11-25: BookOrbit marked the audio request available with no matchedBookId,
        # and the copy was titled "<Title>: <Series>, Book 2"; the job sat at "Waiting for library import".
        job = self.db.create_acquisition_job(
            self.reader.id, "Title", ["ebook", "audiobook"], authors="Author",
            ebook={"source": "BookOrbit", "source_id": "13", "filename": "Title.epub"},
        )
        self.add_receipt(job, "audiobook", service="BookOrbit", remote_status="available", remote_id="37")
        self.bo.get_request.return_value = {
            "id": 37, "status": "available", "mediaKind": "audiobook", "matchedBookId": None,
        }
        # The audio copy has no series metadata; the verified ebook says Series #2.
        delivered = {**audio("BookOrbit", "31"), "title": "Title: Series, Book 2",
                     "series_name": None, "series_index": None}
        self.candidates["audiobook"] = [delivered]

        self.refresh()

        saved = self.db.get_acquisition_job(self.reader.id, job["id"])
        self.assertEqual((saved["audio_source"], saved["audio_source_id"]), ("BookOrbit", "31"))
        self.assertEqual(saved["linked_abs_id"], "bookorbit:31")

    def test_audio_title_naming_another_series_does_not_borrow_the_ebook_series(self):
        job = self.db.create_acquisition_job(
            self.reader.id, "Title", ["ebook", "audiobook"], authors="Author",
            ebook={"source": "BookOrbit", "source_id": "13", "filename": "Title.epub"},
        )
        for title in ("Title: Other Series, Book 2", "Title: Series, Book 3"):
            with self.subTest(title=title):
                self.candidates["audiobook"] = [{**audio("BookOrbit", "31"), "title": title,
                                                 "series_name": None, "series_index": None}]
                self.service._reconcile_job(self.reader.id, self.db.get_acquisition_job(self.reader.id, job["id"]),
                                            self.clients)
                saved = self.db.get_acquisition_job(self.reader.id, job["id"])
                self.assertIsNone(saved["audio_source_id"])
                self.assertEqual(saved["audio_library_state"], "waiting_import")

    def test_series_subtitle_matches_only_the_copys_own_series(self):
        job = self.db.create_acquisition_job(self.reader.id, "Title", ["audiobook"], authors="Author")
        for title, series_name, series_index, expected in (
            ("Title: Series, Book 2", "Series", 2, True),
            ("Title: Series Book 2", "Series", "2", True),
            ("Title (Series #2)", "Series", 2.0, True),
            ("Title: Series", "Series", None, True),
            ("Title: Series, Book 3", "Series", 2, False),
            ("Title: Other Series, Book 2", "Series", 2, False),
            ("Title: Series, Book 2", None, None, False),
            ("Title Two: Series, Book 2", "Series", 2, False),
        ):
            with self.subTest(title=title, series=series_name, index=series_index):
                candidate = {**audio("BookOrbit", "31"), "title": title,
                             "series_name": series_name, "series_index": series_index}
                self.assertEqual(AcquisitionService._candidate_matches(job, candidate), expected)
                self.assertEqual(AcquisitionService._delivered_title_matches(job, candidate), expected)

    def test_unabridged_copy_counts_as_the_same_title_without_a_finished_delivery(self):
        # Before 2026-11-25 only a completed Shelfmark download let the suffix match.
        job = self.make_job(formats=("audiobook",))
        self.add_receipt(job, "audiobook", status="in_progress", remote_status="downloading")
        candidate = audio("BookLore", "31")
        candidate["title"] = "Title: A Novel (Unabridged)"
        self.candidates["audiobook"] = [candidate]

        self.refresh()
        saved = self.db.get_acquisition_job(self.reader.id, job["id"])
        self.assertEqual((saved["audio_source"], saved["audio_source_id"]), ("BookLore", "31"))
        self.assertFalse(AcquisitionService._candidate_matches(
            job, {**candidate, "title": "Title: Abridged"},
        ))

    def test_current_bookorbit_audio_detail_confirms_requested_isbn(self):
        from src.services.acquisition_library_catalog import search_reader_library
        from src.services.audio_source_adapters import AudioResult

        job = self.db.create_acquisition_job(
            self.reader.id, "Current Title", ["audiobook"],
            authors="Current Author", isbn13="9781234567890",
        )
        cached = AudioResult(
            source="BookOrbit", source_id="123", title="Stale Title", authors="Stale Author",
        )
        self.bo.get_book_detail.return_value = {
            "title": "Current Title", "authors": [{"name": "Current Author"}],
            "isbn13": "9781234567890",
            "files": [{"format": "m4b", "role": "primary"}],
        }
        with patch("src.services.acquisition_library_catalog.BookOrbitAudioSourceAdapter") as adapter:
            adapter.return_value.catalog_incomplete = False
            adapter.return_value.search.return_value = [cached]
            with patch(
                "src.services.acquisition_service.search_reader_library",
                side_effect=lambda clients, kind, title: search_reader_library(clients, kind, title),
            ):
                self.service._reconcile_job(self.reader.id, job, self.clients)
        saved = self.db.get_acquisition_job(self.reader.id, job["id"])
        self.assertEqual((saved["audio_library_state"], saved["audio_source"], saved["audio_source_id"]),
                         ("indexed", "BookOrbit", "123"))

    def test_current_metadata_conflict_with_search_cache_does_not_auto_pair(self):
        from src.services.acquisition_library_catalog import search_reader_library
        from src.services.audio_source_adapters import AudioResult

        job = self.db.create_acquisition_job(
            self.reader.id, "Requested Title", ["audiobook"],
            authors="Requested Author", isbn13="9781234567890",
        )
        cached = AudioResult(
            source="BookOrbit", source_id="123", title="Requested Title", authors="Requested Author",
        )
        self.bo.get_book_detail.return_value = {
            "title": "Different Current Title", "authors": [{"name": "Different Author"}],
            "isbn13": "9781234567890",
            "files": [{"format": "m4b", "role": "primary"}],
        }
        with patch("src.services.acquisition_library_catalog.BookOrbitAudioSourceAdapter") as adapter:
            adapter.return_value.catalog_incomplete = False
            adapter.return_value.search.return_value = [cached]
            with patch(
                "src.services.acquisition_service.search_reader_library",
                side_effect=lambda clients, kind, title: search_reader_library(clients, kind, title),
            ):
                self.service._reconcile_job(self.reader.id, job, self.clients)
        saved = self.db.get_acquisition_job(self.reader.id, job["id"])
        self.assertIsNone(saved["audio_source_id"])
        self.assertEqual(saved["audio_library_state"], "waiting_import")
        self.assertEqual(saved["review_candidates"]["audiobook"], [])

    def test_different_days_and_restart_reconcile_saved_halves(self):
        job = self.make_job()
        self.candidates["audiobook"] = []
        self.add_receipt(job, "ebook", service="BookOrbit", remote_status="available")
        self.refresh()
        first = self.db.get_acquisition_job(self.reader.id, job["id"])
        self.assertIsNone(first["linked_abs_id"])
        self.assertEqual(first["ebook_source_id"], "13")
        self.db.db_manager.close()
        self.db = DatabaseService(self.path)
        self.pairer = Pairer(self.db)
        self.service = AcquisitionService(self.db, self.pairer)
        self.candidates["audiobook"] = [audio("BookLore", "31")]
        self.add_receipt(job, "audiobook", service="Shelfmark", remote_status="complete")
        self.refresh()
        saved = self.db.get_acquisition_job(self.reader.id, job["id"])
        self.assertEqual(saved["linked_abs_id"], "booklore:31")
        self.assertEqual({r["service"] for r in saved["requests"]}, {"BookOrbit", "Shelfmark"})
        # Provider completion cannot be attributed to an already-existing
        # catalog copy without a direct provider-to-library handle.
        self.assertEqual({r["arrived_source"] for r in saved["requests"]}, {None})
        self.assertEqual(saved["pairing_state"], "paired")

    def test_provider_finishing_after_an_owned_pair_preserves_receipt_without_false_provenance(self):
        job = self.make_job()
        pending = self.add_receipt(
            job, "audiobook", status="in_progress", remote_status="downloading",
        )
        self.refresh()
        self.assertEqual(self.db.get_acquisition_job(self.reader.id, job["id"])["linked_abs_id"], "aud-14")
        self.assertEqual(self.db.get_acquisition_request(self.reader.id, pending["id"])["status"], "in_progress")
        # It arrives hours later, after the original mapping is already linked.
        self.db.update_acquisition_request(
            self.reader.id, pending["id"], status="arrived", remote_status="complete",
        )
        self.service = AcquisitionService(self.db, self.pairer)
        self.refresh()
        receipt = self.db.get_acquisition_request(self.reader.id, pending["id"])
        self.assertEqual((receipt["service"], receipt["remote_status"], receipt["status"]),
                         ("Shelfmark", "complete", "arrived"))
        # Shelfmark's completion of a *different* download does not prove it
        # delivered the already-owned ABS copy. Never invent that provenance.
        self.assertIsNone(receipt["arrived_source_id"])
        self.assertIsNone(receipt["linked_abs_id"])
        self.assertEqual(self.db.get_acquisition_job(self.reader.id, job["id"])["linked_abs_id"], "aud-14")
        self.assertEqual(len(self.pairer.calls), 1)

    def test_late_receipt_does_not_claim_a_different_indistinguishable_copy(self):
        job = self.make_job()
        self.refresh()
        self.assertEqual(self.db.get_acquisition_job(self.reader.id, job["id"])["linked_abs_id"], "aud-14")
        receipt = self.add_receipt(job, "audiobook", status="arrived", remote_status="complete")
        self.candidates["audiobook"] = [audio(), audio("BookLore", "other-copy")]
        self.refresh()
        saved = self.db.get_acquisition_request(self.reader.id, receipt["id"])
        self.assertEqual(saved["status"], "arrived")
        self.assertIsNone(saved["arrived_source_id"])
        self.assertIsNone(saved["linked_abs_id"])
        job = self.db.get_acquisition_job(self.reader.id, job["id"])
        self.assertEqual(job["audio_library_state"], "needs_review")
        self.assertEqual(job["linked_abs_id"], "aud-14")

    def test_open_bookorbit_request_waits_for_the_book_bookorbit_names(self):
        job = self.make_job()
        # A same-title copy is already in the library (an older or broken edition).
        self.candidates["audiobook"] = [audio("BookOrbit", "42")]
        receipt = self.add_receipt(
            job, "audiobook", service="BookOrbit",
            status="in_progress", remote_status="downloading",
        )
        self.bo.get_request.return_value = {"status": "downloading"}
        self.refresh()
        waiting = self.db.get_acquisition_job(self.reader.id, job["id"])
        self.assertIsNone(waiting["linked_abs_id"])
        self.assertIsNone(waiting["audio_source_id"])
        self.assertEqual(waiting["audio_library_state"], "waiting_import")
        self.assertEqual(self.pairer.calls, [])
        self.bo.get_request.return_value = {"status": "available", "matchedBookId": 42}
        self.bo.get_book_detail.return_value = {
            "id": 42, "title": "Title", "authors": [{"name": "Author"}],
            "seriesName": "Series", "seriesIndex": 2,
            "files": [{"id": 19, "format": "m4b", "role": "primary", "filename": "Title.m4b"}],
        }
        self.db.update_acquisition_request(
            self.reader.id, receipt["id"], last_checked_at=utcnow() - timedelta(minutes=1),
        )
        self.refresh()
        updated = self.db.get_acquisition_request(self.reader.id, receipt["id"])
        self.assertEqual((updated["arrived_source"], updated["arrived_source_id"],
                          updated["status"], updated["linked_abs_id"]),
                         ("BookOrbit", "42", "paired", "bookorbit:42"))
        self.assertEqual(len(self.pairer.calls), 1)

    def test_later_bookorbit_different_edition_is_recorded_for_review_without_takeover(self):
        job = self.make_job()
        self.candidates["audiobook"] = [audio("BookOrbit", "42")]
        self.refresh()  # the reader's own copy pairs before any request is made
        receipt = self.add_receipt(
            job, "audiobook", service="BookOrbit",
            status="in_progress", remote_status="downloading",
        )
        self.bo.get_request.return_value = {"status": "available", "matchedBookId": 99}
        self.bo.get_book_detail.return_value = {
            "id": 99, "title": "Title", "authors": [{"name": "Author"}],
            "seriesName": "Series", "seriesIndex": 2,
            "files": [{"id": 91, "format": "m4b", "role": "primary", "filename": "Different.m4b"}],
        }
        self.db.update_acquisition_request(
            self.reader.id, receipt["id"], last_checked_at=utcnow() - timedelta(minutes=1),
        )
        self.refresh()
        updated = self.db.get_acquisition_request(self.reader.id, receipt["id"])
        self.assertEqual((updated["arrived_source"], updated["arrived_source_id"],
                          updated["status"]), ("BookOrbit", "99", "needs_look"))
        saved = self.db.get_acquisition_job(self.reader.id, job["id"])
        self.assertEqual((saved["audio_source_id"], saved["linked_abs_id"]),
                         ("42", "bookorbit:42"))
        self.assertEqual(len(self.pairer.calls), 1)

    def test_confirmed_bookorbit_both_request_pairs_unabridged_suffix_before_reindex(self):
        title = "Love in the Age of Mechanical Reproduction"
        job = self.db.create_acquisition_job(
            self.reader.id, title, ["ebook", "audiobook"],
            ebook={"source": "BookOrbit", "source_id": "6508", "filename": "Love.epub"},
        )
        receipt = self.add_receipt(
            job, "audiobook", service="BookOrbit", status="in_progress",
            remote_status="downloading", remote_id="request35",
        )
        self.candidates["ebook"] = [{
            "source": "BookOrbit", "source_id": "6508", "filename": "Love.epub",
            "title": title, "authors": None,
        }]
        self.candidates["audiobook"] = []
        self.bo.get_request.return_value = {"status": "available", "matchedBookId": 6509}
        self.bo.get_book_detail.return_value = {
            "id": 6509, "title": f"{title}: A Novel (Unabridged)",
            "authors": [{"name": "Judd Trichter"}], "isbn13": "9781250036018",
            "files": [{"id": "track-1", "format": "mp3", "role": "primary"}],
        }

        # BookOrbit's search has not indexed the new copy yet; the named book is read by its ID.
        self.service.shelf_watch_service = MagicMock()
        self.refresh()
        saved = self.db.get_acquisition_job(self.reader.id, job["id"])
        arrived = self.db.get_acquisition_request(self.reader.id, receipt["id"])
        self.assertEqual(saved["linked_abs_id"], "bookorbit:6509")
        self.assertEqual((saved["ebook_source_id"], saved["audio_source_id"]), ("6508", "6509"))
        self.assertEqual((arrived["arrived_source"], arrived["arrived_source_id"], arrived["status"]),
                         ("BookOrbit", "6509", "paired"))
        self.assertTrue(self.db.is_user_linked(self.reader.id, "bookorbit:6509"))
        self.assertEqual(self.bo.get_book_detail.call_args.kwargs,
                         {"force": True, "fresh_only": True, "strict": True})
        self.bo.add_book_id_to_shelf.assert_called_once_with("6508")
        self.service.shelf_watch_service._request_readalong_for_audio_match.assert_called_once()
        readalong_book = self.service.shelf_watch_service._request_readalong_for_audio_match.call_args.args[0]
        self.assertEqual(readalong_book.abs_id, "bookorbit:6509")

    def test_bookorbit_metadata_conflict_stays_needs_review_without_fallback(self):
        title = "Love in the Age of Mechanical Reproduction"
        job = self.db.create_acquisition_job(
            self.reader.id, title, ["audiobook"], authors="Expected Author",
        )
        receipt = self.add_receipt(
            job, "audiobook", service="BookOrbit", status="in_progress",
            remote_status="downloading", remote_id="request35",
        )
        self.bo.get_request.return_value = {"status": "available", "matchedBookId": 6509}
        self.bo.get_book_detail.return_value = {
            "id": 6509, "title": f"{title}: A Novel (Unabridged)",
            "authors": [{"name": "Different Author"}],
            "files": [{"id": "track-1", "format": "mp3", "role": "primary"}],
        }
        self.candidates["audiobook"] = [{
            "source": "BookLore", "source_id": "other-copy", "title": title,
            "authors": "Expected Author",
        }]

        self.refresh()
        saved = self.db.get_acquisition_job(self.reader.id, job["id"])
        receipt = self.db.get_acquisition_request(self.reader.id, receipt["id"])
        self.assertEqual(saved["audio_library_state"], "needs_review")
        self.assertIn("metadata conflicts", saved["audio_library_reason"])
        self.assertEqual(receipt["status"], "needs_look")
        self.assertIsNone(receipt["arrived_source_id"])
        self.assertIsNone(saved["audio_source_id"])
        self.assertIsNone(saved["linked_abs_id"])
        # Only the book BookOrbit named is offered, never the other library's copy.
        self.assertEqual([(c["source"], c["source_id"]) for c in saved["review_candidates"]["audiobook"]],
                         [("BookOrbit", "6509")])

    def _named_audio_arrival(self, title, authors="Author", series_index=None, remote_id="request51"):
        job = self.db.create_acquisition_job(
            self.reader.id, "Incursion", ["audiobook"], authors="Author", series_index=series_index,
        )
        receipt = self.add_receipt(
            job, "audiobook", service="BookOrbit", status="in_progress",
            remote_status="downloading", remote_id=remote_id,
        )
        self.bo.get_request.return_value = {"status": "available", "matchedBookId": 7274}
        self.bo.get_book_detail.return_value = {
            "id": 7274, "title": title, "authors": [{"name": authors}],
            "files": [{"id": "track-1", "format": "m4b", "role": "primary"}],
        }
        self.candidates["audiobook"] = []
        self.refresh()
        return (self.db.get_acquisition_job(self.reader.id, job["id"]),
                self.db.get_acquisition_request(self.reader.id, receipt["id"]))

    def test_bookorbit_named_copy_titled_with_a_tagline_and_series_is_accepted(self):
        # Live 2026-12-01: requested "Incursion"; BookOrbit filed its own item under the full
        # marketing title and the half sat at "Edition review needed" with nothing to choose.
        saved, receipt = self._named_audio_arrival(
            "Incursion: A Space Opera Harem Adventure (The Lost Fleet, Book 1) (Unabridged)")
        self.assertEqual((saved["audio_source"], saved["audio_source_id"]), ("BookOrbit", "7274"))
        self.assertEqual(saved["audio_library_state"], "indexed")
        self.assertEqual(receipt["status"], "arrived")

    def test_bookorbit_named_tagline_copy_still_refuses_other_editions_authors_and_volumes(self):
        for title, authors, index in (
            ("Incursion: A Space Opera Adventure (Abridged)", "Author", None),
            ("Incursion: A Space Opera Adventure", "Someone Else", None),
            ("Incursion: A Space Opera Adventure (The Lost Fleet, Book 3)", "Author", 2),
        ):
            with self.subTest(title=title, authors=authors):
                saved, receipt = self._named_audio_arrival(title, authors, index, remote_id=title)
                self.assertIsNone(saved["audio_source_id"])
                self.assertEqual(saved["audio_library_state"], "needs_review")
                self.assertEqual(receipt["status"], "needs_look")

    def test_reader_confirms_the_book_bookorbit_named_despite_conflicting_metadata(self):
        saved, receipt = self._named_audio_arrival("Incursion: Collector's Edition", "Someone Else")
        (offered,) = saved["review_candidates"]["audiobook"]
        self.assertEqual((offered["source"], offered["source_id"]), ("BookOrbit", "7274"))

        chosen, error = self.service.choose_review_candidate(
            self.reader.id, saved["id"], "audiobook", offered, self.clients,
        )

        self.assertIsNone(error)
        self.assertEqual((chosen["audio_source_id"], chosen["audio_library_state"]), ("7274", "indexed"))
        self.db.update_acquisition_request(
            self.reader.id, receipt["id"], last_checked_at=utcnow() - timedelta(minutes=11),
        )
        self.refresh()
        saved = self.db.get_acquisition_job(self.reader.id, saved["id"])
        receipt = self.db.get_acquisition_request(self.reader.id, receipt["id"])
        self.assertEqual((saved["audio_source_id"], saved["audio_library_state"]), ("7274", "indexed"))
        self.assertEqual((receipt["status"], receipt["arrived_source_id"]), ("arrived", "7274"))

    def test_delivered_copy_titled_with_a_tagline_is_offered_not_taken(self):
        job = self.db.create_acquisition_job(self.reader.id, "Incursion", ["ebook"], authors="Author")
        self.add_receipt(job, "ebook", service="Shelfmark", status="arrived", remote_status="complete")
        tagline = {**ebook(source="BookLore", id="88", filename="Incursion_ A Space Opera Adventure.epub"),
                   "title": "Incursion: A Space Opera Adventure (The Lost Fleet Book 1)",
                   "series_name": None, "series_index": None}
        self.candidates["ebook"] = [tagline]

        self.refresh()

        saved = self.db.get_acquisition_job(self.reader.id, job["id"])
        self.assertIsNone(saved["ebook_source_id"])
        self.assertEqual(saved["ebook_library_state"], "needs_review")
        (offered,) = saved["review_candidates"]["ebook"]
        chosen, error = self.service.choose_review_candidate(
            self.reader.id, job["id"], "ebook", offered, self.clients,
        )
        self.assertIsNone(error)
        self.assertEqual((chosen["ebook_source_id"], chosen["ebook_library_state"]), ("88", "indexed"))

    def test_bookorbit_wrong_format_stays_needs_review_without_provenance(self):
        job = self.db.create_acquisition_job(self.reader.id, "Title", ["audiobook"])
        receipt = self.add_receipt(
            job, "audiobook", service="BookOrbit", status="in_progress",
            remote_status="downloading", remote_id="request35",
        )
        self.bo.get_request.return_value = {"status": "available", "matchedBookId": 6509}
        self.bo.get_book_detail.return_value = {
            "id": 6509, "title": "Title", "files": [{"id": "book-file", "format": "epub"}],
        }

        self.refresh()
        saved = self.db.get_acquisition_job(self.reader.id, job["id"])
        receipt = self.db.get_acquisition_request(self.reader.id, receipt["id"])
        self.assertEqual(saved["audio_library_state"], "needs_review")
        self.assertIn("format could not be verified", saved["audio_library_reason"])
        self.assertEqual(receipt["status"], "needs_look")
        self.assertIsNone(receipt["arrived_source_id"])
        self.assertIsNone(saved["linked_abs_id"])

    def test_bookorbit_unabridged_suffix_is_provider_identity_only(self):
        job = {"title": "Love in the Age of Mechanical Reproduction"}
        candidate = {
            "source": "BookOrbit", "source_id": "6509",
            "title": f"{job['title']}: A Novel (Unabridged)",
        }
        self.assertFalse(AcquisitionService._candidate_matches(job, candidate))
        self.assertTrue(AcquisitionService._candidate_matches(
            job, candidate, explicit=True,
        ))
        self.assertFalse(AcquisitionService._candidate_matches(
            job, {**candidate, "title": f"{job['title']}: Abridged"},
            explicit=True,
        ))

    def test_bookorbit_arrival_reads_its_subtitle_as_part_of_the_title(self):
        # Live 2026-11-26: BookOrbit filed the request title as "Title: Subtitle" but keeps the
        # book's subtitle in its own field, so the bare title looked like a metadata conflict.
        job = self.db.create_acquisition_job(
            self.reader.id, "Short Title: The True Story of Someone", ["audiobook"],
        )
        receipt = self.add_receipt(
            job, "audiobook", service="BookOrbit", status="in_progress",
            remote_status="downloading", remote_id="request44",
        )
        self.bo.get_request.return_value = {"status": "available", "matchedBookId": 7264}
        self.bo.get_book_detail.return_value = {
            "id": 7264, "title": "Short Title", "subtitle": "The True Story of Someone",
            "authors": [], "isbn13": "9780399584022",
            "files": [{"id": "track-1", "format": "m4b", "role": "primary"}],
        }
        same_short_title = {"source": "BookOrbit", "source_id": "99", "title": "Short Title",
                            "subtitle": "Another Story", "authors": "", "isbn13": "9780399584022"}

        # BookOrbit's search misses the filed copy; the receipt's book ID still finds it.
        with patch("src.services.acquisition_service.search_reader_library",
                   return_value=([same_short_title], {})):
            self.refresh()
        saved = self.db.get_acquisition_job(self.reader.id, job["id"])
        receipt = self.db.get_acquisition_request(self.reader.id, receipt["id"])
        self.assertNotEqual(receipt["status"], "needs_look")
        self.assertEqual((receipt["arrived_source"], receipt["arrived_source_id"]), ("BookOrbit", "7264"))
        self.assertEqual((saved["audio_source"], saved["audio_source_id"]), ("BookOrbit", "7264"))

    def test_bookorbit_arrival_the_title_search_misses_is_found_by_its_id(self):
        # Live 2026-12-01: BookOrbit filed the requested "Good Me, Bad Me" ebook as "Good Me Bad Me";
        # its search is a literal substring match, so the requested title never found the arrived copy.
        # The receipt already names BookOrbit's book, so it is read by that ID.
        job = self.db.create_acquisition_job(self.reader.id, "Comma Title, Second Half", ["ebook"])
        self.add_receipt(
            job, "ebook", service="BookOrbit", status="in_progress",
            remote_status="downloading", remote_id="request49",
        )
        self.bo.get_request.return_value = {"status": "available", "matchedBookId": 7273}
        self.bo.get_book_detail.return_value = {
            "id": 7273, "title": "Comma Title Second Half", "subtitle": "A Novel",
            "authors": [{"name": "Some Author"}], "isbn13": "9781405923934",
            "files": [{"id": 5, "format": "epub", "role": "primary", "filename": "Comma Title Second Half.epub"}],
        }
        with patch("src.services.acquisition_service.search_reader_library", return_value=([], {})):
            self.refresh()
        saved = self.db.get_acquisition_job(self.reader.id, job["id"])
        self.assertEqual((saved["ebook_source"], saved["ebook_source_id"]), ("BookOrbit", "7273"))
        self.assertEqual(saved["ebook_filename"], "Comma Title Second Half.epub")
        self.assertEqual(saved["ebook_library_state"], "indexed")

        # A failed read is not proof the copy is gone: the indexed half stays indexed.
        with patch("src.services.acquisition_service.search_reader_library", return_value=([], {})):
            self.bo.get_book_detail.side_effect = RuntimeError("BookOrbit book detail could not be read")
            self.refresh()
            self.assertEqual(self.db.get_acquisition_job(self.reader.id, job["id"])["ebook_library_state"], "indexed")
            # BookOrbit answering 404 does prove it.
            self.bo.get_book_detail.side_effect = None
            self.bo.get_book_detail.return_value = None
            self.refresh()
        self.assertEqual(self.db.get_acquisition_job(self.reader.id, job["id"])["ebook_library_state"], "waiting_import")

    def _request_bookorbit_ebook_for_abs_audio(self):
        # BookOrbit's title search misses the named ebook; ABS already has the audio.
        title = "Comma Title, Second Half"
        job = self.db.create_acquisition_job(
            self.reader.id, title, ["ebook"], authors="Some Author",
            audiobook={"source": "ABS", "source_id": "aud-14"},
        )
        self.add_receipt(
            job, "ebook", service="BookOrbit", status="in_progress",
            remote_status="downloading", remote_id=job["id"],
        )
        self.bo.get_request.return_value = {"status": "available", "matchedBookId": 7273}
        self.bo.get_book_detail.return_value = {
            "id": 7273, "title": "Comma Title Second Half",
            "authors": [{"name": "Some Author"}],
            "files": [{"id": 5, "format": "epub", "role": "primary", "filename": "Comma Title Second Half.epub"}],
        }
        self.candidates["ebook"] = []
        self.candidates["audiobook"] = [dict(audio(), title=title, authors="Some Author")]
        return job

    def _mock_reader_shelf_api(self, shelf=None, *, allow_global_fallback=False):
        from src.api.bookorbit_client import BookOrbitClient
        # Exercise the real API method's per-client shelf resolution, but no network.
        credentials = {"__allow_global_fallback__": allow_global_fallback}
        if shelf is not None:
            credentials["BOOKORBIT_SHELF_NAME"] = shelf
        client = BookOrbitClient(credentials=credentials)
        client.ensure_shelf_exists = MagicMock(return_value=42)
        client._make_request = MagicMock(return_value=MagicMock(status_code=201))
        self.bo.add_book_id_to_shelf.side_effect = client.add_book_id_to_shelf
        return client

    def test_new_bookorbit_request_pair_shelves_exact_ebook_for_reader_once(self):
        job = self._request_bookorbit_ebook_for_abs_audio()
        client = self._mock_reader_shelf_api("Reader's Kobo")
        with patch.dict(os.environ, {"BOOKORBIT_SHELF_NAME": "Admin shelf"}):
            self.refresh()
            saved = self.db.get_acquisition_job(self.reader.id, job["id"])
            self.assertEqual(saved["linked_abs_id"], "aud-14")
            self.assertEqual(saved["ebook_source_id"], "7273")
            self.bo.add_book_id_to_shelf.assert_called_once_with("7273")
            client.ensure_shelf_exists.assert_called_once_with("Reader's Kobo")
            client._make_request.assert_called_once_with(
                "POST", "/api/v1/collections/42/books", {"bookIds": [7273]},
            )
            # A normal refresh, then a distinct request recognizing the same mapping,
            # must not put back a book the reader may have removed.
            self.service.refresh_user(self.reader.id, None, library_clients=self.clients, force=True)
            other_job = self._request_bookorbit_ebook_for_abs_audio()
            self.refresh()
            self.assertEqual(
                self.db.get_acquisition_job(self.reader.id, other_job["id"])["linked_abs_id"],
                "aud-14",
            )
            self.assertEqual(len(self.pairer.calls), 1)
            self.bo.add_book_id_to_shelf.assert_called_once_with("7273")
            client._make_request.assert_called_once()

    def test_new_bookorbit_request_pair_defaults_to_kobo(self):
        job = self._request_bookorbit_ebook_for_abs_audio()
        client = self._mock_reader_shelf_api()
        with patch.dict(os.environ, {"BOOKORBIT_SHELF_NAME": "Admin shelf"}):
            self.refresh()
        self.assertEqual(self.db.get_acquisition_job(self.reader.id, job["id"])["linked_abs_id"], "aud-14")
        client.ensure_shelf_exists.assert_called_once_with("Kobo")

    def test_new_bookorbit_request_pair_with_blank_inherited_shelf_defaults_to_kobo(self):
        self._request_bookorbit_ebook_for_abs_audio()
        client = self._mock_reader_shelf_api("", allow_global_fallback=True)
        with patch.dict(os.environ, {"BOOKORBIT_SHELF_NAME": ""}):
            self.refresh()
        client.ensure_shelf_exists.assert_called_once_with("Kobo")

    def test_new_bookorbit_request_pair_with_whitespace_shelf_defaults_to_kobo(self):
        self._request_bookorbit_ebook_for_abs_audio()
        client = self._mock_reader_shelf_api("   ")
        with patch.dict(os.environ, {"BOOKORBIT_SHELF_NAME": "Admin shelf"}):
            self.refresh()
        client.ensure_shelf_exists.assert_called_once_with("Kobo")

    def test_bookorbit_request_pair_survives_shelf_write_failure(self):
        job = self._request_bookorbit_ebook_for_abs_audio()
        self.bo.add_book_id_to_shelf.return_value = False
        with self.assertLogs("src.services.acquisition_service", level="WARNING") as logs:
            self.refresh()
        self.assertIn("could not add BookOrbit ebook 7273 to shelf", "\n".join(logs.output))
        self.assertEqual(self.db.get_acquisition_job(self.reader.id, job["id"])["linked_abs_id"], "aud-14")
        self.assertTrue(self.db.is_user_linked(self.reader.id, "aud-14"))
        self.bo.add_book_id_to_shelf.assert_called_once_with("7273")
        self.service.refresh_user(self.reader.id, None, library_clients=self.clients, force=True)
        self.bo.add_book_id_to_shelf.assert_called_once()

    def test_bookorbit_request_pair_survives_shelf_write_exception(self):
        job = self._request_bookorbit_ebook_for_abs_audio()
        self.bo.add_book_id_to_shelf.side_effect = RuntimeError("shelf unavailable")
        with self.assertLogs("src.services.acquisition_service", level="WARNING") as logs:
            self.refresh()
        self.assertIn("could not add BookOrbit ebook 7273 to shelf", "\n".join(logs.output))
        self.assertEqual(self.db.get_acquisition_job(self.reader.id, job["id"])["linked_abs_id"], "aud-14")
        self.bo.add_book_id_to_shelf.assert_called_once_with("7273")

    def test_failed_bookorbit_request_mapping_does_not_shelve(self):
        job = self._request_bookorbit_ebook_for_abs_audio()
        with patch.object(self.pairer, "create_audio_mapping_from_match", return_value=None):
            self.refresh()
        self.assertIsNone(self.db.get_acquisition_job(self.reader.id, job["id"])["linked_abs_id"])
        self.bo.add_book_id_to_shelf.assert_not_called()

    def test_non_bookorbit_request_pair_does_not_write_bookorbit_shelf(self):
        job = self.make_job()
        self.candidates["ebook"] = [ebook("BookLore", "13")]
        self.refresh()
        self.assertEqual(self.db.get_acquisition_job(self.reader.id, job["id"])["linked_abs_id"], "aud-14")
        self.bo.add_book_id_to_shelf.assert_not_called()

    def test_bookorbit_audio_pair_still_requests_readalong_when_shelving_fails(self):
        job = self.make_job()
        self.candidates["audiobook"] = [audio("BookOrbit", "14")]
        self.service.shelf_watch_service = MagicMock()
        self.bo.add_book_id_to_shelf.side_effect = RuntimeError("shelf unavailable")
        with self.assertLogs("src.services.acquisition_service", level="WARNING") as logs:
            self.refresh()
        self.assertIn("could not add BookOrbit ebook 13 to shelf", "\n".join(logs.output))
        self.assertEqual(self.db.get_acquisition_job(self.reader.id, job["id"])["linked_abs_id"], "bookorbit:14")
        self.bo.add_book_id_to_shelf.assert_called_once_with("13")
        self.service.shelf_watch_service._request_readalong_for_audio_match.assert_called_once()

    def test_saved_bookorbit_half_without_a_receipt_is_revalidated_by_its_id(self):
        # A reader-chosen (or already-owned) BookOrbit copy has no receipt handle; the title
        # search misses it the same way, so its saved ID is read directly.
        job = self.db.create_acquisition_job(self.reader.id, "Comma Title, Second Half", ["ebook"])
        self.db.confirm_acquisition_arrival(
            self.reader.id, job["id"], "ebook",
            {"source": "BookOrbit", "source_id": "7273", "filename": "Comma Title Second Half.epub"},
        )
        self.bo.get_book_detail.return_value = {
            "id": 7273, "title": "Comma Title Second Half", "authors": [{"name": "Some Author"}],
            "files": [{"id": 5, "format": "epub", "role": "primary", "filename": "Comma Title Second Half.epub"}],
        }
        with patch("src.services.acquisition_service.search_reader_library", return_value=([], {})):
            self.refresh()
        self.assertEqual(self.db.get_acquisition_job(self.reader.id, job["id"])["ebook_library_state"], "indexed")

    def test_bookorbit_arrival_is_confirmed_while_another_library_is_unreachable(self):
        # BookOrbit named and returned the copy; a different library being down (or BookOrbit's
        # 20-hit search page filling up) must not hold the first arrival at catalog_unavailable.
        job = self.db.create_acquisition_job(self.reader.id, "Comma Title, Second Half", ["ebook"])
        self.add_receipt(
            job, "ebook", service="BookOrbit", status="in_progress",
            remote_status="downloading", remote_id="request50",
        )
        self.bo.get_request.return_value = {"status": "available", "matchedBookId": 7273}
        self.bo.get_book_detail.return_value = {
            "id": 7273, "title": "Comma Title Second Half", "authors": [{"name": "Some Author"}],
            "files": [{"id": 5, "format": "epub", "role": "primary", "filename": "Comma Title Second Half.epub"}],
        }
        with patch("src.services.acquisition_service.search_reader_library",
                   return_value=([], {"Kavita": "catalog_unavailable"})):
            self.refresh()
        saved = self.db.get_acquisition_job(self.reader.id, job["id"])
        self.assertEqual((saved["ebook_source_id"], saved["ebook_library_state"]), ("7273", "indexed"))

    def test_available_bookorbit_request_with_unread_named_copy_does_not_pair_another_edition(self):
        job = self.make_job(audio_identity={"source": "ABS", "source_id": "aud-14"})
        receipt = self.add_receipt(
            job, "ebook", service="BookOrbit", status="in_progress", remote_status="downloading",
        )
        self.bo.get_request.return_value = {"status": "available", "matchedBookId": 7273}
        self.bo.get_book_detail.return_value = None
        self.candidates["ebook"] = [ebook(source="BookLore", id="55", filename="Older edition.epub")]

        self.refresh()

        saved = self.db.get_acquisition_job(self.reader.id, job["id"])
        arrived = self.db.get_acquisition_request(self.reader.id, receipt["id"])
        self.assertEqual(arrived["remote_status"], "available")
        self.assertIsNone(arrived["arrived_source_id"])
        self.assertIsNone(saved["linked_abs_id"])
        self.assertIsNone(saved["ebook_source_id"])

    def test_bookorbit_named_copy_unreadable_waits_instead_of_pairing_another_edition(self):
        job = self.make_job(audio_identity={"source": "ABS", "source_id": "aud-14"})
        receipt = self.add_receipt(
            job, "ebook", service="BookOrbit", status="in_progress", remote_status="downloading",
        )
        self.bo.get_request.return_value = {"status": "available", "matchedBookId": 7273}
        self.bo.get_book_detail.side_effect = RuntimeError("BookOrbit book detail could not be read")
        self.candidates["ebook"] = [ebook(source="BookLore", id="55", filename="Older edition.epub")]

        self.refresh()

        saved = self.db.get_acquisition_job(self.reader.id, job["id"])
        unread = self.db.get_acquisition_request(self.reader.id, receipt["id"])
        self.assertEqual((unread["status"], unread["remote_status"]), ("in_progress", "available"))
        self.assertIsNone(unread["arrived_source_id"])
        self.assertIsNone(saved["linked_abs_id"])
        self.assertIsNone(saved["ebook_source_id"])
        self.assertEqual(saved["ebook_library_state"], "waiting_import")

    def test_bookorbit_saved_ebook_404_demotes_despite_incomplete_title_search(self):
        job = self.make_job(formats=("ebook",))
        self.db.confirm_acquisition_arrival(
            self.reader.id, job["id"], "ebook",
            {"source": "BookOrbit", "source_id": "7273", "filename": "Title.epub"},
        )
        self.candidates["ebook"] = []
        self.errors["ebook"] = {"BookOrbit": "catalog_page_limit_reached"}
        self.bo.get_book_detail.return_value = None  # Strict detail means a 404.

        self.refresh()

        self.bo.get_book_detail.assert_called_once_with("7273", force=True, fresh_only=True, strict=True)
        saved = self.db.get_acquisition_job(self.reader.id, job["id"])
        self.assertEqual(saved["ebook_library_state"], "waiting_import")

    def test_reader_can_reselect_renamed_file_of_saved_bookorbit_ebook(self):
        job = self.make_job(formats=("ebook",))
        self.db.confirm_acquisition_arrival(
            self.reader.id, job["id"], "ebook",
            {"source": "BookOrbit", "source_id": "7273", "filename": "Old Title.epub"},
        )
        self.candidates["ebook"] = []
        self.bo.get_book_detail.return_value = {
            "id": 7273, "title": "Title", "authors": [{"name": "Author"}],
            "seriesName": "Series", "seriesIndex": 2,
            "files": [{"format": "epub", "role": "primary", "filename": "New Title.epub"}],
        }

        self.refresh()

        saved = self.db.get_acquisition_job(self.reader.id, job["id"])
        self.assertEqual(saved["ebook_library_state"], "needs_review")
        (offered,) = saved["review_candidates"]["ebook"]
        self.assertEqual(offered["filename"], "New Title.epub")
        chosen, error = self.service.choose_review_candidate(
            self.reader.id, job["id"], "ebook", offered, self.clients,
        )
        self.assertIsNone(error)
        self.assertEqual((chosen["ebook_library_state"], chosen["ebook_filename"]), ("indexed", "New Title.epub"))

    def test_bookorbit_ebook_arrival_never_records_a_generated_readalong(self):
        # matchedBookId named an audiobook entry whose only EPUB is BookBridge's read-along.
        job = self.db.create_acquisition_job(self.reader.id, "Title", ["ebook"])
        receipt = self.add_receipt(
            job, "ebook", service="BookOrbit", status="in_progress",
            remote_status="downloading", remote_id="request51",
        )
        self.bo.get_request.return_value = {"status": "available", "matchedBookId": 6600}
        self.bo.get_book_detail.return_value = {
            "id": 6600, "title": "Title", "authors": [{"name": "Some Author"}],
            "files": [{"id": 1, "format": "m4b", "role": "primary", "filename": "Title.m4b"},
                      {"id": 2, "format": "epub", "role": "supplementary", "filename": "Title.readalong.epub"}],
        }
        with patch("src.services.acquisition_service.search_reader_library", return_value=([], {})):
            self.refresh()
        receipt = self.db.get_acquisition_request(self.reader.id, receipt["id"])
        saved = self.db.get_acquisition_job(self.reader.id, job["id"])
        self.assertEqual(receipt["status"], "needs_look")
        self.assertIsNone(receipt["arrived_filename"])
        self.assertIsNone(saved["ebook_source_id"])

    def test_review_choice_the_title_search_misses_is_confirmed_by_its_bookorbit_id(self):
        job = self.db.create_acquisition_job(self.reader.id, "Comma Title, Second Half", ["ebook"])
        offered = {"source": "BookOrbit", "source_id": "7273", "filename": "Renamed.epub",
                   "title": "Comma Title Second Half", "authors": "Some Author"}
        self.db.set_acquisition_library_state(
            self.reader.id, job["id"], "ebook", "needs_review", "choose", candidates=[offered],
        )
        self.bo.get_book_detail.return_value = {
            "id": 7273, "title": "Comma Title Second Half", "authors": [{"name": "Some Author"}],
            "files": [{"id": 5, "format": "epub", "role": "primary", "filename": "Renamed.epub"}],
        }
        with patch("src.services.acquisition_service.search_reader_library", return_value=([], {})):
            saved, error = self.service.choose_review_candidate(
                self.reader.id, job["id"], "ebook",
                {"source": "BookOrbit", "source_id": "7273", "filename": "Renamed.epub"}, self.clients,
            )
        self.assertIsNone(error)
        self.assertEqual((saved["ebook_source_id"], saved["ebook_filename"], saved["ebook_library_state"]),
                         ("7273", "Renamed.epub", "indexed"))

    def test_reader_confirmed_grimmory_copy_found_only_by_short_title_stays_indexed(self):
        job = self.db.create_acquisition_job(self.reader.id, "Short Title: A Novel", ["ebook"])
        receipt = self.add_receipt(job, "ebook")
        identity = {"source": "BookLore", "source_id": "55", "filename": "Short Title.epub"}
        self.db.confirm_acquisition_arrival(self.reader.id, job["id"], "ebook", identity, receipt_id=receipt["id"])
        retitled = {**identity, "title": "Short Title", "subtitle": "A Novel", "authors": ""}

        def library_search(_clients, _kind, query):
            return ([retitled] if query == "Short Title" else []), {}

        with patch("src.services.acquisition_service.search_reader_library", side_effect=library_search):
            self.refresh()
        saved = self.db.get_acquisition_job(self.reader.id, job["id"])
        self.assertEqual((saved["ebook_source"], saved["ebook_library_state"]), ("BookLore", "indexed"))

    def test_bookorbit_subtitle_does_not_excuse_a_different_title(self):
        job = {"title": "Short Title: The True Story of Someone"}
        candidate = {"source": "BookOrbit", "source_id": "1", "title": "Short Title",
                     "subtitle": "A Different Story"}
        self.assertFalse(AcquisitionService._candidate_matches(job, candidate, explicit=True))

    def test_bookorbit_arrival_rejects_contradictory_request_and_detail_ids(self):
        job = self.db.create_acquisition_job(self.reader.id, "Title", ["audiobook"])
        receipt = self.add_receipt(job, "audiobook", service="BookOrbit", remote_id="request-1")
        detail = {
            "id": 6509, "title": "Title", "files": [{"id": "track", "format": "mp3", "role": "primary"}],
        }
        self.bo.get_book_detail.return_value = detail

        for remote in (
            {"id": "other-request", "status": "available", "matchedBookId": 6509},
            {"id": "request-1", "mediaKind": "ebook", "status": "available", "matchedBookId": 6509},
        ):
            self.service._record_bookorbit_job_arrival(self.reader.id, receipt, remote, self.bo)
            self.assertIsNone(self.db.get_acquisition_request(self.reader.id, receipt["id"])["arrived_source_id"])
        self.bo.get_book_detail.assert_not_called()

        self.bo.get_book_detail.return_value = {**detail, "id": 6510}
        self.service._record_bookorbit_job_arrival(self.reader.id, receipt, {
            "id": "request-1", "mediaKind": "audiobook", "status": "available", "matchedBookId": 6509,
        }, self.bo)
        self.bo.get_book_detail.assert_called_once_with(6509, force=True, fresh_only=True, strict=True)
        saved = self.db.get_acquisition_request(self.reader.id, receipt["id"])
        self.assertIsNone(saved["arrived_source_id"])
        # Review 2026-12-01: a contradictory answer waits like an unread one, so the refresh
        # cannot pair another same-title copy in its place.
        self.assertEqual(saved["status"], "in_progress")

    def test_unresolved_delivery_review_survives_transient_and_contradictory_refreshes(self):
        title = "Love in the Age of Mechanical Reproduction"
        job = self.db.create_acquisition_job(self.reader.id, title, ["audiobook"], authors="Expected Author")
        receipt = self.add_receipt(
            job, "audiobook", service="BookOrbit", status="in_progress",
            remote_status="downloading", remote_id="request35",
        )
        self.bo.get_request.return_value = {"status": "available", "matchedBookId": 6509}
        self.bo.get_book_detail.return_value = {
            "id": 6509, "title": f"{title}: A Novel (Unabridged)",
            "authors": [{"name": "Different Author"}],
            "files": [{"id": "track-1", "format": "mp3", "role": "primary"}],
        }
        self.candidates["audiobook"] = [{
            "source": "BookLore", "source_id": "other-copy", "title": title,
            "authors": "Expected Author",
        }]

        self.refresh()
        first = self.db.get_acquisition_job(self.reader.id, job["id"])
        self.assertEqual(first["audio_library_state"], "needs_review")
        for detail, remote in (
            (RuntimeError("BookOrbit book detail could not be read"), {"status": "available", "matchedBookId": 6509}),
            (self.bo.get_book_detail.return_value, {
                "id": "another-request", "mediaKind": "audiobook",
                "status": "available", "matchedBookId": 6509,
            }),
        ):
            self.bo.get_book_detail.side_effect = detail if isinstance(detail, Exception) else None
            self.bo.get_book_detail.return_value = detail
            self.bo.get_request.return_value = remote
            self.db.update_acquisition_request(
                self.reader.id, receipt["id"], last_checked_at=utcnow() - timedelta(minutes=11),
            )
            self.refresh()
            saved = self.db.get_acquisition_job(self.reader.id, job["id"])
            saved_receipt = self.db.get_acquisition_request(self.reader.id, receipt["id"])
            self.assertEqual(saved["audio_library_state"], "needs_review")
            self.assertEqual(saved_receipt["status"], "needs_look")
            self.assertEqual(saved_receipt["status_detail"], first["audio_library_reason"])
            self.assertIsNone(saved["audio_source_id"])
            self.assertEqual([(c["source"], c["source_id"]) for c in saved["review_candidates"]["audiobook"]],
                             [("BookOrbit", "6509")])

        self.bo.get_request.return_value = {
            "id": "request35", "mediaKind": "audiobook", "status": "available", "matchedBookId": 6509,
        }
        self.bo.get_book_detail.return_value = {
            "id": 6509, "title": title, "authors": [{"name": "Expected Author"}],
            "files": [{"id": "track-1", "format": "mp3", "role": "primary"}],
        }
        self.candidates["audiobook"].append({
            "source": "BookOrbit", "source_id": "6509", "title": title, "authors": "Expected Author",
        })
        self.db.update_acquisition_request(
            self.reader.id, receipt["id"], last_checked_at=utcnow() - timedelta(minutes=11),
        )
        self.refresh()
        saved = self.db.get_acquisition_job(self.reader.id, job["id"])
        saved_receipt = self.db.get_acquisition_request(self.reader.id, receipt["id"])
        self.assertEqual((saved["audio_library_state"], saved["audio_source_id"]), ("indexed", "6509"))
        self.assertEqual((saved_receipt["status"], saved_receipt["status_detail"]), ("arrived", None))

    def test_dismissed_delivery_review_does_not_block_valid_library_match(self):
        title = "Love in the Age of Mechanical Reproduction"
        job = self.db.create_acquisition_job(self.reader.id, title, ["audiobook"], authors="Writer")
        receipt = self.add_receipt(
            job, "audiobook", service="BookOrbit", status="in_progress",
            remote_status="downloading", remote_id="request35",
        )
        self.bo.get_request.return_value = {"status": "available", "matchedBookId": 6509}
        self.bo.get_book_detail.return_value = {"id": 6509, "title": title, "files": []}
        self.candidates["audiobook"] = []
        self.refresh()
        self.assertEqual(self.db.get_acquisition_job(self.reader.id, job["id"])["audio_library_state"], "needs_review")
        self.db.update_acquisition_request(self.reader.id, receipt["id"], dismissed=True)
        self.bo.get_book_detail.return_value = {
            "id": 6509, "title": title,
            "files": [{"id": "track-1", "format": "mp3", "role": "primary"}],
        }
        self.candidates["audiobook"] = [{
            "source": "BookOrbit", "source_id": "6509", "title": title, "authors": "Writer",
        }]

        self.refresh()
        saved = self.db.get_acquisition_job(self.reader.id, job["id"])
        self.assertEqual(saved["audio_source_id"], "6509")
        self.assertEqual(saved["audio_library_state"], "indexed")
        self.assertNotEqual(saved["audio_library_reason"], "BookOrbit confirmed an item, but its audiobook format could not be verified")

    def test_audio_first_on_other_day_reconciles(self):
        job = self.make_job()
        self.candidates["ebook"] = []
        self.refresh()
        self.assertEqual(self.db.get_acquisition_job(self.reader.id, job["id"])["audio_source_id"], "aud-14")
        self.candidates["ebook"] = [ebook()]
        self.service = AcquisitionService(self.db, self.pairer)
        self.refresh()
        self.assertEqual(self.db.get_acquisition_job(self.reader.id, job["id"])["linked_abs_id"], "aud-14")

    def test_forced_refresh_checks_a_request_checked_moments_ago(self):
        job = self.make_job(formats=("audiobook",))
        receipt = self.add_receipt(
            job, "audiobook", service="BookOrbit", status="in_progress", remote_status="downloading",
        )
        self.db.update_acquisition_request(self.reader.id, receipt["id"], last_checked_at=utcnow())
        self.bo.get_request.return_value = {"status": "downloading"}
        self.refresh()
        self.bo.get_request.assert_not_called()
        self.service.refresh_user(self.reader.id, None, None, library_clients=self.clients, force=True)
        self.bo.get_request.assert_called_once_with(receipt["remote_id"])

    def test_forced_refresh_pairs_an_arrival_seconds_after_the_last_check(self):
        # BookOrbit's "importing" and "available" changes can land seconds apart.
        self.service.job_reconcile_interval = timedelta(seconds=30)
        job = self.make_job()
        self.candidates["audiobook"] = [audio("BookOrbit", "42")]
        receipt = self.add_receipt(
            job, "audiobook", service="BookOrbit", status="in_progress", remote_status="importing",
        )
        self.bo.get_request.return_value = {"status": "importing"}
        self.service.refresh_user(self.reader.id, None, None, library_clients=self.clients, force=True)
        self.bo.get_request.return_value = {"status": "available", "matchedBookId": 42}
        self.bo.get_book_detail.return_value = {
            "id": 42, "title": "Title", "authors": [{"name": "Author"}],
            "seriesName": "Series", "seriesIndex": 2,
            "files": [{"id": 19, "format": "m4b", "role": "primary", "filename": "Title.m4b"}],
        }
        self.service.refresh_user(self.reader.id, None, None, library_clients=self.clients, force=True)
        self.assertEqual(self.db.get_acquisition_job(self.reader.id, job["id"])["linked_abs_id"], "bookorbit:42")
        self.assertEqual(self.db.get_acquisition_request(self.reader.id, receipt["id"])["arrived_source_id"], "42")

    def test_pending_provider_receipt_is_provenance_not_a_blocker_or_erased(self):
        job = self.make_job()
        receipt = self.add_receipt(job, "audiobook", status="in_progress", remote_status="downloading")
        self.refresh()
        saved = self.db.get_acquisition_job(self.reader.id, job["id"])
        self.assertEqual(saved["linked_abs_id"], "aud-14")
        self.assertEqual(self.db.get_acquisition_request(self.reader.id, receipt["id"])["status"], "in_progress")

    def test_same_filename_two_services_is_not_silently_paired(self):
        job = self.make_job()
        self.candidates["ebook"] = [ebook("BookOrbit", "13"), ebook("BookLore", "13")]
        self.refresh()
        saved = self.db.get_acquisition_job(self.reader.id, job["id"])
        self.assertEqual(saved["ebook_library_state"], "needs_review")
        self.assertEqual(len(saved["review_candidates"]["ebook"]), 2)
        self.assertIsNone(saved["linked_abs_id"])
        self.assertEqual(len(self.pairer.calls), 0)

    def test_series_conflict_is_not_auto_adopted(self):
        job = self.make_job()
        self.candidates["audiobook"] = [{**audio(), "series_index": 3}]
        self.refresh()
        self.assertIsNone(self.db.get_acquisition_job(self.reader.id, job["id"])["audio_source_id"])
        self.assertEqual(self.pairer.calls, [])

    def test_known_id_cannot_be_replaced_by_filename_duplicate(self):
        job = self.make_job(ebook_identity={"source": "BookOrbit", "source_id": "13", "filename": "Title.epub"})
        self.candidates["ebook"] = [ebook("BookOrbit", "99", "Title.epub")]
        self.refresh()
        saved = self.db.get_acquisition_job(self.reader.id, job["id"])
        self.assertEqual(saved["ebook_source_id"], "13")
        self.assertIsNone(saved["linked_abs_id"])

    def test_catalog_outage_does_not_prove_unique_edition(self):
        job = self.make_job()
        self.errors["ebook"] = {"BookLore": "catalog_unavailable"}
        self.refresh()
        saved = self.db.get_acquisition_job(self.reader.id, job["id"])
        self.assertEqual(saved["ebook_library_state"], "catalog_unavailable")
        self.assertIsNone(saved["linked_abs_id"])

    def test_reader_isolation_of_jobs_and_arrivals(self):
        job = self.make_job()
        self.assertEqual(self.db.get_unpaired_acquisition_jobs(self.other.id), [])
        self.assertIsNone(self.db.confirm_acquisition_arrival(
            self.other.id, job["id"], "ebook", {"source": "BookOrbit", "source_id": "13", "filename": "Title.epub"},
        ))
        self.refresh()
        self.assertIsNone(self.db.get_acquisition_job(self.other.id, job["id"]))

    def test_preserves_correct_mapping_without_taking_over_conflict(self):
        job = self.make_job()
        self.refresh()
        self.assertEqual(len(self.pairer.calls), 1)
        self.service = AcquisitionService(self.db, self.pairer)
        # User-scoped existing mapping remains correct after a restart/recheck.
        self.assertEqual(self.db.get_acquisition_job(self.reader.id, job["id"])["linked_abs_id"], "aud-14")
        self.assertEqual(len(self.pairer.calls), 1)

    def test_scan_setting_blank_is_scheduled_only(self):
        job = self.make_job()
        self.candidates["audiobook"] = []
        self.add_receipt(job, "audiobook")
        self.refresh()
        self.assertEqual(self.db.get_acquisition_job(self.reader.id, job["id"])["scan_state"], "scheduled")
        self.bo.start_library_scan_tracked.assert_not_called()

    def test_scan_accepted_then_completed_does_not_claim_book_indexed(self):
        job = self.make_job()
        self.candidates["audiobook"] = []
        self.add_receipt(job, "audiobook")
        self.db.set_user_credential(self.reader.id, "SHELFMARK_AUDIOBOOK_LIBRARY_ID", "7")
        self.refresh()
        saved = self.db.get_acquisition_job(self.reader.id, job["id"])
        self.assertEqual((saved["scan_state"], saved["scan_job_id"], saved["scan_attempts"]),
                         ("accepted", "123", 1))
        self.bo.get_scan_history.return_value = ([{"id": 123, "status": "completed"}], None)
        self.refresh()
        saved = self.db.get_acquisition_job(self.reader.id, job["id"])
        self.assertEqual(saved["scan_state"], "completed")
        self.assertIsNone(saved["audio_source_id"])
        self.assertIsNone(saved["linked_abs_id"])
        self.bo.start_library_scan_tracked.assert_called_once()

    def test_unconfigured_bookorbit_preserves_outstanding_scan_for_resume(self):
        job = self.make_job()
        self.add_receipt(job, "audiobook")
        self.db.set_acquisition_delivery_seen(self.reader.id, job["id"])
        self.db.claim_acquisition_scan(self.reader.id, job["id"], "7")
        self.db.update_acquisition_scan(
            self.reader.id, job["id"], "accepted", provider_job_id="scan-123",
        )
        self.bo.is_configured.return_value = False
        outstanding = self.db.get_acquisition_job(self.reader.id, job["id"])
        self.service._reconcile_audio_scan(self.reader.id, outstanding, self.clients, already_indexed=False)
        saved = self.db.get_acquisition_job(self.reader.id, job["id"])
        self.assertEqual((saved["scan_state"], saved["scan_job_id"], saved["scan_reason"]),
                         ("accepted", "scan-123", "reader_bookorbit_unavailable"))

        self.bo.is_configured.return_value = True
        self.bo.get_scan_history.return_value = ([{"id": "scan-123", "status": "completed"}], None)
        self.service._reconcile_audio_scan(self.reader.id, saved, self.clients, already_indexed=False)
        saved = self.db.get_acquisition_job(self.reader.id, job["id"])
        self.assertEqual((saved["scan_state"], saved["scan_job_id"]), ("completed", "scan-123"))
        self.bo.start_library_scan_tracked.assert_not_called()

    def test_shared_completed_scan_reconciles_waiting_reader_after_restart(self):
        leader = self.make_job()
        follower = self.db.create_acquisition_job(self.other.id, "Follower", ["audiobook"])
        self.add_receipt(leader, "audiobook")
        self.db.add_acquisition_request_to_job(self.other.id, follower["id"], {
            "service": "Shelfmark", "media_kind": "audiobook", "remote_kind": "download",
            "remote_id": "follower-audio", "status": "arrived", "remote_status": "complete",
        })
        for user, job in ((self.reader, leader), (self.other, follower)):
            self.db.set_acquisition_delivery_seen(user.id, job["id"])
        scope = "https://orbit.example"
        self.assertEqual(self.db.claim_acquisition_scan(
            self.reader.id, leader["id"], "7", scan_scope=scope,
        )["state"], "claimed")
        self.assertEqual(self.db.claim_acquisition_scan(
            self.other.id, follower["id"], "7", scan_scope=scope,
        )["state"], "waiting_scope")
        self.assertTrue(self.db.update_acquisition_scan(
            self.reader.id, leader["id"], "accepted", provider_job_id="scan-123",
        ))

        self.db.db_manager.close()
        self.db = DatabaseService(self.path)
        self.pairer = Pairer(self.db)
        self.service = AcquisitionService(self.db, self.pairer)
        self.bo.get_scan_scope.return_value = scope
        self.bo.get_scan_history.return_value = ([{"id": "scan-123", "status": "completed"}], None)
        saved = self.db.get_acquisition_job(self.other.id, follower["id"])
        self.assertEqual((saved["scan_state"], saved["scan_job_id"]), ("coalesced", "scan-123"))
        self.service._reconcile_audio_scan(
            self.other.id, saved, self.clients, already_indexed=False,
        )
        saved = self.db.get_acquisition_job(self.other.id, follower["id"])
        self.assertEqual((saved["scan_state"], saved["scan_job_id"]), ("completed", "scan-123"))
        self.bo.start_library_scan_tracked.assert_not_called()

    def test_outstanding_scan_waits_for_its_server_scope_to_return(self):
        job = self.make_job()
        self.candidates["audiobook"] = []
        self.add_receipt(job, "audiobook")
        scope = "https://orbit.example"
        self.db.set_acquisition_delivery_seen(self.reader.id, job["id"])
        self.db.claim_acquisition_scan(self.reader.id, job["id"], "7", scan_scope=scope)
        self.db.update_acquisition_scan(
            self.reader.id, job["id"], "accepted", provider_job_id="scan-123",
        )
        self.bo.get_scan_scope.return_value = "https://other-orbit.example"
        self.bo.get_scan_history.return_value = ([{"id": "scan-123", "status": "completed"}], None)
        saved = self.db.get_acquisition_job(self.reader.id, job["id"])
        self.service._reconcile_audio_scan(self.reader.id, saved, self.clients, already_indexed=False)
        saved = self.db.get_acquisition_job(self.reader.id, job["id"])
        self.assertEqual((saved["scan_state"], saved["scan_job_id"], saved["scan_scope"]),
                         ("accepted", "scan-123", scope))
        self.assertEqual(saved["scan_reason"], "scan_server_scope_changed")
        self.bo.get_scan_history.assert_not_called()
        self.bo.start_library_scan_tracked.assert_not_called()

        self.bo.get_scan_scope.return_value = ""
        self.service._reconcile_audio_scan(self.reader.id, saved, self.clients, already_indexed=False)
        self.assertEqual(
            self.db.get_acquisition_job(self.reader.id, job["id"])["scan_reason"],
            "scan_server_scope_unavailable",
        )
        self.bo.get_scan_history.assert_not_called()

        self.bo.get_scan_scope.return_value = scope
        self.service._reconcile_audio_scan(self.reader.id, saved, self.clients, already_indexed=False)
        self.assertEqual(self.db.get_acquisition_job(self.reader.id, job["id"])["scan_state"], "completed")
        self.bo.get_scan_history.assert_called_once_with("7")
        self.bo.start_library_scan_tracked.assert_not_called()

    def test_scope_guard_preserves_claimed_and_newer_acknowledged_state(self):
        job = self.make_job()
        self.add_receipt(job, "audiobook")
        scope = "https://orbit.example"
        self.db.set_acquisition_delivery_seen(self.reader.id, job["id"])
        self.db.claim_acquisition_scan(self.reader.id, job["id"], "7", scan_scope=scope)
        self.bo.get_scan_scope.return_value = "https://other-orbit.example"
        stale = self.db.get_acquisition_job(self.reader.id, job["id"])
        self.service._reconcile_audio_scan(self.reader.id, stale, self.clients, already_indexed=False)
        claimed = self.db.get_acquisition_job(self.reader.id, job["id"])
        self.assertEqual((claimed["scan_state"], claimed["scan_job_id"], claimed["scan_reason"]),
                         ("claimed", None, "scan_server_scope_changed"))

        self.assertTrue(self.db.update_acquisition_scan(
            self.reader.id, job["id"], "accepted", provider_job_id="scan-123",
        ))
        self.service._reconcile_audio_scan(self.reader.id, stale, self.clients, already_indexed=False)
        accepted = self.db.get_acquisition_job(self.reader.id, job["id"])
        self.assertEqual((accepted["scan_state"], accepted["scan_job_id"], accepted["scan_reason"]),
                         ("accepted", "scan-123", "scan_server_scope_changed"))
        self.bo.get_scan_history.assert_not_called()

        self.bo.get_scan_scope.return_value = scope
        self.bo.get_scan_history.return_value = ([{"id": "scan-123", "status": "completed"}], None)
        self.service._reconcile_audio_scan(self.reader.id, accepted, self.clients, already_indexed=False)
        self.assertEqual(self.db.get_acquisition_job(self.reader.id, job["id"])["scan_state"], "completed")
        self.bo.start_library_scan_tracked.assert_not_called()

    def test_old_running_scan_is_coalesced_and_completion_still_needs_catalog(self):
        job = self.make_job()
        self.candidates["audiobook"] = []
        self.add_receipt(job, "audiobook")
        self.db.set_user_credential(self.reader.id, "SHELFMARK_AUDIOBOOK_LIBRARY_ID", "7")
        self.bo.get_scan_history.return_value = (
            [{"id": 71, "status": "running", "startedAt": "2026-11-11T00:00:00Z"}], None,
        )
        self.refresh()
        first = self.db.get_acquisition_job(self.reader.id, job["id"])
        self.assertEqual((first["scan_state"], first["scan_job_id"]), ("coalesced", "71"))
        self.bo.start_library_scan_tracked.assert_not_called()
        self.bo.get_scan_history.return_value = (
            [{"id": 71, "status": "completed", "startedAt": "2026-11-11T00:00:00Z"}], None,
        )
        self.refresh()
        saved = self.db.get_acquisition_job(self.reader.id, job["id"])
        self.assertEqual(saved["scan_state"], "completed")
        self.assertIsNone(saved["linked_abs_id"])
        self.assertIsNone(saved["audio_source_id"])

    def test_failed_scan_keeps_reason_and_does_not_repeat_post(self):
        job = self.make_job()
        self.candidates["audiobook"] = []
        self.add_receipt(job, "audiobook")
        self.db.set_user_credential(self.reader.id, "SHELFMARK_AUDIOBOOK_LIBRARY_ID", "7")
        self.refresh()
        self.bo.get_scan_history.return_value = (
            [{"id": 123, "status": "failed", "errorMessage": "offline"}], None,
        )
        self.refresh()
        self.assertEqual(self.db.get_acquisition_job(self.reader.id, job["id"])["scan_state"], "failed")
        self.service = AcquisitionService(self.db, self.pairer)
        self.refresh()
        self.bo.start_library_scan_tracked.assert_called_once()

    def test_completed_scan_missing_book_allows_one_bounded_followup(self):
        from src.db.models import AcquisitionJob
        job = self.make_job()
        self.candidates["audiobook"] = []
        self.add_receipt(job, "audiobook")
        self.db.set_user_credential(self.reader.id, "SHELFMARK_AUDIOBOOK_LIBRARY_ID", "7")
        self.refresh()
        self.bo.get_scan_history.return_value = ([{"id": 123, "status": "completed"}], None)
        self.refresh()
        with self.db.get_session() as session:
            saved = session.query(AcquisitionJob).filter_by(id=job["id"]).one()
            saved.scan_completed_at = utcnow() - timedelta(minutes=6)
        self.bo.start_library_scan_tracked.return_value = {
            "state": "accepted", "job_id": "124", "reason": None,
        }
        self.refresh()
        saved = self.db.get_acquisition_job(self.reader.id, job["id"])
        self.assertEqual((saved["scan_state"], saved["scan_job_id"], saved["scan_attempts"]),
                         ("accepted", "124", 2))
        self.bo.get_scan_history.return_value = ([{"id": 124, "status": "completed"}], None)
        self.refresh()
        with self.db.get_session() as session:
            saved = session.query(AcquisitionJob).filter_by(id=job["id"]).one()
            saved.scan_completed_at = utcnow() - timedelta(minutes=6)
        self.refresh()
        self.assertEqual(self.db.get_acquisition_job(self.reader.id, job["id"])["scan_state"], "completed")
        self.assertIsNone(self.db.get_acquisition_job(self.reader.id, job["id"])["audio_source_id"])
        self.assertEqual(self.bo.start_library_scan_tracked.call_count, 2)

    def test_permission_refusal_and_deleted_destination_are_not_scanned(self):
        job = self.make_job()
        self.candidates["audiobook"] = []
        self.add_receipt(job, "audiobook")
        self.db.set_user_credential(self.reader.id, "SHELFMARK_AUDIOBOOK_LIBRARY_ID", "97")
        self.refresh()
        self.assertEqual(self.db.get_acquisition_job(self.reader.id, job["id"])["scan_reason"],
                         "scan_library_missing_or_inaccessible")
        self.bo.start_library_scan_tracked.assert_not_called()
        self.db.set_user_credential(self.reader.id, "SHELFMARK_AUDIOBOOK_LIBRARY_ID", "7")
        self.refresh()
        self.bo.start_library_scan_tracked.assert_called_once()

    def test_existing_conflicting_audio_pair_refuses_reassignment(self):
        job = self.make_job()
        self.db.save_book(Book(
            abs_id="aud-14", abs_title="Old Edition", status="active",
            sync_mode="audiobook", audio_source="ABS", audio_source_id="aud-14",
            ebook_source="BookOrbit", ebook_source_id="999",
            ebook_filename="Different.epub",
        ))
        self.db.link_user_book(self.reader.id, "aud-14")
        self.refresh()
        saved = self.db.get_acquisition_job(self.reader.id, job["id"])
        self.assertIsNone(saved["linked_abs_id"])
        self.assertEqual(saved["pairing_state"], "needs_review")
        self.assertEqual(self.pairer.calls, [])
        self.bo.add_book_id_to_shelf.assert_not_called()

    def test_completed_scan_reason_clears_when_file_is_later_indexed(self):
        job = self.make_job()
        self.candidates["audiobook"] = []
        self.add_receipt(job, "audiobook")
        self.db.set_user_credential(self.reader.id, "SHELFMARK_AUDIOBOOK_LIBRARY_ID", "7")
        self.refresh()
        self.bo.get_scan_history.return_value = ([{"id": 123, "status": "completed"}], None)
        self.refresh()
        self.assertEqual(
            self.db.get_acquisition_job(self.reader.id, job["id"])["scan_reason"],
            "scan_finished_catalog_not_yet_indexed",
        )
        self.candidates["audiobook"] = [audio()]
        self.refresh()
        job = self.db.get_acquisition_job(self.reader.id, job["id"])
        self.assertEqual(job["audio_library_state"], "indexed")
        self.assertEqual(job["scan_state"], "completed")
        self.assertEqual(job["scan_reason"], "audiobook_indexed")

    def test_scan_target_change_does_not_replace_outstanding_destination(self):
        job = self.make_job()
        self.candidates["audiobook"] = []
        self.add_receipt(job, "audiobook")
        self.db.set_user_credential(self.reader.id, "SHELFMARK_AUDIOBOOK_LIBRARY_ID", "7")
        self.refresh()
        self.db.set_user_credential(self.reader.id, "SHELFMARK_AUDIOBOOK_LIBRARY_ID", "99")
        self.refresh()
        saved = self.db.get_acquisition_job(self.reader.id, job["id"])
        self.assertEqual(saved["scan_library_id"], "7")
        self.bo.start_library_scan_tracked.assert_called_once()

    def test_malformed_ack_is_uncertain_and_not_blindly_retried(self):
        job = self.make_job()
        self.candidates["audiobook"] = []
        self.add_receipt(job, "audiobook")
        self.db.set_user_credential(self.reader.id, "SHELFMARK_AUDIOBOOK_LIBRARY_ID", "7")
        self.bo.start_library_scan_tracked.return_value = {
            "state": "uncertain", "job_id": None, "reason": "scan_job_id_missing",
        }
        self.refresh()
        self.service = AcquisitionService(self.db, self.pairer)
        self.refresh()
        self.assertEqual(self.db.get_acquisition_job(self.reader.id, job["id"])["scan_state"], "uncertain")
        self.bo.start_library_scan_tracked.assert_called_once()

    def test_permission_failure_never_posts(self):
        job = self.make_job()
        self.candidates["audiobook"] = []
        self.add_receipt(job, "audiobook")
        self.db.set_user_credential(self.reader.id, "SHELFMARK_AUDIOBOOK_LIBRARY_ID", "7")
        self.bo.get_scan_history.return_value = (None, "scan_forbidden")
        self.refresh()
        saved = self.db.get_acquisition_job(self.reader.id, job["id"])
        self.assertEqual(saved["scan_reason"], "scan_forbidden")
        self.bo.start_library_scan_tracked.assert_not_called()

    def test_409_is_not_assumed_to_be_a_scan(self):
        job = self.make_job()
        self.candidates["audiobook"] = []
        self.add_receipt(job, "audiobook")
        self.db.set_user_credential(self.reader.id, "SHELFMARK_AUDIOBOOK_LIBRARY_ID", "7")
        self.bo.start_library_scan_tracked.return_value = {
            "state": "conflict", "job_id": None, "reason": "library_operation_conflict",
        }
        self.refresh()
        self.assertEqual(self.db.get_acquisition_job(self.reader.id, job["id"])["scan_state"], "conflict")
        self.bo.start_library_scan_tracked.assert_called_once()


class TestPhaseDScanSerialization(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "claims.db")
        self.db = DatabaseService(self.path)
        self.addCleanup(lambda: self.db.db_manager.close())
        self.user = self.db.create_user("reader", "pw", role="user")
        self.jobs = [self.db.create_acquisition_job(
            self.user.id, f"Book {i}", ["audiobook"]) for i in range(2)]
        for job in self.jobs:
            self.db.set_acquisition_delivery_seen(self.user.id, job["id"])

    def test_concurrent_claims_share_one_destination_across_sqlite_connections(self):
        gate = threading.Barrier(2)
        results = []
        def claim(db, job):
            gate.wait(timeout=5)
            results.append(db.claim_acquisition_scan(self.user.id, job["id"], "7"))
        other = DatabaseService(self.path)
        self.addCleanup(lambda: other.db_manager.close())
        threads = [threading.Thread(target=claim, args=(db, job)) for db, job in zip((self.db, other), self.jobs)]
        for thread in threads: thread.start()
        for thread in threads: thread.join(timeout=10)
        self.assertEqual(len(results), 2)
        self.assertEqual(sorted(r["state"] for r in results), ["claimed", "waiting_scope"])
        reloaded = DatabaseService(self.path)
        self.addCleanup(lambda: reloaded.db_manager.close())
        self.assertEqual(
            sorted(reloaded.get_acquisition_job(self.user.id, job["id"])["scan_state"] for job in self.jobs),
            ["claimed", "waiting_scope"],
        )
        again = reloaded.claim_acquisition_scan(self.user.id, self.jobs[0]["id"], "7")
        self.assertEqual(again["state"], "already_claimed")
        self.assertEqual(again["scan_state"],
                         reloaded.get_acquisition_job(self.user.id, self.jobs[0]["id"])["scan_state"])

    def test_same_server_scope_coalesces_cross_reader_without_exposing_other_job(self):
        other = self.db.create_user("other-reader", "pw", role="user")
        other_job = self.db.create_acquisition_job(other.id, "Their book", ["audiobook"])
        self.db.set_acquisition_delivery_seen(other.id, other_job["id"])
        first = self.db.claim_acquisition_scan(
            self.user.id, self.jobs[0]["id"], "7", scan_scope="https://orbit.example",
        )
        second = self.db.claim_acquisition_scan(
            other.id, other_job["id"], "7", scan_scope="https://orbit.example",
        )
        self.assertEqual((first["state"], second["state"]), ("claimed", "waiting_scope"))
        self.assertEqual(self.db.get_acquisition_jobs(self.user.id)[0]["user_id"], self.user.id)
        self.assertEqual(self.db.get_acquisition_jobs(other.id)[0]["user_id"], other.id)
        self.db.update_acquisition_scan(
            self.user.id, self.jobs[0]["id"], "accepted", provider_job_id="shared-123",
        )
        follower = self.db.get_acquisition_job(other.id, other_job["id"])
        self.assertEqual((follower["scan_state"], follower["scan_job_id"]), ("coalesced", "shared-123"))

    def test_different_server_same_library_id_does_not_coalesce(self):
        other = self.db.create_user("different-server", "pw", role="user")
        other_job = self.db.create_acquisition_job(other.id, "Their book", ["audiobook"])
        self.db.set_acquisition_delivery_seen(other.id, other_job["id"])
        first = self.db.claim_acquisition_scan(
            self.user.id, self.jobs[0]["id"], "7", scan_scope="https://orbit-one.example",
        )
        second = self.db.claim_acquisition_scan(
            other.id, other_job["id"], "7", scan_scope="https://orbit-two.example",
        )
        self.assertEqual((first["state"], second["state"]), ("claimed", "claimed"))
        self.db.update_acquisition_scan(
            self.user.id, self.jobs[0]["id"], "accepted", provider_job_id="shared-123",
        )
        isolated = self.db.get_acquisition_job(other.id, other_job["id"])
        self.assertEqual((isolated["scan_state"], isolated["scan_job_id"]), ("claimed", None))

    def test_same_user_only_and_other_reader_cannot_edit_claim(self):
        job = self.jobs[0]
        other = self.db.create_user("other", "pw", role="user")
        self.assertEqual(self.db.claim_acquisition_scan(self.user.id, job["id"], "7")["state"], "claimed")
        self.assertFalse(self.db.update_acquisition_scan(other.id, job["id"], "accepted", provider_job_id="1"))
        self.assertEqual(self.db.get_acquisition_job(self.user.id, job["id"])["scan_state"], "claimed")
