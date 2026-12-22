"""Suggestions Search tab: regular-user access, search API, legacy redirects, credential scoping."""

import os
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from tests.test_webserver import MockContainer
from src.db.database_service import DatabaseService

_TEMPLATES = str(Path(__file__).parent.parent / "templates")
_RAW_COVER = "http://abs.internal:13378/api/items/x/cover?token=SECRET"


class SearchTabBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        os.environ['DATA_DIR'] = self.tmp
        os.environ['BOOKS_DIR'] = self.tmp
        self._orig_template_dir = os.environ.get('TEMPLATE_DIR')
        os.environ['TEMPLATE_DIR'] = _TEMPLATES
        self.svc = DatabaseService(os.path.join(self.tmp, "st.db"))
        self.admin = self.svc.create_user("admin", "secret", role="admin")
        self.reg = self.svc.create_user("reg", "pw", role="user")
        self.mock_container = MockContainer()
        self.mock_container.mock_database_service = self.svc
        self.mock_container.data_dir = lambda: Path(self.tmp)
        self.mock_container.books_dir = lambda: Path(self.tmp)
        self.mock_container.epub_cache_dir = lambda: Path(self.tmp)

        import src.db.migration_utils
        self._orig_init = src.db.migration_utils.initialize_database
        src.db.migration_utils.initialize_database = lambda data_dir: self.svc

        import src.web_server as web
        self.web = web
        self._orig_container = web.container
        self.app, _ = web.create_app(test_container=self.mock_container)
        self.app.config['TESTING'] = True
        self.app.config['LOGIN_DISABLED'] = False
        self.client = self.app.test_client()

    def tearDown(self):
        import src.db.migration_utils
        src.db.migration_utils.initialize_database = self._orig_init
        self.web.container = self._orig_container
        if self._orig_template_dir is None:
            os.environ.pop('TEMPLATE_DIR', None)
        else:
            os.environ['TEMPLATE_DIR'] = self._orig_template_dir
        shutil.rmtree(self.tmp, ignore_errors=True)

    def login(self, user="reg", pw="pw"):
        self.client.post('/login', data={'username': user, 'password': pw})

    def clients(self, st_configured=False, st_results=None):
        st = SimpleNamespace(
            is_configured=lambda: st_configured,
            search_books=MagicMock(return_value=st_results if st_results is not None else []),
        )
        from src.api.bookorbit_client import BookOrbitClient
        return SimpleNamespace(storyteller_client=st, bookorbit_client=BookOrbitClient(
            credentials={"BOOKORBIT_LIBRARY_ID": "", "__allow_global_fallback__": False}))


class TestSearchTabAccess(SearchTabBase):
    def _page_context(self):
        with patch("src.web_server.render_template", side_effect=lambda _n, **kw: "ok") as render, \
                patch("src.web_server.uc", return_value=self.clients()):
            resp = self.client.get('/suggestions')
        self.assertEqual(resp.status_code, 200)
        return render.call_args.kwargs

    def test_regular_user_gets_all_tabs(self):
        self.login()
        ctx = self._page_context()
        self.assertEqual(ctx['available_tabs'], ['pairs', 'ebook_only', 'search'])
        self.assertIs(ctx['is_admin'], False)

    def test_admin_gets_all_tabs(self):
        self.login("admin", "secret")
        ctx = self._page_context()
        self.assertEqual(ctx['available_tabs'], ['pairs', 'ebook_only', 'search'])
        self.assertIs(ctx['is_admin'], True)

    def test_regular_user_can_post_scan_actions(self):
        self.login()
        with patch("src.web_server._start_suggestions_scan_job", return_value="job") as scan, \
                patch("src.web_server.uc", return_value=self.clients()):
            for action in ('scan', 'scan_full'):
                resp = self.client.post('/suggestions', data={'action': action})
                self.assertEqual(resp.status_code, 302, action)
        self.assertEqual(scan.call_count, 2)

    def test_regular_user_queue_flow_is_user_scoped(self):
        self.login()
        form = {
            'action': 'add_to_queue', 'audiobook_id': 'abs-1', 'audio_source': 'ABS',
            'audio_title': 'T', 'audio_duration': '10', 'ebook_filename': 'b.epub', 'ebook_source': 'BookOrbit', 'ebook_source_id': '9',
        }
        with patch("src.web_server.uc", return_value=self.clients()), \
                patch("src.web_server._spawn_user_background") as spawn:
            self.client.post('/suggestions', data=form)
            with self.web.MATCH_QUEUE_LOCK:
                raw = self.web._read_match_queue_unlocked()
            self.assertEqual([item['user_id'] for item in raw], [self.reg.id])
            resp = self.client.post('/suggestions', data={'action': 'process_queue'})
        self.assertEqual(resp.status_code, 302)
        spawn.assert_called_once()
        self.assertEqual(len(spawn.call_args.args[1]), 1)

    def test_forge_only_queue_spawns_forge_only_processor(self):
        self.login()
        with patch("src.web_server.uc", return_value=self.clients(st_configured=True)), \
                patch("src.web_server._spawn_user_background") as spawn:
            resp = self.client.post(
                '/suggestions', data={'action': 'forge_only_queue', 'forge_stage_mode': 'whisper'})
        self.assertEqual(resp.status_code, 302)
        self.assertIs(spawn.call_args.args[0], self.web._process_forge_only_queue)
        self.assertEqual(spawn.call_args.args[2], 'whisper')
        self.assertEqual(spawn.call_args.kwargs['label'], 'add-book-forge-only')

    def test_forge_only_queue_requires_storyteller(self):
        self.login()
        with patch("src.web_server.uc", return_value=self.clients(st_configured=False)), \
                patch("src.web_server._spawn_user_background") as spawn:
            resp = self.client.post('/suggestions', data={'action': 'forge_only_queue'})
        self.assertEqual(resp.status_code, 302)
        spawn.assert_not_called()


