"""Audio bookmarks phase 2: Audiobookshelf -> ebook highlight, ebook highlight -> audio bookmark, echo guards."""

import time
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from src.db.models import AudioBookmarkLink, Book, KoreaderAnnotation, KosyncDocument, State
from src.services.alignment_service import AlignmentService
from src.services.audio_bookmark_sync import AudioBookmarkSync, abs_bookmark_id
from src.services.hardcover_annotation_sync import HardcoverAnnotationSync
from src.services.highlight_audio_bookmark_sync import (
    HighlightAudioBookmarkSync, bookmark_client_id, bookmark_title, locate_quote, locate_unique_quote,
)
from src.utils.audio_bookmark_sources import AUDIO_BOOKMARK_SOURCES
from src.utils.sentence_range import sentence_range
from tests.test_audio_bookmark_sync import DOC, TARGET, SyncCase

ABS_DOC = "d" * 32
ABS_KEY = "ABS_AUDIO_BOOKMARK_TO_EBOOK"
REV_KEY = "EBOOK_HIGHLIGHT_TO_AUDIO_BOOKMARK"


class FakeABS:
    bookmarks = []
    get_calls = 0
    created = []
    updated = []
    deleted = []
    create_ok = True

    def __init__(self, credentials=None):
        pass

    def is_configured(self):
        return True

    def get_bookmarks(self):
        FakeABS.get_calls += 1
        return FakeABS.bookmarks

    def create_bookmark(self, item_id, time_s, title):
        FakeABS.created.append((item_id, time_s, title))
        return FakeABS.create_ok

    def update_bookmark(self, item_id, time_s, title):
        FakeABS.updated.append((item_id, time_s, title))
        return True

    def delete_bookmark(self, item_id, time_s):
        FakeABS.deleted.append((item_id, time_s))
        return True


class FakeBO:
    bookmarks = []
    created = []
    updated = []
    deleted = []
    create_result = "created"

    def __init__(self, credentials=None):
        pass

    def is_configured(self):
        return True

    def get_audiobook_bookmarks(self, book_id):
        return FakeBO.bookmarks

    def create_audiobook_bookmark(self, book_id, client_id, position_ms, title, note=None):
        FakeBO.created.append((book_id, client_id, position_ms, title, note))
        return FakeBO.create_result

    def update_audiobook_bookmark(self, book_id, client_id, title, note):
        FakeBO.updated.append((book_id, client_id, title, note))
        return True

    def delete_audiobook_bookmark(self, book_id, client_id):
        FakeBO.deleted.append((book_id, client_id))
        return True


class Phase2Case(SyncCase):
    def setUp(self):
        super().setUp()
        self.db.save_book(Book(abs_id="item-1", abs_title="A", original_ebook_filename="book.epub",
                               kosync_doc_id=ABS_DOC, audio_source="ABS"))
        self.db.link_user_book(self.user.id, "item-1")
        self.db.save_state(State(abs_id="item-1", client_name="abs", user_id=self.user.id,
                                 last_updated=time.time(), percentage=0.5))
        self.seconds = 100.4
        self.char_seen = []
        self.align.get_time_for_char = self._time_for_char
        self.reverse = HighlightAudioBookmarkSync(self.db, self.align, self.parser)
        for target in ("src.services.audio_bookmark_sync", "src.services.highlight_audio_bookmark_sync"):
            for name, fake in (("ABSClient", FakeABS), ("BookOrbitClient", FakeBO)):
                patcher = patch(f"{target}.{name}", fake)
                patcher.start()
                self.addCleanup(patcher.stop)
        FakeABS.bookmarks, FakeABS.get_calls, FakeABS.create_ok = [], 0, True
        FakeABS.created, FakeABS.updated, FakeABS.deleted = [], [], []
        FakeBO.bookmarks, FakeBO.create_result = [], "created"
        FakeBO.created, FakeBO.updated, FakeBO.deleted = [], [], []

    def _time_for_char(self, abs_id, char, strict=False):
        self.char_seen.append((abs_id, char, strict))
        return self.seconds

    def abs_bm(self, title="Chapter 4", time_s=6038, item="item-1"):
        return {"libraryItemId": item, "title": title, "time": time_s, "createdAt": 1796120430000}

    def hub(self, doc=ABS_DOC):
        return self.db.get_user_annotations_for_book(self.user.id, doc, include_deleted=True)

    def add_highlight(self, doc, note=None, text=None, when="2026-12-01 09:00:00"):
        """A reader highlight of the target sentence made on a device."""
        rng = sentence_range(self.parser, "book.epub", self.offset)
        self.db.exchange_koreader_annotations(self.user.id, "kobo", [{
            "hash": doc, "keys": [], "keysComplete": False, "changes": [{
                "datetime": when, "drawer": "lighten", "posFormat": "xpointer",
                "pos0": rng["pos0"], "pos1": rng["pos1"], "text": text or rng["text"], "note": note}]}])
        return rng

    def reader_rows(self, doc):
        return [r for r in self.hub(doc) if r.source_device not in AUDIO_BOOKMARK_SOURCES]

    def run_abs(self, creds=None):
        return self.sync.sync_abs_user(self.user.id, creds or {ABS_KEY: "true"})

    def run_rev(self, creds=None):
        return self.reverse.sync_user(self.user.id, creds or {REV_KEY: "true"})

    def links(self, provider, remote_book, direction):
        return self.db.list_audio_bookmark_links(self.user.id, provider, remote_book, direction)


