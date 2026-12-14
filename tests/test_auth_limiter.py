"""AuthAttemptLimiter bounds, and the unknown-user timing equalisation."""

import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

from src.db.database_service import DatabaseService
from src.utils.auth_limiter import AuthAttemptLimiter


class TestAuthAttemptLimiter(unittest.TestCase):
    def test_attempts_expire_with_their_window(self):
        limiter = AuthAttemptLimiter()
        now = [1_000.0]
        with patch("src.utils.auth_limiter.time.time", side_effect=lambda: now[0]):
            self.assertTrue(all(limiter.reserve("a", "c") for _ in range(5)))
            self.assertIsNone(limiter.reserve("a", "c"))
            now[0] += 61
            self.assertIsNotNone(limiter.reserve("a", "c"))

    def test_tables_stay_bounded_and_keep_the_newest_key(self):
        limiter = AuthAttemptLimiter(max_keys=10)
        for i in range(40):
            limiter.reserve(f"user{i}", f"client{i}")
        self.assertLessEqual(len(limiter._by_user), 10)
        self.assertLessEqual(len(limiter._by_client), 10)
        self.assertIn(("user39", "client39"), limiter._by_user)

    def test_username_key_is_truncated(self):
        limiter = AuthAttemptLimiter()
        name, _client = limiter.reserve("A" * 100_000, "c")
        self.assertEqual(len(name), 256)

    def test_refusal_by_username_cap_logs_proxy_hint_once(self):
        limiter = AuthAttemptLimiter()
        for i in range(10):
            limiter.reserve(f"u{i}", "10.0.0.1")
        with self.assertLogs("src.utils.auth_limiter", "INFO") as logs:
            for i in range(10, 14):
                self.assertIsNone(limiter.reserve(f"u{i}", "10.0.0.1"))
        self.assertEqual(len(logs.records), 1)
        self.assertIn("10.0.0.1", logs.output[0])
        self.assertIn("KOSYNC_TRUSTED_PROXIES", logs.output[0])


class TestUnknownUserTiming(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.svc = DatabaseService(os.path.join(self.tmp, "t.db"))
        self.svc.create_user("real", "pw", role="admin")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_unknown_username_still_runs_one_password_hash_check(self):
        with patch("werkzeug.security.check_password_hash", return_value=False) as check:
            self.assertIsNone(self.svc.verify_user_credentials("nobody", "pw"))
        self.assertEqual(check.call_count, 1)

    def test_inactive_user_still_runs_one_password_hash_check(self):
        off = self.svc.create_user("off", "pw", role="user")
        self.svc.update_user_account(off.id, active=False)
        with patch("werkzeug.security.check_password_hash", return_value=True) as check:
            self.assertIsNone(self.svc.verify_user_credentials("off", "pw"))
        self.assertEqual(check.call_count, 1)


if __name__ == "__main__":
    unittest.main()
