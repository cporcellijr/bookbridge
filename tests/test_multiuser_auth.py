import json
import os
import tempfile
import shutil
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from tests.test_webserver import MockContainer
from src.db.database_service import DatabaseService
from src.db.models import Book, KosyncDocument, PendingSuggestion, State
from src.services.koreader_device_sync_service import KOReaderDeviceSyncService

_TEMPLATES = str(Path(__file__).parent.parent / "templates")


class TestFirstRunSetup(unittest.TestCase):
    """First-run auth flow: no default admin password."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        os.environ['DATA_DIR'] = self.tmp
        os.environ['BOOKS_DIR'] = self.tmp
        self._orig_template_dir = os.environ.get('TEMPLATE_DIR')
        os.environ['TEMPLATE_DIR'] = _TEMPLATES

        self.svc = DatabaseService(os.path.join(self.tmp, "first-run.db"))
        self.mock_container = MockContainer()
        self.mock_container.mock_database_service = self.svc

        import src.db.migration_utils
        self._orig_init = src.db.migration_utils.initialize_database
        src.db.migration_utils.initialize_database = lambda data_dir: self.svc

        from src.web_server import create_app
        self.app, _ = create_app(test_container=self.mock_container)
        self.app.config['TESTING'] = True
        self.app.config['LOGIN_DISABLED'] = False
        self.client = self.app.test_client()

    def tearDown(self):
        import src.db.migration_utils
        src.db.migration_utils.initialize_database = self._orig_init
        if self._orig_template_dir is None:
            os.environ.pop('TEMPLATE_DIR', None)
        else:
            os.environ['TEMPLATE_DIR'] = self._orig_template_dir
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_first_run_redirects_to_setup(self):
        resp = self.client.get('/', follow_redirects=False)
        self.assertEqual(resp.status_code, 302)
        self.assertIn('/setup', resp.headers.get('Location', ''))

    def test_first_run_api_reports_setup_required(self):
        resp = self.client.get('/api/status', follow_redirects=False)
        self.assertEqual(resp.status_code, 503)
        self.assertEqual(resp.get_json(), {"error": "initial admin setup required"})

    def test_setup_creates_initial_admin_and_logs_in(self):
        self.svc.save_book(Book(abs_id="legacy-book", abs_title="Legacy Book"))
        self.svc.save_state(State(abs_id="legacy-book", client_name="kosync", percentage=0.5))

        resp = self.client.post(
            '/setup',
            data={
                'username': 'cait-admin',
                'password': 'secret123',
                'confirm_password': 'secret123',
            },
            follow_redirects=False,
        )

        self.assertEqual(resp.status_code, 302)
        admin = self.svc.get_user_by_username('cait-admin')
        self.assertIsNotNone(admin)
        self.assertEqual(admin.role, 'admin')
        self.assertIsNotNone(self.svc.verify_user_credentials('cait-admin', 'secret123'))
        with self.client.session_transaction() as sess:
            self.assertEqual(sess.get('user_id'), admin.id)
            self.assertEqual(sess.get('role'), 'admin')
        self.assertEqual(self.svc.get_state("legacy-book", "kosync").user_id, admin.id)

    def test_setup_rejects_password_mismatch(self):
        resp = self.client.post(
            '/setup',
            data={'username': 'admin', 'password': 'one', 'confirm_password': 'two'},
        )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(self.svc.count_users(), 0)


class TestMultiUserAuth(unittest.TestCase):
    """Auth guard integration: real DatabaseService + auth enabled."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        os.environ['DATA_DIR'] = self.tmp
        os.environ['BOOKS_DIR'] = self.tmp
        # Point Flask at the real templates dir (prod uses /app/templates).
        self._orig_template_dir = os.environ.get('TEMPLATE_DIR')
        os.environ['TEMPLATE_DIR'] = _TEMPLATES

        # Real DB with a known admin
        self.svc = DatabaseService(os.path.join(self.tmp, "mu.db"))
        self.svc.create_user("admin", "secret", role="admin")

        self.mock_container = MockContainer()
        self.mock_container.mock_database_service = self.svc  # inject real svc

        import src.db.migration_utils
        self._orig_init = src.db.migration_utils.initialize_database
        src.db.migration_utils.initialize_database = lambda data_dir: self.svc

        from src.web_server import create_app
        self.app, _ = create_app(test_container=self.mock_container)
        self.app.config['TESTING'] = True
        self.app.config['LOGIN_DISABLED'] = False  # enable auth for these tests
        self.client = self.app.test_client()

    def tearDown(self):
        import src.db.migration_utils
        src.db.migration_utils.initialize_database = self._orig_init
        if self._orig_template_dir is None:
            os.environ.pop('TEMPLATE_DIR', None)
        else:
            os.environ['TEMPLATE_DIR'] = self._orig_template_dir
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_login_page_is_public(self):
        self.assertEqual(self.client.get('/login').status_code, 200)

    def test_unauthenticated_html_redirects_to_login(self):
        resp = self.client.get('/', follow_redirects=False)
        self.assertEqual(resp.status_code, 302)
        self.assertIn('/login', resp.headers.get('Location', ''))

    def test_unauthenticated_api_returns_401(self):
        resp = self.client.get('/api/status', follow_redirects=False)
        self.assertEqual(resp.status_code, 401)

    def test_bad_login_rejected(self):
        resp = self.client.post('/login', data={'username': 'admin', 'password': 'nope'})
        self.assertEqual(resp.status_code, 401)
        # still not authenticated
        self.assertEqual(self.client.get('/', follow_redirects=False).status_code, 302)

    def test_good_login_grants_access(self):
        resp = self.client.post('/login', data={'username': 'admin', 'password': 'secret'},
                                follow_redirects=False)
        self.assertEqual(resp.status_code, 302)
        with self.client.session_transaction() as sess:
            self.assertTrue(sess.get('user_id'))
            self.assertEqual(sess.get('role'), 'admin')
        # session recognized: hitting /login now redirects to index (no dashboard render needed)
        self.assertEqual(self.client.get('/login', follow_redirects=False).status_code, 302)

    def test_login_rejects_protocol_relative_open_redirect(self):
        resp = self.client.post(
            '/login?next=//evil.example.com/x',
            data={'username': 'admin', 'password': 'secret'},
            follow_redirects=False,
        )
        self.assertEqual(resp.status_code, 302)
        self.assertNotIn('evil.example.com', resp.headers.get('Location', ''))

    def test_bind_request_user_context_scopes_global_fallback_flag(self):
        """Regular users must NOT inherit the admin's global env config; admins
        may. The ambient creds carry the resolve_setting fallback flag."""
        import src.web_server as web_server
        from src.utils.user_context import get_current_user_credentials
        from src.utils.user_config import _ALLOW_GLOBAL_FALLBACK_KEY

        admin = self.svc.get_user_by_username('admin')
        reg = self.svc.create_user('reg-iso', 'pw', role='user')

        with self.app.test_request_context('/'):
            web_server._bind_request_user_context(reg)
            self.assertIs(
                get_current_user_credentials().get(_ALLOW_GLOBAL_FALLBACK_KEY), False
            )
            web_server._release_request_user_context()

        with self.app.test_request_context('/'):
            web_server._bind_request_user_context(admin)
            self.assertIs(
                get_current_user_credentials().get(_ALLOW_GLOBAL_FALLBACK_KEY), True
            )
            web_server._release_request_user_context()

    def test_logout_clears_session(self):
        self.client.post('/login', data={'username': 'admin', 'password': 'secret'})
        self.client.post('/logout')
        with self.client.session_transaction() as sess:
            self.assertIsNone(sess.get('user_id'))
        self.assertEqual(self.client.get('/', follow_redirects=False).status_code, 302)

    def _login(self):
        return self.client.post('/login', data={'username': 'admin', 'password': 'secret'})

    def test_account_change_password(self):
        self._login()
        resp = self.client.post('/account', data={
            'current_password': 'secret',
            'new_password': 'newpass1',
            'confirm_password': 'newpass1',
        })
        self.assertEqual(resp.status_code, 200)
        # old password no longer works, new one does
        self.assertIsNone(self.svc.verify_user_credentials('admin', 'secret'))
        self.assertIsNotNone(self.svc.verify_user_credentials('admin', 'newpass1'))

    def test_account_wrong_current_password_rejected(self):
        self._login()
        self.client.post('/account', data={
            'current_password': 'WRONG',
            'new_password': 'x',
            'confirm_password': 'x',
        })
        # password unchanged
        self.assertIsNotNone(self.svc.verify_user_credentials('admin', 'secret'))

    def test_account_change_username(self):
        self._login()
        self.client.post('/account', data={
            'current_password': 'secret',
            'username': 'superadmin',
        })
        self.assertIsNotNone(self.svc.get_user_by_username('superadmin'))
        with self.client.session_transaction() as sess:
            self.assertEqual(sess.get('username'), 'superadmin')

    def test_account_requires_login(self):
        self.assertEqual(self.client.get('/account', follow_redirects=False).status_code, 302)

    def test_regular_user_account_shows_bridgesync_plugin_download(self):
        self.svc.create_user("reg", "pw", role="user")
        self.client.post('/login', data={'username': 'reg', 'password': 'pw'})

        resp = self.client.get('/account')

        self.assertEqual(resp.status_code, 200)
        self.assertIn(b'Connect a KOReader device', resp.data)
        self.assertIn(b'BridgeSync plugin', resp.data)
        self.assertIn(b'/api/kosync-plugin/download', resp.data)
        self.assertIn(b'/api/kosync-plugin/version', resp.data)
        self.assertEqual(self.client.get('/api/kosync-plugin/version').status_code, 200)
        self.assertEqual(self.client.get('/api/kosync-plugin/download').status_code, 200)

    def test_account_suggests_split_port_kosync_url(self):
        self.svc.create_user("reg", "pw", role="user")
        self.client.post('/login', data={'username': 'reg', 'password': 'pw'})

        with patch.dict(os.environ, {'KOSYNC_PORT': '5758'}):
            page = self.client.get('/account').get_data(as_text=True)

        self.assertIn("location.protocol === 'https:'", page)
        self.assertIn("? location.origin", page)
        self.assertIn("location.protocol + '//' + location.hostname + ':' + syncPort", page)
        self.assertIn('var syncPort = "5758"', page)
        self.assertIn("var splitPort = syncPort !== '' && syncPort !== '5757'", page)
        self.assertIn('KOSync listens on port 5758', page)

    def test_account_keeps_browser_port_when_split_port_mode_is_off(self):
        """Default install publishes 8080:5757, so the browser's own origin is the
        only address that reaches KOSync — never a hardcoded :5757."""
        self.svc.create_user("reg", "pw", role="user")
        self.client.post('/login', data={'username': 'reg', 'password': 'pw'})

        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('KOSYNC_PORT', None)
            page = self.client.get('/account').get_data(as_text=True)

        self.assertIn('var syncPort = ""', page)
        self.assertNotIn('var syncPort = "5757"', page)
        self.assertIn("var splitPort = syncPort !== '' && syncPort !== '5757'", page)
        self.assertIn("(location.protocol === 'https:' || !splitPort)", page)
        self.assertNotIn('KOSync listens on port', page)

    def test_account_keeps_browser_port_when_kosync_port_is_the_main_port(self):
        """KOSYNC_PORT=5757 does not start the split-port listener, so the
        suggestion must stay on the browser's origin."""
        self.svc.create_user("reg", "pw", role="user")
        self.client.post('/login', data={'username': 'reg', 'password': 'pw'})

        with patch.dict(os.environ, {'KOSYNC_PORT': '5757'}):
            page = self.client.get('/account').get_data(as_text=True)

        self.assertIn('var syncPort = "5757"', page)
        self.assertIn("var splitPort = syncPort !== '' && syncPort !== '5757'", page)
        self.assertNotIn('KOSync listens on port', page)

    def test_account_warns_and_blocks_copy_for_loopback_url(self):
        self.svc.create_user("reg", "pw", role="user")
        self.client.post('/login', data={'username': 'reg', 'password': 'pw'})

        page = self.client.get('/account').get_data(as_text=True)

        self.assertIn("host === 'localhost' || host === '127.0.0.1' || host === '::1'", page)
        self.assertIn('points back to the KOReader device itself', page)
        self.assertIn('showCopyResult(btn, "Replace host")', page)

    def test_account_copy_reports_real_result_and_has_http_fallback(self):
        self.svc.create_user("reg", "pw", role="user")
        self.client.post('/login', data={'username': 'reg', 'password': 'pw'})

        page = self.client.get('/account').get_data(as_text=True)

        self.assertIn("navigator.clipboard.writeText(input.value)", page)
        self.assertIn("Promise.resolve(document.execCommand('copy'))", page)
        # The labels come from {{ _('...')|tojson }}, so they render double-quoted.
        self.assertIn('ok === false ? "Copy failed" : "Copied"', page)
        self.assertIn(".catch(function ()", page)
        self.assertIn('showCopyResult(btn, "Copy failed")', page)

    def test_regular_user_account_links_to_self_service_integrations(self):
        self.svc.create_user("alice", "pw", role="user")
        self.client.post('/login', data={'username': 'alice', 'password': 'pw'})

        resp = self.client.get('/account')

        self.assertEqual(resp.status_code, 200)
        self.assertIn(b'My Integrations', resp.data)
        self.assertIn(b'/account/integrations', resp.data)

    def test_regular_user_integrations_page_shows_bookfusion_link(self):
        self.svc.create_user("alice", "pw", role="user")
        self.client.post('/login', data={'username': 'alice', 'password': 'pw'})

        resp = self.client.get('/account/integrations')

        self.assertEqual(resp.status_code, 200)
        self.assertIn(b'My Integrations', resp.data)
        self.assertIn(b'BookFusion', resp.data)
        self.assertIn(b'/api/bookfusion/device/start', resp.data)
        self.assertIn(b'/api/account/test-connection/', resp.data)
        self.assertIn(b'class="toggle-switch"', resp.data)
        self.assertIn(b'name="BOOKFUSION_ENABLED"', resp.data)
        self.assertIn(b'class="group-body collapsed"', resp.data)

    def test_regular_user_can_save_own_integrations(self):
        alice = self.svc.create_user("alice", "pw", role="user")
        self.client.post('/login', data={'username': 'alice', 'password': 'pw'})
        self.svc.set_user_credential(alice.id, 'BOOKFUSION_ACCESS_TOKEN', 'existing-token')

        resp = self.client.post('/account/integrations', data={
            'BOOKFUSION_ENABLED': 'on',
            'BOOKFUSION_ANNOTATION_SYNC': 'on',
            'KOSYNC_ENABLED': 'on',
            'KOSYNC_AUTH_METHOD': 'basic',
            'KOSYNC_USER': 'alice-ko',
            'KOSYNC_KEY': '',
        })

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self.svc.get_user_credential(alice.id, 'BOOKFUSION_ENABLED'), 'true')
        self.assertEqual(self.svc.get_user_credential(alice.id, 'BOOKFUSION_ANNOTATION_SYNC'), 'true')
        self.assertEqual(self.svc.get_user_credential(alice.id, 'BOOKFUSION_ACCESS_TOKEN'), 'existing-token')
        self.assertEqual(self.svc.get_user_credential(alice.id, 'KOSYNC_ENABLED'), 'true')
        self.assertEqual(self.svc.get_user_credential(alice.id, 'KOSYNC_AUTH_METHOD'), 'basic')
        self.assertEqual(self.svc.get_user_credential(alice.id, 'KOSYNC_USER'), 'alice-ko')
        self.mock_container.mock_user_client_registry.invalidate.assert_called_with(alice.id)

    def test_bookorbit_reset_preference_is_reader_owned_across_interfaces(self):
        from lxml import html

        alice = self.svc.create_user("alice-reset", "pw", role="user")
        bob = self.svc.create_user("bob-reset", "pw", role="user")
        admin = self.svc.get_user_by_username("admin")
        key = "BOOKORBIT_RESET_MODE"
        self.svc.set_user_credential(admin.id, key, "state")
        self.svc.set_user_credentials(alice.id, {
            "BOOKORBIT_ENABLED": "true", "BOOKORBIT_API_KEY": "alice-token",
            "BOOKORBIT_USER": "alice-orbit", "KOREADER_STATUS_SYNC_ENABLED": "false",
        })
        self.client.post('/login', data={'username': alice.username, 'password': 'pw'})

        def selected():
            page = self.client.get('/account/integrations')
            self.assertEqual(page.status_code, 200)
            return html.fromstring(page.data).xpath(
                '//select[@name="BOOKORBIT_RESET_MODE"]/option[@selected]/@value')

        with patch.dict(os.environ, {"BOOKORBIT_RESET_MODE": "state", "BOOKORBIT_ENABLED": "true"}):
            self.assertEqual(selected(), ["progress"])
            before = self.svc.get_user_credentials(alice.id)
            self.assertEqual(self.client.post('/account/integrations', data={key: "state"}).status_code, 200)
            self.assertEqual(self.svc.get_user_credentials(alice.id), dict(before, **{key: "state"}))
            for mode, new_choice in (("classic", "progress"), ("new", "state")):
                self.svc.set_user_credential(alice.id, "UI_MODE", mode)
                page = html.fromstring(self.client.get('/account/integrations').data)
                form = page.xpath('//form[.//select[@name="BOOKORBIT_RESET_MODE"]]')[0]
                form.fields[key] = new_choice
                from werkzeug.datastructures import MultiDict
                response = self.client.post('/account/integrations', data=MultiDict(form.form_values()))
                self.assertEqual(response.status_code, 200)
                self.assertEqual(selected(), [new_choice])
                for existing_key, value in before.items():
                    if existing_key != "UI_MODE":
                        self.assertEqual(self.svc.get_user_credential(alice.id, existing_key), value)
            # Older or hidden forms that omit this field cannot erase it.
            self.client.post('/account/integrations', data={"BOOKORBIT_USER": "alice-new"})
            self.assertEqual(self.svc.get_user_credential(alice.id, key), "state")
            self.assertEqual(self.svc.get_user_credential(alice.id, "BOOKORBIT_API_KEY"), "alice-token")
            self.client.post('/logout')
            self.client.post('/login', data={'username': bob.username, 'password': 'pw'})
            self.assertEqual(selected(), ["progress"])
            self.client.post('/account/integrations', data={key: "invalid"})
            self.assertEqual(selected(), ["progress"])
            self.assertEqual(self.svc.get_user_credential(alice.id, key), "state")
            self.client.post('/logout')
            self._login()
            self.assertNotIn(b'name="BOOKORBIT_RESET_MODE"', self.client.get(self._ipath(bob.id)).data)
            self.assertEqual(self.client.post(self._ipath(bob.id), data={key: "state"}).status_code, 400)
            self.assertEqual(self.svc.get_user_credential(bob.id, key), "progress")

    def test_bookorbit_reset_route_rechecks_preference_and_reports_failure(self):
        from src.sync_manager import SyncManager
        from src.sync_clients.sync_client_interface import SyncResult

        alice = self.svc.create_user("alice-reset", "pw", role="user")
        bob = self.svc.create_user("bob-reset", "pw", role="user")
        self.svc.save_book(Book(abs_id="shared-reset", abs_title="Shared", ebook_filename="s.epub",
                                ebook_source="BookOrbit", status="active", user_id=alice.id))
        self.svc.link_user_book(bob.id, "shared-reset")
        clients = {}
        for reader, entry in ((alice, 123), (bob, 456)):
            client = MagicMock()
            client.is_configured.return_value = True
            client.get_supported_sync_types.return_value = {"audiobook", "ebook"}
            client.supports_book.return_value = True
            client.resolve_bookorbit_book_id.return_value = entry
            client.update_progress.return_value = SyncResult(success=True, location=0.0)
            client.client.reset_reading_state.return_value = False
            clients[reader.id] = client
        self.mock_container.mock_user_client_registry.get_clients.side_effect = (
            lambda uid: SimpleNamespace(sync_clients={"BookOrbit": clients[uid]}))
        manager = SyncManager(
            abs_client=MagicMock(), booklore_client=MagicMock(), transcriber=MagicMock(),
            ebook_parser=MagicMock(), database_service=self.svc, sync_clients={},
            data_dir=Path(self.tmp), books_dir=Path(self.tmp) / "books")
        self.mock_container.mock_sync_manager.clear_progress.side_effect = manager.clear_progress
        self.mock_container.mock_sync_manager.bookorbit_reset_applies.side_effect = manager.bookorbit_reset_applies
        self.client.post('/login', data={'username': alice.username, 'password': 'pw'})
        preview = '/api/books/shared-reset/reset-preview'
        reset = '/clear-progress/shared-reset'
        key = "BOOKORBIT_RESET_MODE"
        alice_client, bob_client = clients[alice.id], clients[bob.id]
        response = self.client.get(preview)
        self.assertEqual(response.get_json(), {"mode": "progress", "bookorbit_linked": True})
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        alice_client.update_progress.assert_not_called()

        # A changed setting or a forged confirmation cannot cause any writes.
        self.svc.set_user_credential(alice.id, key, "state")
        self.assertEqual(self.client.post(reset, data={"confirmed_bookorbit_mode": "progress"}).status_code, 302)
        self.assertEqual(self.client.post(reset).status_code, 302)
        self.svc.set_user_credential(alice.id, key, "progress")
        self.assertEqual(self.client.post(reset, data={"confirmed_bookorbit_mode": "state"}).status_code, 302)
        alice_client.update_progress.assert_not_called()
        alice_client.client.reset_reading_state.assert_not_called()

        self.svc.set_user_credential(alice.id, key, "state")
        self.assertEqual(self.client.get(preview).get_json(), {"mode": "state", "bookorbit_linked": True})
        self.assertEqual(self.client.post(reset, data={"confirmed_bookorbit_mode": "state"}).status_code, 302)
        alice_client.update_progress.assert_called_once()
        alice_client.client.reset_reading_state.assert_called_once_with("123")
        with self.client.session_transaction() as sess:
            self.assertTrue(any("reading history may remain" in message
                                for _, message in sess.get("_flashes", [])))
        self.client.post('/logout')
        self.client.post('/login', data={'username': bob.username, 'password': 'pw'})
        self.assertEqual(self.client.get(preview).get_json(), {"mode": "progress", "bookorbit_linked": True})
        # An arbitrary reset-mode request field is not an override.
        self.assertEqual(self.client.post(reset, data={"BOOKORBIT_RESET_MODE": "state",
                                                     "confirmed_bookorbit_mode": "progress"}).status_code, 302)
        bob_client.update_progress.assert_called_once()
        bob_client.client.reset_reading_state.assert_not_called()

        # A linked but disabled BookOrbit must be reported, not silently
        # treated as a successful native reset.
        self.svc.set_user_credential(bob.id, key, "state")
        self.svc.set_user_bookorbit_link(bob.id, "shared-reset", ebook_id="456")
        bob_client.is_configured.return_value = False
        other_client = MagicMock()
        other_client.is_configured.return_value = True
        other_client.get_supported_sync_types.return_value = {"audiobook", "ebook"}
        other_client.supports_book.return_value = True
        other_client.update_progress.return_value = SyncResult(success=True, location=0.0)
        self.mock_container.mock_user_client_registry.get_clients.side_effect = (
            lambda uid: SimpleNamespace(sync_clients={
                "BookOrbit": clients[uid], "KoSync": other_client}))
        self.assertEqual(self.client.post(reset, data={"confirmed_bookorbit_mode": "state"}).status_code, 302)
        bob_client.update_progress.assert_called_once()
        bob_client.client.reset_reading_state.assert_not_called()
        other_client.update_progress.assert_called_once()
        with self.client.session_transaction() as sess:
            self.assertTrue(any("BookOrbit was skipped" in message
                                for _, message in sess.get("_flashes", [])))

    def _assert_shared_bookorbit_reset_is_reader_scoped(self, audio: bool) -> None:
        from src.sync_manager import SyncManager
        from src.sync_clients.bookorbit_audio_sync_client import BookOrbitAudioSyncClient
        from src.sync_clients.bookorbit_sync_client import BookOrbitSyncClient
        from src.sync_clients.sync_client_interface import SyncResult

        owner = self.svc.create_user("linked-reader", "pw", role="user")
        reader = self.svc.create_user("unlinked-reader", "pw", role="user")
        book_id = "shared-bookorbit"
        entry_id = "123"
        if audio:
            fields = dict(audio_source="BookOrbit", audio_source_id=entry_id,
                          sync_mode="audiobook_only")
            link = {"audio_id": entry_id}
            resolver = self.svc.resolve_bookorbit_audio_id
            client_type = BookOrbitAudioSyncClient
            client_name = "BookOrbitAudio"
        else:
            fields = dict(ebook_source="BookOrbit", ebook_source_id=entry_id,
                          ebook_filename="shared.epub", sync_mode="ebook_only")
            link = {"ebook_id": entry_id}
            resolver = self.svc.resolve_bookorbit_ebook_id
            client_type = BookOrbitSyncClient
            client_name = "BookOrbit"
        self.svc.save_book(Book(abs_id=book_id, abs_title="Shared", user_id=owner.id, **fields))
        self.svc.link_user_book(reader.id, book_id)
        self.svc.set_user_bookorbit_link(owner.id, book_id, **link)
        book = self.svc.get_book(book_id)
        self.assertEqual(resolver(owner.id, book), entry_id)
        self.assertIsNone(resolver(reader.id, book))

        bundles = {}
        for user in (owner, reader):
            api = MagicMock()
            api.is_configured.return_value = user.id == reader.id
            bookorbit = client_type(api, MagicMock(), database_service=self.svc, user_id=user.id)
            kosync = MagicMock()
            kosync.is_configured.return_value = True
            kosync.supports_book.return_value = True
            kosync.get_supported_sync_types.return_value = {"audiobook", "ebook"}
            kosync.update_progress.return_value = SyncResult(success=True, location=0.0)
            bundles[user.id] = {client_name: bookorbit, "KoSync": kosync}
        self.mock_container.mock_user_client_registry.get_clients.side_effect = (
            lambda uid: SimpleNamespace(sync_clients=bundles[uid]))
        manager = SyncManager(
            abs_client=MagicMock(), booklore_client=MagicMock(), transcriber=MagicMock(),
            ebook_parser=MagicMock(), database_service=self.svc, sync_clients={},
            data_dir=Path(self.tmp), books_dir=Path(self.tmp) / "books")
        self.mock_container.mock_sync_manager.clear_progress.side_effect = manager.clear_progress
        key = "BOOKORBIT_RESET_MODE"
        reset = f"/clear-progress/{book_id}"
        self.client.post('/login', data={'username': reader.username, 'password': 'pw'})
        reader_client = bundles[reader.id][client_name]
        self.assertFalse(reader_client.supports_book(book))
        for saved, confirmed in (("state", "progress"), ("progress", "state"),
                                 ("state", "state"), ("progress", "progress")):
            with self.subTest(saved=saved, confirmed=confirmed):
                self.svc.set_user_credential(reader.id, key, saved)
                kosync = bundles[reader.id]["KoSync"]
                kosync.update_progress.reset_mock()
                with self.client.session_transaction() as sess:
                    sess.pop("_flashes", None)
                self.assertEqual(self.client.post(
                    reset, data={"confirmed_bookorbit_mode": confirmed}).status_code, 302)
                with self.client.session_transaction() as sess:
                    self.assertFalse(sess.get("_flashes"), sess.get("_flashes"))
                kosync.update_progress.assert_called_once()
                self.assertEqual(kosync.update_progress.call_args.args[1].locator_result.percentage, 0.0)
                reader_client.client.reset_reading_state.assert_not_called()
                bundles[owner.id]["KoSync"].update_progress.assert_not_called()
                bundles[owner.id][client_name].client.reset_reading_state.assert_not_called()

        # The actual linked reader still receives the skipped-state warning,
        # and their KoSync reset succeeds, with BookOrbit disabled.
        self.client.post('/logout')
        self.client.post('/login', data={'username': owner.username, 'password': 'pw'})
        self.svc.set_user_credential(owner.id, key, "state")
        owner_client = bundles[owner.id][client_name]
        self.assertTrue(owner_client.supports_book(book))
        self.assertFalse(owner_client.is_configured())
        owner_kosync = bundles[owner.id]["KoSync"]
        with self.client.session_transaction() as sess:
            sess.pop("_flashes", None)
        self.assertEqual(self.client.post(
            reset, data={"confirmed_bookorbit_mode": "progress"}).status_code, 302)
        owner_kosync.update_progress.assert_not_called()
        with self.client.session_transaction() as sess:
            self.assertTrue(any("reset preference changed" in message
                                for _, message in sess.pop("_flashes", [])))
        self.assertEqual(self.client.post(
            reset, data={"confirmed_bookorbit_mode": "state"}).status_code, 302)
        owner_kosync.update_progress.assert_called_once()
        owner_client.client.reset_reading_state.assert_not_called()
        with self.client.session_transaction() as sess:
            self.assertTrue(any("BookOrbit was skipped" in message
                                for _, message in sess.get("_flashes", [])))

    def test_shared_bookorbit_ebook_reset_is_reader_scoped(self):
        self._assert_shared_bookorbit_reset_is_reader_scoped(audio=False)

    def test_shared_bookorbit_audiobook_reset_is_reader_scoped(self):
        self._assert_shared_bookorbit_reset_is_reader_scoped(audio=True)

    def test_bookorbit_clear_state_refuses_global_client_fallback(self):
        admin = self.svc.get_user_by_username('admin')
        self.svc.save_book(Book(abs_id='admin-reset', abs_title='Admin Book',
                                ebook_source='BookOrbit', status='active', user_id=admin.id))
        self.svc.set_user_credential(admin.id, 'BOOKORBIT_RESET_MODE', 'state')
        self._login()
        self.mock_container.mock_user_client_registry.get_clients.side_effect = RuntimeError('unavailable')
        from src.sync_manager import SyncManager
        from src.sync_clients.sync_client_interface import SyncResult
        client = MagicMock()
        client.is_configured.return_value = True
        client.get_supported_sync_types.return_value = {"audiobook", "ebook"}
        client.supports_book.return_value = True
        client.update_progress.return_value = SyncResult(success=True, location=0.0)
        self.mock_container.sync_clients = MagicMock(return_value={"BookOrbit": client})
        manager = SyncManager(
            abs_client=MagicMock(), booklore_client=MagicMock(), transcriber=MagicMock(),
            ebook_parser=MagicMock(), database_service=self.svc, sync_clients={},
            data_dir=Path(self.tmp), books_dir=Path(self.tmp) / "books")
        self.mock_container.mock_sync_manager.clear_progress.side_effect = manager.clear_progress
        with patch.object(self.svc, 'delete_states_for_book') as delete:
            response = self.client.post('/clear-progress/admin-reset',
                                        data={'confirmed_bookorbit_mode': 'state'})
            self.assertEqual(response.status_code, 302)
            delete.assert_not_called()
        client.update_progress.assert_not_called()
        client.client.reset_reading_state.assert_not_called()
        with self.client.session_transaction() as sess:
            self.assertTrue(any('No reset was performed' in message
                                for _, message in sess.get('_flashes', [])))

        # The same fallback must not block an unrelated Kavita reset.
        self.svc.save_book(Book(abs_id='kavita-reset', abs_title='Kavita Book',
                                ebook_source='Kavita', sync_mode='ebook_only',
                                status='active', user_id=admin.id))
        client.supports_book.return_value = False
        kavita = MagicMock()
        kavita.is_configured.return_value = True
        kavita.get_supported_sync_types.return_value = {"ebook"}
        kavita.supports_book.return_value = True
        kavita.update_progress.return_value = SyncResult(success=True, location=0.0)
        self.mock_container.sync_clients.return_value = {"BookOrbit": client, "Kavita": kavita}
        response = self.client.post('/clear-progress/kavita-reset',
                                    data={'confirmed_bookorbit_mode': 'state'})
        self.assertEqual(response.status_code, 302)
        kavita.update_progress.assert_called_once()
        client.client.reset_reading_state.assert_not_called()

    def test_library_filter_form_rejects_invalid_ids_without_saving_any_field(self):
        alice = self.svc.create_user("alice-library-filter", "pw", role="user")
        self.svc.set_user_credential(alice.id, "BOOKORBIT_LIBRARY_ID", "3")
        self.client.post('/login', data={'username': alice.username, 'password': 'pw'})
        for invalid in ("Crafts", "3;4", "3 4", "0", "-1", "3,,4", "3, bad"):
            with self.subTest(invalid=invalid):
                response = self.client.post('/account/integrations', data={
                    'BOOKORBIT_LIBRARY_ID': invalid, 'KOSYNC_USER': 'should-not-save'})
                self.assertEqual(response.status_code, 400)
                self.assertIn(b'must be positive integers', response.data)
                self.assertEqual(self.svc.get_user_credential(alice.id, 'BOOKORBIT_LIBRARY_ID'), '3')
                self.assertIsNone(self.svc.get_user_credential(alice.id, 'KOSYNC_USER'))
        self.client.get('/logout')
        self._login()
        response = self.client.post(f'/admin/users/{alice.id}/integrations',
                                    data={'BOOKORBIT_LIBRARY_ID': 'not-an-id',
                                          'KOSYNC_USER': 'must-not-save'})
        self.assertEqual(response.status_code, 400)
        self.assertIn(b'must be positive integers', response.data)
        self.assertEqual(self.svc.get_user_credential(alice.id, 'BOOKORBIT_LIBRARY_ID'), '3')
        self.assertIsNone(self.svc.get_user_credential(alice.id, 'KOSYNC_USER'))

    def test_reader_and_admin_can_clear_reader_library_filter(self):
        alice = self.svc.create_user("alice-filter-clear", "pw", role="user")
        self.svc.set_user_credential(alice.id, "BOOKORBIT_LIBRARY_ID", "3")
        self.client.post('/login', data={'username': alice.username, 'password': 'pw'})
        self.assertEqual(self.client.post('/account/integrations',
                                          data={'BOOKORBIT_LIBRARY_ID': ''}).status_code, 200)
        self.assertEqual(self.svc.get_user_credential(alice.id, 'BOOKORBIT_LIBRARY_ID'), '')
        self.svc.set_user_credential(alice.id, "BOOKORBIT_LIBRARY_ID", "7")
        self.client.get('/logout')
        self._login()
        self.assertEqual(self.client.post(f'/admin/users/{alice.id}/integrations',
                                          data={'BOOKORBIT_LIBRARY_ID': ''}).status_code, 200)
        self.assertEqual(self.svc.get_user_credential(alice.id, 'BOOKORBIT_LIBRARY_ID'), '')

    def test_bookorbit_library_picker_uses_target_reader_only_and_returns_400_when_unconfigured(self):
        alice = self.svc.create_user("alice-filter-picker", "pw", role="user")
        admin = self.svc.get_user_by_username('admin')
        self.svc.set_user_credential(admin.id, 'BOOKORBIT_API_KEY', 'admin-secret')
        self.svc.set_user_credential(alice.id, 'BOOKORBIT_API_KEY', 'alice-secret')
        self.client.post('/login', data={'username': alice.username, 'password': 'pw'})
        with patch.dict(os.environ, {'BOOKORBIT_API_KEY': 'admin-secret'}),              patch('src.api.bookorbit_client.BookOrbitClient') as factory:
            factory.return_value.is_configured.return_value = True
            factory.return_value.get_libraries.return_value = [{'id': 3, 'name': 'Reading'}]
            result = self.client.post('/api/account/bookorbit-libraries', json={})
            self.assertEqual(result.status_code, 200)
            self.assertEqual(result.get_json(), [{'id': 3, 'name': 'Reading'}])
            creds = factory.call_args.kwargs['credentials']
            self.assertEqual(creds['BOOKORBIT_API_KEY'], 'alice-secret')
            self.assertFalse(creds['__allow_global_fallback__'])
            factory.return_value.is_configured.return_value = False
            self.assertEqual(self.client.post('/api/account/bookorbit-libraries',
                                              json={}).status_code, 400)
            # A regular reader cannot reach the administrator's picker.
            self.assertEqual(self.client.post(
                f'/api/admin/users/{alice.id}/bookorbit-libraries', json={}).status_code, 403)
        self.client.get('/logout')
        self._login()
        with patch('src.api.bookorbit_client.BookOrbitClient') as factory:
            factory.return_value.is_configured.return_value = True
            factory.return_value.get_libraries.return_value = [{'id': 7, 'name': 'Request library'}]
            result = self.client.post(f'/api/admin/users/{alice.id}/bookorbit-libraries',
                                      json={'BOOKORBIT_API_KEY': 'unsaved-alice-secret'})
            self.assertEqual(result.status_code, 200)
            self.assertEqual(result.get_json(), [{'id': 7, 'name': 'Request library'}])
            creds = factory.call_args.kwargs['credentials']
            self.assertEqual(creds['BOOKORBIT_API_KEY'], 'unsaved-alice-secret')
            self.assertFalse(creds['__allow_global_fallback__'])
            factory.return_value.is_configured.return_value = False
            self.assertEqual(self.client.post(
                f'/api/admin/users/{alice.id}/bookorbit-libraries', json={}).status_code, 400)

    def test_shelfmark_audio_destination_is_reader_scoped_and_blank_clears(self):
        alice = self.svc.create_user("alice-scan", "pw", role="user")
        bob = self.svc.create_user("bob-scan", "pw", role="user")
        self.client.post('/login', data={'username': 'alice-scan', 'password': 'pw'})
        with patch('src.web.account_helpers._reader_scan_libraries',
                   return_value=([{'id': '7', 'name': 'Audiobooks'}], None)) as lookup:
            response = self.client.post('/account/integrations', data={
                'SHELFMARK_AUDIOBOOK_LIBRARY_ID': '7',
            })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.svc.get_user_credential(alice.id, 'SHELFMARK_AUDIOBOOK_LIBRARY_ID'), '7')
        self.assertNotEqual(self.svc.get_user_credential(bob.id, 'SHELFMARK_AUDIOBOOK_LIBRARY_ID'), '7')
        self.assertEqual(lookup.call_count, 1)
        response = self.client.post('/account/integrations', data={'SHELFMARK_AUDIOBOOK_LIBRARY_ID': ''})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.svc.get_user_credential(alice.id, 'SHELFMARK_AUDIOBOOK_LIBRARY_ID'), '')

    def test_shelfmark_scan_target_refuses_invalid_or_inaccessible_library(self):
        alice = self.svc.create_user("alice-scan-deny", "pw", role="user")
        self.client.post('/login', data={'username': 'alice-scan-deny', 'password': 'pw'})
        bad = self.client.post('/account/integrations', data={
            'SHELFMARK_AUDIOBOOK_LIBRARY_ID': '../7',
        })
        self.assertEqual(bad.status_code, 400)
        with patch('src.web.account_helpers._reader_scan_libraries',
                   return_value=([], 'This BookOrbit account needs Manage libraries.')):
            denied = self.client.post('/account/integrations', data={
                'SHELFMARK_AUDIOBOOK_LIBRARY_ID': '7',
            })
        self.assertEqual(denied.status_code, 400)
        self.assertIsNone(self.svc.get_user_credential(alice.id, 'SHELFMARK_AUDIOBOOK_LIBRARY_ID'))

    def test_unrelated_edit_does_not_recheck_an_unchanged_audio_destination(self):
        alice = self.svc.create_user("alice-scan-keep", "pw", role="user")
        self.client.post('/login', data={'username': 'alice-scan-keep', 'password': 'pw'})
        self.svc.set_user_credential(alice.id, 'SHELFMARK_AUDIOBOOK_LIBRARY_ID', '7')
        with patch('src.web.account_helpers._reader_scan_libraries',
                   return_value=([], 'BookOrbit is unreachable.')) as lookup:
            response = self.client.post('/account/integrations', data={
                'SHELFMARK_AUDIOBOOK_LIBRARY_ID': '7', 'KOSYNC_USER': 'alice-ko',
            })
        self.assertEqual(response.status_code, 200)
        lookup.assert_not_called()
        self.assertEqual(self.svc.get_user_credential(alice.id, 'KOSYNC_USER'), 'alice-ko')

    def test_refused_integrations_save_shows_the_form_not_raw_json(self):
        self.svc.create_user("alice-scan-page", "pw", role="user")
        self.client.post('/login', data={'username': 'alice-scan-page', 'password': 'pw'})
        page = self.client.post('/account/integrations', data={'SHELFMARK_AUDIOBOOK_LIBRARY_ID': '../7'})
        self.assertEqual(page.status_code, 400)
        self.assertIn('text/html', page.content_type)
        self.assertIn(b'positive BookOrbit library ID', page.data)
        self.assertIn(b'flash-message error', page.data)
        api = self.client.post('/account/integrations', data={'SHELFMARK_AUDIOBOOK_LIBRARY_ID': '../7'},
                               headers={'Accept': 'application/json'})
        self.assertEqual(api.status_code, 400)
        self.assertIn('positive BookOrbit library ID', api.get_json()['error'])

    def test_shelfmark_scan_picker_reads_only_own_libraries(self):
        alice = self.svc.create_user("alice-scan-picker", "pw", role="user")
        self.client.post('/login', data={'username': 'alice-scan-picker', 'password': 'pw'})
        with patch('src.web_server._reader_scan_libraries',
                   return_value=([{'id': '7', 'name': 'Audiobooks'}], None)) as lookup:
            response = self.client.post('/api/account/bookorbit-scan-libraries', json={
                'BOOKORBIT_API_KEY': 'test-only', 'SHELFMARK_AUDIOBOOK_LIBRARY_ID': '7',
            })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), [{'id': '7', 'name': 'Audiobooks'}])
        self.assertEqual(lookup.call_args.args[0].id, alice.id)

    def test_regular_user_links_bookfusion_book_to_own_mapping(self):
        alice = self.svc.create_user("alice-bf", "pw", role="user")
        bob = self.svc.create_user("bob-bf", "pw", role="user")
        self.svc.save_book(Book(
            abs_id="shared-book",
            abs_title="Shared Book",
            status="active",
            duration=100,
            user_id=alice.id,
        ))
        self.svc.link_user_book(bob.id, "shared-book")

        bf_client = MagicMock()
        bf_client.is_configured.return_value = True
        bf_client.get_download_url.return_value = "https://bf.example/dl/ok"
        self.mock_container.mock_user_client_registry.get_clients.return_value.bookfusion_client = bf_client

        self.client.post('/login', data={'username': 'alice-bf', 'password': 'pw'})
        resp = self.client.post('/api/bookfusion/link/shared-book', json={
            "bookfusion_id": "bf-alice",
            "title": "Alice Copy",
        })

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self.svc.resolve_bookfusion_id(alice.id, self.svc.get_book("shared-book")), "bf-alice")
        self.assertIsNone(self.svc.resolve_bookfusion_id(bob.id, self.svc.get_book("shared-book")))

    def test_bookfusion_link_rejects_inaccessible_id(self):
        """Linking a BookFusion id that returns no download URL returns 400
        and does not overwrite an existing valid link (Six Wakes regression: id 8916607)."""
        alice = self.svc.create_user("alice-inacc", "pw", role="user")
        self.svc.save_book(Book(
            abs_id="bf-probe-book",
            abs_title="Probe Book",
            status="active",
            duration=100,
            user_id=alice.id,
        ))
        self.svc.set_user_bookfusion_link(
            alice.id, "bf-probe-book", "10812762",
            title="Existing Book", author="Author A",
        )

        bf_client = MagicMock()
        bf_client.is_configured.return_value = True
        bf_client.get_download_url.return_value = None
        self.mock_container.mock_user_client_registry.get_clients.return_value.bookfusion_client = bf_client

        self.client.post('/login', data={'username': 'alice-inacc', 'password': 'pw'})
        resp = self.client.post('/api/bookfusion/link/bf-probe-book', json={
            "bookfusion_id": "8916607",
            "title": "Inaccessible Book",
        })

        self.assertEqual(resp.status_code, 400)
        self.assertFalse(resp.get_json().get("success"))
        self.assertIn("not available", resp.get_json().get("error", "").lower())
        self.assertEqual(self.svc.resolve_bookfusion_id(alice.id, self.svc.get_book("bf-probe-book")), "10812762")

    def test_bookfusion_link_rejects_when_probe_raises(self):
        """If the existence probe raises, the link is not persisted."""
        alice = self.svc.create_user("alice-probe-err", "pw", role="user")
        self.svc.save_book(Book(
            abs_id="bf-probe-err-book",
            abs_title="Probe Error Book",
            status="active",
            duration=100,
            user_id=alice.id,
        ))

        bf_client = MagicMock()
        bf_client.is_configured.return_value = True
        bf_client.get_download_url.side_effect = ConnectionError("timeout")
        self.mock_container.mock_user_client_registry.get_clients.return_value.bookfusion_client = bf_client

        self.client.post('/login', data={'username': 'alice-probe-err', 'password': 'pw'})
        resp = self.client.post('/api/bookfusion/link/bf-probe-err-book', json={
            "bookfusion_id": "999999",
            "title": "Error Book",
        })

        self.assertEqual(resp.status_code, 400)
        self.assertFalse(resp.get_json().get("success"))
        self.assertIsNone(self.svc.resolve_bookfusion_id(alice.id, self.svc.get_book("bf-probe-err-book")))

    def test_bookfusion_link_persists_when_probe_succeeds(self):
        """Link succeeds and persists when the existence probe returns a URL."""
        alice = self.svc.create_user("alice-ok", "pw", role="user")
        self.svc.save_book(Book(
            abs_id="bf-ok-book",
            abs_title="OK Book",
            status="active",
            duration=100,
            user_id=alice.id,
        ))

        bf_client = MagicMock()
        bf_client.is_configured.return_value = True
        bf_client.get_download_url.return_value = "https://bf.example/dl/10812762"
        self.mock_container.mock_user_client_registry.get_clients.return_value.bookfusion_client = bf_client

        self.client.post('/login', data={'username': 'alice-ok', 'password': 'pw'})
        resp = self.client.post('/api/bookfusion/link/bf-ok-book', json={
            "bookfusion_id": "10812762",
            "title": "OK Book",
        })

        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.get_json().get("success"))
        self.assertEqual(self.svc.resolve_bookfusion_id(alice.id, self.svc.get_book("bf-ok-book")), "10812762")

    # --- admin-managed per-user integrations ---
    def _ipath(self, uid):
        return f'/admin/users/{uid}/integrations'

    def test_integrations_requires_login(self):
        u = self.svc.create_user('bob', 'pw', role='user')
        self.assertEqual(self.client.get(self._ipath(u.id), follow_redirects=False).status_code, 302)

    def test_integrations_admin_only(self):
        self.svc.create_user('reg', 'pw', role='user')
        target = self.svc.create_user('bob', 'pw', role='user')
        self.client.post('/login', data={'username': 'reg', 'password': 'pw'})
        self.assertEqual(self.client.get(self._ipath(target.id), follow_redirects=False).status_code, 403)

    def test_batch_match_redirects_to_search_tab_for_regular_users(self):
        self.svc.create_user('reg', 'pw', role='user')
        self.client.post('/login', data={'username': 'reg', 'password': 'pw'})
        resp = self.client.get('/batch-match', follow_redirects=False)
        self.assertEqual(resp.status_code, 302)
        self.assertIn('/suggestions?tab=search', resp.headers.get('Location', ''))
        self.assertEqual(self.client.get('/suggestions?tab=search', follow_redirects=False).status_code, 200)

    def test_batch_match_redirects_to_search_tab_for_admin(self):
        self._login()  # admin
        resp = self.client.get('/batch-match', follow_redirects=False)
        self.assertEqual(resp.status_code, 302)
        self.assertIn('/suggestions?tab=search', resp.headers.get('Location', ''))

    def test_user_library_lookup_is_admin_only(self):
        self.svc.create_user('reg', 'pw', role='user')
        target = self.svc.create_user('bob', 'pw', role='user')
        self.client.post('/login', data={'username': 'reg', 'password': 'pw'})
        for ep in ('abs-libraries', 'booklore-libraries'):
            resp = self.client.post(f'/api/admin/users/{target.id}/{ep}', json={})
            self.assertEqual(resp.status_code, 403)

    def test_user_abs_library_lookup_unconfigured_returns_400(self):
        target = self.svc.create_user('bob', 'pw', role='user')
        self._login()  # admin
        # The user has no ABS token -> per-user client is unconfigured.
        resp = self.client.post(f'/api/admin/users/{target.id}/abs-libraries', json={})
        self.assertEqual(resp.status_code, 400)
        self.assertIn('not configured', (resp.get_json() or {}).get('error', ''))

    def test_regular_user_integrations_page_warns_no_master_inheritance(self):
        target = self.svc.create_user('bob', 'pw', role='user')
        self._login()
        resp = self.client.get(self._ipath(target.id))
        self.assertEqual(resp.status_code, 200)
        self.assertIn(b'Regular users need explicit account credentials', resp.data)
        self.assertNotIn(b'inherit the master Settings', resp.data)
        self.assertIn(b'KOReader Collections', resp.data)
        self.assertIn(b'name="DEVICE_SYNC_COLLECTION_SOURCE"', resp.data)
        self.assertIn(b'value="hardcover"', resp.data)
        self.assertIn(b'name="DEVICE_SYNC_HARDCOVER_LIST_NAMES"', resp.data)
        self.assertIn(b'value="calibre"', resp.data)
        self.assertIn(b'name="DEVICE_SYNC_CALIBRE_COLUMNS"', resp.data)
        self.assertIn(b'name="DEVICE_SYNC_CALIBRE_COLLECTION_PREFIX"', resp.data)
        self.assertIn(b'class="toggle-switch"', resp.data)
        self.assertIn(b'data-source-select="DEVICE_SYNC_COLLECTION_SOURCE"', resp.data)

    def test_admin_saves_user_integrations_and_invalidates(self):
        fake_registry = MagicMock()
        self.mock_container.user_client_registry = MagicMock(return_value=fake_registry)
        target = self.svc.create_user('bob', 'pw', role='user')
        self._login()  # admin
        resp = self.client.post(self._ipath(target.id), data={
            'ABS_KEY': 'bob-abs-token',
            'ABS_LIBRARY_ID': 'bob-lib',
            'STORYTELLER_USER': 'bob',
            'STORYTELLER_PASSWORD': 'secretpw',
            'STORYTELLER_ENABLED': 'on',
            'DEVICE_SYNC_COLLECTION_SOURCE': 'hardcover',
            'DEVICE_SYNC_HARDCOVER_LISTS': 'selected',
            'DEVICE_SYNC_HARDCOVER_LIST_NAMES': 'Owned, Sci-Fi',
        })
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self.svc.get_user_credential(target.id, 'ABS_KEY'), 'bob-abs-token')
        self.assertEqual(self.svc.get_user_credential(target.id, 'ABS_LIBRARY_ID'), 'bob-lib')
        self.assertEqual(self.svc.get_user_credential(target.id, 'STORYTELLER_ENABLED'), 'true')
        self.assertEqual(self.svc.get_user_credential(target.id, 'KOSYNC_ENABLED'), 'false')
        self.assertEqual(self.svc.get_user_credential(target.id, 'DEVICE_SYNC_COLLECTION_SOURCE'), 'hardcover')
        self.assertEqual(self.svc.get_user_credential(target.id, 'DEVICE_SYNC_HARDCOVER_LISTS'), 'selected')
        self.assertEqual(self.svc.get_user_credential(target.id, 'DEVICE_SYNC_HARDCOVER_LIST_NAMES'), 'Owned, Sci-Fi')
        fake_registry.invalidate.assert_called_once_with(target.id)

    def test_secret_blank_keeps_existing(self):
        self.mock_container.user_client_registry = MagicMock(return_value=MagicMock())
        target = self.svc.create_user('bob', 'pw', role='user')
        self._login()
        self.svc.set_user_credential(target.id, 'ABS_KEY', 'original')
        self.client.post(self._ipath(target.id), data={'ABS_KEY': ''})
        self.assertEqual(self.svc.get_user_credential(target.id, 'ABS_KEY'), 'original')

    def test_text_blank_clears(self):
        self.mock_container.user_client_registry = MagicMock(return_value=MagicMock())
        target = self.svc.create_user('bob', 'pw', role='user')
        self._login()
        self.svc.set_user_credential(target.id, 'STORYTELLER_USER', 'olduser')
        self.client.post(self._ipath(target.id), data={'STORYTELLER_USER': ''})
        self.assertEqual(self.svc.get_user_credential(target.id, 'STORYTELLER_USER'), '')

    def test_primary_admin_can_clear_master_library_ids(self):
        """Blank library IDs remove the primary admin's master filters."""
        admin = self.svc.get_user_by_username('admin')
        for key in ('ABS_LIBRARY_ID', 'BOOKLORE_LIBRARY_ID', 'BOOKORBIT_LIBRARY_ID'):
            self.svc.set_user_credential(admin.id, key, '7')
            self.svc.set_setting(key, '7')
        self._login()

        with patch.dict(os.environ, {
            'ABS_LIBRARY_ID': '7',
            'BOOKLORE_LIBRARY_ID': '7',
            'BOOKORBIT_LIBRARY_ID': '7',
        }, clear=False):
            response = self.client.post(
                '/account/integrations',
                data={'ABS_LIBRARY_ID': '', 'BOOKLORE_LIBRARY_ID': '', 'BOOKORBIT_LIBRARY_ID': ''},
            )

            self.assertEqual(response.status_code, 200)
            for key in ('ABS_LIBRARY_ID', 'BOOKLORE_LIBRARY_ID', 'BOOKORBIT_LIBRARY_ID'):
                self.assertEqual(self.svc.get_user_credential(admin.id, key), '')
                self.assertEqual(self.svc.get_setting(key), '')
                self.assertEqual(os.environ[key], '')
            self.assertNotIn(b'inherits master: 7', response.data)

    @patch('src.web_server.requests.post')
    def test_user_integration_test_uses_saved_secret_when_form_blank(self, mock_post):
        target = self.svc.create_user('caitlin', 'pw', role='user')
        self.svc.set_user_credential(target.id, 'HARDCOVER_ENABLED', 'true')
        self.svc.set_user_credential(target.id, 'HARDCOVER_TOKEN', 'caitlin-token')
        mock_post.return_value = MagicMock(
            status_code=200,
            json=MagicMock(return_value={"data": {"me": [{"id": 7, "username": "caitlin"}]}}),
        )

        self._login()
        resp = self.client.post(
            f'/api/admin/users/{target.id}/test-connection/hardcover',
            json={'HARDCOVER_ENABLED': True, 'HARDCOVER_TOKEN': ''},
        )

        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.get_json()['ok'])
        self.assertEqual(mock_post.call_args.kwargs['headers']['Authorization'], 'Bearer caitlin-token')

    @patch('src.web_server.requests.post')
    def test_user_integration_test_regular_user_does_not_inherit_admin_secret(self, mock_post):
        target = self.svc.create_user('caitlin', 'pw', role='user')
        self.svc.set_user_credential(target.id, 'HARDCOVER_ENABLED', 'true')

        self._login()
        with patch.dict(os.environ, {'HARDCOVER_TOKEN': 'admin-token'}, clear=False):
            resp = self.client.post(
                f'/api/admin/users/{target.id}/test-connection/hardcover',
                json={'HARDCOVER_ENABLED': True, 'HARDCOVER_TOKEN': ''},
            )

        self.assertEqual(resp.status_code, 200)
        self.assertFalse(resp.get_json()['ok'])
        self.assertEqual(resp.get_json()['message'], 'Missing API token')
        mock_post.assert_not_called()

    @patch('src.web_server.requests.post')
    def test_settings_test_uses_admins_own_saved_account_584(self, mock_post):
        """#584: Settings > BookOrbit > Test posts only URL + enable flag; the
        login lives in the admin's own integrations, so it must be filled in."""
        admin = self.svc.get_user_by_username("admin")
        self.svc.set_user_credential(admin.id, 'BOOKORBIT_USER', 'admin-bo')
        self.svc.set_user_credential(admin.id, 'BOOKORBIT_PASSWORD', 'admin-pw')
        mock_post.return_value = MagicMock(status_code=200)

        self._login()
        resp = self.client.post('/api/test-connection/bookorbit', json={
            'BOOKORBIT_ENABLED': True,
            'BOOKORBIT_SERVER': 'http://bookorbit:3000',
        })

        self.assertEqual(resp.get_json(), {"ok": True, "message": "Authenticated successfully"})
        self.assertEqual(mock_post.call_args.args[0], 'http://bookorbit:3000/api/v1/auth/login')
        self.assertEqual(mock_post.call_args.kwargs['json'], {"username": "admin-bo", "password": "admin-pw"})

    # --- admin user management (Phase 6c) ---
    def test_admin_users_requires_admin(self):
        # a non-admin user is forbidden
        self.svc.create_user("reg", "pw", role="user")
        self.client.post('/login', data={'username': 'reg', 'password': 'pw'})
        self.assertEqual(self.client.get('/admin/users', follow_redirects=False).status_code, 403)

    def test_admin_can_view_and_create_users(self):
        self.mock_container.user_client_registry = MagicMock(return_value=MagicMock())
        self._login()
        self.assertEqual(self.client.get('/admin/users').status_code, 200)
        self.client.post('/admin/users', data={'action': 'create', 'username': 'newbie', 'password': 'pw', 'role': 'user'})
        created = self.svc.get_user_by_username('newbie')
        self.assertIsNotNone(created)
        self.assertEqual(created.role, 'user')

    def test_cannot_disable_last_admin(self):
        self.mock_container.user_client_registry = MagicMock(return_value=MagicMock())
        self._login()
        uid = self.svc.get_user_by_username('admin').id
        self.client.post('/admin/users', data={'action': 'toggle_active', 'user_id': str(uid)})
        self.assertTrue(self.svc.get_user(uid).active)  # still active

    def test_cannot_delete_self(self):
        self.mock_container.user_client_registry = MagicMock(return_value=MagicMock())
        self._login()
        uid = self.svc.get_user_by_username('admin').id
        self.client.post('/admin/users', data={'action': 'delete', 'user_id': str(uid)})
        self.assertIsNotNone(self.svc.get_user(uid))  # not deleted

    def test_admin_delete_user_purges_queue_and_prevents_id_reuse_inheritance(self):
        import src.web_server as web_server

        other = self.svc.create_user('queue-other', 'pw', role='user')
        target = self.svc.create_user('queue-target', 'pw', role='user')
        items = [
            {'bridge_key': 'legacy-missing', 'abs_id': 'legacy-missing'},
            {'bridge_key': 'legacy-null', 'abs_id': 'legacy-null', 'user_id': None},
            {'bridge_key': 'other', 'abs_id': 'other', 'user_id': other.id},
            {'bridge_key': 'target', 'abs_id': 'target', 'user_id': target.id},
        ]

        with patch.object(web_server, 'DATA_DIR', Path(self.tmp)):
            with web_server.MATCH_QUEUE_LOCK:
                web_server._write_match_queue_unlocked(items)

            self._login()
            response = self.client.post(
                '/admin/users', data={'action': 'delete', 'user_id': str(target.id)}
            )
            self.assertEqual(response.status_code, 200)
            self.assertIsNone(self.svc.get_user(target.id))

            queue_file = Path(self.tmp) / web_server.MATCH_QUEUE_FILE_NAME
            payload = json.loads(queue_file.read_text(encoding='utf-8'))
            self.assertEqual(
                [item['bridge_key'] for item in payload['items']],
                ['legacy-missing', 'legacy-null', 'other'],
            )

            replacement = self.svc.create_user('queue-replacement', 'pw', role='user')
            self.assertGreater(replacement.id, target.id)
            with patch.object(web_server, 'get_current_user_id', return_value=replacement.id):
                self.assertEqual(web_server._load_match_queue(), [])

    def test_second_admin_cannot_delete_primary_admin(self):
        self.mock_container.user_client_registry = MagicMock(return_value=MagicMock())
        self.svc.create_user('second-admin', 'pw', role='admin')
        primary = self.svc.get_user_by_username('admin')
        self.client.post('/login', data={'username': 'second-admin', 'password': 'pw'})
        resp = self.client.post('/admin/users', data={'action': 'delete', 'user_id': str(primary.id)})
        self.assertIsNotNone(self.svc.get_user(primary.id))
        self.assertIn(b'primary admin', resp.data)

    def test_deleting_user_retires_their_abs_socket_listener(self):
        import src.web_server as web_server

        self.mock_container.user_client_registry = MagicMock(return_value=MagicMock())
        target = self.svc.create_user('socket-target', 'pw', role='user')
        socket_manager = MagicMock()
        self._login()
        with patch.object(web_server, 'abs_socket_manager', socket_manager):
            self.client.post('/admin/users', data={'action': 'delete', 'user_id': str(target.id)})
        self.assertIsNone(self.svc.get_user(target.id))
        socket_manager.stop_user.assert_called_once_with(target.id)

    def test_deleting_user_removes_their_kindle_downloads(self):
        self.mock_container.user_client_registry = MagicMock(return_value=MagicMock())
        target = self.svc.create_user('kindle-target', 'pw', role='user')
        keep = self.svc.create_user('kindle-keep', 'pw', role='user')
        with tempfile.TemporaryDirectory() as data_dir, patch.dict(os.environ, {'DATA_DIR': data_dir}):
            for user in (target, keep):
                (Path(data_dir) / 'kindle' / str(user.id) / 'SERIAL').mkdir(parents=True)
            self._login()
            self.client.post('/admin/users', data={'action': 'delete', 'user_id': str(target.id)})
            self.assertIsNone(self.svc.get_user(target.id))
            self.assertFalse((Path(data_dir) / 'kindle' / str(target.id)).exists())
            self.assertTrue((Path(data_dir) / 'kindle' / str(keep.id) / 'SERIAL').is_dir())

    def test_admin_only_pages_forbidden_for_regular_users(self):
        self.svc.create_user("reg", "pw", role="user")
        self.client.post('/login', data={'username': 'reg', 'password': 'pw'})
        for path in ('/settings', '/logs'):
            self.assertEqual(self.client.get(path, follow_redirects=False).status_code, 403,
                             f"{path} should be admin-only")
        # but the home + Discover (pairs/ebook-only/search) are reachable
        self.assertNotEqual(self.client.get('/', follow_redirects=False).status_code, 403)
        self.assertNotEqual(self.client.get('/suggestions', follow_redirects=False).status_code, 403)
        self.assertNotEqual(self.client.get('/add-book', follow_redirects=False).status_code, 403)
        self.assertNotEqual(self.client.get('/api/suggestions/discovery', follow_redirects=False).status_code, 403)

    def test_regular_user_forbidden_from_global_maintenance_apis(self):
        self.svc.create_user("reg", "pw", role="user")
        self.client.post('/login', data={'username': 'reg', 'password': 'pw'})

        checks = [
            ("GET", "/api/kosync-documents"),
            ("POST", "/api/kosync-documents/hash-1/link"),
            ("POST", "/api/kosync-documents/hash-1/unlink"),
            ("DELETE", "/api/kosync-documents/hash-1"),
            ("POST", "/api/restart"),
            ("POST", "/api/test-connection/abs"),
            ("GET", "/api/booklore/libraries"),
            ("GET", "/api/booklore/shelves"),
            ("GET", "/api/watch-shelves"),
            ("GET", "/api/abs/libraries"),
            ("POST", "/api/booklore/refresh"),
            ("GET", "/api/alignments/llm-status"),
            ("POST", "/api/alignments/realign"),
        ]
        for method, path in checks:
            resp = self.client.open(path, method=method, json={} if method in ("POST", "DELETE") else None)
            self.assertEqual(resp.status_code, 403, f"{method} {path} should be admin-only")

    def test_test_connection_decorator_remains_admin_only_without_endpoint_guard(self):
        """The global connection tester keeps defense-in-depth authorization."""
        import src.web_server as web_server

        self.svc.create_user("reg", "pw", role="user")
        self.client.post('/login', data={'username': 'reg', 'password': 'pw'})
        was_csrf_enabled = self.app.config['CSRF_ENABLED']
        web_server._ADMIN_ONLY_ENDPOINTS.remove('test_connection')
        self.app.config['CSRF_ENABLED'] = False
        try:
            resp = self.client.post('/api/test-connection/abs', json={})
            self.assertEqual(resp.status_code, 403)
        finally:
            self.app.config['CSRF_ENABLED'] = was_csrf_enabled
            web_server._ADMIN_ONLY_ENDPOINTS.add('test_connection')

    def test_admin_can_reach_kosync_documents_api(self):
        self._login()
        resp = self.client.get('/api/kosync-documents')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["total"], 0)

    def test_regular_user_home_only_shows_their_books(self):
        admin = self.svc.get_user_by_username("admin")
        reg = self.svc.create_user("reg", "pw", role="user")
        self.svc.save_book(Book(abs_id="admin-book", abs_title="Admin Book", ebook_filename="a.epub", duration=100, user_id=admin.id))
        self.svc.save_book(Book(abs_id="reg-book", abs_title="Reg Book", ebook_filename="r.epub", duration=100, user_id=reg.id))
        self.svc.save_state(State(abs_id="admin-book", client_name="kosync", percentage=0.5, user_id=admin.id))
        self.svc.save_state(State(abs_id="reg-book", client_name="kosync", percentage=0.25, user_id=reg.id))

        self.client.post('/login', data={'username': 'reg', 'password': 'pw'})
        resp = self.client.get('/api/status')
        self.assertEqual(resp.status_code, 200)
        ids = [m["abs_id"] for m in resp.get_json()["mappings"]]
        self.assertEqual(ids, ["reg-book"])

    def test_regular_user_home_scopes_by_ownership_not_state(self):
        """Ownership — not a leftover per-user progress row — governs visibility."""
        admin = self.svc.get_user_by_username("admin")
        reg = self.svc.create_user("reg", "pw", role="user")
        self.svc.save_book(Book(abs_id="admin-book", abs_title="Admin Book", ebook_filename="a.epub", duration=100, user_id=admin.id))
        self.svc.save_book(Book(abs_id="reg-book", abs_title="Reg Book", ebook_filename="r.epub", duration=100, user_id=reg.id))
        # reg has a progress row for BOTH books but only owns reg-book.
        self.svc.save_state(State(abs_id="admin-book", client_name="kosync", percentage=0.5, user_id=reg.id))
        self.svc.save_state(State(abs_id="reg-book", client_name="kosync", percentage=0.25, user_id=reg.id))

        self.client.post('/login', data={'username': 'reg', 'password': 'pw'})
        resp = self.client.get('/api/status')
        self.assertEqual(resp.status_code, 200)
        ids = [m["abs_id"] for m in resp.get_json()["mappings"]]
        self.assertEqual(ids, ["reg-book"])

    def test_regular_user_home_shows_owned_processing_book_without_states(self):
        """A freshly matched (processing) book the user owns shows up even before
        any progress row exists — the prior 'matched but invisible' bug."""
        admin = self.svc.get_user_by_username("admin")
        reg = self.svc.create_user("reg", "pw", role="user")
        self.svc.save_book(Book(
            abs_id="processing-book",
            abs_title="Processing Book",
            ebook_filename="p.epub",
            status="processing",
            duration=100,
            user_id=reg.id,
        ))
        self.svc.save_book(Book(
            abs_id="other-processing-book",
            abs_title="Other Processing Book",
            ebook_filename="o.epub",
            status="processing",
            duration=100,
            user_id=admin.id,
        ))

        self.client.post('/login', data={'username': 'reg', 'password': 'pw'})
        resp = self.client.get('/api/status')
        self.assertEqual(resp.status_code, 200)
        ids = [m["abs_id"] for m in resp.get_json()["mappings"]]
        self.assertEqual(ids, ["processing-book"])
        self.assertEqual(resp.get_json()["mappings"][0]["status"], "processing")

    def test_admin_home_scoped_to_own_matches(self):
        """Admins are scoped to their own matches too (no operator-wide view)."""
        admin = self.svc.get_user_by_username("admin")
        reg = self.svc.create_user("reg", "pw", role="user")
        self.svc.save_book(Book(abs_id="admin-book", abs_title="Admin Book", ebook_filename="a.epub", duration=100, user_id=admin.id))
        self.svc.save_book(Book(abs_id="reg-book", abs_title="Reg Book", ebook_filename="r.epub", duration=100, user_id=reg.id))
        self.svc.save_state(State(abs_id="admin-book", client_name="kosync", percentage=0.5, user_id=admin.id))
        self.svc.save_state(State(abs_id="reg-book", client_name="kosync", percentage=0.25, user_id=reg.id))

        self._login()
        resp = self.client.get('/api/status')
        self.assertEqual(resp.status_code, 200)
        ids = {m["abs_id"] for m in resp.get_json()["mappings"]}
        self.assertEqual(ids, {"admin-book"})
        self.assertNotEqual(self.client.get('/match', follow_redirects=False).status_code, 403)

    def test_dashboard_integrations_use_logged_in_user_bundle(self):
        """Dashboard service rows should reflect the logged-in user's tracker
        credentials, not the admin/global tracker clients."""
        reg = self.svc.create_user("caitlin", "pw", role="user")
        self.svc.save_book(Book(
            abs_id="caitlin-book",
            abs_title="Caitlin Book",
            ebook_filename="c.epub",
            status="active",
            duration=100,
            user_id=reg.id,
        ))

        global_clients = {
            "Hardcover": MagicMock(is_configured=MagicMock(return_value=False)),
            "StoryGraph": MagicMock(is_configured=MagicMock(return_value=True)),
        }
        self.mock_container.mock_sync_clients.items.return_value = global_clients.items()

        user_clients = {
            "Hardcover": MagicMock(is_configured=MagicMock(return_value=True)),
            "StoryGraph": MagicMock(is_configured=MagicMock(return_value=False)),
        }
        registry = MagicMock()
        registry.get_clients.return_value = SimpleNamespace(sync_clients=user_clients)
        self.mock_container.user_client_registry = MagicMock(return_value=registry)

        self.client.post('/login', data={'username': 'caitlin', 'password': 'pw'})

        import src.web_server
        original_render = src.web_server.render_template
        mock_render = MagicMock(return_value="dashboard")
        src.web_server.render_template = mock_render
        try:
            resp = self.client.get('/')
        finally:
            src.web_server.render_template = original_render

        self.assertEqual(resp.status_code, 200)
        integrations = mock_render.call_args.kwargs["integrations"]
        self.assertTrue(integrations["hardcover"])
        self.assertFalse(integrations["storygraph"])
        registry.get_clients.assert_called_with(reg.id)

    def test_hardcover_resolve_uses_logged_in_user_bundle(self):
        reg = self.svc.create_user("caitlin", "pw", role="user")
        self.svc.save_book(Book(
            abs_id="caitlin-book",
            abs_title="Caitlin Book",
            ebook_filename="c.epub",
            status="active",
            duration=100,
            user_id=reg.id,
        ))

        hardcover_client = MagicMock()
        hardcover_client.is_configured.return_value = True
        hardcover_client.resolve_book_from_input.return_value = {
            "book_id": 123,
            "title": "Caitlin Book",
            "slug": "caitlin-book",
        }
        hardcover_client.get_book_editions.return_value = []
        hardcover_client.get_book_author.return_value = "Author"

        registry = MagicMock()
        registry.get_clients.return_value = SimpleNamespace(
            hardcover_client=hardcover_client,
            abs_client=MagicMock(),
        )
        self.mock_container.user_client_registry = MagicMock(return_value=registry)

        self.client.post('/login', data={'username': 'caitlin', 'password': 'pw'})
        resp = self.client.get('/api/hardcover/resolve?abs_id=caitlin-book&input=https://hardcover.app/books/123')

        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.get_json()["found"])
        registry.get_clients.assert_called_with(reg.id)
        hardcover_client.is_configured.assert_called()

    def test_storygraph_edition_page_is_reader_scoped_and_access_checked(self):
        reg = self.svc.create_user("sg-reader", "pw", role="user")
        admin = self.svc.get_user_by_username("admin")
        self.svc.save_book(Book(abs_id="sg-claimed", abs_title="Claimed",
                                ebook_filename="c.epub", status="active", user_id=reg.id))
        self.svc.save_book(Book(abs_id="sg-unclaimed", abs_title="Unclaimed",
                                ebook_filename="u.epub", status="active", user_id=admin.id))
        storygraph = MagicMock()
        storygraph.is_configured.return_value = True
        storygraph.get_book_editions_page.return_value = {
            "editions": [{"id": "edition-2"}], "has_more": False,
        }
        registry = MagicMock()
        registry.get_clients.return_value = SimpleNamespace(storygraph_client=storygraph)
        self.mock_container.user_client_registry = MagicMock(return_value=registry)
        self.client.post("/login", data={"username": "sg-reader", "password": "pw"})
        url = "/api/storygraph/editions?book_id=book-1&page=2&abs_id="
        self.assertEqual(self.client.get(url + "sg-unclaimed").status_code, 403)
        storygraph.get_book_editions_page.assert_not_called()
        response = self.client.get(url + "sg-claimed")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {"editions": [{"id": "edition-2"}], "has_more": False})
        registry.get_clients.assert_called_with(reg.id)
        storygraph.get_book_editions_page.assert_called_once_with("book-1", 2)
        storygraph.get_book_editions_page.return_value = None
        self.assertEqual(self.client.get(url + "sg-claimed").status_code, 502)
        self.assertEqual(self.client.get("/api/storygraph/editions?book_id=book-1&page=0&abs_id=sg-claimed").status_code, 400)
        self.assertEqual(self.client.get("/api/storygraph/editions?book_id=../x&page=2&abs_id=sg-claimed").status_code, 400)

    def test_regular_user_cannot_mutate_unclaimed_book_routes(self):
        admin = self.svc.get_user_by_username("admin")
        self.svc.save_book(Book(
            abs_id="admin-book",
            abs_title="Admin Book",
            ebook_filename="a.epub",
            kosync_doc_id="old-hash",
            storyteller_uuid="st-uuid",
            status="active",
            user_id=admin.id,
        ))
        reg = self.svc.create_user("reg", "pw", role="user")
        self.client.post('/login', data={'username': 'reg', 'password': 'pw'})

        with patch("src.web_server.threading.Thread") as thread_cls:
            self.assertEqual(self.client.post('/api/sync-now/admin-book').status_code, 403)
            thread_cls.assert_not_called()

        self.assertEqual(
            self.client.post('/update-hash/admin-book', data={'new_hash': 'new-hash'}).status_code,
            403,
        )
        self.assertEqual(self.svc.get_book("admin-book").kosync_doc_id, "old-hash")

        self.assertEqual(
            self.client.post('/api/storyteller/link/admin-book', json={'uuid': 'none'}).status_code,
            403,
        )
        self.assertEqual(self.svc.get_book("admin-book").storyteller_uuid, "st-uuid")

        self.assertEqual(
            self.client.get('/api/hardcover/resolve?abs_id=admin-book&input=123').status_code,
            403,
        )
        self.assertEqual(
            self.client.post('/link-hardcover/admin-book', json={'book_id': 123}).status_code,
            403,
        )
        self.assertEqual(
            self.client.get('/api/storygraph/resolve?abs_id=admin-book&input=123').status_code,
            403,
        )
        self.assertEqual(
            self.client.post('/link-storygraph/admin-book', json={'book_id': 123}).status_code,
            403,
        )
        self.assertEqual(self.svc.get_book_user_ids("admin-book"), [admin.id])
        self.assertEqual(reg.role, "user")

    def test_regular_user_can_mutate_claimed_book_routes(self):
        reg = self.svc.create_user("reg", "pw", role="user")
        self.svc.save_book(Book(
            abs_id="reg-book",
            abs_title="Reg Book",
            ebook_filename="r.epub",
            kosync_doc_id="old-hash",
            storyteller_uuid="st-uuid",
            status="active",
            user_id=reg.id,
        ))
        self.client.post('/login', data={'username': 'reg', 'password': 'pw'})

        with patch("src.web_server.threading.Thread") as thread_cls:
            resp = self.client.post('/api/sync-now/reg-book')
            self.assertEqual(resp.status_code, 200)
            thread_cls.assert_called_once()
            self.assertIs(thread_cls.call_args.kwargs["target"], self.mock_container.mock_sync_manager.sync_cycle)
            self.assertEqual(
                thread_cls.call_args.kwargs["kwargs"],
                {'target_abs_id': 'reg-book', 'user_id': reg.id},
            )

        self.assertEqual(
            self.client.post('/update-hash/reg-book', data={'new_hash': 'new-hash'}).status_code,
            302,
        )
        self.assertEqual(self.svc.get_book("reg-book").kosync_doc_id, "new-hash")
        # The pinned hash is registered as a durable linked KosyncDocument sibling so the
        # device-sync reconciler / re-match can't strand it (issue #285).
        linked_doc = self.svc.get_kosync_document("new-hash")
        self.assertIsNotNone(linked_doc)
        self.assertEqual(linked_doc.linked_abs_id, "reg-book")
        previous_doc = self.svc.get_kosync_document("old-hash")
        self.assertIsNotNone(previous_doc)
        self.assertEqual(previous_doc.linked_abs_id, "reg-book")

        resp = self.client.post('/api/storyteller/link/reg-book', json={'uuid': 'none'})
        self.assertEqual(resp.status_code, 200)
        self.assertIsNone(self.svc.get_book("reg-book").storyteller_uuid)

    def test_manual_hash_survives_device_manifest_rebuild(self):
        """A manifest refresh must not replace a hash explicitly pinned by a user."""
        reg = self.svc.create_user("reg-hash", "pw", role="user")
        ebook_path = Path(self.tmp) / "manual-hash.epub"
        ebook_path.write_bytes(b"issue-316-epub")
        self.svc.save_book(Book(
            abs_id="manual-hash-book",
            abs_title="Manual Hash Book",
            ebook_filename=ebook_path.name,
            original_ebook_filename=ebook_path.name,
            kosync_doc_id="original-content-hash",
            status="active",
            user_id=reg.id,
        ))
        self.client.post('/login', data={'username': 'reg-hash', 'password': 'pw'})

        with patch("src.web_server.threading.Thread"):
            response = self.client.post(
                '/update-hash/manual-hash-book',
                data={'new_hash': 'manually-pinned-hash'},
            )
        self.assertEqual(response.status_code, 302)

        ebook_parser = MagicMock()
        ebook_parser.resolve_book_path.return_value = ebook_path
        ebook_parser.hash_method = "content"
        ebook_parser.get_kosync_content_id.return_value = "original-content-hash"
        service = KOReaderDeviceSyncService(
            database_service=self.svc,
            ebook_parser=ebook_parser,
            abs_client=MagicMock(),
            booklore_client=MagicMock(),
            cwa_client=MagicMock(),
            epub_cache_dir=Path(self.tmp) / "epub_cache",
        )

        manifest = service.build_manifest()

        self.assertEqual(
            self.svc.get_book("manual-hash-book").kosync_doc_id,
            "manually-pinned-hash",
        )
        linked_hashes = {
            doc.document_hash
            for doc in self.svc.get_kosync_documents_for_book("manual-hash-book")
        }
        self.assertEqual(
            linked_hashes,
            {"original-content-hash", "manually-pinned-hash"},
        )
        self.assertEqual(manifest["books"][0]["content_hash"], "original-content-hash")

    def test_regular_user_kosync_documents_are_scoped_to_own_and_claimed(self):
        admin = self.svc.get_user_by_username("admin")
        reg = self.svc.create_user("reg", "pw", role="user")
        self.svc.save_book(Book(
            abs_id="admin-book",
            abs_title="Admin Book",
            ebook_filename="a.epub",
            status="active",
            user_id=admin.id,
        ))
        self.svc.save_book(Book(
            abs_id="reg-book",
            abs_title="Reg Book",
            ebook_filename="r.epub",
            status="active",
            user_id=reg.id,
        ))
        self.svc.save_kosync_document(KosyncDocument(
            document_hash="a" * 32,
            percentage=0.1,
            user_id=admin.id,
        ))
        self.svc.save_kosync_document(KosyncDocument(
            document_hash="b" * 32,
            percentage=0.2,
            user_id=reg.id,
        ))
        self.svc.save_kosync_document(KosyncDocument(
            document_hash="c" * 32,
            percentage=0.3,
            linked_abs_id="reg-book",
            user_id=admin.id,
        ))

        self.client.post('/login', data={'username': 'reg', 'password': 'pw'})
        resp = self.client.get('/api/me/kosync-documents')
        self.assertEqual(resp.status_code, 200)
        hashes = {doc["document_hash"] for doc in resp.get_json()["documents"]}
        self.assertEqual(hashes, {"b" * 32, "c" * 32})

        summary = self.client.get('/api/me/kosync-documents?summary=1').get_json()
        self.assertEqual(summary, {"total": 2, "linked": 1, "unlinked": 1})

        books_resp = self.client.get('/api/me/books')
        self.assertEqual(books_resp.status_code, 200)
        self.assertEqual(
            {book["abs_id"] for book in books_resp.get_json()["books"]},
            {"reg-book"},
        )

    def test_regular_user_links_kosync_document_without_replacing_primary_hash(self):
        admin = self.svc.get_user_by_username("admin")
        reg = self.svc.create_user("reg", "pw", role="user")
        self.svc.save_book(Book(
            abs_id="admin-book",
            abs_title="Admin Book",
            ebook_filename="a.epub",
            status="active",
            user_id=admin.id,
        ))
        self.svc.save_book(Book(
            abs_id="reg-book",
            abs_title="Reg Book",
            ebook_filename="r.epub",
            kosync_doc_id="primary-hash",
            status="active",
            user_id=reg.id,
        ))
        self.svc.save_kosync_document(KosyncDocument(
            document_hash="d" * 32,
            percentage=0.4,
            user_id=reg.id,
        ))

        self.client.post('/login', data={'username': 'reg', 'password': 'pw'})
        forbidden = self.client.post(
            f"/api/me/kosync-documents/{'d' * 32}/link",
            json={"abs_id": "admin-book"},
        )
        self.assertEqual(forbidden.status_code, 403)

        resp = self.client.post(
            f"/api/me/kosync-documents/{'d' * 32}/link",
            json={"abs_id": "reg-book"},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.get_json()["success"])
        self.assertEqual(self.svc.get_kosync_document("d" * 32).linked_abs_id, "reg-book")
        self.assertEqual(self.svc.get_book("reg-book").kosync_doc_id, "primary-hash")

    def test_regular_user_can_unlink_and_delete_only_allowed_kosync_documents(self):
        reg = self.svc.create_user("reg", "pw", role="user")
        other = self.svc.create_user("other", "pw", role="user")
        self.svc.save_book(Book(
            abs_id="reg-book",
            abs_title="Reg Book",
            ebook_filename="r.epub",
            status="active",
            user_id=reg.id,
        ))
        self.svc.save_kosync_document(KosyncDocument(
            document_hash="e" * 32,
            linked_abs_id="reg-book",
            user_id=reg.id,
        ))
        self.svc.save_kosync_document(KosyncDocument(
            document_hash="f" * 32,
            user_id=reg.id,
        ))
        self.svc.save_kosync_document(KosyncDocument(
            document_hash="9" * 32,
            user_id=other.id,
        ))

        self.client.post('/login', data={'username': 'reg', 'password': 'pw'})
        delete_linked = self.client.delete(f"/api/me/kosync-documents/{'e' * 32}")
        self.assertEqual(delete_linked.status_code, 400)
        unlink = self.client.post(f"/api/me/kosync-documents/{'e' * 32}/unlink")
        self.assertEqual(unlink.status_code, 200)
        self.assertIsNone(self.svc.get_kosync_document("e" * 32).linked_abs_id)

        delete_own = self.client.delete(f"/api/me/kosync-documents/{'f' * 32}")
        self.assertEqual(delete_own.status_code, 200)
        self.assertIsNone(self.svc.get_kosync_document("f" * 32))

        delete_other = self.client.delete(f"/api/me/kosync-documents/{'9' * 32}")
        self.assertEqual(delete_other.status_code, 403)
        self.assertIsNotNone(self.svc.get_kosync_document("9" * 32))

    def test_regular_user_dashboard_hides_other_users_pending_suggestions(self):
        admin = self.svc.get_user_by_username("admin")
        reg = self.svc.create_user("reg", "pw", role="user")
        self.svc.save_book(Book(
            abs_id="reg-book",
            abs_title="Reg Book",
            ebook_filename="r.epub",
            status="active",
            duration=100,
            user_id=reg.id,
        ))
        self.svc.save_pending_suggestion(PendingSuggestion(
            source_id="admin-audio",
            title="Admin Suggestion",
            matches_json='[{"filename": "secret.epub", "score": 99}]',
        ))

        import src.web_server
        original_render = src.web_server.render_template
        mock_render = MagicMock(return_value="dashboard")
        src.web_server.render_template = mock_render
        try:
            self.client.post('/login', data={'username': 'reg', 'password': 'pw'})
            self.assertEqual(self.client.get('/').status_code, 200)
            self.assertEqual(mock_render.call_args.kwargs["suggestions"], [])

            self.client.post('/logout')
            self._login()
            self.assertEqual(self.client.get('/').status_code, 200)
            admin_suggestions = mock_render.call_args.kwargs["suggestions"]
            self.assertEqual([s.source_id for s in admin_suggestions], ["admin-audio"])
        finally:
            src.web_server.render_template = original_render
        self.assertEqual(admin.role, "admin")

    def test_save_book_stamps_owner_from_context_and_preserves_on_update(self):
        from src.utils.user_context import set_current_user_id, reset_current_user_id
        admin = self.svc.get_user_by_username("admin")
        reg = self.svc.create_user("reg", "pw", role="user")

        # No ambient user context -> the match defaults to the admin owner.
        b1 = self.svc.save_book(Book(abs_id="b1", abs_title="B1", ebook_filename="b1.epub"))
        self.assertEqual(b1.user_id, admin.id)

        # A request/sync running as reg stamps reg as the owner.
        tok = set_current_user_id(reg.id)
        try:
            b2 = self.svc.save_book(Book(abs_id="b2", abs_title="B2", ebook_filename="b2.epub"))
        finally:
            reset_current_user_id(tok)
        self.assertEqual(b2.user_id, reg.id)

        # A later update (carrying no owner) must never reassign ownership.
        updated = self.svc.save_book(Book(abs_id="b2", abs_title="B2 v2", ebook_filename="b2.epub"))
        self.assertEqual(updated.user_id, reg.id)

        # Owner-scoped accessors.
        self.assertEqual({b.abs_id for b in self.svc.get_all_books(user_id=reg.id)}, {"b2"})
        self.assertEqual({b.abs_id for b in self.svc.get_books_by_status("active", user_id=admin.id)}, {"b1"})

    def test_admin_can_reach_admin_pages(self):
        self.mock_container.user_client_registry = MagicMock(return_value=MagicMock())
        self._login()
        self.assertEqual(self.client.get('/settings', follow_redirects=False).status_code, 200)

    def test_mapping_maintenance_is_admin_only_and_claim_is_personal(self):
        from src.db.models import BookAlignment
        admin = self.svc.get_user_by_username("admin")
        reader = self.svc.create_user("reader", "pw", role="user")
        other = self.svc.create_user("other", "pw", role="user")
        self.svc.save_book(Book(abs_id="shared-maintenance", abs_title="Other Reader Book",
                                ebook_filename="book.epub", ebook_source="Grimmory", user_id=reader.id))
        self.svc.save_state(State("shared-maintenance", "kosync", percentage=0.731234, user_id=reader.id))
        with self.svc.get_session() as db:
            db.add(BookAlignment("shared-maintenance", '[{"char": 3, "time": 5}]'))
        self.client.post("/login", data={"username": "reader", "password": "pw"})
        self.assertEqual(self.client.get("/admin/mappings").status_code, 403)
        for action in ("claim", "check", "delete"):
            self.assertEqual(self.client.post("/admin/mappings/shared-maintenance", data={"action": action}).status_code, 403)
        self.client.post("/logout")
        self.client.post("/login", data={"username": "other", "password": "pw"})
        self.assertEqual(self.client.get("/book/shared-maintenance/relink-ebook").status_code, 403)
        self.client.post("/logout")
        self._login()
        page = self.client.get("/admin/mappings")
        self.assertEqual(page.status_code, 200)
        self.assertIn(b"Other Reader Book", page.data)
        self.assertIn(b"Re-link Ebook", page.data)
        self.assertNotIn(b"0.731234", page.data)
        self.assertNotIn(b"Other Reader Book", self.client.get("/admin/mappings?filter=orphans").data)
        self.assertEqual(self.client.post("/admin/mappings/shared-maintenance", data={"action": "claim"}).status_code, 302)
        self.assertEqual(set(self.svc.get_book_user_ids("shared-maintenance")), {admin.id, reader.id})
        self.assertNotIn(other.id, self.svc.get_book_user_ids("shared-maintenance"))
        self.assertTrue(self.svc.has_alignment("shared-maintenance"))
        self.assertAlmostEqual(self.svc.get_state("shared-maintenance", "kosync", user_id=reader.id).percentage, .731234)

    def test_mapping_maintenance_orphans_and_explicit_catalog_delete(self):
        from src.web.mapping_maintenance import mapping_revision
        self.mock_container.mock_sync_manager.epub_cache_dir = Path(self.tmp)
        self.mock_container.epub_cache_dir = lambda: Path(self.tmp)
        admin = self.svc.get_user_by_username("admin")
        reader = self.svc.create_user("reader", "pw", role="user")
        self.svc.save_book(Book(abs_id="shared-catalog", abs_title="Shared Catalog",
                                ebook_filename="book.epub", user_id=reader.id))
        self.svc.link_user_book(admin.id, "shared-catalog")
        self.svc.save_book(Book(abs_id="orphan-catalog", abs_title="Unclaimed Catalog", user_id=reader.id))
        self.svc.unlink_user_book(reader.id, "orphan-catalog")
        self._login()
        page = self.client.get("/admin/mappings?filter=orphans")
        self.assertIn(b"Unclaimed Catalog", page.data)
        self.assertNotIn(b"Shared Catalog", page.data)
        revision = mapping_revision(self.svc.get_book("shared-catalog"), [admin.id, reader.id])
        self.assertEqual(self.client.post("/admin/mappings/shared-catalog", data={"action": "delete"}).status_code, 409)
        self.assertIsNotNone(self.svc.get_book("shared-catalog"))
        self.client.post("/delete/shared-catalog")
        self.assertEqual(self.svc.get_book_user_ids("shared-catalog"), [reader.id])
        self.assertEqual(self.client.post("/admin/mappings/shared-catalog", data={"action": "delete", "confirm": "delete", "revision": revision}).status_code, 409)
        revision = mapping_revision(self.svc.get_book("shared-catalog"), [reader.id])
        self.assertEqual(self.client.post("/admin/mappings/shared-catalog", data={"action": "delete", "confirm": "delete", "revision": revision}).status_code, 302)
        self.assertIsNone(self.svc.get_book("shared-catalog"))
        self.assertEqual(self.svc.get_book_user_ids("shared-catalog"), [])

    def test_admin_reset_password(self):
        self.mock_container.user_client_registry = MagicMock(return_value=MagicMock())
        u = self.svc.create_user("reg2", "old", role="user")
        self._login()
        self.client.post('/admin/users', data={'action': 'reset_password', 'user_id': str(u.id), 'password': 'fresh'})
        self.assertIsNotNone(self.svc.verify_user_credentials('reg2', 'fresh'))

    def test_book_can_be_claimed_by_two_users(self):
        """Shared catalog: the same Book row can be matched/claimed by two users,
        and shows on each of their dashboards independently."""
        admin = self.svc.get_user_by_username("admin")
        reg = self.svc.create_user("reg", "pw", role="user")
        # Admin matches the book (save_book links the creator).
        self.svc.save_book(Book(abs_id="shared", abs_title="Shared", ebook_filename="s.epub",
                                status="active", user_id=admin.id))
        # Caitlin/reg claims the SAME book.
        self.svc.link_user_book(reg.id, "shared")

        self.assertEqual({b.abs_id for b in self.svc.get_all_books(user_id=admin.id)}, {"shared"})
        self.assertEqual({b.abs_id for b in self.svc.get_all_books(user_id=reg.id)}, {"shared"})
        self.assertEqual(sorted(self.svc.get_book_user_ids("shared")), sorted([admin.id, reg.id]))

        # reg drops their claim -> book remains visible to admin only.
        self.assertEqual(self.svc.unlink_user_book(reg.id, "shared"), 1)
        self.assertEqual({b.abs_id for b in self.svc.get_all_books(user_id=reg.id)}, set())
        self.assertEqual({b.abs_id for b in self.svc.get_all_books(user_id=admin.id)}, {"shared"})

    def test_delete_mapping_only_unlinks_when_others_claim(self):
        """Deleting a shared book just drops the current user's claim while another
        user still has it; the catalog row survives."""
        self.mock_container.user_client_registry = MagicMock(return_value=MagicMock())
        admin = self.svc.get_user_by_username("admin")
        reg = self.svc.create_user("reg", "pw", role="user")
        self.svc.save_book(Book(abs_id="shared", abs_title="Shared", ebook_filename="s.epub",
                                status="active", user_id=admin.id))
        self.svc.link_user_book(reg.id, "shared")

        self._login()  # admin
        self.client.post('/delete/shared')

        self.assertIsNotNone(self.svc.get_book("shared"))  # row survives
        self.assertEqual(self.svc.get_book_user_ids("shared"), [reg.id])  # only reg left

    def test_session_secret_key_is_not_the_static_fallback(self):
        # The old hardcoded signing key let anyone forge an admin session cookie.
        self.assertTrue(self.app.secret_key)
        self.assertNotEqual(self.app.secret_key, "kosync-queue-secret-unified-app")

    def test_regular_user_cannot_destroy_another_users_book(self):
        admin = self.svc.get_user_by_username("admin")
        self.svc.save_book(Book(abs_id="admin-book", abs_title="Admin Book",
                                ebook_filename="a.epub", status="active", user_id=admin.id))
        self.svc.create_user("reg", "pw", role="user")
        self.client.post('/login', data={'username': 'reg', 'password': 'pw'})  # not a claimant

        self.assertEqual(self.client.post('/delete/admin-book', follow_redirects=False).status_code, 403)
        self.assertEqual(self.client.post('/clear-progress/admin-book', follow_redirects=False).status_code, 403)
        self.assertEqual(self.client.get('/api/books/admin-book/reset-preview').status_code, 403)
        self.assertEqual(self.client.post('/api/mark-complete/admin-book', json={}).status_code, 403)
        # The admin's book is untouched.
        self.assertIsNotNone(self.svc.get_book("admin-book"))
        self.assertEqual(self.svc.get_book_user_ids("admin-book"), [admin.id])

    def test_regular_user_cannot_trigger_readalong_epub_on_another_users_book(self):
        """Phase 6a: the read-along actions are per-book, gated the same way as
        remap-alignment/clear-progress/mark-complete -- a user who has not
        claimed the book gets 403 on all three new endpoints, and no job row
        or background work is ever queued for it."""
        admin = self.svc.get_user_by_username("admin")
        self.svc.save_book(Book(abs_id="admin-book", abs_title="Admin Book",
                                ebook_filename="a.epub", audio_source="BookOrbit",
                                status="active", user_id=admin.id))
        self.svc.create_user("reg", "pw", role="user")
        self.client.post('/login', data={'username': 'reg', 'password': 'pw'})  # not a claimant

        with patch("src.web_server._spawn_user_background") as mock_spawn:
            resp = self.client.post('/api/readalong-epub/admin-book', follow_redirects=False)
            self.assertEqual(resp.status_code, 403)
            mock_spawn.assert_not_called()

        self.assertEqual(
            self.client.get('/api/readalong-epub/admin-book/status', follow_redirects=False).status_code, 403
        )
        self.assertEqual(
            self.client.post('/api/readalong-epub/admin-book/remove', follow_redirects=False).status_code, 403
        )
        # No job was ever recorded for the book the requester doesn't own.
        self.assertIsNone(self.svc.get_latest_job("admin-book"))

    def test_match_queue_stamps_owner_and_deduplicates_per_user(self):
        import src.web_server as web_server

        admin = self.svc.get_user_by_username("admin")
        reg = self.svc.create_user("queue-reg", "pw", role="user")
        item = {"bridge_key": "shared-key", "abs_id": "shared-key", "user_id": 999}

        with patch.object(web_server, "DATA_DIR", Path(self.tmp)):
            with patch.object(web_server, "get_current_user_id", return_value=admin.id):
                self.assertTrue(web_server._match_queue_add(item))
                self.assertFalse(web_server._match_queue_add(item))
                self.assertEqual(web_server._load_match_queue()[0]["user_id"], admin.id)

            with patch.object(web_server, "get_current_user_id", return_value=reg.id):
                self.assertTrue(web_server._match_queue_add(item))
                reg_items = web_server._load_match_queue()

            self.assertEqual(len(reg_items), 1)
            self.assertEqual(reg_items[0]["user_id"], reg.id)
            with web_server.MATCH_QUEUE_LOCK:
                raw_items = web_server._read_match_queue_unlocked()
            self.assertEqual([entry["user_id"] for entry in raw_items], [admin.id, reg.id])

    def test_match_queue_legacy_items_are_primary_only(self):
        import src.web_server as web_server

        admin = self.svc.get_user_by_username("admin")
        reg = self.svc.create_user("queue-reg", "pw", role="user")
        items = [
            {"bridge_key": "legacy", "abs_id": "legacy"},
            {"bridge_key": "legacy-null", "abs_id": "legacy-null", "user_id": None},
            {"bridge_key": "admin", "abs_id": "admin", "user_id": admin.id},
            {"bridge_key": "regular", "abs_id": "regular", "user_id": reg.id},
            {"bridge_key": "malformed", "abs_id": "malformed", "user_id": "bad"},
        ]

        with patch.object(web_server, "DATA_DIR", Path(self.tmp)):
            with web_server.MATCH_QUEUE_LOCK:
                web_server._write_match_queue_unlocked(items)

            with patch.object(web_server, "get_current_user_id", return_value=admin.id):
                self.assertEqual(
                    [item["bridge_key"] for item in web_server._load_match_queue()],
                    ["legacy", "legacy-null", "admin"],
                )
            with patch.object(web_server, "get_current_user_id", return_value=reg.id):
                self.assertEqual(
                    [item["bridge_key"] for item in web_server._load_match_queue()],
                    ["regular"],
                )
            with patch.object(web_server, "get_current_user_id", return_value=None):
                self.assertEqual(
                    [item["bridge_key"] for item in web_server._load_match_queue()],
                    ["legacy", "legacy-null"],
                )
            with patch.object(self.svc, "_default_user_id", side_effect=RuntimeError("db unavailable")), \
                 patch.object(web_server, "get_current_user_id", return_value=admin.id):
                self.assertEqual(
                    [item["bridge_key"] for item in web_server._load_match_queue()],
                    ["admin"],
                )

    def test_match_queue_rewrite_purges_malformed_owner_and_preserves_other_user(self):
        import src.web_server as web_server

        admin = self.svc.get_user_by_username("admin")
        reg = self.svc.create_user("queue-reg", "pw", role="user")
        items = [
            {"bridge_key": "legacy", "abs_id": "legacy"},
            {"bridge_key": "admin", "abs_id": "admin", "user_id": admin.id},
            {"bridge_key": "regular", "abs_id": "regular", "user_id": reg.id},
            {"bridge_key": "malformed", "abs_id": "malformed", "user_id": "bad"},
        ]

        with patch.object(web_server, "DATA_DIR", Path(self.tmp)):
            with web_server.MATCH_QUEUE_LOCK:
                web_server._write_match_queue_unlocked(items)

            with patch.object(web_server, "get_current_user_id", return_value=admin.id):
                self.assertEqual(
                    [item["bridge_key"] for item in web_server._load_match_queue()],
                    ["legacy", "admin"],
                )
                web_server._match_queue_clear()

            queue_file = Path(self.tmp) / web_server.MATCH_QUEUE_FILE_NAME
            persisted = json.loads(queue_file.read_text(encoding="utf-8"))["items"]
            self.assertEqual([item["bridge_key"] for item in persisted], ["regular"])

    def test_match_queue_rewrite_purges_invalid_explicit_owner_ids(self):
        import src.web_server as web_server

        admin = self.svc.get_user_by_username('admin')
        items = [
            {'bridge_key': 'zero', 'abs_id': 'zero', 'user_id': 0},
            {'bridge_key': 'negative', 'abs_id': 'negative', 'user_id': -1},
            {'bridge_key': 'unicode', 'abs_id': 'unicode', 'user_id': '\N{SUPERSCRIPT TWO}'},
            {
                'bridge_key': 'arabic-indic',
                'abs_id': 'arabic-indic',
                'user_id': '\N{ARABIC-INDIC DIGIT ONE}',
            },
            {
                'bridge_key': 'fullwidth',
                'abs_id': 'fullwidth',
                'user_id': '\N{FULLWIDTH DIGIT ONE}',
            },
            {'bridge_key': 'overlong', 'abs_id': 'overlong', 'user_id': '9' * 5000},
            {
                'bridge_key': 'sqlite-overflow',
                'abs_id': 'sqlite-overflow',
                'user_id': str(1 << 63),
            },
        ]

        with patch.object(web_server, 'DATA_DIR', Path(self.tmp)):
            with web_server.MATCH_QUEUE_LOCK:
                web_server._write_match_queue_unlocked(items)

            with patch.object(web_server, 'get_current_user_id', return_value=admin.id):
                web_server._match_queue_clear()

            queue_file = Path(self.tmp) / web_server.MATCH_QUEUE_FILE_NAME
            payload = json.loads(queue_file.read_text(encoding='utf-8'))
            self.assertEqual(payload['items'], [])

    def test_match_queue_mutations_preserve_other_users(self):
        import src.web_server as web_server

        admin = self.svc.get_user_by_username("admin")
        reg = self.svc.create_user("queue-reg", "pw", role="user")
        initial = [
            {"bridge_key": "legacy", "abs_id": "legacy"},
            {"bridge_key": "admin", "abs_id": "admin", "user_id": admin.id},
            {"bridge_key": "reg-1", "abs_id": "reg-1", "user_id": reg.id},
            {"bridge_key": "reg-2", "abs_id": "reg-2", "user_id": reg.id},
        ]

        with patch.object(web_server, "DATA_DIR", Path(self.tmp)):
            with web_server.MATCH_QUEUE_LOCK:
                web_server._write_match_queue_unlocked(initial)

            with patch.object(web_server, "get_current_user_id", return_value=reg.id):
                web_server._match_queue_remove("reg-1")
                web_server._save_match_queue([
                    {"bridge_key": "reg-3", "abs_id": "reg-3", "user_id": admin.id}
                ])
                self.assertEqual(web_server._load_match_queue()[0]["user_id"], reg.id)
                web_server._match_queue_clear()
                self.assertTrue(web_server._match_queue_add(
                    {"bridge_key": "reg-4", "abs_id": "reg-4"}
                ))

            with patch.object(web_server, "get_current_user_id", return_value=admin.id):
                drained = web_server._match_queue_drain()
                self.assertEqual([item["bridge_key"] for item in drained], ["legacy", "admin"])

            with patch.object(web_server, "get_current_user_id", return_value=reg.id):
                self.assertEqual(
                    [item["bridge_key"] for item in web_server._match_queue_drain()],
                    ["reg-4"],
                )
            with web_server.MATCH_QUEUE_LOCK:
                self.assertEqual(web_server._read_match_queue_unlocked(), [])

    def test_kosync_blueprint_is_exempt_from_web_login(self):
        # Device sync endpoint must NOT be redirected to the web login page.
        resp = self.client.get('/users/auth', follow_redirects=False)
        self.assertNotEqual(resp.status_code, 302)
        self.assertNotIn('/login', resp.headers.get('Location', '') or '')


