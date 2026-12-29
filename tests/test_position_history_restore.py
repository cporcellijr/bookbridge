"""Going back to an earlier position, end to end.

The real sync cycle, database and KoSync server run against a generated EPUB with an audio
alignment. Audiobookshelf is a small HTTP server that follows the rules of its own
(`PlaybackSessionManager.syncSession` and `MediaProgress.applyProgressUpdate`), and the
KOReader device sends what KOReader sends.
"""
import hashlib
import os
import threading
import time
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import requests
from flask import Flask, jsonify, request
from werkzeug.serving import make_server

from tests._tmpdirs import process_test_dir

TEST_DIR = process_test_dir('test_position_history')
os.environ['DATA_DIR'] = TEST_DIR
os.environ['BOOKS_DIR'] = TEST_DIR
os.environ['KOSYNC_USER'] = 'testuser'
os.environ['KOSYNC_KEY'] = 'testpass'

from src.api import kosync_server
from src.api.api_clients import ABSClient, KoSyncClient
from src.db.models import (
    Book, KosyncDeviceReport, KosyncDocument, KosyncUserProgress, PositionHistory, ReadingSession,
    ReadingSessionBuffer, State,
)
from src.services import observation_trail, write_tracker
from src.services.position_history import RestoreError
from src.sync_clients.abs_sync_client import ABSSyncClient
from src.sync_clients.kosync_sync_client import KoSyncSyncClient
from src.sync_clients.sync_client_interface import ServiceState, SyncClient, SyncResult

BOOK = 'abs-item-1'
DOC = 'a' * 32
DURATION = 36000.0


def _write_epub(path: Path) -> None:
    """Twenty chapters of twenty paragraphs, each with its own words."""
    with zipfile.ZipFile(path, 'w') as epub:
        epub.writestr('mimetype', 'application/epub+zip')
        epub.writestr('META-INF/container.xml', '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles><rootfile full-path="c.opf" media-type="application/oebps-package+xml"/></rootfiles></container>')
        items = ''.join(f'<item id="c{c}" href="c{c}.xhtml" media-type="application/xhtml+xml"/>' for c in range(20))
        spine = ''.join(f'<itemref idref="c{c}"/>' for c in range(20))
        epub.writestr('c.opf', f'<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="i"><metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:identifier id="i">x</dc:identifier><dc:title>T</dc:title><dc:language>en</dc:language></metadata><manifest>{items}</manifest><spine>{spine}</spine></package>')
        for c in range(20):
            body = ''.join(f'<p>Chapter {c} paragraph {p} tells of ' + ' '.join(f'word{c}x{p}x{w}' for w in range(40)) + '.</p>' for p in range(20))
            epub.writestr(f'c{c}.xhtml', f'<html xmlns="http://www.w3.org/1999/xhtml"><head><title>{c}</title></head><body>{body}</body></html>')


class _Server:
    def __init__(self, app):
        self._server = make_server('127.0.0.1', 0, app, threaded=True)
        self.url = f'http://127.0.0.1:{self._server.server_port}'
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def close(self):
        self._server.shutdown()
        self._server.server_close()


class _Audiobookshelf:
    """One item's progress, and what a player that is still running does to it."""

    def __init__(self):
        self.up, self.playing_at = True, None
        self.seek(0.0)
        app = Flask('abs')

        @app.before_request
        def available():
            return None if self.up else ('', 503)

        @app.get('/api/me/progress/<item>')
        def progress(item):
            if self.playing_at is not None:
                self.seek(self.playing_at)
            return jsonify(currentTime=self.time, duration=DURATION, isFinished=self.finished, lastUpdate=self.updated)

        @app.patch('/api/me/progress/<item>')
        def patch_progress(item):
            data = request.get_json()
            if data.get('isFinished') is False and self.finished:
                self.finished, self.time = False, 0.0  # the server ignores currentTime here
            elif data.get('isFinished'):
                self.finished = True
            return ''

        app.add_url_rule('/api/me', 'me', lambda: jsonify(mediaProgress=[dict(
            libraryItemId=BOOK, currentTime=self.time, duration=DURATION, isFinished=self.finished, lastUpdate=self.updated)]))
        app.add_url_rule('/api/items/<item>', 'item', lambda item: jsonify(id=item, media={'duration': DURATION}))
        app.add_url_rule('/api/items/<item>/play', 'play', lambda item: jsonify(id='session-1'), methods=['POST'])
        app.add_url_rule('/api/session/<sid>/close', 'close', lambda sid: '', methods=['POST'])

        @app.post('/api/session/<sid>/sync')
        def sync(sid):
            self.seek(request.get_json()['currentTime'])
            return ''
        self.app = app

    def seek(self, seconds):
        self.time, self.updated = float(seconds), int(time.time() * 1000)
        self.finished = DURATION - self.time < 10


