"""KoSync GET syncs the reader's book first, within a one-second budget.

A position saved in another app (BookOrbit's reader or player) must reach the
device when it opens the book, not after the next poll; a slow sync must not make
the device wait, and BookBridge's own reads must never start one.
"""

import hashlib
import os
import threading
import time
import unittest
from unittest.mock import patch

from tests._tmpdirs import process_test_dir
TEST_DIR = process_test_dir('test_kosync_get_open_refresh')
os.environ['DATA_DIR'] = TEST_DIR
os.environ['KOSYNC_USER'] = 'testuser'
os.environ['KOSYNC_KEY'] = 'testpass'

from src.db.models import Book, KosyncDocument, KosyncUserProgress, State
from src.api import kosync_server
from src.utils.kosync_headers import BRIDGE_INTERNAL_HEADER

DOC = "c" * 32
ABS_ID = "open-refresh-book"


class _FakeManager:
    """Stands in for SyncManager: the sync moves the book's KoSync state to ``new_pct``."""

    def __init__(self, db, new_pct, delay=0.0):
        self.db, self.new_pct, self.delay = db, new_pct, delay
        self.calls = []
        self.done = threading.Event()

    def sync_cycle(self, target_abs_id=None, user_id=None):
        self.calls.append((target_abs_id, user_id))
        time.sleep(self.delay)
        self.db.save_state(State(
            abs_id=target_abs_id, client_name="kosync", percentage=self.new_pct,
            timestamp=int(time.time()), last_updated=int(time.time()),
            xpath="/body/DocFragment[9]/body/p[1]/text().0", user_id=user_id,
        ))
        self.done.set()


