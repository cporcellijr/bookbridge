"""Personal integration placement, saves and recovery actions in the New UI."""
import json
import os
import shutil
import subprocess
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from bs4 import BeautifulSoup
from flask import Flask, Response
from lxml import html
from werkzeug.datastructures import MultiDict
from werkzeug.serving import make_server

from src.api import kindle_client
from src.db.models import Book
from src.sync_manager import SyncManager
from src.utils.config_loader import ALL_SETTINGS, ConfigLoader
from tests import test_ui_new_settings as ui


class TestIntegrationsServiceList(unittest.TestCase):
    def setUp(self):
        env = {key: value for key, value in os.environ.items() if key not in ALL_SETTINGS}
        self.enterContext(patch.dict(os.environ, env, clear=True))
        self.harness = ui.TestP6RenderedRoutes()
        self.harness.setUp()
        self.addCleanup(self.harness.tearDown)
        self.db = self.harness.db
        self.client = self.harness.client
        ConfigLoader.bootstrap_config(self.db)
        ConfigLoader.load_settings(self.db)
        self.alice = self.harness.reader
        self.bob = self.db.create_user("p6-bob", "testpassword", role="user")
        self.second_admin = self.db.create_user("p6-second", "testpassword", role="admin")
        for reader in (self.alice, self.bob, self.harness.admin, self.second_admin):
            self.db.set_user_credential(reader.id, "UI_MODE", "new")
        self.login(self.alice)

    def login(self, reader):
        self.client.get("/logout")
        self.harness.login(reader.username)

    def seed(self, **values):
        for key, value in values.items():
            self.db.set_setting(key, value)
            os.environ[key] = value

    def offer(self, spelling="on"):
        self.seed(BOOKORBIT_ENABLED=spelling, BOOKORBIT_SERVER="http://orbit.example",
                  KOSYNC_ENABLED=spelling, HARDCOVER_ENABLED=spelling)

    def page(self):
        response = self.client.get("/account/integrations")
        self.assertEqual(response.status_code, 200)
        return BeautifulSoup(response.get_data(as_text=True), "html.parser")

    def links(self, page):
        return {link["data-integration"]: link for link in page.select("[data-integration]")}

    def gallery(self, page):
        return {entry.strong.get_text(strip=True): entry
                for entry in page.select("[data-gallery-integration]")}

    def sidebar(self, page):
        return {name for name, link in self.links(page).items() if not link.has_attr("hidden")}

    def save(self, page, status=200, **changes):
        form = html.fromstring(str(page)).get_element_by_id("integrations-form")
        data = MultiDict(form.form_values())
        for key, value in changes.items():
            if value is None:
                data.poplist(key)
            else:
                data.setlist(key, [value])
        response = self.client.post("/account/integrations", data=data)
        self.assertEqual(response.status_code, status)
        return self.page()

    def test_audiobook_discovery_card_is_a_setting_not_an_unavailable_service(self):
        """#698: the auto-link card holds a preference, so it is never shown as a switched-off service."""
        for spelling in ("on", "true"):
            page = self.page()
            field = page.select_one('input[name="AUDIO_AUTOLINK_ENABLED"]')
            self.assertIsNotNone(field)
            group = field.find_parent(class_="group")
            self.assertNotIn("group--off", group.get("class", []))
            self.save(page, AUDIO_AUTOLINK_ENABLED=spelling)
            self.assertEqual(self.db.get_user_credentials(self.alice.id).get("AUDIO_AUTOLINK_ENABLED"), "true")

    def context(self):
        return json.loads(self.page().select_one("#bb-setting-context").string)

    def test_audio_context_uses_only_the_readers_claimed_books_and_connections(self):
        self.offer()
        self.seed(SHARE_ALL_BOOKS_WITH_ALL_USERS="false")
        self.db.save_book(Book(abs_id="reader-ebook", sync_mode="ebook_only", user_id=self.alice.id))
        self.db.save_book(Book(abs_id="other-audio", sync_mode="audiobook_only", user_id=self.bob.id))
        self.assertTrue(self.db.has_audio_books())
        self.assertFalse(self.db.has_audio_books(self.alice.id))
        self.assertTrue(self.db.has_audio_books(self.bob.id))
        self.assertTrue(self.context()["EBOOK_HIGHLIGHT_TO_AUDIO_BOOKMARK"]["hidden"])
        self.login(self.bob)
        self.assertFalse(self.context()["EBOOK_HIGHLIGHT_TO_AUDIO_BOOKMARK"]["hidden"])
        self.login(self.alice)
        self.db.link_user_book(self.alice.id, "other-audio")
        self.assertFalse(self.context()["EBOOK_HIGHLIGHT_TO_AUDIO_BOOKMARK"]["hidden"])

    def test_context_fail_open_and_validation_failure(self):
        self.offer()
        with patch.object(self.db, "has_audio_books", side_effect=RuntimeError("context failed")):
            with self.assertLogs(level="WARNING") as logs:
                self.assertEqual(self.context(), {})
            self.assertTrue(any("Could not determine integration setting context" in line for line in logs.output))
            self.assertTrue(any(record.exc_info for record in logs.records))
        response = self.client.post("/account/integrations", data={"BOOKORBIT_LIBRARY_ID": "bad"})
        self.assertEqual(response.status_code, 400)
        page = BeautifulSoup(response.data, "html.parser")
        self.assertEqual(json.loads(page.select_one("#bb-setting-context").string), {})

    def test_context_does_not_give_reader_admin_settings(self):
        self.assertNotIn("CTC_ENABLED", self.context())
        response = self.client.get("/settings#CTC_ENABLED")
        self.assertNotEqual(response.status_code, 200)
        self.assertIn("maySearchSettings: false", str(self.page()))

    def test_two_readers_placement_changes_only_after_own_save(self):
        for spelling in ("on", "true"):
            self.offer(spelling)
            self.db.set_user_credentials(self.alice.id, {
                "BOOKORBIT_ENABLED": spelling, "BOOKORBIT_API_KEY": "alice-secret",
                "KOSYNC_ENABLED": spelling, "KOSYNC_USER": "alice-unique-login", "KOSYNC_KEY": "secret"})
            self.db.set_user_credentials(self.bob.id, {
                "HARDCOVER_ENABLED": spelling, "HARDCOVER_TOKEN": "bob-secret"})
            self.login(self.alice)
            page = self.page()
            self.assertEqual(self.sidebar(page), {"BookOrbit", "KOReader / KoSync"})
            self.assertIn("Hardcover", self.gallery(page))
            self.assertNotIn("bob-secret", str(page))
            self.login(self.bob)
            page = self.page()
            self.assertEqual(self.sidebar(page), {"Hardcover"})
            self.assertIn("BookOrbit", self.gallery(page))
            self.assertNotIn("alice-unique-login", str(page))
        page = self.save(page, HARDCOVER_ENABLED=None)
        self.assertEqual(self.sidebar(page), set())
        self.assertEqual(self.gallery(page)["Hardcover"].select_one(".settings-gallery-status").text, "Disabled")
        self.login(self.alice)
        self.assertEqual(self.sidebar(self.page()), {"BookOrbit", "KOReader / KoSync"})

    def test_server_off_and_killed_kindle_recovery(self):
        self.offer()
        self.seed(BOOKORBIT_ENABLED="off", SHELFMARK_ENABLED="off", KINDLE_ENABLED="on")
        self.db.set_user_credentials(self.alice.id, {"KINDLE_ADP_TOKEN": "saved-device",
                                                     "KINDLE_ENABLED": "true"})
        with patch.object(kindle_client, "AMAZON_ACCESS_ENABLED", False):
            page = self.page()
            for name in ("BookOrbit", "Shelfmark"):
                self.assertNotIn(name, self.links(page))
                self.assertNotIn(name, self.gallery(page))
                self.assertIn(name, page.select_one(".integrations-off-summary").text)
            self.assertIn("Kindle", self.sidebar(page))
            self.assertNotIn("Kindle", self.gallery(page))
            self.assertFalse(page.select_one("#kindle_disconnect").has_attr("hidden"))
            self.login(self.bob)
            self.assertNotIn("Kindle", self.links(self.page()))
            self.login(self.alice)
            self.seed(KINDLE_ENABLED="false")
            self.assertIn("Kindle", self.sidebar(self.page()))
            response = self.client.post("/api/kindle/disconnect")
            self.assertEqual(response.status_code, 200)
            self.assertTrue(response.get_json()["ok"])
            self.assertNotIn("Kindle", self.links(self.page()))

    def test_failed_save_partial_and_complete_setup(self):
        self.offer()
        page = self.page()
        self.assertIn("BookOrbit", self.gallery(page))
        page = self.save(page, status=400, BOOKORBIT_ENABLED="on", BOOKORBIT_USER="partial",
                         BOOKORBIT_LIBRARY_ID="bad")
        self.assertIn("BookOrbit", self.gallery(page))
        self.assertNotIn("BookOrbit", self.sidebar(page))
        page = self.save(page, BOOKORBIT_ENABLED="on", BOOKORBIT_USER="partial")
        link = self.links(page)["BookOrbit"]
        self.assertFalse(link.has_attr("hidden"))
        self.assertEqual(link.select_one(".settings-incomplete").text, "Incomplete setup")
        page = self.save(page, BOOKORBIT_PASSWORD="password")
        self.assertIn("BookOrbit", self.sidebar(page))
        self.assertIsNone(self.links(page)["BookOrbit"].select_one(".settings-incomplete"))

    def test_unrelated_save_preserves_hidden_group_values_and_checkbox_states(self):
        self.offer()
        self.seed(KOSYNC_ENABLED="off")
        hidden = {"BOOKORBIT_ENABLED": "false", "BOOKORBIT_USER": "saved-login",
                  "BOOKORBIT_PASSWORD": "saved-secret", "BOOKORBIT_ADOPT_REQUESTS": "true",
                  "BOOKORBIT_PAIR_ABS_COPY": "false", "BOOKORBIT_LIBRARY_ID": "12, 14",
                  "BOOKORBIT_RESET_MODE": "state", "KOSYNC_ENABLED": "true",
                  "KOSYNC_USER": "saved-sync", "KOSYNC_KEY": "saved-key"}
        self.db.set_user_credentials(self.alice.id, hidden)
        page = self.page()
        self.assertIn("BookOrbit", self.gallery(page))
        self.assertNotIn("KOReader / KoSync", self.links(page))
        self.assertTrue(page.select_one('[name="BOOKORBIT_RESET_MODE"]').find_parent(
            attrs={"data-integration-panel": "gallery"}).has_attr("hidden"))
        self.save(page, HIGHLIGHTS_EXPORT_ENABLED="on")
        after = self.db.get_user_credentials(self.alice.id)
        self.assertEqual({key: after.get(key) for key in hidden}, hidden)
        self.assertEqual(after["HIGHLIGHTS_EXPORT_ENABLED"], "true")

    def test_primary_admin_only_inherits_global_setup_and_settings_is_separate(self):
        self.offer()
        self.seed(BOOKORBIT_API_KEY="global-token", KOSYNC_USER="global-login", KOSYNC_KEY="global-key")
        self.db.set_user_credential(self.harness.admin.id, "KOSYNC_USER", "")
        self.db.set_user_credentials(self.bob.id, {"HARDCOVER_ENABLED": "on", "HARDCOVER_TOKEN": "bob-token"})
        self.login(self.harness.admin)
        self.assertEqual(self.sidebar(self.page()), {"BookOrbit", "KOReader / KoSync"})
        server_before = BeautifulSoup(self.client.get("/settings").data, "html.parser")
        self.assertEqual(server_before.select_one('[data-tab="hardcover"]')["data-placement"], "sidebar")
        for reader in (self.second_admin, self.alice):
            self.login(reader)
            page = self.page()
            self.assertEqual(self.sidebar(page), set())
            self.assertNotIn("global-login", str(page))
            self.assertNotIn("global-token", str(page))
        self.login(self.harness.admin)
        self.page()
        server_after = BeautifulSoup(self.client.get("/settings").data, "html.parser")
        self.assertEqual({link["data-tab"]: link["data-placement"] for link in server_before.select("[data-placement]")},
                         {link["data-tab"]: link["data-placement"] for link in server_after.select("[data-placement]")})

    def test_detection_failure_and_classic_and_admin_editor_unchanged(self):
        self.offer()
        self.seed(STORYTELLER_ENABLED="off")
        with patch("src.web.service_visibility.reader_service_visibility", side_effect=RuntimeError("boom")):
            page = self.page()
            self.assertIn("BookOrbit", self.sidebar(page))
            self.assertNotIn("Storyteller", self.links(page))
            self.assertNotIn("Storyteller", self.gallery(page))
        self.db.set_user_credential(self.alice.id, "UI_MODE", "classic")
        with patch("src.web.service_visibility.reader_service_visibility", side_effect=AssertionError("Classic must not detect")) as detect:
            self.assertIsNone(self.page().select_one("[data-gallery-integration]"))
            detect.assert_not_called()
        self.login(self.harness.admin)
        with patch("src.web.service_visibility.reader_service_visibility", side_effect=AssertionError("Admin editor must not detect")) as detect:
            response = self.client.get(f"/admin/users/{self.alice.id}/integrations")
            self.assertEqual(response.status_code, 200)
            self.assertIsNone(BeautifulSoup(response.data, "html.parser").select_one("[data-gallery-integration]"))
            detect.assert_not_called()

    def test_reset_preview_uses_own_ebook_and_audio_links_and_mode(self):
        manager = SimpleNamespace(database_service=self.db,
                                  _reset_applicable_clients=SyncManager._reset_applicable_clients)
        manager._linked_bookorbit_reset_sides = lambda book, uid: SyncManager._linked_bookorbit_reset_sides(manager, book, uid)
        self.harness.mock.mock_sync_manager.bookorbit_reset_applies.side_effect = (
            lambda book, uid, clients: SyncManager.bookorbit_reset_applies(manager, book, uid, clients))
        # No BookOrbit clients: only each reader's own links decide.
        self.harness.mock.mock_user_client_registry.get_clients.return_value.sync_clients = {}
        self.db.set_user_credential(self.alice.id, "BOOKORBIT_RESET_MODE", "state")
        for side in ("ebook", "audio"):
            book_id = "shared-" + side
            source = {"ebook_source": "BookOrbit"} if side == "ebook" else {"audio_source": "BookOrbit"}
            self.db.save_book(Book(abs_id=book_id, abs_title=book_id, user_id=self.alice.id,
                                   sync_mode="ebook_only" if side == "ebook" else "audiobook_only", **source))
            self.db.link_user_book(self.bob.id, book_id)
            self.db.set_user_bookorbit_link(self.alice.id, book_id, **{side + "_id": "123"})
            for reader, linked, mode in ((self.alice, True, "state"), (self.bob, False, "progress")):
                self.login(reader)
                response = self.client.get(f"/api/books/{book_id}/reset-preview")
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.get_json(), {"mode": mode, "bookorbit_linked": linked})
                self.assertEqual(response.headers["Cache-Control"], "no-store")

    def test_headless_gallery_cancel_show_all_and_mobile(self):
        import sys
        node = shutil.which("node")
        if sys.platform == "linux":
            fallback = shutil.which("google-chrome") or shutil.which("chromium")
        else:
            fallback = shutil.which("chromium") or shutil.which("google-chrome")
        chrome = next((str(path) for path in (
            Path("C:/Program Files/Google/Chrome/Application/chrome.exe"),
            Path("C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe"),
        ) if path.is_file()), fallback)
        if not node or not chrome:
            self.skipTest("Chrome/Edge/Chromium and Node 24 required for browser check")
        if subprocess.run([node, "-e", "process.exit(typeof WebSocket === 'function' ? 0 : 1)"],
                          capture_output=True, timeout=10).returncode:
            self.skipTest("Node WebSocket unavailable")
        self.offer()
        self.seed(KOSYNC_ENABLED="false")
        self.db.set_user_credentials(self.alice.id, {"BOOKORBIT_ENABLED": "false",
                                                    "BOOKORBIT_USER": "saved-login",
                                                    "BOOKORBIT_RESET_MODE": "state",
                                                    "BOOKORBIT_ADOPT_REQUESTS": "true"})
        rendered = self.client.get("/account/integrations").get_data(as_text=True)
        fixture = Flask(__name__, static_folder=str(ui.ROOT / "static"))
        fixture.add_url_rule("/account/integrations", endpoint="integrations",
                             view_func=lambda: Response(rendered, mimetype="text/html"))
        fixture.add_url_rule("/api/me/books", endpoint="books", view_func=lambda: {"books": []})
        server = make_server("127.0.0.1", 0, fixture, threaded=True)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            result = subprocess.run(
                [node, str(ui.ROOT / "tests/test_integrations_service_list_browser.js"),
                 chrome, str(Path(self.harness.temp) / "browser-profile"),
                 f"http://127.0.0.1:{server.server_port}"],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=90)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            form = MultiDict(json.loads(result.stdout.strip()))
            self.assertEqual(form["BOOKORBIT_USER"], "saved-login")
            self.assertEqual(form["BOOKORBIT_RESET_MODE"], "state")
            self.assertIn("BOOKORBIT_ADOPT_REQUESTS", form)
            self.assertNotIn("BOOKORBIT_ENABLED", form)
            response = self.client.post("/account/integrations", data=form)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(self.db.get_user_credential(self.alice.id, "BOOKORBIT_RESET_MODE"), "state")
            self.assertEqual(self.db.get_user_credential(self.alice.id, "HIGHLIGHTS_EXPORT_ENABLED"), "true")
        finally:
            server.shutdown()
            thread.join(timeout=5)
            server.server_close()
