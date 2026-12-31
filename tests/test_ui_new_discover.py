"""P4 Discover per-reader routing, bulk safety and Classic action parity."""

import json
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from flask.signals import template_rendered

import tests.test_ui_new_foundation as foundation
from discover_template_source import discover_template_source


class TestNewDiscover(unittest.TestCase):
    setUp = foundation.TestUiModeRoutes.setUp
    tearDown = foundation.TestUiModeRoutes.tearDown
    _login = foundation.TestUiModeRoutes._login

    def _clients(self):
        from src.api.bookorbit_client import BookOrbitClient
        return SimpleNamespace(storyteller_client=SimpleNamespace(is_configured=lambda: False),
                               bookorbit_client=BookOrbitClient(credentials={
                                   "BOOKORBIT_LIBRARY_ID": "", "__allow_global_fallback__": False}))

    def _seed_scan(self, owner, names, generation='ebook-gen-1', *, ignored=None):
        """Use real per-user persisted files under the isolated MockContainer directory."""
        from src import web_server as web
        entries = {
            key: {'key': key, 'title': title, 'filename': f'{key}.epub',
                  'path': f'/provider/{key}.epub', 'source': 'BookOrbit',
                  'source_id': key, 'classification': 'no_audio'}
            for key, title in names.items()
        }
        payload = {
            'scan_cache_by_abs': {}, 'scan_cache_no_match_abs_ids': [],
            'scan_generation': 'pairs-1', 'scanned_at': 1793800000,
            'ebook_discovery': {'generation': generation, 'state': 'complete',
                                'completed_at': 1793800000, 'entries': entries},
            'ebook_ignored': ignored or {},
        }
        filepath = web._suggestions_cache_file_path(user_id=owner.id)
        Path(filepath).parent.mkdir(parents=True, exist_ok=True)
        Path(filepath).write_text(json.dumps(payload), encoding='utf-8')

    def test_default_classic_and_per_reader_next_route_with_all_tabs_and_actions(self):
        from src import web_server as web
        observed = []
        def capture(_sender, template, **_):
            observed.append(template.name)
        template_rendered.connect(capture, self.app)
        try:
            self._login('ui-reader')
            with patch.object(web, '_scan_user_clients', return_value=self._clients()):
                classic = self.client.get('/suggestions')
            self.assertEqual(classic.status_code, 200)
            self.assertIn('suggestions.html', observed)
            self.assertNotIn('next/suggestions.html', observed)
            observed.clear()

            self.service.set_user_credential(self.reader.id, 'UI_MODE', 'new')
            with patch.object(web, '_scan_user_clients', return_value=self._clients()):
                response = self.client.get('/suggestions')
            self.assertEqual(response.status_code, 200)
            self.assertIn('next/suggestions.html', observed)
            page = response.get_data(as_text=True)
            for feature in ('tab-pairs', 'tab-ebook_only', 'tab-search', 'searchInput',
                            'seriesFilter', 'sourceFilter', 'statusFilter', 'ignoredFilter',
                            'sortMode', 'groupToggle', 'hideFinishedToggle', 'scanForm', 'scanFullForm',
                            'scanProgressBar', 'searchTabForm', 'queuePanel', 'queueList',
                            'ebookSelectAllBtn', 'ebookAddSelectedBtn', 'addAllExactBtn',
                            'addToQueueForm', 'ebookCardGrid', 'storytellerCardGrid',
                            'reader-docs-wrap', '/api/me/'):
                with self.subTest(feature=feature):
                    self.assertIn(feature, page)
            for action in ('process_queue', 'forge_and_match_queue', 'remove_from_queue',
                           'clear_queue', 'forge_only_queue', 'readalong_epub_requested'):
                # Some conditional queue actions require populated items; source remains in partial.
                self.assertIn(action, (Path(foundation._TEMPLATES) / 'next/_match_queue_panel.html').read_text(encoding='utf-8'))
            self.assertIn('Select all exact matches', page)
            self.assertIn('Add selected to queue', page)
            self.assertIn('Good match', page)
            self.assertIn('Exact match', page)
            self.assertIn('Needs review', page)
            self.assertIn('Compare', page)
            self.assertNotIn('Goodreads', page)
        finally:
            template_rendered.disconnect(capture, self.app)

    def test_bulk_only_accepts_acting_readers_current_unignored_ebook_keys(self):
        from src import web_server as web
        self._seed_scan(self.reader, {'mine-1': 'My Ebook', 'mine-2': 'Another Ebook'},
                        ignored={'mine-2': {'entry': {'key': 'mine-2', 'source': 'BookOrbit',
                                                     'source_id': 'mine-2'}}})
        self._seed_scan(self.admin, {'foreign-1': 'Another Reader Ebook'})
        self.service.set_user_credential(self.reader.id, 'UI_MODE', 'new')
        self._login('ui-reader')
        with patch.object(web, '_scan_user_clients', return_value=self._clients()):
            response = self.client.post('/suggestions', data={
                'action': 'add_many_to_queue', 'bulk_kind': 'ebook_only',
                'generation': 'ebook-gen-1', 'ebook_keys': ['mine-1', 'mine-1', 'mine-2', 'foreign-1', 'not-found']
            }, headers={'X-Requested-With': 'XMLHttpRequest'})
        self.assertEqual(response.status_code, 200)
        self.assertIn('Ebook only', response.get_data(as_text=True))
        self.assertIn('My Ebook', response.get_data(as_text=True))
        self.assertNotIn('Another Reader Ebook', response.get_data(as_text=True))
        with self.app.test_request_context():
            self.assertEqual([item['bridge_key'] for item in web._read_match_queue_unlocked()], ['ebook:mine-1.epub'])
            item = web._read_match_queue_unlocked()[0]
            self.assertEqual(item['user_id'], self.reader.id)
            self.assertIsNone(item['audio_source'])
            self.assertEqual(item['ebook_source_id'], 'mine-1')
            self.assertEqual(item['ebook_filename'], 'mine-1.epub')
            self.assertNotIn('foreign-1', json.dumps(item))

        self.client.get('/logout')
        self._login('ui-admin')
        with patch.object(web, '_scan_user_clients', return_value=self._clients()):
            visible = self.client.get('/suggestions').get_data(as_text=True)
        self.assertNotIn('My Ebook', visible)
        with self.app.test_request_context():
            self.assertEqual(len(web._read_match_queue_unlocked()), 1)

    def test_bulk_and_single_ebook_add_queue_the_book_once(self):
        from src import web_server as web
        self._seed_scan(self.reader, {'mine-1': 'My Ebook'})
        self.service.set_user_credential(self.reader.id, 'UI_MODE', 'new')
        self._login('ui-reader')
        with patch.object(web, '_scan_user_clients', return_value=self._clients()):
            self.client.post('/suggestions', data={
                'action': 'add_to_queue', 'ebook_filename': 'mine-1.epub',
                'ebook_display_name': 'My Ebook', 'ebook_source': 'BookOrbit', 'ebook_source_id': 'mine-1',
            })
            self.client.post('/suggestions', data={
                'action': 'add_many_to_queue', 'bulk_kind': 'ebook_only',
                'generation': 'ebook-gen-1', 'ebook_keys': ['mine-1'],
            }, headers={'X-Requested-With': 'XMLHttpRequest'})
        with self.app.test_request_context():
            self.assertEqual([item['bridge_key'] for item in web._read_match_queue_unlocked()], ['ebook:mine-1.epub'])

    def test_bulk_ebook_skips_excluded_and_uses_cached_library_id(self):
        from src import web_server as web
        self._seed_scan(self.reader, {'1': 'Allowed Book', '2': 'Crafts Pattern'})
        cache = web._suggestions_cache_file_path(user_id=self.reader.id)
        data = json.loads(Path(cache).read_text(encoding='utf-8'))
        for key, entry in data['ebook_discovery']['entries'].items():
            entry['libraryId'] = 3 if key == '1' else 2
        Path(cache).write_text(json.dumps(data), encoding='utf-8')
        clients = self._clients()
        clients.bookorbit_client._creds['BOOKORBIT_LIBRARY_ID'] = '3'
        self._login('ui-reader')
        with patch.object(web, '_scan_user_clients', return_value=clients),              patch.object(clients.bookorbit_client, 'get_book_detail',
                          side_effect=AssertionError('cached ID should avoid detail')):
            response = self.client.post('/suggestions', data={
                'action': 'add_many_to_queue', 'bulk_kind': 'ebook_only',
                'generation': 'ebook-gen-1', 'ebook_keys': ['1', '2'],
            }, headers={'X-Requested-With': 'XMLHttpRequest'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers['X-Skipped-Library'], '1')
        with self.app.test_request_context():
            self.assertEqual([row['ebook_source_id'] for row in web._read_match_queue_unlocked()], ['1'])

    def test_bulk_pairs_skips_excluded_and_uses_cached_library_id(self):
        from src import web_server as web
        self._seed_scan(self.reader, {})
        cache = web._suggestions_cache_file_path(user_id=self.reader.id)
        data = json.loads(Path(cache).read_text(encoding='utf-8'))
        data['scan_cache_by_abs'] = {
            key: {
                'bridge_key': key, 'audio_source': 'ABS', 'audio_source_id': key,
                'audio_title': 'Book '+key, 'audio_duration': 3600,
                'matches': [{
                    'source': 'BookOrbit', 'source_id': str(index),
                    'ebook_filename': key+'.epub', 'score': 100.0,
                    'libraryId': 3 if index == 1 else 2,
                }],
            } for index, key in ((1, 'abs-1'), (2, 'abs-2'))
        }
        Path(cache).write_text(json.dumps(data), encoding='utf-8')
        clients = self._clients()
        clients.bookorbit_client._creds['BOOKORBIT_LIBRARY_ID'] = '3'
        self._login('ui-reader')
        with patch.object(web, '_scan_user_clients', return_value=clients),              patch.object(clients.bookorbit_client, 'get_book_detail',
                          side_effect=AssertionError('cached ID should avoid detail')):
            response = self.client.post('/suggestions', data={
                'action': 'add_many_to_queue', 'generation': 'pairs-1',
                'bridge_keys': ['abs-1', 'abs-2'],
            }, headers={'X-Requested-With': 'XMLHttpRequest'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers['X-Skipped-Library'], '1')
        with self.app.test_request_context():
            self.assertEqual([row['bridge_key'] for row in web._read_match_queue_unlocked()], ['abs-1'])

    def test_next_bulk_handlers_report_library_exclusions_and_preserve_stale_handling(self):
        source = (Path(foundation._TEMPLATES) / 'next/_discover_main_script.html').read_text(encoding='utf-8')
        ebook_section = source.split('async function addSelectedEbooksToQueue()', 1)[1]
        self.assertIn("error.error === 'bookorbit_library_excluded'", ebook_section)
        self.assertIn('setFeedback(error.message, true)', ebook_section)
        self.assertIn('setFeedback(API_ERRORS.stale_generation, true)', ebook_section)
        self.assertIn("response.headers.get('X-Skipped-Library')", ebook_section)
        pairs_section = source.split('async function addManyToQueue(keys, intent)', 1)[1].split(
            'function addAllExact()', 1)[0]
        self.assertIn("response.headers.get('X-Skipped-Library')", pairs_section)
        self.assertIn('const failed = keys.length - landed - manual - excluded', pairs_section)

    def test_bulk_rejects_stale_ebook_scan_generation_without_mutation(self):
        from src import web_server as web
        self._seed_scan(self.reader, {'mine-1': 'Reader Ebook'})
        self._login('ui-reader')
        with patch.object(web, '_scan_user_clients', return_value=self._clients()):
            response = self.client.post('/suggestions', data={
                'action': 'add_many_to_queue', 'bulk_kind': 'ebook_only',
                'generation': 'outdated', 'ebook_keys': ['mine-1'],
            }, headers={'X-Requested-With': 'XMLHttpRequest'})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.get_json(), {'error': 'stale_generation'})
        self.assertFalse(web._read_match_queue_unlocked())

    def test_existing_pair_bulk_path_and_classic_redirect_unchanged(self):
        from src import web_server as web
        self._login('ui-reader')
        with patch.object(web, '_scan_user_clients', return_value=self._clients()), \
             patch.object(web, '_spawn_user_background') as spawn:
            response = self.client.post('/suggestions', data={'action': 'process_queue'})
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.location.endswith('/'))
        spawn.assert_called_once()

    def test_new_processing_summary_reports_submission_not_predicted_outcome(self):
        from src import web_server as web
        self.service.set_user_credential(self.reader.id, 'UI_MODE', 'new')
        self._login('ui-reader')
        with patch.object(web, '_scan_user_clients', return_value=self._clients()), \
             patch.object(web, '_spawn_user_background') as spawn:
            self.client.post('/suggestions', data={
                'action': 'add_to_queue', 'ebook_filename': 'example.epub',
                'ebook_display_name': 'Example', 'ebook_source': 'BookOrbit',
                'ebook_source_id': 'e-1',
            })
            response = self.client.post('/suggestions', data={'action': 'process_queue'}, follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn(b'1 submitted for matching. Results will appear in Processing.', response.data)
        self.assertIn(b'/job-queue', response.data)
        spawn.assert_called_once()
        self.assertEqual(len(spawn.call_args.args[1]), 1)


class TestReadalongAskedOnceAtMatchAll(unittest.TestCase):
    """The read-along EPUB choice is offered once, on the queue at Match All, not per book."""

    def test_selected_book_has_no_readalong_box_and_queue_keeps_one(self):
        root = Path(foundation._TEMPLATES)
        for page in ('suggestions.html', 'next/suggestions.html', 'next/_discover_scripts.html'):
            with self.subTest(page=page):
                self.assertNotIn('readalongEpubCheckbox', discover_template_source(page))
        for panel in ('_match_queue_panel.html', 'next/_match_queue_panel.html'):
            with self.subTest(panel=panel):
                self.assertIn('id="queueReadalongCheckbox"', (root / panel).read_text(encoding='utf-8'))


class TestDiscoverViewPersists(unittest.TestCase):
    """Sort and series grouping are remembered across browser sessions, as on Library."""

    def test_both_pages_save_and_restore_sort_and_grouping_in_local_storage(self):
        for page in ('suggestions.html', 'next/_discover_scripts.html'):
            with self.subTest(page=page):
                source = discover_template_source(page)
                self.assertIn("writeJson(localStore, 'suggestions_view'", source)
                self.assertIn("readJson(localStore, 'suggestions_view')", source)
                # A link without sort/group keeps the remembered view instead of the defaults.
                self.assertIn("params.get('sort') || tabState[activeTab].sort", source)


class TestNewDialogStyling(unittest.TestCase):
    """The New view supplies its own dialog visuals without overriding visibility."""

    def test_new_interface_styles_its_own_dialogs(self):
        css = (Path(__file__).resolve().parents[1] / 'static/css/next-discover.css').read_text(encoding='utf-8')
        self.assertIn('.view .modal-overlay {', css)
        self.assertIn('.view .modal {', css)
        self.assertIn('.view #acqModal .modal:has(#acqReleases:not([hidden]))', css)

    def test_overlay_rule_never_forces_display(self):
        css = (Path(__file__).resolve().parents[1] / 'static/css/next-discover.css').read_text(encoding='utf-8')
        for line in css.splitlines():
            if line.strip().startswith('.view .modal-overlay'):
                self.assertNotIn('display', line)


class TestDiscoverPhoneFilters(unittest.TestCase):
    """Discover keeps phone filters collapsed behind a visible control."""

    def test_filters_fold_behind_a_button_on_phones(self):
        root = Path(__file__).resolve().parents[1]
        template = (root / 'templates/next/suggestions.html').read_text(encoding='utf-8')
        css = (root / 'static/css/next-discover.css').read_text(encoding='utf-8')
        self.assertIn('id="discoverFiltersToggle"', template)
        self.assertLess(template.index('id="searchInput"'), template.index('id="discoverFiltersToggle"'))
        self.assertLess(template.index('id="discoverFiltersToggle"'), template.index('id="seriesFilter"'))
        self.assertIn('.discover-page #filterBar:not(.open) > .filter-field:not(.grow)', css)
        self.assertIn('.discover-page .discover-filters-toggle { display: none; }', css)

    def test_series_filter_width_does_not_follow_its_options(self):
        # Measured live: the select grew 140 -> 281px when 199 series arrived, wrapping
        # the filter row and shifting the results down 40px (CLS 0.28-0.60 on desktop).
        root = Path(__file__).resolve().parents[1]
        template = (root / 'templates/next/suggestions.html').read_text(encoding='utf-8')
        css = (root / 'static/css/next-discover.css').read_text(encoding='utf-8')
        field = template[:template.index('id="seriesFilter"')].rsplit('<div class="', 1)[1]
        self.assertTrue(field.startswith('filter-field series-field"'), field)
        self.assertIn('@media (min-width: 921px) { .discover-page .filter-field.series-field { flex: 0 0 240px; } }', css)


class TestDiscoverPhoneQueueBar(unittest.TestCase):
    """Phone Discover can reach the selected book and queued items without a long scroll."""

    def test_queue_bar_and_row_scroll_are_available_on_phones(self):
        root = Path(__file__).resolve().parents[1]
        template = (root / 'templates/next/suggestions.html').read_text(encoding='utf-8')
        css = (root / 'static/css/next-discover.css').read_text(encoding='utf-8')
        self.assertIn('id="discoverQueueBar"', template)
        self.assertLess(template.index('id="layout"'), template.index('id="discoverQueueBar"'))
        self.assertIn('scrollIntoView', template)
        self.assertIn('queueCount', template)
        self.assertIn('.discover-queue-bar:not([hidden]) { position: fixed;', css)


class TestDiscoverTabletEbookRows(unittest.TestCase):
    """Tablet-width ebook rows put their five buttons below the title instead of squeezing it."""

    def test_narrow_results_list_stacks_ebook_row_actions(self):
        css = (Path(__file__).resolve().parents[1] / 'static/css/next-discover.css').read_text(encoding='utf-8')
        self.assertIn('.discover-page .results-list { container-type: inline-size; }', css)
        rule = css[css.index('@container (max-width: 900px)'):]
        self.assertIn('"actions actions actions actions"', rule[:rule.index('}')])