class _Reader(SyncClient):
    """A reading app that can say yes without moving, or fail to answer."""

    def __init__(self, parser, pct):
        super().__init__(parser)
        self.pct, self.up, self.ignores_writes, self.leads = pct, True, False, True
        self.offline_answer = ConnectionError('unreachable')

    def is_configured(self):
        return True

    def check_connection(self):
        return True

    def can_be_leader(self):
        return self.leads

    def get_supported_sync_types(self):
        return {'audiobook', 'ebook'}

    def get_service_state(self, book, prev_state, title_snip='', bulk_context=None):
        if not self.up and isinstance(self.offline_answer, Exception):
            raise self.offline_answer
        previous = prev_state.percentage if prev_state else 0
        pct = self.pct if self.up else self.offline_answer
        if pct is None:
            return None
        return ServiceState({'pct': pct}, previous, abs(pct - previous), 0.005, True,
                            ('Storyteller', '{prev:.4%} -> {curr:.4%}'), '{:.4%}'.format)

    def get_text_from_current_state(self, book, state):
        return self.ebook_parser.get_text_at_percentage(book.ebook_filename, state.current['pct'])

    def update_progress(self, book, request):
        if not self.up:
            return SyncResult(None, False)
        pct = request.locator_result.percentage
        if not self.ignores_writes:
            self.pct = pct
        return SyncResult(pct, True, {'pct': pct})


class RestorePositionTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from src import web_server
        from src.db.database_service import DatabaseService
        from src.utils.di_container import create_container
        # The container is shared by the whole process: drop the parser, database and sync
        # manager another module left in it, along with its DATA_DIR and database loader.
        create_container().reset_singletons()
        cls.addClassCleanup(create_container().reset_singletons)
        # TEST_DIR is DATA_DIR from import on, so an earlier module may have left a database there
        # whose credentials were encrypted with a key this process no longer holds.
        data_dir = process_test_dir('test_position_history_db')
        os.environ.update(DATA_DIR=data_dir, BOOKS_DIR=TEST_DIR, KOSYNC_USER='testuser', KOSYNC_KEY='testpass')
        with patch('src.db.migration_utils.initialize_database',
                   lambda data_dir: DatabaseService(str(Path(data_dir) / 'database.db'))):
            web_server.app, _ = web_server.create_app()
        cls.web, cls.db, cls.manager = web_server, web_server.database_service, web_server.manager
        _write_epub(Path(TEST_DIR) / 'book.epub')
        # Later modules in this process may still search this folder as BOOKS_DIR.
        cls.addClassCleanup((Path(TEST_DIR) / 'book.epub').unlink)
        cls.parser = web_server.container.ebook_parser()
        cls.kosync = _Server(web_server.app)
        if cls.db.count_users() == 0:
            cls.db.create_user('admin', 'secret', role='admin')
        cls.user = cls.db.list_users()[0]

    @classmethod
    def tearDownClass(cls):
        cls.kosync.close()
        del cls.web.app

    def setUp(self):
        with self.db.get_session() as session:
            for model in (PositionHistory, KosyncUserProgress, KosyncDeviceReport, KosyncDocument, State,
                          ReadingSession, ReadingSessionBuffer, Book):
                session.query(model).delete()
        kosync_server._book_positions_sent.clear()
        observation_trail.clear()
        writes = patch.dict('src.services.write_tracker._recent_writes', clear=True)
        writes.start()
        self.addCleanup(writes.stop)
        self.db.save_book(Book(abs_id=BOOK, abs_title='Test Book', ebook_filename='book.epub', kosync_doc_id=DOC,
                               status='active', duration=DURATION, transcript_file='DB_MANAGED'))
        self.db.link_user_book(self.user.id, BOOK)
        self.db.save_kosync_document(KosyncDocument(document_hash=DOC, linked_abs_id=BOOK))
        self.text, _ = self.parser.extract_text_and_map('book.epub')
        align = self.manager.alignment_service
        points = range(0, len(self.text), 200)
        align._save_alignment(BOOK, [{'char': c, 'ts': c / len(self.text) * DURATION} for c in points]
                              + [{'char': len(self.text), 'ts': DURATION}], 'ctc', total_chars=len(self.text))

        self.abs = _Audiobookshelf()
        self.abs_server = _Server(self.abs.app)
        self.addCleanup(self.abs_server.close)
        credentials = {'ABS_SERVER': self.abs_server.url, 'ABS_KEY': 'k', 'KOSYNC_SERVER': self.kosync.url,
                       'KOSYNC_USER': 'testuser', 'KOSYNC_KEY': 'testpass', 'KOSYNC_ENABLED': 'true'}
        self.bundle = SimpleNamespace(credentials=credentials, library_service=None, sync_clients={
            'ABS': ABSSyncClient(ABSClient(credentials), self.manager.transcriber, self.parser, align, self.db, self.user.id),
            'KoSync': KoSyncSyncClient(KoSyncClient(credentials), self.parser),
        })
        registry = patch.object(self.manager.user_client_registry, 'get_clients', return_value=self.bundle)
        registry.start()
        self.addCleanup(registry.stop)
        environment = patch.dict(os.environ, {
            'KOSYNC_FURTHEST_WINS': 'true', 'KOSYNC_ENABLED': 'true', 'INSTANT_SYNC_ENABLED': 'false',
            'KOSYNC_PORT': self.kosync.url.rsplit(':', 1)[1]})
        environment.start()
        self.addCleanup(environment.stop)

    # --- the two apps ---

    def xpath(self, pct):
        return self.parser.get_sentence_level_ko_xpath('book.epub', pct)

    def koreader(self, pct, device='kobo', document=DOC, **extra):
        """KOReader pushes its place: on a page turn, a close or a suspend."""
        response = requests.put(f'{self.kosync.url}/syncs/progress', headers=self._auth(), json={
            'document': document, 'progress': self.xpath(pct), 'percentage': pct, 'device': 'Kobo', 'device_id': device,
            **extra})
        self.assertEqual(response.status_code, 200)

    def koreader_opens(self):
        """What a KOReader that opens the book is told."""
        return requests.get(f'{self.kosync.url}/syncs/progress/{DOC}', headers=self._auth()).json()

    @staticmethod
    def _auth():
        return {'x-auth-user': 'testuser', 'x-auth-key': hashlib.md5(b'testpass').hexdigest()}

    def sync(self, instant=True):
        self.manager.sync_cycle(target_abs_id=BOOK if instant else None, user_id=self.user.id)

    def history(self):
        return self.db.get_position_history(BOOK, self.user.id)

    def restore(self, entry, **kwargs):
        return self.manager.restore_position(BOOK, entry.id, user_id=self.user.id, bundle=self.bundle, **kwargs)

    def link_reader(self, pct):
        """An app like Storyteller, at ``pct`` in every way the sync cycle looks at it."""
        reader = _Reader(self.parser, pct)
        self.bundle.sync_clients['Storyteller'] = reader
        self.db.save_state(State(abs_id=BOOK, client_name='storyteller', percentage=pct, last_updated=time.time(),
                                 user_id=self.user.id))
        return reader

    def koreader_status(self):
        return {row['md5']: row['status'] for row in self.db.resolve_koreader_book_status(self.user.id)}.get(DOC)

    def read_to_41_then_jump_to_62(self):
        self.abs.seek(.40 * DURATION)
        self.sync()
        self.koreader(.41)
        self.sync()
        self.koreader(.62)
        self.sync()
        self.assertAlmostEqual(self.abs.time / DURATION, .62, delta=.01)
        return next(e for e in self.history() if abs(e.percentage - .41) < .01)

    def assert_everywhere(self, pct):
        self.assertAlmostEqual(self.abs.time / DURATION, pct, delta=.01)
        self.assertAlmostEqual(self.koreader_opens()['percentage'], pct, delta=.01)

    # --- history ---

    def test_a_jump_keeps_the_place_before_it(self):
        self.read_to_41_then_jump_to_62()
        latest, before = self.history()[:2]
        self.assertAlmostEqual(latest.percentage, .62, delta=.01)
        self.assertEqual(latest.leader_client, 'kosync')
        self.assertAlmostEqual(before.percentage, .41, delta=.01)
        self.assertAlmostEqual(before.audio_ts, .41 * DURATION, delta=.01 * DURATION)

    def test_the_first_bad_sync_after_updating_can_be_undone(self):
        self.abs.seek(.40 * DURATION)
        self.sync()
        with self.db.get_session() as session:  # as if this version had just been installed
            session.query(PositionHistory).delete()
        self.koreader(.90)
        self.sync()
        latest, before = self.history()
        self.assertAlmostEqual(latest.percentage, .90, delta=.01)
        self.assertAlmostEqual(before.percentage, .40, delta=.01)
        self.restore(before)
        self.assert_everywhere(.40)

    def test_the_first_report_of_a_book_is_recorded_in_full(self):
        # KoSync's State already holds the report, so it is no earlier place.
        self.koreader(.41)
        self.sync()
        (entry,) = self.history()
        self.assertAlmostEqual(entry.audio_ts / DURATION, .41, delta=.01)
        self.koreader(.62)
        self.sync()
        del self.bundle.sync_clients['KoSync']
        self.assertEqual(self.restore(entry)['moved'], ['ABS'])
        self.assertAlmostEqual(self.abs.time / DURATION, .41, delta=.01)

    def test_a_sync_without_movement_adds_nothing(self):
        self.read_to_41_then_jump_to_62()
        count = len(self.history())
        self.sync()
        self.sync(instant=False)
        self.assertEqual(len(self.history()), count)

    def test_failing_to_record_history_does_not_fail_the_sync(self):
        self.abs.seek(.40 * DURATION)
        with patch.object(self.db, 'record_position', side_effect=RuntimeError('disk full')):
            self.sync()
        self.assert_everywhere(.40)

    # --- restore ---

    def test_restore_moves_every_app_and_stays(self):
        entry = self.read_to_41_then_jump_to_62()
        result = self.restore(entry)
        self.assertEqual((sorted(result['moved']), result['failed']), (['ABS', 'KoSync'], []))
        self.assertAlmostEqual(self.abs.time, entry.audio_ts, delta=1)
        self.assert_everywhere(.41)
        self.sync()
        self.sync(instant=False)
        self.assert_everywhere(.41)
        self.assertEqual(self.history()[0].kind, 'restore')

    def test_restored_page_is_the_same_paragraph(self):
        entry = self.read_to_41_then_jump_to_62()
        self.restore(entry)
        place = self.parser.resolve_xpath_to_index('book.epub', self.koreader_opens()['progress'])
        self.assertAlmostEqual(place, self.parser.resolve_xpath_to_index('book.epub', self.xpath(.41)), delta=450)

    def test_koreader_is_told_the_restored_place_is_newer_than_a_book_it_has_open(self):
        entry = self.read_to_41_then_jump_to_62()
        last_page_turn = int(time.time())
        time.sleep(1.1)
        self.restore(entry)
        self.assertGreater(self.koreader_opens()['timestamp'], last_page_turn)

    def test_reading_on_after_a_restore_leads_as_usual(self):
        self.restore(self.read_to_41_then_jump_to_62())
        self.koreader(.45)
        self.sync()
        self.assert_everywhere(.45)

    def test_koreader_repeating_its_old_place_does_not_undo_the_restore(self):
        for furthest_wins in ('true', 'false'):
            with self.subTest(furthest_wins=furthest_wins), patch.dict(os.environ, {'KOSYNC_FURTHEST_WINS': furthest_wins}):
                self.setUp()
                self.restore(self.read_to_41_then_jump_to_62())
                self.koreader(.62)
                self.sync()
                self.assert_everywhere(.41)

    def test_koreader_reading_on_from_its_old_place_still_counts(self):
        self.restore(self.read_to_41_then_jump_to_62())
        self.koreader(.63)
        self.sync()
        self.assert_everywhere(.63)
        self.assertAlmostEqual(self.history()[0].percentage, .63, delta=.01)

    def test_a_deliberate_push_of_the_old_place_counts(self):
        self.restore(self.read_to_41_then_jump_to_62())
        self.koreader(.62, metadata={'deliberate': True})
        self.sync()
        self.assert_everywhere(.62)

    def test_a_restore_can_be_undone(self):
        entry = self.read_to_41_then_jump_to_62()
        jumped = self.history()[0]
        self.restore(entry)
        self.restore(jumped)
        self.assert_everywhere(.62)

    def test_restoring_from_a_finished_book_unfinishes_it(self):
        entry = self.read_to_41_then_jump_to_62()
        self.abs.seek(DURATION)
        self.sync()
        self.restore(entry)
        self.assertFalse(self.abs.finished)
        self.assert_everywhere(.41)

    def test_restores_an_entry_whose_leading_app_is_gone(self):
        entry = self.read_to_41_then_jump_to_62()
        self.assertEqual(entry.leader_client, 'kosync')
        del self.bundle.sync_clients['KoSync']
        self.assertEqual(self.restore(entry)['moved'], ['ABS'])
        self.assertAlmostEqual(self.abs.time / DURATION, .41, delta=.01)

    def test_an_unstarted_book_can_be_restored_after_a_bad_jump(self):
        self.db.save_state(State(abs_id=BOOK, client_name='abs', percentage=0, timestamp=0, last_updated=time.time(),
                                 user_id=self.user.id))
        self.koreader(.90)
        self.sync()
        latest, before = self.history()
        self.assertEqual((round(latest.percentage, 2), before.percentage), (.90, 0))
        self.bundle.sync_clients['ABS'].abs_progress_offset = 30.0
        self.restore(before)
        self.assertEqual(self.abs.time, 0)
        self.assertEqual(self.koreader_opens()['percentage'], 0)

    # --- when an app does not take it ---

    def test_an_app_that_was_offline_is_reported_and_does_not_pull_the_others_forward(self):
        entry = self.read_to_41_then_jump_to_62()
        self.abs.up = False
        result = self.restore(entry)
        self.assertEqual((result['moved'], result['failed']), (['KoSync'], ['ABS']))
        self.abs.up = True
        self.sync()  # Sync Now compares positions, and the furthest would win
        self.sync(instant=False)
        self.assertAlmostEqual(self.koreader_opens()['percentage'], .41, delta=.01)
        self.koreader(.45)
        self.sync()
        self.assert_everywhere(.45)  # and it has caught up with the restore
        self.sync()
        self.assertEqual(self.db.get_restore_holds(self.user.id), {})

    def test_an_offline_app_leads_again_once_it_moves_from_where_it_is_first_seen(self):
        """It had read on to 64% before the restore, and nobody could know that then."""
        entry = self.read_to_41_then_jump_to_62()
        self.abs.up = False
        self.abs.seek(.64 * DURATION)
        self.restore(entry)
        self.abs.up = True
        self.sync()
        self.sync(instant=False)
        self.assertAlmostEqual(self.koreader_opens()['percentage'], .41, delta=.01)
        self.abs.seek(.65 * DURATION)
        self.sync()
        self.assert_everywhere(.65)

    def test_the_audiobook_that_could_not_be_read_and_never_synced_is_reported(self):
        entry = self.read_to_41_then_jump_to_62()
        with self.db.get_session() as session:
            session.query(State).filter(State.client_name == 'abs').delete()
        self.abs.up = False
        self.assertEqual(self.restore(entry)['failed'], ['ABS'])
        self.abs.up = True
        self.sync()
        self.assertAlmostEqual(self.koreader_opens()['percentage'], .41, delta=.01)

    def test_an_app_that_never_synced_and_cannot_be_read_does_not_stop_the_restore(self):
        entry = self.read_to_41_then_jump_to_62()
        reader = self.link_reader(.62)
        with self.db.get_session() as session:
            session.query(State).filter(State.client_name == 'storyteller').delete()
        reader.up = False
        result = self.restore(entry)
        self.assertEqual((sorted(result['moved']), result['failed']), (['ABS', 'KoSync'], ['Storyteller']))
        self.assertEqual(self.history()[0].kind, 'restore')
        self.koreader(.62)  # closing the book there is no reading
        self.sync()
        self.assert_everywhere(.41)

    def test_an_app_that_never_synced_and_gives_no_answer_is_not_followed_later(self):
        """Several apps answer nothing, or 0%, when the server cannot be reached."""
        for answer in (None, 0.0):
            with self.subTest(answer=answer):
                self.setUp()
                entry = self.read_to_41_then_jump_to_62()
                reader = self.link_reader(.67)
                with self.db.get_session() as session:
                    session.query(State).filter(State.client_name == 'storyteller').delete()
                reader.up, reader.offline_answer = False, answer
                self.assertEqual(sorted(self.restore(entry)['moved']), ['ABS', 'KoSync'])
                self.sync()  # still offline
                reader.up = True
                self.sync()
                self.sync(instant=False)
                self.assert_everywhere(.41)
                reader.pct = .68
                self.sync()
                self.assert_everywhere(.68)

    def test_an_older_report_on_another_copy_of_the_book_does_not_outlast_the_restore(self):
        for furthest_wins in ('true', 'false'):
            with self.subTest(furthest_wins=furthest_wins), patch.dict(os.environ, {'KOSYNC_FURTHEST_WINS': furthest_wins}):
                self.setUp()
                entry = self.read_to_41_then_jump_to_62()
                self.db.save_kosync_document(KosyncDocument(document_hash='b' * 32, linked_abs_id=BOOK))
                self.koreader(.62, device='kindle', document='b' * 32)
                self.assertEqual(self.restore(entry)['failed'], [])
                self.assert_everywhere(.41)
                self.sync()
                self.sync(instant=False)
                self.assert_everywhere(.41)

    def test_a_page_turned_right_after_the_restore_counts(self):
        entry = self.read_to_41_then_jump_to_62()
        self.restore(entry)
        self.koreader(.63)
        self.assertAlmostEqual(self.koreader_opens()['percentage'], .63, delta=.001)

    def test_a_page_turned_during_the_restore_wins(self):
        for furthest_wins in ('true', 'false'):
            with self.subTest(furthest_wins=furthest_wins), patch.dict(os.environ, {'KOSYNC_FURTHEST_WINS': furthest_wins}):
                self.setUp()
                entry = self.read_to_41_then_jump_to_62()
                client = self.bundle.sync_clients['KoSync']
                write = client.update_progress

                def page_turned_meanwhile(*args):
                    self.koreader(.63)
                    return write(*args)
                with patch.object(client, 'update_progress', page_turned_meanwhile):
                    result = self.restore(entry)
                self.assertEqual((result['moved'], result['failed']), (['ABS'], ['KoSync']))
                self.assertAlmostEqual(self.koreader_opens()['percentage'], .63, delta=.001)
                self.sync()
                self.assert_everywhere(.63)

    def test_closing_the_book_during_the_restore_does_not_stop_it(self):
        entry = self.read_to_41_then_jump_to_62()
        client = self.bundle.sync_clients['KoSync']
        write = client.update_progress

        def closed_meanwhile(*args):
            self.koreader(.62)
            return write(*args)
        with patch.object(client, 'update_progress', closed_meanwhile):
            self.assertEqual(self.restore(entry)['failed'], [])
        self.sync()
        self.assert_everywhere(.41)

    def test_a_failure_after_the_apps_moved_keeps_them_there(self):
        for broken in ('save_state', 'finish_restore'):
            with self.subTest(broken=broken):
                self.setUp()
                entry = self.read_to_41_then_jump_to_62()
                with patch.object(self.db, broken, side_effect=RuntimeError('disk full')):
                    self.assertEqual(sorted(self.restore(entry)['moved']), ['ABS', 'KoSync'])
                write_tracker._recent_writes.clear()  # the bridge no longer takes what it reads for its own write
                self.koreader(.62)
                self.sync()
                self.sync(instant=False)
                self.assert_everywhere(.41)

    def test_a_restore_that_is_only_partly_saved_still_reaches_koreader(self):
        """Its saved position is what a KOReader is told, and no app moves again to correct it."""
        entry = self.read_to_41_then_jump_to_62()
        save, saved = self.db.save_state, []

        def only_the_first(state):
            if saved:
                raise RuntimeError('database is locked')
            saved.append(save(state))
        with patch.object(self.db, 'save_state', only_the_first):
            self.restore(entry)
        self.sync()
        self.assert_everywhere(.41)

    def test_an_app_that_said_yes_without_moving_does_not_pull_the_others_forward(self):
        entry = self.read_to_41_then_jump_to_62()
        reader = self.link_reader(.62)
        reader.ignores_writes = True
        self.restore(entry)
        self.sync()
        self.sync(instant=False)
        self.assert_everywhere(.41)
        reader.pct = .64
        self.sync()
        self.assert_everywhere(.64)

    def test_an_app_that_said_yes_to_a_later_sync_without_moving_is_still_not_followed(self):
        entry = self.read_to_41_then_jump_to_62()
        reader = self.link_reader(.62)
        reader.ignores_writes = True
        self.restore(entry)
        self.koreader(.45)
        self.sync()
        self.assert_everywhere(.45)
        write_tracker._recent_writes.clear()
        self.sync()
        self.sync(instant=False)
        self.assert_everywhere(.45)
        reader.ignores_writes = False
        self.koreader(.47)
        self.sync()
        self.sync()
        self.assertEqual(self.db.get_restore_holds(self.user.id), {})
        self.assertAlmostEqual(reader.pct, .47, delta=.01)

    def test_an_app_that_goes_offline_after_the_restore_is_still_not_followed(self):
        """Storyteller reads as 0% while its server does not answer."""
        entry = self.read_to_41_then_jump_to_62()
        reader = self.link_reader(.62)
        reader.ignores_writes = True
        self.restore(entry)
        write_tracker._recent_writes.clear()
        reader.up, reader.offline_answer = False, 0.0
        self.sync()
        reader.up = True
        self.sync()
        self.sync(instant=False)
        self.assert_everywhere(.41)

    def test_a_page_turned_while_koreader_is_still_catching_up_wins(self):
        """The restore could not move KOReader, and a later sync writes to it."""
        for furthest_wins in ('true', 'false'):
            with self.subTest(furthest_wins=furthest_wins), patch.dict(os.environ, {'KOSYNC_FURTHEST_WINS': furthest_wins}):
                self.setUp()
                entry = self.read_to_41_then_jump_to_62()
                client = self.bundle.sync_clients['KoSync']
                with patch.object(client, 'update_progress', return_value=SyncResult(None, False)):
                    self.assertEqual(self.restore(entry)['failed'], ['KoSync'])
                self.abs.seek(.45 * DURATION)
                write = client.update_progress

                def page_turned_meanwhile(*args):
                    self.koreader(.65)
                    return write(*args)
                with patch.object(client, 'update_progress', page_turned_meanwhile):
                    self.sync()
                self.assertAlmostEqual(self.koreader_opens()['percentage'], .65, delta=.001)
                self.sync()
                self.assert_everywhere(.65)

    def test_a_sync_that_cannot_read_the_holds_moves_nothing(self):
        entry = self.read_to_41_then_jump_to_62()
        self.link_reader(.62).ignores_writes = True
        self.restore(entry)
        write_tracker._recent_writes.clear()
        with patch.object(self.db, 'get_restore_holds', side_effect=RuntimeError('database is locked')):
            self.sync()
            self.sync(instant=False)
        self.assert_everywhere(.41)
        self.koreader(.45)
        self.sync()
        self.assert_everywhere(.45)

    def test_a_restore_that_was_cut_off_is_not_shown_as_done(self):
        entry = self.read_to_41_then_jump_to_62()
        shown = [(e.id, e.kind) for e in self.history()]
        with patch.object(self.manager, '_iter_update_targets', side_effect=SystemExit):
            with self.assertRaises(SystemExit):
                self.restore(entry)
        self.sync()
        self.assertEqual([(e.id, e.kind) for e in self.history()], shown)
        self.assert_everywhere(.62)
        self.koreader(.64)
        self.sync()
        self.assert_everywhere(.64)
        self.restore(entry)
        self.assertEqual(self.history()[0].kind, 'restore')
        self.assert_everywhere(.41)

    def test_an_app_that_moved_but_could_not_be_read_back_keeps_the_restore(self):
        entry = self.read_to_41_then_jump_to_62()
        del self.bundle.sync_clients['KoSync']
        with patch('src.services.position_history._abs_took_it', side_effect=ConnectionError('gone')):
            result = self.restore(entry)
        self.assertEqual((result['moved'], result['failed']), ([], ['ABS']))
        self.assertAlmostEqual(self.abs.time / DURATION, .41, delta=.01)
        self.assertEqual((self.history()[0].kind, round(self.history()[0].percentage, 2)), ('restore', .41))

    def test_an_app_that_only_follows_goes_back_too(self):
        entry = self.read_to_41_then_jump_to_62()
        reader = self.link_reader(.62)
        reader.leads = False
        self.assertIn('Storyteller', self.restore(entry)['moved'])
        self.assertAlmostEqual(reader.pct, .41, delta=.01)

    def test_a_failed_restore_keeps_what_the_one_before_was_waiting_for(self):
        entry = self.read_to_41_then_jump_to_62()
        self.abs.up = False
        self.restore(entry)
        holds = self.db.get_restore_holds(self.user.id)
        kosync = self.bundle.sync_clients.pop('KoSync')
        with self.assertRaises(RestoreError):
            self.restore(entry)
        self.bundle.sync_clients['KoSync'] = kosync
        self.assertEqual(self.db.get_restore_holds(self.user.id), holds)
        self.assertEqual([e.kind for e in self.history()].count('restore'), 1)

    def test_a_held_app_is_written_with_its_own_reading(self):
        """The KoSync write must be refused when a device reported after this cycle's read."""
        entry = self.read_to_41_then_jump_to_62()
        reader = self.link_reader(.62)
        reader.ignores_writes = True
        self.restore(entry)
        requests_seen = []
        write = reader.update_progress
        with patch.object(reader, 'update_progress', lambda book, request: requests_seen.append(request) or write(book, request)):
            self.koreader(.45)
            self.sync()
        self.assertEqual(requests_seen[0].current_state.current, {**requests_seen[0].current_state.current, 'pct': .62})
        self.assertTrue(requests_seen[0].allow_rewind)

    def test_an_entry_that_moved_on_since_the_page_was_loaded_is_refused(self):
        entry = self.read_to_41_then_jump_to_62()
        with self.assertRaises(RestoreError) as raised:
            self.restore(entry, shown_at=entry.recorded_at - 60)
        self.assertEqual(raised.exception.code, 'not_found')
        self.assertAlmostEqual(self.abs.time / DURATION, .62, delta=.01)
        self.restore(entry, shown_at=entry.recorded_at)
        self.assert_everywhere(.41)

    def test_a_restore_ends_the_proof_of_an_earlier_rewind(self):
        entry = self.read_to_41_then_jump_to_62()
        for pct in (.30, .31):
            observation_trail.record_observation('ABS', BOOK, pct, source='socket', user_id=self.user.id)
        self.restore(entry)
        self.assertEqual(observation_trail.get_trail('ABS', BOOK, user_id=self.user.id), [])

    def test_a_player_still_running_is_reported(self):
        entry = self.read_to_41_then_jump_to_62()
        self.abs.playing_at = self.abs.time + 30
        self.assertEqual(self.restore(entry)['failed'], ['ABS'])

    def test_nothing_is_recorded_when_no_app_could_be_moved(self):
        entry = self.read_to_41_then_jump_to_62()
        self.abs.up = False
        del self.bundle.sync_clients['KoSync']
        with self.assertRaises(RestoreError) as raised:
            self.restore(entry)
        self.assertEqual(raised.exception.code, 'nothing_moved')
        self.assertEqual(self.history()[0].kind, 'sync')

    def test_a_running_sync_is_reported_instead_of_waiting_forever(self):
        entry = self.read_to_41_then_jump_to_62()
        with patch('src.sync_manager._RESTORE_LOCK_SECONDS', 0.05), self.manager._sync_lock:
            with self.assertRaises(RestoreError) as raised:
                self.restore(entry)
        self.assertEqual(raised.exception.code, 'busy')
        self.assertAlmostEqual(self.abs.time / DURATION, .62, delta=.01)

    def test_another_books_entry_is_refused(self):
        entry = self.read_to_41_then_jump_to_62()
        self.db.save_book(Book(abs_id='other', abs_title='Other', status='active'))
        with self.assertRaises(RestoreError) as raised:
            self.manager.restore_position('other', entry.id, user_id=self.user.id, bundle=self.bundle)
        self.assertEqual(raised.exception.code, 'not_found')

    # --- the other buttons ---

    def test_clear_position_can_be_undone(self):
        self.read_to_41_then_jump_to_62()
        self.manager.clear_progress(BOOK, user_id=self.user.id, sync_clients=self.bundle.sync_clients)
        self.assertEqual(self.koreader_opens()['percentage'], 0)
        cleared, before = self.history()[:2]
        self.assertEqual(cleared.kind, 'clear')
        self.assertEqual(self.koreader_status(), 'unread')
        self.restore(before)
        self.assert_everywhere(.62)
        self.assertEqual(self.koreader_status(), 'reading')

    def test_clearing_a_finished_book_can_be_undone(self):
        self.read_to_41_then_jump_to_62()
        self.abs.seek(DURATION)
        self.sync()
        self.manager.clear_progress(BOOK, user_id=self.user.id, sync_clients=self.bundle.sync_clients)
        self.restore(self.history()[1])
        self.assertTrue(self.abs.finished)
        self.assertEqual(self.koreader_status(), 'complete')

    def test_trackers_wait_until_the_reader_reads_on(self):
        from unittest.mock import Mock
        from src.sync_clients.sync_client_interface import SyncResult
        entry = self.read_to_41_then_jump_to_62()
        tracker = Mock()
        tracker.is_configured.return_value = True
        tracker.can_be_leader.return_value = False
        tracker.get_supported_sync_types.return_value = {'audiobook', 'ebook'}
        tracker.get_service_state.return_value = None
        tracker.update_progress.return_value = SyncResult(.5, True, {'pct': .5})
        self.bundle.sync_clients['Hardcover'] = tracker
        self.db.save_state(State(abs_id=BOOK, client_name='hardcover', percentage=.62, last_updated=time.time(), user_id=self.user.id))
        with patch.dict(os.environ, {'HARDCOVER_UPDATE_COOLDOWN_MINS': '0'}):
            self.assertNotIn('Hardcover', self.restore(entry)['moved'])
            self.sync()
            tracker.update_progress.assert_not_called()
            self.koreader(.45)
            self.sync()
            self.sync()
        self.assertAlmostEqual(tracker.update_progress.call_args.args[1].locator_result.percentage, .45, delta=.01)


if __name__ == '__main__':
    unittest.main()
