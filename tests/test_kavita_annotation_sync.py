"""Kavita annotation spoke: hub highlights <-> a reader's Kavita annotations."""

import json
import unittest
from unittest.mock import MagicMock, patch

from src.api.kavita_client import KavitaClient
from src.services.kavita_annotation_sync import (
    KavitaAnnotationSync,
    _version,
    kavita_element,
    kavita_path,
    kavita_span,
    plain_note,
    quill_note,
)
from src.utils.bookfusion_offsets import BookFusionOffsetMapper
from src.utils.sentence_range import sentence_range
from tests.test_audio_bookmark_sync import DOC, TARGET, SyncCase

OWNER = 5


class FakeKavita:
    """One Kavita server's annotations for chapter 73 (the fixture book)."""

    annotations: list = []
    created: list = []
    updated: list = []
    deleted: list = []
    list_ok = True
    lose_reply = False
    lose_update_reply = False
    fail_update = False
    during_update = None
    owner = OWNER
    chapter_created = "2026-01-01T00:00:00"
    clock = 0
    chapter = {"id": "73", "series_id": "17", "library_id": "9", "koreader_hash": DOC}

    def __init__(self, credentials=None):
        pass

    @staticmethod
    def tick():
        FakeKavita.clock += 1
        return f"2026-12-03T14:48:{FakeKavita.clock:02d}.49"

    def is_configured(self):
        return True

    def get_own_user_id(self):
        return FakeKavita.owner

    def find_book_by_koreader_hash(self, doc_hash):
        return FakeKavita.chapter if doc_hash == DOC else None

    def get_chapter(self, chapter_id):
        return {"id": int(chapter_id), "volumeId": 44, "createdUtc": FakeKavita.chapter_created}

    def list_annotations(self, chapter_id):
        return [dict(a) for a in FakeKavita.annotations] if FakeKavita.list_ok else None

    def create_annotation(self, dto):
        now = FakeKavita.tick()
        stored = {**dto, "id": 900 + len(FakeKavita.created), "ownerUserId": FakeKavita.owner,
                  "createdUtc": now, "lastModifiedUtc": now}
        FakeKavita.created.append(stored)
        FakeKavita.annotations.append(stored)
        return None if FakeKavita.lose_reply else dict(stored)

    def update_annotation(self, dto):
        FakeKavita.updated.append(dto)
        if FakeKavita.fail_update:
            return None
        if FakeKavita.during_update:
            FakeKavita.during_update()
        stored = next(a for a in FakeKavita.annotations if a["id"] == dto["id"])
        stored.update(comment=dto["comment"], commentHtml=dto["commentHtml"], lastModifiedUtc=FakeKavita.tick())
        return None if FakeKavita.lose_update_reply else dict(stored)

    def delete_annotation(self, annotation_id):
        FakeKavita.deleted.append(annotation_id)
        FakeKavita.annotations = [a for a in FakeKavita.annotations if a["id"] != annotation_id]
        return True


def remote(**kw):
    """An annotation as Kavita's own reader stores it, on the fixture's target sentence."""
    item = {"id": 7, "xPath": "//body/p[1]", "endingXPath": "//body/p[1]", "selectedText": TARGET,
            "highlightCount": len(TARGET), "pageNumber": 1, "ownerUserId": OWNER, "comment": "",
            "commentPlainText": "", "chapterTitle": "Two", "createdUtc": "2026-12-01T09:00:00",
            "lastModifiedUtc": "2026-12-01T09:00:00"}
    item.update(kw)
    return item


def kavita_edit(annotation_id, note):
    """The reader edits a note in Kavita's own reader."""
    stored = next(a for a in FakeKavita.annotations if a["id"] == annotation_id)
    stored.update(comment=quill_note(note)[0], lastModifiedUtc=FakeKavita.tick())


