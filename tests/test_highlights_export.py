"""
Highlights outside the sync hub: the book page's highlight list and Markdown
download, and the per-reader Markdown export spoke.
"""


import hashlib
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent.parent))

os.environ.setdefault("DATA_DIR", "test_data")
os.environ.setdefault("BOOKS_DIR", "test_data")

DOC = "a" * 32
DOC_2 = "b" * 32
DOC_LOOSE = "c" * 32


def _row(pos0, text="words", note=None, chapter=None, pageno=None, color=None,
         drawer="lighten", datetime="2026-07-01 10:00:00", deleted=False):
    return SimpleNamespace(pos0=pos0, pos1=pos0, text=text, note=note, chapter=chapter, pageno=pageno,
                           color=color, drawer=drawer, datetime=datetime, deleted=deleted,
                           source_device="kobo")


def _entry(pos0, text, datetime="2026-07-01 10:00:00", **kw):
    entry = {"datetime": datetime, "drawer": "lighten", "posFormat": "xpointer",
             "pos0": pos0, "pos1": pos0, "text": text}
    entry.update(kw)
    return entry


class TestMarkdownFormatting(unittest.TestCase):
    def test_reading_order_follows_the_book_not_the_clock(self):
        from src.services.highlights_markdown import ordered_highlights
        rows = [
            _row("/body/DocFragment[10]/body/p[1]/text().0", text="tenth", datetime="2026-01-01 00:00:00"),
            _row("/body/DocFragment[2]/body/p[12]/text().5", text="second-late", datetime="2026-01-02 00:00:00"),
            _row("/body/DocFragment[2]/body/p[3]/text().40", text="second-mid", datetime="2026-01-03 00:00:00"),
            _row("/body/DocFragment[2]/body/p[3]/text().7", text="second-early", datetime="2026-01-04 00:00:00"),
            _row("/body/DocFragment[2]/body/p[3]/text().9", text="gone", deleted=True),
            _row("/body/DocFragment[2]/body/p[4]/text().0", text="", note=""),
        ]
        self.assertEqual(
            [r.text for r in ordered_highlights(rows)],
            ["second-early", "second-mid", "second-late", "tenth"],
        )

    def test_page_bookmarks_and_audio_bookmark_copies_are_not_highlights(self):
        from src.services.highlights_markdown import ordered_highlights
        from src.utils.audio_bookmark_sources import ABS_AUDIO_SOURCE
        dog_ear = _row("/body/DocFragment[1]/p[1]/text().0", text="page bookmark", drawer=None)
        dog_ear.pos1 = None
        listened = _row("/body/DocFragment[1]/p[2]/text().0", text="from a listening bookmark")
        listened.source_device = ABS_AUDIO_SOURCE
        kept = _row("/body/DocFragment[1]/p[3]/text().0", text="chosen quote")
        self.assertEqual([r.text for r in ordered_highlights([dog_ear, listened, kept])], ["chosen quote"])

    def test_rows_without_xpointer_sort_after_by_page(self):
        from src.services.highlights_markdown import ordered_highlights
        rows = [_row("", text="pdf-9", pageno=9), _row("", text="pdf-2", pageno=2),
                _row("/body/DocFragment[50]/p/text().0", text="epub")]
        self.assertEqual([r.text for r in ordered_highlights(rows)], ["epub", "pdf-2", "pdf-9"])

    def test_render_groups_chapters_and_keeps_reader_text_inert(self):
        from src.services.highlights_markdown import render_highlights
        rows = [
            _row("/body/DocFragment[1]/p[1]/text().0", text="First line\n# not a heading\n===",
                 chapter="One", pageno=3, color="Yellow"),
            _row("/body/DocFragment[1]/p[2]/text().0", text="Second", note="- my note\nmore",
                 chapter="One", drawer="underscore"),
            _row("/body/DocFragment[2]/p[1]/text().0", text="Third", chapter="Two"),
        ]
        md = render_highlights(rows)
        self.assertEqual(md.count("## One"), 1)
        self.assertIn("## Two", md)
        self.assertIn("> First line\n> \\# not a heading\n> \\=\\=\\=", md)
        self.assertIn("*p\\. 3 · yellow · 2026\\-07\\-01*", md)
        self.assertIn("**Note:** \\- my note  \nmore", md)
        self.assertIn("underline", md)
        self.assertLess(md.index("First line"), md.index("Second"))
        self.assertLess(md.index("Second"), md.index("Third"))

    def test_managed_file_keeps_the_readers_own_text(self):
        from src.services.highlights_markdown import MANAGED_END, MANAGED_START, render_managed_file
        rows = [_row("/body/DocFragment[1]/p[1]/text().0", text="Old")]
        first = render_managed_file(None, "Title", "Author", rows)
        self.assertTrue(first.startswith("# Title\n\n*Author*\n\n" + MANAGED_START))

        edited = first.replace("# Title", "# Title\n\nMy thoughts above.") + "\nMy thoughts below.\n"
        rows = [_row("/body/DocFragment[1]/p[1]/text().0", text="New")]
        second = render_managed_file(edited, "Title", "Author", rows)
        self.assertIn("My thoughts above.", second)
        self.assertIn("My thoughts below.", second)
        self.assertIn("> New", second)
        self.assertNotIn("> Old", second)

        emptied = render_managed_file(second, "Title", "Author", [])
        self.assertNotIn(MANAGED_START, emptied)
        self.assertNotIn(MANAGED_END, emptied)
        self.assertIn("My thoughts below.", emptied)

    def test_managed_file_preserves_external_bytes_and_new_reader_metadata_is_inert(self):
        from src.services.highlights_markdown import MANAGED_END, MANAGED_START, render_managed_file
        before = "  notes above\r\n\tkeep these spaces\r\n" + MANAGED_START + "\r\nold\r\n" + MANAGED_END
        after = "\r\n\r\n  notes below\r\n"
        replaced = render_managed_file(before + after, "Title", "Author", [_row("/x", "new")])
        self.assertTrue(replaced.startswith("  notes above\r\n\tkeep these spaces\r\n" + MANAGED_START))
        self.assertIn(f"{MANAGED_START}\r\n> new\r\n", replaced)
        self.assertTrue(replaced.endswith(MANAGED_END + after))
        self.assertEqual(render_managed_file(replaced, "Title", "Author", []),
                         "  notes above\r\n\tkeep these spaces\r\n" + after)
        header = render_managed_file(None, "# title", "*author*", [
            _row("/x", "quote", chapter="# chapter", color="**bold**")
        ])
        self.assertIn("# \\# title", header)
        self.assertIn("## \\# chapter", header)
        self.assertIn("\\*author\\*", header)
        self.assertIn("\\*\\*bold\\*\\*", header)

    def test_incomplete_export_markers_require_repair(self):
        from src.services.highlights_markdown import MANAGED_START, render_managed_file
        with self.assertRaisesRegex(ValueError, "incomplete or ambiguous"):
            render_managed_file(f"Header\n\n{MANAGED_START}\nReader text\n",
                                "Title", "", [_row("/x", "new")])

    def test_hardcover_splice_is_unchanged(self):
        from src.services.hardcover_annotation_sync import (
            HardcoverAnnotationSync, _MANAGED_END, _MANAGED_START,
        )
        spliced = HardcoverAnnotationSync._splice_managed("mine", "block")
        self.assertEqual(spliced, f"mine\n\n{_MANAGED_START}\nblock\n{_MANAGED_END}")
        self.assertEqual(HardcoverAnnotationSync._splice_managed(spliced, ""), "mine")

    def test_safe_filename(self):
        from src.services.highlights_markdown import safe_filename
        self.assertEqual(safe_filename('What If?: Serious / "Absurd"'), "What If Serious Absurd")
        self.assertEqual(safe_filename("..."), "Untitled")
        self.assertEqual(len(safe_filename("x" * 400, max_length=150)), 150)
        self.assertEqual(len(safe_filename("字" * 200, max_length=160).encode("utf-8")), 159)
        self.assertEqual(safe_filename("COM2.stories"), "_COM2.stories")