class TestAbsForward(Phase2Case):
    def test_bulk_list_creates_abs_audio_row_and_link(self):
        FakeABS.bookmarks = [self.abs_bm(), self.abs_bm(item="someone-else")]
        self.assertTrue(self.run_abs())
        rows = self.hub()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].source_device, "abs-audio")
        self.assertEqual(rows[0].note, "🎧 Chapter 4 @ 1:40:38")
        self.assertEqual(rows[0].datetime, "2026-12-01 10:20:30")
        links = self.links("abs", "item-1", "audio_to_ebook")
        self.assertEqual([(lk["remote_bookmark_id"], lk["state"]) for lk in links], [("item-1@6038", "active")])
        self.assertEqual(FakeABS.get_calls, 1)

    def test_rename_updates_note_and_removal_retires(self):
        FakeABS.bookmarks = [self.abs_bm()]
        self.run_abs()
        FakeABS.bookmarks = [self.abs_bm(title="Renamed")]
        self.assertTrue(self.run_abs())
        self.assertEqual(self.hub()[0].note, "🎧 Renamed @ 1:40:38")
        FakeABS.bookmarks = []
        self.assertTrue(self.run_abs())
        self.assertTrue(self.hub()[0].deleted)
        self.assertEqual(self.links("abs", "item-1", "audio_to_ebook")[0]["state"], "retired")

    def test_bridge_minted_book_key_is_never_used_as_an_abs_item(self):
        self.db.save_book(Book(abs_id="ebook-xyz", abs_title="E", original_ebook_filename="book.epub",
                               kosync_doc_id="e" * 32))
        self.db.link_user_book(self.user.id, "ebook-xyz")
        self.db.save_state(State(abs_id="ebook-xyz", client_name="kosync", user_id=self.user.id,
                                 last_updated=time.time(), percentage=0.5))
        FakeABS.bookmarks = [self.abs_bm(item="ebook-xyz")]
        self.run_abs()
        self.assertEqual(self.links("abs", "ebook-xyz", "audio_to_ebook"), [])

    def test_failed_get_changes_nothing(self):
        FakeABS.bookmarks = [self.abs_bm()]
        self.run_abs()
        FakeABS.bookmarks = None
        self.assertFalse(self.run_abs())
        self.assertFalse(self.hub()[0].deleted)
        self.assertEqual(self.links("abs", "item-1", "audio_to_ebook")[0]["state"], "active")

    def test_reader_deleted_highlight_is_dismissed_not_recreated(self):
        FakeABS.bookmarks = [self.abs_bm()]
        self.run_abs()
        with self.db.get_session() as session:
            session.query(KoreaderAnnotation).filter_by(md5=ABS_DOC).one().deleted = True
            session.commit()
        self.run_abs()
        self.run_abs()
        self.assertEqual(self.links("abs", "item-1", "audio_to_ebook")[0]["state"], "dismissed")
        self.assertEqual(len(self.hub()), 1)

    def test_setting_off_makes_no_calls_and_true_on_both_enable(self):
        FakeABS.bookmarks = [self.abs_bm()]
        self.assertFalse(self.run_abs({ABS_KEY: "false"}))
        self.assertEqual(FakeABS.get_calls, 0)
        self.assertTrue(self.run_abs({ABS_KEY: "on"}))
        with self.db.get_session() as session:
            session.query(KoreaderAnnotation).delete()
            session.query(AudioBookmarkLink).delete()
            session.commit()
        self.assertTrue(self.run_abs({ABS_KEY: "true"}))

    def test_provider_suffix_on_linked_log(self):
        FakeABS.bookmarks = [self.abs_bm()]
        with self.assertLogs("src.services.audio_bookmark_sync", level="INFO") as logs:
            self.run_abs()
        self.assertTrue(any("🔖 Audio bookmark highlight linked: user=" in m and m.endswith("provider=abs")
                            for m in logs.output))


