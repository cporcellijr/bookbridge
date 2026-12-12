"""Reader-specific BookOrbit discovery scope, never a sync scope."""
import os
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from src.api.bookorbit_client import BookOrbitClient
from src.sync_clients.bookorbit_sync_client import BookOrbitSyncClient
from src.web.shelf_watch_service import bookorbit_queue_library_allowed
from test_bookorbit_reading_watch import _build_service, READING_WATCH_ON


def card(book_id, library_id=None, fmt="epub"):
    value = {"id": book_id, "title": "Crafts", "authors": ["Author"],
             "formats": [fmt], "readingProgress": 20,
             "files": [{"id": book_id * 10, "filename": f"book-{book_id}.{fmt}",
                        "format": fmt, "role": "primary"}]}
    if library_id is not None:
        value["libraryId"] = library_id
    return value


def response(payload):
    result = MagicMock(status_code=200)
    result.json.return_value = payload
    return result


class TestBookOrbitLibraryFilter(unittest.TestCase):
    def setUp(self):
        self.creds = {"BOOKORBIT_LIBRARY_ID": "1", "__allow_global_fallback__": False}
        self.client = BookOrbitClient(credentials=self.creds)

    def test_continue_reading_excluded_before_scan(self):
        service, _, db, mapper, suggestions = _build_service(suggestions_result=None)
        self.client.is_configured = MagicMock(return_value=True)
        self.client._make_request = MagicMock(return_value=response({"books": [card(9, 2)]}))
        self.client.get_book_detail = MagicMock(return_value=card(9, 2))
        with patch.dict(os.environ, READING_WATCH_ON):
            stats = service._process_reading_watch(active_client=self.client)
        self.assertEqual(stats["scanned"], 0)
        self.assertEqual(stats["ebook_only"], 0)
        suggestions._scan_single_ebook.assert_not_called()
        mapper.create_ebook_only_mapping.assert_not_called()
        self.client.get_book_detail.assert_not_called()

    def test_up_next_excluded(self):
        self.client._get_collection_id = MagicMock(return_value=4)
        self.client._make_request = MagicMock(return_value=response({"items": [card(9, 2), card(1, 1)]}))
        self.client.get_book_detail = MagicMock(side_effect=lambda bid: card(bid, 1 if bid == 1 else 2))
        self.assertEqual([b["id"] for b in self.client.list_books_on_shelf("Up Next")], [1])
        self.client.get_book_detail.assert_called_once_with(1)

    def test_search_ebooks_excludes_outside_and_unknown(self):
        self.client._search_raw = MagicMock(return_value=[card(1, 1), card(2, 2), card(3)])
        self.client.get_book_detail = MagicMock(side_effect=lambda bid: card(bid, 1 if bid == 1 else None))
        self.assertEqual([b["id"] for b in self.client.search_ebooks("Crafts")], [1])

    def test_audio_search_and_empty_candidate_pool_exclude_outside(self):
        cards = [card(1, 1, "m4b"), card(2, 2, "m4b"), card(3, None, "m4b")]
        self.client._search_raw = MagicMock(return_value=cards)
        self.client.get_audiobook_info = MagicMock(return_value={})
        self.client.get_book_detail = MagicMock(side_effect=lambda bid: cards[bid-1])
        self.client.get_all_books = MagicMock(return_value=[self.client._build_light_info(c) for c in cards])
        self.assertEqual([b["id"] for b in self.client.search_audiobooks("Crafts")], [1])
        self.client.get_book_detail.reset_mock()
        self.assertEqual([b["id"] for b in self.client.search_audiobooks("")], [1])
        self.client.get_book_detail.assert_not_called()

    def test_discover_ebook_pool_excluded(self):
        self.client.get_all_books = MagicMock(return_value=[self.client._build_light_info(c) for c in
                                                           [card(1, 1), card(2, 2), card(3)]])
        self.assertEqual([b["id"] for b in self.client.get_all_ebooks()], [1])

    def test_approval_refuses_moved_ebook_and_audio(self):
        clients = SimpleNamespace(bookorbit_client=self.client)
        self.client.get_book_detail = MagicMock(side_effect=lambda bid, **kwargs: card(int(bid), 2 if str(bid) == "9" else 1))
        item = {"ebook_source": "BookOrbit", "ebook_source_id": "9",
                "audio_source": "ABS", "audio_source_id": "a"}
        self.assertFalse(bookorbit_queue_library_allowed(item, clients))
        self.client.get_book_detail.assert_called_once_with("9", force=True, fresh_only=True)
        item.update(ebook_source_id="1", audio_source="BookOrbit", audio_provider_book_id="9")
        self.assertFalse(bookorbit_queue_library_allowed(item, clients))
        item["audio_provider_book_id"] = "1"
        self.assertTrue(bookorbit_queue_library_allowed(item, clients))

    def test_blank_multiple_malformed_and_reader_setting(self):
        cards = [card(1, 1, "m4b"), card(2, 2, "m4b"), card(3, 3, "m4b")]
        self.client.get_all_books = MagicMock(return_value=[self.client._build_light_info(c) for c in cards])
        with patch.dict(os.environ, {"BOOKORBIT_LIBRARY_ID": "3"}):
            self.creds["BOOKORBIT_LIBRARY_ID"] = " 01, 2 , ,0,-1,bad"
            with self.assertLogs("src.api.bookorbit_client", "DEBUG") as logs:
                self.assertEqual([b["id"] for b in self.client.search_audiobooks("")], [1, 2])
            self.assertEqual(sum("invalid discovery library IDs" in line for line in logs.output), 1)
            self.creds["BOOKORBIT_LIBRARY_ID"] = ""
            self.assertEqual([b["id"] for b in self.client.search_audiobooks("")], [1, 2, 3])
            del self.creds["BOOKORBIT_LIBRARY_ID"]
            self.assertEqual([b["id"] for b in self.client.search_audiobooks("")], [1, 2, 3])

    def test_existing_excluded_mapping_still_reads_progress(self):
        detail = card(9, 2)
        self.client.get_book_by_id = MagicMock(return_value=self.client._build_light_info(detail))
        self.client._make_request = MagicMock(side_effect=lambda method, url: response(
            [{"fileId": 90, "percentage": 40, "cfi": "cfi"}] if url.endswith("/progress") else detail))
        book = SimpleNamespace(ebook_source="BookOrbit", ebook_source_id="9",
                               original_ebook_filename=None, ebook_filename="book-9.epub",
                               ebook_source_file_id=90)
        state = BookOrbitSyncClient(self.client, None).get_service_state(book, None)
        self.assertIsNotNone(state)
        self.assertEqual(state.current["pct"], 0.4)

    def test_unknown_library_logged_once(self):
        self.client.get_all_books = MagicMock(return_value=[self.client._build_light_info(card(9, fmt="m4b"))])
        with self.assertLogs("src.api.bookorbit_client", "DEBUG") as logs:
            self.assertEqual(self.client.search_audiobooks(""), [])
            self.assertEqual(self.client.search_audiobooks(""), [])
        self.assertEqual(sum("unknown library ID" in line for line in logs.output), 1)


