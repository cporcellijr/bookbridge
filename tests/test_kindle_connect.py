import base64
import os
import shutil
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from src.api.kindle_client import KindleAuthError
from src.db.database_service import DatabaseService
from src.db.models import UserCredential
from src.utils import secret_store
from src.web.routes import kindle as kindle_routes
from tests.test_webserver import MockContainer

_TEMPLATES = str(Path(__file__).parent.parent / "templates")
LANDING = "https://www.amazon.com/ap/maplanding?openid.oa2.authorization_code=CODE"


def _creds():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    der = key.private_bytes(serialization.Encoding.DER, serialization.PrivateFormat.TraditionalOpenSSL,
                            serialization.NoEncryption())
    return {"adp_token": "{enc:TOKENSENTINEL}", "device_private_key": base64.b64encode(der).decode(),
            "device_serial": "ab" * 16, "device_type": "AGZZ1ST63LKBW", "device_name": "Reader's BookBridge"}


class KindleConnectRoutesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.creds = _creds()

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._env = {k: os.environ.get(k) for k in ("DATA_DIR", "BOOKS_DIR", "TEMPLATE_DIR", "KINDLE_ENABLED", "KINDLE_ADP_TOKEN")}
        os.environ.update({"DATA_DIR": self.tmp, "BOOKS_DIR": self.tmp, "TEMPLATE_DIR": _TEMPLATES})
        self._pending = dict(kindle_routes._pending)
        self._registering = dict(kindle_routes._registering)
        kindle_routes._pending.clear()
        kindle_routes._registering.clear()
        self.svc = DatabaseService(os.path.join(self.tmp, "kindle.db"))
        self.admin = self.svc.create_user("admin", "secret", role="admin")
        self.reader = self.svc.create_user("reader", "pw", role="user")
        self.other = self.svc.create_user("other", "pw", role="user")
        container = MockContainer()
        container.mock_database_service = self.svc
        import src.db.migration_utils
        self._orig_init = src.db.migration_utils.initialize_database
        src.db.migration_utils.initialize_database = lambda data_dir: self.svc
        from src.web_server import create_app
        self.app, _ = create_app(test_container=container)
        self.app.config["TESTING"] = True
        self.app.config["LOGIN_DISABLED"] = False
        self.client = self.app.test_client()

    def tearDown(self):
        import src.db.migration_utils
        src.db.migration_utils.initialize_database = self._orig_init
        kindle_routes._pending.clear()
        kindle_routes._pending.update(self._pending)
        kindle_routes._registering.clear()
        kindle_routes._registering.update(self._registering)
        for key, value in self._env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _login(self, client=None, username="reader"):
        (client or self.client).post("/login", data={"username": username, "password": "pw"})

    def _start(self):
        resp = self.client.post("/api/kindle/connect/start")
        self.assertEqual(resp.status_code, 200)
        return resp.get_json()

    def _finish(self, url=LANDING):
        return self.client.post("/api/kindle/connect/finish", json={"url": url})

    def test_connect_stores_encrypted_device_credentials_and_enables_kindle(self):
        self._login()
        started = self._start()
        self.assertTrue(started["url"].startswith("https://www.amazon.com/ap/signin?"))
        with patch.object(kindle_routes.kindle_client, "register", return_value=self.creds) as register:
            resp = self._finish()
        self.assertEqual((resp.status_code, resp.get_json()), (200, {"ok": True, "device_name": "Reader's BookBridge"}))
        state = register.call_args.args[1]
        self.assertIn(state["client_id"], started["url"])
        stored = self.svc.get_user_credentials(self.reader.id)
        self.assertEqual(stored["KINDLE_ADP_TOKEN"], "{enc:TOKENSENTINEL}")
        self.assertEqual(stored["KINDLE_DEVICE_KEY"], self.creds["device_private_key"])
        self.assertEqual(stored["KINDLE_DEVICE_SERIAL"], "ab" * 16)
        self.assertEqual(stored["KINDLE_DEVICE_NAME"], "Reader's BookBridge")
        self.assertEqual(stored["KINDLE_ENABLED"], "true")
        self.assertEqual(self.svc.get_user_credentials(self.other.id).get("KINDLE_ADP_TOKEN"), None)
        raw = self._raw_credentials()
        self.assertTrue(secret_store.is_encrypted(raw["KINDLE_ADP_TOKEN"]))
        self.assertTrue(secret_store.is_encrypted(raw["KINDLE_DEVICE_KEY"]))
        self.assertFalse(secret_store.is_encrypted(raw["KINDLE_DEVICE_NAME"]))

    def _raw_credentials(self, user_id=None):
        with self.svc.get_session() as session:
            rows = session.query(UserCredential).filter(UserCredential.user_id == (user_id or self.reader.id))
            return {row.key: row.value for row in rows}

    def test_connect_refuses_to_store_plaintext_when_encryption_is_unavailable(self):
        self._login()
        self._start()
        with patch.object(kindle_routes.kindle_client, "register", return_value=self.creds), \
                patch.object(secret_store, "encrypt", side_effect=lambda value: value), \
                self.assertLogs("src.web.routes.kindle", level="ERROR"):
            resp = self._finish()
        self.assertEqual(resp.status_code, 503)
        self.assertNotIn("TOKENSENTINEL", resp.get_data(as_text=True))
        self.assertEqual({k: v for k, v in self._raw_credentials().items() if k.startswith("KINDLE")}, {})
        self.assertEqual(kindle_routes._registering, {})

    @staticmethod
    def _concurrently(client, path):
        """POST from another thread, as a second browser request would arrive (a request
        nested inside the running one would share its Flask app context)."""
        result = []
        worker = threading.Thread(target=lambda: result.append(client.post(path).status_code))
        worker.start()
        worker.join(10)
        return result[0] if result else None

    def test_disconnect_during_registration_wins(self):
        self._login()
        self._start()
        second = self.app.test_client()
        self._login(second)

        def disconnect_meanwhile(*_args, **_kwargs):
            self.assertEqual(self._concurrently(second, "/api/kindle/disconnect"), 200)
            return self.creds

        with patch.object(kindle_routes.kindle_client, "register", side_effect=disconnect_meanwhile):
            resp = self._finish()
        self.assertEqual(resp.status_code, 409)
        self.assertFalse(self.svc.get_user_credentials(self.reader.id).get("KINDLE_ADP_TOKEN"))

    def test_newer_sign_in_cancels_an_older_registration(self):
        self._login()
        self._start()
        second = self.app.test_client()
        self._login(second)

        def restart_meanwhile(*_args, **_kwargs):
            self.assertEqual(self._concurrently(second, "/api/kindle/connect/start"), 200)
            return self.creds

        with patch.object(kindle_routes.kindle_client, "register", side_effect=restart_meanwhile):
            self.assertEqual(self._finish().status_code, 409)
        self.assertFalse(self.svc.get_user_credentials(self.reader.id).get("KINDLE_ADP_TOKEN"))
        newer = {**self.creds, "device_name": "Newer"}
        with patch.object(kindle_routes.kindle_client, "register", return_value=newer):
            resp = second.post("/api/kindle/connect/finish", json={"url": LANDING})
        self.assertEqual(resp.get_json(), {"ok": True, "device_name": "Newer"})

    def test_malformed_finish_requests_are_refused_cleanly(self):
        self._login()
        for label, body in (("JSON list", ["https://www.amazon.com/ap/maplanding"]), ("url not text", {"url": 5}),
                            ("bad IPv6 host", {"url": "https://[::1/ap/maplanding?openid.oa2.authorization_code=C"}),
                            ("other site", {"url": "https://evil.example/ap/maplanding?openid.oa2.authorization_code=C"})):
            self._start()
            with self.subTest(label), patch("src.api.kindle_client.requests.post") as post, \
                    self.assertNoLogs("src.web.routes.kindle", level="ERROR"):
                resp = self.client.post("/api/kindle/connect/finish", json=body)
                self.assertEqual(resp.status_code, 400)
                post.assert_not_called()

    def test_start_prunes_expired_sign_ins(self):
        kindle_routes._pending[self.other.id] = ({"serial": "x"}, 0.0)
        self._login()
        self._start()
        self.assertEqual(set(kindle_routes._pending), {self.reader.id})

    def test_state_changing_routes_need_the_csrf_token(self):
        self.app.config["CSRF_ENABLED"] = True
        self._login()
        for path in ("/api/kindle/connect/start", "/api/kindle/connect/finish", "/api/kindle/disconnect"):
            with self.subTest(path=path):
                self.assertEqual(self.client.post(path, json={"url": LANDING}).status_code, 403)
        self.assertEqual(kindle_routes._pending, {})
        self.client.get("/account")
        with self.client.session_transaction() as sess:
            token = sess.get("_csrf_token")
        resp = self.client.post("/api/kindle/connect/start", headers={"X-CSRF-Token": token})
        self.assertEqual(resp.status_code, 200)

    def test_sign_in_is_used_once(self):
        self._login()
        self._start()
        with patch.object(kindle_routes.kindle_client, "register", return_value=self.creds):
            self.assertEqual(self._finish().status_code, 200)
            self.assertEqual(self._finish().status_code, 400)

    def test_finish_without_start_or_after_expiry_is_refused(self):
        self._login()
        with patch.object(kindle_routes.kindle_client, "register", return_value=self.creds) as register:
            self.assertEqual(self._finish().status_code, 400)
            self._start()
            state, _ = kindle_routes._pending[self.reader.id]
            kindle_routes._pending[self.reader.id] = (state, 0.0)
            self.assertEqual(self._finish().status_code, 400)
            self.assertEqual(kindle_routes._registering, {})
        register.assert_not_called()
        self.assertNotIn("KINDLE_ADP_TOKEN", self.svc.get_user_credentials(self.reader.id))

    def test_another_users_sign_in_cannot_be_finished(self):
        self._login()
        self._start()
        other_client = self.app.test_client()
        self._login(other_client, "other")
        with patch.object(kindle_routes.kindle_client, "register", return_value=self.creds) as register:
            resp = other_client.post("/api/kindle/connect/finish", json={"url": LANDING})
        self.assertEqual(resp.status_code, 400)
        register.assert_not_called()
        self.assertIn(self.reader.id, kindle_routes._pending)

    def test_amazon_refusal_and_unusable_key_store_nothing(self):
        self._login()
        for outcome in (KindleAuthError("Amazon refused the device registration (HTTP 400, InvalidValue)"),
                        {**self.creds, "device_private_key": "bm90IGEga2V5"}):
            self._start()
            mock = {"side_effect": outcome} if isinstance(outcome, Exception) else {"return_value": outcome}
            with patch.object(kindle_routes.kindle_client, "register", **mock), \
                    self.assertLogs("src.web.routes.kindle", level="WARNING"):
                resp = self._finish()
            self.assertEqual(resp.status_code, 400)
            self.assertNotIn("bm90IGEga2V5", resp.get_data(as_text=True))
        self.assertNotIn("KINDLE_ADP_TOKEN", self.svc.get_user_credentials(self.reader.id))

    def test_disconnect_clears_device_credentials(self):
        self._login()
        self.svc.set_user_credentials(self.reader.id, {"KINDLE_ADP_TOKEN": "T", "KINDLE_DEVICE_KEY": "K",
                                                       "KINDLE_DEVICE_SERIAL": "S", "KINDLE_DEVICE_NAME": "N"})
        resp = self.client.post("/api/kindle/disconnect")
        self.assertEqual(resp.status_code, 200)
        stored = self.svc.get_user_credentials(self.reader.id)
        self.assertEqual([stored.get(k) for k in kindle_routes.KINDLE_CREDENTIAL_KEYS], ["", "", "", ""])

    def test_test_connection_uses_the_readers_stored_device(self):
        self._login()
        self.svc.set_user_credentials(self.reader.id, {"KINDLE_ENABLED": "true", "KINDLE_ADP_TOKEN": "{enc:TOKENSENTINEL}",
                                                       "KINDLE_DEVICE_KEY": self.creds["device_private_key"]})
        self.svc.set_user_credentials(self.other.id, {"KINDLE_ENABLED": "true", "KINDLE_ADP_TOKEN": "{enc:OTHER}",
                                                      "KINDLE_DEVICE_KEY": "other-key"})
        with patch("src.api.kindle_client.KindleClient") as client:
            client.return_value.list_documents.return_value = {"documents": [{"doc_id": "A"}], "complete": True}
            resp = self.client.post("/api/account/test-connection/kindle", json={"KINDLE_ENABLED": "on"})
        self.assertEqual(resp.get_json(), {"ok": True, "message": "Connected to Amazon Kindle: 1 Send to Kindle document(s)"})
        client.assert_called_once_with({"adp_token": "{enc:TOKENSENTINEL}", "device_private_key": self.creds["device_private_key"]})

    def test_admin_never_falls_back_to_global_kindle_credentials(self):
        os.environ["KINDLE_ADP_TOKEN"] = "{enc:GLOBALSENTINEL}"
        self.client.post("/login", data={"username": "admin", "password": "secret"})
        self.svc.set_user_credentials(self.admin.id, {"KINDLE_ENABLED": "true", "KINDLE_DEVICE_KEY": self.creds["device_private_key"]})
        with patch("src.api.kindle_client.KindleClient") as client:
            resp = self.client.post("/api/account/test-connection/kindle", json={"KINDLE_ENABLED": "on"})
        self.assertEqual(resp.get_json(), {"ok": False, "message": "Connect a Kindle first"})
        client.assert_not_called()
        self.svc.set_setting("KINDLE_ADP_TOKEN", "{enc:GLOBALSENTINEL}")
        self.svc.set_setting("admin_integrations_prefilled_keys", "")  # as on an install upgrading to this version
        from src.db.user_bootstrap import _prefill_admin_integrations_from_global
        _prefill_admin_integrations_from_global(self.svc, self.admin)
        self.assertFalse(self.svc.get_user_credentials(self.admin.id).get("KINDLE_ADP_TOKEN"))

    def test_routes_require_sign_in(self):
        for path in ("/api/kindle/connect/start", "/api/kindle/connect/finish", "/api/kindle/disconnect"):
            with self.subTest(path=path):
                self.assertNotEqual(self.client.post(path).status_code, 200)

    def test_integrations_page_shows_connect_and_connected_states_in_both_interfaces(self):
        self._login()
        for mode in ("classic", "new"):
            with self.subTest(mode=mode):
                self.svc.set_user_credentials(self.reader.id, {"UI_MODE": mode, "KINDLE_ADP_TOKEN": ""})
                html = self.client.get("/account/integrations").get_data(as_text=True)
                self.assertIn('onclick="startKindleConnect()"', html)
                self.assertIn('id="kindle_connected" class="note" hidden', html)
                self.assertRegex(html, r'id="kindle_disconnect"[^>]* hidden')
                self.assertIn("function finishKindleConnect()", html)
                self.svc.set_user_credentials(self.reader.id, {"KINDLE_ADP_TOKEN": "{enc:TOKENSENTINEL}",
                                                               "KINDLE_DEVICE_KEY": "KEYSENTINEL",
                                                               "KINDLE_DEVICE_NAME": "Reader's BookBridge"})
                html = self.client.get("/account/integrations").get_data(as_text=True)
                self.assertIn('id="kindle_connect" hidden', html)
                self.assertNotRegex(html, r'id="kindle_disconnect"[^>]* hidden')
                self.assertIn("Reader&#39;s BookBridge", html)
                self.assertNotIn("TOKENSENTINEL", html)
                self.assertNotIn("KEYSENTINEL", html)

    def test_disconnect_stays_reachable_when_kindle_is_off_server_wide(self):
        import re
        os.environ["KINDLE_ENABLED"] = "false"
        self._login()
        self.svc.set_user_credentials(self.reader.id, {"KINDLE_ENABLED": "true", "KINDLE_ADP_TOKEN": "T", "KINDLE_DEVICE_NAME": "N"})
        for mode in ("classic", "new"):
            with self.subTest(mode=mode):
                self.svc.set_user_credentials(self.reader.id, {"UI_MODE": mode})
                html = self.client.get("/account/integrations").get_data(as_text=True)
                group = re.search(r'<div[^>]*class="group[^"]*"[^>]*>(?:(?!<div[^>]*class="group[ "]).)*?id="kindle_disconnect"', html, re.S)
                self.assertIsNotNone(group)
                self.assertNotIn("group--off", group.group(0).split(">", 1)[0])
                head = html[html.index('id="kindle_disconnect"') - 2000:html.index('id="kindle_disconnect"')]
                self.assertIn("group-head-actions", head)
                self.assertNotIn("group-body", head.split("group-head-actions")[-1])
                self.assertNotRegex(html, r'id="kindle_disconnect"[^>]* hidden')


