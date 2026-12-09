"""Stock Kindle Phase 3: links between a reader's Kindle documents and their books."""

import json
import os
import random
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory

from src.api.kindle_client import KindleError, KindleRateLimited, KindleSendUncertain
from src.db.database_service import DatabaseService
from sqlalchemy.exc import IntegrityError

from src.db.models import Book, UserKindleLink
from src.services import kindle_discovery
from src.web.routes import kindle as kindle_routes
from tests.test_kindle_client import _mobi
from tests.test_webserver import MockContainer

ROOT = Path(__file__).resolve().parents[1]
SERIAL = "ab" * 16
OTHER_SERIAL = "cd" * 16
DOC = "184926846E504E009C3A1C33F5B6EAA5"


def _words(seed: int, count: int = 1500) -> str:
    rng = random.Random(seed)
    vocab = [f"w{rng.randrange(100000)}" for _ in range(4000)]
    return " ".join(rng.choice(vocab) for _ in range(count))


BOOK_TEXT = _words(1)
OTHER_TEXT = _words(2)


def _mobi_bytes(text: str) -> bytes:
    html = f"<html><body><p>{text}</p></body></html>".encode()
    chunks = [html[i:i + 4096] for i in range(0, len(html), 4096)]
    return _mobi(chunks, len(html), flags=0, compression=1)


class _Parser:
    def __init__(self, texts: dict, authors: dict):
        self.texts, self.authors, self.text_reads = texts, authors, []

    def get_book_metadata(self, filename):
        return {"title": "", "author": self.authors.get(filename, "")}

    def extract_text_and_map(self, filename):
        self.text_reads.append(filename)
        if filename not in self.texts:
            raise FileNotFoundError(filename)
        return self.texts[filename], []


class _Client:
    """Stands in for KindleClient: one listing, downloads write a MOBI of ``doc_texts``."""

    instances: list = []

    def __init__(self, listing=None, doc_texts=None, error=None, on_download=None):
        self.listing, self.doc_texts, self.error, self.on_download = listing, doc_texts or {}, error, on_download
        self.downloads, self.listings = [], []

    def __call__(self, creds):
        self.creds = creds
        return self

    def list_documents(self, allow_recent=False):
        self.listings.append(allow_recent)
        if self.error:
            raise self.error
        return self.listing

    def download(self, doc_id, dest):
        self.downloads.append(doc_id)
        if self.on_download:
            self.on_download()
        Path(dest).write_bytes(_mobi_bytes(self.doc_texts[doc_id]))
        return dest


def _doc(doc_id=DOC, title="The Silent Harbor", authors=("Ann Writer",), size=1000):
    return {"doc_id": doc_id, "title": title, "authors": list(authors), "content_size": size}


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._env = {k: os.environ.get(k) for k in ("DATA_DIR", "KINDLE_ENABLED")}
        os.environ["DATA_DIR"] = self.tmp
        os.environ.pop("KINDLE_ENABLED", None)
        self._state = (set(kindle_discovery._running), dict(kindle_discovery._last_result))
        kindle_discovery._running.clear()
        kindle_discovery._last_result.clear()
        self.svc = DatabaseService(os.path.join(self.tmp, "kindle.db"))
        self.reader = self.svc.create_user("reader", "pw", role="user")
        self.other = self.svc.create_user("other", "pw", role="user")
        self._connect(self.reader.id)
        self.parser = _Parser({"harbor.epub": BOOK_TEXT, "storm.epub": OTHER_TEXT},
                              {"harbor.epub": "Ann Writer", "storm.epub": "Bo Teller"})
        self.parser.resolve_book_path = lambda name: Path(self.tmp) / name
        self.parser.search_dirs = lambda: [Path(self.tmp)]
        self.parser.epub_cache_dir = None
        self._book("harbor", "The Silent Harbor", "harbor.epub")
        self._book("storm", "Storm Season", "storm.epub")

    def tearDown(self):
        kindle_discovery._running.clear()
        kindle_discovery._running.update(self._state[0])
        kindle_discovery._last_result.clear()
        kindle_discovery._last_result.update(self._state[1])
        for key, value in self._env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _connect(self, user_id, serial=SERIAL):
        self.svc.set_user_credentials(user_id, {"KINDLE_ENABLED": "true", "KINDLE_ADP_TOKEN": "{enc:T}",
                                                "KINDLE_DEVICE_KEY": "K", "KINDLE_DEVICE_SERIAL": serial})

    def _book(self, abs_id, title, filename, user_id=None):
        self.svc.save_book(Book(abs_id=abs_id, abs_title=title, ebook_filename=filename))
        self.svc.link_user_book(user_id or self.reader.id, abs_id)

    def _discover(self, client):
        with patch.object(kindle_discovery, "KindleClient", client):
            return kindle_discovery.discover(self.svc, self.parser, self.reader.id)

    def _links(self, user_id=None, serial=SERIAL):
        return {link["doc_id"]: (link["abs_id"], link["status"])
                for link in self.svc.get_kindle_links(user_id or self.reader.id, serial)}

    def _raw_links(self, user_id=None):
        """Every row of this reader, claimed book or not, any device."""
        with self.svc.get_session() as session:
            return {(r.doc_id, r.abs_id, r.device_serial, r.status) for r in session.query(UserKindleLink).filter(
                UserKindleLink.user_id == (user_id or self.reader.id))}

    def _insert(self, user_id, doc_id, abs_id, serial, status):
        """A row written directly, bypassing the repository's device and claim checks."""
        with self.svc.get_session() as session:
            session.add(UserKindleLink(user_id=user_id, doc_id=doc_id, abs_id=abs_id,
                                       device_serial=serial, status=status))

    def _cache(self, user_id=None, serial=SERIAL):
        return Path(self.tmp) / "kindle" / str(user_id or self.reader.id) / serial


