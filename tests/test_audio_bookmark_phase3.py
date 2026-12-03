"""Audio bookmarks phase 3: Grimmory audiobook bookmarks in both directions (track-aware)."""

import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from src.db.models import Book, KoreaderAnnotation, State
from src.services.audio_bookmark_sync import grimmory_absolute_ms, grimmory_track_position, grimmory_tracks
from src.services.highlight_audio_bookmark_sync import bookmark_title, remote_note
from src.utils.audio_bookmark_sources import GRIMMORY_AUDIO_SOURCE
from tests.test_audio_bookmark_phase2 import ABS_DOC, FakeABS, Phase2Case, REV_KEY

GR_DOC = "e" * 32
GR_KEY = "BOOKLORE_AUDIO_BOOKMARK_TO_EBOOK"
TWO_TRACKS = {"folderBased": True, "tracks": [{"index": 0, "durationMs": 60000},
                                              {"index": 1, "durationMs": 60000}]}
GAP_TRACKS = {"folderBased": True, "tracks": [{"index": 0, "durationMs": 60000}, {"index": 1},
                                              {"index": 2, "durationMs": 60000, "cumulativeStartMs": 60000}]}


class FakeGR:
    bookmarks = []
    info = TWO_TRACKS
    created = []
    updated = []
    deleted = []
    create_result = "created"
    next_id = 900
    configured = True
    info_calls = 0

    def __init__(self, credentials=None):
        pass

    def is_configured(self):
        return FakeGR.configured

    def get_audiobook_bookmarks(self, book_id):
        return FakeGR.bookmarks

    def get_audiobook_info(self, book_id):
        FakeGR.info_calls += 1
        return FakeGR.info

    def create_audiobook_bookmark(self, book_id, position_ms, track_index, title):
        FakeGR.created.append((book_id, position_ms, track_index, title))
        if FakeGR.create_result != "created":
            return FakeGR.create_result, None
        FakeGR.next_id += 1
        return "created", str(FakeGR.next_id)

    def update_bookmark(self, bookmark_id, title, notes):
        FakeGR.updated.append((bookmark_id, title, notes))
        return True

    def delete_bookmark(self, bookmark_id):
        FakeGR.deleted.append(bookmark_id)
        return True


class GrimmoryCase(Phase2Case):
    def setUp(self):
        super().setUp()
        self.db.save_book(Book(abs_id="gr-1", abs_title="G", original_ebook_filename="book.epub",
                               kosync_doc_id=GR_DOC, audio_source="BookLore", audio_source_id="55",
                               audio_provider_book_id="55"))
        self.db.link_user_book(self.user.id, "gr-1")
        self.db.save_state(State(abs_id="gr-1", client_name="abs", user_id=self.user.id,
                                 last_updated=time.time(), percentage=0.5))
        self.seconds_seen = []
        self.align.get_char_for_time = lambda _id, sec, strict=False: (
            self.seconds_seen.append((_id, sec)), self.offset)[1]
        for target in ("src.services.audio_bookmark_sync", "src.services.highlight_audio_bookmark_sync"):
            patcher = patch(f"{target}.BookloreClient", FakeGR)
            patcher.start()
            self.addCleanup(patcher.stop)
        FakeGR.bookmarks, FakeGR.info, FakeGR.create_result, FakeGR.next_id = [], TWO_TRACKS, "created", 900
        FakeGR.configured, FakeGR.info_calls = True, 0
        FakeGR.created, FakeGR.updated, FakeGR.deleted = [], [], []

    @staticmethod
    def gr_bm(**kw):
        base = {"id": 9, "bookId": 55, "positionMs": 5000, "trackIndex": 1, "title": "Chapter 2",
                "notes": None, "createdAt": "2026-12-01T10:00:00"}
        base.update(kw)
        return base

    def run_fwd(self, creds=None):
        return self.sync.sync_grimmory_user(self.user.id, creds or {GR_KEY: "true"})

    def gr_links(self, direction):
        return self.links("booklore", "55", direction)