class KindleConnectionProbeTest(unittest.TestCase):
    def setUp(self):
        self.creds = _creds()

    def _probe(self, enabled=True, token="{enc:TOKENSENTINEL}", key=None, **listing):
        from src.services.integration_connection_probes import _test_kindle
        with patch("src.api.kindle_client.KindleClient.list_documents", **listing) as listed:
            return _test_kindle(enabled, token, self.creds["device_private_key"] if key is None else key), listed

    def test_reports_document_count_from_one_listing(self):
        result, listed = self._probe(return_value={"documents": [{"doc_id": "A"}, {"doc_id": "B"}], "complete": False})
        self.assertEqual(result, {"ok": True, "message": "Connected to Amazon Kindle: 2 Send to Kindle document(s) (first page)"})
        listed.assert_called_once()

    def test_refusals_do_not_call_amazon_when_nothing_to_test(self):
        for kwargs, message in (({"enabled": False}, "Kindle is disabled"), ({"token": ""}, "Connect a Kindle first")):
            result, listed = self._probe(return_value={"documents": [], "complete": True}, **kwargs)
            self.assertEqual(result, {"ok": False, "message": message})
            listed.assert_not_called()

    def test_failures_are_reported(self):
        from src.api.kindle_client import KindleError, KindleRateLimited
        result, _ = self._probe(side_effect=KindleRateLimited(119.2))
        self.assertEqual(result, {"ok": False, "message": "Kindle check deferred, not failed: Amazon allows the next library check in 120 s"})
        result, _ = self._probe(side_effect=KindleError("Amazon returned HTTP 403"))
        self.assertEqual(result, {"ok": False, "message": "Amazon did not accept the Kindle device (Amazon returned HTTP 403)"})
        result, listed = self._probe(key="bm90IGEga2V5", return_value={"documents": [], "complete": True})
        self.assertEqual(result["message"], "The stored Kindle device is unusable; connect the Kindle again")
        listed.assert_not_called()


