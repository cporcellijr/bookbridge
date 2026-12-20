
import unittest
import tempfile
import os
import re
from pathlib import Path
from unittest.mock import Mock, patch
import sys

# Add project root to Python path
sys.path.insert(0, str(Path(__file__).parent.parent))

class MockContainer:
    """Mock container for testing."""
    def __init__(self):
        self.mock_database_service = Mock()
        self.mock_sync_manager = Mock()
        self.mock_sync_manager.get_abs_title.return_value = 'Test'
        
    def database_service(self): return self.mock_database_service
    def sync_manager(self): return self.mock_sync_manager
    def forge_service(self): return Mock()
    def abs_client(self): return Mock()
    def booklore_client(self): return Mock()
    def bookfusion_client(self): return Mock()
    def storyteller_client(self): return Mock()
    def hardcover_client(self): return Mock()
    def storygraph_client(self): return Mock()
    def transcriber(self): return Mock()
    def ebook_parser(self): return Mock()
    def sync_clients(self): return {}
    def data_dir(self): return Path(tempfile.gettempdir())
    def books_dir(self): return Path(tempfile.gettempdir())
    def epub_cache_dir(self): return Path(tempfile.gettempdir()) / 'test_epub_cache'

class TestSettingsComprehensive(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        os.environ['DATA_DIR'] = self.temp_dir
        self.settings_store = {}

        # settings.html extends base.html, so the app's Jinja loader must point
        # at the real templates directory (create_app defaults to /app/templates).
        self._orig_template_dir = os.environ.get('TEMPLATE_DIR')
        self._orig_static_dir = os.environ.get('STATIC_DIR')
        os.environ['TEMPLATE_DIR'] = str(Path(__file__).parent.parent / 'templates')
        os.environ['STATIC_DIR'] = str(Path(__file__).parent.parent / 'static')

        self.mock_container = MockContainer()
        self.mock_container.mock_database_service.get_all_settings.side_effect = lambda: dict(self.settings_store)
        self.mock_container.mock_database_service.set_setting.side_effect = (
            lambda key, value: self.settings_store.__setitem__(key, value)
        )
        
        # Mock database initialization
        def mock_init_db(data_dir):
            return self.mock_container.mock_database_service
            
        import src.db.migration_utils
        self.original_init_db = src.db.migration_utils.initialize_database
        src.db.migration_utils.initialize_database = mock_init_db

        from src.web_server import create_app
        self.app, _ = create_app(test_container=self.mock_container)
        self.app.config['TESTING'] = True
        self.client = self.app.test_client()

        # List of all boolean keys from web_server.py
        self.bool_keys = [
            'ABS_ENABLED',
            'ABS_READING_CHECKPOINTS',
            'READEST_ENABLED',
            'KOSYNC_USE_PERCENTAGE_FROM_SERVER',
            'SYNC_ABS_EBOOK',
            'XPATH_FALLBACK_TO_PREVIOUS_SEGMENT',
            'KOSYNC_ENABLED',
            'STORYTELLER_ENABLED',
            'BOOKLORE_ENABLED',
            'BOOKFUSION_ENABLED',
            'GRIMMORY_READING_SESSIONS',
            'CWA_ENABLED',
            'CWA_SYNC_ENABLED',
            'HARDCOVER_ENABLED',
            'STORYGRAPH_ENABLED',
            'TELEGRAM_ENABLED',
            'SUGGESTIONS_ENABLED',
            'SUGGESTIONS_FULL_REFRESH_ENABLED',
            'ABS_ONLY_SEARCH_IN_ABS_LIBRARY_ID',
            'REPROCESS_ON_CLEAR_IF_NO_ALIGNMENT',
            'INSTANT_SYNC_ENABLED',
            'SHELFMARK_ENABLED',
            'STORYTELLER_NO_EPUB_CACHE',
            'STORYTELLER_POLL_WAIT_FOR_SETTLE',
            'BOOKLORE_SHELF_WATCH_ENABLED',
            'BOOKORBIT_ENABLED',
            'BOOKORBIT_AUDIO_ENABLED',
            'BOOKORBIT_READING_SESSIONS',
            'BOOKORBIT_SHELF_WATCH_ENABLED',
            'BOOKORBIT_SHELF_WATCH_READALONG',
            'SUGGESTIONS_AUTO_MATCH_READALONG',
            'SUGGESTIONS_EXCLUDE_LOCAL_FILES',
            'CALIBRE_USE_ABS_IDENTIFIER',
            'BOOKFUSION_POLL_WAIT_FOR_SETTLE',
        ]

    def tearDown(self):
        import src.db.migration_utils
        src.db.migration_utils.initialize_database = self.original_init_db
        import shutil
        shutil.rmtree(self.temp_dir, ignore_errors=True)
        if self._orig_template_dir is None:
            os.environ.pop('TEMPLATE_DIR', None)
        else:
            os.environ['TEMPLATE_DIR'] = self._orig_template_dir
        if self._orig_static_dir is None:
            os.environ.pop('STATIC_DIR', None)
        else:
            os.environ['STATIC_DIR'] = self._orig_static_dir
        # Clear env vars
        for key in self.bool_keys:
            if key in os.environ:
                del os.environ[key]

    def _render_settings_template_source(self):
        import src.web_server
        template_source = (Path(__file__).parent.parent / 'templates' / 'settings.html').read_text(encoding='utf-8')
        original_render = src.web_server.render_template

        def render_from_source(_template_name, **context):
            return src.web_server.render_template_string(template_source, **context)

        src.web_server.render_template = render_from_source
        try:
            response = self.client.get('/settings')
            self.assertEqual(response.status_code, 200)
            return response.get_data(as_text=True)
        finally:
            src.web_server.render_template = original_render

    @patch('src.web_server.restart_server')
    def test_all_bool_toggles(self, mock_restart):
        """Verify EVERY boolean setting can be toggled ON and OFF."""
        
        # 1. Turn EVERYTHING ON
        # Construct form data with all keys present (simulating checked checkboxes)
        data_on = {key: 'on' for key in self.bool_keys}
        # Add a required non-bool field so validation passes if any
        data_on['SYNC_PERIOD_MINS'] = '5'
        
        response = self.client.post('/settings', data=data_on)
        self.assertEqual(response.status_code, 200)
        self.assertIn(b'Restarting the application', response.data)
        
        # Verify calls to set_setting with 'true'
        for key in self.bool_keys:
            self.mock_container.mock_database_service.set_setting.assert_any_call(key, 'true')
            self.assertEqual(os.environ.get(key), 'true', f"{key} should be 'true' in env")

        # Reset mock calls for clean check
        self.mock_container.mock_database_service.reset_mock()

        # 2. Turn EVERYTHING OFF
        # Construct form data with NONE of the keys (simulating unchecked checkboxes)
        data_off = {
            'SYNC_PERIOD_MINS': '5'
        }
        
        response = self.client.post('/settings', data=data_off)
        self.assertEqual(response.status_code, 200)
        self.assertIn(b'Restarting the application', response.data)
        
        # Verify calls to set_setting with 'false'
        for key in self.bool_keys:
            self.mock_container.mock_database_service.set_setting.assert_any_call(key, 'false')
            self.assertEqual(os.environ.get(key), 'false', f"{key} should be 'false' in env")

    @patch('src.web_server.restart_server')
    def test_bookorbit_shelf_readalong_checkbox_accepts_true_and_on(self, _mock_restart):
        from src.utils.config_loader import ALL_SETTINGS, DEFAULT_CONFIG, ConfigLoader

        key = 'BOOKORBIT_SHELF_WATCH_READALONG'
        self.assertIn(key, ALL_SETTINGS)
        self.assertEqual(DEFAULT_CONFIG[key], 'false')
        for checked in ('true', 'on'):
            with self.subTest(checked=checked):
                response = self.client.post('/settings', data={
                    'SYNC_PERIOD_MINS': '5', key: checked,
                })
                # 200 = restart page (a startup setting changed), 302 = saved live;
                # which one is pinned in tests/test_settings_live_save.py.
                self.assertIn(response.status_code, (200, 302))
                self.assertEqual(self.settings_store[key], 'true')
                self.assertEqual(os.environ[key], 'true')
                os.environ.pop(key, None)
                ConfigLoader.load_settings(self.mock_container.mock_database_service)
                html = self._render_settings_template_source()
                self.assertIn('id="bookorbit_shelf_watch_readalong"', html)
                checkbox = html.split('name="BOOKORBIT_SHELF_WATCH_READALONG"', 1)[1].split('>', 1)[0]
                self.assertIn('checked', checkbox)

    @patch('src.web_server.restart_server')
    def test_suggestions_auto_match_readalong_checkbox_accepts_true_and_on(self, _mock_restart):
        from src.utils.config_loader import ALL_SETTINGS, DEFAULT_CONFIG, ConfigLoader

        key = 'SUGGESTIONS_AUTO_MATCH_READALONG'
        self.assertIn(key, ALL_SETTINGS)
        self.assertEqual(DEFAULT_CONFIG[key], 'false')
        for checked in ('true', 'on'):
            with self.subTest(checked=checked):
                response = self.client.post('/settings', data={
                    'SYNC_PERIOD_MINS': '5', key: checked,
                })
                # 200 = restart page (a startup setting changed), 302 = saved live;
                # which one is pinned in tests/test_settings_live_save.py.
                self.assertIn(response.status_code, (200, 302))
                self.assertEqual(self.settings_store[key], 'true')
                self.assertEqual(os.environ[key], 'true')
                os.environ.pop(key, None)
                ConfigLoader.load_settings(self.mock_container.mock_database_service)
                html = self._render_settings_template_source()
                self.assertIn('id="suggestions_auto_match_readalong"', html)
                checkbox = html.split('name="SUGGESTIONS_AUTO_MATCH_READALONG"', 1)[1].split('>', 1)[0]
                self.assertIn('checked', checkbox)

    @patch('src.web_server.restart_server')
    def test_suggestions_exclude_local_checkbox_accepts_true_and_on(self, _mock_restart):
        from src.utils.config_loader import ALL_SETTINGS, DEFAULT_CONFIG

        key = 'SUGGESTIONS_EXCLUDE_LOCAL_FILES'
        self.assertIn(key, ALL_SETTINGS)
        self.assertEqual(DEFAULT_CONFIG[key], 'false')
        for checked in ('true', 'on'):
            with self.subTest(checked=checked):
                response = self.client.post('/settings', data={'SYNC_PERIOD_MINS': '5', key: checked})
                self.assertIn(response.status_code, (200, 302))
                self.assertEqual(self.settings_store[key], 'true')
                self.assertEqual(os.environ[key], 'true')
                html = self._render_settings_template_source()
                checkbox = html.split(f'name="{key}"', 1)[1].split('>', 1)[0]
                self.assertIn('checked', checkbox)
        response = self.client.post('/settings', data={'SYNC_PERIOD_MINS': '5'})
        self.assertIn(response.status_code, (200, 302))
        self.assertEqual(self.settings_store[key], 'false')
        self.assertEqual(os.environ[key], 'false')

    @patch('src.web_server.restart_server')
    def test_kindle_settle_checkbox_survives_a_save_and_its_timer_stays_its_own(self, _mock_restart):
        key = 'KINDLE_POLL_WAIT_FOR_SETTLE'
        for checked in ('true', 'on'):
            with self.subTest(checked=checked):
                response = self.client.post('/settings', data={'SYNC_PERIOD_MINS': '5', key: checked,
                                                               'KINDLE_POLL_SECONDS': '300'})
                self.assertIn(response.status_code, (200, 302))
                self.assertEqual(self.settings_store[key], 'true')
                checkbox = self._render_settings_template_source().split(f'name="{key}"', 1)[1].split('>', 1)[0]
                self.assertIn('checked', checkbox)
        self.settings_store['KINDLE_POLL_MODE'] = 'custom'
        response = self.client.post('/settings', data={'SYNC_PERIOD_MINS': '5', 'ALL_APPS_POLL_MODE': 'global',
                                                       'ALL_APPS_POLL_SECONDS': '600'})
        self.assertIn(response.status_code, (200, 302))
        self.assertEqual(self.settings_store[key], 'false')
        self.assertEqual(self.settings_store['KINDLE_POLL_MODE'], 'custom')

    @patch('src.web_server.restart_server')
    def test_text_fields_save(self, mock_restart):
        """Verify text fields correspond to logic."""
        test_data = {
            'TZ': 'Europe/Paris',
            'SYNC_PERIOD_MINS': '15',
            'ABS_SERVER': 'http://test.com',
        }
        
        response = self.client.post('/settings', data=test_data)
        self.assertEqual(response.status_code, 200)
        self.assertIn(b'Restarting the application', response.data)
        
        for key, val in test_data.items():
            self.mock_container.mock_database_service.set_setting.assert_any_call(key, val)

    @patch('src.web_server.restart_server')
    def test_storygraph_enabled_persists_after_save_and_reload(self, mock_restart):
        response = self.client.post('/settings', data={
            'SYNC_PERIOD_MINS': '5',
            'STORYGRAPH_ENABLED': 'on',
        })
        self.assertEqual(response.status_code, 200)
        self.assertIn(b'Restarting the application', response.data)
        self.assertEqual(self.settings_store.get('STORYGRAPH_ENABLED'), 'true')

        os.environ.pop('STORYGRAPH_ENABLED', None)

        from src.utils.config_loader import ConfigLoader
        ConfigLoader.load_settings(self.mock_container.mock_database_service)

        html = self._render_settings_template_source()
        self.assertRegex(
            html,
            re.compile(
                r'<input type="checkbox" id="toggle_storygraph" name="STORYGRAPH_ENABLED"[\s\S]*?checked',
                re.IGNORECASE,
            ),
        )

    @patch('src.web_server.restart_server')
    def test_bookfusion_settle_wait_persists_after_save_and_reload(self, mock_restart):
        """BOOKFUSION_POLL_WAIT_FOR_SETTLE round-trips through save, DB, and UI."""
        response = self.client.post('/settings', data={
            'SYNC_PERIOD_MINS': '5',
            'BOOKFUSION_ENABLED': 'on',
            'BOOKFUSION_POLL_MODE': 'custom',
            'BOOKFUSION_POLL_SECONDS': '300',
            'BOOKFUSION_POLL_WAIT_FOR_SETTLE': 'on',
        })
        self.assertEqual(response.status_code, 200)
        self.assertIn(b'Restarting the application', response.data)
        self.assertEqual(self.settings_store.get('BOOKFUSION_POLL_WAIT_FOR_SETTLE'), 'true')

        os.environ.pop('BOOKFUSION_POLL_WAIT_FOR_SETTLE', None)

        from src.utils.config_loader import ConfigLoader
        ConfigLoader.load_settings(self.mock_container.mock_database_service)

        html = self._render_settings_template_source()
        # Polling is one control for every app now; it reflects BookFusion's saved choice.
        self.assertRegex(
            html,
            re.compile(
                r'<input type="checkbox" id="all_apps_poll_settle" name="ALL_APPS_POLL_WAIT_FOR_SETTLE" value="on"\s*checked',
                re.IGNORECASE,
            ),
        )

    def test_settings_get_renders_custom_whisper_model_as_text_value(self):
        with patch.dict(os.environ, {'WHISPER_MODEL': 'custom-q5_k_m'}, clear=False):
            html = self._render_settings_template_source()

        self.assertIn('name="WHISPER_MODEL"', html)
        self.assertIn('list="whisper-model-suggestions"', html)
        self.assertIn('value="custom-q5_k_m"', html)
        self.assertIn('<datalist id="whisper-model-suggestions">', html)
        self.assertIn('<option value="tiny"></option>', html)
        self.assertIn('<option value="large-v3"></option>', html)

    def test_full_refresh_cron_is_prefilled_from_the_weekly_schedule(self):
        legacy = {'SUGGESTIONS_FULL_REFRESH_CRON': '', 'SUGGESTIONS_FULL_REFRESH_DAY': 'sunday',
                  'SUGGESTIONS_FULL_REFRESH_TIME': '04:20'}
        with patch.dict(os.environ, legacy, clear=False):
            html = self._render_settings_template_source()
        self.assertIn('value="20 4 * * sun"', html)
        self.assertIn('name="SUGGESTIONS_FULL_REFRESH_ENABLED"\n                            onchange="updateFullRefreshFields()"\n                            checked>', html.replace('\r', ''))
        self.assertIn('<input type="hidden" name="SUGGESTIONS_FULL_REFRESH_DAY" value="off">', html)

        with patch.dict(os.environ, {**legacy, 'SUGGESTIONS_FULL_REFRESH_CRON': '0 3 * * *'}, clear=False):
            html = self._render_settings_template_source()
        self.assertIn('value="0 3 * * *"', html)

    def test_full_refresh_schedule_is_hidden_until_enabled(self):
        with patch.dict(os.environ, {'SUGGESTIONS_FULL_REFRESH_ENABLED': 'false',
                                     'SUGGESTIONS_FULL_REFRESH_CRON': '0 3 * * *',
                                     'SUGGESTIONS_FULL_REFRESH_DAY': 'off'}, clear=False):
            html = self._render_settings_template_source()
        self.assertIn('<div class="form-group hidden"\n                        id="full_refresh_schedule_group">',
                      html.replace('\r', ''))

        with patch.dict(os.environ, {'SUGGESTIONS_FULL_REFRESH_ENABLED': 'true',
                                     'SUGGESTIONS_FULL_REFRESH_CRON': '0 3 * * *'}, clear=False):
            html = self._render_settings_template_source()
        self.assertIn('<div class="form-group"\n                        id="full_refresh_schedule_group">',
                      html.replace('\r', ''))

    @patch('src.web_server.restart_server')
    def test_saving_the_cron_retires_the_weekly_day(self, _mock_restart):
        self.settings_store.update(SUGGESTIONS_FULL_REFRESH_DAY='sunday', SUGGESTIONS_FULL_REFRESH_TIME='04:20')
        response = self.client.post('/settings', data={
            'SYNC_PERIOD_MINS': '5',
            'SUGGESTIONS_FULL_REFRESH_CRON': '0 3 * * *',
            'SUGGESTIONS_FULL_REFRESH_ENABLED': 'on',
            'SUGGESTIONS_FULL_REFRESH_DAY': 'off',
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual('0 3 * * *', self.settings_store['SUGGESTIONS_FULL_REFRESH_CRON'])
        self.assertEqual('off', self.settings_store['SUGGESTIONS_FULL_REFRESH_DAY'])
        self.assertEqual('true', self.settings_store['SUGGESTIONS_FULL_REFRESH_ENABLED'])

        self.client.post('/settings', data={'SYNC_PERIOD_MINS': '5', 'SUGGESTIONS_FULL_REFRESH_CRON': '0 3 * * *'})
        self.assertEqual('false', self.settings_store['SUGGESTIONS_FULL_REFRESH_ENABLED'])

    def test_settings_get_moves_account_credentials_to_per_user(self):
        html = self._render_settings_template_source()

        # ABS/Grimmory/BookOrbit/CWA account credentials, library IDs and shelves
        # are per-user now (managed in Users -> Integrations), so the global page
        # renders pointer notes instead of those inputs/pickers. A dangling
        # querySelector('input[name="ABS_KEY"]') left in JS is harmless.
        self.assertNotIn('<input type="password" name="ABS_KEY"', html)
        self.assertNotIn('id="abs_library_picker"', html)
        self.assertNotIn('<input type="text" name="BOOKLORE_LIBRARY_ID"', html)
        self.assertNotIn('id="booklore_library_picker"', html)
        self.assertNotIn('<input type="text" name="BOOKLORE_SHELF_NAME"', html)
        self.assertNotIn('<input type="text" name="BOOKORBIT_SHELF_NAME"', html)
        # Per-user pointer notes are present.
        self.assertIn('Audiobookshelf API token', html)
        self.assertIn('Grimmory login', html)
        # Server URLs and engine settings stay global.
        self.assertIn('name="ABS_SERVER"', html)
        self.assertIn('name="BOOKLORE_SERVER"', html)
        self.assertIn('name="ALL_APPS_SHELF_WATCH_NAME"', html)

    def test_settings_get_points_device_sync_collections_to_user_integrations(self):
        html = self._render_settings_template_source()

        self.assertIn('KOReader Collections', html)
        self.assertIn('Settings -> Users -> (user) -> Integrations', html)
        self.assertNotIn('name="DEVICE_SYNC_COLLECTION_SOURCE"', html)
        self.assertNotIn('name="DEVICE_SYNC_HARDCOVER_LISTS"', html)
        self.assertNotIn('name="DEVICE_SYNC_HARDCOVER_LIST_NAMES"', html)
        self.assertNotIn('name="DEVICE_SYNC_CALIBRE_COLUMNS"', html)
        self.assertNotIn('name="DEVICE_SYNC_CALIBRE_COLLECTION_PREFIX"', html)

    @patch('src.web_server.restart_server')
    def test_custom_whisper_model_is_saved_without_being_forced_to_builtin(self, mock_restart):
        response = self.client.post('/settings', data={
            'SYNC_PERIOD_MINS': '5',
            'WHISPER_MODEL': 'custom-q5_k_m'
        })

        self.assertEqual(response.status_code, 200)
        self.assertIn(b'Restarting the application', response.data)
        self.mock_container.mock_database_service.set_setting.assert_any_call('WHISPER_MODEL', 'custom-q5_k_m')
        self.assertEqual(os.environ.get('WHISPER_MODEL'), 'custom-q5_k_m')

    def test_diagnostics_endpoint_is_read_only_not_editable(self):
        html = self._render_settings_template_source()
        self.assertIsNone(
            re.search(r'<input[^>]*name="DIAGNOSTICS_ENDPOINT_URL"[^>]*>', html),
            'DIAGNOSTICS_ENDPOINT_URL must not appear as an editable input',
        )

if __name__ == '__main__':
    unittest.main()