class KavitaCase(SyncCase):
    def setUp(self):
        super().setUp()
        FakeKavita.annotations, FakeKavita.created, FakeKavita.updated, FakeKavita.deleted = [], [], [], []
        FakeKavita.list_ok, FakeKavita.lose_reply, FakeKavita.owner = True, False, OWNER
        FakeKavita.lose_update_reply, FakeKavita.during_update = False, None
        FakeKavita.fail_update = False
        FakeKavita.chapter_created, FakeKavita.clock = "2026-01-01T00:00:00", 0
        patcher = patch("src.services.kavita_annotation_sync.KavitaClient", FakeKavita)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.kavita = KavitaAnnotationSync(self.db, self.parser)
        self.sentence = sentence_range(self.parser, "book.epub", self.offset)
        self.mapper = BookFusionOffsetMapper(1, self.spine[1]["content"])
        self.chapter = "".join(s.text for s in self.mapper.spans)

    def run_kavita(self, on="true"):
        return self.kavita.sync_user(self.user.id, {"KAVITA_ANNOTATION_SYNC": on})

    def pointers(self, start, end):
        """KOReader's (pos0, pos1) for chapter offsets [start, end)."""
        last = self.mapper.offset_to_xpointer(end - 1)
        head, offset = last.rsplit(".", 1)
        return self.mapper.offset_to_xpointer(start), f"{head}.{int(offset) + 1}"

    def hub_highlight(self, pos0=None, pos1=None, text=None, note=None, when="2026-12-01 08:00:00",
                      updated=None):
        change = {"datetime": when, "posFormat": "xpointer", "drawer": "lighten",
                  "pos0": pos0 or self.sentence["pos0"], "pos1": pos1 or self.sentence["pos1"],
                  "text": text or self.sentence["text"], "note": note}
        if updated:
            change["datetimeUpdated"] = updated
        self.db.exchange_koreader_annotations(self.user.id, "kobo", [{
            "hash": DOC, "keys": [], "keysComplete": False, "changes": [change]}])

    def hub_delete_all(self):
        self.db.exchange_koreader_annotations(self.user.id, "kobo", [{
            "hash": DOC, "keys": [], "keysComplete": True, "changes": []}])

    def kavita_notes(self):
        return {a["id"]: plain_note(a) for a in FakeKavita.annotations}


class TestPaths(unittest.TestCase):
    def test_koreader_xpointers_map_to_kavitas_element_paths(self):
        self.assertEqual(kavita_path("/body/DocFragment[14]/body/div/p[7]/text()[2].754"), (13, "//body/div[1]/p[7]"))
        self.assertEqual(kavita_path("/body/DocFragment[18]/body/div/div/h1.0"), (17, "//body/div[1]/div[1]/h1[1]"))
        self.assertIsNone(kavita_path("/body/DocFragment[3]/body/text().5"))
        self.assertIsNone(kavita_path("#_doc_fragment_3"))

    def test_kavita_id_paths_resolve_the_way_kavita_resolves_them(self):
        mapper = BookFusionOffsetMapper(0, '<html><body><div id="C1"><p>a</p><p>b</p></div></body></html>')
        self.assertEqual(kavita_element(mapper, 'id("c1")').tag, "div", "Kavita lowercases; ids match any case")
        self.assertEqual(kavita_element(mapper, 'id("C1")/p[2]').text, "b")
        self.assertIsNone(kavita_element(mapper, 'id("missing")'))

    def test_comment_text_is_not_part_of_kavitas_text(self):
        mapper = BookFusionOffsetMapper(0, "<html><body><p>al<!--marker-->pha</p></body></html>")
        self.assertEqual(kavita_span(mapper, "//body/p[1]", "//body/p[1]", "alpha"), (0, 5))

    def test_multi_element_text_is_found_across_the_blocks_kavita_joins(self):
        mapper = BookFusionOffsetMapper(0, "<html><body><p>alpha</p><p>beta <em>x</em></p></body></html>")
        self.assertEqual(kavita_span(mapper, "//body/p[1]", "//body/p[2]/em[1]", "alpha\n\nbeta"), (0, 9))
        self.assertIsNone(kavita_span(mapper, "//body/p[1]", "//body/p[1]", "alpha beta"),
                          "a single-element annotation is searched inside that element only")

    def test_notes_use_kavitas_quill_format_both_ways(self):
        comment, comment_html = quill_note("line one\nline <two>")
        self.assertEqual(json.loads(comment), {"ops": [{"insert": "line one\nline <two>\n"}]})
        self.assertEqual(comment_html, "<p>line one</p><p>line &lt;two&gt;</p>")
        self.assertEqual(plain_note({"comment": comment}), "line one\nline <two>")
        self.assertEqual(plain_note({"comment": "", "commentPlainText": "typed"}), "typed")

    def test_edits_within_one_second_are_different_versions(self):
        self.assertNotEqual(_version({"lastModifiedUtc": "2026-12-03T14:48:43.49"}),
                            _version({"lastModifiedUtc": "2026-12-03T14:48:43.5"}))


