"""Audio bookmarks phase 5: KOReader page bookmarks (dog-ears) through the hub and into audiobooks."""

import hashlib
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from src.api import kosync_server
from src.db.models import KoreaderAnnotation, KosyncDocument
from src.services.highlight_audio_bookmark_sync import bookmark_title
from src.utils.sentence_range import sentence_range
from tests.test_audio_bookmark_phase2 import REV_KEY, FakeBO, Phase2Case
from tests.test_audio_bookmark_sync import DOC

POINTS_KEY = "KOREADER_NATIVE_BOOKMARK_SYNC"


class DogearCase(Phase2Case):
    def dogear(self, when="2026-12-01 09:00:00", **kw):
        rng = sentence_range(self.parser, "book.epub", self.offset)
        entry = {"datetime": when, "posFormat": "xpointer", "pos0": rng["pos0"], "text": "in Chapter 1",
                 "chapter": "Chapter 1"}
        entry.update(kw)
        return entry

    def exchange(self, device, changes=(), keys=None, complete=False, points=True, points_complete=None):
        """One device exchange; a complete key list also vouches for dog-ears unless told otherwise."""
        book = {"hash": DOC, "keys": keys or [], "keysComplete": complete, "changes": list(changes),
                "pointsComplete": complete if points_complete is None else points_complete}
        return self.db.exchange_koreader_annotations(self.user.id, device, [book], points=points)["books"][0]["toApply"]

    def key(self, entry):
        point = not entry.get("pos1")
        return {"k": self.db.compute_annotation_key(entry["datetime"], entry["pos0"], point=point),
                "dt": entry["datetime"]}

    def highlight(self, when="2026-12-01 09:00:00"):
        rng = sentence_range(self.parser, "book.epub", self.offset)
        return {"datetime": when, "posFormat": "xpointer", "drawer": "lighten",
                "pos0": rng["pos0"], "pos1": rng["pos1"], "text": rng["text"]}

    def rows(self):
        return self.db.get_user_annotations_for_book(self.user.id, DOC, include_deleted=True)