class TestLibraryFilterCorrections(unittest.TestCase):
    def setUp(self):
        self.creds = {"BOOKORBIT_LIBRARY_ID": "3", "__allow_global_fallback__": False,
                      "BOOKORBIT_USER": "issue-664-tests"}
        self.client = BookOrbitClient(credentials=self.creds)

    def test_all_invalid_setting_fails_closed_and_warns_once(self):
        self.creds["BOOKORBIT_LIBRARY_ID"] = "Crafts ; Books"
        self.client.get_all_books = MagicMock(return_value=[
            self.client._build_light_info(card(1, 3, "m4b"))])
        with self.assertLogs("src.api.bookorbit_client", level="WARNING") as logs:
            self.assertEqual(self.client.search_audiobooks(""), [])
            self.assertEqual(self.client.search_audiobooks(""), [])
        self.assertEqual(sum("no valid IDs" in message for message in logs.output), 1)

    def test_invalid_filter_still_lets_a_request_destination_library_through(self):
        self.creds["BOOKORBIT_LIBRARY_ID"] = "not ; valid"
        self.creds["BOOKORBIT_REQUEST_LIBRARY_EBOOK"] = "7"
        self.client.get_book_detail = MagicMock(side_effect=lambda bid, **kw: card(int(bid), 7 if str(bid) == "9" else 2))
        self.assertEqual(self.client.discovery_book_library_status("9"), "allowed")
        self.assertEqual(self.client.discovery_book_library_status("10"), "outside")

    def test_invalid_filter_without_destinations_excludes_everything(self):
        self.creds["BOOKORBIT_LIBRARY_ID"] = "not ; valid"
        self.client.get_book_detail = MagicMock(side_effect=lambda bid, **kw: card(int(bid), 7))
        self.assertEqual(self.client.discovery_book_library_status("9"), "outside")

    def test_fuzzy_catalog_pool_respects_filter(self):
        self.client._search_raw = MagicMock(return_value=[])
        self.client.get_all_books = MagicMock(return_value=[
            self.client._build_light_info(card(1, 3)),
            self.client._build_light_info(card(2, 2))])
        self.client._enrich_ebook = MagicMock(
            side_effect=lambda bid, light: {"id": bid, **light})
        self.assertEqual([book["id"] for book in self.client._with_catalog_hits(
            [], "Crafts", "ebook", 20, {"3"})], [1])
        self.assertEqual([book["id"] for book in self.client.search_ebooks("Crafts", fuzzy=True)], [1])

    def test_request_audiobook_library_seven_arrives_with_filter_three(self):
        from src.services.acquisition_service import AcquisitionService
        self.creds["BOOKORBIT_REQUEST_LIBRARY_AUDIOBOOK"] = "7"
        audio = card(9, 7, "m4b")
        audio["title"], audio["authors"] = "Title", ["Author"]
        self.client._search_raw = MagicMock(return_value=[audio])
        self.client.get_audiobook_info = MagicMock(return_value={"tracks": []})
        self.client.get_book_detail = MagicMock(return_value=audio)
        self.assertEqual(self.client.search_audiobooks("Title"), [])
        service = AcquisitionService(MagicMock(), MagicMock())
        arrival, how, _hits = service._resolve_arrival(
            self.client, {"title": "Title", "authors": "Author",
                          "media_kind": "audiobook"}, {})
        self.assertEqual(arrival["id"], "9")
        self.assertIn("exact title and author", how)
        self.assertEqual(self.client.discovery_book_library_status("9"), "allowed")
        self.assertEqual(self.client.discovery_library_ids(), {"3"})

    def test_acquisition_catalog_search_ignores_filter_for_both_media(self):
        from src.services.acquisition_library_catalog import search_reader_library
        self.client.is_configured = MagicMock(return_value=True)
        audio = card(9, 7, "m4b")
        audio["title"], audio["authors"] = "Title", ["Author"]
        ebook = card(10, 7)
        ebook["title"], ebook["authors"] = "Title", ["Author"]
        self.client._search_raw = MagicMock(return_value=[audio, ebook])
        self.client.get_audiobook_info = MagicMock(return_value={"tracks": []})
        self.client.get_book_detail = MagicMock(side_effect=lambda bid, **kw: audio if str(bid) == "9" else ebook)
        clients = SimpleNamespace(bookorbit_client=self.client)
        for kind, expected in (("audiobook", "9"), ("ebook", "10")):
            with self.subTest(kind=kind):
                hits, errors = search_reader_library(clients, kind, "Title")
                self.assertIn(expected, [hit["source_id"] for hit in hits])
                self.assertNotIn("BookOrbit", errors)

    def test_acquisition_adopted_ebook_uses_unfiltered_catalog(self):
        from src.services.acquisition_service import AcquisitionService
        ebook = card(10, 7)
        ebook.update(title="Title", authors=["Author"], seriesName="Series", seriesIndex=1)
        self.client.get_all_books = MagicMock(return_value=[self.client._build_light_info(ebook)])
        self.client.get_book_detail = MagicMock(return_value=ebook)
        db = MagicMock()
        db.get_book_by_ebook_source.return_value = None
        service = AcquisitionService(db, MagicMock())
        found, error = service._unique_ebook(
            {"title": "Title", "authors": "Author", "series_name": "Series", "series_index": 1},
            self.client)
        self.assertEqual(error, "")
        self.assertEqual(found["id"], "10")

    def test_listening_watch_skips_excluded_audio_and_edition_ebook(self):
        from src.services.shelf_watch_service import ShelfWatchService
        audio = card(9, 2, "m4b")
        audio["editionEbookIds"] = [10]
        ebook = card(10, 3)
        self.client.is_configured = MagicMock(return_value=True)
        self.client.list_continue_listening_books = MagicMock(return_value=[audio])
        self.client._enrich_ebook = MagicMock(return_value={
            "id": "10", "fileName": "ebook.epub", "title": "Title"})
        self.client.get_book_detail = MagicMock(side_effect=lambda bid, **kw: ebook if str(bid) == "10" else audio)
        mapper = MagicMock()
        watch = ShelfWatchService(
            booklore_client=self.client, database_service=MagicMock(),
            book_mapping_service=mapper, suggestions_service_factory=MagicMock(),
            source_name="BookOrbit", env_prefix="BOOKORBIT")
        watch._audio_mapped_for_reader = MagicMock(return_value=False)
        watch._is_already_mapped = MagicMock(return_value=False)
        watch._create_audio_mapping_and_move = MagicMock()
        with patch.dict(os.environ, READING_WATCH_ON):
            self.assertEqual(watch._process_listening_watch(), 0)
            self.client.list_continue_listening_books.return_value = [
                {**audio, "libraryId": 3}]
            # The audio is now in scope but its ebook edition is not.
            self.client.get_book_detail.side_effect = lambda bid, **kw: card(
                int(bid), 2 if str(bid) == "10" else 3)
            self.assertEqual(watch._process_listening_watch(), 0)
        mapper.create_audio_mapping_from_match.assert_not_called()
        watch._create_audio_mapping_and_move.assert_not_called()


