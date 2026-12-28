"""Manual matches must give readers a usable BookOrbit identity (#725)."""
import unittest
from unittest.mock import MagicMock, patch

from src.db.models import Book
from src.services.bookorbit_shared_links import adopt_shared_bookorbit_links
from src.sync_clients.bookorbit_sync_client import BookOrbitSyncClient
from src.utils.user_context import reset_current_user_id, set_current_user_id
from tests import test_cross_user_mapping_guard as guard

NEW_HASH = "d" * 32


def _orbit_client(*visible_ids):
    """A reader's BookOrbit client whose account sees only ``visible_ids``."""
    client = MagicMock()
    client.is_configured.return_value = True
    client.get_book_by_id.side_effect = lambda book_id: (
        {"id": book_id} if str(book_id) in visible_ids else None)
    return client


class ManualMatchBase(unittest.TestCase):
    _login = guard.TestCrossUserMappingGuard._login
    tearDown = guard.TestCrossUserMappingGuard.tearDown

    def setUp(self):
        guard.TestCrossUserMappingGuard.setUp(self)
        env = patch.dict("os.environ", {"SHARE_ALL_BOOKS_WITH_ALL_USERS": "true"})
        env.start()
        self.addCleanup(env.stop)
        hashed = patch("src.web_server.get_kosync_id_for_ebook", return_value=NEW_HASH)
        hashed.start()
        self.addCleanup(hashed.stop)

    def queue_item(self, **extra):
        return {
            "abs_id": "ab-bob", "abs_title": "Shared Ebook", "bridge_key": "ab-bob",
            "audio_source": "ABS", "audio_source_id": "ab-bob", "duration": 3600,
            "ebook_filename": "orbit.epub", "ebook_source": "BookOrbit", "ebook_source_id": "77",
            "user_id": self.bob.id, **extra,
        }

    def run_queue(self, name, item):
        import src.web_server as ws
        token = set_current_user_id(self.bob.id)
        try:
            with patch("src.web.match_queue_processor._library_check_blocks_queue_item", return_value=None):
                getattr(ws, name)([item])
        finally:
            reset_current_user_id(token)

    def ebook_id(self, user, abs_id="ab-bob"):
        return self.svc.resolve_bookorbit_ebook_id(user.id, self.svc.get_book(abs_id))

    def match(self, **extra):
        return self.client.post("/match", data={
            "audiobook_id": "ab-bob", "ebook_filename": "orbit.epub",
            "ebook_source": "BookOrbit", "ebook_source_id": "77", **extra,
        })