class KindleDiscoveryTest(_Base):
    def test_title_and_text_agreeing_link_the_document(self):
        client = _Client({"documents": [_doc()], "complete": True}, {DOC: BOOK_TEXT})
        with self.assertLogs("src.services.kindle_discovery", level="INFO") as logs:
            result = self._discover(client)
        self.assertEqual(result, {"status": "done", "complete": True, "linked": 1, "suggested": 0, "unmatched": 0,
                                  "skipped": 0})
        self.assertEqual(self._links(), {DOC: ("harbor", "linked")})
        self.assertEqual(client.listings, [True])
        self.assertEqual(client.creds["device_serial"], SERIAL)
        self.assertTrue((self._cache() / f"{DOC}-1000.mobi").is_file())
        self.assertIn(f"📱 Kindle document {DOC} linked to 'harbor' for user {self.reader.id}", "\n".join(logs.output))
        self.assertEqual(kindle_discovery.discovery_state(self.reader.id), {"running": False, "result": result})

    def test_the_epub_file_name_counts_as_a_title(self):
        self._book("girls", "Night Garden - Ann Writer", "Night Garden (2023).epub")
        self.parser.texts["Night Garden (2023).epub"] = OTHER_TEXT
        self.parser.authors["Night Garden (2023).epub"] = "Ann Writer"
        result = self._discover(_Client({"documents": [_doc(title="Night Garden (2023)")], "complete": True},
                                        {DOC: OTHER_TEXT}))
        self.assertEqual(result["linked"], 1)
        self.assertEqual(self._links(), {DOC: ("girls", "linked")})

    def test_title_match_whose_text_differs_is_only_suggested(self):
        result = self._discover(_Client({"documents": [_doc()], "complete": True}, {DOC: OTHER_TEXT}))
        self.assertEqual((result["linked"], result["suggested"]), (0, 1))
        self.assertEqual(self._links(), {DOC: ("harbor", "suggested")})

    def test_too_little_text_cannot_confirm(self):
        short = " ".join(BOOK_TEXT.split()[:400])
        self.parser.texts["harbor.epub"] = short
        self._discover(_Client({"documents": [_doc()], "complete": True}, {DOC: short}))
        self.assertEqual(self._links(), {DOC: ("harbor", "suggested")})

    def test_unreadable_epub_leaves_a_suggestion(self):
        del self.parser.texts["harbor.epub"]
        with self.assertLogs("src.services.kindle_discovery", level="WARNING"):
            self._discover(_Client({"documents": [_doc()], "complete": True}, {DOC: BOOK_TEXT}))
        self.assertEqual(self._links(), {DOC: ("harbor", "suggested")})

    def test_documents_without_a_title_match_stay_unmatched_without_downloading(self):
        for label, doc in (("other title", _doc(title="A Different Book")),
                           ("author disagrees", _doc(authors=("Someone Else Entirely",))),
                           ("other volume", _doc(title="The Silent Harbor 2"))):
            with self.subTest(label):
                client = _Client({"documents": [doc], "complete": True}, {DOC: BOOK_TEXT})
                result = self._discover(client)
                self.assertEqual((result["linked"], result["suggested"], result["unmatched"]), (0, 0, 1))
                self.assertEqual(client.downloads, [])
                self.assertEqual(self._links(), {})

    def test_only_the_readers_own_books_are_candidates(self):
        self.svc.save_book(Book(abs_id="theirs", abs_title="Night Garden", ebook_filename="harbor.epub", user_id=self.other.id))
        self.assertNotIn("theirs", {b.abs_id for b in self.svc.get_all_books(user_id=self.reader.id)})
        result = self._discover(_Client({"documents": [_doc(title="Night Garden")], "complete": True}, {DOC: BOOK_TEXT}))
        self.assertEqual(result["unmatched"], 1)

    def test_known_documents_are_left_alone(self):
        self.svc.save_kindle_link(self.reader.id, DOC, "harbor", SERIAL, "dismissed")
        client = _Client({"documents": [_doc()], "complete": True}, {DOC: BOOK_TEXT})
        self._discover(client)
        self.assertEqual(client.downloads, [])
        self.assertEqual(self._links(), {DOC: ("harbor", "dismissed")})

    def test_rows_and_downloads_from_a_previous_device_are_dropped(self):
        self._insert(self.reader.id, DOC, "harbor", OTHER_SERIAL, "linked")
        self._insert(self.other.id, DOC, "harbor", OTHER_SERIAL, "linked")
        self._cache(serial=OTHER_SERIAL).mkdir(parents=True)
        self._cache(self.other.id, OTHER_SERIAL).mkdir(parents=True)
        self._discover(_Client({"documents": [], "complete": True}))
        self.assertEqual(self._raw_links(), set())
        self.assertEqual(self._raw_links(self.other.id), {(DOC, "harbor", OTHER_SERIAL, "linked")})
        self.assertFalse(self._cache(serial=OTHER_SERIAL).exists())
        self.assertTrue(self._cache(self.other.id, OTHER_SERIAL).is_dir())

    def test_throttled_or_failed_listing_saves_nothing(self):
        for error, expected in ((KindleRateLimited(119.2), {"status": "deferred", "retry_after": 120}),
                                (KindleError("Amazon returned HTTP 403"), {"status": "failed", "message": "Amazon returned HTTP 403"})):
            with self.subTest(expected["status"]), self.assertLogs("src.services.kindle_discovery", level="INFO"):
                self.assertEqual(self._discover(_Client(error=error)), expected)
        self.assertEqual(self._links(), {})

    def test_disconnect_during_discovery_saves_nothing(self):
        def disconnect():
            self.svc.set_user_credentials(self.reader.id, {"KINDLE_ADP_TOKEN": "", "KINDLE_DEVICE_SERIAL": ""})

        client = _Client({"documents": [_doc()], "complete": True}, {DOC: BOOK_TEXT}, on_download=disconnect)
        self.assertEqual(self._discover(client), {"status": "cancelled"})
        self.assertEqual(self._raw_links(), set())

    def test_reconnecting_another_device_mid_run_saves_nothing(self):
        client = _Client({"documents": [_doc()], "complete": True}, {DOC: BOOK_TEXT},
                         on_download=lambda: self._connect(self.reader.id, OTHER_SERIAL))
        self.assertEqual(self._discover(client), {"status": "cancelled"})
        self.assertEqual(self._raw_links(), set())

    def test_not_connected_or_switched_off_does_nothing(self):
        client = _Client({"documents": [_doc()], "complete": True}, {DOC: BOOK_TEXT})
        with patch.dict(os.environ, {"KINDLE_ENABLED": "false"}):
            self.assertEqual(self._discover(client), {"status": "not_connected"})
        self.svc.set_user_credentials(self.reader.id, {"KINDLE_ENABLED": "false"})
        self.assertEqual(self._discover(client), {"status": "not_connected"})
        self.assertEqual(client.listings, [])

    def test_a_second_run_while_one_is_going_returns_running(self):
        kindle_discovery._running.add(self.reader.id)
        client = _Client({"documents": [_doc()], "complete": True})
        self.assertEqual(self._discover(client), {"status": "running"})
        self.assertEqual(client.listings, [])

    def test_a_document_is_downloaded_once_per_size(self):
        client, folder = _Client(doc_texts={DOC: BOOK_TEXT}), self._cache()
        self.assertEqual(kindle_discovery._document_text(client, _doc(size=1000), folder, True), (BOOK_TEXT, True))
        self.assertEqual(kindle_discovery._document_text(client, _doc(size=1000), folder, False), (BOOK_TEXT, False))
        self.assertEqual(client.downloads, [DOC])
        kindle_discovery._document_text(client, _doc(size=2000), folder, True)
        self.assertEqual(client.downloads, [DOC, DOC])
        self.assertEqual(sorted(p.name for p in folder.iterdir()), [f"{DOC}-2000.mobi"])

    def test_a_failed_download_keeps_the_previous_copy(self):
        folder = self._cache()
        kindle_discovery._document_text(_Client(doc_texts={DOC: BOOK_TEXT}), _doc(size=1000), folder, True)
        failing = _Client(doc_texts={}, on_download=lambda: (_ for _ in ()).throw(KindleError("HTTP 500")))
        with self.assertLogs("src.services.kindle_discovery", level="WARNING"):
            self.assertEqual(kindle_discovery._document_text(failing, _doc(size=2000), folder, True), (None, True))
        self.assertEqual(sorted(p.name for p in folder.iterdir()), [f"{DOC}-1000.mobi"])

    def test_a_document_that_cannot_be_downloaded_is_skipped_and_retried_next_run(self):
        failing = _Client({"documents": [_doc()], "complete": True}, {},
                          on_download=lambda: (_ for _ in ()).throw(KindleError("HTTP 500")))
        with self.assertLogs("src.services.kindle_discovery", level="WARNING"):
            result = self._discover(failing)
        self.assertEqual((result["linked"], result["suggested"], result["skipped"]), (0, 0, 1))
        self.assertEqual(self._raw_links(), set())
        self._discover(_Client({"documents": [_doc()], "complete": True}, {DOC: BOOK_TEXT}))
        self.assertEqual(self._links(), {DOC: ("harbor", "linked")})

    def test_downloads_per_run_are_capped(self):
        listing = {"documents": [_doc(), _doc(doc_id="D2", title="Storm Season", authors=())], "complete": True}
        client = _Client(listing, {DOC: BOOK_TEXT, "D2": OTHER_TEXT})
        with patch.object(kindle_discovery, "MAX_DOWNLOADS_PER_RUN", 1):
            result = self._discover(client)
        self.assertEqual((client.downloads, result["linked"], result["skipped"]), ([DOC], 1, 1))
        self.assertEqual(self._links(), {DOC: ("harbor", "linked")})

    def test_only_linked_documents_stay_downloaded(self):
        listing = {"documents": [_doc(), _doc(doc_id="D2", title="Storm Season", authors=())], "complete": True}
        self._discover(_Client(listing, {DOC: BOOK_TEXT, "D2": BOOK_TEXT}))
        self.assertEqual(self._links(), {DOC: ("harbor", "linked"), "D2": ("storm", "suggested")})
        self.assertEqual([p.name for p in self._cache().iterdir()], [f"{DOC}-1000.mobi"])

    def test_text_that_could_not_be_judged_does_not_confirm(self):
        def cannot_judge(transcript, ebook, diagnostics=None):
            diagnostics.update(transcript_tokens=5000, ebook_tokens=5000)
            return 1.0

        with patch.object(kindle_discovery, "transcript_text_overlap", cannot_judge):
            self.assertFalse(kindle_discovery._text_matches(self.parser, self.svc.get_book("harbor"), BOOK_TEXT))
        self.assertTrue(kindle_discovery._text_matches(self.parser, self.svc.get_book("harbor"), BOOK_TEXT))

    def test_an_omnibus_document_does_not_confirm_one_of_its_books(self):
        omnibus = " ".join((BOOK_TEXT, OTHER_TEXT, _words(3)))
        self._discover(_Client({"documents": [_doc()], "complete": True}, {DOC: omnibus}))
        self.assertEqual(self._links(), {DOC: ("harbor", "suggested")})

    def test_a_document_two_books_confirm_is_only_suggested(self):
        self.parser.texts["harbour.epub"] = BOOK_TEXT
        self.parser.authors["harbour.epub"] = "Ann Writer"
        self._book("harbour", "The Silent Harbour", "harbour.epub")
        self._discover(_Client({"documents": [_doc()], "complete": True}, {DOC: BOOK_TEXT}))
        self.assertEqual(self._links(), {DOC: ("harbor", "suggested")})

    def test_title_and_author_forms_that_still_match(self):
        for label, book_author, doc, expected in (
                ("file name", "Ann Writer", _doc(title="storm_season.epub", authors=()), ["storm"]),
                ("last, first", "Writer, Ann", _doc(authors=("Ann Writer",)), ["harbor"]),
                ("co-author only", "Annabelle Writerson & Co Author", _doc(authors=("Co Author",)), ["harbor"])):
            self.parser.authors["harbor.epub"] = book_author
            with self.subTest(label):
                self.assertEqual([b.abs_id for b in kindle_discovery._title_candidates(
                    self.parser, doc, self.svc.get_all_books(user_id=self.reader.id),
                    {b.abs_id: [(t, kindle_discovery._title_key(t)) for t in (b.abs_title, b.audio_title) if t]
                     for b in self.svc.get_all_books(user_id=self.reader.id)}, {})], expected)

    def test_a_volume_number_in_parentheses_tells_books_apart(self):
        self._book("harbor2", "The Silent Harbor (Book 2)", "harbor.epub")
        books = [b for b in self.svc.get_all_books(user_id=self.reader.id) if b.abs_id in ("harbor", "harbor2")]
        titles = {b.abs_id: [(b.abs_title, kindle_discovery._title_key(b.abs_title))] for b in books}
        doc = _doc(title="The Silent Harbor (Book 1)")
        self.assertEqual([b.abs_id for b in kindle_discovery._title_candidates(self.parser, doc, books, titles, {})],
                         ["harbor"])

    def test_cache_paths_reject_unsafe_ids(self):
        for user_id, serial in ((self.reader.id, "../x"), (self.reader.id, ""), ("1", SERIAL), (-1, SERIAL)):
            with self.subTest((user_id, serial)), self.assertRaises(ValueError):
                kindle_discovery.kindle_cache_dir(user_id, serial)