class TestKavitaPush(KavitaCase):
    def test_hub_highlight_is_created_the_way_kavitas_reader_writes_one(self):
        self.hub_highlight(note="why")
        self.assertTrue(self.run_kavita())
        dto = FakeKavita.created[0]
        self.assertEqual((dto["xPath"], dto["endingXPath"], dto["pageNumber"]), ("//body/p[1]", "//body/p[1]", 1))
        self.assertEqual((dto["chapterId"], dto["volumeId"], dto["seriesId"], dto["libraryId"]), (73, 44, 17, 9))
        self.assertEqual((dto["selectedText"], dto["highlightCount"]), (TARGET, len(TARGET)))
        self.assertEqual(plain_note(dto), "why")
        self.assertEqual(self.rows()[0].kavita_annotation_id, 900)
        self.run_kavita()
        self.assertEqual(len(FakeKavita.created), 1, "a pushed highlight is not pushed again or pulled back")

    def test_highlight_kavita_would_place_on_an_earlier_copy_is_skipped(self):
        second = self.chapter.index("ra", self.chapter.index("ra") + 1)  # pa[ra]g[ra]ph: the second "ra"
        self.hub_highlight(*self.pointers(second, second + 2), text="ra")
        with self.assertLogs("src.services.kavita_annotation_sync", "DEBUG") as logs:
            self.run_kavita()
        self.assertEqual(FakeKavita.created, [])
        self.assertIn("Kavita highlight skipped: anchor unavailable", "\n".join(logs.output))

    def test_highlight_across_paragraphs_is_sent_as_kavita_joins_them(self):
        start, end = self.chapter.index("Afterwards"), self.chapter.index("A second") + len("A second")
        self.hub_highlight(*self.pointers(start, end), text="Afterwards they left. A second")
        self.run_kavita()
        dto = FakeKavita.created[0]
        self.assertEqual((dto["xPath"], dto["endingXPath"], dto["selectedText"]),
                         ("//body/p[1]", "//body/p[2]", "Afterwards they left. A second"))
        self.assertEqual(kavita_span(self.mapper, dto["xPath"], dto["endingXPath"], dto["selectedText"]),
                         (start, end))

    def test_unplaceable_highlights_do_not_starve_later_ones(self):
        second = self.chapter.index("ra", self.chapter.index("ra") + 1)
        for minute in ("01", "02"):
            self.hub_highlight(*self.pointers(second, second + 2), text="ra", when=f"2026-12-01 07:{minute}:00")
        self.hub_highlight()
        real_state = self.db.get_annotation_spoke_state

        def unplaceable_first(*args, **kwargs):
            state = real_state(*args, **kwargs)
            state["changes"].sort(key=lambda change: change["text"] == TARGET)
            return state

        with patch("src.services.kavita_annotation_sync._MAX_PUSH_PER_BOOK", 1), \
                patch.object(self.db, "get_annotation_spoke_state", unplaceable_first):
            self.run_kavita()
        self.assertEqual([a["selectedText"] for a in FakeKavita.created], [TARGET])

    def test_hub_note_edit_updates_and_hub_delete_deletes(self):
        self.hub_highlight(note="first")
        self.run_kavita()
        self.hub_highlight(note="second", updated="2026-12-01 08:30:00")
        self.run_kavita()
        self.assertEqual([plain_note(u) for u in FakeKavita.updated], ["second"])
        self.assertEqual(FakeKavita.updated[0]["xPath"], "//body/p[1]", "an update resends Kavita's own record")
        self.hub_delete_all()
        self.run_kavita()
        self.assertEqual(FakeKavita.deleted, [900])

    def test_next_hub_edit_survives_kavitas_reply_to_the_last_one(self):
        self.hub_highlight(note="first")
        self.run_kavita()
        self.hub_highlight(note="second", updated="2026-12-01 08:30:00")
        self.run_kavita()
        self.hub_highlight(note="third", updated="2026-12-01 08:40:00")
        self.run_kavita()
        self.assertEqual(self.rows()[0].note, "third")
        self.assertEqual(self.kavita_notes(), {900: "third"})

    def test_lost_create_reply_links_instead_of_duplicating(self):
        self.hub_highlight(note="why")
        FakeKavita.lose_reply = True
        self.run_kavita()
        FakeKavita.lose_reply = False
        self.run_kavita()
        self.run_kavita()
        self.assertEqual(len(FakeKavita.annotations), 1)
        self.assertEqual([(r.kavita_annotation_id, r.deleted) for r in self.rows()], [(900, False)])

    def test_off_by_default(self):
        self.hub_highlight()
        self.assertFalse(self.run_kavita(on="false"))
        self.assertEqual(FakeKavita.created, [])