class TestDogearExchange(DogearCase):
    def test_dogear_is_ignored_unless_negotiated(self):
        self.exchange("kobo", [self.dogear()], points=False)
        self.assertEqual(self.rows(), [])
        self.exchange("kobo", [self.dogear()])
        row = self.rows()[0]
        self.assertEqual((row.drawer, row.pos1, row.text), (None, None, "in Chapter 1"))

    def test_dogears_reach_only_devices_that_negotiated_them(self):
        self.exchange("kobo", [self.dogear()])
        self.assertEqual(self.exchange("kindle", points=False)["add"], [])
        add = self.exchange("kindle")["add"]
        self.assertEqual(len(add), 1)
        self.assertEqual((add[0]["pos1"], add[0]["drawer"]), (None, None))

    def test_legacy_complete_keys_do_not_delete_point_bookmarks(self):
        self.exchange("kobo", [self.dogear()])
        add = self.exchange("kindle")["add"]
        self.db.ack_koreader_annotations(self.user.id, "kindle", [{
            "hash": DOC, "applied": [{"serverId": add[0]["serverId"], "version": add[0]["version"]}]}])
        for device in ("kobo", "kindle"):
            self.exchange(device, complete=True, points=False)
        self.assertFalse(self.rows()[0].deleted)

    def test_negotiated_complete_keys_delete_a_removed_dogear(self):
        entry = self.dogear()
        self.exchange("kobo", [entry])
        self.exchange("kobo", keys=[self.key(entry)], complete=True)
        self.assertFalse(self.rows()[0].deleted)
        self.exchange("kobo", complete=True)
        self.assertTrue(self.rows()[0].deleted)

    def test_dogear_key_matches_the_plugin(self):
        # bridge_annotations.lua buildKey(datetime, page, true): md5("<datetime>|<normalized page>|dogear")
        expected = hashlib.md5(b"2026-12-01 09:00:00|/body/p[5]/text()|dogear").hexdigest()
        self.assertEqual(self.db.compute_annotation_key("2026-12-01 09:00:00", "/body/p[5]/text().0", point=True),
                         expected)

    def test_dogear_and_highlight_at_one_spot_stay_two_annotations(self):
        mark, highlight = self.dogear(), self.highlight()
        self.exchange("kobo", [highlight])
        self.exchange("kindle", [mark])
        rows = self.rows()
        self.assertEqual(len(rows), 2)
        kept = next(r for r in rows if r.pos1)
        self.assertEqual((kept.drawer, kept.text), ("lighten", highlight["text"]))
        self.exchange("kindle", keys=[self.key(highlight)], complete=True)
        self.assertEqual({bool(r.pos1): r.deleted for r in self.rows()}, {True: False, False: True})

    def test_server_labels_dogears_and_their_tombstones(self):
        self.exchange("kobo", [self.dogear()])
        self.exchange("kobo", [self.highlight(when="2026-12-01 09:30:00")])
        adds = self.exchange("kindle")["add"]
        self.assertEqual(sorted(a.get("kind", "") for a in adds), ["", "point"])
        self.db.ack_koreader_annotations(self.user.id, "kindle", [{
            "hash": DOC, "applied": [{"serverId": a["serverId"], "version": a["version"]} for a in adds]}])
        self.exchange("kobo", complete=True)
        deletes = self.exchange("kindle")["delete"]
        point = next(d for d in deletes if d.get("kind") == "point")
        plain = next(d for d in deletes if "kind" not in d)
        self.assertEqual(point["pos0"], self.dogear()["pos0"])
        self.assertEqual(set(plain), {"serverId", "datetime"})

    def test_key_list_without_points_complete_keeps_dogears(self):
        self.exchange("kobo", [self.dogear()])
        self.exchange("kobo", complete=True, points_complete=False)
        self.assertFalse(self.rows()[0].deleted)

    def test_dogears_from_two_devices_on_one_page_stay_two(self):
        self.exchange("kobo", [self.dogear(note="kobo note")])
        self.exchange("kindle", [self.dogear(when="2026-12-02 09:00:00", note="kindle note")])
        self.assertEqual(sorted(r.note for r in self.rows()), ["kindle note", "kobo note"])

    def test_spoke_pull_cannot_claim_a_dogear(self):
        mark = self.dogear()
        self.exchange("kobo", [mark])
        rng = sentence_range(self.parser, "book.epub", self.offset)
        self.db.apply_spoke_annotations(self.user.id, DOC, "@bookorbit", adds=[{
            "serverId": 501, "version": 1, "datetime": mark["datetime"], "posFormat": "xpointer",
            "drawer": "lighten", "pos0": mark["pos0"], "pos1": rng["pos1"], "text": rng["text"]}],
            edits=[], deletes=[])
        point = next(r for r in self.rows() if not r.pos1)
        self.assertEqual((point.text, point.bookorbit_server_id, point.source_device), ("in Chapter 1", None, "kobo"))

    def test_dogears_never_reach_highlight_only_spokes(self):
        self.exchange("kobo", [self.dogear()])
        self.add_highlight(DOC, when="2026-12-01 09:30:00")
        point_id = next(r.id for r in self.rows() if r.pos1 is None)
        state = self.db.get_annotation_spoke_state(self.user.id, DOC, "@bookorbit")
        self.assertEqual(len(state["keys"]), 1)
        self.assertNotIn(point_id, [c["_id"] for c in state["changes"]])
        self.assertNotIn(point_id, self.db.get_unacked_annotation_versions(self.user.id, DOC, "@readest"))
        with self.db.get_session() as session:
            session.query(KoreaderAnnotation).filter_by(id=point_id).one().deleted = True
            session.commit()
        self.db.ack_annotation_versions(self.user.id, "@readest", {point_id: 1})
        self.assertEqual(self.db.get_unacked_annotation_tombstones(self.user.id, DOC, "@readest"), [])