class TestGrimmoryForward(GrimmoryCase):
    def test_folder_track_bookmark_maps_to_whole_book_time_and_links(self):
        FakeGR.bookmarks = [self.gr_bm(notes="my note")]
        self.assertTrue(self.run_fwd())
        self.assertEqual(self.seconds_seen, [("gr-1", 65.0)])
        rows = self.hub(GR_DOC)
        self.assertEqual([r.source_device for r in rows], [GRIMMORY_AUDIO_SOURCE])
        self.assertIn("my note", rows[0].note)
        self.assertEqual(self.gr_links("audio_to_ebook")[0]["remote_bookmark_id"], "9")

    def test_single_file_bookmark_uses_whole_file_time(self):
        FakeGR.bookmarks = [self.gr_bm(positionMs=7000, trackIndex=None)]
        self.run_fwd()
        self.assertEqual(self.seconds_seen, [("gr-1", 7.0)])

    def test_unknown_track_layout_defers_without_retiring(self):
        FakeGR.bookmarks = [self.gr_bm()]
        self.run_fwd()
        FakeGR.info = None
        self.run_fwd()
        self.assertEqual(self.gr_links("audio_to_ebook")[0]["state"], "active")
        self.assertFalse(any(r.deleted for r in self.hub(GR_DOC)))

    def test_rename_updates_and_removal_retires(self):
        FakeGR.bookmarks = [self.gr_bm()]
        self.run_fwd()
        FakeGR.bookmarks = [self.gr_bm(title="Renamed")]
        self.run_fwd()
        self.assertIn("Renamed", self.hub(GR_DOC)[0].note)
        FakeGR.bookmarks = []
        self.run_fwd()
        self.assertEqual(self.gr_links("audio_to_ebook")[0]["state"], "retired")

    def test_failed_list_changes_nothing(self):
        FakeGR.bookmarks = [self.gr_bm()]
        self.run_fwd()
        FakeGR.bookmarks = None
        self.assertFalse(self.run_fwd())
        self.assertEqual(self.gr_links("audio_to_ebook")[0]["state"], "active")

    def test_layout_with_an_unreadable_track_is_not_trusted(self):
        FakeGR.info = GAP_TRACKS
        FakeGR.bookmarks = [self.gr_bm(trackIndex=2)]
        self.run_fwd()
        self.assertEqual(self.seconds_seen, [])
        self.assertEqual(self.hub(GR_DOC), [])

    def test_offset_past_its_track_is_not_mapped(self):
        FakeGR.bookmarks = [self.gr_bm(positionMs=60000, trackIndex=0)]
        self.run_fwd()
        self.assertEqual(self.hub(GR_DOC), [])

    def test_copied_bookmark_renamed_with_our_marker_keeps_its_highlight(self):
        FakeGR.bookmarks = [self.gr_bm()]
        self.run_fwd()
        FakeGR.bookmarks = [self.gr_bm(title="📖 Chapter 2")]
        self.run_fwd()
        self.assertEqual(self.gr_links("audio_to_ebook")[0]["state"], "active")
        self.assertIn("📖 Chapter 2", self.hub(GR_DOC)[0].note)

    def test_unlinked_bookmark_with_our_marker_is_not_imported(self):
        FakeGR.bookmarks = [self.gr_bm(title="📖 Some sentence")]
        self.run_fwd()
        self.assertEqual(self.hub(GR_DOC), [])

    def test_setting_off_makes_no_rows(self):
        FakeGR.bookmarks = [self.gr_bm()]
        self.assertFalse(self.run_fwd({GR_KEY: "false"}))
        self.assertEqual(self.hub(GR_DOC), [])