class TestSearchApi(SearchTabBase):
    def _audio(self):
        from src.services.audio_source_adapters import AudioResult
        return AudioResult(
            source="ABS", source_id="a1", title="Title", subtitle="Sub", authors="Auth",
            cover_url=_RAW_COVER, duration=12.5, series_name="Saga", series_sequence=1.5,
        )

    def _ebook(self):
        return self.web.EbookResult(
            "b.epub", title="B", authors="Auth", source="CWA", source_id=7,
            path=Path("/x/b.epub"),
        )

    def test_requires_a_query(self):
        self.login()
        resp = self.client.get('/api/suggestions/search')
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.get_json(), {"error": "query_required"})

    def test_serializes_results_for_regular_user(self):
        self.login()
        with patch("src.web_server.uc", return_value=self.clients(
                st_configured=True,
                st_results=[{"uuid": "u1", "title": "S", "authors": ["Z"], "has_transcript": True}])), \
                patch("src.web_server._search_audiobooks_with_fallback", return_value=[self._audio()]), \
                patch("src.web_server._search_ebooks_with_fallback", return_value=[self._ebook()]):
            resp = self.client.get('/api/suggestions/search?q=Title')
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(set(data), {
            "query", "mode", "audiobooks", "ebooks", "storyteller",
            "storyteller_enabled", "storyteller_failed"})
        self.assertEqual((data["query"], data["mode"]), ("title", "search"))
        ab = data["audiobooks"][0]
        self.assertEqual(ab["provider_book_id"], "a1")
        self.assertEqual(ab["duration"], 12.5)
        self.assertEqual((ab["series_name"], ab["series_index"]), ("Saga", 1.5))
        self.assertNotIn("SECRET", resp.get_data(as_text=True))
        self.assertTrue(ab["cover_url"].startswith("/"))
        eb = data["ebooks"][0]
        self.assertEqual((eb["source_id"], eb["path"]), ("7", str(Path("/x/b.epub"))))
        self.assertEqual(data["storyteller"], [{
            "uuid": "u1", "title": "S", "subtitle": "", "authors": ["Z"], "has_transcript": True}])
        self.assertTrue(data["storyteller_enabled"])
        self.assertFalse(data["storyteller_failed"])

    def test_storyteller_failure_is_flagged(self):
        self.login()
        clients = self.clients(st_configured=True)
        clients.storyteller_client.search_books.return_value = None
        with patch("src.web_server.uc", return_value=clients), \
                patch("src.web_server._search_audiobooks_with_fallback", return_value=[]), \
                patch("src.web_server._search_ebooks_with_fallback", return_value=[]):
            data = self.client.get('/api/suggestions/search?q=x').get_json()
        self.assertTrue(data["storyteller_failed"])
        self.assertEqual(data["storyteller"], [])

    def test_ebook_key_hand_off_is_open_to_regular_users(self):
        self.login()
        with patch("src.web_server.uc", return_value=self.clients()), \
                patch("src.web_server._load_persisted_suggestions_cache", return_value={}):
            resp = self.client.get('/api/suggestions/search?ebook_key=k&generation=g')
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(resp.get_json(), {"error": "stale_generation"})

    def test_unknown_ebook_key_is_stale_generation_for_admin(self):
        self.login("admin", "secret")
        with patch("src.web_server.uc", return_value=self.clients()), \
                patch("src.web_server._load_persisted_suggestions_cache", return_value={}):
            resp = self.client.get('/api/suggestions/search?ebook_key=k&generation=g')
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(resp.get_json(), {"error": "stale_generation"})

    def test_review_mode_also_searches_storyteller(self):
        self.login("admin", "secret")
        clients = self.clients(st_configured=True)
        with patch("src.web_server.uc", return_value=clients), \
                patch("src.web_server._watch_suggestion_review",
                      return_value=([self._audio()], [self._ebook()], "little eyes")):
            data = self.client.get('/api/suggestions/search?review=k').get_json()
        self.assertEqual(data["mode"], "review")
        self.assertEqual(data["query"], "little eyes")
        clients.storyteller_client.search_books.assert_called_once_with("little eyes")

    def _esoterica_watch(self, origin="shelf_watch", owner=None, file_id=26801, source="BookOrbit"):
        from src.db.models import PendingSuggestion
        # IDs for the two unrelated titles and file IDs are synthetic fixture values.
        rows = [(5387, "Esoterica", 89.0), (5388, "Esoterica", 89.0),
                (5389, "Esoterica", 89.0), (5391, "Esoterica", 89.0),
                (6001, "Fertile Valley 1", 61.1), (6002, "Coven King 1", 60.4)]
        matches = [
            {"bridge_key": f"bookorbit:{bid}", "audio_source": "BookOrbit",
             "audio_source_id": str(bid), "audio_provider_book_id": str(bid),
             "audio_provider_file_id": str(bid * 10), "audio_title": title,
             "audio_author": "Virgil Knightley", "audio_duration": 3600,
             "audio_language": "eng", "score": score}
            for bid, title, score in rows
        ]
        meta = {"source_name": source, "grimmory_id": "2680",
                "grimmory_title": "Esoterica 1", "grimmory_filename": "Esoterica 1.epub"}
        if file_id is not None:
            meta["ebook_file_id"] = file_id
        self.svc.save_pending_suggestion(PendingSuggestion(
            source_id="bookorbit:5387", title="Esoterica", origin=origin,
            matches_json=json.dumps(matches), origin_metadata_json=json.dumps(meta),
        ), user_id=owner or self.reg.id)
        clients = self.clients()
        clients.bookorbit_client = MagicMock()
        clients.bookorbit_client.get_book_detail.return_value = {
            "id": 2680, "title": "Esoterica 1", "authors": ["Virgil Knightley"],
            "seriesName": "Esoterica Chronicles", "seriesIndex": 1,
            "files": [{"id": 26801, "filename": "Esoterica 1.epub", "role": "primary"},
                      {"id": 26802, "filename": "Another edition.epub"}],
        }
        def detail(book_id, **kwargs):
            if str(book_id) == "2680":
                return clients.bookorbit_client.get_book_detail.return_value
            part = {"5387": 1, "5388": 2, "5391": 3, "5389": 4}.get(str(book_id))
            if part:
                return {"id": int(book_id), "subtitle": f"Part {part}: subtitle",
                        "seriesName": "Esoterica Chronicles", "seriesIndex": part, "language": "eng"}
            return {"id": int(book_id)}
        clients.bookorbit_client.get_book_detail.side_effect = detail
        clients.bookorbit_client._shelf_key.side_effect = lambda name: name.casefold()
        clients.bookorbit_client.add_book_id_to_shelf.return_value = True
        clients.bookorbit_client.remove_book_id_from_shelf.return_value = True
        return clients

    def test_watch_review_returns_all_six_saved_esoterica_candidates(self):
        self.login()
        for origin in ("shelf_watch", "reading_watch"):
            with self.subTest(origin=origin):
                clients = self._esoterica_watch(origin)
                with patch("src.web_server.uc", return_value=clients),                         patch("src.web_server._search_audiobooks_with_fallback") as audio_search,                         patch("src.web_server._search_ebooks_with_fallback", return_value=[
                            self.web.EbookResult("Esoterica 1.epub", source="BookOrbit", source_id="2680")
                        ]) as ebook_search:
                    response = self.client.get("/api/suggestions/search?q=Esoterica&review=bookorbit:5387")
                self.assertEqual(response.status_code, 200)
                body = response.get_json()
                self.assertEqual(body["mode"], "review")
                self.assertEqual(body["review_source_id"], "bookorbit:5387")
                self.assertEqual([a["provider_book_id"] for a in body["audiobooks"]],
                                 ["5387", "5388", "5389", "5391", "6001", "6002"])
                self.assertEqual([a["score"] for a in body["audiobooks"]],
                                 [89.0, 89.0, 89.0, 89.0, 61.1, 60.4])
                self.assertEqual([a["provider_file_id"] for a in body["audiobooks"]],
                                 ["53870", "53880", "53890", "53910", "60010", "60020"])
                self.assertEqual(len(body["ebooks"]), 1)
                self.assertEqual((body["ebooks"][0]["source_id"], body["ebooks"][0]["source_file_id"]),
                                 ("2680", 26801))
                clients.bookorbit_client.get_book_detail.assert_any_call("2680", force=True, fresh_only=True)
                self.assertEqual([a["subtitle"] for a in body["audiobooks"][:4]],
                                 [f"Part {n}: subtitle" for n in (1, 2, 4, 3)])
                self.assertEqual([a["series_label"] for a in body["audiobooks"][:4]],
                                 [f"Esoterica Chronicles #{n}" for n in (1, 2, 4, 3)])
                self.assertEqual([a["series_index"] for a in body["audiobooks"][:4]], [1, 2, 4, 3])
                self.assertEqual(body["ebooks"][0]["series_name"], "Esoterica Chronicles")
                self.assertEqual(body["ebooks"][0]["series_index"], 1)
                self.assertEqual([m.get("audio_subtitle") for m in self.svc.get_watch_suggestion(
                    "watch:bookorbit:2680", user_id=self.reg.id).matches[:4]], [None] * 4)
                audio_search.assert_not_called()
                ebook_search.assert_not_called()

    def test_watch_review_unavailable_ebook_does_not_search(self):
        self.login()
        clients = self._esoterica_watch(file_id=99999)
        with patch("src.web_server.uc", return_value=clients),                 patch("src.web_server._search_audiobooks_with_fallback") as audio_search,                 patch("src.web_server._search_ebooks_with_fallback") as ebook_search:
            response = self.client.get("/api/suggestions/search?q=Esoterica&review=bookorbit:5387")
            self.assertEqual(response.status_code, 410)
            self.assertEqual(response.get_json(), {"error": "watch_ebook_unavailable"})
            clients.bookorbit_client.get_book_detail.return_value = None
            self._esoterica_watch(file_id=None)
            response = self.client.get("/api/suggestions/search?q=Esoterica&review=bookorbit:5387")
            self.assertEqual(response.status_code, 410)
            audio_search.assert_not_called()
            ebook_search.assert_not_called()

    def test_watch_review_dismissed_or_missing_cannot_fall_back(self):
        self.login()
        clients = self._esoterica_watch()
        self.svc.set_watch_suggestion_status("watch:bookorbit:2680", "dismissed", user_id=self.reg.id)
        with patch("src.web_server.uc", return_value=clients),                 patch("src.web_server._search_audiobooks_with_fallback") as audio_search,                 patch("src.web_server._search_ebooks_with_fallback") as ebook_search:
            for key in ("bookorbit:5387", "missing"):
                response = self.client.get(f"/api/suggestions/search?q=Esoterica&review={key}")
                self.assertEqual(response.status_code, 404)
                self.assertEqual(response.get_json(), {"error": "watch_review_unavailable"})
            clients.bookorbit_client.get_book_detail.assert_not_called()
            audio_search.assert_not_called()
            ebook_search.assert_not_called()

    def _watch_form(self, **overrides):
        return dict({"action": "add_to_queue", "watch_review_source_id": "bookorbit:5387",
                     "audio_source": "BookOrbit", "audio_source_id": "5387",
                     "audio_title": "Esoterica", "audio_duration": "3600",
                     "audio_provider_file_id": "53870",
                     "ebook_source": "BookOrbit", "ebook_source_id": "2680",
                     "ebook_filename": "Esoterica 1.epub", "ebook_source_file_id": "26801"},
                    **overrides)

    def test_watch_and_discover_refuse_saved_book_outside_library(self):
        from src.api.bookorbit_client import BookOrbitClient

        self.login()
        clients = self._esoterica_watch()
        provider = BookOrbitClient(credentials={"BOOKORBIT_LIBRARY_ID": "1", "__allow_global_fallback__": False})
        provider.get_book_detail = MagicMock(side_effect=lambda bid, **kw:
                                             {"id": int(bid), "libraryId": 2})
        clients.bookorbit_client.discovery_book_allowed = provider.discovery_book_allowed
        with patch("src.web_server.uc", return_value=clients), patch("src.web_server.DATA_DIR", Path(self.tmp)):
            for review in ("bookorbit:5387", ""):
                result = self.client.post("/suggestions", data=self._watch_form(watch_review_source_id=review),
                                          headers={"X-Requested-With": "XMLHttpRequest"})
                self.assertEqual(result.status_code, 409)
                self.assertEqual(result.get_json()["error"], "bookorbit_library_excluded")
                self.assertIn("outside your library filter", result.get_json()["message"])
                self.assertEqual(self.web._read_match_queue_unlocked(), [])
        self.assertEqual(self.svc.get_watch_suggestion("watch:bookorbit:2680", user_id=self.reg.id).status, "pending")

    def test_in_filter_book_is_accepted_through_real_approval_check(self):
        from src.api.bookorbit_client import BookOrbitClient

        self.login()
        provider = BookOrbitClient(credentials={
            "BOOKORBIT_LIBRARY_ID": "3", "__allow_global_fallback__": False})
        provider.get_book_detail = MagicMock(return_value={"id": 2680, "libraryId": 3})
        clients = self.clients()
        clients.bookorbit_client = provider
        with patch("src.web_server.uc", return_value=clients),              patch("src.web_server.DATA_DIR", Path(self.tmp)):
            response = self.client.post("/suggestions", data={
                "action": "add_to_queue", "audio_source": "ABS",
                "audio_source_id": "abs-1", "audio_title": "An Audiobook",
                "audio_duration": "3600",
                "ebook_source": "BookOrbit", "ebook_source_id": "2680",
                "ebook_filename": "book.epub",
            })
            self.assertEqual(response.status_code, 302)
            queued, = self.web._read_match_queue_unlocked()
            self.assertEqual(queued["ebook_source_id"], "2680")
        provider.get_book_detail.assert_called_once_with("2680", force=True, fresh_only=True)

    def test_queued_watch_revalidates_library_before_mapping(self):
        self.login()
        clients = self._esoterica_watch()
        with patch("src.web_server.uc", return_value=clients), patch("src.web_server.DATA_DIR", Path(self.tmp)):
            self.assertEqual(self.client.post("/suggestions", data=self._watch_form()).status_code, 302)
            item, = self.web._read_match_queue_unlocked()
        clients.bookorbit_client.discovery_book_allowed.return_value = False
        with self.app.test_request_context(), patch.object(self.web, "uc", return_value=clients),                 patch.object(self.web, "get_current_user_id", return_value=self.reg.id),                 patch.object(self.web, "_create_or_update_library_audio_mapping") as mapper:
            self.web._process_batch_queue([item])
            mapper.assert_not_called()
        self.assertEqual(self.svc.get_watch_suggestion("watch:bookorbit:2680", user_id=self.reg.id).status, "pending")

    def test_watch_review_queue_allows_saved_alternative_only(self):
        self.login()
        clients = self._esoterica_watch()
        # A single primary normally loses its explicit pin in ordinary Discover.
        clients.bookorbit_client.get_book_detail.return_value["files"].pop()
        with patch("src.web_server.uc", return_value=clients), patch("src.web_server.DATA_DIR", Path(self.tmp)):
            for overrides in (
                {"audio_source_id": "99999", "audio_provider_file_id": "999990"},
                {"audio_provider_file_id": "53880"},
                {"audio_provider_book_id": "99999"},
                {"ebook_source": "Booklore"},
                {"ebook_source": "Local File"},
                {"ebook_source_id": "99999"},
                {"ebook_filename": "Another edition.epub"},
                {"ebook_source_file_id": "26802"},
                {"audio_source": "ABS", "audio_source_id": "bookorbit:5387",
                 "audio_provider_book_id": "5387"},
            ):
                response = self.client.post("/suggestions", data=self._watch_form(**overrides))
                self.assertEqual(response.status_code, 409)
                self.assertEqual(self.web._read_match_queue_unlocked(), [])
            self.assertEqual(self.client.post("/suggestions", data=self._watch_form(
                audio_source_id="5388", audio_provider_file_id="53880")).status_code, 302)
            item, = self.web._read_match_queue_unlocked()
            self.assertEqual(item["bridge_key"], "bookorbit:5388")
            self.assertEqual(item["watch_review_id"], self.svc.get_watch_suggestion(
                "watch:bookorbit:2680", user_id=self.reg.id).id)
            self.assertEqual(item["ebook_source_file_id"], "26801")
            self.assertEqual(item["watch_review_source_id"], "watch:bookorbit:2680")
            self.assertEqual(item["user_id"], self.reg.id)

    def test_watch_processing_only_consumes_original_after_success_and_is_retryable(self):
        from src.db.models import Book, PendingSuggestion
        self.login()
        clients = self._esoterica_watch()
        key = "watch:bookorbit:2680"
        original = self.svc.get_watch_suggestion(key, user_id=self.reg.id)
        # Another watched ebook with the same first candidate is independent.
        self.svc.save_watch_suggestion(PendingSuggestion(
            source_id="watch:bookorbit:2681", title=original.title, origin="reading_watch",
            matches_json=original.matches_json, origin_metadata_json=json.dumps({
                **original.origin_metadata, "grimmory_id": "2681",
            }),
        ), user_id=self.reg.id)
        form = self._watch_form(audio_source_id="5388", audio_provider_file_id="53880")
        with patch("src.web_server.uc", return_value=clients), patch("src.web_server.DATA_DIR", Path(self.tmp)):
            self.assertEqual(self.client.post("/suggestions", data=form).status_code, 302)
            item, = self.web._read_match_queue_unlocked()

        def save_pair(**kwargs):
            return self.svc.save_book(Book(
                abs_id="bookorbit:5388", abs_title="Esoterica", user_id=self.reg.id,
                audio_source=kwargs["audio_source"], audio_source_id=kwargs["audio_source_id"],
                audio_provider_book_id=kwargs["audio_provider_book_id"],
                audio_provider_file_id=kwargs["audio_provider_file_id"],
                ebook_source=kwargs["ebook_source"], ebook_source_id=kwargs["ebook_source_id"],
                ebook_source_file_id=kwargs["ebook_source_file_id"],
                ebook_filename=kwargs["ebook_filename"], original_ebook_filename=kwargs["ebook_filename"],
                kosync_doc_id="verified-hash", status="pending",
            )), None, None

        with self.app.test_request_context(), patch.object(self.web, "uc", return_value=clients), \
                patch.object(self.web, "get_current_user_id", return_value=self.reg.id), \
                patch.object(self.web, "_create_or_update_library_audio_mapping") as mapper:
            # Reprocessing a stale or foreign queue item cannot save a mapping.
            self.web._process_batch_queue([dict(item, user_id=self.reg.id + 100)])
            self.web._process_batch_queue([dict(item, watch_review_id=original.id + 100)])
            self.web._process_batch_queue([dict(item, audio_provider_file_id="99999")])
            self.web._process_batch_queue([dict(item, ebook_source_file_id="99999")])
            detail = clients.bookorbit_client.get_book_detail.return_value
            files = detail["files"]
            detail["files"] = files[1:]
            self.web._process_batch_queue([item])
            detail["files"] = files
            mapper.assert_not_called()
            mapper.return_value = (None, "failed", 500)
            self.web._process_batch_queue([item])
            self.assertEqual(self.svc.get_watch_suggestion(key, user_id=self.reg.id).status, "pending")
            clients.bookorbit_client.remove_book_id_from_shelf.assert_not_called()
            mapper.side_effect = save_pair
            clients.bookorbit_client.add_book_id_to_shelf.return_value = False
            self.web._process_batch_queue([item])
            self.assertEqual(self.svc.get_watch_suggestion(key, user_id=self.reg.id).status, "pending")
            clients.bookorbit_client.remove_book_id_from_shelf.assert_not_called()
            mapper.reset_mock()
            self.web._process_batch_queue([dict(item, abs_id="bookorbit:5387", bridge_key="bookorbit:5387",
                audio_source_id="5387", audio_provider_book_id="5387", audio_provider_file_id="53870")])
            mapper.assert_not_called()
            self.assertEqual(self.svc.get_watch_suggestion(key, user_id=self.reg.id).status, "pending")
            clients.bookorbit_client.add_book_id_to_shelf.return_value = True
            self.web._process_batch_queue([item, item])
            mapper.assert_not_called()
            clients.bookorbit_client.remove_book_id_from_shelf.assert_called_once_with("2680", "Up Next")
        completed = self.svc.get_watch_suggestion(key, user_id=self.reg.id)
        self.assertEqual(completed.status, "dismissed")
        self.assertEqual(completed.origin_metadata["watch_approval"]["audio_source_id"], "5388")
        self.assertEqual(self.svc.get_watch_suggestion("watch:bookorbit:2681", user_id=self.reg.id).status, "pending")
        self.assertEqual([b.abs_id for b in self.svc.get_all_books(user_id=self.reg.id)], ["bookorbit:5388"])

    def test_reading_watch_approval_shelves_the_matched_ebook_without_moving_a_watch_shelf(self):
        from src.db.models import Book
        self.login()
        clients = self._esoterica_watch(origin="reading_watch")
        key = "watch:bookorbit:2680"
        with patch("src.web_server.uc", return_value=clients), patch("src.web_server.DATA_DIR", Path(self.tmp)):
            self.assertEqual(self.client.post("/suggestions", data=self._watch_form()).status_code, 302)
            item, = self.web._read_match_queue_unlocked()
        self.svc.save_book(Book(
            abs_id="bookorbit:5387", abs_title="Esoterica", user_id=self.reg.id,
            audio_source="BookOrbit", audio_source_id="5387", audio_provider_book_id="5387",
            audio_provider_file_id="53870", ebook_source="BookOrbit", ebook_source_id="2680",
            ebook_source_file_id="26801", ebook_filename="Esoterica 1.epub", kosync_doc_id="verified-hash", status="active",
        ))
        with self.app.test_request_context(), patch.object(self.web, "uc", return_value=clients), \
                patch.object(self.web, "get_current_user_id", return_value=self.reg.id):
            self.web._process_batch_queue([item])
        self.assertEqual(self.svc.get_watch_suggestion(key, user_id=self.reg.id).status, "dismissed")
        clients.bookorbit_client.remove_book_id_from_shelf.assert_not_called()
        clients.bookorbit_client.add_book_id_to_shelf.assert_called_once_with("2680", "Kobo")

    def test_watch_approval_lock_is_free_during_onboarding(self):
        import threading
        from src.db.models import Book
        self.login()
        clients = self._esoterica_watch()
        key = "watch:bookorbit:2680"
        form = self._watch_form(audio_source_id="5388", audio_provider_file_id="53880")
        with patch("src.web_server.uc", return_value=clients), patch("src.web_server.DATA_DIR", Path(self.tmp)):
            self.assertEqual(self.client.post("/suggestions", data=form).status_code, 302)
            item, = self.web._read_match_queue_unlocked()
        seen = {}

        def slow_onboarding(**kwargs):
            def other_reader():
                got = self.svc.watch_approval_lock().acquire(timeout=2)
                seen["free"] = got
                if got:
                    self.svc.set_watch_suggestion_status(key, "ignored", user_id=self.reg.id)
                    self.svc.watch_approval_lock().release()
            worker = threading.Thread(target=other_reader)
            worker.start()
            worker.join()
            return self.svc.save_book(Book(
                abs_id="bookorbit:5388", abs_title="Esoterica", user_id=self.reg.id,
                audio_source="BookOrbit", audio_source_id="5388", audio_provider_book_id="5388",
                audio_provider_file_id="53880", ebook_source="BookOrbit", ebook_source_id="2680",
                ebook_source_file_id="26801", ebook_filename="Esoterica 1.epub",
                original_ebook_filename="Esoterica 1.epub", kosync_doc_id="verified-hash", status="pending",
            )), None, None

        with self.app.test_request_context(), patch.object(self.web, "uc", return_value=clients), \
                patch.object(self.web, "get_current_user_id", return_value=self.reg.id), \
                patch.object(self.web, "_create_or_update_library_audio_mapping", side_effect=slow_onboarding):
            self.web._process_batch_queue([item])
        self.assertTrue(seen.get("free"))
        # The dismissal that ran during onboarding wins: the approval does not consume it.
        self.assertEqual(self.svc.get_watch_suggestion(key, user_id=self.reg.id).status, "ignored")

    def test_ordinary_forge_without_job_is_not_a_watch_approval(self):
        from src.db.models import Book, Job
        from src.services.forge_service import ForgeService
        self.login()
        clients = self._esoterica_watch()
        key = "watch:bookorbit:2680"
        with patch("src.web_server.uc", return_value=clients), patch("src.web_server.DATA_DIR", Path(self.tmp)):
            self.assertEqual(self.client.post("/suggestions", data=self._watch_form()).status_code, 302)
            item, = self.web._read_match_queue_unlocked()
        book = self.svc.save_book(Book(
            abs_id="bookorbit:5387", abs_title="Esoterica", user_id=self.reg.id,
            audio_source="BookOrbit", audio_source_id="5387", audio_provider_book_id="5387",
            audio_provider_file_id="53870", ebook_source="BookOrbit", ebook_source_id="2680",
            ebook_source_file_id="26801", ebook_filename="Esoterica 1.epub",
            kosync_doc_id="verified-hash", status="active",
        ))
        job = self.svc.save_job(Job(abs_id=book.abs_id, last_attempt=1))
        self.assertTrue(self.svc.record_watch_forge(key, dict(item, watch_job_id=job.id), user_id=self.reg.id))
        worker = ForgeService.__new__(ForgeService)
        worker.database_service = self.svc
        self.assertFalse(worker._finish_watch_forge_approval(book.abs_id, book, None, "Esoterica 1.epub"))

    def test_reading_watch_forge_completion_shelves_the_ebook(self):
        from src.db.models import Book, Job
        from src.services.forge_service import ForgeService
        self.login()
        clients = self._esoterica_watch(origin="reading_watch")
        key = "watch:bookorbit:2680"
        with patch("src.web_server.uc", return_value=clients), patch("src.web_server.DATA_DIR", Path(self.tmp)):
            self.assertEqual(self.client.post("/suggestions", data=self._watch_form()).status_code, 302)
            item, = self.web._read_match_queue_unlocked()
        book = self.svc.save_book(Book(
            abs_id="bookorbit:5387", abs_title="Esoterica", user_id=self.reg.id,
            audio_source="BookOrbit", audio_source_id="5387", audio_provider_book_id="5387",
            audio_provider_file_id="53870", ebook_source="BookOrbit", ebook_source_id="2680",
            ebook_source_file_id="26801", ebook_filename="Esoterica 1.epub",
            kosync_doc_id="verified-hash", status="active",
        ))
        job = self.svc.save_job(Job(abs_id=book.abs_id, last_attempt=1))
        self.assertTrue(self.svc.record_watch_forge(key, dict(item, watch_job_id=job.id), user_id=self.reg.id))
        worker = ForgeService.__new__(ForgeService)
        worker.database_service = self.svc
        worker.bookorbit_client = clients.bookorbit_client
        worker._watch_user_id = self.reg.id
        with patch.object(worker, "_shelve_forged_ebook") as shelve:
            self.assertTrue(worker._finish_watch_forge_approval(book.abs_id, book, job.id, "Esoterica 1.epub"))
        shelve.assert_called_once()
        self.assertEqual(shelve.call_args.args[1], "Esoterica 1.epub")
        self.assertEqual(self.svc.get_watch_suggestion(key, user_id=self.reg.id).status, "dismissed")
        clients.bookorbit_client.remove_book_id_from_shelf.assert_not_called()

    def test_dismissed_watch_queue_cannot_map_even_after_enqueue(self):
        self.login()
        clients = self._esoterica_watch()
        key = "watch:bookorbit:2680"
        with patch("src.web_server.uc", return_value=clients), patch("src.web_server.DATA_DIR", Path(self.tmp)):
            self.assertEqual(self.client.post("/suggestions", data=self._watch_form()).status_code, 302)
            item, = self.web._read_match_queue_unlocked()
        self.svc.set_watch_suggestion_status(key, "ignored", user_id=self.reg.id)
        with self.app.test_request_context(), patch.object(self.web, "uc", return_value=clients), \
                patch.object(self.web, "get_current_user_id", return_value=self.reg.id), \
                patch.object(self.web, "_create_or_update_library_audio_mapping") as mapper:
            self.web._process_batch_queue([item])
            mapper.assert_not_called()
        self.assertEqual(self.svc.get_watch_suggestion(key, user_id=self.reg.id).status, "ignored")
        self.assertEqual(self.svc.get_all_books(user_id=self.reg.id), [])
        clients.bookorbit_client.remove_book_id_from_shelf.assert_not_called()

    def test_watch_forge_completion_is_job_and_reader_scoped(self):
        from src.db.models import Book, Job
        from src.services.forge_service import ForgeService
        self.login()
        clients = self._esoterica_watch()
        key = "watch:bookorbit:2680"
        with patch("src.web_server.uc", return_value=clients), patch("src.web_server.DATA_DIR", Path(self.tmp)):
            self.assertEqual(self.client.post("/suggestions", data=self._watch_form()).status_code, 302)
            item, = self.web._read_match_queue_unlocked()
        book = self.svc.save_book(Book(
            abs_id="bookorbit:5387", abs_title="Esoterica", user_id=self.reg.id,
            audio_source="BookOrbit", audio_source_id="5387", audio_provider_book_id="5387",
            audio_provider_file_id="53870", ebook_source="BookOrbit", ebook_source_id="2680",
            ebook_source_file_id="26801", ebook_filename="Esoterica 1.epub",
            kosync_doc_id="verified-hash", status="forging",
        ))
        job = self.svc.save_job(Job(abs_id=book.abs_id, last_attempt=1))
        self.assertTrue(self.svc.record_watch_forge(key, dict(item, watch_job_id=job.id), user_id=self.reg.id))
        worker = ForgeService.__new__(ForgeService)
        worker.database_service = self.svc
        worker.bookorbit_client = clients.bookorbit_client
        worker._watch_user_id = self.reg.id
        with patch.dict(os.environ, {"BOOKORBIT_SHELF_WATCH_NAME": "Reading Next"}):
            self.assertTrue(worker._finish_watch_forge_approval(book.abs_id, book, job.id, "Esoterica 1.epub"))
            self.assertEqual(self.svc.get_watch_suggestion(key, user_id=self.reg.id).status, "pending")
            clients.bookorbit_client.remove_book_id_from_shelf.assert_not_called()
            book.status = "active"
            saved = self.svc.save_book(book)
            worker._watch_user_id = self.admin.id
            self.assertTrue(worker._finish_watch_forge_approval(book.abs_id, saved, job.id, "Esoterica 1.epub"))
            self.assertEqual(self.svc.get_watch_suggestion(key, user_id=self.reg.id).status, "pending")
            worker._watch_user_id = self.reg.id
            later_job = self.svc.save_job(Job(abs_id=book.abs_id, last_attempt=2))
            self.assertTrue(worker._finish_watch_forge_approval(book.abs_id, saved, job.id, "Esoterica 1.epub"))
            self.assertFalse(worker._finish_watch_forge_approval(book.abs_id, saved, later_job.id, "Esoterica 1.epub"))
            self.assertEqual(self.svc.get_watch_suggestion(key, user_id=self.reg.id).status, "pending")
            self.assertTrue(self.svc.record_watch_forge(key, dict(item, watch_job_id=later_job.id), user_id=self.reg.id))
            self.assertTrue(worker._finish_watch_forge_approval(book.abs_id, saved, later_job.id, "Esoterica 1.epub"))
            self.assertTrue(worker._finish_watch_forge_approval(book.abs_id, saved, later_job.id, "Esoterica 1.epub"))
            clients.bookorbit_client.remove_book_id_from_shelf.assert_called_once_with("2680", "Reading Next")
        self.assertEqual(self.svc.get_watch_suggestion(key, user_id=self.reg.id).status, "dismissed")

    def test_watch_enrichment_failure_keeps_saved_snapshot(self):
        self.login()
        clients = self._esoterica_watch()
        detail = clients.bookorbit_client.get_book_detail.side_effect
        def unavailable(book_id, **kwargs):
            if str(book_id) == "5387":
                raise RuntimeError("detail unavailable")
            return detail(book_id, **kwargs)
        clients.bookorbit_client.get_book_detail.side_effect = unavailable
        with patch("src.web_server.uc", return_value=clients), self.assertLogs(self.web.logger.name, level="WARNING") as logs:
            response = self.client.get("/api/suggestions/search?review=watch:bookorbit:2680")
        self.assertEqual(response.status_code, 200)
        first = response.get_json()["audiobooks"][0]
        self.assertEqual((first["source_id"], first["score"], first["subtitle"]), ("5387", 89.0, ""))
        self.assertTrue(any("5387" in record.getMessage() and record.exc_info for record in logs.records))

    def test_watch_review_queue_conflict_and_idempotence(self):
        self.login()
        clients = self._esoterica_watch()
        form = self._watch_form()
        with patch("src.web_server.uc", return_value=clients), patch("src.web_server.DATA_DIR", Path(self.tmp)):
            ordinary = dict(form, watch_review_source_id="", ebook_source_id="999",
                            ebook_filename="Different.epub", ebook_source_file_id="")
            self.assertEqual(self.client.post("/suggestions", data=ordinary).status_code, 302)
            original = self.web._read_match_queue_unlocked()
            response = self.client.post("/suggestions", data=form)
            self.assertEqual(response.status_code, 409)
            self.assertEqual(response.get_json(), {"error": "watch_review_queue_conflict"})
            self.assertEqual(self.web._read_match_queue_unlocked(), original)
            self.client.post("/suggestions", data={"action": "clear_queue"})
            for _ in range(2):
                self.assertEqual(self.client.post("/suggestions", data=form).status_code, 302)
            item, = self.web._read_match_queue_unlocked()
            self.assertEqual(item["ebook_source_id"], "2680")

    def test_watch_review_upgrades_unpinned_only_file_but_not_ambiguous_book(self):
        self.login()
        clients = self._esoterica_watch()
        files = clients.bookorbit_client.get_book_detail.return_value["files"]
        alternate = files.pop()
        form = self._watch_form()
        ordinary = dict(form, watch_review_source_id="", ebook_source_file_id="")
        with patch("src.web_server.uc", return_value=clients), patch("src.web_server.DATA_DIR", Path(self.tmp)):
            self.assertEqual(self.client.post("/suggestions", data=ordinary).status_code, 302)
            item, = self.web._read_match_queue_unlocked()
            self.assertFalse(item.get("ebook_source_file_id"))
            files.append(alternate)
            self.assertEqual(self.client.post("/suggestions", data=form).status_code, 409)
            files.pop()
            with patch("src.web.match_queue_store._write_match_queue_unlocked", return_value=False):
                self.assertEqual(self.client.post("/suggestions", data=form).status_code, 500)
            self.assertEqual(self.web._read_match_queue_unlocked(), [item])
            self.assertEqual(self.client.post("/suggestions", data=form).status_code, 302)
            upgraded, = self.web._read_match_queue_unlocked()
            self.assertEqual(upgraded["ebook_source_file_id"], "26801")
            self.assertEqual(upgraded["watch_review_source_id"], "watch:bookorbit:2680")
            self.assertEqual(self.client.post("/suggestions", data=form).status_code, 302)
            self.assertEqual(self.web._read_match_queue_unlocked(), [upgraded])

    def test_watch_review_queue_write_failure_is_not_pairing_conflict(self):
        self.login()
        clients = self._esoterica_watch()
        with patch("src.web_server.uc", return_value=clients),              patch("src.web_server.DATA_DIR", Path(self.tmp)),              patch("src.web.match_queue_store._write_match_queue_unlocked", return_value=False):
            response = self.client.post("/suggestions", data=self._watch_form())
            self.assertEqual(response.status_code, 500)
            self.assertEqual(response.get_json(), {"error": "watch_review_queue_write_failed"})
            self.assertEqual(self.web._read_match_queue_unlocked(), [])

    def test_watch_review_dismissed_after_get_cannot_queue(self):
        self.login()
        clients = self._esoterica_watch()
        with patch("src.web_server.uc", return_value=clients), patch("src.web_server.DATA_DIR", Path(self.tmp)):
            self.assertEqual(self.client.get("/api/suggestions/search?review=bookorbit:5387").status_code, 200)
            self.svc.set_watch_suggestion_status("watch:bookorbit:2680", "dismissed", user_id=self.reg.id)
            response = self.client.post("/suggestions", data=self._watch_form())
            self.assertEqual(response.status_code, 409)
            self.assertEqual(self.web._read_match_queue_unlocked(), [])

    def test_watch_review_legacy_unique_filename_resolves_only_the_saved_book(self):
        self.login()
        clients = self._esoterica_watch(file_id=None)
        with patch("src.web_server.uc", return_value=clients), patch("src.web_server.DATA_DIR", Path(self.tmp)):
            response = self.client.get("/api/suggestions/search?review=bookorbit:5387")
            self.assertEqual(response.status_code, 200)
            ebook, = response.get_json()["ebooks"]
            self.assertEqual((ebook["source_id"], ebook["source_file_id"]), ("2680", 26801))
            clients.bookorbit_client.get_book_detail.return_value["id"] = 99999
            response = self.client.post("/suggestions", data=self._watch_form())
            self.assertEqual(response.status_code, 409)
            self.assertEqual(self.web._read_match_queue_unlocked(), [])

    def test_watch_review_legacy_ambiguous_filename_fails_closed(self):
        self.login()
        clients = self._esoterica_watch(file_id=None)
        clients.bookorbit_client.get_book_detail.return_value["files"][1]["filename"] = "Esoterica 1.epub"
        with patch("src.web_server.uc", return_value=clients):
            self.assertEqual(self.client.get("/api/suggestions/search?review=bookorbit:5387").status_code, 410)

    def test_kavita_watch_review_and_queue_preserve_chapter_file(self):
        from src.api.kavita_client import KavitaClient
        self.login()
        clients = self._esoterica_watch(source="Kavita")
        kavita = KavitaClient(credentials={"KAVITA_ENABLED": "true", "KAVITA_SERVER": "http://kavita.test",
                                           "KAVITA_API_KEY": "test"})
        kavita.get_chapter = MagicMock(return_value={
            "id": 2680, "volumeId": 1, "files": [
                {"id": 26801, "extension": ".epub", "filePath": "/books/Esoterica 1.epub"}
            ],
        })
        clients.kavita_client = kavita
        with patch.dict(os.environ, {"KAVITA_ENABLED": "true"}), \
                patch("src.web_server.uc", return_value=clients), patch("src.web_server.DATA_DIR", Path(self.tmp)):
            response = self.client.get("/api/suggestions/search?review=bookorbit:5387")
            self.assertEqual(response.status_code, 200)
            ebook, = response.get_json()["ebooks"]
            self.assertEqual((ebook["source"], ebook["source_id"], ebook["source_file_id"]), ("Kavita", "2680", 26801))
            self.assertEqual(self.client.post("/suggestions", data=self._watch_form(ebook_source="Kavita")).status_code, 302)
            item, = self.web._read_match_queue_unlocked()
            self.assertEqual((item["ebook_source"], item["ebook_source_id"], item["ebook_source_file_id"]),
                             ("Kavita", "2680", "26801"))
            self.assertEqual(kavita.get_chapter.call_count, 2)
            self.assertNotIn("2680", [c.args[0] for c in clients.bookorbit_client.get_book_detail.call_args_list])

    def test_clients_unavailable_maps_to_503(self):
        self.login()
        with patch("src.web_server._scan_user_clients", side_effect=PermissionError("x")):
            resp = self.client.get('/api/suggestions/search?q=x')
        self.assertEqual(resp.status_code, 503)
        self.assertEqual(resp.get_json(), {"error": "clients_unavailable"})

    def test_discovery_is_open_to_regular_users(self):
        self.login()
        self.assertNotEqual(self.client.get('/api/suggestions/discovery').status_code, 403)