class TestKosyncGetOpenRefresh(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        from src import web_server
        web_server.app, _ = web_server.create_app()
        cls.app = web_server.app
        cls.client = cls.app.test_client()

    @classmethod
    def tearDownClass(cls):
        from src import web_server
        if hasattr(web_server, 'app'):
            del web_server.app

    def setUp(self):
        from src import web_server
        self.db = web_server.database_service
        with self.db.get_session() as session:
            session.query(KosyncDocument).delete()
            session.query(KosyncUserProgress).delete()
            session.query(State).delete()
            session.query(Book).delete()
        if self.db.count_users() == 0:
            self.db.create_user("admin", "secret", role="admin")
        self.user_id = self.db._default_user_id()
        with kosync_server._kosync_debounce_lock:
            kosync_server._kosync_debounce.clear()
        with kosync_server._XPATH_INDEX_CACHE_LOCK:
            kosync_server._XPATH_INDEX_CACHE.clear()
        with kosync_server._device_sync_now_lock:
            kosync_server._device_sync_now_inflight.clear()
        self._saved_manager = kosync_server._manager
        self._saved_instant = os.environ.get('INSTANT_SYNC_ENABLED')
        os.environ['INSTANT_SYNC_ENABLED'] = 'true'

        self.db.save_book(Book(abs_id=ABS_ID, abs_title="Open Refresh Book", kosync_doc_id=DOC,
                               status="active", ebook_filename="open.epub"))
        self.db.save_state(State(
            abs_id=ABS_ID, client_name="kosync", percentage=0.20,
            timestamp=int(time.time()) - 600, last_updated=int(time.time()) - 600,
            xpath="/body/DocFragment[2]/body/p[1]/text().0", user_id=self.user_id,
        ))
        self.db.save_kosync_document(KosyncDocument(
            document_hash=DOC, linked_abs_id=ABS_ID, percentage=0.20, progress="",
            device="abs-kosync-bridge", device_id="abs-kosync-bridge",
        ))
        self.headers = {
            'x-auth-user': 'testuser',
            'x-auth-key': hashlib.md5(b'testpass').hexdigest(),
        }

    def tearDown(self):
        kosync_server._manager = self._saved_manager
        with kosync_server._device_sync_now_lock:
            kosync_server._device_sync_now_inflight.clear()
        if self._saved_instant is None:
            os.environ.pop('INSTANT_SYNC_ENABLED', None)
        else:
            os.environ['INSTANT_SYNC_ENABLED'] = self._saved_instant

    def _get(self, headers=None):
        return self.client.get('/syncs/progress/' + DOC, headers=headers or self.headers)

    def test_open_answers_the_position_another_app_saved(self):
        manager = _FakeManager(self.db, new_pct=0.55)
        kosync_server._manager = manager

        response = self._get()

        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        self.assertAlmostEqual(float(response.get_json()['percentage']), 0.55)
        self.assertEqual(manager.calls, [(ABS_ID, self.user_id)])

    def test_slow_sync_answers_stored_position_within_budget_and_finishes_later(self):
        manager = _FakeManager(self.db, new_pct=0.55, delay=2.5)
        kosync_server._manager = manager

        started = time.monotonic()
        with self.assertLogs(kosync_server.logger, level='INFO') as logs:
            response = self._get()
        elapsed = time.monotonic() - started

        self.assertLess(elapsed, 2.0)
        self.assertAlmostEqual(float(response.get_json()['percentage']), 0.20)
        self.assertTrue(any("still syncing after" in line for line in logs.output), logs.output)
        self.assertTrue(manager.done.wait(5))
        with kosync_server._device_sync_now_lock:
            self.assertNotIn((ABS_ID, self.user_id), kosync_server._device_sync_now_inflight)

    def test_bridge_own_read_never_starts_a_sync(self):
        manager = _FakeManager(self.db, new_pct=0.55)
        kosync_server._manager = manager

        self._get({**self.headers, BRIDGE_INTERNAL_HEADER: "1"})

        self.assertEqual(manager.calls, [])

    def test_instant_sync_off_answers_stored_position(self):
        os.environ['INSTANT_SYNC_ENABLED'] = 'false'
        manager = _FakeManager(self.db, new_pct=0.55)
        kosync_server._manager = manager

        response = self._get()

        self.assertEqual(manager.calls, [])
        self.assertAlmostEqual(float(response.get_json()['percentage']), 0.20)

    def test_overlapping_open_waits_for_the_same_refresh(self):
        from concurrent.futures import ThreadPoolExecutor

        entered = threading.Event()
        ready_to_publish = threading.Event()
        manager = _FakeManager(self.db, new_pct=0.55)
        finish_refresh = manager.sync_cycle

        def sync_cycle(**kwargs):
            entered.set()
            if ready_to_publish.wait(3):
                finish_refresh(**kwargs)

        class _Inflight(dict):
            """Signals once the second open has looked for the running refresh."""
            def __init__(self):
                super().__init__()
                self.lookups = 0
                self.second_lookup = threading.Event()

            def get(self, *args):
                self.lookups += 1
                if self.lookups == 2:
                    self.second_lookup.set()
                return super().get(*args)

        inflight = _Inflight()
        manager.sync_cycle = sync_cycle
        kosync_server._manager = manager
        with patch.object(kosync_server, "_device_sync_now_inflight", inflight), \
                ThreadPoolExecutor(max_workers=1) as pool:
            first = pool.submit(self._get)
            try:
                self.assertTrue(entered.wait(2))
                # Publish only after the second open joined the running refresh; a fixed
                # timer raced the second request under a loaded suite run.
                threading.Thread(
                    target=lambda: inflight.second_lookup.wait(3) and ready_to_publish.set(),
                    daemon=True,
                ).start()
                second = self.app.test_client().get('/syncs/progress/' + DOC, headers=self.headers)
                second_pct = second.get_json()['percentage']
                self.assertAlmostEqual(first.result(2).get_json()['percentage'], 0.55)
            finally:
                ready_to_publish.set()

        self.assertEqual(manager.calls, [(ABS_ID, self.user_id)])
        self.assertAlmostEqual(second_pct, 0.55)

    @patch.dict(os.environ, {'KOSYNC_ENABLED': 'true'})
    def test_open_refresh_preserves_another_readers_pending_progress_sync(self):
        other_user = self.db.create_user('other-reader', 'other-password')
        self.db.set_user_credentials(
            other_user.id, {'KOSYNC_USER': 'other-reader', 'KOSYNC_KEY': 'other-password'},
        )
        self.db.link_user_book(other_user.id, ABS_ID)
        self.db.link_user_book(self.user_id, ABS_ID)
        manager = _FakeManager(self.db, new_pct=0.55)
        kosync_server._manager = manager
        other_headers = {
            'x-auth-user': 'other-reader',
            'x-auth-key': hashlib.md5(b'other-password').hexdigest(),
        }
        progress = '/body/DocFragment[9]/body/p[1]/text().0'
        other_put = self.client.put('/syncs/progress', headers=other_headers, json={
            'document': DOC, 'percentage': 0.35, 'progress': progress,
            'device': 'Other reader', 'device_id': 'other-device',
        })
        self.assertEqual(other_put.status_code, 200)
        key = (ABS_ID, other_user.id)
        self.assertIn(key, kosync_server._kosync_debounce)

        writes = []
        save_refresh = manager.sync_cycle

        def sync_cycle(**kwargs):
            response = self.app.test_client().put(
                '/syncs/progress', headers={**self.headers, BRIDGE_INTERNAL_HEADER: '1'},
                json={
                    'document': DOC, 'percentage': 0.55, 'progress': progress,
                    'device': 'abs-kosync-bridge', 'device_id': 'abs-kosync-bridge',
                },
            )
            writes.append(response.status_code)
            save_refresh(**kwargs)

        manager.sync_cycle = sync_cycle
        response = self._get()

        self.assertEqual(writes, [200])
        self.assertAlmostEqual(response.get_json()['percentage'], 0.55)
        self.assertIn(key, kosync_server._kosync_debounce)

    def test_close_post_after_open_refresh_dispatch_gets_a_followup(self):
        from concurrent.futures import ThreadPoolExecutor

        from src.sync_manager import SyncManager

        entered_post_cycle = threading.Event()
        finish_post_cycle = threading.Event()
        followup_ran = threading.Event()
        calls = []

        def run_book(abs_id):
            calls.append(abs_id)
            if len(calls) == 2:
                followup_ran.set()

        def hold_first_post_cycle():
            if not entered_post_cycle.is_set():
                entered_post_cycle.set()
                finish_post_cycle.wait(3)

        manager = SyncManager.__new__(SyncManager)
        manager.user_client_registry = None
        manager.database_service = self.db
        manager._sync_lock = threading.Lock()
        manager._pending_sync_lock = threading.Lock()
        manager._pending_sync_books = set()
        manager._replay_worker_running = False
        manager._post_cycle_callbacks = [hold_first_post_cycle]
        manager._sync_cycle_internal = run_book
        kosync_server._manager = manager
        self.db.link_user_book(self.user_id, ABS_ID)

        with ThreadPoolExecutor(max_workers=1) as pool:
            first = pool.submit(self._get)
            try:
                self.assertTrue(entered_post_cycle.wait(2))
                response = self.app.test_client().post(
                    f'/koreader/device-sync/books/{ABS_ID}/sync-now', headers=self.headers, json={},
                )
                self.assertEqual(response.status_code, 202)
            finally:
                finish_post_cycle.set()
            first.result(3)

        self.assertTrue(followup_ran.wait(0.5), (calls, manager._pending_sync_books))


if __name__ == '__main__':
    unittest.main()