class TestKavitaConflicts(KavitaCase):
    def test_kavita_edit_after_hub_delete_keeps_the_highlight(self):
        self.hub_highlight(note="hub")
        self.run_kavita()
        kavita_edit(900, "kept in kavita")
        self.hub_delete_all()
        self.run_kavita()
        self.assertEqual(FakeKavita.deleted, [])
        self.assertEqual([(r.deleted, r.note, r.kavita_annotation_id) for r in self.rows()],
                         [(True, "hub", None), (False, "kept in kavita", 900)])
        self.hub_delete_all()  # the Kobo's next complete list never had the restored highlight
        self.assertFalse(self.rows()[1].deleted, "restored as a new highlight, so devices take it as an add")

    def test_unmapped_kavita_edit_is_not_overwritten_by_a_pending_hub_note(self):
        self.hub_highlight(note="hub")
        self.run_kavita()
        kavita_edit(900, "kavita")
        self.hub_highlight(note="hub2", updated="2026-12-01 08:30:00")
        with patch.object(self.kavita._offsets, "mapper_for_chapter", return_value=None):
            self.run_kavita()
        self.assertEqual((FakeKavita.updated, self.kavita_notes()), ([], {900: "kavita"}))
        self.run_kavita()
        self.assertEqual((self.rows()[0].note, FakeKavita.updated), ("kavita", []))

    def test_unmapped_kavita_edit_is_not_deleted_by_a_pending_hub_delete(self):
        self.hub_highlight(note="hub")
        self.run_kavita()
        kavita_edit(900, "kavita")
        self.hub_delete_all()
        with patch.object(self.kavita._offsets, "mapper_for_chapter", return_value=None):
            self.run_kavita()
        self.assertEqual(FakeKavita.deleted, [])
        self.run_kavita()
        self.assertEqual([(r.deleted, r.note) for r in self.rows()], [(True, "hub"), (False, "kavita")])

    def test_dismissed_audiobook_copy_leaves_kavita_even_after_a_kavita_edit(self):
        self.run_sync()  # a BookOrbit bookmark becomes a generated hub highlight
        self.run_kavita()
        kavita_edit(900, "edited in kavita")
        from src.db.models import KoreaderAnnotation
        with self.db.get_session() as session:
            row = session.query(KoreaderAnnotation).one()
            row.deleted, row.version = True, row.version + 1
            session.commit()
        with self.assertLogs("src.services.kavita_annotation_sync", "DEBUG") as logs,                 patch.object(self.kavita._offsets, "mapper_for_chapter", return_value=None):
            self.run_kavita()
        self.assertEqual(FakeKavita.deleted, [900])
        self.assertTrue(self.rows()[0].deleted)
        self.assertNotIn("keeping Kavita's copy", "\n".join(logs.output))

    def test_lost_update_reply_does_not_undo_the_next_hub_edit(self):
        self.hub_highlight(note="first")
        self.run_kavita()
        FakeKavita.lose_update_reply = True
        self.hub_highlight(note="second", updated="2026-12-01 08:30:00")
        self.run_kavita()
        FakeKavita.lose_update_reply = False
        self.hub_highlight(note="third", updated="2026-12-01 08:40:00")
        self.run_kavita()
        self.assertEqual((self.rows()[0].note, self.kavita_notes()), ("third", {900: "third"}))

    def test_failed_update_never_hides_a_later_kavita_edit(self):
        self.hub_highlight(note="first")
        self.run_kavita()
        FakeKavita.fail_update = True
        self.hub_highlight(note="second", updated="2026-12-01 08:30:00")
        self.run_kavita()
        FakeKavita.fail_update = False
        kavita_edit(900, "kavita's")
        self.run_kavita()
        self.assertEqual((self.rows()[0].note, self.kavita_notes()), ("kavita's", {900: "kavita's"}))

    def test_hub_edit_during_an_update_is_sent_next(self):
        self.hub_highlight(note="first")
        self.run_kavita()
        self.hub_highlight(note="second", updated="2026-12-01 08:30:00")
        FakeKavita.during_update = lambda: self.hub_highlight(note="third", updated="2026-12-01 08:40:00")
        self.run_kavita()
        FakeKavita.during_update = None
        self.run_kavita()
        self.assertEqual(self.kavita_notes(), {900: "third"})

    def test_unreadable_kavita_revision_never_authorises_a_delete(self):
        self.hub_highlight()
        self.run_kavita()
        FakeKavita.annotations[0]["lastModifiedUtc"] = "garbled"
        self.hub_delete_all()
        self.run_kavita()
        self.assertEqual(FakeKavita.deleted, [])
        self.assertEqual([r.deleted for r in self.rows()], [True], "an unreadable revision is not an edit either")

    def test_switching_kavita_account_relinks_instead_of_deleting(self):
        self.hub_highlight(note="mine")
        self.run_kavita()
        FakeKavita.owner, FakeKavita.annotations = OWNER + 1, []
        self.run_kavita()
        self.assertEqual([(r.deleted, r.kavita_annotation_id) for r in self.rows()], [(False, 901)])
        FakeKavita.chapter_created, FakeKavita.annotations = "2026-06-01T00:00:00", []  # Kavita reinstalled
        self.run_kavita()
        self.assertEqual([(r.deleted, r.kavita_annotation_id) for r in self.rows()], [(False, 902)])

    def test_same_copy_written_differently_keeps_its_links(self):
        self.hub_highlight()
        self.run_kavita()
        FakeKavita.chapter_created = "2026-01-01T00:00:00.000Z"
        self.hub_delete_all()
        self.run_kavita()
        self.assertEqual(FakeKavita.deleted, [900])

    def test_link_saved_without_its_copy_still_delivers_a_delete(self):
        self.hub_highlight()
        self.run_kavita()
        self.db.set_annotation_spoke_fields(self.user.id, {self.rows()[0].id: {"kavita_binding": None}})
        self.hub_delete_all()
        self.run_kavita()
        self.assertEqual(FakeKavita.deleted, [900])

    def test_independent_kavita_highlight_on_the_same_text_keeps_its_note(self):
        self.hub_highlight(note="hub")
        FakeKavita.annotations = [remote(comment=quill_note("kavita")[0])]
        self.run_kavita()
        self.run_kavita()
        self.assertEqual((FakeKavita.updated, self.kavita_notes()[7]), ([], "kavita"))
        self.assertEqual(sorted(r.note for r in self.rows()), ["hub", "kavita"])

    def test_lost_create_then_hub_delete_removes_the_kavita_copy(self):
        self.hub_highlight()
        FakeKavita.lose_reply = True
        self.run_kavita()
        FakeKavita.lose_reply = False
        self.hub_delete_all()
        self.run_kavita()
        self.assertEqual((FakeKavita.annotations, [r.deleted for r in self.rows()]), ([], [True]))

    def test_cap_counts_deletes_too(self):
        for n, phrase in enumerate(("Intro line here.", "Afterwards they left.", "A second paragraph ends the book.")):
            start = self.chapter.index(phrase)
            self.hub_highlight(*self.pointers(start, start + len(phrase)), text=phrase,
                               when=f"2026-12-01 07:0{n}:00")
        self.run_kavita()
        self.hub_delete_all()
        with patch("src.services.kavita_annotation_sync._MAX_PUSH_PER_BOOK", 1):
            self.run_kavita()
        self.assertEqual(len(FakeKavita.deleted), 1)