class KindleLinksRepositoryTest(_Base):
    def test_links_are_refused_for_another_device_or_an_unclaimed_book(self):
        self.svc.save_book(Book(abs_id="theirs", abs_title="Night Garden", ebook_filename="harbor.epub", user_id=self.other.id))
        self.assertIsNone(self.svc.save_kindle_link(self.reader.id, DOC, "harbor", OTHER_SERIAL, "linked"))
        self.assertIsNone(self.svc.save_kindle_link(self.reader.id, DOC, "theirs", SERIAL, "linked"))
        self.svc.set_user_credentials(self.reader.id, {"KINDLE_DEVICE_SERIAL": ""})
        self.assertIsNone(self.svc.save_kindle_link(self.reader.id, DOC, "harbor", SERIAL, "linked"))
        self.assertEqual(self._raw_links(), set())

    def test_status_updates_never_create_rows(self):
        self.assertIsNone(self.svc.update_kindle_link_status(self.reader.id, DOC, SERIAL, "linked"))
        self.svc.save_kindle_link(self.reader.id, DOC, "harbor", SERIAL, "suggested")
        self.assertIsNone(self.svc.update_kindle_link_status(self.reader.id, DOC, OTHER_SERIAL, "linked"))
        self.assertEqual(self.svc.update_kindle_link_status(self.reader.id, DOC, SERIAL, "linked")["status"], "linked")
        self.assertEqual(self._raw_links(), {(DOC, "harbor", SERIAL, "linked")})

    def test_forgetting_a_device_keeps_the_current_devices_rows(self):
        self._insert(self.reader.id, "OLD", "storm", OTHER_SERIAL, "linked")
        self.svc.save_kindle_link(self.reader.id, DOC, "harbor", SERIAL, "linked")
        kindle_discovery.forget_device(self.svc, self.reader.id, OTHER_SERIAL)
        self.assertEqual(self._raw_links(), {(DOC, "harbor", SERIAL, "linked")})

    def test_unlinking_a_book_removes_its_kindle_rows(self):
        self.svc.save_kindle_link(self.reader.id, DOC, "harbor", SERIAL, "linked")
        self.svc.save_kindle_link(self.reader.id, "D2", "storm", SERIAL, "linked")
        self.svc.unlink_user_book(self.reader.id, "harbor")
        self.assertEqual(self._raw_links(), {("D2", "storm", SERIAL, "linked")})

    def test_rows_for_books_no_longer_claimed_are_not_listed(self):
        self._insert(self.reader.id, DOC, "harbor", SERIAL, "linked")
        with self.svc.get_session() as session:
            session.execute(sa.text("DELETE FROM user_books WHERE abs_id='harbor'"))
        self.assertEqual(self._links(), {})
        self.assertIsNone(self.svc.get_linked_kindle_doc(self.reader.id, "harbor", SERIAL))

    def test_the_database_allows_one_linked_document_per_book(self):
        self._insert(self.reader.id, "D1", "harbor", SERIAL, "linked")
        with self.assertRaises(IntegrityError), self.assertLogs("src.db.database_service", level="ERROR"):
            self._insert(self.reader.id, "D2", "harbor", SERIAL, "linked")
        self._insert(self.reader.id, "D3", "harbor", SERIAL, "suggested")

    def test_a_concurrent_link_for_the_same_book_becomes_a_suggestion(self):
        self.svc.save_kindle_link(self.reader.id, "D1", "harbor", SERIAL, "linked")
        with patch.object(DatabaseService, "_other_linked_doc", staticmethod(lambda *a: False)), \
                self.assertLogs("src.db.database_service", level="ERROR"):
            self.assertEqual(self.svc.save_kindle_link(self.reader.id, "D2", "harbor", SERIAL, "linked")["status"],
                             "suggested")
            self.svc.save_kindle_link(self.reader.id, "D3", "harbor", SERIAL, "suggested")
            self.assertEqual(self.svc.update_kindle_link_status(self.reader.id, "D3", SERIAL, "linked")["status"],
                             "suggested")
        self.assertEqual(self._links(), {"D1": ("harbor", "linked"), "D2": ("harbor", "suggested"),
                                         "D3": ("harbor", "suggested")})

    def test_a_book_syncs_with_one_document(self):
        self.assertEqual(self.svc.save_kindle_link(self.reader.id, "D1", "harbor", SERIAL, "linked")["status"], "linked")
        self.assertEqual(self.svc.save_kindle_link(self.reader.id, "D2", "harbor", SERIAL, "linked")["status"], "suggested")
        self.assertEqual(self.svc.get_linked_kindle_doc(self.reader.id, "harbor", SERIAL)["doc_id"], "D1")
        self.assertIsNone(self.svc.get_linked_kindle_doc(self.reader.id, "harbor", OTHER_SERIAL))
        with self.assertRaises(ValueError):
            self.svc.save_kindle_link(self.reader.id, "D3", "harbor", SERIAL, "maybe")

    def test_deleting_a_book_removes_its_links(self):
        self.svc.save_kindle_link(self.reader.id, DOC, "harbor", SERIAL, "linked")
        self.svc.delete_book("harbor")
        self.assertEqual(self._links(), {})

    def test_orphaned_links_are_cleaned_up(self):
        self.svc.save_kindle_link(self.reader.id, DOC, "harbor", SERIAL, "linked")
        with self.svc.get_session() as session:
            session.execute(sa.text("PRAGMA foreign_keys=OFF"))
            session.execute(sa.text("DELETE FROM books WHERE abs_id='harbor'"))
        self.assertEqual(self.svc.cleanup_orphaned_book_references()["user_kindle_links"], 1)
        self.assertEqual(self._links(), {})

    def test_merged_books_carry_their_links(self):
        self.svc.save_kindle_link(self.reader.id, "D1", "harbor", SERIAL, "linked")
        self._insert(self.other.id, "D2", "harbor", SERIAL, "linked")
        self._insert(self.other.id, "D3", "storm", SERIAL, "linked")
        self.svc.link_user_book(self.other.id, "storm")
        self.svc.migrate_book_data("harbor", "storm")
        self.assertEqual(self._links(), {"D1": ("storm", "linked")})
        self.assertEqual(self._links(self.other.id), {"D2": ("storm", "suggested"), "D3": ("storm", "linked")})


