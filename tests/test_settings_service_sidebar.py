"""Regression checks for the server-owned New UI service placement."""
import json
import os
import unittest
from unittest.mock import patch

from bs4 import BeautifulSoup
from werkzeug.datastructures import MultiDict

from src.db.models import Book
from src.utils.config_loader import ALL_SETTINGS, ConfigLoader
from tests import test_ui_new_settings as ui


TABS = {
    "audiobookshelf": "abs", "koreader": "kosync", "storyteller": "storyteller",
    "grimmory": "booklore", "bookfusion": "bookfusion", "kindle": "kindle",
    "bookorbit": "bookorbit", "kavita": "kavita", "readest": "readest",
    "cwa": "cwa", "hardcover": "hardcover", "storygraph": "storygraph",
    "goodreads": "goodreads", "fable": "fable",
}


def browser_form(page):
    """Collect successful controls from the entire application form in DOM order."""
    result = MultiDict()
    for control in page.select("#settingsForm input, #settingsForm select, #settingsForm textarea"):
        name = control.get("name")
        if not name or control.has_attr("disabled"):
            continue
        kind = control.get("type", "text")
        if kind in ("checkbox", "radio") and not control.has_attr("checked"):
            continue
        if kind in ("submit", "button", "reset", "file"):
            continue
        if control.name == "select":
            options = control.select("option[selected]") or control.select("option")[:1]
            for option in options:
                result.add(name, option.get("value", option.get_text()))
        elif control.name == "textarea":
            result.add(name, control.get_text())
        else:
            result.add(name, control.get("value", "on" if kind in ("checkbox", "radio") else ""))
    return result


