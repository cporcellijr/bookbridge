"""Audio bookmark -> ebook highlight: range mapper, sync service, Hardcover filter, migration."""

import shutil
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory

from src.db.database_service import DatabaseService
from src.db.models import Book, State
from src.services.audio_bookmark_sync import AudioBookmarkSync, build_note
from src.services.alignment_service import AlignmentService
from src.services.hardcover_annotation_sync import HardcoverAnnotationSync
from src.utils.bookfusion_offsets import BookFusionOffsetMapper
from src.utils.ebook_utils import EbookParser
from src.utils.sentence_range import sentence_range

ROOT = Path(__file__).resolve().parents[1]
DOC = "b" * 32
KEY = "BOOKORBIT_AUDIO_BOOKMARK_TO_EBOOK"
TARGET = "The café was quiet that evening, and nobody spoke."

CONTAINER = """<?xml version="1.0"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
<rootfiles><rootfile full-path="content.opf" media-type="application/oebps-package+xml"/></rootfiles>
</container>"""
OPF = """<?xml version="1.0" encoding="utf-8"?>
<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="id">
<metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:identifier id="id">x</dc:identifier>
<dc:title>T</dc:title><dc:language>en</dc:language></metadata>
<manifest><item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>
<item id="c2" href="c2.xhtml" media-type="application/xhtml+xml"/></manifest>
<spine><itemref idref="c1"/><itemref idref="c2"/></spine></package>"""


def _xhtml(body: str) -> str:
    return ('<?xml version="1.0" encoding="utf-8"?><html xmlns="http://www.w3.org/1999/xhtml">'
            f"<head><title>t</title></head><body>{body}</body></html>")


def make_epub(path: Path) -> None:
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("mimetype", "application/epub+zip")
        z.writestr("META-INF/container.xml", CONTAINER)
        z.writestr("content.opf", OPF)
        z.writestr("c1.xhtml", _xhtml("<p>Chapter one is short.</p>"))
        z.writestr("c2.xhtml", _xhtml(
            "<p>Intro line here. The <em>café</em> was quiet that evening, and nobody spoke. "
            "Afterwards they left.</p><p>A second paragraph ends the book.</p>"))


class EpubCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        make_epub(Path(self.tmp) / "book.epub")
        self.parser = EbookParser(self.tmp, epub_cache_dir=Path(self.tmp) / "cache")
        self.full_text, self.spine = self.parser.extract_text_and_map(
            self.parser.resolve_book_path("book.epub"))
        self.offset = self.full_text.index("quiet that")


class TestSentenceRange(EpubCase):
    def test_sentence_with_inline_em_and_non_ascii_maps_to_a_real_range(self):
        rng = sentence_range(self.parser, "book.epub", self.offset)
        self.assertIsNotNone(rng)
        self.assertNotEqual(rng["pos0"], rng["pos1"])
        self.assertEqual(rng["chapter_index"], 1)
        self.assertIn("DocFragment[2]", rng["pos0"])
        self.assertIn("DocFragment[2]", rng["pos1"])
        self.assertEqual(rng["text"].replace(" ", ""), TARGET.replace(" ", ""))
        mapper = BookFusionOffsetMapper(1, self.spine[1]["content"])
        start = mapper.xpointer_to_offset(rng["pos0"])
        end = mapper.xpointer_to_offset(rng["pos1"])
        self.assertEqual(mapper.text_between(start, end).replace(" ", ""), TARGET.replace(" ", ""))

    def test_offset_outside_text_returns_none(self):
        self.assertIsNone(sentence_range(self.parser, "book.epub", len(self.full_text) + 50))


class TestBuildNote(unittest.TestCase):
    def test_time_is_appended_when_title_lacks_it(self):
        self.assertEqual(build_note("Chapter 4", None, 6038000), "🎧 Chapter 4 @ 1:40:38")
        self.assertEqual(build_note("Mine", "why", 6038000), "🎧 Mine @ 1:40:38\nwhy")

    def test_time_is_not_duplicated_when_title_already_has_it(self):
        self.assertEqual(build_note("Chapter 4 - 1:40:38", None, 6038000), "🎧 Chapter 4 - 1:40:38")

    def test_half_second_rounds_like_bookorbit_titles(self):
        # Live 2026-12-02: BookOrbit titled a 6204.5 s bookmark "Chapter 4 - 1:43:25".
        self.assertEqual(build_note("Chapter 4 - 1:43:25", None, 6204500), "🎧 Chapter 4 - 1:43:25")