class TestCsrfProtection(unittest.TestCase):
    """CSRF guard: session-authenticated mutations require a token; header-authed
    and unauthenticated requests are not in scope."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        os.environ['DATA_DIR'] = self.tmp
        os.environ['BOOKS_DIR'] = self.tmp
        self._orig_template_dir = os.environ.get('TEMPLATE_DIR')
        os.environ['TEMPLATE_DIR'] = _TEMPLATES

        self.svc = DatabaseService(os.path.join(self.tmp, "csrf.db"))
        self.svc.create_user("admin", "secret", role="admin")
        self.mock_container = MockContainer()
        self.mock_container.mock_database_service = self.svc

        import src.db.migration_utils
        self._orig_init = src.db.migration_utils.initialize_database
        src.db.migration_utils.initialize_database = lambda data_dir: self.svc

        from src.web_server import create_app
        self.app, _ = create_app(test_container=self.mock_container)
        self.app.config['TESTING'] = True
        self.app.config['LOGIN_DISABLED'] = False
        self.app.config['CSRF_ENABLED'] = True  # the harness disables it by default
        self.client = self.app.test_client()

    def tearDown(self):
        import src.db.migration_utils
        src.db.migration_utils.initialize_database = self._orig_init
        if self._orig_template_dir is None:
            os.environ.pop('TEMPLATE_DIR', None)
        else:
            os.environ['TEMPLATE_DIR'] = self._orig_template_dir
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _login(self):
        return self.client.post('/login', data={'username': 'admin', 'password': 'secret'})

    def _token(self):
        # GET an authed HTML page so the after_request injector seeds the token.
        self.client.get('/account')
        with self.client.session_transaction() as sess:
            return sess.get('_csrf_token')

    def _pw_change(self):
        return {'current_password': 'secret', 'new_password': 'np123456', 'confirm_password': 'np123456'}

    def test_authed_post_without_token_blocked(self):
        self._login()
        resp = self.client.post('/account', data=self._pw_change())
        self.assertEqual(resp.status_code, 403)

    def test_authed_post_with_header_token_allowed(self):
        self._login()
        token = self._token()
        self.assertTrue(token)
        resp = self.client.post('/account', data=self._pw_change(),
                                headers={'X-CSRF-Token': token})
        self.assertNotEqual(resp.status_code, 403)

    def test_authed_post_with_form_token_allowed(self):
        self._login()
        token = self._token()
        data = self._pw_change()
        data['csrf_token'] = token
        resp = self.client.post('/account', data=data)
        self.assertNotEqual(resp.status_code, 403)

    def test_bootstrap_injected_into_authed_html(self):
        self._login()
        resp = self.client.get('/account')
        self.assertEqual(resp.status_code, 200)
        self.assertIn('X-CSRF-Token', resp.get_data(as_text=True))

    def test_unauthenticated_post_not_csrf_blocked(self):
        # No session -> the auth guard redirects to login; CSRF never fires (403).
        resp = self.client.post('/account', data={'current_password': 'x'},
                                follow_redirects=False)
        self.assertEqual(resp.status_code, 302)
        self.assertIn('/login', resp.headers.get('Location', ''))


class TestCoverProxyUserIsolation(unittest.TestCase):
    """T1-a: Cover proxy routes must check book ownership."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        os.environ['DATA_DIR'] = self.tmp
        os.environ['BOOKS_DIR'] = self.tmp
        self._orig_template_dir = os.environ.get('TEMPLATE_DIR')
        os.environ['TEMPLATE_DIR'] = _TEMPLATES

        self.svc = DatabaseService(os.path.join(self.tmp, "cover-proxy.db"))
        self.svc.create_user("admin", "secret", role="admin")
        self.reg = self.svc.create_user("reg", "pw", role="user")

        self.mock_container = MockContainer()
        self.mock_container.mock_database_service = self.svc
        self.mock_container.mock_booklore_client.is_configured.return_value = True
        self.mock_container.mock_booklore_client.get_audiobook_cover_bytes.return_value = (
            b"booklore-cover", "image/jpeg",
        )
        self.mock_container.mock_booklore_client.get_book_cover_bytes.return_value = (
            b"book-cover", "image/webp",
        )
        self.mock_container.mock_bookorbit_client.is_configured.return_value = True
        self.mock_container.mock_bookorbit_client.get_cover_bytes.return_value = (
            b"bookorbit-cover", "image/jpeg",
        )
        self.mock_container.mock_user_client_registry.get_clients.return_value = SimpleNamespace(
            bookorbit_client=self.mock_container.mock_bookorbit_client,
        )

        import src.db.migration_utils
        self._orig_init = src.db.migration_utils.initialize_database
        src.db.migration_utils.initialize_database = lambda data_dir: self.svc

        from src.web_server import create_app
        self.app, _ = create_app(test_container=self.mock_container)
        self.app.config['TESTING'] = True
        self.app.config['LOGIN_DISABLED'] = False
        self.client = self.app.test_client()

        # Create two books, each owned by a different user
        admin = self.svc.get_user_by_username("admin")
        self.svc.save_book(Book(
            abs_id="admin-book", abs_title="Admin Book",
            ebook_filename="a.epub", duration=100, user_id=admin.id,
        ))
        self.svc.save_book(Book(
            abs_id="reg-book", abs_title="Reg Book",
            ebook_filename="r.epub", duration=100, user_id=self.reg.id,
        ))
        self.svc.save_book(Book(
            abs_id="reg-booklore-audio", abs_title="Reg Grimmory Audio",
            audio_source="BookLore", audio_source_id="bl-audio-1",
            ebook_source="BookFusion", ebook_source_id="bf-text-1",
            ebook_filename="bl-audio.epub", duration=100, user_id=self.reg.id,
        ))
        self.svc.save_book(Book(
            abs_id="reg-bookorbit-audio", abs_title="Reg BookOrbit Audio",
            audio_source="BookOrbit", audio_source_id="bo-audio-1",
            ebook_source="Storyteller", ebook_source_id="st-text-1",
            ebook_filename="bo-audio.epub", duration=100, user_id=self.reg.id,
        ))
        self.svc.save_book(Book(
            abs_id="reg-booklore-ebook", abs_title="Reg Grimmory Ebook",
            ebook_source="Grimmory", ebook_source_id="bl-ebook-1",
            ebook_filename="bl-ebook.cbz", duration=100, user_id=self.reg.id,
        ))
        self.svc.link_user_book(admin.id, "admin-book")
        self.svc.link_user_book(self.reg.id, "reg-book")
        self.svc.link_user_book(self.reg.id, "reg-booklore-audio")
        self.svc.link_user_book(self.reg.id, "reg-bookorbit-audio")
        self.svc.link_user_book(self.reg.id, "reg-booklore-ebook")

    def tearDown(self):
        import src.db.migration_utils
        src.db.migration_utils.initialize_database = self._orig_init
        if self._orig_template_dir is None:
            os.environ.pop('TEMPLATE_DIR', None)
        else:
            os.environ['TEMPLATE_DIR'] = self._orig_template_dir
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _login(self, username="admin", password="secret"):
        return self.client.post('/login', data={'username': username, 'password': password})

    def test_regular_user_cannot_proxy_other_users_book_cover(self):
        """Non-owner gets 403 when requesting another user's book cover."""
        self._login("reg", "pw")
        resp = self.client.get('/api/cover-proxy/admin-book')
        self.assertEqual(resp.status_code, 403)
        data = resp.get_json()
        self.assertIsNotNone(data)
        self.assertFalse(data.get("success", True))

    def test_regular_user_can_proxy_own_book_cover(self):
        """Owner passes the ownership gate for their own book."""
        self._login("reg", "pw")
        resp = self.client.get('/api/cover-proxy/reg-book')
        # Gate passes; ABS not configured in test → 500, not 403
        self.assertNotEqual(resp.status_code, 403)

    def test_admin_can_proxy_any_book_cover(self):
        """Admin passes the ownership gate for any book."""
        self._login("admin", "secret")
        resp = self.client.get('/api/cover-proxy/admin-book')
        self.assertNotEqual(resp.status_code, 403)
        resp = self.client.get('/api/cover-proxy/reg-book')
        self.assertNotEqual(resp.status_code, 403)

    def test_regular_user_can_proxy_owned_booklore_audio_with_other_ebook_source(self):
        """Audio ownership resolves independently from the linked ebook source."""
        self._login("reg", "pw")
        resp = self.client.get('/api/booklore/audiobook-cover/bl-audio-1')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data, b"booklore-cover")

    def test_regular_user_can_proxy_owned_booklore_ebook_cover(self):
        self._login("reg", "pw")
        resp = self.client.get('/api/booklore/book-cover/bl-ebook-1')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data, b"book-cover")
        self.assertEqual(resp.content_type, "image/webp")

    def test_booklore_ebook_cover_missing_is_not_found(self):
        self.mock_container.mock_booklore_client.get_book_cover_bytes.return_value = (None, None)
        self._login("reg", "pw")
        resp = self.client.get('/api/booklore/book-cover/bl-ebook-1')
        self.assertEqual(resp.status_code, 404)

    def test_booklore_ebook_cover_upstream_error_is_safe(self):
        self.mock_container.mock_booklore_client.get_book_cover_bytes.side_effect = RuntimeError("down")
        self._login("reg", "pw")
        resp = self.client.get('/api/booklore/book-cover/bl-ebook-1')
        self.assertEqual(resp.status_code, 500)

    def test_regular_user_can_proxy_owned_bookorbit_audio_with_other_ebook_source(self):
        """BookOrbit audio ids are not looked up through ebook source fields."""
        self._login("reg", "pw")
        resp = self.client.get('/api/bookorbit/audiobook-cover/bo-audio-1')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data, b"bookorbit-cover")

    def test_bookorbit_cover_is_cacheable_by_the_browser(self):
        """Each visit to a page of covers re-fetched every one from BookOrbit."""
        self._login("reg", "pw")
        resp = self.client.get('/api/bookorbit/audiobook-cover/bo-audio-1')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.headers.get('Cache-Control'), 'private, max-age=300')


