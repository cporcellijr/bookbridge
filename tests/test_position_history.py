"""Position history: what is kept, who sees it, and the book page's History section."""
import json
import re
import tempfile
import unittest
from html import unescape
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import tests.test_ui_new_foundation as foundation
from src.db.database_service import DatabaseService
from src.db.models import Book
from src.db.repositories.position_history import POSITION_HISTORY_LIMIT
from src.services.position_history import RestoreError, _abs_took_it

HOUR = 3600.0


class TestPositionHistoryStorage(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.path = str(Path(self.folder.name) / 'test.db')
        self.db = DatabaseService(self.path)
        self.addCleanup(lambda: self.db.db_manager.close())
        self.alice = self.db.create_user('alice', 'pw', role='admin').id
        self.bob = self.db.create_user('bob', 'pw').id
        for abs_id in ('book', 'other'):
            self.db.save_book(Book(abs_id=abs_id, abs_title=abs_id, status='active'))
            self.db.link_user_book(self.alice, abs_id)
            self.db.link_user_book(self.bob, abs_id)

    def at(self, when, pct, leader='abs', kind='sync', user=None, abs_id='book', **extra):
        self.db.record_position(abs_id, kind=kind, leader_client=leader, percentage=pct, recorded_at=when,
                                user_id=user or self.alice, **extra)

    def places(self, abs_id='book', user=None):
        return [round(e.percentage, 4) for e in self.db.get_position_history(abs_id, user or self.alice)]

    def test_small_moves_are_merged_for_ten_minutes(self):
        for minute, pct in ((0, .40), (4, .405), (9, .41), (11, .412)):
            self.at(1000 + minute * 60, pct)
        self.assertEqual(self.places(), [.412, .41])

    def test_a_jump_a_move_back_or_another_app_opens_a_new_entry(self):
        self.at(1000, .40)
        self.at(1010, .45)
        self.at(1020, .449)
        self.at(1030, .451, leader='kosync')
        self.assertEqual(self.places(), [.451, .449, .45, .40])

    def test_the_same_place_is_not_recorded_twice(self):
        self.at(1000, .40, audio_ts=4 * HOUR, duration=10 * HOUR)
        self.at(9000, .37, leader='kosync', audio_ts=4 * HOUR + 1, duration=10 * HOUR)  # another scale, same second
        self.assertEqual(self.places(), [.40])

    def test_the_place_before_the_first_entry_is_kept(self):
        before = {'leader_client': 'abs', 'percentage': .30, 'audio_ts': 100.0, 'positions': {}, 'recorded_at': 500}
        self.at(1000, .90, baseline=before)
        self.at(1100, .95, baseline=before)
        self.assertEqual(self.places(), [.95, .90, .30])

    def test_the_place_before_a_small_first_move_is_kept(self):
        before = {'leader_client': 'abs', 'percentage': .30, 'audio_ts': None, 'positions': {}, 'recorded_at': 900}
        self.at(1000, .31, baseline=before)
        self.assertEqual(self.places(), [.31, .30])

    def test_a_restore_an_app_is_still_waiting_for_is_never_dropped(self):
        self.at(500, .41, kind='restore', hold={'clients': {'abs': {'pct': .62}}, 'reports': {}})
        for i in range(POSITION_HISTORY_LIMIT + 5):
            self.at(1000 + i * 700, i / 1000)
        self.assertEqual(self.db.get_restore_holds(self.alice), {'book': {'abs': {'pct': .62}}})

    def test_only_the_newest_entries_are_kept(self):
        for i in range(POSITION_HISTORY_LIMIT + 5):
            self.at(1000 + i * 700, i / 1000)
        places = self.places()
        self.assertEqual(len(places), POSITION_HISTORY_LIMIT)
        self.assertEqual(places[0], round((POSITION_HISTORY_LIMIT + 4) / 1000, 4))

    def test_readers_have_their_own_history(self):
        self.at(1000, .40)
        self.at(1000, .70, user=self.bob)
        entry = self.db.get_position_history('book', self.bob)[0]
        self.assertEqual(self.places(), [.40])
        self.assertIsNone(self.db.get_position_history_entry(entry.id, 'book', self.alice))
        self.assertIsNone(self.db.get_position_history_entry(entry.id, 'other', self.bob))
        self.assertIsNotNone(self.db.get_position_history_entry(entry.id, 'book', self.bob))

    def test_only_the_last_restore_holds_an_app(self):
        hold = {'clients': {'abs': {'pct': .62}}, 'reports': {}}
        self.at(1000, .41, kind='restore', hold=hold)
        self.assertEqual(self.db.get_restore_holds(self.alice), {'book': {'abs': {'pct': .62}}})
        self.assertEqual(self.db.get_restore_holds(self.bob), {})
        self.at(2000, .0, kind='clear')
        self.assertEqual(self.db.get_restore_holds(self.alice), {})

    def test_a_restore_under_way_replaces_the_one_before_it_only_once_it_is_finished(self):
        def hold(pct):
            return {'clients': {'abs': {'pct': pct}, 'kosync': {'pct': pct}}, 'reports': {'x': ['p', pct]}}
        self.at(1000, .41, kind='restore', hold=hold(.62))
        for finish in (False, True):
            entry = self.db.record_position('book', kind='restore', leader_client='abs', percentage=.30,
                                            recorded_at=2000, user_id=self.alice, hold=hold(.41), pending=True)
            self.assertEqual(self.db.get_restore_holds(self.alice)['book']['abs'], {'pct': .41})
            if finish:
                self.db.finish_restore(entry, {'abs': {'pct': .41}})
                self.assertEqual(self.db.get_restore_holds(self.alice), {'book': {'abs': {'pct': .41}}})
                self.assertEqual(self.db.get_kosync_reports_before_restore('book', self.alice), {'x': ['p', .41]})
                self.db.release_restore_hold('book', 'abs', self.alice)
                self.assertEqual(self.db.get_restore_holds(self.alice), {})
            else:
                self.db.cancel_restore(entry)
                self.assertEqual(self.db.get_restore_holds(self.alice)['book']['abs'], {'pct': .62})

    def test_a_place_chosen_while_a_restore_runs_leaves_nothing_waiting(self):
        entry = self.db.record_position('book', kind='restore', leader_client='abs', percentage=.41, recorded_at=1000,
                                        user_id=self.alice, hold={'clients': {'abs': {'pct': .62}}}, pending=True)
        self.at(1001, 1.0, kind='complete')
        self.db.finish_restore(entry, {'abs': {'pct': .62}})
        self.assertEqual(self.places(), [1.0, .41])
        self.assertEqual(self.db.get_restore_holds(self.alice), {})

    def test_history_goes_with_the_book_the_reader_and_a_merge(self):
        for abs_id in ('book', 'other'):
            self.at(1000, .40, abs_id=abs_id)
            self.at(1000, .70, abs_id=abs_id, user=self.bob)
        self.db.delete_position_history('book', self.alice)
        self.assertEqual((self.places(), self.places(user=self.bob)), ([], [.70]))
        self.db.migrate_book_data('book', 'other', delete_source=True)
        self.assertEqual(self.places('other', self.bob), [.70, .70])
        self.db.delete_user(self.bob)
        self.assertEqual(self.places('other', self.bob), [])
        self.db.delete_book('other')
        self.assertEqual(self.places('other'), [])


class TestAudiobookshelfEbookReadBack(unittest.TestCase):
    def test_an_ebook_that_did_not_move_is_not_reported_as_moved(self):
        client = SimpleNamespace(_resolve_target_id=lambda book: 'epub-item', abs_client=Mock())
        for progress, moved in (({'ebookProgress': .41}, True), ({'ebookProgress': .62}, False), ({}, False), (None, False)):
            client.abs_client.get_progress.return_value = progress
            with self.subTest(progress=progress):
                self.assertIs(_abs_took_it('ABSEbook', client, None, {'pct': .41}), moved)


class TestHistorySection(unittest.TestCase):
    _login = foundation.TestUiModeRoutes._login
    tearDown = foundation.TestUiModeRoutes.tearDown

    def setUp(self):
        foundation.TestUiModeRoutes.setUp(self)
        self.service.save_book(Book(abs_id='book-1', abs_title='Book', ebook_filename='b.epub', status='active', duration=36000))
        self.service.link_user_book(self.reader.id, 'book-1')
        self._login('ui-reader')

    def record(self, pct, when, kind='sync', leader='abs', **extra):
        self.service.record_position('book-1', kind=kind, leader_client=leader, percentage=pct, recorded_at=when,
                                     user_id=self.reader.id, **extra)

    def section(self):
        text = self.client.get('/book/book-1?fragment=1').get_data(as_text=True)
        return re.search(r'<section class="book-section book-history".*?</section>', text, re.S).group(0)

    def test_empty_history_says_so(self):
        self.assertIn('No history yet', self.section())

    def test_entries_are_listed_newest_first_and_the_current_one_has_no_restore(self):
        self.record(.41, 1000, audio_ts=18200)
        self.record(.62, 2000, leader='kosync', audio_ts=22320)
        self.record(.41, 3000, kind='restore', leader='abs', audio_ts=18200)
        rows = re.findall(r'<li data-history-entry.*?</li>', self.section(), re.S)
        self.assertEqual(len(rows), 3)
        self.assertIn('Restored by you', rows[0])
        self.assertIn('Current', rows[0])
        self.assertNotIn('data-history-restore', rows[0])
        self.assertIn('KoSync', rows[1])
        self.assertIn('62.0% · 6:12:00', rows[1])
        self.assertIn('data-history-restore', rows[1])
        self.assertIn('Audiobookshelf', rows[2])

    def test_older_entries_wait_behind_a_button(self):
        for i in range(10):
            self.record(i * .05 + .01, 1000 + i * 1000)
        section = self.section()
        self.assertEqual(len(re.findall(r'<li data-history-entry="\d+" hidden>', section)), 2)
        self.assertIn('data-history-more', section)

    def test_labels_reach_the_script_as_json(self):
        labels = json.loads(unescape(re.search(r'data-labels="([^"]*)"', self.section()).group(1)))
        self.assertEqual(labels['abs'], 'Audiobookshelf')

    def test_another_readers_history_is_not_shown(self):
        self.service.record_position('book-1', kind='sync', leader_client='abs', percentage=.77, user_id=self.admin.id)
        self.assertIn('No history yet', self.section())

    def test_restore_route(self):
        from src import web_server
        url = '/api/book/book-1/restore-position'
        with patch.object(web_server, 'manager') as manager:
            manager.restore_position.return_value = {'percentage': .41, 'audio_ts': None, 'moved': ['ABS'], 'failed': []}
            response = self.client.post(url, json={'entry': 7})
            self.assertEqual((response.status_code, response.json['moved']), (200, ['ABS']))
            self.assertEqual(manager.restore_position.call_args.args, ('book-1', 7))
            self.assertEqual(manager.restore_position.call_args.kwargs['user_id'], self.reader.id)
            self.client.post(url, json={'entry': 7, 'recorded_at': 1798470123.456789})
            self.assertEqual(manager.restore_position.call_args.kwargs['shown_at'], 1798470123.456789)
            for code, status in (('not_found', 404), ('busy', 409), ('nothing_moved', 502)):
                manager.restore_position.side_effect = RestoreError(code)
                response = self.client.post(url, json={'entry': 7})
                self.assertEqual(response.status_code, status)
                self.assertTrue(response.json['error'])
            manager.restore_position.reset_mock()
            for body in ({}, {'entry': 'x'}, {'entry': True}, [], {'entry': 7, 'recorded_at': 'x'}):
                self.assertEqual(self.client.post(url, json=body).status_code, 400)
            self.service.save_book(Book(abs_id='private', abs_title='Private'))
            self.assertEqual(self.client.post('/api/book/private/restore-position', json={'entry': 7}).status_code, 404)
            self.client.get('/logout')
            self.assertIn(self.client.post(url, json={'entry': 7}).status_code, (302, 401))
            manager.restore_position.assert_not_called()

    def test_mark_complete_is_kept_in_the_history(self):
        from types import SimpleNamespace
        from src import web_server
        self.record(.62, 2000)
        with patch.object(web_server, 'uc', return_value=SimpleNamespace(sync_clients={})):
            self.assertEqual(self.client.post('/api/mark-complete/book-1', json={}).status_code, 200)
        self.assertEqual([e.kind for e in self.service.get_position_history('book-1', self.reader.id)], ['complete', 'sync'])

    def test_removing_the_book_from_one_library_removes_that_readers_history(self):
        self.service.link_user_book(self.admin.id, 'book-1')
        self.record(.41, 1000)
        self.service.record_position('book-1', kind='sync', leader_client='abs', percentage=.77, user_id=self.admin.id)
        self.client.post('/delete/book-1')
        self.assertEqual(self.service.get_position_history('book-1', self.reader.id), [])
        self.assertEqual(len(self.service.get_position_history('book-1', self.admin.id)), 1)


if __name__ == '__main__':
    unittest.main()
