"""The shipped Kindle kill switch: no request reaches Amazon and the pages say why."""
import os
import unittest
from unittest.mock import MagicMock

import pytest

from src.api import kindle_client
from src.services import kindle_discovery
from tests import test_kindle_connect as connect_tests

pytestmark = pytest.mark.kindle_shipped_off


class KindleKillSwitchTest(unittest.TestCase):
    setUpClass = connect_tests.KindleConnectRoutesTest.setUpClass
    setUp = connect_tests.KindleConnectRoutesTest.setUp
    tearDown = connect_tests.KindleConnectRoutesTest.tearDown
    _login = connect_tests.KindleConnectRoutesTest._login

    def _connect_reader(self):
        self.svc.set_user_credentials(self.reader.id, {
            "KINDLE_ENABLED": "true", "KINDLE_ADP_TOKEN": "TOKEN", "KINDLE_DEVICE_KEY": "KEY",
            "KINDLE_DEVICE_SERIAL": "ab" * 16, "KINDLE_DEVICE_NAME": "Reader's BookBridge"})

    def test_ships_switched_off(self):
        self.assertFalse(kindle_client.AMAZON_ACCESS_ENABLED)

    def test_sign_in_and_requests_never_reach_amazon(self):
        with self.assertRaises(kindle_client.KindleDisabled):
            kindle_client.register(connect_tests.LANDING, {})
        session = MagicMock()
        client = kindle_client.KindleClient(connect_tests._creds(), session=session)
        with self.assertRaises(kindle_client.KindleDisabled):
            client.list_documents()
        session.request.assert_not_called()
        session.get.assert_not_called()
        session.post.assert_not_called()

    def test_a_connected_reader_has_no_device(self):
        self._connect_reader()
        self.assertIsNone(kindle_discovery.connected_device(self.svc, self.reader.id))

    def test_connect_is_refused_with_the_reason(self):
        self._login()
        resp = self.client.post("/api/kindle/connect/start")
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.get_json(), {"ok": False, "message": kindle_client.DISABLED_MESSAGE})

    def test_connection_probe_reports_the_switch(self):
        from src.services.integration_connection_probes import _test_kindle
        self.assertEqual(_test_kindle(True, "TOKEN", "KEY"), {"ok": False, "message": kindle_client.DISABLED_MESSAGE})

    def test_integrations_page_hides_kindle_controls_but_keeps_disconnect(self):
        self._connect_reader()
        self._login()
        for mode in ("classic", "new"):
            with self.subTest(mode=mode):
                self.svc.set_user_credentials(self.reader.id, {"UI_MODE": mode})
                html = self.client.get("/account/integrations").get_data(as_text=True)
                self.assertIn('id="kindle_blocked_notice"', html)
                notice_end = html.index('id="kindle_blocked_notice"')
                self.assertRegex(html[notice_end:html.index('onclick="startKindleConnect()"')],
                                 r'</div>\s*<div hidden>')
                self.assertNotRegex(html, r'id="kindle_disconnect"[^>]* hidden')
                self.assertIn("!books.hidden && !true)", html)

    def test_settings_page_shows_the_notice_instead_of_the_toggle(self):
        os.environ["KINDLE_ENABLED"] = "true"
        self.client.post("/login", data={"username": "admin", "password": "secret"})
        html = self.client.get("/settings").get_data(as_text=True)
        self.assertIn('id="kindle_blocked_notice"', html)
        self.assertNotIn('id="toggle_kindle"', html)
        self.assertNotIn('id="kindle_body"', html)


if __name__ == "__main__":
    unittest.main()