class TestForgeActiveUserIsolation(unittest.TestCase):
    """T1-b: /api/forge/active must scope results per user."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        os.environ['DATA_DIR'] = self.tmp
        os.environ['BOOKS_DIR'] = self.tmp
        self._orig_template_dir = os.environ.get('TEMPLATE_DIR')
        os.environ['TEMPLATE_DIR'] = _TEMPLATES

        self.svc = DatabaseService(os.path.join(self.tmp, "forge-active.db"))
        self.svc.create_user("admin", "secret", role="admin")
        self.reg = self.svc.create_user("reg", "pw", role="user")

        self.mock_container = MockContainer()
        self.mock_container.mock_database_service = self.svc

        import src.db.migration_utils
        self._orig_init = src.db.migration_utils.initialize_database
        src.db.migration_utils.initialize_database = lambda data_dir: self.svc

        from src.web_server import create_app
        self.app, _ = create_app(test_container=self.mock_container)
        self.app.config['TESTING'] = True
        self.app.config['LOGIN_DISABLED'] = False
        self.client = self.app.test_client()

        admin = self.svc.get_user_by_username("admin")
        # forging books: one owned by admin, one by reg
        self.svc.save_book(Book(
            abs_id="admin-forging", abs_title="Admin Forging",
            status="forging", duration=100, user_id=admin.id,
        ))
        self.svc.save_book(Book(
            abs_id="reg-forging", abs_title="Reg Forging",
            status="forging", duration=100, user_id=self.reg.id,
        ))
        self.svc.link_user_book(admin.id, "admin-forging")
        self.svc.link_user_book(self.reg.id, "reg-forging")

    def tearDown(self):
        import src.db.migration_utils
        src.db.migration_utils.initialize_database = self._orig_init
        if self._orig_template_dir is None:
            os.environ.pop('TEMPLATE_DIR', None)
        else:
            os.environ['TEMPLATE_DIR'] = self._orig_template_dir
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _login(self, username="admin", password="secret"):
        return self.client.post('/login', data={'username': username, 'password': password})

    def test_regular_user_sees_only_own_forging_books(self):
        """Regular user's forge/active must only list books they own."""
        self._login("reg", "pw")
        resp = self.client.get('/api/forge/active')
        self.assertEqual(resp.status_code, 200)
        titles = resp.get_json()
        self.assertIsInstance(titles, list)
        self.assertIn("Reg Forging", titles)
        self.assertNotIn("Admin Forging", titles)

    def test_admin_sees_all_forging_books(self):
        """Admin's forge/active must list all forging books."""
        self._login("admin", "secret")
        resp = self.client.get('/api/forge/active')
        self.assertEqual(resp.status_code, 200)
        titles = resp.get_json()
        self.assertIsInstance(titles, list)
        self.assertIn("Admin Forging", titles)
        self.assertIn("Reg Forging", titles)