class TestReverseBookOrbit(Phase2Case):
    def test_new_highlight_posts_bookmark_with_deterministic_id(self):
        self.add_highlight(DOC, note="my note")
        self.assertTrue(self.run_rev())
        self.assertEqual(len(FakeBO.created), 1)
        book_id, client_id, position_ms, title, note = FakeBO.created[0]
        row = self.reader_rows(DOC)[0]
        self.assertEqual(book_id, "77")
        self.assertEqual(client_id, bookmark_client_id(self.user.id, DOC, row.ann_key))
        self.assertEqual(position_ms, 100400)
        self.assertEqual(title, bookmark_title(row.text))
        self.assertTrue(title.startswith("📖 The café was quiet"))
        self.assertEqual(note, "my note")
        self.assertTrue(all(strict for _, _, strict in self.char_seen))
        link = self.links("bookorbit", "77", "ebook_to_audio")[0]
        self.assertEqual((link["remote_bookmark_id"], link["state"], link["ann_key"]),
                         (client_id, "active", row.ann_key))

    def test_book_without_a_real_map_is_not_a_candidate(self):
        # Ebook-only books carry reader highlights too; they must not be parsed every cycle.
        self.add_highlight(DOC)
        for method in (None, "linear"):
            self.map_methods["b1"] = method
            self.parser.extract_text_and_map = MagicMock(side_effect=AssertionError("parsed"))
            self.assertFalse(self.run_rev())
            self.parser.extract_text_and_map.assert_not_called()
            self.assertEqual(FakeBO.created, [])

    def test_highlight_under_a_linked_copy_hash_is_exported(self):
        # Discussion #654: BookOrbit stored the highlight under its rewritten file's hash, a
        # linked copy of the book, and the export only read the primary hash.
        copy = "e" * 32
        self.db.save_kosync_document(KosyncDocument(copy, linked_abs_id="b1", user_id=self.user.id))
        self.add_highlight(copy)
        self.assertTrue(self.run_rev())
        row = self.reader_rows(copy)[0]
        self.assertEqual([c[:2] for c in FakeBO.created],
                         [("77", bookmark_client_id(self.user.id, copy, row.ann_key))])
        self.assertEqual(self.links("bookorbit", "77", "ebook_to_audio")[0]["doc_md5"], copy)
        FakeBO.bookmarks = [{"id": FakeBO.created[0][1]}]
        self.run_rev()
        self.assertEqual(len(FakeBO.created), 1)

    def test_highlight_carried_under_two_hashes_gets_one_bookmark(self):
        copy = "e" * 32
        self.db.save_kosync_document(KosyncDocument(copy, linked_abs_id="b1", user_id=self.user.id))
        self.add_highlight(DOC)
        self.add_highlight(copy)
        self.assertEqual(self.reader_rows(DOC)[0].ann_key, self.reader_rows(copy)[0].ann_key)
        self.assertTrue(self.run_rev())
        self.assertEqual(len(FakeBO.created), 1)
        first_doc = self.links("bookorbit", "77", "ebook_to_audio")[0]["doc_md5"]
        FakeBO.bookmarks = [{"id": FakeBO.created[0][1]}]
        self.run_rev()
        self.assertEqual(len(FakeBO.created), 1)
        self.assertEqual([lk["doc_md5"] for lk in self.links("bookorbit", "77", "ebook_to_audio")], [first_doc])

    def _add_unresolvable_highlight(self, text):
        # A read-along wraps sentences in spans, so its anchors name nodes the plain EPUB lacks.
        self.db.exchange_koreader_annotations(self.user.id, "@bookorbit", [{
            "hash": DOC, "keys": [], "keysComplete": False, "changes": [{
                "datetime": "2026-12-01 09:00:00", "drawer": "lighten", "posFormat": "xpointer",
                "pos0": "/body/DocFragment[2]/body/div/p[1]/span[7]/span[2]/text().0",
                "pos1": "/body/DocFragment[2]/body/div/p[1]/span[7]/span[2]/text().9", "text": text}]}])

    def test_unresolvable_anchor_is_placed_by_a_quote_found_once(self):
        self._add_unresolvable_highlight("The café was quiet that evening, and nobody spoke.")
        self.assertTrue(self.run_rev())
        self.assertEqual(len(FakeBO.created), 1)
        self.assertEqual(self.char_seen[0][1], self.full_text.index("The café"))

    def test_unresolvable_anchor_with_a_repeated_quote_is_skipped(self):
        from src.utils.logging_utils import get_persistent_condition_logger
        get_persistent_condition_logger().reset()
        self.addCleanup(get_persistent_condition_logger().reset)
        self._add_unresolvable_highlight("the")
        with self.assertLogs("src.services.highlight_audio_bookmark_sync", "INFO") as logs:
            self.assertFalse(self.run_rev())
        self.assertEqual(FakeBO.created, [])
        self.assertIn("reason=highlight position not verified", logs.output[0])

    def test_placeholder_map_says_why_the_book_is_skipped(self):
        from src.utils.logging_utils import get_persistent_condition_logger
        get_persistent_condition_logger().reset()
        self.addCleanup(get_persistent_condition_logger().reset)
        self.add_highlight(DOC)
        self.map_methods["b1"] = "storyteller_linear"
        with self.assertLogs("src.services.audio_bookmark_sync", "INFO") as logs:
            self.assertFalse(self.run_rev())
        self.assertEqual(FakeBO.created, [])
        self.assertIn(f"🧭 Audio bookmarks skipped: user={self.user.id} book=b1 "
                      "reason=placeholder alignment map (storyteller_linear)", logs.output[0])

    def test_placeholder_map_is_not_reported_for_a_book_outside_the_pass(self):
        from src.services.audio_bookmark_sync import ABS_PROVIDER, candidate_audio_books
        from src.utils.logging_utils import get_persistent_condition_logger
        get_persistent_condition_logger().reset()
        self.addCleanup(get_persistent_condition_logger().reset)
        self.map_methods["b1"] = "storyteller_linear"  # b1's audio is BookOrbit
        with self.assertNoLogs("src.services.audio_bookmark_sync", "INFO"):
            candidate_audio_books(self.db, self.user.id, (ABS_PROVIDER,))

    def test_second_cycle_does_not_post_again(self):
        self.add_highlight(DOC)
        self.run_rev()
        FakeBO.bookmarks = [{"id": FakeBO.created[0][1]}]
        self.run_rev()
        self.assertEqual(len(FakeBO.created), 1)

    def test_note_edit_patches_title_and_note(self):
        self.add_highlight(DOC, note="first")
        self.run_rev()
        client_id = FakeBO.created[0][1]
        FakeBO.bookmarks = [{"id": client_id}]
        row = self.reader_rows(DOC)[0]
        self.db.exchange_koreader_annotations(self.user.id, "kobo", [{
            "hash": DOC, "keys": [], "keysComplete": False, "changes": [{
                "datetime": row.datetime, "drawer": "lighten", "posFormat": "xpointer",
                "pos0": row.pos0, "pos1": row.pos1, "text": row.text, "note": "second"}]}])
        self.assertTrue(self.run_rev())
        self.assertEqual(FakeBO.updated, [("77", client_id, FakeBO.created[0][3], "second")])

    def test_tombstoned_highlight_deletes_bookmark_and_retires(self):
        self.add_highlight(DOC)
        self.run_rev()
        client_id = FakeBO.created[0][1]
        FakeBO.bookmarks = [{"id": client_id}]
        with self.db.get_session() as session:
            session.query(KoreaderAnnotation).filter_by(md5=DOC).one().deleted = True
            session.commit()
        self.assertTrue(self.run_rev())
        self.assertEqual(FakeBO.deleted, [("77", client_id)])
        self.assertEqual(self.links("bookorbit", "77", "ebook_to_audio")[0]["state"], "retired")

    def test_bookmark_missing_from_list_is_dismissed_and_not_reposted(self):
        self.add_highlight(DOC)
        self.run_rev()
        FakeBO.bookmarks = []
        self.run_rev()
        self.run_rev()
        self.assertEqual(self.links("bookorbit", "77", "ebook_to_audio")[0]["state"], "dismissed")
        self.assertEqual(len(FakeBO.created), 1)

    def test_conflict_skips_without_link(self):
        FakeBO.create_result = "conflict"
        self.add_highlight(DOC)
        self.assertFalse(self.run_rev())
        self.assertEqual(self.links("bookorbit", "77", "ebook_to_audio"), [])

    def test_failed_list_changes_nothing(self):
        self.add_highlight(DOC)
        FakeBO.bookmarks = None
        self.assertFalse(self.run_rev())
        self.assertEqual(FakeBO.created, [])

    def test_generated_rows_are_never_exported(self):
        self.align.get_char_for_time = lambda *_a, **_k: self.offset
        FakeBO.bookmarks = []
        FakeABS.bookmarks = [self.abs_bm()]
        self.run_abs()
        self.assertEqual(len(self.hub()), 1)
        self.assertEqual(self.reader_rows(ABS_DOC), [])
        self.run_rev()
        self.assertEqual((FakeBO.created, FakeABS.created), ([], []))

    def test_setting_off_makes_no_calls(self):
        self.add_highlight(DOC)
        self.assertFalse(self.run_rev({REV_KEY: "false"}))
        self.assertEqual(FakeBO.created, [])

    def test_highlight_older_than_two_weeks_is_not_back_filled(self):
        self.add_highlight(DOC)
        with self.db.get_session() as session:
            session.query(KoreaderAnnotation).filter_by(md5=DOC).one().created_at = (
                datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=15))
            session.commit()
        self.run_rev()
        self.assertEqual(FakeBO.created, [])

    def test_unverified_position_is_skipped(self):
        self.add_highlight(DOC, text="Something that is not in the book at all.")
        self.assertFalse(self.run_rev())
        self.assertEqual(FakeBO.created, [])