class TestGrimmoryReverse(GrimmoryCase):
    def test_highlight_becomes_bookmark_on_the_right_track_with_note(self):
        self.add_highlight(GR_DOC, note="why it matters")
        self.assertTrue(self.run_rev())
        row = self.reader_rows(GR_DOC)[0]
        self.assertEqual(FakeGR.created, [("55", 40400, 1, bookmark_title(row.text))])
        self.assertEqual(FakeGR.updated, [("901", bookmark_title(row.text), "why it matters")])
        link = self.gr_links("ebook_to_audio")[0]
        self.assertEqual((link["remote_bookmark_id"], link["note"]), ("901", "why it matters"))

    def test_single_file_book_posts_whole_file_ms_without_track(self):
        FakeGR.info = {"folderBased": False}
        self.add_highlight(GR_DOC)
        self.run_rev()
        self.assertEqual(FakeGR.created[0][1:3], (100400, None))

    def test_position_past_the_last_track_is_skipped(self):
        FakeGR.info = {"folderBased": True, "tracks": [{"index": 0, "durationMs": 60000}]}
        self.add_highlight(GR_DOC)
        self.assertFalse(self.run_rev())
        self.assertEqual(FakeGR.created, [])

    def test_conflict_makes_no_link(self):
        FakeGR.create_result = "conflict"
        self.add_highlight(GR_DOC)
        self.assertFalse(self.run_rev())
        self.assertEqual(self.gr_links("ebook_to_audio"), [])

    def test_nearby_bookmark_with_our_title_is_never_claimed(self):
        self.add_highlight(GR_DOC)
        title = bookmark_title(self.reader_rows(GR_DOC)[0].text)
        FakeGR.bookmarks = [self.gr_bm(id=77, positionMs=41000, trackIndex=1, title=title)]
        FakeGR.create_result = "conflict"  # Grimmory's 5 s rule
        self.run_rev()
        self.assertEqual(len(FakeGR.created), 1)
        self.assertEqual(self.gr_links("ebook_to_audio"), [])

    def test_layout_with_an_unreadable_track_skips_export(self):
        FakeGR.info = GAP_TRACKS
        self.seconds = 90.0
        self.add_highlight(GR_DOC)
        self.assertFalse(self.run_rev())
        self.assertEqual(FakeGR.created, [])

    def test_empty_info_is_not_taken_for_a_single_file(self):
        FakeGR.info = {}
        self.add_highlight(GR_DOC)
        self.run_rev()
        self.assertEqual(FakeGR.created, [])

    def test_track_layout_is_read_once_per_book(self):
        self.add_highlight(GR_DOC, when="2026-12-01 09:00:00")
        self.add_highlight(GR_DOC, when="2026-12-01 09:05:00")
        self.run_rev()
        self.assertEqual((len(FakeGR.created), FakeGR.info_calls), (2, 1))

    def test_disabled_grimmory_books_take_no_slot_from_other_services(self):
        FakeGR.configured = False
        for abs_id, ahead in (("gr-1", 600), ("item-1", 300)):
            self.db.save_state(State(abs_id=abs_id, client_name="abs", user_id=self.user.id,
                                     last_updated=time.time() + ahead, percentage=0.5))
        self.add_highlight(ABS_DOC)
        with patch("src.services.audio_bookmark_sync._MAX_BOOKS_PER_CYCLE", 1):
            self.run_rev()
        self.assertEqual(len(FakeABS.created), 1)

    def test_note_edit_updates_and_deletion_deletes(self):
        self.add_highlight(GR_DOC)
        self.run_rev()
        title = FakeGR.created[0][3]
        FakeGR.bookmarks = [self.gr_bm(id=901, positionMs=40400, trackIndex=1, title=title)]
        with self.db.get_session() as session:
            session.query(KoreaderAnnotation).filter_by(md5=GR_DOC).one().note = "added later"
            session.commit()
        self.run_rev()
        self.assertEqual(FakeGR.updated[-1], ("901", title, "added later"))
        with self.db.get_session() as session:
            session.query(KoreaderAnnotation).filter_by(md5=GR_DOC).one().deleted = True
            session.commit()
        self.run_rev()
        self.assertEqual(FakeGR.deleted, ["901"])
        self.assertEqual(self.gr_links("ebook_to_audio")[0]["state"], "retired")

    def test_bookmark_renamed_in_player_is_still_deleted_with_its_highlight(self):
        self.add_highlight(GR_DOC)
        self.run_rev()
        FakeGR.bookmarks = [self.gr_bm(id=901, positionMs=40400, title="Renamed by reader")]
        with self.db.get_session() as session:
            session.query(KoreaderAnnotation).filter_by(md5=GR_DOC).one().deleted = True
            session.commit()
        self.run_rev()
        self.assertEqual(FakeGR.deleted, ["901"])

    def test_bookmark_removed_in_player_is_dismissed_not_recreated(self):
        self.add_highlight(GR_DOC)
        self.run_rev()
        FakeGR.bookmarks = []
        self.run_rev()
        self.run_rev()
        self.assertEqual(len(FakeGR.created), 1)
        self.assertEqual(self.gr_links("ebook_to_audio")[0]["state"], "dismissed")

    def test_reverse_created_bookmark_is_never_imported_forward(self):
        self.add_highlight(GR_DOC)
        self.run_rev()
        FakeGR.bookmarks = [self.gr_bm(id=901, positionMs=40400, title=FakeGR.created[0][3])]
        self.run_fwd()
        self.assertEqual(len(self.hub(GR_DOC)), 1)
        self.assertEqual(self.gr_links("audio_to_ebook"), [])