class TestSettingsServiceSidebar(unittest.TestCase):
    def setUp(self):
        env = {key: value for key, value in os.environ.items() if key not in ALL_SETTINGS}
        self.enterContext(patch.dict(os.environ, env, clear=True))
        self.harness = ui.TestP6RenderedRoutes()
        self.harness.setUp()
        self.addCleanup(self.harness.tearDown)
        self.db = self.harness.db
        self.client = self.harness.client
        self.harness.db.set_user_credential(self.harness.admin.id, "UI_MODE", "new")
        ConfigLoader.bootstrap_config(self.db)
        ConfigLoader.load_settings(self.db)
        self.harness.login(self.harness.admin.username)

    def seed(self, **values):
        for key, value in values.items():
            self.db.set_setting(key, value)
            os.environ[key] = value

    def page(self):
        response = self.client.get("/settings")
        self.assertEqual(response.status_code, 200)
        return BeautifulSoup(response.get_data(as_text=True), "html.parser")

    def assert_placement(self, page, sidebar):
        links = page.select(".settings-service-tab")
        self.assertEqual({link["data-tab"]: link["data-connection-key"] for link in links}, TABS)
        self.assertEqual({link["data-tab"] for link in links if not link.has_attr("hidden")}, set(sidebar))
        self.assertEqual({link["data-tab"] for link in links if link["data-placement"] == "sidebar"}, set(sidebar))
        self.assertEqual({entry["data-gallery-tab"] for entry in page.select("[data-gallery-tab]")}, set(TABS) - set(sidebar))
        self.assertEqual({panel["data-service-page"] for panel in page.select("[data-service-page]")}, set(TABS))
        self.assertIsNotNone(page.select_one('[data-tab="add_service"]'))

    def save(self, page, **changes):
        data = browser_form(page)
        for key, value in changes.items():
            if value is None:
                data.poplist(key)
            else:
                data.setlist(key, [value])
        response = self.client.post("/settings", data=data)
        self.assertIn(response.status_code, (200, 302))
        return self.page()

    def context(self, page=None):
        return json.loads((page or self.page()).select_one("#bb-setting-context").string)

    def test_context_is_install_wide_and_recomputed_after_book_or_service_setup(self):
        self.seed(SHARE_ALL_BOOKS_WITH_ALL_USERS="false")
        self.db.save_book(Book(abs_id="context-ebook", sync_mode="ebook_only",
                               user_id=self.harness.reader.id))
        self.assertFalse(self.db.has_audio_books())
        self.assertTrue(self.context()["CTC_ENABLED"]["hidden"])
        self.assertTrue(self.context()["HARDCOVER_ANNOTATION_SYNC"]["hidden"])
        for spelling in ("on", "true"):
            self.seed(HARDCOVER_ENABLED=spelling)
            self.assertFalse(self.context()["HARDCOVER_ANNOTATION_SYNC"]["hidden"])
        self.db.save_book(Book(abs_id="context-audio", sync_mode="audiobook_only",
                               user_id=self.harness.reader.id))
        self.assertTrue(self.db.has_audio_books())
        self.assertFalse(self.context()["CTC_ENABLED"]["hidden"])

    def test_context_map_failure_and_validation_error_show_all_rows(self):
        with patch.object(self.db, "has_audio_books", side_effect=RuntimeError("context failed")):
            with self.assertLogs(level="WARNING") as logs:
                self.assertEqual(self.context(), {})
            self.assertTrue(any("Could not determine setting context" in line for line in logs.output))
            self.assertTrue(any(record.exc_info for record in logs.records))
        with self.client.session_transaction() as session:
            session["is_error"] = True
        self.assertEqual(self.context(), {})

    def test_classic_never_computes_context_map(self):
        self.db.set_user_credential(self.harness.admin.id, "UI_MODE", "classic")
        with patch.object(self.db, "has_audio_books", side_effect=AssertionError("Classic context read")) as read:
            self.assertIsNone(self.page().select_one("#bb-setting-context"))
            read.assert_not_called()

    def test_fresh_and_existing_install_placement_each_get(self):
        for spelling in ("on", "true"):
            with self.subTest(spelling=spelling):
                self.seed(ABS_ENABLED=spelling, READEST_ENABLED=spelling)
                self.assert_placement(self.page(), set())
        self.seed(ABS_SERVER="http://abs.example", ABS_KEY="token",
                  KOSYNC_ENABLED="on", BOOKLORE_ENABLED="true",
                  BOOKLORE_SERVER="http://grimmory.example")
        self.assert_placement(self.page(), {"audiobookshelf", "koreader", "grimmory"})

    def test_failed_save_and_partial_then_complete_setup(self):
        page = self.page()
        self.assert_placement(page, set())
        # The production CSRF guard rejects before any settings write.
        self.harness.app.config["CSRF_ENABLED"] = True
        before = self.db.get_all_settings()
        response = self.client.post("/settings", data={"BOOKORBIT_ENABLED": "on"})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(before, self.db.get_all_settings())
        self.assert_placement(self.page(), set())
        self.harness.app.config["CSRF_ENABLED"] = False
        page = self.save(self.page(), BOOKORBIT_ENABLED="on")
        self.assert_placement(page, {"bookorbit"})
        self.assertEqual(page.select_one('[data-tab="bookorbit"] .settings-incomplete').get_text(strip=True),
                         "Incomplete setup")
        self.db.set_user_credential(self.harness.reader.id, "BOOKORBIT_API_KEY", "reader-token")
        page = self.save(page, BOOKORBIT_SERVER="http://orbit.example")
        self.assert_placement(page, {"bookorbit"})
        self.assertIsNone(page.select_one('[data-tab="bookorbit"] .settings-incomplete'))

    def test_disabled_service_retains_values_and_restores_after_save(self):
        self.seed(KAVITA_ENABLED="false", KAVITA_SERVER="http://kavita.example",
                  KAVITA_WEB_URL="http://reader.example", KAVITA_API_KEY="saved-token")
        page = self.page()
        self.assert_placement(page, set())
        self.assertEqual(page.select_one('[data-gallery-tab="kavita"] .settings-gallery-status').get_text(strip=True), "Disabled")
        self.assertEqual(page.select_one('[name="KAVITA_SERVER"]')["value"], "http://kavita.example")
        self.assertFalse(page.select_one('[name="KAVITA_ENABLED"]').has_attr("checked"))
        page = self.save(page, KAVITA_ENABLED="on")
        self.assert_placement(page, {"kavita"})
        self.assertEqual(self.db.get_all_settings()["KAVITA_API_KEY"], "saved-token")
        self.assertEqual(self.db.get_all_settings()["KAVITA_WEB_URL"], "http://reader.example")

    def test_unrelated_save_preserves_hidden_service_values_and_checkbox_states(self):
        self.seed(BOOKORBIT_ENABLED="false", BOOKORBIT_SERVER="http://orbit.example",
                  BOOKORBIT_WEB_URL="http://reader.example", BOOKORBIT_READING_WATCH_ENABLED="true",
                  KAVITA_ENABLED="false", KAVITA_SERVER="http://kavita.example",
                  ABS_ONLY_SEARCH_IN_ABS_LIBRARY_ID="true", ABS_COLLECTION_RECONCILE="false",
                  HARDCOVER_GRIMMORY_LIST_PREFIX="Grimmory:", DIAGNOSTICS_PROMPTED="true",
                  LLM_EMBED_MODEL="nomic-embed-text", LLM_CHAT_MODEL="qwen2.5:14b")
        page = self.page()
        self.assert_placement(page, set())
        before = self.db.get_all_settings()
        hidden_keys = {field["name"] for field in page.select("[data-service-page] [name]")}
        hidden_keys.update({"BOOKORBIT_API_KEY", "KAVITA_API_KEY"})
        self.assertIn("BOOKORBIT_READING_WATCH_ENABLED", hidden_keys)
        self.assertIn("ABS_ONLY_SEARCH_IN_ABS_LIBRARY_ID", hidden_keys)
        self.save(page, JOB_MAX_RETRIES="4")
        after = self.db.get_all_settings()
        self.assertEqual(after["JOB_MAX_RETRIES"], "4")
        self.assertEqual({key: before.get(key) for key in hidden_keys},
                         {key: after.get(key) for key in hidden_keys})
        before["JOB_MAX_RETRIES"] = "4"
        self.assertEqual({key: (before.get(key), after.get(key)) for key in before.keys() | after.keys()
                          if before.get(key) != after.get(key)}, {})

    def test_existing_default_prefix_normalization_is_identical_in_both_interfaces(self):
        for mode in ("classic", "new"):
            with self.subTest(mode=mode):
                self.seed(HARDCOVER_GRIMMORY_LIST_PREFIX="Grimmory: ")
                self.db.set_user_credential(self.harness.admin.id, "UI_MODE", mode)
                self.save(self.page(), JOB_MAX_RETRIES="4")
                self.assertEqual(self.db.get_all_settings()["HARDCOVER_GRIMMORY_LIST_PREFIX"], "Grimmory:")

    def test_headless_gallery_navigation_show_all_search_hash_and_mobile(self):
        import shutil
        import subprocess
        import threading
        from pathlib import Path
        import json
        from flask import Flask, Response, request
        from werkzeug.serving import make_server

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
        html = self.client.get("/settings").get_data(as_text=True)
        # A browser normally receives these canonical values after the first save.
        # The unchanged shared form normalizes some bootstrap values, including
        # the built-in KoSync URL, even if its service is disabled.
        self.seed(KOSYNC_SERVER="http://127.0.0.1:5757",
                  HARDCOVER_GRIMMORY_LIST_PREFIX="Grimmory:", DIAGNOSTICS_PROMPTED="true",
                  LLM_EMBED_MODEL="nomic-embed-text", LLM_CHAT_MODEL="qwen2.5:14b",
                  BOOKORBIT_ENABLED="false", BOOKORBIT_SERVER="http://orbit.example",
                  BOOKORBIT_READING_WATCH_ENABLED="true", KAVITA_ENABLED="false",
                  KAVITA_SERVER="http://kavita.example", KINDLE_POLL_SECONDS="333",
                  WHISPER_CPP_TIMEOUT="650")
        canonical = self.client.get("/settings").get_data(as_text=True)
        before = self.db.get_all_settings()
        self.db.save_book(Book(abs_id="browser-audio", sync_mode="audiobook_only"))
        audio = self.client.get("/settings").get_data(as_text=True)
        personal = self.client.get("/account/integrations").get_data(as_text=True)
        # Serve the real rendered HTML and repo assets, with no production API access.
        fixture = Flask(__name__, static_folder=str(ui.ROOT / "static"))
        fixture.add_url_rule("/settings", endpoint="settings",
                             view_func=lambda: Response(audio if request.args.get("audio") else
                                                        canonical if request.args.get("canonical") else html,
                                                        mimetype="text/html"))
        fixture.add_url_rule("/account/integrations", endpoint="integrations",
                             view_func=lambda: Response(personal, mimetype="text/html"))
        fixture.add_url_rule("/api/me/books", endpoint="books", view_func=lambda: {"books": []})
        server = make_server("127.0.0.1", 0, fixture, threaded=True)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            result = subprocess.run(
                [node, str(ui.ROOT / "tests/test_settings_service_sidebar_browser.js"),
                 chrome, str(Path(self.harness.temp) / "browser-profile"),
                 f"http://127.0.0.1:{server.server_port}"],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=90,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            form = MultiDict(json.loads(result.stdout.strip()))
            self.assertIn("BOOKORBIT_READING_WATCH_ENABLED", form)
            self.assertNotIn("BOOKORBIT_ENABLED", form)
            self.assertEqual(form["BOOKORBIT_SERVER"], "http://orbit.example")
            self.assertEqual(form["JOB_MAX_RETRIES"], "4")
            response = self.client.post("/settings", data=form)
            self.assertIn(response.status_code, (200, 302))
            after = self.db.get_all_settings()
            before["JOB_MAX_RETRIES"] = "4"
            self.assertEqual({key: (before.get(key), after.get(key)) for key in before.keys() | after.keys()
                              if before.get(key) != after.get(key)}, {})
        finally:
            server.shutdown()
            thread.join(timeout=5)
            server.server_close()

    def test_failed_detection_still_opens_settings_with_every_service(self):
        with patch("src.web.routes.settings.server_service_visibility", side_effect=RuntimeError("boom")):
            self.assert_placement(self.page(), TABS)

    def test_classic_keeps_all_service_sections_without_adaptive_navigation(self):
        with patch("src.web.routes.settings.server_service_visibility", side_effect=AssertionError("Classic must not detect placement")):
            self.db.set_user_credential(self.harness.admin.id, "UI_MODE", "classic")
            page = self.page()
        self.assertEqual({section["data-svc"].split()[0] for section in page.select(".settings-section[data-svc]")}, set(TABS))
        self.assertIsNone(page.select_one("[data-gallery-tab]"))
        self.assertIsNone(page.select_one("#settings-show-all"))