class TestReverseAbs(Phase2Case):
    def test_posts_integer_seconds_and_links(self):
        self.add_highlight(ABS_DOC)
        self.assertTrue(self.run_rev())
        item, time_s, title = FakeABS.created[0]
        self.assertEqual((item, time_s, type(time_s)), ("item-1", 100, int))
        self.assertTrue(title.startswith("📖 "))
        link = self.links("abs", "item-1", "ebook_to_audio")[0]
        self.assertEqual(link["remote_bookmark_id"], "item-1@100")

    def test_existing_bookmark_at_that_time_is_never_overwritten(self):
        FakeABS.bookmarks = [self.abs_bm(title="Mine", time_s=100)]
        self.add_highlight(ABS_DOC)
        self.assertFalse(self.run_rev())
        self.assertEqual(FakeABS.created, [])
        self.assertEqual(self.links("abs", "item-1", "ebook_to_audio"), [])

    def test_tombstoned_highlight_deletes_bookmark(self):
        self.add_highlight(ABS_DOC)
        self.run_rev()
        FakeABS.bookmarks = [{"libraryItemId": "item-1", "time": 100, "title": FakeABS.created[0][2]}]
        with self.db.get_session() as session:
            session.query(KoreaderAnnotation).filter_by(md5=ABS_DOC).one().deleted = True
            session.commit()
        self.assertTrue(self.run_rev())
        self.assertEqual(FakeABS.deleted, [("item-1", 100)])
        self.assertEqual(self.links("abs", "item-1", "ebook_to_audio")[0]["state"], "retired")

    def test_renamed_bookmark_is_not_deleted_when_highlight_goes(self):
        self.add_highlight(ABS_DOC)
        self.run_rev()
        FakeABS.bookmarks = [{"libraryItemId": "item-1", "time": 100, "title": "Renamed by reader"}]
        with self.db.get_session() as session:
            session.query(KoreaderAnnotation).filter_by(md5=ABS_DOC).one().deleted = True
            session.commit()
        self.run_rev()
        self.assertEqual(FakeABS.deleted, [])

    def test_missing_bookmark_is_dismissed_and_not_reposted(self):
        self.add_highlight(ABS_DOC)
        self.run_rev()
        FakeABS.bookmarks = []
        self.run_rev()
        self.run_rev()
        self.assertEqual(len(FakeABS.created), 1)
        self.assertEqual(self.links("abs", "item-1", "ebook_to_audio")[0]["state"], "dismissed")


