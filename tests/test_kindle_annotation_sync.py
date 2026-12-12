"""Phase 9.1: inclusive Kindle ranges, safe EPUB placement and hub pull semantics."""

import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from alembic import command
from alembic.config import Config
import sqlalchemy as sa

from src.api.kindle_client import KindleError, KindleRateLimited
from src.db.database_service import DatabaseService
from src.db.models import Book, KoreaderAnnotation, KosyncDocument
from src.services.kindle_annotation_sync import (
    KindleAnnotationSync, SPOKE_KEY, _EpubPassages, _normalized, mobi_span, mobi_byte_range, pair_records,
)
from src.sync_clients import kindle_sync_client
from src.utils.mobi_text import plain_text_map
from src.utils.bookfusion_offsets import BookFusionOffsetMapper
from tests.test_audio_bookmark_sync import DOC, EpubCase, TARGET

SERIAL = "ab" * 16
PDOC = "D" * 32
STAMP = "2026-12-09 13:31:28.0"
KEY = "KINDLE_ANNOTATION_SYNC"
COPY_DOC = "a" * 32


def record(kind: str, remote_id: str, begin: int, end: int, **kwargs) -> dict:
    return dict(type="kindle." + kind, annotationId=remote_id,
                startPosition=str(begin), endPosition=str(end),
                creationTime=STAMP, lastModificationTime=STAMP, **kwargs)


def document(markup: bytes) -> tuple:
    return (markup, *plain_text_map(markup))


def passages(*chapters: str) -> _EpubPassages:
    return _EpubPassages([{"spine_index": i + 1, "content": f"<html><body>{text}</body></html>"}
                          for i, text in enumerate(chapters)])