class TestKavitaPull(KavitaCase):
    def test_reader_kavita_highlight_lands_on_the_same_sentence(self):
        FakeKavita.annotations = [remote(comment=quill_note("from kavita")[0])]
        self.assertTrue(self.run_kavita())
        row = self.rows()[0]
        self.assertEqual((row.pos0, row.pos1), (self.sentence["pos0"], self.sentence["pos1"]))
        self.assertEqual((row.note, row.chapter, row.datetime, row.source_device),
                         ("from kavita", "Two", "2026-12-01 09:00:00", "@kavita"))
        self.run_kavita()
        self.assertEqual(FakeKavita.created, [], "a pulled highlight is never pushed back")

    def test_same_words_in_two_paragraphs_stay_two_highlights(self):
        FakeKavita.annotations = [
            remote(id=7, selectedText="the", comment=quill_note("one")[0]),
            remote(id=8, xPath="//body/p[2]", endingXPath="//body/p[2]", selectedText="the",
                   comment=quill_note("two")[0]),
        ]
        self.run_kavita()
        self.run_kavita()
        rows = {r.kavita_annotation_id: r for r in self.rows()}
        self.assertEqual({k: r.note for k, r in rows.items()}, {7: "one", 8: "two"})
        self.assertNotEqual(rows[7].pos0, rows[8].pos0)
        self.assertEqual(rows[8].pos0, self.mapper.offset_to_xpointer(self.chapter.index("the book")))

    def test_highlights_starting_together_in_one_second_stay_apart(self):
        FakeKavita.annotations = [remote(id=7), remote(id=8, selectedText="The café", comment=quill_note("short")[0])]
        self.run_kavita()
        self.run_kavita()
        rows = {r.kavita_annotation_id: r for r in self.rows()}
        self.assertEqual(sorted(rows), [7, 8])
        self.assertNotEqual(rows[7].pos1, rows[8].pos1)
        self.assertEqual(rows[8].note, "short")

    def test_pulled_highlight_never_shares_a_second_with_another_highlight(self):
        start = self.chapter.index("Afterwards")
        pos0, pos1 = self.pointers(start, start + len("Afterwards"))
        self.hub_highlight(pos0=pos0, pos1=pos1, text="Afterwards", when="2026-12-01 09:00:00")
        FakeKavita.annotations = [remote(createdUtc="2026-12-01T09:00:00")]
        self.run_kavita()
        pulled = next(r for r in self.rows() if r.kavita_annotation_id == 7)
        self.assertNotEqual(pulled.datetime, "2026-12-01 09:00:00",
                            "devices match a highlight by a timestamp unique in the book")

    def test_highlight_across_paragraphs_is_pulled_whole(self):
        start, end = self.chapter.index("Afterwards"), self.chapter.index("A second") + len("A second")
        FakeKavita.annotations = [remote(xPath="//body/p[1]", endingXPath="//body/p[2]",
                                         selectedText="Afterwards they left.\n\nA second")]
        self.run_kavita()
        self.assertEqual((self.rows()[0].pos0, self.rows()[0].pos1), self.pointers(start, end))

    def test_shared_kavita_annotation_never_enters_this_readers_hub(self):
        FakeKavita.annotations = [remote(ownerUserId=OWNER + 1)]
        self.run_kavita()
        self.assertEqual(self.rows(), [])

    def test_kavita_note_edit_and_delete_reach_the_hub(self):
        FakeKavita.annotations = [remote()]
        self.run_kavita()
        FakeKavita.annotations = [remote(comment=quill_note("edited")[0], lastModifiedUtc="2026-12-02T09:00:00")]
        self.run_kavita()
        self.assertEqual(self.rows()[0].note, "edited")
        FakeKavita.annotations = []
        self.run_kavita()
        self.assertTrue(self.rows()[0].deleted)

    def test_unreadable_list_deletes_nothing_and_pushes_nothing(self):
        FakeKavita.annotations = [remote()]
        self.run_kavita()
        self.hub_highlight(when="2026-12-01 07:00:00")
        FakeKavita.list_ok = False
        self.run_kavita()
        self.assertFalse(any(r.deleted for r in self.rows()))
        self.assertEqual(FakeKavita.created, [])

    def test_book_whose_kavita_file_differs_is_left_alone(self):
        with patch.object(FakeKavita, "find_book_by_koreader_hash", lambda self, h: None):
            self.hub_highlight()
            self.assertFalse(self.run_kavita())
        self.assertEqual(FakeKavita.created, [])