class TestManualMatchLinksTheReader(ManualMatchBase):
    def test_abs_audiobook_with_bookorbit_ebook_syncs_for_the_matching_reader(self):
        self._login("bob")

        self.assertEqual(self.match().status_code, 302)

        book = self.svc.get_book("ab-bob")
        self.assertEqual(len(self.svc.get_book_user_ids("ab-bob")), 3)
        sync = BookOrbitSyncClient(_orbit_client("77"), MagicMock(),
                                   database_service=self.svc, user_id=self.bob.id)
        self.assertTrue(sync.supports_book(book))
        self.assertEqual(self.ebook_id(self.bob), "77")

    def test_rematch_to_another_bookorbit_ebook_replaces_the_link(self):
        self._login("admin", "secret")
        self.match()

        self.match(ebook_filename="other.epub", ebook_source_id="88")

        self.assertEqual(self.svc.get_book("ab-bob").ebook_source_id, "88")
        self.assertEqual(self.ebook_id(self.admin), "88")

    def test_ebook_only_match_links_the_reader(self):
        self._login("bob")

        self.assertEqual(self.match(audiobook_id="").status_code, 302)

        self.assertEqual(self.ebook_id(self.bob, f"ebook-{NEW_HASH[:16]}"), "77")

    def test_forge_match_links_the_reader(self):
        self.container.mock_storyteller_client.is_configured.return_value = True
        self._login("admin", "secret")

        self.assertEqual(self.match(
            action="forge_match", source_type="BookOrbit", source_id="77").status_code, 302)

        self.assertEqual(self.ebook_id(self.admin), "77")

    def test_batch_match_links_the_reader(self):
        self.run_queue("_process_batch_queue", self.queue_item())

        self.assertEqual(self.ebook_id(self.bob), "77")

    def test_batch_ebook_only_match_links_the_reader(self):
        self.run_queue("_process_batch_queue", self.queue_item(
            abs_id="", bridge_key="", audio_source="", audio_source_id=""))

        self.assertEqual(self.ebook_id(self.bob, f"ebook-{NEW_HASH[:16]}"), "77")

    def test_batch_forge_links_the_reader(self):
        self.run_queue("_process_forge_match_queue", self.queue_item())

        self.assertEqual(self.ebook_id(self.bob), "77")

    def test_batch_forge_of_bookorbit_audio_links_both_halves(self):
        self.run_queue("_process_forge_match_queue", self.queue_item(
            audio_source="BookOrbit", audio_source_id="55", audio_provider_book_id="55",
            abs_id="bookorbit:55", bridge_key="bookorbit:55"))

        link = self.svc.get_user_bookorbit_link(self.bob.id, "bookorbit:55")
        self.assertEqual((link["ebook_id"], link["audio_id"]), ("77", "55"))

    def test_batch_forge_with_storyteller_links_the_reader(self):
        with patch("src.web_server._download_storyteller_artifact", return_value=("storyteller_u.epub", "p")), \
             patch("src.web_server._compute_storyteller_trilink_kosync_id", return_value=NEW_HASH), \
             patch("src.web_server.ingest_storyteller_transcripts", return_value=None):
            self.run_queue("_process_forge_match_queue", self.queue_item(storyteller_uuid="u"))

        self.assertEqual(self.ebook_id(self.bob), "77")

    def test_suggestions_ebook_only_create_and_claim_link_the_reader(self):
        import src.web_server as ws
        from tests.test_suggestions_redesign_api import _app_and_patches, _close, _pair_payload
        entry = {"key": "ebook:bookorbit:77", "classification": "no_audio", "source": "BookOrbit",
                 "source_id": "77", "title": "Orbit"}
        payload = _pair_payload()
        payload["ebook_discovery"] = {"generation": "e1", "state": "complete", "entries": {entry["key"]: entry}}
        resolved = {"ebook_source": "BookOrbit", "ebook_source_id": "77", "ebook_filename": "orbit.epub",
                    "precomputed_kosync_doc_id": NEW_HASH}
        book = Book(abs_id="ebook-x", sync_mode="ebook_only", ebook_source="BookOrbit", ebook_source_id="77")
        for existing in (None, book):
            with self.subTest(already_in_catalog=existing is not None):
                app, web, db, patches = _app_and_patches()
                try:
                    web._load_persisted_suggestions_cache.return_value = payload
                    db.get_book_by_kosync_id.return_value = existing
                    db.is_user_linked.return_value = False
                    with patch.object(ws, "_resolve_suggestions_redesign_ebook_create", return_value=resolved), \
                         patch.object(ws, "_upsert_storyteller_mapping", return_value=(book, None, None)), \
                         patch.object(ws, "_set_bookorbit_link_for_current_user") as link:
                        response = app.test_client().post("/api/suggestions/ebook-only/create", json={
                            "ebook_key": entry["key"], "generation": "e1"})
                    self.assertEqual(response.status_code, 200, response.get_json())
                    link.assert_called_once_with(book, None)
                finally:
                    _close(patches)


class TestJoiningLinksTheReader(ManualMatchBase):
    """Alice already has the pair; Bob names the same one."""

    def setUp(self):
        super().setUp()
        self._login("alice")
        self.match()
        # A reader without a claim may only join; a claimant would rewrite the mapping.
        self.svc.unlink_user_book(self.bob.id, "ab-bob")
        self.svc.set_user_bookorbit_link(self.bob.id, "ab-bob", ebook_id="stale")

    def test_route_join(self):
        self.client.get("/logout")
        self._login("bob")

        self.assertEqual(self.match().status_code, 302)

        self.assertEqual(self.ebook_id(self.bob), "77")

    def test_batch_join(self):
        self.run_queue("_process_batch_queue", self.queue_item())

        self.assertEqual(self.ebook_id(self.bob), "77")

    def test_batch_forge_storyteller_join(self):
        book = self.svc.get_book("ab-bob")
        book.storyteller_uuid, book.ebook_filename = "u", "storyteller_u.epub"
        self.svc.save_book(book)
        with patch("src.web_server._download_storyteller_artifact", return_value=("storyteller_u.epub", "p")), \
             patch("src.web_server._compute_storyteller_trilink_kosync_id", return_value=NEW_HASH):
            self.run_queue("_process_forge_match_queue", self.queue_item(storyteller_uuid="u"))

        self.assertEqual(self.ebook_id(self.bob), "77")

    def test_approved_watched_book_that_is_already_mapped(self):
        from src.web.match_queue_processor import _process_watch_queue_item
        pending = MagicMock(status="pending", id=5, action_source_id="k")
        item = self.queue_item(watch_review_source_id="k", watch_review_id=5)
        token = set_current_user_id(self.bob.id)
        try:
            with patch.object(self.svc, "get_watch_suggestion", return_value=pending), \
                 patch("src.web_server._watch_suggestion_review"), \
                 patch("src.web.shelf_watch_service.watch_queue_ebook", return_value=True), \
                 patch("src.web.shelf_watch_service.watch_mapping_matches", return_value=True), \
                 patch("src.web.shelf_watch_service.finish_watch_approval"), \
                 patch("src.web.match_queue_processor._library_check_blocks_queue_item", return_value=None):
                book, error = _process_watch_queue_item(item, "match")
        finally:
            reset_current_user_id(token)

        self.assertIsNone(error)
        self.assertEqual((book.abs_id, self.ebook_id(self.bob)), ("ab-bob", "77"))