class TestQueuedLibraryVerification(unittest.TestCase):
    def setUp(self):
        import logging
        from threading import RLock

        self.book = BookOrbitClient(credentials={
            "BOOKORBIT_LIBRARY_ID": "3", "__allow_global_fallback__": False})
        self.book.get_book_detail = MagicMock(return_value=card(9, 2))
        self.web = MagicMock()
        self.web.logger = logging.getLogger("test.bookorbit.library.queue")
        self.web.MATCH_QUEUE_LOCK = RLock()
        self.web._read_match_queue_unlocked.return_value = []
        self.web._write_match_queue_unlocked.return_value = True
        self.web.uc.return_value = SimpleNamespace(bookorbit_client=self.book)
        self.item = {"bridge_key": "ebook:book-9.epub", "abs_id": "ebook:book-9.epub",
                     "ebook_source": "BookOrbit", "ebook_source_id": "9",
                     "ebook_filename": "book-9.epub", "audio_source": None,
                     "audio_only": False, "user_id": 42}

    def _run(self, name, item=None):
        from src.web import match_queue_processor as processor
        with patch.object(processor, "_web_server", return_value=self.web):
            getattr(processor, name)([item or self.item])

    def test_batch_gate_prevents_outside_ebook_mapping(self):
        self._run("_process_batch_queue")
        self.web._create_ebook_only_mapping_from_queue_item.assert_not_called()

    def test_forge_match_gate_prevents_outside_ebook_mapping(self):
        self._run("_process_forge_match_queue")
        self.web._create_ebook_only_mapping_from_queue_item.assert_not_called()

    def test_forge_only_gate_prevents_outside_audio_mapping(self):
        self._run("_process_forge_only_queue", {**self.item, "audio_only": True})
        self.web._create_audio_only_mapping_from_queue_item.assert_not_called()

    def test_batch_none_and_timeout_preserve_unchanged_queue_item(self):
        for reply in (None, TimeoutError("BookOrbit not responding")):
            with self.subTest(reply=type(reply).__name__):
                self.web._write_match_queue_unlocked.reset_mock()
                self.book.get_book_detail.side_effect = (reply if isinstance(reply, Exception) else None)
                self.book.get_book_detail.return_value = reply if not isinstance(reply, Exception) else None
                self._run("_process_batch_queue")
                self.web._write_match_queue_unlocked.assert_called_once_with([self.item])
                self.web._create_ebook_only_mapping_from_queue_item.assert_not_called()

    def test_batch_confirmed_outside_is_dropped_without_retry(self):
        self._run("_process_batch_queue")
        self.web._write_match_queue_unlocked.assert_not_called()
        self.web._create_ebook_only_mapping_from_queue_item.assert_not_called()

    def _watch(self):
        from src.web import match_queue_processor as processor
        from src.web import shelf_watch_service
        from src.web import match_queue_store
        watch_item = {**self.item,
                      "bridge_key": "bookorbit:9", "audio_source": "BookOrbit",
                      "audio_source_id": "9", "audio_provider_book_id": "9",
                      "watch_review_source_id": "watch:bookorbit:9", "watch_review_id": 11}
        db = self.web.database_service
        db._resolve_uid.return_value = 42
        db.get_watch_suggestion.return_value = SimpleNamespace(
            id=11, status="pending", action_source_id="watch:bookorbit:9")
        with patch.object(processor, "_web_server", return_value=self.web), \
             patch.object(match_queue_store, "_match_queue_scope", return_value=(42, False)), \
             patch.object(match_queue_store, "_match_queue_item_visible", return_value=True), \
             patch.object(shelf_watch_service, "watch_queue_ebook", return_value=object()):
            processor._process_watch_queue_item(watch_item, "match")
        return watch_item

    def test_watch_unavailable_requeues_unchanged_and_logs_distinct_warning(self):
        self.book.get_book_detail.return_value = None
        with self.assertLogs("test.bookorbit.library.queue", level="WARNING") as logs:
            item = self._watch()
        self.web._write_match_queue_unlocked.assert_called_once_with([item])
        self.assertTrue(any("retained for retry" in text for text in logs.output))
        self.assertFalse(any("outside BookOrbit discovery libraries" in text for text in logs.output))

    def test_watch_confirmed_outside_drops_with_existing_warning(self):
        with self.assertLogs("test.bookorbit.library.queue", level="WARNING") as logs:
            self._watch()
        self.web._write_match_queue_unlocked.assert_not_called()
        self.assertTrue(any("Watch queue rejected book outside BookOrbit discovery libraries" in text
                            for text in logs.output))