class TestLegacyRedirects(SearchTabBase):
    def test_get_routes_redirect_to_search_tab(self):
        self.login()
        cases = {
            '/add-book?search=X&review=R': '/suggestions?tab=search&q=X&review=R',
            '/batch-match?search=X': '/suggestions?tab=search&q=X',
            '/match?search=X': '/suggestions?tab=search&q=X',
            '/forge': '/suggestions?tab=search',
        }
        for url, expected in cases.items():
            resp = self.client.get(url)
            self.assertEqual(resp.status_code, 302, url)
            self.assertTrue(resp.location.endswith(expected), (url, resp.location))

    def test_book_linker_redirects_permanently(self):
        self.login()
        resp = self.client.get('/book-linker')
        self.assertEqual(resp.status_code, 301)
        self.assertTrue(resp.location.endswith('/suggestions?tab=search'))

    def test_legacy_posts_behave_like_suggestions(self):
        self.login()
        for path in ('/add-book', '/batch-match'):
            with patch("src.web_server.uc", return_value=self.clients()), \
                    patch("src.web_server._spawn_user_background") as spawn:
                resp = self.client.post(path, data={'action': 'process_queue'})
                self.assertEqual(resp.status_code, 302, path)
                spawn.assert_called_once()
                self.assertEqual(spawn.call_args.kwargs['label'], 'batch-match-process')
                with patch("src.web_server._start_suggestions_scan_job", return_value="job"):
                    self.assertEqual(self.client.post(path, data={'action': 'scan'}).status_code, 302)