class TestEchoProtection(Phase2Case):
    def test_reverse_created_abs_bookmark_makes_no_hub_row_in_forward_scan(self):
        self.add_highlight(ABS_DOC)
        self.run_rev()
        FakeABS.bookmarks = [{"libraryItemId": "item-1", "time": 100, "title": FakeABS.created[0][2],
                              "createdAt": 1796120430000}]
        self.run_abs()
        self.assertEqual(len(self.hub()), 1)
        self.assertEqual(self.links("abs", "item-1", "audio_to_ebook"), [])

    def test_reverse_created_bookorbit_bookmark_makes_no_hub_row_in_forward_scan(self):
        self.align.get_char_for_time = lambda *_a, **_k: self.offset
        self.add_highlight(DOC)
        self.run_rev()
        FakeBO.bookmarks = [{"id": FakeBO.created[0][1], "positionMs": 100400, "title": "x",
                             "note": None, "createdAt": "2026-12-01T10:20:30.000Z"}]
        self.sync.sync_user(self.user.id, self.creds)
        self.assertEqual(len(self.hub(DOC)), 1)
        self.assertEqual(self.links("bookorbit", "77", "audio_to_ebook"), [])

    def test_abs_bookmark_id_is_stable_for_whole_float_times(self):
        self.assertEqual(abs_bookmark_id("i", 100.0), "i@100")
        self.assertEqual(abs_bookmark_id("i", 100.5), "i@100.5")