class TestResolveUidFallbackWarning(unittest.TestCase):
    """T2-a: _resolve_uid(None) must log a warning when no contextvar is set."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        os.environ['DATA_DIR'] = self.tmp
        os.environ['BOOKS_DIR'] = self.tmp

        self.svc = DatabaseService(os.path.join(self.tmp, "resolve-uid.db"))
        self.svc.create_user("admin", "secret", role="admin")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_resolve_uid_none_logs_warning_when_no_context(self):
        """Calling _resolve_uid(None) without ambient context must emit a warning."""
        import logging
        from src.utils.user_context import get_current_user_id

        # Ensure NO ambient context is set
        self.assertIsNone(get_current_user_id())

        with self.assertLogs(level=logging.WARNING) as log_cm:
            uid = self.svc._resolve_uid(None)
            self.assertIsNotNone(uid)  # still returns default admin id
            self.assertTrue(
                any("falling back to _default_user_id()" in msg for msg in log_cm.output),
                msg=f"Expected fallback warning not found in: {log_cm.output}",
            )


class TestGetAllKosyncDocumentsUserFilter(unittest.TestCase):
    """T2-b: get_all_kosync_documents must filter by user_id when given."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        os.environ['DATA_DIR'] = self.tmp
        os.environ['BOOKS_DIR'] = self.tmp

        self.svc = DatabaseService(os.path.join(self.tmp, "kosync-docs.db"))
        admin = self.svc.create_user("admin", "secret", role="admin")
        self.alice = self.svc.create_user("alice", "pw", role="user")

        # KosyncDocuments for different users
        self.svc.save_kosync_document(KosyncDocument(
            document_hash="doc-admin-1",
            device="test",
            user_id=admin.id,
        ))
        self.svc.save_kosync_document(KosyncDocument(
            document_hash="doc-alice-1",
            device="test",
            user_id=self.alice.id,
        ))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_get_all_kosync_documents_filters_by_user_id(self):
        """With user_id, only that user's documents are returned."""
        docs = self.svc.get_all_kosync_documents(user_id=self.alice.id)
        hashes = [d.document_hash for d in docs]
        self.assertIn("doc-alice-1", hashes)
        self.assertNotIn("doc-admin-1", hashes)

    def test_get_all_kosync_documents_no_filter_returns_all(self):
        """Without user_id, all documents are returned."""
        docs = self.svc.get_all_kosync_documents()
        hashes = [d.document_hash for d in docs]
        self.assertIn("doc-alice-1", hashes)
        self.assertIn("doc-admin-1", hashes)


