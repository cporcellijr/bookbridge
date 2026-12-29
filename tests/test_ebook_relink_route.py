"""Route and projection behaviour for switching a Local File ebook to a server copy (#709)."""
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from src.db.database_service import DatabaseService
from src.db.models import Book
from tests.test_webserver import MockContainer

_TEMPLATES = str(Path(__file__).parent.parent / "templates")
LOCAL = "Murtagh.epub"
URL = "/book/b1/relink-ebook"


class TestRelinkEbookRoute(unittest.TestCase):
    """Real app, real login, real database; only the server clients are mocked."""

    def setUp(self):
        self._env = dict(os.environ)
        self.tmp = tempfile.mkdtemp()
        os.environ['DATA_DIR'] = self.tmp
        os.environ['BOOKS_DIR'] = self.tmp
        os.environ['TEMPLATE_DIR'] = _TEMPLATES

        import src.web_server as web_server
        # create_app rebinds web_server globals; restore them in tearDown.
        self._web_globals = dict(vars(web_server))
        self.svc = DatabaseService(os.path.join(self.tmp, "relink.db"))
        self.admin = self.svc.create_user("admin", "secret", role="admin")
        self.reader = self.svc.create_user("reader", "pw", role="user")
        container = MockContainer()
        container.mock_database_service = self.svc

        import src.db.migration_utils
        self._orig_init = src.db.migration_utils.initialize_database
        src.db.migration_utils.initialize_database = lambda data_dir: self.svc

        self.app, _ = web_server.create_app(test_container=container)
        self.app.config['TESTING'] = True
        self.app.config['LOGIN_DISABLED'] = False
        self.client = self.app.test_client()

        self.svc.save_book(Book(abs_id="b1", abs_title="Murtagh", ebook_source="Local File",
                                ebook_filename=LOCAL, status="active", user_id=self.reader.id))
        self.svc.unlink_user_book(self.admin.id, "b1")
        self.svc.link_user_book(self.reader.id, "b1")

        self.clients = SimpleNamespace(
            booklore_client=MagicMock(), bookorbit_client=MagicMock(), kavita_client=MagicMock())
        for client in vars(self.clients).values():
            client.is_configured.return_value = True
        self.clients.booklore_client.search_books.return_value = [self._hit(1, "grimmory.epub")]
        self.clients.bookorbit_client.search_ebooks.return_value = [self._hit(2, "orbit.epub")]
        self.clients.kavita_client.search_ebooks.return_value = [self._hit(3, LOCAL)]
        self._patch('src.web_server._scan_user_clients', return_value=self.clients)
        self.shelve = self._patch('src.web_server._shelve_matched_ebook')
        self.threading = self._patch('src.web_server.threading')

    def tearDown(self):
        import src.db.migration_utils
        import src.web_server as web_server
        src.db.migration_utils.initialize_database = self._orig_init
        self.svc.db_manager.close()
        vars(web_server).update(self._web_globals)
        os.environ.clear()
        os.environ.update(self._env)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _patch(self, target, **kwargs):
        patcher = patch(target, **kwargs)
        mock = patcher.start()
        self.addCleanup(patcher.stop)
        return mock

    @staticmethod
    def _hit(book_id, filename):
        return {"id": book_id, "fileName": filename, "title": "Murtagh"}

    def _login(self, username="reader", password="pw"):
        self.client.post('/login', data={'username': username, 'password': password})

    def _switch(self, succeed=True):
        """Stand in for the verified repair, which has its own tests."""
        def relink(database, parser, client, book, source, source_id, filename, *, actor_id=None):
            if not succeed:
                return False, "The EPUB differs."
            self.svc.update_book_fields(book.abs_id, ebook_source=source, ebook_source_id=source_id,
                                        ebook_filename=filename)
            return True, "ok"
        return self._patch('src.web.routes.book_actions.relink_mapping_ebook', side_effect=relink)

    def _post(self, source="BookOrbit"):
        return self.client.post(URL, data={"source": source, "source_id": "4", "filename": "orbit.epub"})

    def test_get_lists_every_server_with_the_matching_filename_first(self):
        self._login()
        page = self.client.get(URL)
        self.assertEqual(page.status_code, 200)
        text = page.get_data(as_text=True)
        positions = [text.index(f'name="filename" value="{name}"')
                     for name in (LOCAL, "grimmory.epub", "orbit.epub")]
        self.assertEqual(positions, sorted(positions))

    def test_a_title_with_the_author_in_it_still_finds_the_book(self):
        """BookOrbit found nothing for a local file's usual "Title - Author" name."""
        self.svc.update_book_fields("b1", abs_title="Murtagh - Christopher Paolini")
        self.clients.booklore_client.search_books.return_value = []
        self.clients.kavita_client.search_ebooks.return_value = []
        self.clients.bookorbit_client.search_ebooks.side_effect = (
            lambda term, **kw: [self._hit(2, "orbit.epub")] if term == "Murtagh" else [])
        self._login()
        self.assertIn("orbit.epub", self.client.get(URL).get_data(as_text=True))

    def test_one_server_failing_still_shows_the_others(self):
        self.clients.booklore_client.search_books.side_effect = RuntimeError("down")
        self._login()
        page = self.client.get(URL)
        text = page.get_data(as_text=True)
        self.assertEqual(page.status_code, 200)
        self.assertIn("orbit.epub", text)
        self.assertIn("Grimmory is unavailable", text)

    def test_every_server_failing_is_an_error(self):
        self.clients.booklore_client.search_books.side_effect = RuntimeError("down")
        self.clients.bookorbit_client.search_ebooks.side_effect = RuntimeError("down")
        self.clients.kavita_client.search_ebooks.side_effect = RuntimeError("down")
        self._login()
        self.assertEqual(self.client.get(URL).status_code, 503)

    def test_claimed_reader_switch_links_shelves_and_syncs_for_them_only(self):
        self._switch()
        self._login()
        self.assertEqual(self._post().status_code, 302)
        self.assertEqual(self.svc.get_user_bookorbit_link(self.reader.id, "b1")["ebook_id"], "4")
        self.shelve.assert_called_once()
        self.assertEqual(self.shelve.call_args.kwargs["ebook_source"], "BookOrbit")
        self.assertEqual(self.shelve.call_args.kwargs["ebook_source_id"], "4")
        self.threading.Thread.assert_called_once()
        self.assertEqual(self.threading.Thread.call_args.kwargs["kwargs"],
                         {"target_abs_id": "b1", "user_id": self.reader.id})

    def test_admin_without_a_claim_switches_without_link_or_shelf(self):
        self._switch()
        self._login("admin", "secret")
        self.assertEqual(self._post().status_code, 302)
        self.assertEqual(self.svc.get_book("b1").ebook_source, "BookOrbit")
        self.assertIsNone(self.svc.get_user_bookorbit_link(self.admin.id, "b1"))
        self.shelve.assert_not_called()

    def test_reader_without_a_claim_is_forbidden(self):
        relink = self._switch()
        self.svc.unlink_user_book(self.reader.id, "b1")
        self._login()
        self.assertEqual(self.client.get(URL).status_code, 403)
        self.assertEqual(self._post().status_code, 403)
        relink.assert_not_called()

    def test_book_already_on_a_server_is_refused(self):
        self.svc.update_book_fields("b1", ebook_source="BookOrbit", ebook_source_id="4")
        self._login()
        self.assertEqual(self.client.get(URL).status_code, 409)
        self.assertEqual(self._post().status_code, 409)

    def test_unconnected_source_changes_nothing(self):
        relink = self._switch()
        self.clients.bookorbit_client.is_configured.return_value = False
        self._login()
        self.assertEqual(self._post().status_code, 409)
        relink.assert_not_called()
        self.assertEqual(self.svc.get_book("b1").ebook_source, "Local File")

    def test_failed_switch_does_not_sync_shelve_or_link(self):
        self._switch(succeed=False)
        self._login()
        self.assertEqual(self._post().status_code, 409)
        self.threading.Thread.assert_not_called()
        self.shelve.assert_not_called()
        self.assertIsNone(self.svc.get_user_bookorbit_link(self.reader.id, "b1"))

    def test_dashboard_offers_a_server_copy_only_when_one_can_be_used(self):
        import src.web_server as web_server
        manager = MagicMock()
        manager.abs_client.base_url = "http://abs.example"
        book = self.svc.get_book("b1")

        def offered(integrations):
            with patch.object(web_server, "database_service", self.svc), patch.object(web_server, "manager", manager):
                with self.app.test_request_context():
                    mapping = web_server._build_dashboard_mapping(book, {}, integrations, {}, {}, {}, {})
            return mapping["local_ebook_switchable"]

        for server in ("booklore", "bookorbit", "kavita"):
            self.assertTrue(offered({server: True}), server)
        self.assertFalse(offered({"booklore": False, "abs": True}))
        book.ebook_source = "BookOrbit"
        self.assertFalse(offered({"bookorbit": True}))