@pytest.mark.real_database_migrations
class KindleLinksMigrationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        path = Path(self.tmp.name) / "migration.db"
        self.cfg = Config(str(ROOT / "alembic.ini"))
        self.cfg.set_main_option("script_location", str(ROOT / "alembic"))
        self.cfg.set_main_option("sqlalchemy.url", f"sqlite:///{path.as_posix()}")
        self.engine = sa.create_engine(f"sqlite:///{path.as_posix()}")
        self.addCleanup(self.engine.dispose)

    def _index_sql(self, name):
        with self.engine.connect() as conn:
            return conn.execute(sa.text("SELECT sql FROM sqlite_master WHERE name = :n"), {"n": name}).scalar() or ""

    def test_fresh_base_to_head_matches_the_model_and_downgrades_cleanly(self):
        command.upgrade(self.cfg, "head")
        inspector = sa.inspect(self.engine)
        self.assertEqual({c["name"] for c in inspector.get_columns("user_kindle_links")},
                         set(UserKindleLink.__table__.columns.keys()))
        unique = {i["name"]: i["unique"] for i in inspector.get_indexes("user_kindle_links")}
        self.assertTrue(unique["ix_user_kindle_links_user_doc"])
        self.assertTrue(unique["ix_user_kindle_links_user_book_linked"])
        self.assertIn("WHERE status = 'linked'", self._index_sql("ix_user_kindle_links_user_book_linked"))
        self.assertEqual(ScriptDirectory.from_config(self.cfg).get_heads(), ["f9c2a6e1d4b7"])
        # A run that stopped after creating the table still gets every index on the next upgrade.
        with self.engine.begin() as conn:
            conn.execute(sa.text("DROP INDEX ix_user_kindle_links_user_book_linked"))
            conn.execute(sa.text("DROP INDEX ix_user_kindle_links_abs_id"))
        command.stamp(self.cfg, "c3f8a1d5e7b2")
        command.upgrade(self.cfg, "head")
        self.assertIn("WHERE status = 'linked'", self._index_sql("ix_user_kindle_links_user_book_linked"))
        self.assertIn("ix_user_kindle_links_abs_id", {i["name"] for i in sa.inspect(self.engine).get_indexes("user_kindle_links")})
        command.downgrade(self.cfg, "c3f8a1d5e7b2")
        self.assertNotIn("user_kindle_links", sa.inspect(self.engine).get_table_names())
        command.upgrade(self.cfg, "head")
        self.assertIn("user_kindle_links", sa.inspect(self.engine).get_table_names())


