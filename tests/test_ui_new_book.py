"""P2 book page ownership, shared mapping context and action parity."""
from html import unescape
from unittest.mock import patch
from flask.signals import template_rendered
import re
import unittest
import tests.test_ui_new_foundation as foundation
from src.db.models import Book, State
from discover_template_source import discover_template_source


class TestBookPage(unittest.TestCase):
    tearDown = foundation.TestUiModeRoutes.tearDown
    _login = foundation.TestUiModeRoutes._login
    # Reuse the existing real-database/session fixture, without inheriting its tests.
    def setUp(self):
        foundation.TestUiModeRoutes.setUp(self)
        self.service.save_book(Book(abs_id='book-1', abs_title='A Reader’s Book',
                                    ebook_filename='reader.epub', status='active',
                                    duration=3600))
        self.service.link_user_book(self.reader.id, 'book-1')
        self.service.link_user_book(self.admin.id, 'book-1')

    def test_book_requires_login_and_owns_missing_and_forbidden_cases(self):
        assert self.client.get('/book/book-1').status_code == 302
        self._login('ui-reader')
        assert self.client.get('/book/missing').status_code == 404
        self.service.save_book(Book(abs_id='other-book', abs_title='Private book'))
        with patch('src.web_server._build_dashboard_mappings') as build:
            assert self.client.get('/book/other-book').status_code == 403
            build.assert_not_called()

    def test_admin_has_no_ownership_bypass(self):
        self.service.save_book(Book(abs_id='unclaimed', abs_title='Not yours'))
        self._login('ui-admin')
        with patch.object(self.service, 'is_user_linked', return_value=False):
            assert self.client.get('/book/unclaimed').status_code == 403

    def test_full_and_fragment_use_one_book_and_current_readers_states(self):
        self._login('ui-reader')
        from src import web_server
        original = web_server._build_dashboard_mappings
        observed = []
        with patch.object(web_server, '_build_dashboard_mappings', wraps=original) as build:
            with patch.object(self.service, 'get_states_for_book', wraps=self.service.get_states_for_book) as states:
                response = self.client.get('/book/book-1')
                assert response.status_code == 200
                assert len(build.call_args.args[0]) == 1
                assert build.call_args.args[0][0].abs_id == 'book-1'
                states.assert_called_once_with('book-1', user_id=self.reader.id)
        def capture(_sender, template, **_extra):
            observed.append(template.name)
        template_rendered.connect(capture, self.app)
        try:
            response = self.client.get('/book/book-1?fragment=1')
            assert response.status_code == 200
            assert 'next/_book_drawer.html' in observed
            assert b'class="book-drawer"' in response.data
            assert b'rail-nav' not in response.data
        finally:
            template_rendered.disconnect(capture, self.app)

    def test_reader_and_admin_actions_and_technical_gate(self):
        integrations = dict.fromkeys(['abs', 'kosync', 'storyteller', 'booklore', 'bookorbit',
                                     'bookorbitaudio', 'bookloreaudio', 'kavita', 'cwa',
                                     'hardcover', 'storygraph', 'bookfusion'], True)
        for username, technical in [('ui-reader', False), ('ui-admin', True)]:
            self._login(username)
            with patch('src.web_server._build_dashboard_integrations', return_value=integrations):
                response = self.client.get('/book/book-1')
            text = response.get_data(as_text=True)
            assert response.status_code == 200
            for action in ['syncNow(', 'markComplete(', 'clearPosition(', 'remapAlignment(',
                           'generateReadalongEpub(', 'openCompanionAudio("book-1", "BookOrbit")', 'linkHardcover(event)',
                           'linkStorygraph(event)', 'linkBookFusion(event)',
                           'updateKoSyncHash(event)', 'openStorytellerModal(',
                           '/delete/book-1', '/static/js/reading-position-preview.js',
                           '/static/js/hardcover-modal.js', '/static/js/storygraph-modal.js',
                           '/static/js/storyteller-modal.js']:
                assert action in text
            assert ('Technical details' in text) == technical
            # Delete Mapping is the last Tools button, behind a confirm; no separate Remove section.
            tools = re.search(r'<div class="book-tools">(.*?)</div>', text, re.S).group(1)
            assert re.search(r'<form class="book-delete" method="POST" target="_top" action="/delete/book-1"><button type="submit" onclick=\'return confirm\("Delete this mapping\?"\)\'>Delete Mapping</button></form>\s*$', tools)
            assert 'book-remove' not in text and '<summary>Remove</summary>' not in text
            # Nothing in the book window hides behind a disclosure.
            assert 'class="reset-menu"' not in text and 'Show technical details' not in text
            self.client.get('/logout')

    def test_local_file_book_offers_a_server_copy(self):
        self.service.update_book_fields('book-1', ebook_source='Local File')
        self._login('ui-reader')
        with patch('src.web_server._build_dashboard_integrations', return_value={'bookorbit': True}):
            text = self.client.get('/book/book-1').get_data(as_text=True)
        assert 'href="/book/book-1/relink-ebook" target="_top">Use a server copy</a>' in text

    def test_classic_home_stays_classic_by_default(self):
        self.app.jinja_loader.loaders.pop(0)
        self.app.jinja_env.cache.clear()
        observed = []
        def capture(_sender, template, **_extra):
            observed.append(template.name)
        template_rendered.connect(capture, self.app)
        try:
            self._login('ui-reader')
            assert self.client.get('/').status_code == 200
            assert 'index.html' in observed
        finally:
            template_rendered.disconnect(capture, self.app)

    def test_companion_abs_has_a_deep_link_and_unlink_action(self):
        self._login('ui-reader')
        book = self.service.get_book('book-1')
        book.audio_source = 'BookOrbit'
        book.audio_source_id = '42'
        self.service.save_book(book)
        self.service.set_user_bookorbit_link(self.reader.id, 'book-1', audio_id='42')
        self.service.set_companion_audio(self.reader.id, 'book-1', 'ABS', 'abs-companion', '42')
        assert self.service.get_companion_suggestion_keys(self.reader.id) == {'abs-companion'}
        with patch.dict('os.environ', {'ABS_WEB_URL': 'https://abs.example'}), \
             patch('src.web_server._build_dashboard_integrations', return_value={'abs': True}):
            text = self.client.get('/book/book-1').get_data(as_text=True)
        assert 'https://abs.example/item/abs-companion' in text
        assert 'unlinkCompanionAudio("book-1", "ABS", this)' in text
        assert self.service.get_companion_suggestion_keys(self.admin.id) == set()
        assert self.service.find_book_by_companion_audio(self.reader.id, 'ABS', 'abs-companion').abs_id == 'book-1'
        assert self.service.find_book_by_companion_audio(self.admin.id, 'ABS', 'abs-companion') is None
        self.service.set_user_bookorbit_link(self.reader.id, 'book-1', audio_id='99')
        assert self.service.find_book_by_companion_audio(self.reader.id, 'ABS', 'abs-companion') is None
        assert self.service.get_companion_suggestion_keys(self.reader.id) == set()

    def test_standard_match_adds_each_enabled_audio_provider_to_the_same_book(self):
        from types import SimpleNamespace
        from src import web_server
        from src.web.audio_link_jobs import process_audio_link

        self._login('ui-reader')
        worker = SimpleNamespace(database_service=self.service, container=web_server.container,
                                 verify_audio_pair=lambda *_: True, logger=web_server.logger)
        jobs = []
        with patch('src.web_server._build_dashboard_integrations', return_value={'abs': True, 'bookorbitaudio': True, 'bookloreaudio': True}), \
             patch('src.web_server.verify_audio_pair', side_effect=AssertionError('request verified audio')):
            for provider, item in [('BookOrbit', '42'), ('BookLore', '43')]:
                data = {
                    'existing_book_id': 'book-1', 'audio_source': provider, 'audio_source_id': item,
                }
                response = self.client.post('/match', data=data)
                assert response.status_code == 202, response.get_data(as_text=True)
                jobs.append(response.json['job_id'])
                assert self.client.post('/match', data=data).json['job_id'] == jobs[-1]
            assert self.service.get_active_companion_audio(self.reader.id) == {}
            assert self.service.get_audio_link_jobs(self.admin.id) == []
            assert 'Waiting for audio verification' in self.client.get('/job-queue').get_data(as_text=True)
            worker.container = SimpleNamespace(user_client_registry=lambda: SimpleNamespace(get_clients=lambda _: object()))
            for job_id in jobs:
                job = self.service.next_audio_link_job()
                assert job.id == job_id and job.stage == 'running'
                # An interrupted worker job is selected again after a restart.
                assert self.service.next_audio_link_job().id == job_id
                process_audio_link(worker, job)
            assert {job.stage for job in self.service.get_audio_link_jobs(self.reader.id)} == {'completed'}
            page = self.client.get('/book/book-1').get_data(as_text=True)
            assert 'unlinkCompanionAudio("book-1", "BookOrbit", this)' in page
            assert 'unlinkCompanionAudio("book-1", "BookLore", this)' in page
            assert self.client.delete('/api/companion-audio/book-1?provider=BookOrbit').status_code == 200
        assert self.service.get_active_companion_audio(self.reader.id) == {'book-1': {'BookLore': '43'}}
        assert self.service.get_book('book-1').status == 'active'

    def test_audio_link_routes_scope_search_and_reject_invalid_requests(self):
        from types import SimpleNamespace

        self.service.save_book(Book(abs_id='private', abs_title='Private book', ebook_filename='private.epub'))
        self.service.link_user_book(self.admin.id, 'private')
        self._login('ui-reader')
        targets = self.client.get('/api/existing-audio-match-targets?provider=BookOrbit')
        assert [row['id'] for row in targets.json['candidates']] == ['book-1']
        assert self.client.get('/api/companion-audio/private?provider=BookOrbit').status_code == 403
        candidates = [SimpleNamespace(source=source, source_id=item_id, title='Match', authors='Author')
                      for source, item_id in [('ABS', 'ignored'), ('BookOrbit', '42')]]
        with patch('src.web_server._build_dashboard_integrations', return_value={'bookorbitaudio': True}), \
             patch('src.web_server.get_searchable_audiobooks', return_value=candidates) as search:
            response = self.client.get('/api/companion-audio/book-1?provider=BookOrbit&q=Match')
            assert [row['id'] for row in response.json['candidates']] == ['42']
            search.assert_called_once_with('Match')
            assert self.client.post('/api/companion-audio/book-1', json={
                'provider': 'BookOrbit', 'item_id': 'invalid/id',
            }).status_code == 400
        assert self.service.get_audio_link_jobs(self.reader.id) == []

    def test_audio_link_worker_rejects_mismatched_audio_and_can_retry_idempotently(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        from src.web.audio_link_jobs import process_audio_link

        db = self.service
        uid = self.reader.id
        inputs = dict(provider='BookOrbit', item_id='42', primary='ABS', primary_id='book-1')
        verify = Mock(side_effect=[False, True])
        clients = Mock()
        worker = SimpleNamespace(database_service=db, verify_audio_pair=verify, logger=Mock(),
                                 container=SimpleNamespace(user_client_registry=lambda: clients))
        first = db.enqueue_audio_link(uid, 'book-1', inputs)
        process_audio_link(worker, db.next_audio_link_job())
        failed = next(job for job in db.get_audio_link_jobs(uid) if job.id == first)
        assert failed.stage == 'failed' and 'different audio bytes' in failed.last_error
        assert db.get_active_companion_audio(uid) == {}

        retry = db.enqueue_audio_link(uid, 'book-1', inputs)
        assert retry != first
        job = db.next_audio_link_job()
        assert job.id == retry
        process_audio_link(worker, job)
        process_audio_link(worker, job)  # replay after the link was saved
        assert verify.call_count == 2
        assert db.get_active_companion_audio(uid) == {'book-1': {'BookOrbit': '42'}}
        assert next(job for job in db.get_audio_link_jobs(uid) if job.id == retry).stage == 'completed'

    def test_app_states_link_changes_readalong_and_devices(self):
        from types import SimpleNamespace
        self._login('ui-reader')
        states = [State(abs_id='book-1', client_name='kosync', percentage=.42,
                        service_updated_at=1793800000, last_updated=1793800200,
                        status='error', user_id=self.reader.id)]
        with patch('src.web_server._build_dashboard_integrations', return_value={'kosync': True, 'bookfusion': True}),              patch.object(self.service, 'get_states_for_book', return_value=states),              patch.object(self.service, 'get_user_kosync_progress_for_book', return_value=[SimpleNamespace(device='My reader', device_id='private')]):
            text = self.client.get('/book/book-1').get_data(as_text=True)
        assert "Can't update" in unescape(text)
        assert 'My reader' in text
        assert '42.0%' in text
        assert 'Last moved' in text

    def test_rows_without_a_position_show_no_fake_values(self):
        self._login('ui-reader')
        states = [State(abs_id='book-1', client_name='kosync', percentage=.42,
                        last_updated=1793800200, user_id=self.reader.id)]
        with patch('src.web_server._build_dashboard_integrations', return_value={'kosync': True, 'bookfusion': True}),              patch.object(self.service, 'get_states_for_book', return_value=states):
            text = self.client.get('/book/book-1').get_data(as_text=True)
        assert 'data-service="bookfusion"' in text
        assert text.count('class="book-position"') == 1  # KoSync only; the unlinked tracker has no position
        assert 'Not reported' not in text
        assert 'Last:' not in text  # no app is known to have moved the place last

    def test_book_window_cover_uses_the_thumbnail_not_the_original(self):
        # Measured live: the original cover was 3000x4794 (1.98 MB) for a 150x220 slot.
        self.service.save_book(Book(abs_id='book-1', abs_title='A Reader’s Book',
                                    ebook_filename='reader.epub', status='active',
                                    duration=3600, kosync_doc_id='abc123'))
        self._login('ui-reader')
        globals_ = self.app.jinja_env.globals
        with patch.dict(globals_, {'thumb_cover_src': lambda doc: '/covers/thumb/abc123.jpg?v=1-2'}):
            text = self.client.get('/book/book-1?fragment=1').get_data(as_text=True)
        cover = re.search(r'<img class="book-cover"[^>]*>', text).group(0)
        assert 'src="/covers/thumb/abc123.jpg?v=1-2"' in cover
        assert 'data-cover-original="/covers/abc123.jpg"' in cover  # an evicted thumbnail still has the original
        with patch.dict(globals_, {'thumb_cover_src': lambda doc: None}):
            text = self.client.get('/book/book-1?fragment=1').get_data(as_text=True)
        cover = re.search(r'<img class="book-cover"[^>]*>', text).group(0)
        assert 'src="/covers/abc123.jpg"' in cover and 'data-cover-original' not in cover

    def test_goodreads_row_links_and_changes_the_link(self):
        from src.db.models import GoodreadsDetails
        self._login('ui-reader')
        with patch('src.web_server._build_dashboard_integrations', return_value={'goodreads': True}):
            unlinked = self.client.get('/book/book-1').get_data(as_text=True)
            self.service.save_goodreads_details(GoodreadsDetails(
                abs_id='book-1', goodreads_book_id='42', goodreads_url='https://www.goodreads.com/book/show/42'))
            linked = self.client.get('/book/book-1').get_data(as_text=True)
        for text in (unlinked, linked):
            assert 'data-service="goodreads"' in text
            assert 'linkGoodreads(event)' in text
            assert 'id="goodreads-modal"' in text and '/static/js/goodreads-modal.js' in text
        assert '>Link<' in unlinked and 'Not linked' in unlinked
        assert '>Change link<' in linked and 'https://www.goodreads.com/book/show/42' in linked

    def test_hero_chips_link_to_the_audio_ebook_and_rating_sites(self):
        from src import web_server
        original = web_server._build_dashboard_mappings
        links = {'audio_url': 'https://audio.example/item/book-1',
                 'bookorbit_url': 'https://orbit.example/book/7',
                 'storygraph_url': 'https://app.thestorygraph.com/books/sg-1',
                 'goodreads_url': 'https://www.goodreads.com/book/show/42'}

        def with_links(*args, **kwargs):
            mappings, progress = original(*args, **kwargs)
            mappings[0].update(links, storygraph_rating=3.89, goodreads_rating=3.91)
            return mappings, progress

        self._login('ui-reader')
        with patch.object(web_server, '_build_dashboard_mappings', side_effect=with_links):
            text = self.client.get('/book/book-1').get_data(as_text=True)
        chips = text.split('class="book-chips"', 1)[1].split('</div>', 1)[0]
        for url in links.values():
            assert f'<a href="{url}" target="_blank" rel="noopener noreferrer">' in chips, url
        assert chips.count('<a ') == 4  # status and CTC stay plain chips

    def test_no_integration_actions_when_apps_unconfigured(self):
        self._login('ui-reader')
        with patch('src.web_server._build_dashboard_integrations', return_value={}):
            response = self.client.get('/book/book-1')
            assert response.status_code == 200
            text = response.get_data(as_text=True)
        assert 'data-service="hardcover"' not in text
        assert 'data-service="storygraph"' not in text
        assert 'data-service="bookfusion"' not in text
        assert 'data-service="kosync"' not in text


class TestBookScriptsMatchClassic(unittest.TestCase):
    """next/_book_scripts.html copies Classic's book actions; a fix to one must reach the other."""

    # Lines written for the drawer, and Classic helpers the copy skips (reset-menu dropdown, CTC badge poll).
    NEW_ONLY = ("form.target = '_top';", "window.top.location.assign('/');",
                "window.BB_STRINGS['Unlink BookFusion?']",
                "window.BB_STRINGS['Reading the book for your recap",
                "window.BB_STRINGS['Up to {pct}% of the book']",
                "window.BB_STRINGS['Your recap is still being written.']",
                "window.BB_STRINGS['Your recap is temporarily unavailable.']",
                "window.BB_STRINGS['Could not save. Try again.']",
                "window.BB_STRINGS['Stop treating this Kindle document as this book?",
                "window.BB_STRINGS['Could not change that Kindle book.']",
                '<script src="/static/js/reading-position-preview.js"></script>',
                '<script src="/static/js/next/book.js"></script>',
                '<script src="/static/js/next/current-chapter.js"></script>')
    BLOCK_START = '{% include "next/_reset_confirmation_script.html" %}'

    @staticmethod
    def _lines(path):
        from pathlib import Path
        text = (Path(__file__).resolve().parent.parent / path).read_text(encoding='utf-8')
        return [' '.join(line.split()) for line in text.splitlines() if line.strip()]

    def test_new_base_defines_classics_i18n_helpers(self):
        """Every New page's scripts call bbFormat/bbPlural/bbT, which Classic defines in base.html."""
        base = '\n'.join(self._lines('templates/next/base.html'))
        classic = self._lines('templates/base.html')
        start = classic.index('window.bbFormat = function (text, values) {')
        end = classic.index('return values ? window.bbFormat(translated, values) : translated;') + 2
        self.assertIn('\n'.join(classic[start:end]), base)

    def test_copied_blocks_still_match_classic(self):
        classic = '\n'.join(self._lines('templates/base.html') + self._lines('templates/index.html'))
        blocks = [[]]
        for line in self._lines('templates/next/_book_scripts.html'):
            if line in ('<script>', '</script>') or line.startswith(self.NEW_ONLY):
                blocks.append([])
                continue
            if line == self.BLOCK_START:
                blocks.append([])
            blocks[-1].append(line)
        blocks = [block for block in blocks if block]
        self.assertGreater(len(blocks), 5)
        for block in blocks:
            with self.subTest(block=block[0]):
                self.assertIn('\n'.join(block), classic,
                              'Classic changed this code: update templates/next/_book_scripts.html to match')

    def test_library_page_reuses_drawer_scripts_and_classic_filter_sort_polls(self):
        """Every copied Library block stays Classic, except these deliberate edits."""
        import re
        from pathlib import Path
        root = Path(__file__).resolve().parent.parent
        page = (root / 'templates/next/index.html').read_text(encoding='utf-8')
        library = (root / 'templates/next/_library_scripts.html').read_text(encoding='utf-8')
        classic = '\n'.join(self._lines('templates/base.html') + self._lines('templates/index.html'))
        # Goodreads build only: Classic's bulk-delete selection; New has its own selection bar and Remove.
        bulk_start = classic.index('function filteredBookIds() {')
        bulk_end = classic.index('return true;\n}', classic.index('function confirmBulkDelete(form) {')) + len('return true;\n}')
        classic = classic[:bulk_start] + classic[bulk_end + 1:]
        classic = classic.replace('updateBookSelection();\n', '')
        self.assertIn("{% include 'next/_book_scripts.html' %}", page)
        self.assertIn('openBookDrawer(this.href,this)', page)
        # Views and bulk actions are new, and exercised by test_ui_new_library.js.
        start = library.index('/* P3 additions:')
        end = library.index('</script>', start)
        library = library[:start] + library[end:]
        # P16b's one-filter panel and P16c's hero lifecycle are New-only.
        # Preserve exact Classic parity for the surrounding shared drawer/poll blocks.
        for first, last in P16B_LIBRARY_NEW_ONLY + P16C_LIBRARY_NEW_ONLY + P16E_LIBRARY_NEW_ONLY:
            start = library.index(first)
            end = library.index(last, start)
            library = library[:start] + '</script><script>' + library[end:]
        normalize = lambda text: '\n'.join(' '.join(line.split()) for line in text.splitlines() if line.strip())
        self.assertNotIn('function updateKoSyncHash(', library)
        self.assertNotIn('function linkBookFusion(', library)
        library = normalize(library)
        library = library.replace('// Initial Sort Defaults', '</script><script>// Initial Sort Defaults')
        for updated, previous in reversed(P16A_LIBRARY_ALLOWED_CHANGES):
            self.assertEqual(library.count(updated), 1, 'P16a allowed change drifted')
            library = library.replace(updated, previous, 1)
        library = normalize(library)
        # Exact allowed changes: new paired/attention predicates; localized counts;
        # storage denial handling; duplicate-card/spine updates and live sort values.
        changes = LIBRARY_HEADER_ALLOWED_CHANGES + LIBRARY_ALLOWED_CHANGES + P16C_LIBRARY_ALLOWED_CHANGES + SHELF_PROPS_LIBRARY_ALLOWED_CHANGES
        for new, original in changes:
            new = normalize(new)
            self.assertIn(new, library, 'Allowed change moved: review it explicitly')
            library = library.replace(new, normalize(original), 1)
        library = library.replace('{% if mappings %}', '').replace('{% endif %}', '')
        # The shared book actions were intentionally omitted between these two blocks.
        library = library.replace("const savedSort = localStorage.getItem('abs_kosync_sort') || 'title';", "</script><script>const savedSort = localStorage.getItem('abs_kosync_sort') || 'title';")
        blocks = [normalize(block) for block in re.split(r'</?script>', library) if normalize(block)]
        self.assertGreater(len(blocks), 6)
        for block in blocks:
            with self.subTest(block=block[:100]):
                self.assertIn(block, classic, 'Classic changed: update the Library copy or document the exact deliberate change')


# P16b: (first line, line that ends the New-only region) for the one-filter panel.
P16B_LIBRARY_NEW_ONLY = (
    ("const statusFilter = document.getElementById('status-filter');", "const seriesFilter = document.getElementById('series-filter');"),
    ('filterGroups.author = authorFilter;', "const filterCount = document.getElementById('filter-count');"),
    ('function updateFacetOptions() {', 'function clearLibraryFilters(focusTrigger = false) {'),
    ('function matchesStatusFilter(', 'function matchesFormatFilter('),
    ('function filterBooks() {', 'window.toggleSeries = function'),
    ('// The hidden multi-selects are the canonical filter state.', 'if (dashboardSearch) {'),
)


# P16e: the reset references and its helper are New-only. Keep the shared
# Classic filter/search blocks outside these exact slices.
P16E_LIBRARY_NEW_ONLY = (
    ('function clearLibraryFilters(focusTrigger = false) {',
     "// Offers a route into the Search tab's"),
)


# P16c: only the hero lifecycle is New-only. Its two touches to shared
# grid-count and polling code are pinned separately to catch accidental drift.
P16C_LIBRARY_NEW_ONLY = (
    ("const heroRoot = document.getElementById('library-hero');",
     "let refreshPaused = false;"),
)
P16C_LIBRARY_ALLOWED_CHANGES = (
    ("// The hero book leaves the grid as a standalone card; inside its series stack it stays.\n"
     "const heroHidden = card.dataset.heroExcluded === 'true' && !card.closest?.('.series-group');\n"
     "if (absId && !heroHidden && !seen.has(absId)) seen.set(absId, card);",
     "if (absId && !seen.has(absId)) seen.set(absId, card);"),
    ("refreshHeroFromPoll(data.mappings, cardsById);", ""),
)


# Shelf props and series grouping on flat views: New-only code around the shared sort and grouping.
SHELF_PROPS_LIBRARY_ALLOWED_CHANGES = (
    ('// Props are decoration: take them out so the sort only orders books, then put them back.\n'
     'function shelfPropsOn() {\n'
     'return !!libraryGrid?.closest(\'.library-page[data-view="spines"][data-shelf-props="true"]\');\n'
     '}\n'
     'function placeShelfProps() {\n'
     'if (shelfPropsOn()) window.bbShelfProps?.place(libraryGrid);\n'
     '}\n'
     'function clearShelfProps() {\n'
     'if (shelfPropsOn()) window.bbShelfProps?.clear(libraryGrid);\n'
     '}\n'
     'function flatLibraryView() {\n'
     'return !!libraryGrid?.closest(\'.library-page:not([data-view="covers"])\');\n'
     '}\n'
     '// Shelves and List cannot show stacks, so a grouped series sits together, in reading\n'
     '// order, where its (hidden) stack sorted.\n'
     'function gatherSeries() {\n'
     'const bySeries = new Map();\n'
     "libraryGrid.querySelectorAll(':scope > .book-card[data-series-container-id]').forEach(card => {\n"
     "const group = document.getElementById(card.dataset.seriesContainerId)?.closest('.series-group');\n"
     'if (!group || group.parentNode !== libraryGrid) return;\n'
     'if (!bySeries.has(group)) bySeries.set(group, []);\n'
     'bySeries.get(group).push(card);\n'
     '});\n'
     'const sequence = card => {\n'
     'const number = parseFloat(card.dataset.seriesSequence);\n'
     'return Number.isFinite(number) ? number : Infinity;\n'
     '};\n'
     'bySeries.forEach((cards, group) => {\n'
     'cards.sort((a, b) => (sequence(a) - sequence(b))\n'
     '|| (Number(a.dataset.seriesOrder || 0) - Number(b.dataset.seriesOrder || 0)));\n'
     'group.after(...cards);\n'
     '});\n'
     '}\n'
     'function sortBooks(sortBy, direction) {\n'
     'if (shelfPropsOn()) window.bbShelfProps?.clear(libraryGrid);\n'
     'dashboardGrids.forEach(grid => sortCards(grid, sortBy, direction));\n'
     'if (seriesGroupingToggle?.checked && flatLibraryView()) gatherSeries();\n'
     'placeShelfProps();\n'
     '}',
     'function sortBooks(sortBy, direction) {\n'
     'dashboardGrids.forEach(grid => sortCards(grid, sortBy, direction));\n'
     '}'),
    ('// Only Cards shows series stacks; the flat views keep each series together instead.\n'
     'const stacks = enabled && !flatLibraryView();\n'
     "document.body.classList.toggle('series-grouping-off', !stacks);\n"
     'if (stacks) restoreSeriesGroups();',
     "document.body.classList.toggle('series-grouping-off', !enabled);\n"
     'if (enabled) restoreSeriesGroups();'),
)

# P16a's intentional New-only changes, reversed exactly for the copied-Classic check.
P16A_LIBRARY_ALLOWED_CHANGES = (
    ("const libraryGrid = document.getElementById('library-grid');", "const dashboardSections = Array.from(document.querySelectorAll('.dashboard-section'));\nconst dashboardGrids = Array.from(document.querySelectorAll('.dashboard-section .book-grid'));"),
    ("const addBookSearchUrl = '{{ url_for('suggestions', tab='search') }}&q=';", "const addBookSearchUrl = '{{ url_for('suggestions', tab='search') }}&q=';\nconst notStartedSection = document.getElementById('not-started-section');\nconst notStartedHeader = document.getElementById('not-started-header');\nconst notStartedGrid = document.getElementById('not-started-grid');\nconst notStartedChevron = document.getElementById('not-started-chevron');"),
    ("function hasVisibleGridItems() {\nif (!libraryGrid) return false;\nreturn Array.from(libraryGrid.children).some(entry =>\n!entry.classList.contains('hidden') &&\nentry.style.display !== 'none' &&\n(entry.classList.contains('book-card') ||\n(entry.classList.contains('series-group') &&\n!document.body.classList.contains('series-grouping-off'))));", "function updateNotStartedChevron(isExpanded) {\nif (notStartedChevron) {\nnotStartedChevron.textContent = isExpanded ? '▼' : '▶';"),
    ('// Count every book once, regardless of its series presentation.', "if (notStartedHeader) {\nnotStartedHeader.setAttribute('aria-expanded', isExpanded ? 'true' : 'false');\n}\n}\nfunction updateDashboardSectionVisibility() {\ndashboardSections.forEach(section => {\nconst grid = section.querySelector('.book-grid');\nif (!grid) return;\nconst visibleCards = grid.querySelectorAll('.book-card:not(.hidden)');\nconst visibleGroups = grid.querySelectorAll('.series-group:not(.hidden)');\nif (visibleCards.length > 0 || visibleGroups.length > 0) {\nsection.classList.remove('hidden');\n} else {\nsection.classList.add('hidden');\n}\n});\n}\n// Finished volumes can appear in their series and under Finished.\n// Count each book once, regardless of grouping or duplicate cards."),
    ('const noResults = !hasVisibleGridItems();', "const noResults = document.querySelectorAll('.dashboard-section:not(.hidden)').length === 0;"),
    ("searchHandoff.classList.remove('hidden');\n}", "searchHandoff.classList.remove('hidden');\n}\nwindow.toggleNotStarted = function () {\nif (!notStartedGrid || !notStartedSection || !notStartedHeader) return;\nconst isShowing = notStartedGrid.classList.toggle('show');\nnotStartedSection.classList.toggle('active');\nnotStartedHeader.classList.toggle('active');\nupdateNotStartedChevron(isShowing);\ntry {\nlocalStorage.setItem('not_started_expanded', isShowing);\n} catch (e) {\nconsole.debug('LocalStorage error:', e);\n}\n};\n// Format and series are orthogonal axes, so each is its own predicate over\n// one card rather than a branch in a single mutually-exclusive filter."),
    ("reading: 'asc', // In progress, Not started, Finished; newest sync first", "status: 'asc',"),
    ("let savedSort = 'reading';\ntry { savedSort = localStorage.getItem('abs_kosync_sort') || 'reading'; } catch (e) { /* storage unavailable */ }\nif (savedSort === 'status' || !Object.prototype.hasOwnProperty.call(sortState, savedSort)) savedSort = 'reading';", "let savedSort = 'title';\ntry { savedSort = localStorage.getItem('abs_kosync_sort') || 'title'; } catch (e) { /* storage unavailable */ }"),
    ('const storedDirections = JSON.parse(savedSortState);\nif (storedDirections.status && !storedDirections.reading) {\nstoredDirections.reading = storedDirections.status;\n}\ndelete storedDirections.status;\nsortState = { ...sortState, ...storedDirections };', 'sortState = { ...sortState, ...JSON.parse(savedSortState) };'),
    ("function readingSortDetails(el) {\nconst cards = el.classList.contains('series-group')\n? Array.from(el.querySelectorAll('.book-card')) : [el];\nconst members = cards.length ? cards : [el];\nconst rank = Math.min(...members.map(card => {\nconst progress = parseFloat(card.dataset.progress || '0') || 0;\nif (progress > 0 && progress < 100) return 0;\nreturn progress >= 100 ? 2 : 1;\n}));\nreturn {\nrank,\nsyncAge: Math.min(getLastSyncAge(el), ...members.map(getLastSyncAge))\n};\n}", ''),
    ('let comparison = 0;', "let comparison = 0;\nconst isSeries = (el) => el.classList.contains('series-group');"),
    ("if (sortBy === 'reading') {\nconst statusA = readingSortDetails(a);\nconst statusB = readingSortDetails(b);\ncomparison = statusA.rank - statusB.rank;\nif (comparison === 0 && statusA.syncAge !== statusB.syncAge) {\ncomparison = statusA.syncAge < statusB.syncAge ? -1 : 1;\n}\nif (comparison === 0) comparison = sortTitleOf(a).localeCompare(sortTitleOf(b));\n} else if (sortBy === 'last_sync') {", "if (sortBy === 'last_sync') {"),
    ('return titleA.localeCompare(titleB);\n}', "return titleA.localeCompare(titleB);\n}\n} else if (sortBy === 'status') {\nvalA = a.dataset.status || '';\nvalB = b.dataset.status || '';\ncomparison = valA.localeCompare(valB);"),
    ('sortCards(libraryGrid, sortBy, direction);', 'dashboardGrids.forEach(grid => sortCards(grid, sortBy, direction));'),
    ('// .series-children rather than a child of it -- it needs the same tag-and-restore', '// .series-children rather than a child of it -- it is a duplicate of a\n// flat card just like the others, so it needs the same tag-and-restore'),
    ('if (!libraryGrid) return;', "const inProgressGrid = document.getElementById('in-progress-grid');\nconst notStartedGridEl = document.getElementById('not-started-grid');\nconst finishedGrid = document.getElementById('finished-grid');\n// Track abs-ids already rendered flat so series children don't duplicate.\nconst flatAbsIds = new Set();\ndocument.querySelectorAll('.book-grid > .book-card').forEach(c => {\nif (c.dataset.absId) flatAbsIds.add(c.dataset.absId);\n});"),
    ('libraryGrid.appendChild(card);', "const absId = card.dataset.absId || '';\nif (absId && flatAbsIds.has(absId)) {\ncard.classList.add('flatten-duplicate');\nreturn;\n}\nconst progress = parseFloat(card.dataset.progress || '0') || 0;\nlet target;\nif (progress > 0 && progress < 100) target = inProgressGrid;\nelse if (progress >= 100) target = finishedGrid;\nelse target = notStartedGridEl;\nif (target) {\ntarget.appendChild(card);\nif (absId) flatAbsIds.add(absId);\n}"),
    ('function restoreSeriesGroups() {', "function restoreSeriesGroups() {\n// Clear duplicate flags first.\ndocument.querySelectorAll('.book-card.flatten-duplicate').forEach(card => {\ncard.classList.remove('flatten-duplicate');\n});"),
    ("if (typeof filterBooks === 'function') filterBooks();", "if (typeof filterBooks === 'function') filterBooks();\nupdateDashboardSectionVisibility();"),
    ("}\ndocument.addEventListener('DOMContentLoaded', () => {", "}\ndocument.addEventListener('DOMContentLoaded', () => {\nif (notStartedHeader) {\nnotStartedHeader.addEventListener('click', window.toggleNotStarted);\nnotStartedHeader.addEventListener('keydown', (event) => {\nif (event.key === 'Enter' || event.key === ' ') {\nevent.preventDefault();\nwindow.toggleNotStarted();\n}\n});\n}\ntry {\nconst shouldExpand = localStorage.getItem('not_started_expanded') === 'true';\nif (shouldExpand && notStartedGrid && notStartedSection && notStartedHeader) {\nnotStartedGrid.classList.add('show');\nnotStartedSection.classList.add('active');\nnotStartedHeader.classList.add('active');\nupdateNotStartedChevron(true);\n} else {\nupdateNotStartedChevron(false);\n}\n} catch (e) {\nconsole.debug('LocalStorage error:', e);\nupdateNotStartedChevron(false);\n}"),
    ('if (libraryGrid) {', 'if (dashboardGrids.length > 0) {'),
)

# (New lines, original Classic lines): deliberate P3 compatibility changes only.
LIBRARY_ALLOWED_CHANGES = (("if (formatValue === 'paired') return card.dataset.syncMode === 'audiobook';", ''),
 ("                filterCount.textContent = hasActiveLibraryFilters()\n                    ? bbFormat({{ _('{shown} of {total} books')|tojson }}, {shown, total})\n                    : '';",
  "const noun = total === 1 ? 'book' : 'books';\n"
  'filterCount.textContent = shown === total\n'
  "? total + ' ' + noun\n"
  ": shown + ' of ' + total + ' ' + noun;"),
 # New retired "Has Audio" (Listening and reading + Audio only) and added "Has read-along".
 ("if (formatValue === 'readalong') return card.dataset.readalong === 'true';\n"
  "return (card.dataset.syncMode || 'audiobook') === formatValue;",
  "const syncMode = card.dataset.syncMode || 'audiobook';\n"
  "if (formatValue === 'has_audio') {\n"
  "return syncMode === 'audiobook' || syncMode === 'audiobook_only';\n"
  "}\n"
  "return syncMode === formatValue;"),
 # Multi-select: a facet keeps every picked option, not one select value.
 ("if (!select) return;\nArray.from(select.querySelectorAll('option')).forEach(option => {",
  "if (!select) return;\nconst selected = select.value;\nArray.from(select.querySelectorAll('option')).forEach(option => {"),
 ("const keep = count > 0 || option.selected;", "const keep = count > 0 || option.value === selected;"),
 ("let savedSort = 'title';\n"
  "try { savedSort = localStorage.getItem('abs_kosync_sort') || 'title'; } catch (e) { /* storage "
  'unavailable */ }',
  "const savedSort = localStorage.getItem('abs_kosync_sort') || 'title';"),
 ('let savedSortState;\n'
  "try { savedSortState = localStorage.getItem('abs_kosync_sort_state'); } catch (e) { /* storage "
  'unavailable */ }',
  "const savedSortState = localStorage.getItem('abs_kosync_sort_state');"),
 ('try {\n'
  "localStorage.setItem('abs_kosync_sort', sortBy);\n"
  "localStorage.setItem('abs_kosync_sort_state', JSON.stringify(sortState));\n"
  '} catch (e) { /* storage unavailable */ }',
  "localStorage.setItem('abs_kosync_sort', sortBy);\n"
  "localStorage.setItem('abs_kosync_sort_state', JSON.stringify(sortState));"),
 ('                        const cardsById = new Map();\n'
  "                        document.querySelectorAll('.book-card').forEach(card => {\n"
  '                            const list = cardsById.get(card.dataset.absId);\n'
  '                            if (list) list.push(card); else cardsById.set(card.dataset.absId, [card]);\n'
  '                        });\n'
  '                        data.mappings.forEach(book => {\n'
  '                            const cards = cardsById.get(String(book.abs_id));\n'
  '                            if (!cards) return;\n'
  '                            cards.forEach(card => {\n'
  '    ',
  'data.mappings.forEach(book => {\n'
  'const card = document.querySelector(`.book-card[data-abs-id="${book.abs_id}"]`);\n'
  'if (!card) return;\n'),
 # Forge and progress polling run on the activity- and visibility-aware bbPoller.
 ("function checkForgeStatus(signal) {", "function checkForgeStatus() {"),
 ("return fetch('/api/forge/active', { signal })", "fetch('/api/forge/active')"),
 ('return !!(tasks && tasks.length > 0);\n'
  '})\n'
  '.catch(e => console.debug("Forge status check failed", e));',
  '})\n'
  '.catch(e => console.debug("Forge status check failed", e));'),
 ("// 5s while a forge task is running or work was just started, 30s when idle\n"
  "// (tasks started elsewhere show up within one slow tick or on tab focus).\n"
  "window.bbForgePoll = bbPoller({ name: 'forge', fastMs: 5000, slowMs: 30000, run: checkForgeStatus });\n"
  "['syncNow', 'remapAlignment', 'generateReadalongEpub'].forEach(function (name) {\n"
  "var original = window[name];\n"
  "if (typeof original !== 'function') return;\n"
  "window[name] = function () {\n"
  "window.bbForgePoll.kick();\n"
  "return original.apply(this, arguments);\n"
  "};\n"
  "});",
  "// Poll every 5s while the tab is visible, and check at once when it is shown again\n"
  "setInterval(() => { if (!document.hidden) checkForgeStatus(); }, 5000);\n"
  "document.addEventListener('visibilitychange', () => { if (!document.hidden) checkForgeStatus(); });\n"
  "// Initial check\n"
  "document.addEventListener('DOMContentLoaded', checkForgeStatus);"),
 ("if (refreshPaused) return;",
  "// A hidden tab redraws nothing, so skip the round trip entirely.\n"
  "if (refreshPaused || document.hidden) {\n"
  "setTimeout(refreshDashboard, 30000);\n"
  "return;\n"
  "}"),
 ("function refreshDashboard(signal) {", "function refreshDashboard() {"),
 ("return fetch('/api/status/progress', { signal })", "fetch('/api/status/progress')"),
 ('})\n.catch(() => { });\n}',
  '})\n.catch(() => { })\n.finally(() => setTimeout(refreshDashboard, 30000));\n}'),
 ("bbPoller({ name: 'library-progress', fastMs: 30000, slowMs: 30000, immediate: false, run: refreshDashboard });",
  "setTimeout(refreshDashboard, 30000);"),
 # Cover badge/check/line: whole number, shown only when a state is above 0%.
 ("// Clear progress leaves 0% reset snapshots, so only a state above 0 counts as a position.\n"
  "const hasPosition = Object.values(book.states || {}).some(s => s.percentage > 0);\n"
  "const finished = hasPosition && book.unified_progress >= 100;\n"
  "const progressPercent = card.querySelector('.progress-percent');\n"
  "if (progressPercent) {\n"
  "progressPercent.textContent = `${Math.floor(book.unified_progress)}%`;\n"
  "progressPercent.hidden = !hasPosition || finished;\n"
  "}\n"
  "const progressDone = card.querySelector('.progress-done');\n"
  "if (progressDone) progressDone.hidden = !finished;\n"
  "const progressTrack = card.querySelector('.progress-track');\n"
  "if (progressTrack) progressTrack.hidden = !hasPosition || finished;",
  "// Update progress percentage text\n"
  "const progressPercent = card.querySelector('.progress-percent');\n"
  "if (progressPercent) {\n"
  "progressPercent.textContent = `${book.unified_progress.toFixed(1)}%`;\n"
  "}"),
 ('                            card.dataset.progress = book.unified_progress;\n'
  "                            card.querySelectorAll('[data-app-pct]').forEach(node => { const app = book.states && book.states[node.dataset.appPct]; if (app) node.textContent = app.percentage.toFixed(1) + '%'; });\n"
  "                            const spine = card.querySelector('.spine-progress');\n"
  '                            if (spine) spine.hidden = !finished;\n'
  "                            card.toggleAttribute('data-reading', hasPosition && !finished);\n"
  '                            if (book.last_sync_unix !== undefined) card.dataset.lastSyncUnix = '
  'book.last_sync_unix;\n'
  '                            if (book.last_slot !== undefined) updateFormatStrip(card, book.last_slot, '
  'book.last_slot_sync);\n'
  '                            });',
  ''))


# Each Library-header exception to the Classic script is pinned explicitly.
# This test removes only these approved deltas before comparing shared blocks.
LIBRARY_HEADER_ALLOWED_CHANGES = (
    ("                    banner.classList.toggle('active', isShowing);\n                    banner.setAttribute('aria-expanded', String(isShowing));\n                    document.getElementById('suggestions-section').hidden = !isShowing;",
     "                    banner.classList.toggle('active');"),
    ("                                banner.setAttribute('aria-expanded', 'true');\n                                document.getElementById('suggestions-section').hidden = false;",
     ""),
    ("            const attentionOnlyFilter = document.getElementById('attention-only-filter');",
     ""),
    ("            const attentionPopover = document.getElementById('needs-attention');\n            const attentionTrigger = attentionPopover?.querySelector('summary');\n            if (attentionPopover) {\n                function positionAttentionPopover() {\n                    if (!attentionPopover.open) return;\n                    const panel = attentionPopover.querySelector('.attention-list');\n                    if (!panel) return;\n                    panel.style.removeProperty('--attention-shift');\n                    const bounds = panel.getBoundingClientRect();\n                    const left = Math.max(14, Math.min(bounds.left, window.innerWidth - bounds.width - 14));\n                    panel.style.setProperty('--attention-shift', (left - bounds.left) + 'px');\n                }\n                attentionPopover.addEventListener('toggle', positionAttentionPopover);\n                window.addEventListener('resize', positionAttentionPopover);\n                document.addEventListener('click', event => {\n                    if (attentionPopover.open && !attentionPopover.contains(event.target)) {\n                        attentionPopover.open = false;\n                    }\n                });\n                document.addEventListener('keydown', event => {\n                    if (event.key === 'Escape' && attentionPopover.open) {\n                        event.preventDefault();\n                        attentionPopover.open = false;\n                        attentionTrigger?.focus();\n                    }\n                });\n            }",
     ""),
    ("            function needsAttention(card) {\n                return card.classList.contains('out-of-sync')\n                    || ['error', 'failed', 'failed_retry_later', 'failed_permanent'].includes(card.dataset.status);\n            }",
     ""),
)


# P4/P5 Discover: every deviation from the copied Classic script is intentional.
# (Original anchor, New anchor, fingerprint of the complete New hunk, rationale.)
DISCOVER_ALLOWED_CHANGES = (
    ('', 'const ebookSelectedKeys = new Set();', '9311ccb1db68b3ca',
     'Separate ebook-only checkbox state and generation'),
    ('', 'window.clearSuggestionsSearch = function clearSuggestionsSearch() {', 'c3d54b80faadda62',
     'Expose acquisition handoff reset and preserve watch review on refresh (New only)'),
    ('', "if (tab === 'ebook_only') {", 'adf84095df1bdf79',
     'Reset ebook-only selection when its scan changes'),
    ("$('layout').classList.toggle('no-queue', tab === 'ebook_only');",
     '// P4: The same queue stays alongside all three Discover tabs.', 'dc8dd9832b3bf8aa',
     'Keep the shared queue visible on all tabs'),
    ('', 'if (top && !entry.bulk_eligible', '68d497d7f62024e6',
     'Display Classic 60+ Good match and server-derived Needs review'),
    ('chips.push(`<span class="source-badge exact"',
     'chips.push(`<span class="source-badge exact"', 'dbdf2a56df70c316',
     'Use Exact match instead of Exact'),
    ('<button type="button" class="btn btn-small btn-muted" data-act="review"',
     '<button type="button" class="btn btn-small btn-muted" data-act="review"',
     'ec0194e4eeb91021', 'Label the existing review-panel action Compare'),
    ('', '<input type="checkbox" class="ebook-row-check"', '926585e90630e26e',
     'Show ebook-only checkboxes'),
    ('list.innerHTML = pinned + (rows.length ? `<div class="flat-list" role="list">',
     'list.innerHTML = pinned + (rows.length ? `<div class="flat-list" role="list">',
     '2d5b1798c74f69d5', 'Offer acquisition under ordinary Search results, never watch review (New only)'),
    ('', 'updateEbookSelectionUi();', '931e7fe32e137cb2',
     'Update ebook selection state after every render'),
    ("addManyToQueue(visibleEntries('pairs').filter",
     '// P4: Select exact, server-eligible pairs;', 'b7449253c1dd7fb7',
     'Select all exact matches without queuing or selecting review pairs'),
    ("if (box.classList.contains('row-check')) {",
     "if (box.classList.contains('ebook-row-check')) {", '46a6e59e4ff26f59',
     'Delegate ebook checkbox events without touching pair handling'),
    ('', 'initAcquisition();', '3161f7c71c8e28a4',
     'Start the get-the-missing-half controls (New only)'),
)


class TestDiscoverScriptDrift(unittest.TestCase):
    def test_copied_classic_discover_scripts_have_only_listed_p4_changes(self):
        """No silent Classic drift, including translated strings and queue handlers."""
        import difflib
        import hashlib
        from pathlib import Path

        root = Path(__file__).resolve().parent.parent
        original = discover_template_source('suggestions.html')
        classic_base = (root / 'templates/base.html').read_text(encoding='utf-8')
        current = discover_template_source('next/_discover_scripts.html')
        classic_helper = classic_base.split('<script>', 1)[1].split('</script>', 1)[0]
        new_helper = current.split('<script>', 1)[1].split('</script>', 1)[0]
        self.assertEqual(new_helper, classic_helper)

        classic_script = original.split('<script>', 1)[1].split('</script>', 1)[0]
        new_script = current.split('<script>', 2)[2].split('</script>', 1)[0]
        self.assertIn('// P4-only additions.', new_script)
        copied = new_script.split('    // P4-only additions.', 1)[0]
        normalize = lambda source: [line.strip() for line in source.splitlines() if line.strip()]
        before, after = normalize(classic_script), normalize(copied)
        observed = []
        for tag, a, b, c, d in difflib.SequenceMatcher(
                a=before, b=after, autojunk=False).get_opcodes():
            if tag == 'equal':
                continue
            old_anchor = before[a] if a < b else ''
            new_anchor = after[c] if c < d else ''
            fingerprint = hashlib.sha256('\n'.join(after[c:d]).encode()).hexdigest()[:16]
            observed.append((old_anchor, new_anchor, fingerprint))
        self.assertEqual(len(observed), len(DISCOVER_ALLOWED_CHANGES))
        for changed, allowed in zip(observed, DISCOVER_ALLOWED_CHANGES):
            old_anchor, new_anchor, fingerprint, rationale = allowed
            with self.subTest(change=rationale):
                self.assertTrue(changed[0].startswith(old_anchor))
                self.assertTrue(changed[1].startswith(new_anchor))
                self.assertEqual(changed[2], fingerprint)

    def test_next_queue_copy_only_adds_format_tags(self):
        from pathlib import Path
        root = Path(__file__).resolve().parent.parent / 'templates'
        original = (root / '_match_queue_panel.html').read_text(encoding='utf-8')
        next_queue = (root / 'next/_match_queue_panel.html').read_text(encoding='utf-8')
        added = '''    <div class="queue-item-info">
        {% if item.audio_only %}<span class="queue-kind">{{ _('Audio only') }}</span>
        {% elif not item.audio_source %}<span class="queue-kind">{{ _('Ebook only') }}</span>
        {% else %}<span class="queue-kind">{{ _('Match') }}</span>{% endif %}'''
        self.assertIn(added, next_queue)
        self.assertEqual(next_queue.replace(added, '    <div class="queue-item-info">', 1), original)


class TestOpsPages(unittest.TestCase):
    """P5 page routing and authorization stay the same in Classic and New."""

    setUp = foundation.TestUiModeRoutes.setUp
    tearDown = foundation.TestUiModeRoutes.tearDown
    _login = foundation.TestUiModeRoutes._login

    def _capture(self, route):
        observed = []

        def capture(_sender, template, **_extra):
            observed.append(template.name)

        template_rendered.connect(capture, self.app)
        try:
            response = self.client.get(route)
        finally:
            template_rendered.disconnect(capture, self.app)
        return response, observed

    def test_default_classic_template_for_all_four_routes(self):
        for username, route, template in (
            ('ui-reader', '/job-queue', 'job_queue.html'),
            ('ui-reader', '/stats', 'stats.html'),
            ('ui-reader', '/whats-new', 'whats_new.html'),
            ('ui-admin', '/logs', 'logs.html'),
        ):
            with self.subTest(route=route):
                self._login(username)
                response, observed = self._capture(route)
                self.assertEqual(response.status_code, 200)
                self.assertIn(template, observed)
                self.assertNotIn(f'next/{template}', observed)
                self.client.get('/logout')

    def test_new_templates_keep_reader_stats_and_restrict_logs(self):
        self.service.set_user_credential(self.reader.id, 'UI_MODE', 'new')
        self.service.set_user_credential(self.admin.id, 'UI_MODE', 'new')
        self._login('ui-reader')
        for route, template in (
            ('/job-queue', 'job_queue.html'),
            ('/stats', 'stats.html'),
            ('/whats-new', 'whats_new.html'),
        ):
            with self.subTest(route=route):
                response, observed = self._capture(route)
                self.assertEqual(response.status_code, 200)
                self.assertIn(f'next/{template}', observed)
                self.assertIn('rail-nav', response.get_data(as_text=True))
        self.assertEqual(self.client.get('/logs').status_code, 403)
        self.assertEqual(self.client.get('/api/logs').status_code, 403)
        self.assertEqual(self.client.get('/api/logs/live').status_code, 403)
        self.assertEqual(self.client.get('/stats?unused=1').status_code, 200)
        self.client.get('/logout')
        self._login('ui-admin')
        response, observed = self._capture('/logs')
        self.assertEqual(response.status_code, 200)
        self.assertIn('next/logs.html', observed)
        response, observed = self._capture('/logs?embed=1')
        self.assertEqual(response.status_code, 200)
        self.assertIn('next/logs.html', observed)
        self.assertNotIn('rail-nav', response.get_data(as_text=True))
        self.assertIn('logContent', response.get_data(as_text=True))

    def test_processing_failed_jobs_first_and_existing_reorder_forms(self):
        self.service.set_user_credential(self.reader.id, 'UI_MODE', 'new')
        self._login('ui-reader')
        def row(title, status, *, detail='', queue_key=None):
            return dict(title=title, operation='Forge / Alignment', status=status,
                        detail=detail, order=2, percent=27.5, epub3=False,
                        timestamp=None, queue_key=queue_key, queue='alignment',
                        can_move_up=True, can_move_down=True)
        snapshot = {
            'running': [row('Active title', 'running')],
            'pending': [row('Waiting title', 'queued', queue_key='owned-book')],
            'recent': [row('Completed title', 'completed'),
                       row('Failed title', 'failed', detail='Transcription failed: bad file')],
        }
        with patch('src.web_server.build_job_queue_view', return_value=snapshot):
            response = self.client.get('/job-queue')
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertIn('Processing now', html)
        self.assertIn('Finished (7 days)', html)
        self.assertLess(html.index('Failed title'), html.index('Completed title'))
        self.assertIn('Transcription failed: bad file', html)
        self.assertIn('name="direction" value="up"', html)
        self.assertIn('name="direction" value="down"', html)
        self.assertIn('name="direction" value="top"', html)
        self.assertIn('name="queue_key" value="owned-book"', html)
        self.assertIn('action="/job-queue/reorder"', html)
        self.assertIn('20000', html)
        self.assertIn('reorderSubmitting', html)

    def test_stats_dashboard_and_logs_live_controls_are_preserved(self):
        self._login('ui-reader')
        stats_scripts = []
        for mode in ('classic', 'new'):
            with self.subTest(mode=mode):
                self.service.set_user_credential(self.reader.id, 'UI_MODE', mode)
                response = self.client.get('/stats')
                self.assertEqual(response.status_code, 200)
                html = response.get_data(as_text=True)
                for expected in (
                    '/static/vendor/chart.umd.min.js',
                    '/api/stats/reading-calendar', '/api/stats/reading-day',
                    '/api/stats/book-detail', '/api/stats/yearly-recap',
                    'data-tab="combined"', 'data-tab="reading"', 'data-tab="listening"',
                    'day-detail-backdrop', 'book-detail-backdrop', 'loadYearlyRecap(',
                    'const BRIDGE_TIMEZONE =',
                    'refreshButton.addEventListener("click", () => loadStats(true));',
                    'loadStats();',
                ):
                    self.assertIn(expected, html)
                scripts = re.findall(r'<script\b[^>]*>.*?</script>', html, flags=re.DOTALL)
                chart = [i for i, script in enumerate(scripts) if '/static/vendor/chart.umd.min.js' in script]
                stats = [i for i, script in enumerate(scripts) if 'const BRIDGE_TIMEZONE =' in script]
                self.assertEqual(len(chart), 1)
                self.assertEqual(len(stats), 1)
                self.assertLess(chart[0], stats[0])
                stats_scripts.append(scripts[stats[0]].strip())
        self.assertEqual(stats_scripts[0], stats_scripts[1])
        self.client.get('/logout')
        logs_scripts = []
        for mode in ('classic', 'new'):
            self.service.set_user_credential(self.admin.id, 'UI_MODE', mode)
            self._login('ui-admin')
            for path in ('/logs', '/logs?embed=1'):
                with self.subTest(mode=mode, path=path):
                    response = self.client.get(path)
                    self.assertEqual(response.status_code, 200)
                    html = response.get_data(as_text=True)
                    for expected in (
                        '/api/logs', '/api/logs/live', 'id="logLevel"', 'id="searchInput"',
                        'id="linesCount"', 'id="autoRefresh"', 'id="liveMode"',
                        'id="loadMore"', 'toggleLiveMode();', 'id="scrollToTop"',
                        'id="scrollToBottom"', 'bbPlural(LINES_TOTAL,',
                        'setInterval(() => { if (!document.hidden) fetchLiveLogs(); }, 2000)',
                        'setInterval(() => { if (!document.hidden) fetchLogs(); }, 30000)',
                    ):
                        self.assertIn(expected, html)
                    scripts = re.findall(r'<script\b[^>]*>.*?</script>', html, flags=re.DOTALL)
                    shared = [i for i, script in enumerate(scripts)
                              if 'let autoRefreshInterval = null;' in script]
                    options = [i for i, script in enumerate(scripts)
                               if "document.getElementById('logsOptionsToggle')" in script]
                    self.assertEqual(len(shared), 1)
                    self.assertEqual(len(options), int(mode == 'new'))
                    if options:
                        self.assertLess(shared[0], options[0])
                        self.assertIn("options.classList.toggle('open')", scripts[options[0]])
                    if path == '/logs':
                        logs_scripts.append(scripts[shared[0]].strip())
            self.client.get('/logout')
        self.assertEqual(logs_scripts[0], logs_scripts[1])

    def test_logs_admin_only_classic_and_new_including_embedded(self):
        for mode in ('classic', 'new'):
            self.service.set_user_credential(self.reader.id, 'UI_MODE', mode)
            self.service.set_user_credential(self.admin.id, 'UI_MODE', mode)
            self._login('ui-reader')
            for path in ('/logs', '/logs?embed=1', '/api/logs', '/api/logs/live'):
                with self.subTest(mode=mode, user='reader', path=path):
                    self.assertEqual(self.client.get(path).status_code, 403)
            self.client.get('/logout')
            self._login('ui-admin')
            for path in ('/logs', '/logs?embed=1'):
                with self.subTest(mode=mode, user='admin', path=path):
                    self.assertEqual(self.client.get(path).status_code, 200)
            self.client.get('/logout')


class TestOpsScriptDrift(unittest.TestCase):
    """P5 scripts stay shared where included and in sync where copied.

    Deliberate template-only differences:
    * next/base.html and an operations stylesheet, never changes in Classic;
    * Processing title and section labels, failed-first display for Finished;
    * New shell CSS aliases, content wrapper, and preserved iframe embed mode;
    * Logs uses text-only level options and a sprite icon instead of UI emoji;
    * What’s New has no Classic script to copy.
    """

    def test_classic_scripts_match_p5_partials_exactly(self):
        from pathlib import Path
        root = Path(__file__).resolve().parent.parent / 'templates'
        for page, start, end in (
            ('job_queue', "\n{% if queue_view['running'] %}\n<script>", "\n{% endblock %}\n{% endblock %}"),
            ('stats', None, None),
            ('logs', '\n<script>', "\n{% endblock %}"),
        ):
            with self.subTest(page=page):
                original = (root / f'{page}.html').read_text(encoding='utf-8')
                partial = (root / 'next' / f'_{page}_scripts.html').read_text(encoding='utf-8')
                if page == 'job_queue':
                    shared_include = "{% include 'next/_job_queue_scripts.html' %}"
                    new_page = (root / 'next' / 'job_queue.html').read_text(encoding='utf-8')
                    self.assertIn(shared_include, original)
                    self.assertIn(shared_include, new_page)
                    self.assertIn("acquisition_jobs.js", partial)
                    self.assertIn("setInterval", partial)
                    continue
                elif page == 'stats':
                    shared_include = "{% include 'next/_stats_scripts.html' %}"
                    new_page = (root / 'next' / 'stats.html').read_text(encoding='utf-8')
                    self.assertEqual(original.count(shared_include), 1)
                    self.assertEqual(new_page.count(shared_include), 1)
                    self.assertLess(original.index('{% block content %}'), original.index(shared_include))
                    self.assertLess(original.index(shared_include), original.rfind('{% endblock %}'))
                    self.assertNotIn('{% block scripts %}', original)
                    self.assertIn('{% block scripts %}' + shared_include + '{% endblock %}', new_page)
                    self.assertNotIn('<script', original)
                    self.assertEqual(partial.count('/static/vendor/chart.umd.min.js'), 1)
                    self.assertEqual(partial.count('const BRIDGE_TIMEZONE ='), 1)
                    continue
                elif page == 'logs':
                    shared_include = "{% include 'next/_logs_scripts.html' %}"
                    new_page = (root / 'next' / 'logs.html').read_text(encoding='utf-8')
                    self.assertEqual(original.count(shared_include), 1)
                    self.assertEqual(new_page.count(shared_include), 1)
                    self.assertLess(original.index('{% block content %}'), original.index(shared_include))
                    self.assertLess(original.index(shared_include), original.rfind('{% endblock %}'))
                    self.assertNotIn('{% block scripts %}', original)
                    self.assertNotIn('<script', original)
                    self.assertIn('{% block scripts %}' + shared_include, new_page)
                    self.assertEqual(new_page.count('<script>'), 1)
                    self.assertLess(new_page.index(shared_include), new_page.index('<script>'))
                    self.assertIn("document.getElementById('logsOptionsToggle')", new_page)
                    self.assertEqual(partial.count('let autoRefreshInterval = null;'), 1)
                    self.assertIn('plural_forms()', partial)
                    continue
                else:
                    expected = original[original.index(start):original.rindex(end)]
                self.assertEqual(partial.strip(), expected.strip(),
                                 f'Classic {page} logic drifted; sync New partial verbatim')
        news = (root / 'whats_new.html').read_text(encoding='utf-8')
        self.assertNotIn('<script', news)
        self.assertNotIn('<script', (root / 'next/_whats_new_scripts.html').read_text(encoding='utf-8'))
        new_logs = (root / 'next/logs.html').read_text(encoding='utf-8')
        self.assertIn('/static/icons.svg#logs', new_logs)
        for old_emoji in ('🔍 DEBUG', 'ℹ️ INFO', '⚠️ WARNING', '❌ ERROR', '🚨 CRITICAL', '📜'):
            self.assertNotIn(old_emoji, new_logs)

    def test_p6_classic_settings_and_account_scripts_remain_verbatim(self):
        """Classic and New share each nonempty P6 script partial once."""
        from pathlib import Path
        root = Path(__file__).resolve().parent.parent / 'templates'
        for page in ('settings', 'account', 'account_integrations',
                     'admin_users', 'admin_user_integrations'):
            with self.subTest(page=page):
                classic = (root / f'{page}.html').read_text(encoding='utf-8')
                partial = (root / 'next' / f'_{page}_scripts.html').read_text(encoding='utf-8')
                if not partial.strip():
                    self.assertNotIn('<script', classic)
                    continue
                shared_include = '{% include "next/_' + page + '_scripts.html" %}'
                new_page = (root / 'next' / f'{page}.html').read_text(encoding='utf-8')
                self.assertEqual(classic.count(shared_include), 1)
                self.assertEqual(new_page.count(shared_include), 1)
                self.assertNotIn('<script', classic)
                self.assertLess(classic.index('{% block content %}'), classic.index(shared_include))
                self.assertLess(classic.index(shared_include), classic.rfind('{% endblock %}'))

    def test_all_classic_ops_targets_exist_in_new(self):
        import re
        from pathlib import Path
        root = Path(__file__).resolve().parent.parent / 'templates'
        for page in ('job_queue', 'stats', 'logs', 'whats_new'):
            original = (root / f'{page}.html').read_text(encoding='utf-8')
            next_page = (root / 'next' / f'{page}.html').read_text(encoding='utf-8')
            scripts = (root / 'next' / f'_{page}_scripts.html').read_text(encoding='utf-8')
            source = next_page + '\n' + scripts
            if page in ('stats', 'logs'):
                original += '\n' + scripts  # Classic includes these partials rather than copying them.
            targets = re.findall(r'fetch\s*\(|href="/[^\"]*|action="/[^\"]*|url_for\s*\(', original)
            for target in targets:
                with self.subTest(page=page, target=target):
                    self.assertIn(target, source)


class TestLogsSplitLayout(unittest.TestCase):
    """The New Logs layout keeps control ids while isolating the log scroller."""

    def test_logs_page_keeps_every_control_and_adds_the_side_panel(self):
        from pathlib import Path
        html = (Path(__file__).resolve().parents[1] / 'templates/next/logs.html').read_text(encoding='utf-8')
        for marker in ('class="logs-side"', 'id="logsOptionsToggle"', 'id="logsOptions"'):
            self.assertIn(marker, html)
        for element_id in (
            'logLevel', 'searchInput', 'linesCount', 'refreshBtn', 'autoRefresh',
            'liveMode', 'logContent', 'loadMore', 'scrollToTop', 'scrollToBottom',
            'totalLinesStats', 'displayedLinesStats', 'lastUpdated',
        ):
            with self.subTest(element_id=element_id):
                self.assertEqual(html.count(f'id="{element_id}"'), 1)
        self.assertLess(html.index('id="searchInput"'), html.index('id="logsOptions"'))
        self.assertLess(html.index('id="logsOptions"'), html.index('id="linesCount"'))

    def test_log_list_is_the_only_scroller(self):
        from pathlib import Path
        css = (Path(__file__).resolve().parents[1] / 'static/css/next-ops.css').read_text(encoding='utf-8')
        self.assertIn('body:has(.ops-logs:not(.embed)) .app-shell { height: 100dvh;', css)
        self.assertIn('.view .logs-wrap:not(.embed) .log-container { height: auto;', css)
        self.assertNotIn('flex: 1 1 180px', css)


class TestStatsPhoneHeader(unittest.TestCase):
    """The Stats introduction stays concise in the phone layout."""

    def test_stats_intro_is_trimmed_on_phones(self):
        from pathlib import Path
        css = (Path(__file__).resolve().parents[1] / 'static/css/next-ops.css').read_text(encoding='utf-8')
        rule = '.view .stats-wrap .hero p, .view .stats-wrap .hero-meta { display: none; }'
        self.assertIn(rule, css)
        phone_block = css.rfind('@media (max-width: 760px)', 0, css.index(rule))
        self.assertNotEqual(phone_block, -1)
        self.assertGreater(css.index(rule), phone_block)