class TestStrictAudioAlignment(unittest.TestCase):
    def _service(self, method="lexical", segments=None):
        service = AlignmentService.__new__(AlignmentService)
        service._get_alignment = lambda _book: [{"char": 10, "ts": 2.0}, {"char": 30, "ts": 4.0}]
        service._get_segments = lambda _book: segments
        service.database_service = SimpleNamespace(get_alignment_method=lambda _book: method)
        return service

    def test_strict_rejects_outside_range_and_synthetic_linear_map(self):
        service = self._service()
        self.assertIsNone(service.get_char_for_time("b", 1.0, strict=True))
        self.assertIsNone(self._service("linear").get_char_for_time("b", 3.0, strict=True))
        self.assertEqual(service.get_char_for_time("b", 1.0), 10)

    def test_strict_rejects_uncovered_segment_gap(self):
        service = self._service(segments=[
            {"char_start": 10, "char_end": 20, "ts_start": 2.0, "ts_end": 3.0},
            {"char_start": 20, "char_end": 30, "ts_start": 4.0, "ts_end": 5.0},
        ])
        self.assertIsNone(service.get_char_for_time("b", 3.5, strict=True))

    def test_strict_rejects_selected_segment_edges_outside_real_anchor_bounds(self):
        service = self._service(segments=[
            {"char_start": 0, "char_end": 40, "ts_start": 1.0, "ts_end": 5.0},
        ])
        self.assertIsNone(service.get_char_for_time("b", 1.0, strict=True))
        self.assertIsNone(service.get_char_for_time("b", 4.5, strict=True))


class FakeClient:
    bookmarks = []
    calls = 0

    def __init__(self, credentials=None):
        pass

    def is_configured(self):
        return True

    def get_audiobook_bookmarks(self, book_id):
        FakeClient.calls += 1
        return FakeClient.bookmarks


class SyncCase(EpubCase):
    def setUp(self):
        super().setUp()
        self.db = DatabaseService(str(Path(self.tmp) / "t.db"))
        self.addCleanup(self.db.db_manager.close)
        self.user = self.db.create_user("reader", "pw", role="admin")
        self.db.save_book(Book(abs_id="b1", abs_title="T", original_ebook_filename="book.epub",
                               kosync_doc_id=DOC, audio_source="BookOrbit", audio_source_id="77",
                               audio_provider_book_id="77"))
        self.db.link_user_book(self.user.id, "b1")
        self.db.set_user_bookorbit_link(self.user.id, "b1", audio_id="77")
        self.db.save_state(State(abs_id="b1", client_name="abs", user_id=self.user.id,
                                 last_updated=time.time(), percentage=0.5))
        # Every fixture book has a real map unless a test says otherwise.
        self.map_methods = {}
        self.db.get_alignment_method = lambda abs_id: self.map_methods.get(abs_id, "ctc")
        self.total = len(self.full_text)
        self.align = SimpleNamespace(
            database_service=SimpleNamespace(get_alignment_total_chars=lambda _id: self.total),
            get_map_terminal_char=lambda _id: None,
            get_char_for_time=lambda _id, _sec, strict=False: self.offset,
        )
        self.sync = AudioBookmarkSync(self.db, self.align, self.parser)
        self.creds = {KEY: "true"}
        FakeClient.bookmarks = [self.bm()]
        FakeClient.calls = 0
        patcher = patch("src.services.audio_bookmark_sync.BookOrbitClient", FakeClient)
        patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    def bm(**kw):
        base = {"id": "bm-1", "positionMs": 6038000, "title": "Chapter 4", "note": None,
                "chapterId": None, "createdAt": "2026-12-01T10:20:30.000Z",
                "updatedAt": "2026-12-01T10:20:30.000Z"}
        base.update(kw)
        return base

    def rows(self, deleted=True):
        return self.db.get_user_annotations_for_book(self.user.id, DOC, include_deleted=deleted)

    def run_sync(self):
        return self.sync.sync_user(self.user.id, self.creds)