SENT_DOC = "38FD3B47052C47E2AF47793F7CAD4411"


def _write_epub(path: Path, title: str, author: str) -> Path:
    import zipfile

    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("mimetype", "application/epub+zip")
        zf.writestr("META-INF/container.xml", '<?xml version="1.0"?><container version="1.0" '
                    'xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles>'
                    '<rootfile full-path="content.opf" media-type="application/oebps-package+xml"/>'
                    '</rootfiles></container>')
        zf.writestr("content.opf", '<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" '
                    'version="3.0"><metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
                    f'<dc:title>{title}</dc:title><dc:creator>{author}</dc:creator></metadata></package>')
    return path


class _Sender:
    """Stands in for KindleClient: records each send and returns ``SENT_DOC`` (or raises ``error``)."""

    def __init__(self, error=None, after_slot=None, after_send=None):
        self.error, self.sent = error, []
        self.after_slot, self.after_send = after_slot, after_send

    def __call__(self, creds):
        self.creds = creds
        return self

    def send_document(self, handle, size, title, author, *, before_send):
        if self.after_slot:
            self.after_slot()
        if not before_send():
            raise KindleError("send cancelled")
        self.sent.append((Path(handle.name).name, title, author))
        if self.error:
            raise self.error
        if self.after_send:
            self.after_send()
        return SENT_DOC