class TestGeneratedSourceGuards(Phase2Case):
    def test_abs_audio_row_is_not_exported_to_hardcover(self):
        FakeABS.bookmarks = [self.abs_bm()]
        self.run_abs()
        self.db.exchange_koreader_annotations(
            user_id=self.user.id, device_key="kobo",
            books=[{"hash": ABS_DOC, "keys": [], "keysComplete": False, "changes": [{
                "datetime": "2026-12-01 09:00:00", "drawer": "lighten", "posFormat": "xpointer",
                "pos0": "/body/DocFragment[2]/p[2]/text().0", "pos1": "/body/DocFragment[2]/p[2]/text().5",
                "text": "A chosen quote"}]}])
        sent = []
        client = MagicMock()
        client.get_user_book_summary.return_value = (9, "")
        client.update_private_notes.side_effect = lambda _id, text: sent.append(text) or True
        sync = HardcoverAnnotationSync(self.db)
        with patch.object(sync, "_hardcover_details", return_value=SimpleNamespace(hardcover_book_id=1)):
            self.assertTrue(sync._sync_book(self.user.id, client, self.db.get_book("item-1")))
        self.assertIn("A chosen quote", sent[0])
        self.assertNotIn("quiet that evening", sent[0])

    def test_device_echo_cannot_rewrite_abs_audio_row(self):
        FakeABS.bookmarks = [self.abs_bm()]
        self.run_abs()
        row = self.hub()[0]
        self.db.exchange_koreader_annotations(self.user.id, "reader", [{
            "hash": ABS_DOC, "keysComplete": False,
            "changes": [{"datetime": row.datetime, "pos0": row.pos0, "pos1": row.pos1,
                         "text": "rewritten", "note": "stale echo", "drawer": "strikeout"}]}])
        after = self.hub()[0]
        self.assertEqual((after.source_device, after.note, after.text, after.drawer),
                         ("abs-audio", "🎧 Chapter 4 @ 1:40:38", row.text, "lighten"))