if __name__ == "__main__":
    unittest.main()


class TestRemoteAuthHeaderToggle(unittest.TestCase):
    """Reverse-proxy auto-login (PR #366) is security-relevant: pin the toggle.

    The setting is a checkbox, so it can arrive as 'on' as well as 'true' — and a
    boolean read that misses a spelling either silently disables the feature or,
    far worse for this one, leaves it enabled when the operator turned it off.
    """

    def setUp(self):
        import flask
        import src.web_server as web_server

        self.web_server = web_server
        self.app = flask.Flask(__name__)

        self._saved_db = web_server.database_service
        self.db = MagicMock()
        self.db.get_user_by_username.return_value = SimpleNamespace(
            id=1, username="alice", role="admin", active=1,
        )
        web_server.database_service = self.db

        self._saved = {
            key: os.environ.get(key)
            for key in (
                "REMOTE_AUTH_ENABLED", "REMOTE_AUTH_HEADER", "REMOTE_AUTH_TRUSTED_PROXIES",
            )
        }
        os.environ.pop("REMOTE_AUTH_TRUSTED_PROXIES", None)

    def tearDown(self):
        self.web_server.database_service = self._saved_db
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def _resolve(self, header_value="alice", header_name="Remote-User",
                 remote_addr="127.0.0.1"):
        """Resolve the remote-auth user.

        Defaults to a loopback peer: Flask's test context sets no REMOTE_ADDR at
        all, and a request with no peer address is (correctly) refused, which
        would otherwise mask what these toggle tests are actually asserting.
        """
        headers = {header_name: header_value} if header_value else {}
        environ = {"REMOTE_ADDR": remote_addr} if remote_addr else {}
        with self.app.test_request_context("/", headers=headers, environ_base=environ):
            return self.web_server._remote_auth_user()

    def test_untrusted_peer_cannot_authenticate_with_the_header(self):
        """The header is a full sign-in, so an arbitrary LAN host must not use it.

        Without a peer check, anything able to reach the published port could send
        `Remote-User: admin` and be signed in as an administrator.
        """
        os.environ["REMOTE_AUTH_ENABLED"] = "true"
        self.assertIsNone(
            self._resolve(remote_addr="192.168.1.50"),
            "a host outside the trusted proxy list must not be signed in",
        )

    def test_trusted_proxy_cidr_is_honoured(self):
        os.environ["REMOTE_AUTH_ENABLED"] = "true"
        os.environ["REMOTE_AUTH_TRUSTED_PROXIES"] = "10.1.2.0/24"
        user = self._resolve(remote_addr="10.1.2.7")
        self.assertIsNotNone(user)
        self.assertEqual(user.username, "alice")
        # A neighbour outside the configured range is still refused.
        self.assertIsNone(self._resolve(remote_addr="10.1.3.7"))

    def test_blank_trust_list_means_loopback_only(self):
        os.environ["REMOTE_AUTH_ENABLED"] = "true"
        os.environ["REMOTE_AUTH_TRUSTED_PROXIES"] = ""
        self.assertIsNotNone(self._resolve(remote_addr="127.0.0.1"))
        self.assertIsNotNone(self._resolve(remote_addr="::1"))
        self.assertIsNone(self._resolve(remote_addr="10.0.0.9"))

    def test_malformed_trust_entry_does_not_widen_or_empty_the_list(self):
        """A typo must not fail open, and must not discard the valid entries."""
        os.environ["REMOTE_AUTH_ENABLED"] = "true"
        os.environ["REMOTE_AUTH_TRUSTED_PROXIES"] = "not-an-ip, 10.1.2.0/24"
        self.assertIsNotNone(self._resolve(remote_addr="10.1.2.7"))
        self.assertIsNone(self._resolve(remote_addr="192.168.1.50"))

    def test_missing_remote_addr_is_refused(self):
        os.environ["REMOTE_AUTH_ENABLED"] = "true"
        with self.app.test_request_context(
            "/", headers={"Remote-User": "alice"}, environ_base={"REMOTE_ADDR": None}
        ):
            self.assertIsNone(self.web_server._remote_auth_user())

    def test_disabled_by_default_ignores_the_header(self):
        os.environ.pop("REMOTE_AUTH_ENABLED", None)
        self.assertIsNone(self._resolve())

    def test_every_truthy_spelling_enables_it(self):
        for spelling in ("true", "True", "1", "yes", "on", "ON", " on "):
            with self.subTest(spelling=spelling):
                os.environ["REMOTE_AUTH_ENABLED"] = spelling
                user = self._resolve()
                self.assertIsNotNone(user, f"{spelling!r} should enable remote auth")
                self.assertEqual(user.username, "alice")

    def test_falsy_spellings_keep_it_disabled(self):
        for spelling in ("false", "False", "0", "no", "off", ""):
            with self.subTest(spelling=spelling):
                os.environ["REMOTE_AUTH_ENABLED"] = spelling
                self.assertIsNone(self._resolve(), f"{spelling!r} must not enable remote auth")

    def test_unknown_user_is_not_provisioned(self):
        os.environ["REMOTE_AUTH_ENABLED"] = "true"
        self.db.get_user_by_username.return_value = None
        self.assertIsNone(self._resolve("attacker"))

    def test_inactive_user_is_rejected(self):
        os.environ["REMOTE_AUTH_ENABLED"] = "true"
        self.db.get_user_by_username.return_value = SimpleNamespace(
            id=2, username="disabled", role="user", active=0,
        )
        self.assertIsNone(self._resolve("disabled"))

    def test_missing_header_is_rejected(self):
        os.environ["REMOTE_AUTH_ENABLED"] = "true"
        self.assertIsNone(self._resolve(None))

    def test_custom_header_name_is_honoured(self):
        os.environ["REMOTE_AUTH_ENABLED"] = "true"
        os.environ["REMOTE_AUTH_HEADER"] = "X-Forwarded-User"
        self.assertIsNotNone(self._resolve(header_name="X-Forwarded-User"))
        self.assertIsNone(self._resolve(header_name="Remote-User"))
