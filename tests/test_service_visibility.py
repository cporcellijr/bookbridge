"""Service visibility is saved-setup detection, not a connection probe."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import event

from src.api import kindle_client
from src.db.database_service import DatabaseService
from src.utils.config_loader import ALL_SETTINGS, ConfigLoader
from src.web.service_visibility import reader_service_visibility, server_service_visibility


def _by_key(rows):
    return {row["key"]: row for row in rows}


class TestServiceVisibility(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        env = {key: value for key, value in os.environ.items() if key not in ALL_SETTINGS}
        env["DATA_DIR"] = self.temp.name
        self.env = patch.dict(os.environ, env, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)
        self.db = DatabaseService(str(Path(self.temp.name) / "visibility.db"))
        self.addCleanup(self.db.db_manager.engine.dispose)
        ConfigLoader.bootstrap_config(self.db)
        ConfigLoader.load_settings(self.db)
        self.admin = self.db.create_user("admin", "password", role="admin")
        self.alice = self.db.create_user("alice", "password", role="user")
        self.bob = self.db.create_user("bob", "password", role="user")

    def _settings(self, **values):
        for key, value in values.items():
            self.db.set_setting(key, value)
            os.environ[key] = value

    def test_visibility_table_and_offline_placement(self):
        self._settings(ABS_SERVER="http://abs.example", ABS_KEY="token",
                       BOOKORBIT_ENABLED="on", BOOKORBIT_SERVER="http://orbit.example",
                       BOOKLORE_ENABLED="false", BOOKLORE_SERVER="http://grimmory.example",
                       BOOKLORE_USER="user", BOOKLORE_PASSWORD="password",
                       KAVITA_ENABLED="true", KAVITA_SERVER="http://kavita.example",
                       KAVITA_API_KEY="token")
        rows = _by_key(server_service_visibility(self.db, {"abs": True, "kavita": False,
                                                         "bookorbit": True, "fable": True}))
        self.assertEqual((rows["abs"]["location"], rows["abs"]["status"], rows["abs"]["reachability"]),
                         ("sidebar", "connected", "connected"))
        self.assertEqual((rows["kavita"]["location"], rows["kavita"]["status"], rows["kavita"]["reachability"]),
                         ("sidebar", "unreachable", "unreachable"))
        self.assertEqual((rows["bookorbit"]["location"], rows["bookorbit"]["status"], rows["bookorbit"]["reachability"]),
                         ("sidebar", "incomplete", "unknown"))
        self.assertEqual((rows["booklore"]["location"], rows["booklore"]["status"]),
                         ("gallery", "disabled"))
        self.assertEqual(rows["booklore"]["name"], "Grimmory")
        self.assertEqual((rows["fable"]["location"], rows["fable"]["status"], rows["fable"]["reachability"]),
                         ("gallery", "not configured", "unknown"))
        self.assertEqual(self.db.get_all_settings()["BOOKLORE_PASSWORD"], "password")
        unknown = _by_key(server_service_visibility(self.db))
        self.assertEqual((unknown["kavita"]["location"], unknown["kavita"]["status"],
                          unknown["kavita"]["reachability"]), ("sidebar", "unknown", "unknown"))
        self._settings(BOOKLORE_ENABLED="on")
        self.assertEqual(_by_key(server_service_visibility(self.db))["booklore"]["location"], "sidebar")

    def test_bootstrapped_defaults_and_prefilled_admin_do_not_add_services(self):
        from src.db.user_bootstrap import bootstrap_admin_user

        bootstrap_admin_user(self.db)
        for spelling in ("on", "true"):
            self._settings(ABS_ENABLED=spelling, READEST_ENABLED=spelling)
            with patch.object(kindle_client, "AMAZON_ACCESS_ENABLED", False):
                rows = server_service_visibility(self.db)
                self.assertEqual(len(rows), 15)
                self.assertTrue(all(row["location"] == "gallery" for row in rows))
                self.assertTrue(all(row["status"] == "not configured" for row in rows
                                    if row["key"] != "kindle"))
                self.assertEqual(_by_key(rows)["kindle"]["status"], "disabled")
                own = reader_service_visibility(self.db, self.admin.id)
                self.assertTrue(own)
                self.assertTrue(all(row["location"] == "gallery" for row in own))

    def test_admin_and_readers_have_only_own_connections(self):
        self._settings(BOOKORBIT_ENABLED="on", BOOKORBIT_SERVER="http://orbit.example",
                       BOOKFUSION_ENABLED="true", KOSYNC_ENABLED="on",
                       HARDCOVER_ENABLED="true", STORYGRAPH_ENABLED="false",
                       BOOKORBIT_API_KEY="global-engine-token", BOOKFUSION_ACCESS_TOKEN="global-token",
                       KOSYNC_USER="global-user", KOSYNC_KEY="global-key")
        self.db.set_user_credentials(self.admin.id, {"HARDCOVER_TOKEN": "admin-token", "HARDCOVER_ENABLED": "true"})
        self.db.set_user_credentials(self.alice.id, {"BOOKORBIT_API_KEY": "alice-token", "BOOKORBIT_ENABLED": "on",
                                                     "KOSYNC_USER": "alice-sync", "KOSYNC_KEY": "alice-key",
                                                     "KOSYNC_ENABLED": "true", "STORYGRAPH_SESSION_COOKIE": "saved",
                                                     "STORYGRAPH_REMEMBER_USER_TOKEN": "saved"})
        self.db.set_user_credentials(self.bob.id, {"BOOKFUSION_ACCESS_TOKEN": "bob-token", "BOOKFUSION_ENABLED": "true"})
        def sidebar(user):
            return {row["key"] for row in reader_service_visibility(self.db, user.id)
                    if row["location"] == "sidebar"}
        self.assertEqual(sidebar(self.admin), {"hardcover"})
        self.assertEqual(sidebar(self.alice), {"bookorbit", "kosync"})
        self.assertEqual(sidebar(self.bob), {"bookfusion"})
        for user in (self.admin, self.alice, self.bob):
            self.assertNotIn("storygraph", _by_key(reader_service_visibility(self.db, user.id)))
        server = _by_key(server_service_visibility(self.db))
        self.assertEqual(server["kosync"]["status"], "unknown")
        self.assertEqual(server["bookfusion"]["location"], "sidebar")
        self.assertEqual(server["storygraph"]["status"], "disabled")
        self.assertEqual(self.db.get_user_credentials(self.alice.id)["STORYGRAPH_SESSION_COOKIE"], "saved")
        self.db.set_user_credential(self.bob.id, "BOOKFUSION_ENABLED", "off")
        own = _by_key(reader_service_visibility(self.db, self.bob.id))
        self.assertEqual((own["bookfusion"]["location"], own["bookfusion"]["status"]), ("gallery", "disabled"))
        self.assertEqual(self.db.get_user_credentials(self.bob.id)["BOOKFUSION_ACCESS_TOKEN"], "bob-token")

    def test_builtin_kosync_server_needs_no_reader_login(self):
        self._settings(KOSYNC_ENABLED="on")
        self.assertEqual(os.environ["KOSYNC_SERVER"], "")
        self.assertEqual(_by_key(server_service_visibility(self.db))["kosync"]["status"], "unknown")
        row = _by_key(reader_service_visibility(self.db, self.alice.id))["kosync"]
        self.assertEqual((row["location"], row["status"]), ("gallery", "not configured"))
        self.db.set_user_credential(self.alice.id, "KOSYNC_USER", "alice-sync")
        row = _by_key(reader_service_visibility(self.db, self.alice.id))["kosync"]
        self.assertEqual((row["location"], row["status"]), ("sidebar", "incomplete"))
        self.db.set_user_credential(self.alice.id, "KOSYNC_KEY", "alice-key")
        row = _by_key(reader_service_visibility(self.db, self.alice.id))["kosync"]
        self.assertEqual((row["location"], row["status"]), ("sidebar", "unknown"))
        self._settings(KOSYNC_ENABLED="off")
        self.assertEqual(_by_key(server_service_visibility(self.db))["kosync"]["status"], "disabled")
        self.assertNotIn("kosync", _by_key(reader_service_visibility(self.db, self.alice.id)))

    def test_service_ids_match_existing_reader_connection_tests(self):
        from src.web.account_helpers import _TEST_CONNECTION_FIELDS
        from src.utils.user_config import PER_USER_FIELD_GROUPS

        rows = _by_key(server_service_visibility(self.db))
        self.assertEqual(set(rows), set(_TEST_CONNECTION_FIELDS))
        group_names = {name for name, _fields in PER_USER_FIELD_GROUPS}
        self.assertTrue(all(row["name"] in group_names for row in rows.values()))

    def test_saved_partial_reader_is_not_completed_by_other_account(self):
        self._settings(BOOKLORE_ENABLED="true", BOOKLORE_SERVER="http://grimmory.example",
                       BOOKLORE_PASSWORD="global-password")
        self.db.set_user_credential(self.alice.id, "BOOKLORE_USER", "alice")
        self.db.set_user_credential(self.bob.id, "BOOKLORE_PASSWORD", "bob-password")
        for user in (self.alice, self.bob):
            row = _by_key(reader_service_visibility(self.db, user.id, {"booklore": True}))["booklore"]
            self.assertEqual((row["location"], row["status"], row["reachability"]),
                             ("sidebar", "incomplete", "unknown"))
        self.assertEqual(_by_key(server_service_visibility(self.db))["booklore"]["status"], "incomplete")
        self.assertEqual(_by_key(reader_service_visibility(self.db, self.admin.id))["booklore"]["status"],
                         "not configured")

    def test_kindles_kill_switch_hides_reader_choice_and_keeps_saved_device(self):
        self._settings(KINDLE_ENABLED="on")
        values = {"KINDLE_ADP_TOKEN": "adp", "KINDLE_DEVICE_KEY": "key",
                  "KINDLE_DEVICE_SERIAL": "serial", "KINDLE_ENABLED": "true"}
        self.db.set_user_credentials(self.alice.id, values)
        with patch.object(kindle_client, "AMAZON_ACCESS_ENABLED", False):
            self.assertEqual(_by_key(server_service_visibility(self.db))["kindle"]["status"], "disabled")
            self.assertNotIn("kindle", _by_key(reader_service_visibility(self.db, self.alice.id)))
        with patch.object(kindle_client, "AMAZON_ACCESS_ENABLED", True):
            self.assertEqual(_by_key(reader_service_visibility(self.db, self.alice.id))["kindle"]["location"], "sidebar")
            self.assertEqual(_by_key(reader_service_visibility(self.db, self.bob.id))["kindle"]["location"], "gallery")
        self.assertEqual(self.db.get_user_credentials(self.alice.id), values)

    def test_unset_gate_is_not_off_and_shelfmark_global_gate_is_authoritative(self):
        self._settings(SHELFMARK_ENABLED="on", SHELFMARK_URL="http://shelfmark.example")
        self.db.set_user_credentials(self.alice.id, {"SHELFMARK_USER": "alice", "SHELFMARK_PASSWORD": "pwd"})
        self.db.set_user_credentials(self.bob.id, {"HARDCOVER_TOKEN": "token"})
        os.environ.pop("HARDCOVER_ENABLED")
        self.assertEqual(_by_key(reader_service_visibility(self.db, self.bob.id))["hardcover"]["location"], "sidebar")
        self.assertEqual(_by_key(reader_service_visibility(self.db, self.alice.id))["shelfmark"]["location"], "sidebar")
        self.assertEqual(_by_key(reader_service_visibility(self.db, self.bob.id))["shelfmark"]["location"], "gallery")
        self._settings(SHELFMARK_ENABLED="off")
        self.assertNotIn("shelfmark", _by_key(reader_service_visibility(self.db, self.alice.id)))

    def test_visibility_is_read_only_and_does_not_contact_services(self):
        self._settings(ABS_SERVER="http://abs.example", ABS_KEY="global-token", KOSYNC_ENABLED="on")
        self.db.set_user_credentials(self.alice.id, {"ABS_KEY": "reader-token", "ABS_ENABLED": "on",
                                                     "KOSYNC_USER": "reader", "KOSYNC_KEY": "password"})
        before_settings = self.db.get_all_settings()
        before_creds = {user.id: self.db.get_user_credentials(user.id)
                        for user in (self.admin, self.alice, self.bob)}
        before_env = dict(os.environ)
        statements = []

        def record_statement(conn, cursor, statement, parameters, context, executemany):
            statements.append(statement)
            self.assertTrue(statement.lstrip().upper().startswith("SELECT"), statement)

        event.listen(self.db.db_manager.engine, "before_cursor_execute", record_statement)
        try:
            with patch("requests.sessions.Session.request", side_effect=AssertionError("HTTP called")), \
                 patch("socket.create_connection", side_effect=AssertionError("socket called")):
                self.assertEqual(_by_key(server_service_visibility(self.db))["abs"]["location"], "sidebar")
                self.assertEqual(_by_key(reader_service_visibility(self.db, self.alice.id))["abs"]["location"], "sidebar")
                reader_service_visibility(self.db, self.bob.id)
        finally:
            event.remove(self.db.db_manager.engine, "before_cursor_execute", record_statement)
        self.assertTrue(statements)
        self.assertEqual(self.db.get_all_settings(), before_settings)
        self.assertEqual({user.id: self.db.get_user_credentials(user.id)
                          for user in (self.admin, self.alice, self.bob)}, before_creds)
        self.assertEqual(dict(os.environ), before_env)