class KindleSettingRegistrationTest(unittest.TestCase):
    def test_kindle_keys_are_registered_per_user_and_secrets_encrypted(self):
        from src.utils.config_loader import ALL_SETTINGS, DEFAULT_CONFIG
        from src.utils.user_config import PER_USER_CREDENTIAL_KEYS, SERVICE_ENABLE_KEYS, resolve_setting
        self.assertIn("KINDLE_ENABLED", ALL_SETTINGS)
        for key in kindle_routes.KINDLE_CREDENTIAL_KEYS:
            # connect-managed: never a global setting, so neither the Settings save nor bootstrap writes it
            self.assertNotIn(key, ALL_SETTINGS)
            self.assertNotIn(key, DEFAULT_CONFIG)
            self.assertIn(key, PER_USER_CREDENTIAL_KEYS)
            with patch.dict(os.environ, {key: "GLOBAL"}):
                self.assertEqual(resolve_setting({}, key, ""), "")
                self.assertEqual(resolve_setting(None, key, ""), "")
        self.assertEqual(DEFAULT_CONFIG["KINDLE_ENABLED"], "false")
        self.assertIn("KINDLE_ENABLED", SERVICE_ENABLE_KEYS)
        self.assertTrue(secret_store.is_secret_key("KINDLE_ADP_TOKEN"))
        self.assertTrue(secret_store.is_secret_key("KINDLE_DEVICE_KEY"))
        self.assertFalse(secret_store.is_secret_key("KINDLE_DEVICE_NAME"))


if __name__ == "__main__":
    unittest.main()
