"""Audio bookmark rows retain their identity through annotation hub echoes."""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from src.api.readest_client import ReadestClient
from src.db.database_service import DatabaseService
from src.db.models import KoreaderAnnotation
from src.services.readest_annotation_sync import ReadestAnnotationSync

DOC = "c" * 32
POS0 = "/body/DocFragment[2]/p[1]/text().0"
POS1 = "/body/DocFragment[2]/p[1]/text().10"


class AudioBookmarkHubTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = DatabaseService(str(Path(self.tmp.name) / "hub.db"))
        self.addCleanup(self.db.db_manager.close)
        self.user = self.db.create_user("audio-reader", "pw", role="admin")

    def create_audio(self, datetime="2026-12-01 10:20:30", note="🎧 Chapter @ 1:40:38", bookmark_id="bm-1"):
        return self.db.create_audio_bookmark_highlight(
            self.user.id,
            {"provider": "bookorbit", "direction": "audio_to_ebook", "remote_book_id": "77",
             "remote_bookmark_id": bookmark_id, "position_ms": 6038000, "title": "Chapter", "note": None},
            {"md5": DOC, "datetime": datetime, "pos0": POS0, "pos1": POS1,
             "text": "A whole sentence.", "drawer": "lighten", "color": "yellow",
             "note": note, "source_device": "bookorbit-audio"},
        )

    def row(self):
        return self.db.get_user_annotations_for_book(self.user.id, DOC, include_deleted=True)[0]

    def test_device_echo_does_not_overwrite_generated_content_or_origin(self):
        self.create_audio()
        self.db.exchange_koreader_annotations(self.user.id, "reader", [{
            "hash": DOC, "keysComplete": False,
            "changes": [{"datetime": "2026-12-01 10:20:30", "pos0": POS0, "pos1": POS1,
                         "text": "rewritten", "note": "stale echo", "drawer": "strikeout"}],
        }])
        row = self.row()
        self.assertEqual((row.source_device, row.note, row.text, row.drawer),
                         ("bookorbit-audio", "🎧 Chapter @ 1:40:38", "A whole sentence.", "lighten"))

    def test_trusted_bookorbit_echo_cannot_rekey_or_resurrect_generated_row(self):
        self.create_audio()
        with self.db.get_session() as session:
            row = session.query(KoreaderAnnotation).one()
            row.bookorbit_server_id = 17
            row.deleted = True
            session.commit()
        self.db.apply_spoke_annotations(
            self.user.id, DOC, "bookorbit", adds=[{
                "datetime": "2026-12-01 10:20:31", "serverId": 17, "version": 4,
                "pos0": "/body/DocFragment[2]/p[2]/text().0", "pos1": POS1,
                "text": "rewritten", "note": "stale echo", "drawer": "strikeout",
            }], edits=[], deletes=[], server_id_field="bookorbit_server_id",
            version_field="bookorbit_version", synced_at_field="bookorbit_synced_at", trust_positions=True)
        row = self.row()
        self.assertTrue(row.deleted)
        self.assertEqual((row.datetime, row.pos0, row.source_device, row.note),
                         ("2026-12-01 10:20:30", POS0, "bookorbit-audio", "🎧 Chapter @ 1:40:38"))
        self.assertEqual((row.bookorbit_server_id, row.bookorbit_version), (17, 4))

    def test_ack_without_observed_key_does_not_turn_omission_into_delete(self):
        self.create_audio()
        response = self.db.exchange_koreader_annotations(self.user.id, "reader", [{"hash": DOC}])
        entry = response["books"][0]["toApply"]["add"][0]
        ack = self.db.ack_koreader_annotations(self.user.id, "reader", [{"hash": DOC, "applied": [
            {"serverId": entry["serverId"], "version": entry["version"]}], "deleted": []}])
        self.assertEqual(ack["acked"], 1)
        self.db.exchange_koreader_annotations(self.user.id, "reader", [{
            "hash": DOC, "keysComplete": True, "keys": [],
        }])
        self.assertFalse(self.row().deleted)

    def test_observed_key_then_omission_is_a_real_reader_delete(self):
        self.create_audio()
        key = self.db.compute_annotation_key("2026-12-01 10:20:30", POS0)
        self.db.exchange_koreader_annotations(self.user.id, "reader", [{
            "hash": DOC, "keysComplete": True, "keys": [{"k": key, "dt": "2026-12-01 10:20:30"}],
        }])
        self.db.exchange_koreader_annotations(self.user.id, "reader", [{
            "hash": DOC, "keysComplete": True, "keys": [],
        }])
        self.assertTrue(self.row().deleted)

    def test_same_sentence_bookmark_replacement_does_not_delete_displaced_row(self):
        self.create_audio(datetime="2026-12-01 10:20:30", bookmark_id="bm-a")
        key_a = self.db.compute_annotation_key("2026-12-01 10:20:30", POS0)
        self.db.exchange_koreader_annotations(self.user.id, "reader", [{
            "hash": DOC, "keysComplete": True,
            "keys": [{"k": key_a, "dt": "2026-12-01 10:20:30"}],
        }])

        self.create_audio(datetime="2026-12-01 10:20:31", note="🎧 Another bookmark", bookmark_id="bm-b")
        key_b = self.db.compute_annotation_key("2026-12-01 10:20:31", POS0)
        self.db.exchange_koreader_annotations(self.user.id, "reader", [{
            "hash": DOC, "keysComplete": True,
            "keys": [{"k": key_b, "dt": "2026-12-01 10:20:31"}],
        }])

        rows = self.db.get_user_annotations_for_book(self.user.id, DOC)
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(not row.deleted for row in rows))

        self.db.exchange_koreader_annotations(self.user.id, "reader", [{
            "hash": DOC, "keysComplete": True, "keys": [],
        }])
        by_key = {row.ann_key: row.deleted for row in
                  self.db.get_user_annotations_for_book(self.user.id, DOC, include_deleted=True)}
        self.assertEqual(by_key, {key_a: False, key_b: True})

    def test_repaired_position_uses_unique_datetime_as_positive_observation(self):
        self.create_audio()
        repaired = "/body/DocFragment[2]/p[1]/text().2"
        response = self.db.exchange_koreader_annotations(self.user.id, "reader", [{"hash": DOC}])
        entry = response["books"][0]["toApply"]["add"][0]
        self.db.ack_koreader_annotations(self.user.id, "reader", [{"hash": DOC, "applied": [
            {"serverId": entry["serverId"], "version": entry["version"]}], "deleted": []}])
        self.db.exchange_koreader_annotations(self.user.id, "reader", [{
            "hash": DOC, "keysComplete": True,
            "keys": [{"k": self.db.compute_annotation_key("2026-12-01 10:20:30", repaired),
                      "dt": "2026-12-01 10:20:30"}],
            "changes": [{"datetime": "2026-12-01 10:20:30", "pos0": repaired,
                         "pos1": POS1, "text": "A whole sentence.", "note": "echo"}],
        }])
        self.assertEqual(len(self.db.get_user_annotations_for_book(self.user.id, DOC)), 1)
        self.assertFalse(self.row().deleted)
        self.db.exchange_koreader_annotations(self.user.id, "reader", [{
            "hash": DOC, "keysComplete": True, "keys": [],
        }])
        self.assertTrue(self.row().deleted)

    def test_spoke_state_marks_generated_rows_and_exposes_bound_booklore_ids(self):
        self.create_audio()
        with self.db.get_session() as session:
            row = session.query(KoreaderAnnotation).one()
            row.booklore_server_id = 91
            session.commit()
        state = self.db.get_annotation_spoke_state(
            self.user.id, DOC, "booklore", server_id_field="booklore_server_id")
        self.assertTrue(state["changes"][0]["_audio_bookmark"])
        self.assertEqual(state["_audio_bookmark_server_ids"], [91])

    def test_bookorbit_retirement_is_pending_even_without_a_remote_id(self):
        link = self.create_audio()
        row = self.row()
        spoke = "@bookorbit"
        self.db.mark_spoke_annotations_uploaded(self.user.id, spoke, [row.id])
        self.assertTrue(self.db.retire_audio_bookmark_highlight(link["id"]))

        state = self.db.get_annotation_spoke_state(self.user.id, DOC, spoke)
        self.assertEqual(state["pending_deletes"], [])
        self.assertEqual(state["pending_delete_acks"], [row.id])
        self.assertTrue(state["has_pending_audio_bookmark_deletes"])

        self.db.mark_spoke_annotations_uploaded(self.user.id, spoke, [], tombstone_ids=[row.id])
        state = self.db.get_annotation_spoke_state(self.user.id, DOC, spoke)
        self.assertFalse(state["has_pending_audio_bookmark_deletes"])

    def test_explicit_spoke_deletion_still_tombstones_generated_row(self):
        self.create_audio()
        with self.db.get_session() as session:
            row = session.query(KoreaderAnnotation).one()
            row.booklore_server_id = 91
            session.commit()
        self.db.apply_spoke_annotations(
            self.user.id, DOC, "booklore", adds=[], edits=[], deletes=[{"serverId": 91}],
            server_id_field="booklore_server_id", version_field="booklore_version",
            synced_at_field="booklore_synced_at", trust_positions=False)
        self.assertTrue(self.row().deleted)

    def test_lossy_match_still_accepts_legacy_null_source_rows(self):
        self.create_audio()
        with self.db.get_session() as session:
            dt = "2026-12-01 10:20:31"
            session.add(KoreaderAnnotation(
                md5=DOC, user_id=self.user.id,
                ann_key=self.db.compute_annotation_key(dt, POS0), datetime=dt,
                pos0=POS0, pos1=POS1, text="A whole sentence.", source_device=None))
            session.commit()
        self.db.apply_spoke_annotations(
            self.user.id, DOC, "booklore", adds=[{
                "datetime": "2026-12-01 10:20:32", "serverId": 92,
                "pos0": POS0, "pos1": POS1, "text": "A whole sentence.", "note": "reader note",
            }], edits=[], deletes=[], server_id_field="booklore_server_id",
            version_field="booklore_version", synced_at_field="booklore_synced_at", trust_positions=False)
        rows = self.db.get_user_annotations_for_book(self.user.id, DOC, include_deleted=True)
        self.assertEqual(len(rows), 2)
        self.assertEqual(sum(r.booklore_server_id == 92 for r in rows), 1)
        self.assertEqual(next(r for r in rows if r.source_device == "bookorbit-audio").note,
                         "🎧 Chapter @ 1:40:38")

    def test_lossy_text_match_does_not_adopt_generated_row(self):
        self.create_audio()
        self.db.apply_spoke_annotations(
            self.user.id, DOC, "booklore", adds=[{
                "datetime": "2026-12-01 10:20:31", "serverId": 92, "version": 1,
                "pos0": "/body/DocFragment[2]/p[1]/text().0[1]", "pos1": POS1,
                "text": "A whole sentence.", "note": "other note", "drawer": "lighten",
            }], edits=[], deletes=[], server_id_field="booklore_server_id",
            version_field="booklore_version", synced_at_field="booklore_synced_at", trust_positions=False)
        rows = self.db.get_user_annotations_for_book(self.user.id, DOC, include_deleted=True)
        generated = next(r for r in rows if r.source_device == "bookorbit-audio")
        self.assertEqual(generated.note, "🎧 Chapter @ 1:40:38")
        self.assertEqual(len(rows), 2)

    def test_readest_legacy_payload_keeps_its_position_based_id(self):
        row = SimpleNamespace(pos0=POS0, pos1=POS1, drawer="lighten", color="yellow",
                              text="A whole sentence.", note=None, pageno=None,
                              datetime="2026-12-01 10:20:30", readest_note_id=None)
        payload = ReadestAnnotationSync(self.db)._build_push_payload(row, "bookhash")
        expected = ReadestClient.derive_note_id("bookhash", "annotation", POS0, POS1)
        self.assertEqual(payload["id"], expected)

    def test_readest_generated_ids_distinguish_same_anchor_and_echo_keeps_content(self):
        self.create_audio()
        self.create_audio(datetime="2026-12-01 10:20:31", note="🎧 Another bookmark", bookmark_id="bm-2")
        rows = self.db.get_user_annotations_for_book(self.user.id, DOC)
        sync = ReadestAnnotationSync(self.db)
        payloads = [sync._build_push_payload(row, "bookhash") for row in rows]
        self.assertNotEqual(payloads[0]["id"], payloads[1]["id"])

        target = rows[0]
        with self.db.get_session() as session:
            row = session.get(KoreaderAnnotation, target.id)
            row.readest_note_id = payloads[0]["id"]
            session.commit()
        book = SimpleNamespace(kosync_doc_id=DOC)
        client = SimpleNamespace(pull_notes=lambda *_: [{
            "id": payloads[0]["id"], "xpointer0": POS0, "xpointer1": POS1,
            "text": "different quote", "note": "stale Readest echo", "style": "underline",
            "created_at": "2026-12-01T10:20:30+00:00", "updated_at": "2026-12-02T10:20:30+00:00",
        }])
        sync._pull_for_book(self.user.id, client, book, "bookhash")
        updated = next(r for r in self.db.get_user_annotations_for_book(self.user.id, DOC) if r.id == target.id)
        self.assertEqual(updated.source_device, "bookorbit-audio")
        self.assertEqual(updated.note, "🎧 Chapter @ 1:40:38")
        self.assertEqual(updated.text, "A whole sentence.")
        self.assertIn(target.id, self.db.get_unacked_annotation_versions(
            self.user.id, DOC, "@readest"))

        with self.db.get_session() as session:
            session.get(KoreaderAnnotation, target.id).deleted = True
            session.commit()
        sync._pull_for_book(self.user.id, client, book, "bookhash")
        tombstone = next(r for r in self.db.get_user_annotations_for_book(
            self.user.id, DOC, include_deleted=True) if r.id == target.id)
        self.assertTrue(tombstone.deleted)


if __name__ == "__main__":
    unittest.main()