class TestReviewFixes(Phase2Case):
    def test_two_highlights_on_one_abs_second_post_once(self):
        self.add_highlight(ABS_DOC)
        self.add_highlight(ABS_DOC, when="2026-12-01 09:05:00")
        self.assertEqual(len(self.reader_rows(ABS_DOC)), 2)
        self.run_rev()
        self.assertEqual(len(FakeABS.created), 1)
        links = self.links("abs", "item-1", "ebook_to_audio")
        self.assertEqual([lk["state"] for lk in links], ["active"])

    def test_active_link_is_never_rebound_to_another_highlight(self):
        self.add_highlight(ABS_DOC)
        self.run_rev()
        first = self.links("abs", "item-1", "ebook_to_audio")[0]["ann_key"]
        FakeABS.bookmarks = [{"libraryItemId": "item-1", "time": 100, "title": FakeABS.created[0][2]}]
        self.add_highlight(ABS_DOC, when="2026-12-01 09:05:00")
        self.run_rev()
        links = self.links("abs", "item-1", "ebook_to_audio")
        self.assertEqual([(lk["ann_key"], lk["state"]) for lk in links], [(first, "active")])

    def test_reader_bookmark_replacing_ours_on_abs_is_released_not_copied_over_the_highlight(self):
        self.align.get_char_for_time = lambda *_a, **_k: self.offset
        self.add_highlight(ABS_DOC)
        self.run_rev()
        FakeABS.bookmarks = [self.abs_bm(title="Mine", time_s=100)]
        self.run_rev()
        self.assertEqual((FakeABS.updated, FakeABS.deleted), ([], []))
        self.assertEqual(self.links("abs", "item-1", "ebook_to_audio")[0]["state"], "dismissed")
        self.run_abs()
        self.assertEqual(self.links("abs", "item-1", "audio_to_ebook"), [],
                         "a copy on the sentence the reader highlighted would replace it on KOReader")

    def test_lost_create_reply_is_adopted_not_imported(self):
        self.align.get_char_for_time = lambda *_a, **_k: self.offset
        self.add_highlight(DOC)
        row = self.reader_rows(DOC)[0]
        FakeBO.bookmarks = [{"id": bookmark_client_id(self.user.id, DOC, row.ann_key), "positionMs": 100400,
                             "title": bookmark_title(row.text), "note": None,
                             "createdAt": "2026-12-01T10:20:30.000Z"}]
        self.sync.sync_user(self.user.id, self.creds)
        self.assertEqual(len(self.hub(DOC)), 1)
        self.run_rev()
        self.assertEqual(FakeBO.created, [])
        self.assertEqual(self.links("bookorbit", "77", "ebook_to_audio")[0]["state"], "active")

    def test_spoke_copy_of_generated_row_is_not_exported(self):
        self.add_highlight(DOC, note="🎧 Chapter 4 @ 1:40:38")
        self.run_rev()
        self.assertEqual(FakeBO.created, [])

    def test_point_annotation_without_range_is_not_exported(self):
        rng = sentence_range(self.parser, "book.epub", self.offset)
        self.db.exchange_koreader_annotations(self.user.id, "kobo", [{
            "hash": DOC, "keys": [], "keysComplete": False, "changes": [{
                "datetime": "2026-12-01 09:00:00", "posFormat": "xpointer",
                "pos0": rng["pos0"], "text": rng["text"]}]}])
        # A rangeless entry is a page bookmark, kept out of the hub unless the device negotiated them.
        self.assertEqual(self.reader_rows(DOC), [])
        self.run_rev()
        self.assertEqual(FakeBO.created, [])

    def test_quote_after_an_element_start_offset_maps_from_the_quote(self):
        rng = self.add_highlight(DOC)
        real = self.parser.resolve_xpath_to_index("book.epub", rng["pos0"])
        with patch.object(self.parser, "resolve_xpath_to_index", return_value=real - 25):
            self.run_rev()
        self.assertEqual(self.char_seen[0][1], real)

    def test_links_of_another_audiobook_on_the_same_epub_are_left_alone(self):
        self.add_highlight(DOC)
        row = self.reader_rows(DOC)[0]
        self.db.create_reverse_audio_link(self.user.id, {
            "provider": "bookorbit", "direction": "ebook_to_audio", "remote_book_id": "101",
            "remote_bookmark_id": "other-book-id", "abs_id": "x", "doc_md5": DOC, "ann_key": row.ann_key,
            "position_ms": 1000, "title": "t", "note": None})
        self.run_rev()
        self.assertEqual(self.links("bookorbit", "101", "ebook_to_audio")[0]["state"], "active")


class TestLocateQuote(unittest.TestCase):
    def test_finds_quote_across_whitespace_and_rejects_missing(self):
        text = "Chapter one.  The cat\nsat on the mat."
        self.assertEqual(locate_quote(text, 0, "The cat sat"), text.index("The"))
        self.assertIsNone(locate_quote(text, 0, "A dog barked"))

    def test_unique_quote_needs_the_whole_quote_once_as_whole_words(self):
        text = ("The cat sat on the old mat by the door. A dog\nbarked at the moon all night long. "
                "The cat sat on the old mat by the door. Their education of the young was thorough.")
        self.assertEqual(locate_unique_quote(text, "A dog barked at the moon all night"), text.index("A dog"))
        self.assertIsNone(locate_unique_quote(text, "The cat sat on the old mat by the door"))
        self.assertIsNone(locate_unique_quote(text, "A dog barked at the moon all night short"))
        self.assertIsNone(locate_unique_quote(text, "cation of the young was thorough"))
        self.assertIsNone(locate_unique_quote(text, "cat"))
        self.assertIsNone(locate_unique_quote(text, "  "))