class TestKindlePlacement(unittest.TestCase):
    def test_pinned_144365_144500_end_inclusive(self):
        # Synthetic markup reproduces the owner's pinned byte coordinates; no
        # personal document or credential is required to exercise the boundary.
        sentence = "In varied places, then, and you’re not networked, and you can’t communicate long-distance— Right? You can’t?"
        selection = sentence.replace("varied", '<span id="a">varied</span>').encode()
        self.assertEqual(len(selection), 136)
        prefix = b"<html><head>" + b"x" * (144365 - len(b"<html><head></head><body><p>")) + b"</head><body><p>"
        doc = document(prefix + selection + b" Afterwards.</p></body></html>")
        bounds = mobi_span(doc, 144365, 144500)
        self.assertIsNotNone(bounds)
        self.assertEqual(doc[1][slice(*bounds)], sentence)
        ep = passages("<p>" + sentence.replace("’", "'").replace("—", "-") + " Afterwards.</p>")
        self.assertIsNotNone(ep.locate(doc[1], *bounds))

    def test_inclusive_utf8_and_entity_ends(self):
        doc = document("<p>A café &amp; more</p>".encode())
        for selection, expected in ((b"caf\xc3\xa9", "café"), (b"&amp;", "&")):
            begin = doc[0].index(selection)
            bounds = mobi_span(doc, begin, begin + len(selection) - 1)
            self.assertEqual(doc[1][slice(*bounds)], expected)
            self.assertIsNone(mobi_span(doc, begin, begin + len(selection) - 2))

    def test_inverse_byte_placement_includes_utf8_and_entity_last_character(self):
        doc = document("<p>The selected café &amp; more</p>".encode())
        ep = passages("<p>The selected café &amp; more</p>")
        for quote, raw_end in (("The selected café", "é".encode()),
                               ("The selected café &", b"&amp;")):
            start = doc[1].index(quote)
            stop = start + len(quote)
            entry = ep.locate(doc[1], start, stop)
            begin, end, anchor = ep.to_mobi(entry, doc, _normalized(doc[1]))
            self.assertEqual(mobi_span(doc, begin, end), (start, stop))
            self.assertEqual(doc[0][anchor:end + 1], raw_end)
            self.assertEqual(mobi_byte_range(doc, start, stop), (begin, end, anchor))

    def test_invalid_and_partial_ranges_never_approximate(self):
        doc = document("<p>é</p>".encode())
        self.assertIsNone(mobi_span(doc, 4, 4))  # continuation byte
        self.assertIsNone(mobi_span(doc, 3, 999))
        self.assertIsNone(mobi_span(doc, 3, 5))  # includes the opening byte of the next tag

    def test_repeat_uses_context_before_position(self):
        repeated = "the repeated sentence"
        a = "A very different beginning " + repeated + " with other words afterwards."
        b = "The correct surrounding words " + repeated + " with the right ending."
        ep = passages("<p>" + a + "</p>", "<p>" + b + "</p>")
        start = b.index(repeated)
        result = ep.locate(b, start, start + len(repeated))
        self.assertIn("DocFragment[2]", result["pos0"])

    def test_equal_context_uses_percentage_hint_or_skips_tie(self):
        repeat = "A" * 45 + " the repeated sentence " + "B" * 45
        text = repeat + " " + "filler " * 50 + repeat
        ep = passages("<p>" + text + "</p>")
        start = text.rindex("the repeated sentence")
        result = ep.locate(text, start, start + len("the repeated sentence"))
        self.assertTrue(result["pos0"].endswith("." + str(start)))
        # An unrelated book with identical context but a hint far from either
        # occurrence is not a safe projection.
        shifted = "x" * 2000 + repeat + "x" * 2000
        start = shifted.index("the repeated sentence")
        self.assertIsNone(ep.locate(shifted, start, start + len("the repeated sentence")))

    def test_adjacent_blocks_map_but_cross_chapter_highlight_does_not(self):
        ep = passages("<p>First paragraph.</p><p>Second paragraph.</p>")
        text = "First paragraph. Second paragraph."
        self.assertIsNotNone(ep.locate(text, 0, len(text)))
        split = passages("<p>First paragraph.</p>", "<p>Second paragraph.</p>")
        self.assertIsNone(split.locate(text, 0, len(text)))

    def test_notes_pair_only_on_unique_end_and_bookmarks_are_ignored(self):
        h = record("highlight", "highlight-A", 10, 20)
        n = record("note", "note-B", 20, 20, text="A note. ")
        standalone = record("note", "note-C", 21, 21, text="Other note ")
        pairs = pair_records([h, n, standalone, record("bookmark", "page", 5, 5)])
        self.assertEqual(pairs, {"highlight-A": (h, n), "note:note-C": (standalone, standalone)})
        ambiguous = record("highlight", "highlight-D", 12, 20)
        self.assertEqual(pair_records([h, n, ambiguous])["highlight-A"], (h, None))
        self.assertIn("note:note-B", pair_records([h, n, ambiguous]))

    def test_duplicate_or_malformed_ids_refuse_snapshot(self):
        with self.assertRaises(KindleError):
            pair_records([record("highlight", "same", 1, 2), record("note", "same", 2, 2, text="x")])
        with self.assertRaises(KindleError):
            pair_records([record("highlight", "x", 20, 10)])