class ExportBase(unittest.TestCase):
    def setUp(self):
        self._env = dict(os.environ)
        self.temp_dir = tempfile.mkdtemp()
        self.root = Path(self.temp_dir) / "export"
        os.environ["HIGHLIGHTS_EXPORT_DIR"] = str(self.root)
        from src.db.database_service import DatabaseService
        from src.db.models import Book, KosyncDocument
        self.db = DatabaseService(str(Path(self.temp_dir) / "test.db"))
        self.user = self.db.create_user("reader", "pw")
        self.db.save_book(Book(abs_id="book-1", abs_title="The Book", kosync_doc_id=DOC, status="active"))
        # A second file of the same book, and a document BookBridge never matched.
        self.db.save_kosync_document(KosyncDocument(document_hash=DOC_2, linked_abs_id="book-1"))
        self.db.save_kosync_document(KosyncDocument(document_hash=DOC_LOOSE, filename="Loose Notes.epub"))

    def tearDown(self):
        self.db.db_manager.close()
        shutil.rmtree(self.temp_dir, ignore_errors=True)
        os.environ.clear()
        os.environ.update(self._env)

    def _upload(self, md5, changes, keys=None, device="kobo"):
        keys = keys if keys is not None else changes
        self.db.exchange_koreader_annotations(
            user_id=self.user.id, device_key=device,
            books=[{
                "hash": md5,
                "keys": [{"k": self.db.compute_annotation_key(c["datetime"], c["pos0"]), "dt": c["datetime"]}
                         for c in keys],
                "keysComplete": True,
                "changes": changes,
            }],
        )


