"""Signing out revokes this device's server-side session; other devices keep theirs."""

import os
import shutil
import tempfile
import unittest
from pathlib import Path

from src.db.database_service import DatabaseService
from src.db.models import DashboardSession
from tests.test_webserver import MockContainer

_TEMPLATES = str(Path(__file__).parent.parent / "templates")


class TestDashboardSessionLogout(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._saved_env = {k: os.environ.get(k) for k in ('DATA_DIR', 'BOOKS_DIR', 'TEMPLATE_DIR', 'REMOTE_AUTH_ENABLED')}
        os.environ.update(DATA_DIR=self.tmp, BOOKS_DIR=self.tmp, TEMPLATE_DIR=_TEMPLATES)
        os.environ.pop('REMOTE_AUTH_ENABLED', None)
        self.svc = DatabaseService(os.path.join(self.tmp, "sess.db"))
        self.svc.create_user("admin", "secret", role="admin")
        self.reader = self.svc.create_user("reader", "pw", role="user")
        container = MockContainer()
        container.mock_database_service = self.svc
        import src.db.migration_utils
        self._orig_init = src.db.migration_utils.initialize_database
        src.db.migration_utils.initialize_database = lambda data_dir: self.svc
        from src.web_server import create_app
        self.app, _ = create_app(test_container=container)
        self.app.config['TESTING'] = True
        self.app.config['LOGIN_DISABLED'] = False

    def tearDown(self):
        import src.web_server as ws
        ws._LOGIN_LIMITER.clear()
        import src.db.migration_utils
        src.db.migration_utils.initialize_database = self._orig_init
        for key, value in self._saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _login(self):
        client = self.app.test_client()
        client.post('/login', data={'username': 'reader', 'password': 'pw'})
        return client

    def _status(self, client):
        return client.get('/account', follow_redirects=False).status_code

    def _rows(self, user_id):
        with self.svc.get_session() as session:
            return session.query(DashboardSession).filter(DashboardSession.user_id == user_id).count()

    def test_cookie_copied_before_logout_is_rejected_after_logout(self):
        client = self._login()
        copied = client.get_cookie('bookbridge_session') or client.get_cookie('session')
        self.assertIsNotNone(copied)
        self.assertEqual(self._status(client), 200)
        client.get('/logout')
        replay = self.app.test_client()
        replay.set_cookie(copied.key, copied.value)
        self.assertEqual(self._status(replay), 302)

    def test_logout_on_one_device_keeps_the_other_device_signed_in(self):
        first, second = self._login(), self._login()
        first.get('/logout')
        self.assertEqual(self._status(first), 302)
        self.assertEqual(self._status(second), 200)

    def test_session_without_sid_is_not_authenticated(self):
        from src.web.session_auth import session_marker
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess['user_id'] = self.reader.id
            with self.app.app_context():
                sess['session_marker'] = session_marker(self.svc.get_user(self.reader.id))
        self.assertEqual(self._status(client), 302)

    def test_sid_of_another_user_is_not_accepted(self):
        admin = self.svc.get_user_by_username("admin")
        sid = self.svc.create_dashboard_session(admin.id)
        self.assertTrue(self.svc.dashboard_session_valid(sid, admin.id))
        self.assertFalse(self.svc.dashboard_session_valid(sid, self.reader.id))

    def test_deleting_a_user_removes_their_session_rows(self):
        self.svc.create_dashboard_session(self.reader.id)
        self.svc.create_dashboard_session(self.reader.id)
        self.assertEqual(self._rows(self.reader.id), 2)
        self.assertTrue(self.svc.delete_user(self.reader.id))
        self.assertEqual(self._rows(self.reader.id), 0)

    def test_creating_a_session_purges_ones_unused_for_a_month(self):
        from datetime import timedelta
        from src.utils.time_utils import utcnow
        stale = self.svc.create_dashboard_session(self.reader.id)
        with self.svc.get_session() as session:
            session.query(DashboardSession).filter(DashboardSession.sid == stale).update(
                {DashboardSession.last_seen_at: utcnow() - timedelta(days=32)})
        self.svc.create_dashboard_session(self.reader.id)
        self.assertFalse(self.svc.dashboard_session_valid(stale, self.reader.id))
        self.assertEqual(self._rows(self.reader.id), 1)

    def test_password_change_keeps_the_changing_device_signed_in(self):
        client = self._login()
        client.post('/account', data={
            'current_password': 'pw', 'new_password': 'np123456', 'confirm_password': 'np123456'})
        self.assertEqual(self._status(client), 200)

    def test_failed_revocation_keeps_the_session_and_says_so(self):
        """Codex P1-2: a DB failure at logout cleared the cookie, but a copied one kept working."""
        from unittest.mock import patch
        client = self._login()
        with patch.object(self.svc, "delete_dashboard_session", side_effect=RuntimeError("locked")) as delete:
            response = client.get('/logout')
        self.assertEqual(response.status_code, 503)
        self.assertEqual(delete.call_count, 2)
        self.assertEqual(self._status(client), 200)
        client.get('/logout')
        self.assertEqual(self._status(client), 302)


if __name__ == '__main__':
    unittest.main()