class TestAudioBookmarkSync(SyncCase):
    def test_new_bookmark_becomes_one_hub_row_with_active_link(self):
        self.assertTrue(self.run_sync())
        rows = self.rows()
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row.note, "🎧 Chapter 4 @ 1:40:38")
        self.assertEqual(row.source_device, "bookorbit-audio")
        self.assertEqual(row.drawer, "lighten")
        self.assertEqual(row.datetime, "2026-12-01 10:20:30")
        self.assertEqual(row.text.replace(" ", ""), TARGET.replace(" ", ""))
        links = self.db.list_audio_bookmark_links(self.user.id, "bookorbit", "77")
        self.assertEqual([(l["state"], l["remote_bookmark_id"]) for l in links], [("active", "bm-1")])

    def test_title_with_time_keeps_note_without_duplicate(self):
        FakeClient.bookmarks = [self.bm(title="Chapter 4 - 1:40:38")]
        self.run_sync()
        self.assertEqual(self.rows()[0].note, "🎧 Chapter 4 - 1:40:38")

    def test_second_run_changes_nothing(self):
        self.run_sync()
        before = [(r.id, r.version) for r in self.rows()]
        self.assertFalse(self.run_sync())
        self.assertEqual([(r.id, r.version) for r in self.rows()], before)

    def test_title_edit_updates_same_row_and_bumps_version(self):
        self.run_sync()
        initial = self.rows()[0]
        v1, ann_key = initial.version, initial.ann_key
        FakeClient.bookmarks = [self.bm(title="Renamed", note="because")]
        self.assertTrue(self.run_sync())
        rows = self.rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].note, "🎧 Renamed @ 1:40:38\nbecause")
        self.assertEqual(rows[0].version, v1 + 1)
        self.assertEqual(rows[0].ann_key, ann_key)
        self.assertGreater(rows[0].datetime_updated, rows[0].datetime)
        outgoing = self.db.exchange_koreader_annotations(
            self.user.id, "kobo", [{"hash": DOC, "keys": [], "keysComplete": False, "changes": []}])
        delta = outgoing["books"][0]["toApply"]
        sent = delta["edit"] or delta["add"]
        self.assertEqual(sent[0]["datetimeUpdated"], rows[0].datetime_updated)

    def test_note_only_update_stamps_new_datetime_updated(self):
        self.run_sync()
        before = self.rows()[0]
        FakeClient.bookmarks = [self.bm(note="updated note")]
        self.assertTrue(self.run_sync())
        after = self.rows()[0]
        self.assertEqual(after.ann_key, before.ann_key)
        self.assertEqual(after.note, "🎧 Chapter 4 @ 1:40:38\nupdated note")
        self.assertGreater(after.datetime_updated, after.datetime)
        delta = self.db.exchange_koreader_annotations(
            self.user.id, "kobo", [{"hash": DOC, "keys": [], "keysComplete": False, "changes": []}])
        to_apply = delta["books"][0]["toApply"]
        sent = to_apply["edit"] or to_apply["add"]
        self.assertEqual(sent[0]["datetimeUpdated"], after.datetime_updated)

    def test_bookmark_gone_from_successful_list_tombstones_row(self):
        self.run_sync()
        v1 = self.rows()[0].version
        FakeClient.bookmarks = []
        self.assertTrue(self.run_sync())
        row = self.rows()[0]
        self.assertTrue(row.deleted)
        self.assertEqual(row.version, v1 + 1)
        self.assertEqual(self.db.list_audio_bookmark_links(self.user.id, "bookorbit", "77")[0]["state"], "retired")

    def test_failed_list_changes_nothing(self):
        self.run_sync()
        before = [(r.id, r.version, r.deleted) for r in self.rows()]
        FakeClient.bookmarks = None
        self.assertFalse(self.run_sync())
        self.assertEqual([(r.id, r.version, r.deleted) for r in self.rows()], before)
        self.assertEqual(self.db.list_audio_bookmark_links(self.user.id, "bookorbit", "77")[0]["state"], "active")

    def test_malformed_snapshot_does_not_delete_bookmarks(self):
        self.run_sync()
        before = [(r.id, r.version, r.deleted) for r in self.rows()]
        FakeClient.bookmarks = [{"title": "missing id"}]
        self.assertFalse(self.run_sync())
        self.assertEqual([(r.id, r.version, r.deleted) for r in self.rows()], before)

    def test_invalid_remote_position_is_skipped(self):
        for position in (-1, 1.5, "bad"):
            with self.subTest(position=position):
                FakeClient.bookmarks = [self.bm(positionMs=position)]
                self.assertFalse(self.run_sync())
                self.assertEqual(self.rows(), [])

    def test_disappeared_hub_row_and_remote_bookmark_dismisses_not_retires(self):
        self.run_sync()
        link = self.db.list_audio_bookmark_links(self.user.id, "bookorbit", "77")[0]
        with self.db.get_session() as session:
            from src.db.models import KoreaderAnnotation
            session.query(KoreaderAnnotation).filter_by(ann_key=link["ann_key"]).delete()
            session.commit()
        FakeClient.bookmarks = []
        self.run_sync()
        self.assertEqual(self.db.list_audio_bookmark_links(self.user.id, "bookorbit", "77")[0]["state"], "dismissed")

    def test_reappearing_retired_uuid_reuses_link_and_preserves_old_tombstone(self):
        self.run_sync()
        old = self.rows()[0]
        FakeClient.bookmarks = []
        self.run_sync()
        FakeClient.bookmarks = [self.bm()]
        self.run_sync()
        rows = self.rows()
        links = self.db.list_audio_bookmark_links(self.user.id, "bookorbit", "77")
        self.assertEqual(len(links), 1)
        self.assertEqual(links[0]["state"], "active")
        self.assertEqual(len(rows), 2)
        self.assertTrue(next(r for r in rows if r.id == old.id).deleted)
        self.assertFalse(next(r for r in rows if r.id != old.id).deleted)

    def test_highlight_deleted_on_device_is_dismissed_and_not_recreated(self):
        self.run_sync()
        link = self.db.list_audio_bookmark_links(self.user.id, "bookorbit", "77")[0]
        with self.db.get_session() as session:
            from src.db.models import KoreaderAnnotation
            row = session.query(KoreaderAnnotation).filter_by(ann_key=link["ann_key"]).one()
            row.deleted = True
            session.commit()
        self.run_sync()
        self.assertEqual(self.db.list_audio_bookmark_links(self.user.id, "bookorbit", "77")[0]["state"], "dismissed")
        self.run_sync()
        self.assertEqual(len(self.rows()), 1)
        self.assertTrue(self.rows()[0].deleted)

    def test_setting_off_makes_no_calls(self):
        for value in ("false", ""):
            self.assertFalse(self.sync.sync_user(self.user.id, {KEY: value}))
        self.assertEqual(FakeClient.calls, 0)
        self.assertEqual(self.rows(), [])

    def test_true_spelling_creates_the_highlight(self):
        self.assertTrue(self.sync.sync_user(self.user.id, {KEY: "true"}))
        self.assertEqual(len(self.rows()), 1)

    def test_on_spelling_creates_the_highlight(self):
        self.assertTrue(self.sync.sync_user(self.user.id, {KEY: "on"}))
        self.assertEqual(len(self.rows()), 1)

    def test_map_that_does_not_fit_is_skipped_without_a_row(self):
        self.total = len(self.full_text) + 5000
        self.assertFalse(self.run_sync())
        self.assertEqual(self.rows(), [])
        self.assertEqual(self.db.list_audio_bookmark_links(self.user.id, "bookorbit", "77"), [])

    def test_colliding_key_moves_datetime_forward(self):
        self.run_sync()
        FakeClient.bookmarks = [self.bm(), self.bm(id="bm-2")]
        self.run_sync()
        stamps = sorted(r.datetime for r in self.rows())
        self.assertEqual(stamps, ["2026-12-01 10:20:30", "2026-12-01 10:20:31"])

    def test_same_timestamp_different_positions_get_distinct_device_datetimes(self):
        self.run_sync()
        second_offset = self.full_text.index("Afterwards")
        self.align.get_char_for_time = lambda _id, _sec, strict=False: second_offset
        FakeClient.bookmarks = [self.bm(), self.bm(id="bm-2", positionMs=6040000)]
        self.run_sync()
        rows = self.rows()
        self.assertEqual(len(rows), 2)
        self.assertEqual(len({r.datetime for r in rows}), 2)
        self.assertNotEqual(rows[0].pos0, rows[1].pos0)

    def test_candidate_cap_uses_latest_claimed_book_activity_and_provider_identity(self):
        now = time.time()
        ids = []
        for index in range(31):
            abs_id = f"candidate-{index:02d}"
            ids.append(abs_id)
            self.db.save_book(Book(
                abs_id=abs_id, abs_title=abs_id, original_ebook_filename="book.epub",
                kosync_doc_id=f"{index:032x}", audio_source="BookOrbit",
                audio_source_id=str(100 + index), audio_provider_book_id=str(100 + index)))
            self.db.link_user_book(self.user.id, abs_id)
            self.db.set_user_bookorbit_link(self.user.id, abs_id, audio_id=str(100 + index))
            self.db.save_state(State(abs_id=abs_id, client_name="one", user_id=self.user.id,
                                     last_updated=now + index, percentage=0.1))
            if index == 30:
                self.db.save_state(State(abs_id=abs_id, client_name="two", user_id=self.user.id,
                                         last_updated=now + 100, percentage=0.2))
        candidates = self.sync._candidate_books(self.user.id)
        candidate_ids = [book.abs_id for book, _ in candidates]
        self.assertEqual(len(candidates), 30)
        self.assertNotIn("candidate-00", candidate_ids)
        self.assertIn("candidate-30", candidate_ids)
        self.assertEqual(candidate_ids[0], "candidate-30")

    def test_per_user_bookorbit_link_on_abs_source_is_not_candidate(self):
        wrong = self.db.get_book("b1")
        wrong.audio_source = "ABS"
        self.db.save_book(wrong)
        candidates = self.sync._candidate_books(self.user.id)
        self.assertNotIn("b1", [book.abs_id for book, _ in candidates])