class TestGrimmoryPositions(unittest.TestCase):
    def test_absolute_and_track_positions_round_trip(self):
        tracks = grimmory_tracks(TWO_TRACKS)
        self.assertEqual(tracks, [(0, 60000), (60000, 60000)])
        self.assertEqual(grimmory_absolute_ms({"positionMs": 5000, "trackIndex": 1}, tracks), 65000)
        self.assertIsNone(grimmory_absolute_ms({"positionMs": 5000, "trackIndex": 3}, tracks))
        self.assertIsNone(grimmory_absolute_ms({"positionMs": -1, "trackIndex": None}, tracks))
        self.assertIsNone(grimmory_absolute_ms({"positionMs": "1000.5", "trackIndex": None}, tracks))
        self.assertEqual(grimmory_track_position(65000, TWO_TRACKS), (5000, 1))
        self.assertEqual(grimmory_track_position(65000, {"folderBased": False}), (65000, None))
        self.assertIsNone(grimmory_track_position(65000, None))
        self.assertIsNone(grimmory_track_position(65000, {}))
        self.assertIsNone(grimmory_tracks(GAP_TRACKS))

    def test_grimmory_note_fits_its_utf16_limit(self):
        note = remote_note("booklore", "😀" * 1001)
        self.assertEqual(len(note.encode("utf-16-le")) // 2, 2000)
        self.assertEqual(remote_note("booklore", "x" * 1999 + "😀"), "x" * 1999)
        self.assertIsNone(remote_note("abs", "a note"))


class TestGrimmoryClient(unittest.TestCase):
    def _client(self, code, body=None):
        from src.api.booklore_client import BookloreClient
        client = BookloreClient.__new__(BookloreClient)
        client._make_request = lambda *a, **k: SimpleNamespace(status_code=code, json=lambda: body, text="")
        return client

    def test_list_keeps_audio_marks_and_rejects_malformed_ones(self):
        audio = {"id": 1, "positionMs": 5, "trackIndex": None}
        epub = {"id": 2, "cfi": "epubcfi(/6/2)", "positionMs": None}
        self.assertEqual(self._client(200, [audio, epub]).get_audiobook_bookmarks(55), [audio])
        self.assertIsNone(self._client(200, [audio, {"positionMs": 5}]).get_audiobook_bookmarks(55))
        self.assertIsNone(self._client(200, [audio, None]).get_audiobook_bookmarks(55))
        self.assertIsNone(self._client(200, [audio, {"id": 3, "trackIndex": 1}]).get_audiobook_bookmarks(55))
        self.assertIsNone(self._client(200, [{"id": 3, "positionMs": "1000.5"}]).get_audiobook_bookmarks(55))
        self.assertIsNone(self._client(500).get_audiobook_bookmarks(55))

    def test_create_maps_status_codes(self):
        self.assertEqual(self._client(200, {"id": 7}).create_audiobook_bookmark(55, 1, None, "t"), ("created", "7"))
        self.assertEqual(self._client(409).create_audiobook_bookmark(55, 1, None, "t"), ("conflict", None))
        self.assertEqual(self._client(500).create_audiobook_bookmark(55, 1, None, "t"), ("failed", None))


if __name__ == "__main__":
    unittest.main()