class TestSearchCredentialScoping(SearchTabBase):
    def _build_failure(self):
        return patch("src.web_server._scan_user_clients", side_effect=RuntimeError("boom"))

    def test_regular_user_never_falls_back_to_global_adapters(self):
        adapters = MagicMock(return_value={"ABS": MagicMock()})
        self.web.container = SimpleNamespace(audio_source_adapters=adapters, data_dir=lambda: self.tmp)
        with self._build_failure(), self.app.test_request_context():
            with patch.object(self.web, "get_current_user_id", return_value=self.reg.id), \
                    patch.object(self.web, "_global_fallback_allowed", return_value=False):
                self.assertEqual(self.web.get_searchable_audiobooks("x"), [])
        adapters.assert_not_called()

    def test_primary_admin_still_falls_back(self):
        admin = self.svc.get_user_by_username("admin")
        adapter = MagicMock()
        adapter.search.return_value = []
        adapters = MagicMock(return_value={"ABS": adapter})
        self.web.container = SimpleNamespace(audio_source_adapters=adapters, data_dir=lambda: self.tmp)
        with self._build_failure(), self.app.test_request_context():
            with patch.object(self.web, "get_current_user_id", return_value=admin.id), \
                    patch.object(self.web, "_global_fallback_allowed", return_value=True):
                self.web.get_searchable_audiobooks("x")
        adapters.assert_called_once()

    def test_ebook_search_refuses_global_clients_for_regular_user(self):
        with self.app.test_request_context():
            with patch.object(self.web, "uc", return_value=self.web._global_clients), \
                    patch.object(self.web, "get_current_user_id", return_value=self.reg.id), \
                    patch.object(self.web, "_global_fallback_allowed", return_value=False):
                with self.assertRaises(PermissionError):
                    self.web.get_searchable_ebooks("x")


if __name__ == "__main__":
    unittest.main()
