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
    client.get_book_by_id.side_effect = lambda book_id, allow_refresh=True: (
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
                    if existing is None:
                        link.assert_called_once_with(book, None)
                    else:
                        link.assert_called_once_with(book, None, ebook_id="77")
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


class TestDiscoverJoinUsesTheReadersOwnCopy(ManualMatchBase):
    """Bob picks a copy in Discover whose file Alice already mapped under another BookOrbit id."""

    def join(self, source, source_id):
        import src.web_server as ws
        from tests.test_suggestions_redesign_api import _pair_payload
        self._login("alice")
        self.match(audiobook_id="")
        self.shared_id = f"ebook-{NEW_HASH[:16]}"
        self.svc.unlink_user_book(self.bob.id, self.shared_id)
        self.client.get("/logout")
        self._login("bob")
        entry = {"key": f"ebook:{source.lower()}:{source_id}", "classification": "no_audio", "source": source,
                 "source_id": source_id, "title": "Orbit", "filename": "bobs-copy.epub"}
        payload = _pair_payload()
        payload["ebook_discovery"] = {"generation": "e1", "state": "complete", "entries": {entry["key"]: entry}}
        resolved = {"ebook_source": source, "ebook_source_id": source_id, "ebook_filename": "bobs-copy.epub",
                    "precomputed_kosync_doc_id": NEW_HASH}
        with patch.object(ws, "_load_persisted_suggestions_cache", return_value=payload), \
             patch.object(ws, "_resolve_suggestions_redesign_ebook_create", return_value=resolved):
            response = self.client.post("/api/suggestions/ebook-only/create", json={
                "ebook_key": entry["key"], "generation": "e1"})
        self.assertEqual(response.get_json().get("claimed"), True, response.get_json())

    def test_the_picked_bookorbit_copy_is_linked(self):
        self.join("BookOrbit", "88")

        self.assertEqual(self.ebook_id(self.bob, self.shared_id), "88")
        self.assertEqual(self.ebook_id(self.alice, self.shared_id), "77")

    def test_a_pick_from_another_library_does_not_borrow_the_other_readers_id(self):
        self.join("Booklore", "5")

        self.assertIsNone(self.ebook_id(self.bob, self.shared_id))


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

    def test_a_link_saved_during_the_catalog_check_is_kept(self):
        client = _orbit_client("77")
        def match_meanwhile(book_id, allow_refresh=True):
            self.svc.set_user_bookorbit_link(self.alice.id, "ab-bob", ebook_id="88")
            return {"id": book_id}
        client.get_book_by_id.side_effect = match_meanwhile

        adopt_shared_bookorbit_links(self.svc, client, self.alice.id, [self.book])

        self.assertEqual(self.ebook_id(self.alice), "88")

    def test_an_audiobook_the_reader_removed_is_not_brought_back(self):
        self.svc.save_book(Book(
            abs_id="bookorbit:55", abs_title="Orbit", audio_source="BookOrbit", audio_source_id="55",
            audio_provider_book_id="55", ebook_source="BookOrbit", ebook_source_id="77", status="active",
        ))
        self.svc.link_user_book(self.alice.id, "bookorbit:55")
        self.svc.record_audio_autolink_removal(self.alice.id, "BookOrbit", "55", 0.3)
        book = self.svc.get_book("bookorbit:55")

        adopt_shared_bookorbit_links(self.svc, _orbit_client("55", "77"), self.alice.id, [book])

        link = self.svc.get_user_bookorbit_link(self.alice.id, "bookorbit:55")
        self.assertEqual((link["ebook_id"], link["audio_id"]), ("77", None))
        self.assertIsNotNone(self.svc.get_audio_autolink_removal(self.alice.id, "BookOrbit", "55"))

    def test_filling_an_audio_id_keeps_the_removal_marker(self):
        self.svc.record_audio_autolink_removal(self.bob.id, "BookOrbit", "55", 0.3)

        self.svc.fill_user_bookorbit_link(self.bob.id, "ab-bob", audio_id="55")

        link = self.svc.get_user_bookorbit_link(self.bob.id, "ab-bob")
        self.assertEqual((link["ebook_id"], link["audio_id"]), ("77", "55"))
        self.assertIsNotNone(self.svc.get_audio_autolink_removal(self.bob.id, "BookOrbit", "55"))

    def test_an_empty_catalog_is_fetched_once_per_pass(self):
        from src.api.bookorbit_client import BookOrbitClient
        client = BookOrbitClient()
        books = [Book(abs_id=f"b{n}", ebook_source="BookOrbit", ebook_source_id=str(n)) for n in range(1, 6)]
        with patch.object(client, "_refresh_book_cache", return_value=True) as refresh, \
             patch.object(client, "_is_refresh_on_cooldown", return_value=False):
            self.assertEqual(adopt_shared_bookorbit_links(self.svc, client, self.alice.id, books), 0)
        refresh.assert_called_once_with()

    def _cycle(self, orbit_pct, peer_pct, peer_moved_from=None, target="ab-bob", cycles=1):
        """Sync Alice's shared book: KoReader has a saved position, BookOrbit was only just linked."""
        from src.db.models import State
        from src.sync_manager import SyncManager
        from src.utils.logging_utils import get_persistent_condition_logger
        from tests.test_kosync_missing_state_joins_sync import PeerClient
        get_persistent_condition_logger().reset()
        self.peer = PeerClient(peer_pct)
        self.orbit = BookOrbitSyncClient(_orbit_client("77"), MagicMock(),
                                         database_service=self.svc, user_id=self.alice.id)
        self.orbit.client.get_ebook_progress_rich.return_value = {"pct": orbit_pct, "cfi": None}
        self.orbit.client.update_ebook_progress.return_value = True
        self.orbit.client.pop_last_ebook_write_outcome.return_value = None
        self.orbit.get_locator_from_text = self.peer.get_locator_from_text
        self.book.status, self.book.sync_mode = "active", "ebook_only"
        self.svc.save_book(self.book)
        self.svc.save_state(State(
            abs_id="ab-bob", client_name="kosync", user_id=self.alice.id, last_updated=1.0,
            percentage=peer_pct if peer_moved_from is None else peer_moved_from))
        manager = SyncManager(
            abs_client=MagicMock(), booklore_client=MagicMock(), hardcover_client=MagicMock(),
            transcriber=MagicMock(), ebook_parser=MagicMock(), database_service=self.svc,
            storyteller_client=MagicMock(), sync_clients={"BookOrbit": self.orbit, "KoSync": self.peer},
            alignment_service=MagicMock(), library_service=None, migration_service=None,
            epub_cache_dir=self.tmp, data_dir=self.tmp, books_dir=self.tmp,
        )
        token = set_current_user_id(self.alice.id)
        try:
            with patch.object(manager, "_get_local_epub", return_value="orbit.epub"), \
                 patch.object(manager, "_normalize_for_cross_format_comparison", return_value=None), \
                 patch.object(manager, "_hydrate_cfi_locator", return_value=None):
                for _ in range(cycles):
                    manager.sync_cycle(target_abs_id=target)
        finally:
            reset_current_user_id(token)
        self.peer_writes = [write.locator_result.percentage for write in self.peer.writes]
        self.orbit_writes = [call.args[1] for call in self.orbit.client.update_ebook_progress.call_args_list]

    def test_an_older_bookorbit_position_does_not_pull_the_book_back(self):
        """70% in KoReader and an old 20% in BookOrbit used to end at 20% everywhere."""
        for target in ("ab-bob", None):
            with self.subTest(target=target):
                self.svc.delete_states_for_book("ab-bob", user_id=self.alice.id)
                self._cycle(0.2, 0.7, target=target)
                self.assertEqual((self.peer_writes, self.orbit_writes), ([], [0.7]))

    def test_an_older_bookorbit_position_follows_a_reader_who_moved(self):
        self._cycle(0.2, 0.7, peer_moved_from=0.6)

        self.assertEqual((self.peer_writes, self.orbit_writes), ([], [0.7]))

    def test_a_bookorbit_position_ahead_of_the_book_still_leads(self):
        self._cycle(0.8, 0.7)

        self.assertEqual((self.peer_writes, self.orbit_writes), ([0.8], []))

    def test_going_back_in_bookorbit_after_its_first_sync_still_counts(self):
        from src.db.models import State
        self.svc.save_state(State(abs_id="ab-bob", client_name="bookorbit", user_id=self.alice.id,
                                  last_updated=1.0, percentage=0.7))
        with patch.dict("os.environ", {"TRUST_CORROBORATED_REWIND": "false"}):
            self._cycle(0.2, 0.7)

        self.assertEqual((self.peer_writes, self.orbit_writes), ([0.2], []))

    def test_rematching_to_an_unstarted_ebook_does_not_reset_the_book(self):
        """The old ebook's saved 70% says nothing about the new ebook's 0%."""
        from src.db.models import State
        self.client.get("/logout")
        self._login("admin", "secret")
        self.match()
        self.svc.save_state(State(abs_id="ab-bob", client_name="bookorbit", user_id=self.admin.id,
                                  last_updated=1.0, percentage=0.7))

        self.match(ebook_filename="other.epub", ebook_source_id="88")

        self.assertEqual(self.ebook_id(self.admin), "88")
        self.assertIsNone(self.svc.get_state("ab-bob", "bookorbit", user_id=self.admin.id))

    def test_matching_the_same_ebook_again_keeps_its_saved_position(self):
        from src.db.models import State
        self.svc.save_state(State(abs_id="ab-bob", client_name="bookorbit", user_id=self.bob.id,
                                  last_updated=1.0, percentage=0.7))

        self.match()

        self.assertIsNotNone(self.svc.get_state("ab-bob", "bookorbit", user_id=self.bob.id))

    def test_rematching_does_not_read_a_pinned_file_from_another_readers_entry(self):
        """Alice keeps entry 77; the shared book now pins file 901 of entry 99."""
        self.svc.set_user_bookorbit_link(self.alice.id, "ab-bob", ebook_id="77")
        self.svc.set_user_bookorbit_link(self.admin.id, "ab-bob", ebook_id="99")
        self.book.ebook_source_id, self.book.ebook_source_file_id = "99", "901"
        self.book.ebook_filename = self.book.original_ebook_filename = "other.epub"
        for reader, selection in ((self.alice, {}), (self.admin, {"ebook_filename": "other.epub", "ebook_file_id": "901"})):
            with self.subTest(reader=reader.username):
                orbit = BookOrbitSyncClient(_orbit_client("77", "99"), MagicMock(),
                                            database_service=self.svc, user_id=reader.id)
                orbit.client.get_ebook_progress_rich.return_value = None
                orbit.get_service_state(self.book, None)
                own_id = self.ebook_id_of(reader)
                orbit.client.get_ebook_progress_rich.assert_called_once_with(own_id, **selection)
                orbit.client.update_ebook_progress.return_value = True
                orbit.client.pop_last_ebook_write_outcome.return_value = None
                orbit.update_progress(self.book, MagicMock(current_state=None))
                self.assertEqual("bridgeEbookFileId" in orbit.client.update_ebook_progress.call_args.args[0],
                                 bool(selection))

    def ebook_id_of(self, reader):
        orbit = BookOrbitSyncClient(_orbit_client("77", "99"), MagicMock(), database_service=self.svc, user_id=reader.id)
        return orbit.resolve_bookorbit_book_id(self.book)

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