class TestKindlePull(EpubCase):
    def setUp(self):
        super().setUp()
        env = patch.dict(os.environ, {"KINDLE_ENABLED": "true", "DATA_DIR": self.tmp})
        env.start()
        self.addCleanup(env.stop)
        self.db = DatabaseService(str(Path(self.tmp) / "test.db"))
        self.addCleanup(self.db.db_manager.close)
        self.user = self.db.create_user("reader", "pw", role="admin")
        self.db.save_book(Book(abs_id="book", abs_title="T", original_ebook_filename="book.epub",
                               kosync_doc_id=DOC))
        self.db.link_user_book(self.user.id, "book")
        self.db.set_user_credentials(self.user.id, {
            "KINDLE_ENABLED": "true", KEY: "true", "KINDLE_ADP_TOKEN": "{enc:fake}",
            "KINDLE_DEVICE_KEY": "fake", "KINDLE_DEVICE_SERIAL": SERIAL,
        })
        self.db.save_kindle_link(self.user.id, PDOC, "book", SERIAL, "linked")
        self.spoke = KindleAnnotationSync(self.db, self.parser)
        self.doc = document(("<html><body><p>Chapter one is short.</p><p>Intro line here. "
                             "The <em>café</em> was quiet that evening, and nobody spoke. "
                             "Afterwards they left.</p><p>A second paragraph ends the book.</p></body></html>").encode())
        self.start = self.doc[1].index(TARGET)
        self.stop = self.start + len(TARGET)
        self.begin = self.doc[2][self.start]
        self.end = self.doc[2][self.stop - 1]
        self.highlight = record("highlight", "a2bb-uuid", self.begin, self.end, metadata={"mchl_color": "pink"})
        self.note = record("note", "a1d3-note", self.end, self.end, text="Test note. ")
        client = patch("src.services.kindle_annotation_sync.KindleClient")
        self.client_type = client.start()
        self.addCleanup(client.stop)
        self.client = self.client_type.return_value
        map_patch = patch.object(self.spoke, "_document", return_value=self.doc)
        self.map = map_patch.start()
        self.addCleanup(map_patch.stop)
        cooldown = patch.object(kindle_sync_client, "_throttled_until", {})
        cooldown.start()
        self.addCleanup(cooldown.stop)
        self.snapshot(self.highlight, self.note)

    def snapshot(self, *records):
        self.client.get_annotation_records.return_value = {"guid": "guid", "records": list(records)}

    def rows(self, deleted=False):
        return self.db.get_user_annotations_for_book(self.user.id, DOC, include_deleted=deleted)

    def run_spoke(self):
        return self.spoke.sync_user(self.user.id, self.db.get_user_credentials(self.user.id))

    def test_pull_add_note_color_exact_xpointers_and_ack_without_echo(self):
        self.assertTrue(self.run_spoke())
        row, = self.rows()
        self.assertEqual((row.kindle_annotation_id, row.kindle_note_id, row.kindle_binding),
                         ("a2bb-uuid", "a1d3-note", SERIAL + ":" + PDOC))
        self.assertEqual((row.text, row.note, row.color, row.source_device), (TARGET, "Test note.", "pink", SPOKE_KEY))
        mapper = BookFusionOffsetMapper(1, self.spine[1]["content"])
        self.assertEqual(mapper.text_between(mapper.xpointer_to_offset(row.pos0), mapper.xpointer_to_offset(row.pos1)), TARGET)
        self.assertEqual(self.db.get_annotation_spoke_state(self.user.id, DOC, SPOKE_KEY,
                         server_id_field="kindle_annotation_id", version_field="kindle_version")["changes"], [])
        self.assertFalse(self.run_spoke())
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(self.map.call_count, 1)
        self.client._signed.assert_not_called()
        self.client.write_annotations.assert_not_called()

    def test_note_added_removed_and_edited_without_highlight_timestamp_change(self):
        self.snapshot(self.highlight)
        self.assertTrue(self.run_spoke())
        first, = self.rows()
        self.snapshot(self.highlight, self.note)
        self.assertTrue(self.run_spoke())
        edited = {**self.note, "text": "Edited ", "lastModificationTime": "2026-12-09 13:33:28.0"}
        self.snapshot(self.highlight, edited)
        self.assertTrue(self.run_spoke())
        row, = self.rows()
        self.assertEqual((row.id, row.note, row.pos0, row.pos1), (first.id, "Edited", first.pos0, first.pos1))
        self.snapshot(self.highlight)
        self.assertTrue(self.run_spoke())
        row, = self.rows()
        self.assertIsNone(row.note)
        self.assertIsNone(row.kindle_note_id)

    def test_deleting_remote_highlight_tombstones_it(self):
        self.run_spoke()
        self.snapshot()
        self.assertTrue(self.run_spoke())
        self.assertEqual(self.rows(), [])
        self.assertTrue(self.rows(deleted=True)[0].deleted)
        self.assertFalse(self.run_spoke())

    def test_unavailable_or_invalid_snapshots_never_tombstone(self):
        self.run_spoke()
        self.client.get_annotation_records.return_value = None
        self.assertFalse(self.run_spoke())
        self.snapshot(record("highlight", "invalid", 20, 10))
        self.assertFalse(self.run_spoke())
        self.assertEqual(len(self.rows()), 1)

    def test_unplaceable_highlight_is_skipped_and_bookmarks_ignored(self):
        self.snapshot(record("highlight", "bad-range", 99999, 99999),
                      record("bookmark", "dogear", self.begin, self.begin))
        with self.assertLogs("src.services.kindle_annotation_sync", level="INFO") as logs:
            self.assertFalse(self.run_spoke())
        self.assertTrue(any("anchor unavailable" in line for line in logs.output))
        self.assertEqual(self.rows(), [])

    def test_standalone_note_maps_one_character_with_context(self):
        idx = self.doc[1].index("left.") + 2
        off = self.doc[2][idx]
        self.snapshot(record("note", "solo", off, off, text="Separate note "))
        self.assertTrue(self.run_spoke())
        row, = self.rows()
        self.assertEqual((row.kindle_annotation_id, row.kindle_note_id, row.note), ("note:solo", "solo", "Separate note"))
        self.assertEqual(row.text, self.doc[1][idx])

    def test_relink_clears_spoke_binding_without_tombstoning_old_rows(self):
        self.run_spoke()
        row, = self.rows()
        self.db.set_annotation_spoke_fields(self.user.id, {row.id: {"kindle_binding": "previous:document"}})
        self.snapshot()
        self.assertTrue(self.run_spoke())
        row, = self.rows()
        self.assertIsNone(row.kindle_annotation_id)
        self.assertIsNone(row.kindle_binding)
        self.assertFalse(row.deleted)

    def test_off_disconnected_and_unlinked_never_call_amazon(self):
        self.db.set_user_credentials(self.user.id, {KEY: "false"})
        self.assertFalse(self.run_spoke())
        self.db.set_user_credentials(self.user.id, {KEY: "on", "KINDLE_ADP_TOKEN": ""})
        self.assertFalse(self.run_spoke())
        self.db.set_user_credentials(self.user.id, {"KINDLE_ADP_TOKEN": "{enc:fake}"})
        self.db.update_kindle_link_status(self.user.id, PDOC, SERIAL, "suggested")
        self.assertFalse(self.run_spoke())
        self.client_type.assert_not_called()

    def test_on_spelling_enables_spoke_and_no_admin_env_fallback(self):
        with patch.dict(os.environ, {KEY: "true"}):
            self.db.set_user_credentials(self.user.id, {KEY: ""})
            self.assertFalse(self.run_spoke())
        self.client_type.assert_not_called()
        self.db.set_user_credentials(self.user.id, {KEY: "on"})
        self.assertTrue(self.run_spoke())

    def test_disconnect_during_read_discards_snapshot(self):
        snapshot = self.client.get_annotation_records.return_value

        def disconnect(_doc_id):
            self.db.set_user_credentials(self.user.id, {"KINDLE_ADP_TOKEN": ""})
            return snapshot

        self.client.get_annotation_records.side_effect = disconnect
        self.assertFalse(self.run_spoke())
        self.assertEqual(self.rows(), [])
        self.map.assert_not_called()

    def test_rate_limit_is_shared_with_position_sync(self):
        self.client.get_annotation_records.side_effect = KindleRateLimited(120)
        self.assertFalse(self.run_spoke())
        self.assertFalse(self.run_spoke())
        self.assertEqual(self.client.get_annotation_records.call_count, 1)

    def hub_highlight(self, quote=TARGET, stamp="2026-12-09 08:00:00",
                      note="Test note.", device="kobo", **overrides):
        start = self.doc[1].index(quote)
        mapped = _EpubPassages(self.spine).locate(self.doc[1], start, start + len(quote))
        entry = dict(mapped, datetime=stamp, color="pink", drawer="lighten", note=note)
        entry.update(overrides)
        self.db.exchange_koreader_annotations(self.user.id, device, [
            {"hash": DOC, "keys": [], "keysComplete": False, "changes": [entry]}], points=True)
        return next(r for r in self.rows() if r.datetime == stamp)

    def spoke_state(self):
        return self.db.get_annotation_spoke_state(
            self.user.id, DOC, SPOKE_KEY, server_id_field="kindle_annotation_id",
            version_field="kindle_version")

    def hub_delete(self):
        self.db.exchange_koreader_annotations(self.user.id, "kobo", [
            {"hash": DOC, "keys": [], "keysComplete": True, "changes": []}])

    def bind_created(self):
        self.snapshot()
        row = self.hub_highlight()
        self.assertTrue(self.run_spoke())
        self.snapshot({**self.highlight, "metadata": {}}, self.note)
        self.assertTrue(self.run_spoke())
        self.assertEqual(self.rows()[0].id, row.id)
        return self.rows()[0]

    def test_push_create_reserves_before_post_then_binds_on_next_snapshot(self):
        self.snapshot()
        row = self.hub_highlight()
        def sent(doc_id, guid, writes):
            self.assertEqual((doc_id, guid), (PDOC, "guid"))
            self.assertEqual(writes, [("highlight", "create", self.begin, self.end, None),
                                      ("note", "create", self.end, self.end, "Test note.")])
            pending = self.rows()[0]
            self.assertEqual(pending.kindle_pending, f"create:{self.begin}:{self.end}")
            self.assertEqual(pending.kindle_binding, SERIAL + ":" + PDOC)
            self.assertIsNone(pending.kindle_annotation_id)
            self.assertEqual(len(self.spoke_state()["changes"]), 1)
        self.client.write_annotations.side_effect = sent
        self.assertTrue(self.run_spoke())
        self.assertEqual(self.client.get_annotation_records.call_count, 1)
        self.assertEqual(len(self.spoke_state()["changes"]), 1)
        self.snapshot({**self.highlight, "metadata": {}}, self.note)
        self.assertTrue(self.run_spoke())
        bound, = self.rows()
        self.assertEqual((bound.id, bound.kindle_annotation_id, bound.kindle_note_id),
                         (row.id, "a2bb-uuid", "a1d3-note"))
        self.assertIsNone(bound.kindle_pending)
        self.assertEqual(self.spoke_state()["changes"], [])
        self.assertFalse(self.run_spoke())
        self.assertEqual(self.rows()[0].color, "pink")
        self.client.write_annotations.assert_called_once()

    def copy_rows(self, deleted: bool = False) -> list[KoreaderAnnotation]:
        return self.db.get_user_annotations_for_book(
            self.user.id, COPY_DOC, include_deleted=deleted)

    def copy_highlight(self, entry: dict | None = None) -> KoreaderAnnotation:
        self.db.save_kosync_document(KosyncDocument(
            document_hash=COPY_DOC, linked_abs_id="book", user_id=self.user.id))
        if entry is None:
            readalong = passages("<p>Chapter one is short.</p>",
                                 "<p><span>Intro line here. </span><span>The café</span>"
                                 "<span> was quiet that evening, and nobody spoke.</span>"
                                 "<span> Afterwards they left.</span></p>"
                                 "<p>A second paragraph ends the book.</p>")
            entry = readalong.locate(TARGET, 0, len(TARGET))
            self.assertIsNotNone(entry)
            self.assertIn("/span", entry["pos0"])
            self.assertIsNone(_EpubPassages(self.spine).to_mobi(
                entry, self.doc, _normalized(self.doc[1])))
            entry.update(datetime="2026-12-09 08:00:00", drawer="lighten",
                         color="pink", note="Test note.")
        self.db.exchange_koreader_annotations(self.user.id, "@bookorbit", [
            {"hash": COPY_DOC, "keys": [], "keysComplete": False, "changes": [entry]}])
        return next(row for row in self.copy_rows() if row.datetime == entry["datetime"])

    def test_copy_push_reserves_and_binds_original_row(self) -> None:
        self.snapshot()
        row = self.copy_highlight()
        def sent(doc_id: str, guid: str, writes: list) -> None:
            self.assertEqual((doc_id, guid), (PDOC, "guid"))
            self.assertEqual(writes, [("highlight", "create", self.begin, self.end, None),
                                      ("note", "create", self.end, self.end, "Test note.")])
            pending, = self.copy_rows()
            self.assertEqual(pending.id, row.id)
            self.assertEqual(pending.kindle_pending, f"create:{self.begin}:{self.end}")
            self.assertEqual(pending.kindle_binding, SERIAL + ":" + PDOC)
            self.assertIsNone(pending.kindle_annotation_id)
        self.client.write_annotations.side_effect = sent
        self.assertTrue(self.run_spoke())
        self.snapshot({**self.highlight, "metadata": {}}, self.note)
        self.assertTrue(self.run_spoke())
        bound, = self.copy_rows()
        self.assertEqual((bound.id, bound.kindle_annotation_id, bound.kindle_note_id),
                         (row.id, "a2bb-uuid", "a1d3-note"))
        self.assertEqual((bound.pos0, bound.pos1, bound.text, bound.ann_key),
                         (row.pos0, row.pos1, row.text, row.ann_key))
        self.assertIsNone(bound.kindle_pending)
        self.assertEqual(self.rows(deleted=True), [])
        self.assertFalse(self.run_spoke())
        self.client.write_annotations.assert_called_once()

    def test_copy_push_defers_repeated_quote(self) -> None:
        from src.utils.logging_utils import get_persistent_condition_logger
        get_persistent_condition_logger().reset()
        self.addCleanup(get_persistent_condition_logger().reset)
        self.snapshot()
        row = self.copy_highlight()
        # The repeat opens the book, where a context-free locate() would take the
        # nearest-to-start tie; only the uniqueness check refuses it.
        repeated = [{"spine_index": 1, "content": f"<html><body><p>{TARGET}</p></body></html>"},
                    *({**item, "spine_index": item["spine_index"] + 1} for item in self.spine)]
        ep = _EpubPassages(repeated)
        self.assertEqual(ep.full.count(_normalized(TARGET)[0]), 2)
        with patch.object(self.parser, "extract_text_and_map", return_value=("", repeated)):
            with self.assertLogs("src.services.kindle_annotation_sync", "INFO") as logs:
                self.assertFalse(self.run_spoke())
        self.assertIn(f"Kindle highlight push skipped: anchor unavailable (user={self.user.id} doc={PDOC} row={row.id})",
                      "\n".join(logs.output))
        self.client.write_annotations.assert_not_called()
        self.assertIsNone(self.copy_rows()[0].kindle_pending)

    def test_copy_bound_edit_and_delete_apply_in_place(self) -> None:
        row = self.copy_highlight()
        self.db.set_annotation_spoke_fields(self.user.id, {row.id: {
            "kindle_annotation_id": self.highlight["annotationId"],
            "kindle_note_id": self.note["annotationId"], "kindle_version": 1,
            "kindle_binding": SERIAL + ":" + PDOC}})
        edited = {**self.note, "text": "Edited ", "lastModificationTime": "2026-12-09 13:33:28.0"}
        self.snapshot(self.highlight, edited)
        self.assertTrue(self.run_spoke())
        updated, = self.copy_rows()
        self.assertEqual((updated.id, updated.note, updated.pos0, updated.pos1, updated.ann_key),
                         (row.id, "Edited", row.pos0, row.pos1, row.ann_key))
        self.assertEqual(self.rows(deleted=True), [])
        self.snapshot()
        self.assertTrue(self.run_spoke())
        self.assertEqual(self.copy_rows(), [])
        deleted, = self.copy_rows(deleted=True)
        self.assertEqual(deleted.id, row.id)
        self.assertTrue(deleted.deleted)
        self.assertEqual(self.rows(deleted=True), [])
        self.client.write_annotations.assert_not_called()

    def test_unplaceable_primary_row_leaves_its_key_to_a_placeable_copy(self) -> None:
        self.snapshot()
        copy = self.copy_highlight()
        entry = dict(datetime=copy.datetime, pos0=copy.pos0, pos1=copy.pos1, text=copy.text,
                     drawer=copy.drawer, color=copy.color, note=copy.note)
        self.db.exchange_koreader_annotations(self.user.id, "kobo", [
            {"hash": DOC, "keys": [], "keysComplete": False, "changes": [entry]}], points=True)
        primary = self.rows()[0]
        self.assertEqual(primary.ann_key, copy.ann_key)
        self.assertTrue(self.run_spoke())
        self.client.write_annotations.assert_called_once()
        self.assertIsNone(self.rows()[0].kindle_pending)
        self.assertIsNotNone(self.copy_rows()[0].kindle_pending)

    def test_copy_duplicate_key_prefers_primary_and_pushes_distinct_copy(self) -> None:
        self.snapshot()
        primary = self.hub_highlight()
        duplicate = self.copy_highlight(dict(
            datetime=primary.datetime, pos0=primary.pos0, pos1=primary.pos1,
            text=primary.text, drawer=primary.drawer, color=primary.color, note=primary.note))
        self.assertEqual(primary.ann_key, duplicate.ann_key)
        quote = "A second paragraph ends the book."
        distinct = self.copy_highlight(dict(
            _EpubPassages(self.spine).locate(quote, 0, len(quote)),
            datetime="2026-12-09 08:01:00", drawer="lighten", color="pink"))
        self.assertTrue(self.run_spoke())
        self.assertEqual(self.client.write_annotations.call_count, 2)
        self.assertIsNotNone(self.rows()[0].kindle_pending)
        copies = {row.id: row for row in self.copy_rows()}
        self.assertIsNone(copies[duplicate.id].kindle_pending)
        self.assertIsNotNone(copies[distinct.id].kindle_pending)
        self.snapshot(self.highlight, self.note)
        self.run_spoke()
        self.assertEqual(self.client.write_annotations.call_count, 2)
        self.assertEqual(self.rows()[0].kindle_annotation_id, self.highlight["annotationId"])
        self.assertIsNone(self.copy_rows()[0].kindle_pending)
        # With the remote highlight gone, overlap no longer prevents a
        # duplicate create; the original tombstone still owns the key.
        self.snapshot()
        self.assertTrue(self.run_spoke())
        self.assertTrue(self.rows(deleted=True)[0].deleted)
        self.assertEqual(self.client.write_annotations.call_count, 2)
        self.assertIsNone(self.copy_rows()[0].kindle_pending)

    def test_lost_create_reply_does_not_resend_and_late_read_binds(self):
        self.snapshot()
        row = self.hub_highlight()
        self.client.write_annotations.side_effect = KindleError("lost reply")
        self.run_spoke()
        self.assertTrue(self.rows()[0].kindle_pending)
        self.assertFalse(self.run_spoke())
        self.client.write_annotations.assert_called_once()
        self.snapshot(self.highlight, self.note)
        self.assertTrue(self.run_spoke())
        self.assertEqual(self.rows()[0].id, row.id)
        self.assertEqual(self.rows()[0].kindle_annotation_id, self.highlight["annotationId"])
        self.assertEqual(self.spoke_state()["changes"], [])
        self.client.write_annotations.assert_called_once()

    def test_push_delete_uses_raw_note_and_waits_for_readback(self):
        row = self.bind_created()
        self.client.write_annotations.reset_mock()
        self.hub_delete()
        self.assertTrue(self.run_spoke())
        self.client.write_annotations.assert_called_once_with(PDOC, "guid", [
            ("highlight", "delete", self.begin, self.end, None),
            ("note", "delete", self.end, self.end, "Test note. ")])
        self.assertEqual(len(self.spoke_state()["pending_deletes"]), 1)
        self.snapshot()
        self.assertTrue(self.run_spoke())
        self.assertEqual(self.spoke_state()["pending_deletes"], [])
        self.assertEqual([r.id for r in self.rows(deleted=True)], [row.id])
        self.client.write_annotations.assert_called_once()

    def test_partial_delete_retries_only_remaining_note_without_import(self):
        row = self.bind_created()
        self.hub_delete()
        self.run_spoke()
        self.snapshot(self.note)
        self.client.write_annotations.reset_mock()
        self.assertTrue(self.run_spoke())
        self.client.write_annotations.assert_called_once_with(PDOC, "guid", [
            ("note", "delete", self.end, self.end, "Test note. ")])
        self.assertEqual([r.id for r in self.rows(deleted=True)], [row.id])
        self.snapshot()
        self.assertTrue(self.run_spoke())
        self.assertEqual(self.spoke_state()["pending_deletes"], [])

    def test_delete_already_absent_is_acked_without_post(self):
        self.bind_created()
        self.hub_delete()
        self.snapshot()
        self.client.write_annotations.reset_mock()
        self.assertTrue(self.run_spoke())
        self.assertEqual(self.spoke_state()["pending_deletes"], [])
        self.client.write_annotations.assert_not_called()


    def test_delete_pending_create_binds_late_then_removes_it(self):
        self.snapshot()
        row = self.hub_highlight()
        self.run_spoke()
        self.hub_delete()
        self.snapshot(self.highlight, self.note)
        self.client.write_annotations.reset_mock()
        self.assertTrue(self.run_spoke())
        self.assertEqual([r.id for r in self.rows(deleted=True)], [row.id])
        self.client.write_annotations.assert_called_once_with(PDOC, "guid", [
            ("highlight", "delete", self.begin, self.end, None),
            ("note", "delete", self.end, self.end, "Test note. ")])

    def test_standalone_note_delete_has_no_highlight_operation(self):
        offset = self.doc[2][self.doc[1].index("left.") + 2]
        self.snapshot(record("note", "solo", offset, offset, text="Separate note "))
        self.run_spoke()
        row, = self.rows()
        self.db.exchange_koreader_annotations(self.user.id, "kobo", [
            {"hash": DOC, "keysComplete": False, "changes": [
                dict(datetime=row.datetime, pos0=row.pos0, pos1=row.pos1, text=row.text,
                     drawer=row.drawer, color=row.color, note=row.note)]}])
        self.hub_delete()
        self.assertTrue(self.run_spoke())
        self.client.write_annotations.assert_called_once_with(PDOC, "guid", [
            ("note", "delete", offset, offset, "Separate note ")])

    def test_note_edits_on_bound_row_are_not_pushed_or_acked(self):
        row = self.bind_created()
        self.hub_highlight(note="Edited locally", datetime_updated="2026-12-09 14:00:00")
        self.client.write_annotations.reset_mock()
        self.assertFalse(self.run_spoke())
        self.assertEqual(self.rows()[0].id, row.id)
        self.assertEqual(self.rows()[0].note, "Edited locally")
        self.assertEqual(len(self.spoke_state()["changes"]), 1)
        self.client.write_annotations.assert_not_called()

    def test_audio_highlights_and_page_bookmarks_are_not_pushed(self):
        self.snapshot()
        self.hub_highlight(device="bookorbit-audio")
        self.hub_highlight(quote="A second paragraph ends the book.", stamp="2026-12-09 08:01:00",
                           pos1=None, drawer=None, text=None, note=None)
        self.assertEqual(len(self.rows()), 2)
        self.assertFalse(self.run_spoke())
        self.client.write_annotations.assert_not_called()

    def test_unplaceable_and_overlapping_hub_ranges_are_skipped(self):
        self.snapshot(self.highlight, self.note)
        self.hub_highlight()
        self.hub_highlight(quote="A second paragraph ends the book.", stamp="2026-12-09 08:01:00",
                           text="Not the recorded selection.")
        self.run_spoke()
        self.client.write_annotations.assert_not_called()
        self.assertEqual(len(self.spoke_state()["changes"]), 2)

    def test_per_book_post_cap(self):
        self.snapshot()
        self.hub_highlight(note=None)
        self.hub_highlight(quote="A second paragraph ends the book.", stamp="2026-12-09 08:01:00", note=None)
        with patch("src.services.kindle_annotation_sync._MAX_PUSH_PER_BOOK", 1):
            self.assertTrue(self.run_spoke())
        self.client.write_annotations.assert_called_once()
        self.assertEqual(sum(bool(row.kindle_pending) for row in self.rows()), 1)

    def test_disconnect_after_mapping_stops_push(self):
        self.snapshot()
        self.hub_highlight()
        def disconnect(*args):
            self.db.set_user_credentials(self.user.id, {"KINDLE_ADP_TOKEN": ""})
            return self.doc
        self.map.side_effect = disconnect
        self.assertFalse(self.run_spoke())
        self.client.write_annotations.assert_not_called()
        self.assertIsNone(self.rows()[0].kindle_pending)

    def test_push_throttle_blocks_further_requests_and_keeps_uncertain_create(self):
        self.snapshot()
        self.hub_highlight()
        self.hub_highlight(quote="A second paragraph ends the book.", stamp="2026-12-09 08:01:00", note=None)
        self.client.write_annotations.side_effect = KindleRateLimited(120)
        self.run_spoke()
        self.assertFalse(self.run_spoke())
        self.client.write_annotations.assert_called_once()
        self.assertEqual(self.client.get_annotation_records.call_count, 1)
        self.assertEqual(sum(bool(row.kindle_pending) for row in self.rows()), 1)



class TestKindleAnnotationMigration(unittest.TestCase):
    def test_base_to_head_on_temporary_sqlite_has_all_additive_columns(self):
        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as tmp:
            url = "sqlite:///" + (Path(tmp) / "migration.db").as_posix()
            cfg = Config(str(root / "alembic.ini"))
            cfg.set_main_option("script_location", str(root / "alembic"))
            cfg.set_main_option("sqlalchemy.url", url)
            command.upgrade(cfg, "head")
            engine = sa.create_engine(url)
            try:
                inspector = sa.inspect(engine)
                cols = {column["name"]: column for column in inspector.get_columns("koreader_annotations")}
                for key in ("kindle_annotation_id", "kindle_note_id", "kindle_version",
                            "kindle_synced_at", "kindle_binding", "kindle_pending"):
                    self.assertTrue(cols[key]["nullable"])
                self.assertIn("ix_koreader_annotations_kindle_annotation_id",
                              {idx["name"] for idx in inspector.get_indexes("koreader_annotations")})
            finally:
                engine.dispose()