class TestClients(unittest.TestCase):
    def _abs(self, *responses):
        from src.api.api_clients import ABSClient
        client = ABSClient(credentials={"ABS_SERVER": "http://abs", "ABS_KEY": "k"})
        client.session = MagicMock()
        client.session.get.side_effect = list(responses)
        client.session.request.return_value = SimpleNamespace(status_code=200)
        return client

    @staticmethod
    def _resp(code, body=None):
        return SimpleNamespace(status_code=code, json=lambda: body)

    def test_get_bookmarks_reads_wrapped_list_and_falls_back_to_me(self):
        bm = {"libraryItemId": "i", "time": 1, "title": "t"}
        self.assertEqual(self._abs(self._resp(200, {"bookmarks": [bm]})).get_bookmarks(), [bm])
        self.assertEqual(self._abs(self._resp(404), self._resp(200, {"bookmarks": [bm]})).get_bookmarks(), [bm])
        self.assertIsNone(self._abs(self._resp(500), self._resp(500)).get_bookmarks())

    def test_partly_unreadable_bookmark_list_is_no_list(self):
        bm = {"libraryItemId": "i", "time": 1, "title": "t"}
        self.assertIsNone(self._abs(self._resp(200, {"bookmarks": [bm, None]})).get_bookmarks())
        self.assertIsNone(self._abs(self._resp(200, {"bookmarks": [{"libraryItemId": "i"}]})).get_bookmarks())

    def test_bookmark_writes_use_item_bookmark_route(self):
        client = self._abs()
        self.assertTrue(client.create_bookmark("i", 100, "t"))
        self.assertTrue(client.delete_bookmark("i", 100))
        calls = [c.args for c in client.session.request.call_args_list]
        self.assertEqual(calls, [("POST", "http://abs/api/me/item/i/bookmark"),
                                 ("DELETE", "http://abs/api/me/item/i/bookmark/100")])
        self.assertEqual(client.session.request.call_args_list[0].kwargs["json"], {"time": 100, "title": "t"})

    def test_bookorbit_create_maps_status_codes(self):
        from src.api.bookorbit_client import BookOrbitClient
        client = BookOrbitClient.__new__(BookOrbitClient)
        for code, expected in ((201, "created"), (409, "conflict"), (400, "conflict"), (500, "failed")):
            client._make_request = lambda *a, _c=code, **k: SimpleNamespace(status_code=_c)
            self.assertEqual(client.create_audiobook_bookmark(1, "u", 5, "t"), expected)
        client._make_request = lambda *a, **k: None
        self.assertEqual(client.create_audiobook_bookmark(1, "u", 5, "t"), "failed")


class TestTitle(unittest.TestCase):
    def test_short_text_kept_and_long_text_cut_at_word_boundary(self):
        self.assertEqual(bookmark_title("A  short\nline"), "📖 A short line")
        long = " ".join(["word"] * 30)
        title = bookmark_title(long)
        self.assertTrue(title.endswith("word…"))
        self.assertLessEqual(len(title), 3 + 60 + 1)


class TestStrictTimeForChar(unittest.TestCase):
    def _service(self, method="lexical", segments=None):
        service = AlignmentService.__new__(AlignmentService)
        service._get_alignment = lambda _book: [{"char": 10, "ts": 2.0}, {"char": 30, "ts": 4.0}]
        service._get_segments = lambda _book: segments
        service.database_service = SimpleNamespace(get_alignment_method=lambda _book: method)
        return service

    def test_strict_rejects_edges_linear_and_gaps_but_default_clamps(self):
        service = self._service()
        self.assertEqual(service.get_time_for_char("b", 20, strict=True), 3.0)
        self.assertIsNone(service.get_time_for_char("b", 5, strict=True))
        self.assertIsNone(service.get_time_for_char("b", 40, strict=True))
        self.assertEqual(service.get_time_for_char("b", 5), 2.0)
        self.assertIsNone(self._service("linear").get_time_for_char("b", 20, strict=True))
        gapped = self._service(segments=[
            {"char_start": 10, "char_end": 15, "ts_start": 2.0, "ts_end": 3.0},
            {"char_start": 25, "char_end": 31, "ts_start": 3.5, "ts_end": 4.0},
        ])
        self.assertIsNone(gapped.get_time_for_char("b", 20, strict=True))

    def test_strict_returns_an_exact_anchor_at_a_segment_edge(self):
        service = self._service(segments=[
            {"char_start": 10, "char_end": 21, "ts_start": 2.0, "ts_end": 3.0},
            {"char_start": 25, "char_end": 31, "ts_start": 3.5, "ts_end": 4.0},
        ])
        service._get_alignment = lambda _book: [{"char": 10, "ts": 2.0}, {"char": 20, "ts": 3.0},
                                                {"char": 30, "ts": 4.0}]
        self.assertEqual(service.get_time_for_char("b", 20, strict=True), 3.0)


if __name__ == "__main__":
    unittest.main()
