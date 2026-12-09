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
        self._state = (set(kindle_discovery._running), dict(kindle_discovery._last_result),
                       dict(kindle_discovery._discovered_on))
        kindle_discovery._running.clear()
        kindle_discovery._last_result.clear()
        kindle_discovery._discovered_on.clear()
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
        kindle_discovery._discovered_on.clear()
        kindle_discovery._discovered_on.update(self._state[2])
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
        self.assertEqual([p.name for p in self._cache().glob("*.mobi")], [f"{DOC}-1000.mobi"])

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


class _AppMixin:
    """A test app signed in as the reader."""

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


class KindleDiscoveryRoutesTest(_AppMixin, _Base):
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

    def test_the_book_window_pairs_and_unpairs_its_kindle_document(self):
        self._show_kindle()
        self.svc.save_kindle_link(self.reader.id, "D1", "harbor", SERIAL, "suggested", title="Harbor on Kindle")
        confirm, dismiss = ('data-kindle-link="%s" data-doc-id="D1"' % action for action in ("confirm", "dismiss"))
        html = self._page("new")
        self.assertIn(confirm, html)
        self.assertIn(dismiss, html)
        self.assertIn("/static/js/next/book.js", html)
        self.assertNotIn("under Integrations", html)
        self.assertIn("On your Kindle as: Harbor on Kindle", html)
        self.assertEqual(self.client.post("/api/kindle/links/D1/confirm").status_code, 200)
        html = self._page("new")
        self.assertIn(dismiss, html)
        self.assertNotIn(confirm, html)
        self.assertIn("On your Kindle as: Harbor on Kindle", html)
        self.assertEqual(self.client.post("/api/kindle/links/D1/dismiss").status_code, 200)
        html = self._page("new")
        self.assertIn(confirm, html)
        self.assertIn("Link anyway", html)
        self.assertNotIn("On your Kindle as", html)

    @unittest.skipUnless(shutil.which("node"), "Node required for the book page JavaScript check")
    def test_the_book_window_buttons_call_the_pairing_route_and_reload(self):
        import subprocess
        script = (ROOT / "static/js/next/book.js").read_text(encoding="utf-8")
        harness = """
const assert = require('node:assert/strict');
function button(action) {
    return {dataset: {kindleLink: action, docId: 'D 1'}, disabled: false, listeners: {},
            addEventListener(type, fn) { this.listeners[type] = fn; }};
}
const buttons = [button('confirm'), button('dismiss')];
const document = {querySelector: () => null,
                  querySelectorAll: selector => selector === '[data-kindle-link]' ? buttons : []};
const window = {};
const calls = [];
let reloads = 0, answer = true, reply = {ok: true, body: {ok: true}};
const location = {reload() { reloads += 1; }};
const confirm = () => answer;
const alerts = [];
const alert = message => alerts.push(message);
const bbT = text => text;
async function fetch(url, options) {
    calls.push([url, options.method]);
    return {ok: reply.ok, json: async () => reply.body};
}
"""
        checks = """
(async () => {
    await buttons[0].listeners.click();
    assert.deepEqual(calls, [['/api/kindle/links/D%201/confirm', 'POST']]);
    assert.equal(reloads, 1);
    answer = false;
    await buttons[1].listeners.click();
    assert.equal(calls.length, 1);
    answer = true;
    reply = {ok: false, body: {ok: false, message: 'That book already syncs with another Kindle document'}};
    await buttons[1].listeners.click();
    assert.deepEqual(alerts, ['That book already syncs with another Kindle document']);
    assert.equal(buttons[1].disabled, false);
    assert.equal(reloads, 1);
})().catch(error => { console.error(error); process.exit(1); });
"""
        result = subprocess.run([shutil.which("node"), "-e", harness + script + checks],
                                capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(result.returncode, 0, result.stderr)

    @unittest.skipUnless(shutil.which("node"), "Node required for the Integrations page JavaScript check")
    def test_integrations_lists_only_the_books_waiting_for_a_decision(self):
        import subprocess
        for mode, book_links in (("new", True), ("classic", False)):
            with self.subTest(mode):
                self.svc.set_user_credentials(self.reader.id, {"UI_MODE": mode})
                html = self.client.get("/account/integrations").get_data(as_text=True)
                self.assertIn('id="kindle_links_summary"', html)
                self.assertIn('id="kindle_links_all"', html)
                js = html[html.index("        const kindleStatusLabels"):html.index("        // Each load chain gets a number")]
                harness = """
const assert = require('node:assert/strict');
function el(tag) {
    return {tag, children: [], dataset: {}, style: {}, hidden: false, textContent: '',
            appendChild(child) { this.children.push(child); }, replaceChildren(...kids) { this.children = kids; },
            addEventListener() {}};
}
const els = {kindle_links_list: el('ul'), kindle_links_summary: el('div'), kindle_links_all: el('details'),
             kindle_links_all_list: el('ul')};
if (BOOK_LINKS) els.kindle_links_list.dataset.bookLinks = '1';
const document = {createElement: el, getElementById: id => els[id]};
function bbFormat(text, values) { return text.replace(/\\{(\\w+)\\}/g, (m, key) => values[key]); }
function kindleLinkAction() {}
""".replace("BOOK_LINKS", "true" if book_links else "false")
                checks = """
const link = (doc_id, abs_id, status) => ({doc_id, abs_id, status, title: doc_id, book_title: abs_id});
renderKindleLinks([link('A', 'a', 'linked'), link('B', 'b', 'linked'), link('C', 'c', 'suggested'),
                   link('D', 'd', 'dismissed')]);
assert.equal(els.kindle_links_summary.hidden, false);
assert.equal(els.kindle_links_summary.textContent,
             'Books paired with your Kindle: 2 · Waiting for your confirmation: 1');
assert.equal(els.kindle_links_list.children.length, 1);
const book = els.kindle_links_list.children[0].children[1];
assert.equal(book.textContent, 'c');
assert.equal(book.tag, BOOK_LINKS ? 'a' : 'span');
if (BOOK_LINKS) assert.equal(book.href, '/book/c');
assert.equal(els.kindle_links_all.hidden, false);
assert.equal(els.kindle_links_all_list.children.length, 4);
renderKindleLinks([link('A', 'a', 'linked')]);
assert.equal(els.kindle_links_summary.textContent, 'Books paired with your Kindle: 1');
assert.equal(els.kindle_links_list.children.length, 0);
renderKindleLinks([]);
assert.equal(els.kindle_links_summary.hidden, true);
assert.equal(els.kindle_links_all.hidden, true);
""".replace("BOOK_LINKS", "true" if book_links else "false")
                result = subprocess.run([shutil.which("node"), "-e", harness + js + checks],
                                        capture_output=True, text=True, encoding="utf-8")
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_book_pages_hide_kindle_without_a_connected_kindle(self):
        for mode in ("new", "classic"):
            with self.subTest(mode):
                self.assertNotIn('sendToKindle("harbor", this)', self._page(mode))

class _Numbered(_Sender):
    """A sender that gives every send its own document id, ``SENT1``, ``SENT2``, ..."""

    def send_document(self, handle, size, title, author, *, before_send):
        super().send_document(handle, size, title, author, before_send=before_send)
        return f"SENT{len(self.sent)}"


class _SendMissingBase(_Base):
    def setUp(self):
        super().setUp()
        self._stores = (kindle_discovery._sending, kindle_discovery._send_runs, kindle_discovery._send_results,
                        kindle_discovery._auto_paused_until, kindle_discovery._failed_until)
        self._send_state = [store.copy() for store in self._stores]
        for store in self._stores:
            store.clear()
        pause = patch.object(kindle_discovery, "SEND_PAUSE_SECONDS", 0)
        pause.start()
        self.addCleanup(pause.stop)
        for name, title in (("harbor.epub", "The Silent Harbor"), ("storm.epub", "Storm Season")):
            _write_epub(Path(self.tmp) / name, title, "Ann Writer")
        self.parser.resolve_book_path = lambda name: Path(self.tmp) / name
        self._claimed_at("harbor", 1000)
        self._claimed_at("storm", 2000)

    def tearDown(self):
        for store, saved in zip(self._stores, self._send_state):
            store.clear()
            store.update(saved)
        super().tearDown()

    def _claimed_at(self, abs_id, stamp, user_id=None):
        from datetime import datetime, timezone
        from src.db.models import UserBook
        when = None if stamp is None else datetime.fromtimestamp(stamp, timezone.utc).replace(tzinfo=None)
        with self.svc.get_session() as session:
            session.query(UserBook).filter(UserBook.user_id == (user_id or self.reader.id),
                                           UserBook.abs_id == abs_id).update({"created_at": when})

    def _epub_book(self, abs_id, stamp, write=True, **fields):
        if write:
            _write_epub(Path(self.tmp) / f"{abs_id}.epub", abs_id, "Ann Writer")
        self.svc.save_book(Book(**{"abs_id": abs_id, "abs_title": abs_id.title(), "ebook_filename": f"{abs_id}.epub",
                                   **fields}))
        self.svc.link_user_book(self.reader.id, abs_id)
        self._claimed_at(abs_id, stamp)

    def _missing(self, since=None):
        return [book.abs_id for book in kindle_discovery.missing_books(self.svc, self.reader.id, since)]

    def _run(self, sender, **kwargs):
        with patch.object(kindle_discovery, "KindleClient", sender):
            return kindle_discovery.send_missing(self.svc, self.parser, self.reader.id, **kwargs)


class KindleSendMissingTest(_SendMissingBase):
    def test_only_claimed_active_epub_books_not_already_on_the_kindle(self):
        self._epub_book("linked", 3000)
        self.svc.save_kindle_link(self.reader.id, "D1", "linked", SERIAL, "linked")
        self._epub_book("suggested", 3000)
        self.svc.save_kindle_link(self.reader.id, "D2", "suggested", SERIAL, "suggested")
        self._epub_book("dismissed", 3000)
        self.svc.save_kindle_link(self.reader.id, "D3", "dismissed", SERIAL, "dismissed")
        self._epub_book("receipt", 3000)
        receipt = self._cache() / f"send-{__import__('hashlib').sha256(b'receipt').hexdigest()}.json"
        receipt.parent.mkdir(parents=True, exist_ok=True)
        receipt.write_text(json.dumps({"submitted_at": time.time()}), encoding="utf-8")
        self._epub_book("paused", 3000, status="paused")
        self._epub_book("pdf_original", 3000, original_ebook_filename="pdf_original.pdf")
        self._epub_book("original", 3000, original_ebook_filename="original.epub", ebook_filename="original.kepub")
        self.svc.save_book(Book(abs_id="theirs", abs_title="Theirs", ebook_filename="harbor.epub"))
        self.svc.link_user_book(self.other.id, "theirs")
        self.svc.unlink_user_book(self.reader.id, "theirs")
        self.svc.save_book(Book(abs_id="audio", abs_title="Audio only"))
        self.svc.link_user_book(self.reader.id, "audio")
        self.assertEqual(self._missing(), ["harbor", "storm", "dismissed", "original"])

    def test_since_keeps_only_books_claimed_afterwards(self):
        self._epub_book("unknown", None)
        self.assertEqual(self._missing(since=1500), ["storm"])
        self.assertEqual(self._missing(since=2000), [])
        self.assertEqual(self._missing(), ["unknown", "harbor", "storm"])

    def test_nothing_is_missing_without_a_connected_kindle(self):
        self.svc.set_user_credentials(self.reader.id, {"KINDLE_ENABLED": "false"})
        self.assertEqual(self._missing(), [])
        self.assertEqual(self._run(_Numbered()), {"status": "not_connected", "sent": 0, "skipped": 0, "failed": 0,
                                                  "total": 0, "remaining": 0})

    def test_sends_oldest_claims_first_up_to_the_limit_and_continues_next_run(self):
        self._epub_book("third", 3000)
        sender = _Numbered()
        self.assertEqual(self._run(sender, limit=2), {"status": "done", "sent": 2, "skipped": 0, "failed": 0,
                                                      "total": 3, "remaining": 1})
        self.assertEqual([name for name, _t, _a in sender.sent], ["harbor.epub", "storm.epub"])
        self.assertEqual(self._links(), {"SENT1": ("harbor", "linked"), "SENT2": ("storm", "linked")})
        self.assertEqual(self._run(sender, limit=2)["sent"], 1)
        self.assertEqual(self._links()["SENT3"], ("third", "linked"))
        self.assertEqual(kindle_discovery.send_missing_state(self.reader.id)["result"]["remaining"], 0)

    def test_a_sign_in_refusal_or_throttling_stops_the_run(self):
        from src.api.kindle_client import KindleAuthError
        for error, reason in ((KindleAuthError("refused"), "auth"), (KindleRateLimited(60), "throttled")):
            with self.subTest(reason):
                sender = _Numbered(error=error)
                result = self._run(sender)
                self.assertEqual(len(sender.sent), 1)
                self.assertEqual((result["status"], result["reason"], result["failed"]), ("stopped", reason, 1))
                self.assertEqual(self._links(), {})

    def test_other_refusals_are_skipped_and_the_run_goes_on(self):
        (Path(self.tmp) / "harbor.epub").unlink()
        sender = _Numbered()
        self.assertEqual(self._run(sender), {"status": "done", "sent": 1, "skipped": 1, "failed": 0,
                                             "total": 2, "remaining": 0})
        self.assertEqual(self._links(), {"SENT1": ("storm", "linked")})

    def test_one_run_per_reader_and_progress_while_it_runs(self):
        seen = []
        sender = _Numbered(after_send=lambda: seen.append(kindle_discovery.send_missing_state(self.reader.id)))
        self.assertTrue(kindle_discovery.reserve_send(self.reader.id))
        self.assertEqual(self._run(sender), {"status": "running"})
        self.assertEqual(sender.sent, [])
        self._run(sender, reserved=True)
        self.assertTrue(seen[0]["running"])
        self.assertEqual(seen[1]["result"], {"status": "running", "sent": 1, "skipped": 0, "failed": 0,
                                             "total": 2, "remaining": 1})
        self.assertFalse(kindle_discovery.send_missing_state(self.reader.id)["running"])
        self.assertEqual(kindle_discovery.send_missing_state(self.other.id), {"running": False, "busy": False, "result": None})


class KindleSendMissingReviewTest(_SendMissingBase):
    """Codex review of Phase 7: no unwanted or repeated uploads."""

    def test_a_book_removed_and_added_again_is_not_sent_twice(self):
        sender = _Numbered()
        self._run(sender, since=1500)
        self.svc.unlink_user_book(self.reader.id, "storm")
        self.svc.link_user_book(self.reader.id, "storm")
        self._claimed_at("storm", 9000)
        self._run(sender, since=1500)
        self.assertEqual([name for name, _t, _a in sender.sent], ["storm.epub"])

    def test_books_that_cannot_be_sent_do_not_use_up_the_limit(self):
        for abs_id, stamp in (("gone1", 100), ("gone2", 200), ("gone3", 300)):
            self._epub_book(abs_id, stamp, write=False)
        sender = _Numbered()
        result = self._run(sender, limit=1)
        self.assertEqual([name for name, _t, _a in sender.sent], ["harbor.epub"])
        self.assertEqual((result["skipped"], result["remaining"]), (3, 1))

    def test_an_uncertain_send_stops_the_run(self):
        sender = _Numbered(error=KindleSendUncertain("reply lost"))
        result = self._run(sender)
        self.assertEqual((len(sender.sent), result["status"], result["reason"]), (1, "stopped", "uncertain"))

    def test_a_book_amazon_refused_is_not_sent_again_for_a_day(self):
        sender = _Numbered(error=KindleError("rejected"))
        self.assertEqual(self._run(sender)["failed"], 2)
        self.assertEqual(self._run(sender)["total"], 0)
        self.assertEqual(len(sender.sent), 2)

    def _new_matches(self, sender):
        with patch.object(kindle_discovery, "KindleClient", sender):
            return kindle_discovery.send_new_matches(self.svc, self.parser, self.reader.id)

    def test_new_matches_pause_after_a_sign_in_refusal_or_throttling(self):
        from src.api.kindle_client import KindleAuthError
        self.svc.set_user_credentials(self.reader.id, {"KINDLE_SEND_ON_MATCH": "true",
                                                       "KINDLE_SEND_ON_MATCH_SINCE": "1500"})
        for error in (KindleAuthError("refused"), KindleRateLimited(60)):
            with self.subTest(type(error).__name__):
                kindle_discovery._auto_paused_until.clear()
                sender = _Numbered(error=error)
                self.assertEqual(self._new_matches(sender)["status"], "stopped")
                self.assertIsNone(self._new_matches(sender))
                self.assertEqual(len(sender.sent), 1)

    def test_a_new_matches_run_leaves_the_backfill_result_alone(self):
        kindle_discovery._send_results[self.reader.id] = {"status": "done", "sent": 4}
        self.svc.set_user_credentials(self.reader.id, {"KINDLE_SEND_ON_MATCH": "true",
                                                       "KINDLE_SEND_ON_MATCH_SINCE": "1500"})
        self.assertEqual(self._new_matches(_Numbered())["sent"], 1)
        self.assertEqual(kindle_discovery.send_missing_state(self.reader.id)["result"], {"status": "done", "sent": 4})

    def test_a_start_time_that_is_not_a_number_counts_as_off(self):
        for value in ("nan", "inf", "soon"):
            with self.subTest(value):
                self.svc.set_user_credentials(self.reader.id, {"KINDLE_SEND_ON_MATCH": "true",
                                                               "KINDLE_SEND_ON_MATCH_SINCE": value})
                self.assertIsNone(kindle_discovery.send_on_match_since(self.svc, self.reader.id))


class KindleSendOnMatchPollerTest(_SendMissingBase):
    """The Kindle poll tick sends books claimed after "Send new matches to my Kindle" was switched on."""

    class _Inline:
        def __init__(self, target=None, args=(), kwargs=None, daemon=None):
            self.run = lambda: target(*args, **(kwargs or {}))

        def start(self):
            self.run()

    def _tick(self, sender):
        from src.services.client_poller import ClientPoller
        from src.sync_clients.kindle_sync_client import KindleSyncClient
        client = KindleSyncClient(self.parser, database_service=self.svc, user_id=self.reader.id)
        registry = Mock()
        registry.get_clients.side_effect = lambda uid: Mock(
            sync_clients={"Kindle": client} if uid == self.reader.id else {})
        poller = ClientPoller(self.svc, Mock(), {}, user_client_registry=registry)
        with patch.object(kindle_discovery, "KindleClient", sender), \
                patch("src.services.client_poller.threading.Thread", self._Inline):
            poller._poll_client("Kindle")

    def _switch(self, value, since=1500):
        self.svc.set_user_credentials(self.reader.id, {"KINDLE_SEND_ON_MATCH": value,
                                                       "KINDLE_SEND_ON_MATCH_SINCE": str(since)})

    def test_off_sends_nothing(self):
        self._switch("false")
        sender = _Numbered()
        self._tick(sender)
        self.assertEqual(sender.sent, [])

    def test_on_sends_books_claimed_afterwards_three_per_tick(self):
        for abs_id, stamp in (("third", 3000), ("fourth", 4000), ("fifth", 5000)):
            self._epub_book(abs_id, stamp)
        for spelling in ("true", "on"):
            with self.subTest(spelling):
                self._switch(spelling)
                sender = _Numbered()
                self._tick(sender)
                self.assertEqual([name for name, _t, _a in sender.sent], ["storm.epub", "third.epub", "fourth.epub"])
                kindle_discovery.forget_device(self.svc, self.reader.id, SERIAL)
                self._connect(self.reader.id)

    def test_on_without_a_start_time_or_a_connected_kindle_sends_nothing(self):
        self.svc.set_user_credentials(self.reader.id, {"KINDLE_SEND_ON_MATCH": "true",
                                                       "KINDLE_SEND_ON_MATCH_SINCE": ""})
        sender = _Numbered()
        self._tick(sender)
        self._switch("true")
        self.svc.set_user_credentials(self.reader.id, {"KINDLE_ADP_TOKEN": ""})
        self._tick(sender)
        self.assertEqual(sender.sent, [])


BOTH = {"abs_ids": ["harbor", "storm"]}


class KindleSendMissingRoutesTest(_AppMixin, _SendMissingBase):
    """Account → Integrations: "Send my books to Kindle"."""

    def _discovered(self):
        kindle_discovery._last_result[self.reader.id] = {"status": "done"}
        kindle_discovery._discovered_on[self.reader.id] = SERIAL

    def test_preview_lists_the_books_that_would_be_sent(self):
        self.svc.save_kindle_link(self.reader.id, "D1", "harbor", SERIAL, "suggested")
        data = self.client.get("/api/kindle/send-missing").get_json()
        self.assertEqual((data["count"], data["books"], data["running"]),
                         (1, [{"abs_id": "storm", "title": "Storm Season"}], False))

    def test_sending_needs_a_finished_discovery_first(self):
        with patch.object(kindle_discovery, "KindleClient", _Numbered()) as fake:
            self.assertEqual(self.client.post("/api/kindle/send-missing").status_code, 409)
            kindle_discovery.reserve(self.reader.id)
            self._discovered()
            self.assertEqual(self.client.post("/api/kindle/send-missing").status_code, 409)
        self.assertEqual(fake.sent, [])

    def test_confirm_sends_in_the_background_and_reports_the_result(self):
        self._discovered()
        with patch.object(kindle_discovery, "KindleClient", _Numbered()):
            resp = self.client.post("/api/kindle/send-missing", json=BOTH)
        self.assertEqual(resp.status_code, 202)
        data = self.client.get("/api/kindle/send-missing").get_json()
        self.assertEqual(data["result"], {"status": "done", "sent": 2, "skipped": 0, "failed": 0,
                                          "total": 2, "remaining": 0})
        self.assertEqual(data["count"], 0)
        self.assertEqual(self._links(), {"SENT1": ("harbor", "linked"), "SENT2": ("storm", "linked")})

    def test_a_backfill_run_sends_at_most_twenty(self):
        self._discovered()
        spawned = []
        with patch("src.web_server._spawn_user_background", lambda *a, **k: spawned.append(a)):
            self.assertEqual(self.client.post("/api/kindle/send-missing", json=BOTH).status_code, 202)
            self.assertTrue(self.client.get("/api/kindle/send-missing").get_json()["running"])
            again = self.client.post("/api/kindle/send-missing", json=BOTH)
        self.assertEqual((again.status_code, again.get_json()["running"]), (202, True))
        self.assertEqual(len(spawned), 1)
        self.assertEqual(spawned[0][0], kindle_discovery.send_missing)
        self.assertEqual(spawned[0][3:], (self.reader.id, None, 20, True, "backfill", ["harbor", "storm"]))

    def test_signed_out_or_not_connected_and_only_the_readers_own_run(self):
        kindle_discovery.reserve_send(self.other.id)
        self.assertFalse(self.client.get("/api/kindle/send-missing").get_json()["running"])
        self.svc.set_user_credentials(self.reader.id, {"KINDLE_ADP_TOKEN": ""})
        self._discovered()
        self.assertEqual(self.client.post("/api/kindle/send-missing").status_code, 400)
        self.assertEqual(self.client.get("/api/kindle/send-missing").get_json()["connected"], False)
        self.client.post("/logout")
        self.assertEqual(self.client.get("/api/kindle/send-missing").status_code, 401)
        self.assertEqual(self.client.post("/api/kindle/send-missing").status_code, 401)

    def test_switching_send_new_matches_on_records_when(self):
        before = time.time()
        self.client.post("/account/integrations", data={"KINDLE_ENABLED": "on", "KINDLE_SEND_ON_MATCH": "on"})
        since = self.svc.get_user_credentials(self.reader.id)["KINDLE_SEND_ON_MATCH_SINCE"]
        self.assertGreaterEqual(float(since), before)
        self.client.post("/account/integrations", data={"KINDLE_ENABLED": "on", "KINDLE_SEND_ON_MATCH": "on"})
        self.assertEqual(self.svc.get_user_credentials(self.reader.id)["KINDLE_SEND_ON_MATCH_SINCE"], since)
        self.client.post("/account/integrations", data={"KINDLE_ENABLED": "on"})
        creds = self.svc.get_user_credentials(self.reader.id)
        self.assertEqual((creds["KINDLE_SEND_ON_MATCH"], creds.get("KINDLE_SEND_ON_MATCH_SINCE") or ""), ("false", ""))

    def test_a_discovery_that_left_documents_unchecked_does_not_count(self):
        kindle_discovery._last_result[self.reader.id] = {"status": "done", "skipped": 1, "complete": True}
        self.assertEqual(self.client.post("/api/kindle/send-missing").status_code, 409)

    def test_a_discovery_of_a_former_device_does_not_count(self):
        self._discovered()
        self.assertEqual(self.client.post("/api/kindle/disconnect").status_code, 200)
        self._connect(self.reader.id, OTHER_SERIAL)
        self.assertEqual(self.client.post("/api/kindle/send-missing").status_code, 409)

    def test_reconnecting_restarts_the_new_match_clock(self):
        from tests.test_kindle_connect import LANDING, _creds
        self.svc.set_user_credentials(self.reader.id, {"KINDLE_SEND_ON_MATCH": "true",
                                                       "KINDLE_SEND_ON_MATCH_SINCE": "1500"})
        self._discovered()
        before = time.time()
        self.assertEqual(self.client.post("/api/kindle/connect/start").status_code, 200)
        with patch.object(kindle_routes.kindle_client, "register", return_value={**_creds(), "device_serial": OTHER_SERIAL}):
            self.assertEqual(self.client.post("/api/kindle/connect/finish", json={"url": LANDING}).status_code, 200)
        self.assertGreaterEqual(kindle_discovery.send_on_match_since(self.svc, self.reader.id), before)
        self.assertEqual(self.client.post("/api/kindle/send-missing").status_code, 409)

    def test_sharing_the_whole_library_restarts_the_new_match_clock(self):
        import src.web_server as ws
        self.svc.set_user_credentials(self.reader.id, {"KINDLE_SEND_ON_MATCH": "true",
                                                       "KINDLE_SEND_ON_MATCH_SINCE": "1500"})
        self.svc.save_book(Book(abs_id="theirs", abs_title="Theirs", ebook_filename="harbor.epub"))
        self.svc.link_user_book(self.other.id, "theirs")
        self.svc.unlink_user_book(self.reader.id, "theirs")
        before = time.time()
        with patch.dict(os.environ, {"SHARE_ALL_BOOKS_WITH_ALL_USERS": "true"}):
            self.assertGreater(ws._share_library_with_new_user(self.reader, returning=True), 0)
        self.assertGreaterEqual(kindle_discovery.send_on_match_since(self.svc, self.reader.id), before)

    def test_new_matches_being_sent_make_the_button_wait(self):
        self._discovered()
        kindle_discovery.reserve_send(self.reader.id, kindle_discovery.AUTO)
        resp = self.client.post("/api/kindle/send-missing", json=BOTH)
        self.assertEqual(resp.status_code, 409)
        state = self.client.get("/api/kindle/send-missing?books=0").get_json()
        self.assertEqual((state["running"], state["busy"]), (False, True))

    def test_progress_polling_skips_the_book_list(self):
        with patch.object(kindle_discovery, "missing_books", side_effect=AssertionError("listed")):
            data = self.client.get("/api/kindle/send-missing?books=0").get_json()
        self.assertEqual(data, {"ok": True, "running": False, "busy": False, "result": None})

    def test_integrations_pages_offer_both_controls(self):
        for mode in ("classic", "new"):
            with self.subTest(mode):
                self.svc.set_user_credentials(self.reader.id, {"UI_MODE": mode})
                html = self.client.get("/account/integrations").get_data(as_text=True)
                self.assertIn('name="KINDLE_SEND_ON_MATCH"', html)
                self.assertIn('onclick="sendMissingToKindle()"', html)
                self.assertIn("function sendMissingToKindle()", html)
                self.assertNotIn("KINDLE_SEND_ON_MATCH_SINCE", html)



class KindleWholeFeatureSendReviewTest(_SendMissingBase):
    """Codex whole-feature review: a send run never outlives the reader's consent or account."""

    def _opt_in(self, since="500"):
        self.svc.set_user_credentials(self.reader.id, {"KINDLE_SEND_ON_MATCH": "true",
                                                       "KINDLE_SEND_ON_MATCH_SINCE": since})

    def _new_matches(self, sender):
        with patch.object(kindle_discovery, "KindleClient", sender):
            return kindle_discovery.send_new_matches(self.svc, self.parser, self.reader.id)

    def test_switching_new_matches_off_or_on_again_stops_the_run(self):
        for change in ({"KINDLE_SEND_ON_MATCH": "false", "KINDLE_SEND_ON_MATCH_SINCE": ""},
                       {"KINDLE_SEND_ON_MATCH_SINCE": "9999999999"}):
            with self.subTest(change):
                kindle_discovery.forget_device(self.svc, self.reader.id, SERIAL)
                self._connect(self.reader.id)
                self._opt_in()
                sender = _Numbered(after_send=lambda: self.svc.set_user_credentials(self.reader.id, change))
                result = self._new_matches(sender)
                self.assertEqual(len(sender.sent), 1)
                self.assertEqual((result["status"], result["reason"]), ("stopped", "cancelled"))

    def test_a_reconnect_between_books_stops_the_run(self):
        sender = _Numbered(after_send=lambda: self._connect(self.reader.id, OTHER_SERIAL))
        result = self._run(sender)
        self.assertEqual(len(sender.sent), 1)
        self.assertEqual((result["status"], result["reason"]), ("stopped", "cancelled"))
        self.assertEqual(self._links(serial=OTHER_SERIAL), {})

    def test_a_reconnect_during_an_upload_sends_nothing_to_the_new_account(self):
        sender = _Numbered(after_slot=lambda: self._connect(self.reader.id, OTHER_SERIAL))
        result = self._run(sender)
        self.assertEqual((sender.sent, result["status"], result["failed"]), ([], "stopped", 0))

    def test_a_backfill_sends_only_the_books_the_reader_confirmed(self):
        self._epub_book("later", 3000)
        sender = _Numbered()
        result = self._run(sender, abs_ids=["storm"])
        self.assertEqual([name for name, _t, _a in sender.sent], ["storm.epub"])
        self.assertEqual(result["total"], 1)

    def test_another_ebook_under_the_same_book_unpairs_the_kindle_and_can_be_sent(self):
        self._run(_Numbered(), abs_ids=["harbor"])

        def rematch(filename):
            previous = self.svc.get_book("harbor")
            book = Book(abs_id="harbor", abs_title="The Silent Harbor", ebook_filename=filename,
                        original_ebook_filename=filename)
            self.svc.save_book(book)
            kindle_discovery.forget_replaced_ebook(self.svc, previous, book)

        rematch("harbor.epub")
        self.assertIn("SENT1", self._links())
        self.assertIsNotNone(self.svc.get_state("harbor", "kindle", user_id=self.reader.id))
        _write_epub(Path(self.tmp) / "harbor2.epub", "The Silent Harbor", "Ann Writer")
        rematch("harbor2.epub")
        self.assertEqual(self._links(), {})
        self.assertIsNone(self.svc.get_state("harbor", "kindle", user_id=self.reader.id))
        self.assertEqual(self._missing(), ["harbor", "storm"])

    def test_a_book_found_on_the_kindle_is_not_sent_after_it_is_removed_and_added_again(self):
        self._discover(_Client({"documents": [_doc()], "complete": True}, {DOC: BOOK_TEXT}))
        self.assertEqual(self._links(), {DOC: ("harbor", "linked")})
        self.svc.unlink_user_book(self.reader.id, "harbor")
        self.svc.link_user_book(self.reader.id, "harbor")
        self.assertEqual(self._missing(), ["storm"])


class KindleWholeFeatureRoutesReviewTest(_AppMixin, _SendMissingBase):
    """Codex whole-feature review: what the pages and the admin can start."""

    def _discovered(self):
        kindle_discovery._last_result[self.reader.id] = {"status": "done"}
        kindle_discovery._discovered_on[self.reader.id] = SERIAL

    def test_a_former_accounts_discovery_finishing_late_does_not_count(self):
        def late(db, parser, user_id):
            self._connect(user_id, OTHER_SERIAL)
            return {"status": "done", "complete": True, "linked": 0, "suggested": 0, "unmatched": 0, "skipped": 0}

        with patch.object(kindle_discovery, "_discover", late):
            kindle_discovery.discover(self.svc, self.parser, self.reader.id)
        self.assertEqual(self.client.post("/api/kindle/send-missing", json={"abs_ids": ["harbor"]}).status_code, 409)

    def test_the_button_sends_the_previewed_books_only(self):
        self._discovered()
        preview = self.client.get("/api/kindle/send-missing").get_json()
        self._epub_book("later", 3000)
        sender = _Numbered()
        with patch.object(kindle_discovery, "KindleClient", sender):
            resp = self.client.post("/api/kindle/send-missing",
                                    json={"abs_ids": [book["abs_id"] for book in preview["books"]]})
        self.assertEqual(resp.status_code, 202)
        self.assertEqual([name for name, _t, _a in sender.sent], ["harbor.epub", "storm.epub"])
        self.assertEqual(self.client.post("/api/kindle/send-missing").status_code, 400)

    def test_dismissing_a_found_pairing_lets_the_book_be_sent(self):
        self.svc.save_kindle_link(self.reader.id, DOC, "harbor", SERIAL, "suggested")
        self.assertEqual(self.client.post(f"/api/kindle/links/{DOC}/confirm").status_code, 200)
        self.assertEqual(self.client.post(f"/api/kindle/links/{DOC}/dismiss").status_code, 200)
        self.svc.unlink_user_book(self.reader.id, "harbor")
        self.svc.link_user_book(self.reader.id, "harbor")
        self.assertEqual(self._missing(), ["storm", "harbor"])

    def test_sharing_the_catalog_restarts_every_readers_new_match_clock(self):
        from src.web.admin_actions import _apply_user_admin_action
        self.svc.set_user_credentials(self.reader.id, {"KINDLE_SEND_ON_MATCH": "true",
                                                       "KINDLE_SEND_ON_MATCH_SINCE": "1500"})
        self.svc.save_book(Book(abs_id="theirs", abs_title="Theirs", ebook_filename="harbor.epub"))
        self.svc.link_user_book(self.other.id, "theirs")
        self.svc.unlink_user_book(self.reader.id, "theirs")
        before = time.time()
        with patch.dict(os.environ, {"SHARE_ALL_BOOKS_WITH_ALL_USERS": "true"}):
            _message, error = _apply_user_admin_action({"action": "share_library"})
        self.assertIsNone(error)
        self.assertGreaterEqual(kindle_discovery.send_on_match_since(self.svc, self.reader.id), before)

    def test_an_admin_cannot_switch_new_matches_on_for_a_reader(self):
        self.svc.create_user("boss", "pw", role="admin")
        self.client.post("/logout")
        self.client.post("/login", data={"username": "boss", "password": "pw"})
        self.client.post(f"/admin/users/{self.reader.id}/integrations",
                         data={"KINDLE_ENABLED": "on", "KINDLE_SEND_ON_MATCH": "on"})
        creds = self.svc.get_user_credentials(self.reader.id)
        self.assertNotEqual(creds.get("KINDLE_SEND_ON_MATCH"), "true")
        self.svc.set_user_credentials(self.reader.id, {"KINDLE_SEND_ON_MATCH": "true",
                                                       "KINDLE_SEND_ON_MATCH_SINCE": "1500"})
        self.client.post(f"/admin/users/{self.reader.id}/integrations", data={"KINDLE_ENABLED": "on"})
        creds = self.svc.get_user_credentials(self.reader.id)
        self.assertEqual((creds["KINDLE_SEND_ON_MATCH"], creds["KINDLE_SEND_ON_MATCH_SINCE"]), ("true", "1500"))
        page = self.client.get(f"/admin/users/{self.reader.id}/integrations").get_data(as_text=True)
        self.assertNotIn('name="KINDLE_SEND_ON_MATCH"', page)


if __name__ == "__main__":
    unittest.main()