class TestDogearToAudio(DogearCase):
    def run_rev(self, creds=None):
        return super().run_rev(creds or {REV_KEY: "true", POINTS_KEY: "true"})

    def test_stored_dogear_stays_out_of_audio_when_dogear_sync_is_off(self):
        self.exchange("kobo", [self.dogear()])
        self.assertFalse(self.run_rev({REV_KEY: "true", POINTS_KEY: "false"}))
        self.assertEqual(FakeBO.created, [])

    def mirror(self):
        """BookOrbit now lists what we created."""
        FakeBO.bookmarks = [{"id": c[1], "positionMs": c[2], "title": c[3], "note": c[4]} for c in FakeBO.created]

    def page_title(self):
        char = self.parser.resolve_xpath_to_index("book.epub", self.dogear()["pos0"])
        return bookmark_title(self.full_text[char:char + 120]), char

    def test_dogear_becomes_an_audio_bookmark_titled_from_the_page(self):
        self.exchange("kobo", [self.dogear()])
        self.assertTrue(self.run_rev())
        title, char = self.page_title()
        self.assertEqual(self.char_seen, [("b1", char, True)])
        self.assertEqual([c[3] for c in FakeBO.created], [title])

    def test_dogear_from_a_linked_copy_is_not_placed_in_the_primary_epub(self):
        copy = "e" * 32
        self.db.save_kosync_document(KosyncDocument(copy, linked_abs_id="b1", user_id=self.user.id))
        self.db.exchange_koreader_annotations(self.user.id, "kobo", [{
            "hash": copy, "keys": [], "keysComplete": False, "pointsComplete": False,
            "changes": [self.dogear()]}], points=True)
        self.assertFalse(self.run_rev())
        self.assertEqual(FakeBO.created, [])
        self.assertEqual(self.char_seen, [])

    def test_title_stays_put_and_a_note_edit_updates(self):
        self.exchange("kobo", [self.dogear()])
        self.run_rev()
        self.mirror()
        self.run_rev()
        self.assertEqual(FakeBO.updated, [])
        self.exchange("kobo", [self.dogear(note="why", datetimeUpdated="2026-12-01 10:00:00")])
        self.run_rev()
        self.assertEqual([(u[2], u[3]) for u in FakeBO.updated], [(self.page_title()[0], "why")])

    def test_removed_dogear_deletes_its_audio_bookmark(self):
        entry = self.dogear()
        self.exchange("kobo", [entry])
        self.run_rev()
        self.mirror()
        self.exchange("kobo", complete=True)
        self.run_rev()
        self.assertEqual(len(FakeBO.deleted), 1)


class TestNegotiationRoute(unittest.TestCase):
    def fake_db(self, creds, primary_admin=False):
        return SimpleNamespace(get_user_credentials=lambda _uid: creds,
                               get_user=lambda uid: SimpleNamespace(id=uid, is_admin=primary_admin),
                               is_primary_admin=lambda _uid: primary_admin)

    def test_setting_is_read_per_reader_and_off_by_default(self):
        creds = {}
        with patch.object(kosync_server, "_database_service", self.fake_db(creds)):
            self.assertFalse(kosync_server._native_bookmark_sync_enabled(1))
            for spelling in ("true", "on"):
                creds[POINTS_KEY] = spelling
                self.assertTrue(kosync_server._native_bookmark_sync_enabled(1))

    def test_reader_does_not_inherit_the_admin_value(self):
        with patch.dict(os.environ, {POINTS_KEY: "true"}):
            with patch.object(kosync_server, "_database_service", self.fake_db({})):
                self.assertFalse(kosync_server._native_bookmark_sync_enabled(2))
            with patch.object(kosync_server, "_database_service", self.fake_db({}, primary_admin=True)):
                self.assertTrue(kosync_server._native_bookmark_sync_enabled(1))


if __name__ == "__main__":
    unittest.main()