class TestAdoptSharedLinks(ManualMatchBase):
    def setUp(self):
        super().setUp()
        self._login("bob")
        self.match()
        self.book = self.svc.get_book("ab-bob")

    def test_only_readers_whose_own_account_sees_the_ebook_are_linked(self):
        self.assertIsNone(self.ebook_id(self.alice))

        self.assertEqual(adopt_shared_bookorbit_links(
            self.svc, _orbit_client("77"), self.alice.id, [self.book]), 1)
        self.assertEqual(adopt_shared_bookorbit_links(
            self.svc, _orbit_client(), self.admin.id, [self.book]), 0)

        self.assertEqual(self.ebook_id(self.alice), "77")
        self.assertIsNone(self.ebook_id(self.admin))

    def test_a_readers_own_link_is_never_replaced(self):
        self.svc.set_user_bookorbit_link(self.alice.id, "ab-bob", ebook_id="200")
        client = _orbit_client("77", "200")

        self.assertEqual(adopt_shared_bookorbit_links(self.svc, client, self.alice.id, [self.book]), 0)

        self.assertEqual(self.ebook_id(self.alice), "200")
        client.get_book_by_id.assert_not_called()

    def test_audio_only_link_gains_the_ebook_half(self):
        self.svc.set_user_bookorbit_link(self.alice.id, "ab-bob", audio_id="55")

        adopt_shared_bookorbit_links(self.svc, _orbit_client("77"), self.alice.id, [self.book])

        link = self.svc.get_user_bookorbit_link(self.alice.id, "ab-bob")
        self.assertEqual((link["ebook_id"], link["audio_id"]), ("77", "55"))

    def test_bookorbit_audio_is_adopted_too(self):
        self.svc.save_book(Book(
            abs_id="bookorbit:55", abs_title="Orbit", audio_source="BookOrbit", audio_source_id="55",
            audio_provider_book_id="55", ebook_source="BookOrbit", ebook_source_id="77", status="active",
        ))
        book = self.svc.get_book("bookorbit:55")

        adopt_shared_bookorbit_links(self.svc, _orbit_client("55"), self.alice.id, [book])

        self.assertEqual(self.svc.resolve_bookorbit_audio_id(self.alice.id, book), "55")
        self.assertIsNone(self.svc.resolve_bookorbit_ebook_id(self.alice.id, book))

    def test_sync_cycle_repairs_a_shared_book_before_reading_positions(self):
        """The reported state: active shared book, no link, BookOrbit skipped every cycle."""
        from src.sync_manager import SyncManager
        orbit = BookOrbitSyncClient(_orbit_client("77"), MagicMock(),
                                    database_service=self.svc, user_id=self.alice.id)
        orbit.client.get_ebook_progress_rich.return_value = None
        self.book.status = "active"
        self.svc.save_book(self.book)
        manager = SyncManager(
            abs_client=MagicMock(), booklore_client=MagicMock(), hardcover_client=MagicMock(),
            transcriber=MagicMock(), ebook_parser=MagicMock(), database_service=self.svc,
            storyteller_client=MagicMock(), sync_clients={"BookOrbit": orbit},
            alignment_service=MagicMock(), library_service=None, migration_service=None,
            epub_cache_dir=self.tmp, data_dir=self.tmp, books_dir=self.tmp,
        )
        token = set_current_user_id(self.alice.id)
        try:
            with self.assertLogs("src.services.bookorbit_shared_links", "INFO") as logs:
                manager.sync_cycle(target_abs_id="ab-bob")
        finally:
            reset_current_user_id(token)

        self.assertEqual(self.ebook_id(self.alice), "77")
        self.assertIn("BookOrbit link added", "\n".join(logs.output))
        orbit.client.get_ebook_progress_rich.assert_called()