class TestKavitaClientAnnotations(unittest.TestCase):
    def client(self, *responses):
        client = KavitaClient(credentials={"KAVITA_ENABLED": "true", "KAVITA_SERVER": "http://k.test",
                                           "KAVITA_API_KEY": "key"})
        client.session.request = MagicMock(side_effect=list(responses))
        return client

    @staticmethod
    def response(status=200, payload=None):
        r = MagicMock(status_code=status)
        r.json.return_value = payload
        return r

    def test_list_is_none_unless_every_item_has_an_id_owner_and_revision(self):
        own = {"id": 1, "ownerUserId": 5, "lastModifiedUtc": "2026-12-03T15:00:00"}
        for broken in ({"id": None}, {"ownerUserId": None}, {"ownerUserId": ""}, {"id": True},
                       {"lastModifiedUtc": None}):
            self.assertIsNone(self.client(self.response(payload=[own, {**own, **broken}])).list_annotations(73),
                              broken)
        self.assertIsNone(self.client(self.response(500)).list_annotations(73))
        self.assertEqual(self.client(self.response(payload=[own])).list_annotations(73), [own])

    def test_update_returns_kavitas_stored_copy(self):
        stored = {"id": 9, "lastModifiedUtc": "2026-12-03T15:00:00.12"}
        self.assertEqual(self.client(self.response(payload=stored)).update_annotation({"id": 9}), stored)
        self.assertIsNone(self.client(self.response(400)).update_annotation({"id": 9}))

    def test_delete_treats_an_id_kavita_no_longer_has_as_deleted(self):
        self.assertTrue(self.client(self.response(400)).delete_annotation(9))
        self.assertFalse(self.client(self.response(500)).delete_annotation(9))

    def test_own_user_id_comes_from_the_account(self):
        client = self.client(self.response(payload={"id": 5, "username": "r"}))
        self.assertEqual(client.get_own_user_id(), 5)
        self.assertEqual(client.session.request.call_args.args[:2], ("GET", "http://k.test/api/Account"))


if __name__ == "__main__":
    unittest.main()
