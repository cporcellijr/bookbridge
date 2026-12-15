"""Dashboard login limiter: per-client keying behind a proxy."""

import os
import shutil
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from src.db.database_service import DatabaseService
from tests.test_webserver import MockContainer

_TEMPLATES = str(Path(__file__).parent.parent / "templates")


class TestLoginLimiter(unittest.TestCase):
    def setUp(self):
        import src.web_server as ws
        self.ws = ws
        self.tmp = tempfile.mkdtemp()
        self._env_keys = ('DATA_DIR', 'BOOKS_DIR', 'TEMPLATE_DIR', 'REMOTE_AUTH_TRUSTED_PROXIES')
        self._saved_env = {k: os.environ.get(k) for k in self._env_keys}
        os.environ.update(DATA_DIR=self.tmp, BOOKS_DIR=self.tmp, TEMPLATE_DIR=_TEMPLATES)
        os.environ.pop('REMOTE_AUTH_TRUSTED_PROXIES', None)
        ws._LOGIN_LIMITER.clear()

        self.svc = DatabaseService(os.path.join(self.tmp, "limiter.db"))
        self.svc.create_user("admin", "secret", role="admin")
        container = MockContainer()
        container.mock_database_service = self.svc
        import src.db.migration_utils
        self._orig_init = src.db.migration_utils.initialize_database
        src.db.migration_utils.initialize_database = lambda data_dir: self.svc
        self.app, _ = ws.create_app(test_container=container)
        self.app.config['TESTING'] = True
        self.app.config['LOGIN_DISABLED'] = False

    def tearDown(self):
        import src.db.migration_utils
        src.db.migration_utils.initialize_database = self._orig_init
        self.ws._LOGIN_LIMITER.clear()
        for key, value in self._saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _post(self, username="admin", password="wrong", peer="127.0.0.1", xff=None):
        headers = {'X-Forwarded-For': xff} if xff else {}
        return self.app.test_client().post(
            '/login',
            data={'username': username, 'password': password},
            environ_base={'REMOTE_ADDR': peer},
            headers=headers,
        )

    def test_five_failures_then_429(self):
        for _ in range(5):
            self.assertEqual(self._post().status_code, 401)
        resp = self._post()
        self.assertEqual(resp.status_code, 429)
        self.assertIn(b"Too many login attempts. Try again shortly.", resp.data)

    def test_trusted_proxy_limits_each_forwarded_client_independently(self):
        for _ in range(5):
            self._post(xff="203.0.113.1")
        self.assertEqual(self._post(xff="203.0.113.1").status_code, 429)
        self.assertEqual(self._post(xff="203.0.113.2").status_code, 401)

    def test_untrusted_peer_cannot_spoof_forwarded_for(self):
        for i in range(5):
            self._post(peer="198.51.100.9", xff=f"203.0.113.{i}")
        self.assertEqual(self._post(peer="198.51.100.9", xff="203.0.113.99").status_code, 429)

    def test_parallel_wrong_passwords_are_checked_at_most_five_times(self):
        checks = []

        def slow_check(username, password):
            checks.append(password)
            time.sleep(0.05)
            return None

        barrier = threading.Barrier(30)
        codes = []

        def attempt(i):
            client = self.app.test_client()
            barrier.wait()
            codes.append(client.post(
                '/login', data={'username': 'admin', 'password': f'wrong-{i}'},
            ).status_code)

        with patch.object(self.svc, "verify_user_credentials", side_effect=slow_check):
            threads = [threading.Thread(target=attempt, args=(i,)) for i in range(30)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        self.assertEqual(len(checks), 5)
        self.assertEqual(sorted(codes), [401] * 5 + [429] * 25)

    def test_one_client_spraying_usernames_is_capped_and_others_are_not(self):
        codes = [self._post(username=f"user{i}").status_code for i in range(15)]
        self.assertEqual(codes, [401] * 10 + [429] * 5)
        self.assertEqual(self._post(username="user0", peer="203.0.113.7").status_code, 401)

    def test_success_does_not_reset_the_clients_username_count(self):
        for i in range(9):
            self._post(username=f"user{i}")
        self.assertEqual(self._post(username="admin", password="secret").status_code, 302)
        self.assertEqual(self._post(username="spray-a").status_code, 401)
        self.assertEqual(self._post(username="spray-b").status_code, 429)


if __name__ == '__main__':
    unittest.main()