class KindleSendTest(_Base):
    def setUp(self):
        super().setUp()
        self._send_state = set(kindle_discovery._sending)
        kindle_discovery._sending.clear()
        _write_epub(Path(self.tmp) / "harbor.epub", "The Silent Harbor: A Novel", "Ann Writer")
        self.parser.resolve_book_path = self._resolve

    def tearDown(self):
        kindle_discovery._sending.clear()
        kindle_discovery._sending.update(self._send_state)
        super().tearDown()

    def _resolve(self, name):
        path = Path(self.tmp) / name
        if not path.exists():
            raise FileNotFoundError(name)
        return path

    def _send(self, sender, abs_id="harbor", user_id=None, **kwargs):
        with patch.object(kindle_discovery, "KindleClient", sender):
            return kindle_discovery.send_book(self.svc, self.parser, user_id or self.reader.id, abs_id, **kwargs)

    def test_sends_the_epub_and_links_the_new_document(self):
        sender = _Sender()
        self.assertEqual(self._send(sender), {"status": "sent", "doc_id": SENT_DOC})
        self.assertEqual(sender.sent, [("harbor.epub", "The Silent Harbor: A Novel", "Ann Writer")])
        self.assertEqual(sender.creds["device_serial"], SERIAL)
        self.assertEqual(self._links(), {SENT_DOC: ("harbor", "linked")})
        state = self.svc.get_state("harbor", "kindle", user_id=self.reader.id)
        self.assertEqual(json.loads(state.locator_json),
                         {"kindle_doc": f"{SERIAL}:{SENT_DOC}", kindle_discovery.SENT_MARKER: True})
        self.assertIsNone(self.svc.get_state("harbor", "kindle", user_id=self.other.id))

    def test_prefers_the_original_epub_and_falls_back_to_the_library_title(self):
        (Path(self.tmp) / "bare.epub").write_bytes(b"not a zip")
        self.svc.save_book(Book(abs_id="harbor", abs_title="The Silent Harbor", ebook_filename="harbor.epub",
                                original_ebook_filename="bare.epub"))
        sender = _Sender()
        self.assertEqual(self._send(sender)["status"], "sent")
        self.assertEqual(sender.sent, [("bare.epub", "The Silent Harbor", "")])

    def test_refuses_without_sending(self):
        (Path(self.tmp) / "storm.mobi").write_bytes(b"x")
        self.svc.save_book(Book(abs_id="mobi", abs_title="Mobi", ebook_filename="storm.mobi"))
        self.svc.link_user_book(self.reader.id, "mobi")
        sender = _Sender()
        cases = (("not_connected", "harbor", self.other.id), ("not_found", "missing", None),
                 ("no_epub", "storm", None), ("no_epub", "mobi", None))
        for status, abs_id, user_id in cases:
            with self.subTest(status=status, abs_id=abs_id):
                self.assertEqual(self._send(sender, abs_id, user_id), {"status": status})
        self.svc.save_kindle_link(self.reader.id, DOC, "harbor", SERIAL, "linked")
        self.assertEqual(self._send(sender), {"status": "already_linked"})
        kindle_discovery._sending.add((self.reader.id, "storm"))
        self.assertEqual(self._send(sender, "storm"), {"status": "running"})
        self.assertEqual(sender.sent, [])

    def test_a_failed_send_links_nothing_and_frees_the_book(self):
        failing = _Sender(error=KindleError("Amazon returned HTTP 500"))
        with self.assertLogs("src.services.kindle_discovery", "WARNING"):
            result = self._send(failing)
        self.assertEqual(result, {"status": "failed", "reason": "amazon"})
        self.assertEqual(self._links(), {})
        self.assertEqual(kindle_discovery._sending, set())
        self.assertIsNone(self.svc.get_state("harbor", "kindle", user_id=self.reader.id))
        self.assertEqual(self._send(_Sender())["status"], "sent")

    def test_a_refused_link_retries_the_existing_document_without_resending(self):
        sender = _Sender()
        with patch.object(self.svc, "save_kindle_link", return_value=None):
            self.assertEqual(self._send(sender), {"status": "not_linked", "doc_id": SENT_DOC})
        self.assertEqual(self._send(sender), {"status": "sent", "doc_id": SENT_DOC})
        self.assertEqual(len(sender.sent), 1)

    def test_an_uncertain_send_requires_a_cooldown_and_an_explicit_retry(self):
        sender = _Sender(error=KindleSendUncertain("final reply lost"))
        with self.assertLogs("src.services.kindle_discovery", "WARNING"):
            self.assertEqual(self._send(sender), {"status": "uncertain"})
        self.assertEqual(self._send(sender, retry_uncertain=True), {"status": "uncertain", "can_retry": False})
        future = time.time() + kindle_discovery.SENT_GRACE_SECONDS + 1
        with patch.object(kindle_discovery.time, "time", return_value=future):
            self.assertEqual(self._send(sender), {"status": "uncertain", "can_retry": True})
            self.assertEqual(len(sender.sent), 1)
            sender.error = None
            self.assertEqual(self._send(sender, retry_uncertain=True)["status"], "sent")
        self.assertEqual(len(sender.sent), 2)

    def test_a_reconnect_during_upload_cancels_submission(self):
        sender = _Sender(after_slot=lambda: self._connect(self.reader.id, OTHER_SERIAL))
        with self.assertLogs("src.services.kindle_discovery", "WARNING"):
            self.assertEqual(self._send(sender)["status"], "failed")
        self.assertEqual(sender.sent, [])
        self.assertEqual(self._links(), {})

    def test_a_rematch_before_local_linking_stops_the_old_ebook_from_linking(self):
        def rematch():
            self.svc.save_book(Book(abs_id="harbor", abs_title="The Silent Harbor", ebook_filename="other.epub"))

        sender = _Sender(after_send=rematch)
        with self.assertLogs("src.services.kindle_discovery", "WARNING"):
            self.assertEqual(self._send(sender)["status"], "not_linked")
            self.assertEqual(self._send(sender)["status"], "not_linked")
        self.assertEqual(len(sender.sent), 1)
        self.assertEqual(self._links(), {})

    def test_a_suggestion_blocks_a_duplicate_send(self):
        self.svc.save_kindle_link(self.reader.id, DOC, "harbor", SERIAL, "suggested")
        sender = _Sender()
        self.assertEqual(self._send(sender)["status"], "suggested")
        self.assertEqual(sender.sent, [])