class TestMarkdownExport(ExportBase):
    def _sync(self, creds=None, display_metadata=None):
        from src.services.highlights_export_sync import HighlightsExportSync
        return HighlightsExportSync(self.db, display_metadata=display_metadata).sync_user(
            self.user.id, creds or {"HIGHLIGHTS_EXPORT_ENABLED": "true"})

    def test_writes_one_file_per_book_across_its_files(self):
        first = _entry("/body/DocFragment[3]/p[1]/text().0", "from the first file")
        second = _entry("/body/DocFragment[1]/p[1]/text().0", "from the second file", datetime="2026-07-02 09:00:00")
        self._upload(DOC, [first])
        self._upload(DOC_2, [second])
        self._upload(DOC_LOOSE, [_entry("/body/DocFragment[1]/p[1]/text().0", "loose")])

        self.assertTrue(self._sync(display_metadata=lambda book: {"display_title": "The Book", "display_author": "A. Writer"}))

        folder = self.root / ("user-%s" % self.user.id)
        book_suffix = hashlib.sha256(b"book:book-1").hexdigest()[:16]
        loose_suffix = hashlib.sha256(("doc:" + DOC_LOOSE).encode()).hexdigest()[:16]
        filename = f"The Book ({book_suffix}).md"
        self.assertEqual(sorted(p.name for p in folder.iterdir()), [f"Loose Notes ({loose_suffix}).md", filename])
        # Readable by other tools, not mkstemp's private 0600.
        if os.name != "nt":
            self.assertEqual((folder / filename).stat().st_mode & 0o777, 0o644)
        text = (folder / filename).read_text(encoding="utf-8")
        self.assertTrue(text.startswith("# The Book\n\n*A\\. Writer*"))
        self.assertLess(text.index("from the second file"), text.index("from the first file"))

    def test_unchanged_highlights_are_not_rewritten_and_edits_are(self):
        entry = _entry("/body/DocFragment[1]/p[1]/text().0", "original")
        self._upload(DOC, [entry])
        self.assertTrue(self._sync())
        path = self.root / ("user-%s" % self.user.id) / f"The Book ({hashlib.sha256(b'book:book-1').hexdigest()[:16]}).md"
        path.write_text(path.read_text(encoding="utf-8") + "\nmy own line\n", encoding="utf-8")

        self.assertFalse(self._sync())

        edited = dict(entry, note="a new note", datetime_updated="2026-07-03 10:00:00")
        self._upload(DOC, [edited])
        self.assertTrue(self._sync())
        text = path.read_text(encoding="utf-8")
        self.assertIn("a new note", text)
        self.assertIn("my own line", text)

    def test_export_repairs_changed_file_and_keeps_filename_when_title_changes(self):
        self._upload(DOC, [_entry("/body/DocFragment[1]/p[1]/text().0", "original")])
        self._sync()
        folder = self.root / f"user-{self.user.id}"
        path = folder / f"The Book ({hashlib.sha256(b'book:book-1').hexdigest()[:16]}).md"
        path.write_text("edited outside sync", encoding="utf-8")
        self.assertTrue(self._sync(display_metadata=lambda book: {"display_title": "Renamed"}))
        self.assertEqual(sorted(p.name for p in folder.glob("*.md")), [path.name])
        self.assertIn("original", path.read_text(encoding="utf-8"))

    def test_deleted_highlight_leaves_the_file(self):
        keep = _entry("/body/DocFragment[1]/p[1]/text().0", "keep me")
        drop = _entry("/body/DocFragment[1]/p[2]/text().0", "drop me", datetime="2026-07-01 11:00:00")
        self._upload(DOC, [keep, drop])
        self._sync()
        self._upload(DOC, [], keys=[keep])  # the device no longer has `drop`
        self.assertTrue(self._sync())
        text = (self.root / ("user-%s" % self.user.id) / f"The Book ({hashlib.sha256(b'book:book-1').hexdigest()[:16]}).md").read_text(encoding="utf-8")
        self.assertIn("keep me", text)
        self.assertNotIn("drop me", text)

    def test_missing_file_is_written_again(self):
        self._upload(DOC, [_entry("/body/DocFragment[1]/p[1]/text().0", "words")])
        self._sync()
        path = self.root / ("user-%s" % self.user.id) / f"The Book ({hashlib.sha256(b'book:book-1').hexdigest()[:16]}).md"
        path.unlink()
        self.assertTrue(self._sync())
        self.assertTrue(path.exists())

    def test_folder_setting_cannot_leave_the_export_root(self):
        self._upload(DOC, [_entry("/body/DocFragment[1]/p[1]/text().0", "words")])
        for folder in ("../outside", "/tmp/elsewhere", "a/../../b"):
            with self.subTest(folder=folder):
                self.assertFalse(self._sync({"HIGHLIGHTS_EXPORT_FOLDER": folder}))
        self.assertFalse((Path(self.temp_dir) / "outside").exists())
        self.assertTrue(self._sync({"HIGHLIGHTS_EXPORT_FOLDER": "vault/Books"}))
        self.assertTrue((self.root / ("user-%s" % self.user.id) / "vault" / "Books" / f"The Book ({hashlib.sha256(b'book:book-1').hexdigest()[:16]}).md").exists())

    def test_other_readers_highlights_stay_out(self):
        other = self.db.create_user("someone", "pw")
        self.db.exchange_koreader_annotations(
            user_id=other.id, device_key="other",
            books=[{"hash": DOC, "keys": [], "keysComplete": False,
                    "changes": [_entry("/body/DocFragment[1]/p[1]/text().0", "not yours")]}],
        )
        self.assertFalse(self._sync())
        self.assertFalse((self.root / ("user-%s" % self.user.id)).exists())

    def test_each_reader_has_a_separate_private_folder(self):
        other = self.db.create_user("someone", "pw")
        for user, text in ((self.user, "mine"), (other, "theirs")):
            self.db.exchange_koreader_annotations(
                user_id=user.id, device_key="reader",
                books=[{"hash": DOC, "keys": [], "keysComplete": False,
                        "changes": [_entry("/body/DocFragment[1]/p[1]/text().0", text)]}],
            )
            from src.services.highlights_export_sync import HighlightsExportSync
            HighlightsExportSync(self.db).sync_user(user.id, {"HIGHLIGHTS_EXPORT_ENABLED": "true"})
        self.assertIn("mine", (self.root / f"user-{self.user.id}" / f"The Book ({hashlib.sha256(b'book:book-1').hexdigest()[:16]}).md").read_text())
        self.assertIn("theirs", (self.root / f"user-{other.id}" / f"The Book ({hashlib.sha256(b'book:book-1').hexdigest()[:16]}).md").read_text())

    def test_symlinked_reader_directory_is_refused(self):
        outside = Path(self.temp_dir) / "outside"
        outside.mkdir()
        reader_dir = self.root / f"user-{self.user.id}"
        self.root.mkdir(parents=True, exist_ok=True)
        try:
            reader_dir.symlink_to(outside, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("directory symlinks are unavailable")
        self._upload(DOC, [_entry("/body/DocFragment[1]/p[1]/text().0", "words")])
        self.assertFalse(self._sync())
        self.assertEqual(list(outside.iterdir()), [])

    def test_sync_cycle_runs_export_only_when_the_reader_turned_it_on(self):
        from src.services.annotation_sync_service import AnnotationSyncService
        service = AnnotationSyncService(self.db)
        with patch.object(service._export_sync, "sync_user", return_value=True) as export, \
                patch("src.services.annotation_sync_service._highlight_sync_scheduled", return_value=True):
            service.run_cycle()
            export.assert_not_called()
            self.db.set_user_credential(self.user.id, "HIGHLIGHTS_EXPORT_ENABLED", "true")
            service.run_cycle()
            self.assertEqual([c.args[0] for c in export.call_args_list], [self.user.id])


class TestBookPageHighlights(unittest.TestCase):
    from tests.test_ui_new_foundation import TestUiModeRoutes
    setUp = TestUiModeRoutes.setUp
    tearDown = TestUiModeRoutes.tearDown
    _login = TestUiModeRoutes._login
    del TestUiModeRoutes

    def _ready(self):
        from src.db.models import Book
        self.service.save_book(Book(abs_id="hl-book", abs_title="Highlighted", duration=3600,
                                    ebook_filename="hl.epub", kosync_doc_id=DOC, status="active"))
        self.service.link_user_book(self.reader.id, "hl-book")
        self.service.set_user_credential(self.reader.id, "UI_MODE", "new")
        change = _entry("/body/DocFragment[1]/p[1]/text().0", "A line <worth> keeping", chapter="Opening",
                        note="why it matters")
        self.service.exchange_koreader_annotations(
            user_id=self.reader.id, device_key="kobo",
            books=[{"hash": DOC, "keys": [], "keysComplete": False, "changes": [change]}],
        )
        self._login("ui-reader")

    def test_book_page_lists_the_readers_highlights(self):
        self._ready()
        html = self.client.get("/book/hl-book").get_data(as_text=True)
        self.assertIn('id="highlights"', html)
        self.assertIn("A line &lt;worth&gt; keeping", html)
        self.assertIn("why it matters", html)
        self.assertIn("/api/book/hl-book/highlights.md", html)

    def test_markdown_download(self):
        self._ready()
        response = self.client.get("/api/book/hl-book/highlights.md")
        self.assertEqual(response.status_code, 200)
        self.assertIn("attachment", response.headers["Content-Disposition"])
        self.assertTrue(response.cache_control.private)
        self.assertTrue(response.cache_control.no_store)
        body = response.get_data(as_text=True)
        self.assertIn("## Opening", body)
        self.assertIn("> A line &lt;worth&gt; keeping", body)

    def test_download_needs_login_and_a_linked_book(self):
        self.assertEqual(self.client.get("/api/book/hl-book/highlights.md").status_code, 401)
        self._ready()
        from src.db.models import Book
        self.service.save_book(Book(abs_id="hl-other", abs_title="Not mine"))
        self.service.link_user_book(self.admin.id, "hl-other")
        self.assertEqual(self.client.get("/api/book/hl-other/highlights.md").status_code, 404)


if __name__ == "__main__":
    unittest.main()