class TestHardcoverSkipsAudioBookmarks(SyncCase):
    def test_listening_bookmark_is_not_exported_as_a_quote(self):
        self.run_sync()
        self.db.exchange_koreader_annotations(
            user_id=self.user.id, device_key="kobo",
            books=[{"hash": DOC, "keys": [], "keysComplete": False, "changes": [{
                "datetime": "2026-12-01 09:00:00", "drawer": "lighten", "posFormat": "xpointer",
                "pos0": "/body/DocFragment[2]/p[2]/text().0", "pos1": "/body/DocFragment[2]/p[2]/text().5",
                "text": "A chosen quote"}]}])
        sent = []
        client = MagicMock()
        client.get_user_book_summary.return_value = (9, "")
        client.update_private_notes.side_effect = lambda _id, text: sent.append(text) or True
        sync = HardcoverAnnotationSync(self.db)
        book = self.db.get_book("b1")
        with patch.object(sync, "_hardcover_details", return_value=SimpleNamespace(hardcover_book_id=1)):
            self.assertTrue(sync._sync_book(self.user.id, client, book))
        self.assertIn("A chosen quote", sent[0])
        self.assertNotIn("quiet that evening", sent[0])


@pytest.mark.real_database_migrations
class TestAudioBookmarkMigration(unittest.TestCase):
    def test_fresh_base_to_head_creates_link_table(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "m.db"
            cfg = Config(str(ROOT / "alembic.ini"))
            cfg.set_main_option("script_location", str(ROOT / "alembic"))
            cfg.set_main_option("sqlalchemy.url", f"sqlite:///{path.as_posix()}")
            self.assertEqual(ScriptDirectory.from_config(cfg).get_heads(), ["c3f8a1d5e7b2"])
            command.upgrade(cfg, "head")
            engine = sa.create_engine(f"sqlite:///{path.as_posix()}")
            try:
                cols = {c["name"] for c in sa.inspect(engine).get_columns("audio_bookmark_links")}
                observed = {c["name"]: c for c in sa.inspect(engine).get_columns(
                    "koreader_annotation_device_state")}
                self.assertIn("key_observed", observed)
                self.assertFalse(observed["key_observed"]["nullable"])
                self.assertIn("audio_bookmark_links", sa.inspect(engine).get_table_names())
            finally:
                engine.dispose()
            self.assertTrue({"user_id", "provider", "direction", "remote_bookmark_id", "state", "ann_key"} <= cols)
            command.downgrade(cfg, "e5b9c3a7d1f8")
            engine = sa.create_engine(f"sqlite:///{path.as_posix()}")
            try:
                self.assertNotIn("audio_bookmark_links", sa.inspect(engine).get_table_names())
                old_state_cols = {c["name"] for c in sa.inspect(engine).get_columns(
                    "koreader_annotation_device_state")}
                self.assertNotIn("key_observed", old_state_cols)
            finally:
                engine.dispose()
            command.upgrade(cfg, "head")