class KindleDiscoveryRoutesTest(_Base):
    def setUp(self):
        super().setUp()
        self._template_dir = os.environ.get("TEMPLATE_DIR")
        os.environ["TEMPLATE_DIR"] = str(ROOT / "templates")
        container = MockContainer()
        container.mock_database_service = self.svc
        container.mock_ebook_parser = self.parser
        import src.db.migration_utils
        self._orig_init = src.db.migration_utils.initialize_database
        src.db.migration_utils.initialize_database = lambda data_dir: self.svc
        from src.web_server import create_app
        self.app, _ = create_app(test_container=container)
        self.app.config["TESTING"] = True
        self.app.config["LOGIN_DISABLED"] = False
        os.environ["KINDLE_ENABLED"] = "true"  # startup seeds the server-wide gate off
        self.client = self.app.test_client()
        self.client.post("/login", data={"username": "reader", "password": "pw"})

    def tearDown(self):
        import src.db.migration_utils
        src.db.migration_utils.initialize_database = self._orig_init
        if self._template_dir is None:
            os.environ.pop("TEMPLATE_DIR", None)
        else:
            os.environ["TEMPLATE_DIR"] = self._template_dir
        super().tearDown()

    def test_discover_then_list_confirm_and_dismiss(self):
        listing = {"documents": [_doc(), _doc(doc_id="D2", title="Storm Season", authors=())], "complete": False}
        with patch.object(kindle_discovery, "KindleClient", _Client(listing, {DOC: BOOK_TEXT, "D2": BOOK_TEXT})):
            self.assertEqual(self.client.post("/api/kindle/discover").status_code, 202)
        data = self.client.get("/api/kindle/links").get_json()
        self.assertEqual(data["result"], {"status": "done", "complete": False, "linked": 1, "suggested": 1, "unmatched": 0,
                                          "skipped": 0})
        self.assertFalse(data["running"])
        self.assertEqual([(l["doc_id"], l["status"], l["book_title"]) for l in data["links"]],
                         [(DOC, "linked", "The Silent Harbor"), ("D2", "suggested", "Storm Season")])
        self.assertEqual(self.client.post("/api/kindle/links/D2/confirm").get_json(), {"ok": True, "status": "linked"})
        self.assertEqual(self.client.post(f"/api/kindle/links/{DOC}/dismiss").get_json(), {"ok": True, "status": "dismissed"})
        self.assertEqual(self._links(), {DOC: ("harbor", "dismissed"), "D2": ("storm", "linked")})

    def test_confirming_a_second_document_for_one_book_is_refused(self):
        self.svc.save_kindle_link(self.reader.id, "D1", "harbor", SERIAL, "linked")
        self.svc.save_kindle_link(self.reader.id, "D2", "harbor", SERIAL, "suggested")
        resp = self.client.post("/api/kindle/links/D2/confirm")
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(self._links(), {"D1": ("harbor", "linked"), "D2": ("harbor", "suggested")})

    def test_actions_reach_only_the_readers_own_rows(self):
        self._connect(self.other.id)
        self._insert(self.other.id, "THEIRS", "harbor", SERIAL, "suggested")
        for path in ("/api/kindle/links/THEIRS/confirm", "/api/kindle/links/THEIRS/dismiss", f"/api/kindle/links/{DOC}/delete"):
            with self.subTest(path):
                self.assertEqual(self.client.post(path).status_code, 404)
        self.assertEqual(self.client.get("/api/kindle/links").get_json()["links"], [])
        self.assertEqual(self._raw_links(self.other.id), {("THEIRS", "harbor", SERIAL, "suggested")})

    def test_discover_needs_a_connected_kindle(self):
        self.svc.set_user_credentials(self.reader.id, {"KINDLE_ADP_TOKEN": ""})
        resp = self.client.post("/api/kindle/discover")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(self.client.get("/api/kindle/links").get_json()["connected"], False)

    def test_disconnect_forgets_links_and_downloads(self):
        self.svc.save_kindle_link(self.reader.id, DOC, "harbor", SERIAL, "linked")
        cache = self._cache()
        cache.mkdir(parents=True)
        (cache / f"{DOC}-1000.mobi").write_bytes(b"x")
        self.assertEqual(self.client.post("/api/kindle/disconnect").status_code, 200)
        self.assertEqual(self._links(), {})
        self.assertFalse(cache.exists())

    def test_connecting_another_device_forgets_the_old_ones_links(self):
        from tests.test_kindle_connect import LANDING, _creds
        self.svc.save_kindle_link(self.reader.id, DOC, "harbor", SERIAL, "linked")
        self.assertEqual(self.client.post("/api/kindle/connect/start").status_code, 200)
        with patch.object(kindle_routes.kindle_client, "register", return_value={**_creds(), "device_serial": OTHER_SERIAL}):
            self.assertEqual(self.client.post("/api/kindle/connect/finish", json={"url": LANDING}).status_code, 200)
        self.assertEqual(self._links(), {})

    def test_discover_is_reserved_before_the_reply(self):
        spawned = []
        with patch("src.web_server._spawn_user_background", lambda *a, **k: spawned.append(a)):
            self.assertEqual(self.client.post("/api/kindle/discover").status_code, 202)
            self.assertTrue(self.client.get("/api/kindle/links").get_json()["running"])
            self.assertEqual(self.client.post("/api/kindle/discover").status_code, 202)
        self.assertEqual(len(spawned), 1)
        self.assertIs(spawned[0][-1], True)

    def test_a_run_that_could_not_start_releases_its_reservation(self):
        def refuse(*args, **kwargs):
            raise RuntimeError("no threads")

        self.app.config["PROPAGATE_EXCEPTIONS"] = False
        with patch("src.web_server._spawn_user_background", refuse), \
                self.assertLogs("src.web_server", level="ERROR"):
            self.assertEqual(self.client.post("/api/kindle/discover").status_code, 500)
        self.assertFalse(self.client.get("/api/kindle/links").get_json()["running"])

    def test_confirm_after_the_row_was_removed_creates_nothing(self):
        self.svc.save_kindle_link(self.reader.id, DOC, "harbor", SERIAL, "suggested")
        self.svc.unlink_user_book(self.reader.id, "harbor")
        self.assertEqual(self.client.post(f"/api/kindle/links/{DOC}/confirm").status_code, 404)
        self.assertEqual(self._raw_links(), set())

    def test_integrations_page_offers_find_my_kindle_books_when_connected(self):
        for mode in ("classic", "new"):
            with self.subTest(mode):
                self.svc.set_user_credentials(self.reader.id, {"UI_MODE": mode})
                html = self.client.get("/account/integrations").get_data(as_text=True)
                self.assertIn('onclick="findKindleBooks()"', html)
                self.assertNotRegex(html, r'id="kindle_books"[^>]* hidden')
                self.assertIn("function renderKindleLinks(links)", html)
                self.assertIn('linked: "Linked"', html)


    def _show_kindle(self):
        import src.web_server as ws
        bundle = Mock()
        bundle.sync_clients = {"Kindle": Mock(is_configured=Mock(return_value=True))}
        ws.container.user_client_registry().get_clients.return_value = bundle

    def test_send_route_sends_the_book_and_links_it(self):
        _write_epub(Path(self.tmp) / "harbor.epub", "The Silent Harbor", "Ann Writer")
        self.parser.resolve_book_path = lambda name: Path(self.tmp) / name
        fake = _Sender()
        with patch.object(kindle_discovery, "KindleClient", fake):
            resp = self.client.post("/api/kindle/send/harbor")
            again = self.client.post("/api/kindle/send/harbor")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["doc_id"], SENT_DOC)
        self.assertEqual(self._links(), {SENT_DOC: ("harbor", "linked")})
        self.assertEqual((again.status_code, again.get_json()["status"]), (409, "already_linked"))
        self.assertEqual(len(fake.sent), 1)

    def test_send_route_refusals(self):
        with patch.object(kindle_discovery, "KindleClient", _Sender()) as fake:
            self.svc.save_book(Book(abs_id="theirs", abs_title="Theirs", ebook_filename="t.epub"))
            self.svc.link_user_book(self.other.id, "theirs")
            self.svc.unlink_user_book(self.reader.id, "theirs")
            self.assertEqual(self.client.post("/api/kindle/send/theirs").status_code, 403)
            resp = self.client.post("/api/kindle/send/storm")
            self.assertEqual((resp.status_code, resp.get_json()["status"]), (400, "no_epub"))
            self.client.post("/logout")
            self.assertEqual(self.client.post("/api/kindle/send/harbor").status_code, 401)
        self.assertEqual(fake.sent, [])

    def _page(self, mode):
        self.svc.set_user_credentials(self.reader.id, {"UI_MODE": mode})
        self.parser.cached_book_path = lambda name: None
        self.parser.resolve_book_path = lambda name: None
        resp = self.client.get("/book/harbor" if mode == "new" else "/")
        self.assertEqual(resp.status_code, 200)
        return resp.get_data(as_text=True)

    def test_book_pages_offer_send_to_kindle_until_the_book_is_linked(self):
        self._show_kindle()
        for mode in ("new", "classic"):
            with self.subTest(mode):
                html = self._page(mode)
                self.assertIn('sendToKindle("harbor", this)', html)
                self.assertIn("function sendToKindle(absId, el, retry = false)", html)
        self.svc.save_kindle_link(self.reader.id, SENT_DOC, "harbor", SERIAL, "linked")
        for mode, linked_marker in (("new", 'data-service="kindle"'), ("classic", "Syncs with your Kindle")):
            with self.subTest(mode, linked=True):
                html = self._page(mode)
                self.assertNotIn('sendToKindle("harbor", this)', html)
                self.assertIn(linked_marker, html)

    def test_book_pages_hide_kindle_without_a_connected_kindle(self):
        for mode in ("new", "classic"):
            with self.subTest(mode):
                self.assertNotIn('sendToKindle("harbor", this)', self._page(mode))

if __name__ == "__main__":
    unittest.main()
