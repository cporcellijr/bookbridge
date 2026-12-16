"""Stock Kindle Phase 4: reading and writing positions of linked Send-to-Kindle documents."""

import json
import logging
import os
import random
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from src.api.kindle_client import KindleAuthError, KindleDocumentNotFound, KindleError, KindleRateLimited
from src.db.database_service import DatabaseService
from src.db.models import Book, State
from src.services import kindle_discovery, write_tracker
from src.sync_clients import kindle_sync_client as ksc
from src.sync_clients.kindle_sync_client import KindleSyncClient, block_start, locate_text
from src.sync_clients.sync_client_interface import LocatorResult, UpdateProgressRequest
from src.utils import logging_utils
from src.utils.logging_utils import PersistentConditionLogger, get_persistent_condition_logger
from src.utils.mobi_text import mobi_html, plain_text_map
from tests.test_kindle_client import _mobi

SERIAL = "ab" * 16
DOC = "184926846E504E009C3A1C33F5B6EAA5"
GUID = "CR!GUID"
BINDING = f"{SERIAL}:{DOC}"


def _paragraphs(count: int = 40, words: int = 60) -> list:
    rng = random.Random(7)
    vocab = [f"w{rng.randrange(1000000)}" for _ in range(20000)]
    return [" ".join(rng.choice(vocab) for _ in range(words)) for _ in range(count)]


PARAS = _paragraphs()
HTML = ("<html><head><title>x</title></head><body>"
        + "".join(f'<p class="c{i}">{p}</p>' for i, p in enumerate(PARAS)) + "</body></html>").encode()


def _mobi_bytes(html: bytes = HTML) -> bytes:
    return _mobi([html[i:i + 4096] for i in range(0, len(html), 4096)], len(html), flags=0, compression=1)


def _offset_of(phrase: str) -> int:
    return HTML.index(phrase.encode())


def _prev(pct: float) -> State:
    """The Kindle's saved state for the linked document."""
    return State(abs_id="harbor", client_name="kindle", percentage=pct, locator_json=json.dumps({"kindle_doc": BINDING}))


class _Kindle:
    """Stands in for KindleClient: one document's sidecar, recording writes."""

    def __init__(self, positions=None, error=None, confirm=True, mobi=None, on_write=None):
        self.positions = list(positions or [{"guid": GUID, "most_recent": 0, "furthest": 0}])
        self.error, self.confirm, self.mobi, self.on_write = error, confirm, mobi or _mobi_bytes(), on_write
        self.writes, self.downloads, self.reads = [], [], 0

    def __call__(self, creds):
        return self

    def get_position(self, doc_id):
        self.reads += 1
        if self.error:
            raise self.error
        return self.positions[min(self.reads - 1, len(self.positions) - 1)]

    def download(self, doc_id, dest):
        self.downloads.append(doc_id)
        Path(dest).write_bytes(self.mobi)
        return dest

    def set_position(self, doc_id, guid, pos):
        if self.on_write:
            self.on_write()
        self.writes.append((doc_id, guid, pos))
        return self.confirm


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._env = {k: os.environ.get(k) for k in ("DATA_DIR", "KINDLE_ENABLED")}
        os.environ["DATA_DIR"] = self.tmp
        os.environ.pop("KINDLE_ENABLED", None)
        self.svc = DatabaseService(os.path.join(self.tmp, "kindle.db"))
        self.reader = self.svc.create_user("reader", "pw", role="user")
        self.svc.set_user_credentials(self.reader.id, {"KINDLE_ENABLED": "true", "KINDLE_ADP_TOKEN": "T",
                                                       "KINDLE_DEVICE_KEY": "K", "KINDLE_DEVICE_SERIAL": SERIAL})
        self.book = Book(abs_id="harbor", abs_title="The Silent Harbor", ebook_filename="harbor.epub")
        self.svc.save_book(self.book)
        self.svc.link_user_book(self.reader.id, "harbor")
        self.svc.save_kindle_link(self.reader.id, DOC, "harbor", SERIAL, "linked")
        self.parser = Mock(fuzzy_threshold=80)
        self.client = KindleSyncClient(self.parser, database_service=self.svc, user_id=self.reader.id)
        self._writes = dict(write_tracker._recent_writes)
        write_tracker._recent_writes.clear()
        ksc._document_map.cache_clear()
        ksc._throttled_until.clear()
        ksc._conversion_wait.clear()
        own_logger = patch.object(logging_utils, "_persistent_condition_logger", PersistentConditionLogger())
        own_logger.start()
        self.addCleanup(own_logger.stop)

    def tearDown(self):
        write_tracker._recent_writes.clear()
        write_tracker._recent_writes.update(self._writes)
        ksc._document_map.cache_clear()
        ksc._throttled_until.clear()
        ksc._conversion_wait.clear()
        for key, value in self._env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _cache(self, mobi: bytes = None, size: int = 1000) -> Path:
        folder = kindle_discovery.kindle_cache_dir(self.reader.id, SERIAL)
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{DOC}-{size}.mobi"
        path.write_bytes(mobi or _mobi_bytes())
        return path

    def _state(self, kindle, prev=None):
        with patch.object(ksc, "KindleClient", kindle):
            return self.client.get_service_state(self.book, prev)

    def _write(self, kindle, txt, pct):
        request = UpdateProgressRequest(locator_result=LocatorResult(percentage=pct), txt=txt)
        with patch.object(ksc, "KindleClient", kindle):
            return self.client.update_progress(self.book, request)


class LocateAndSnapTest(unittest.TestCase):
    def test_a_unique_ten_word_run_is_found(self):
        text = " ".join(PARAS)
        phrase = " ".join(PARAS[20].split()[5:30])
        self.assertEqual(locate_text(text, phrase, 0.9), text.index(phrase))

    def test_a_repeated_phrase_resolves_to_the_occurrence_nearest_the_hint(self):
        text = "alpha beta gamma " + "x " * 500 + "alpha beta gamma " + "y " * 500
        second = text.index("alpha beta gamma", 1)
        self.assertEqual(locate_text(text, "alpha beta gamma", 0.6), second)
        self.assertEqual(locate_text(text, "alpha beta gamma", 0.0), 0)

    def test_close_but_not_identical_text_is_found_near_the_hint(self):
        text = " ".join(PARAS)
        words = PARAS[30].split()[:12]
        words[4] = words[4] + "z"
        at = locate_text(text, " ".join(words), 30 / 40)
        self.assertLess(abs(at - text.index(PARAS[30])), 20)

    def test_the_whole_phrase_wins_over_a_later_unique_run(self):
        opening = "she said that it was late and that the night was cold"
        phrase = opening + " " + PARAS[12]
        text = opening + " " + PARAS[3] + " " + phrase + " " + PARAS[20]
        self.assertEqual(locate_text(text, phrase, 0.5), text.index(phrase))
        # Not verbatim at the end: the first unique run is found and moved back to where the phrase starts.
        self.assertEqual(locate_text(text, phrase + " extra", 0.5), text.index(phrase))

    def test_a_short_phrase_is_never_matched_fuzzily(self):
        text = " ".join(PARAS) + " a cat sat here"
        self.assertIsNone(locate_text(text, "a car", 0.98))

    def test_text_that_is_not_there_is_not_found(self):
        self.assertIsNone(locate_text(" ".join(PARAS), "nothing like this appears anywhere at all", 0.5))
        self.assertIsNone(locate_text(" ".join(PARAS), "", 0.5))

    def test_a_position_snaps_to_its_enclosing_block(self):
        markup = b'<div class="a"><p>one two</p> loose text <span>three</span></div><p>four <i>five</i></p>'
        self.assertEqual(block_start(markup, markup.index(b"two")), markup.index(b"<p>one"))
        self.assertEqual(block_start(markup, markup.index(b"loose")), 0)
        self.assertEqual(block_start(markup, markup.index(b"five")), markup.index(b"<p>four"))
        self.assertEqual(block_start(b"plain words", 6), 6)

    def test_only_real_open_blocks_count(self):
        cases = (
            (b'<p>one</p><span title="<p>">two</span>', b"two", b"two"),
            (b'<p>one</p><!-- a > b <p> --><b>two</b>', b"two", b"two"),
            (b'<div id="o"><div>in</div> two</div>', b"two", b'<div id="o">'),
            (b'<p>one</p><p/> two', b"two", b"two"),
            (b'<div id="o"><p>one</div> two', b"two", b"two"),
        )
        for markup, at, expected in cases:
            with self.subTest(markup):
                self.assertEqual(block_start(markup, markup.index(at)), markup.index(expected))


class KindleReadTest(_Base):
    def test_position_is_read_as_a_plain_text_fraction(self):
        self._cache()
        offset = _offset_of(PARAS[10])
        state = self._state(_Kindle([{"guid": GUID, "most_recent": offset, "furthest": offset}]), _prev(0.1))
        text, offsets = plain_text_map(mobi_html(_mobi_bytes()))
        self.assertAlmostEqual(state.current["pct"], text.index(PARAS[10]) / len(text))
        self.assertEqual(state.current["kindle_offset"], offset)
        self.assertEqual(state.current["kindle_doc"], BINDING)
        self.assertAlmostEqual(state.delta, abs(state.current["pct"] - 0.1))
        self.assertEqual(state.display[0], "Kindle")
        self.assertEqual(self.client.get_text_from_current_state(self.book, state),
                         text[text.index(PARAS[10]):text.index(PARAS[10]) + ksc.TEXT_WINDOW])

    def test_a_missing_download_is_fetched_once(self):
        kindle = _Kindle([{"guid": GUID, "most_recent": 0, "furthest": 0}])
        self.assertIsNotNone(self._state(kindle))
        self.assertIsNotNone(self._state(kindle))
        self.assertEqual(kindle.downloads, [DOC])

    def test_unusable_reads_leave_progress_alone(self):
        self._cache()
        cases = (
            ("never opened", _Kindle([None])),
            ("no position record", _Kindle([{"guid": GUID, "most_recent": None, "furthest": None}])),
            ("past the end", _Kindle([{"guid": GUID, "most_recent": len(HTML), "furthest": 0}])),
            ("negative", _Kindle([{"guid": GUID, "most_recent": -1, "furthest": 0}])),
            ("deleted on Amazon", _Kindle(error=KindleDocumentNotFound(DOC))),
            ("sign-in revoked", _Kindle(error=KindleAuthError("Stored Kindle device token is malformed"))),
            ("Amazon error", _Kindle(error=KindleError("Amazon returned HTTP 500"))),
        )
        for label, kindle in cases:
            self.client = KindleSyncClient(self.parser, database_service=self.svc, user_id=self.reader.id)
            get_persistent_condition_logger().reset()
            with self.subTest(label), self.assertLogs("src.sync_clients.kindle_sync_client", level="INFO"):
                self.assertIsNone(self._state(kindle))

    def _sent(self, age: float = 0.0, offset=None):
        """The state send_book leaves: this document was sent by BookBridge ``age`` seconds ago."""
        metadata = {"kindle_doc": BINDING, kindle_discovery.SENT_MARKER: True}
        if offset is not None:
            metadata["kindle_offset"] = offset
        state = State(abs_id="harbor", client_name="kindle", percentage=0.0, user_id=self.reader.id,
                      last_updated=time.time() - age, locator_json=json.dumps(metadata))
        self.svc.save_state(state)
        return self.svc.get_state("harbor", "kindle", user_id=self.reader.id)

    def test_a_sent_document_waits_to_be_opened_however_long_it_takes(self):
        gone = _Kindle(error=KindleDocumentNotFound(DOC))
        # Sent hours or days ago and never opened: Amazon still answers "not found", and that is no warning.
        for age in (0.0, kindle_discovery.SENT_GRACE_SECONDS + 1, 30 * 86400.0):
            get_persistent_condition_logger().reset()
            ksc._conversion_wait.clear()
            self._sent(age=age)
            with self.subTest(age=age), self.assertLogs("src.sync_clients.kindle_sync_client", level="INFO") as logs:
                self.assertIsNone(self._state(gone))
            self.assertEqual([r.levelname for r in logs.records], ["INFO"])
            self.assertIn("waiting to be opened", logs.output[0])
        # Once a position was read, "not found" means the document left the library.
        get_persistent_condition_logger().reset()
        self._sent(offset=_offset_of(PARAS[0]))
        with self.assertLogs("src.sync_clients.kindle_sync_client", level="INFO") as logs:
            self.assertIsNone(self._state(gone))
        self.assertEqual([r.levelname for r in logs.records], ["WARNING"])
        self.assertIn("no longer in", logs.output[0])

    def test_a_write_to_a_document_being_prepared_downloads_nothing(self):
        self._sent()
        for kindle in (_Kindle(error=KindleDocumentNotFound(DOC)), _Kindle([{"guid": None, "most_recent": None}])):
            with self.subTest(kindle.error), self.assertLogs("src.sync_clients.kindle_sync_client", level="INFO") as logs:
                self.assertTrue(self._write(kindle, PARAS[5], 0.2).skipped)
            self.assertEqual((kindle.downloads, kindle.writes), ([], []))
            self.assertTrue(all(r.levelname == "INFO" for r in logs.records))

    def test_a_sent_document_is_a_placeholder_until_read_on_the_kindle(self):
        self._cache()
        opened = _offset_of(PARAS[0])
        state = self._state(_Kindle([{"guid": GUID, "most_recent": opened, "furthest": opened}]), self._sent())
        self.assertTrue(state.follower_only)
        self.assertEqual(state.delta, 0.0)
        saved = self.svc.get_state("harbor", "kindle", user_id=self.reader.id)
        metadata = json.loads(saved.locator_json)
        self.assertEqual((metadata["kindle_offset"], metadata[kindle_discovery.SENT_MARKER]), (opened, True))
        # Still where it opened: still a placeholder.
        self.assertTrue(self._state(_Kindle([{"guid": GUID, "most_recent": opened, "furthest": 0}]), saved).follower_only)
        # Read on the Kindle: an ordinary position that moved from where it opened.
        moved = self._state(_Kindle([{"guid": GUID, "most_recent": _offset_of(PARAS[10]), "furthest": 0}]), saved)
        self.assertFalse(moved.follower_only)
        self.assertGreater(moved.delta, 0)
        self.assertNotIn(kindle_discovery.SENT_MARKER, moved.current)

    def test_an_unreadable_cached_copy_is_downloaded_again(self):
        self._cache(b"not a mobi")
        kindle = _Kindle()
        with self.assertLogs("src.sync_clients.kindle_sync_client", level="WARNING"):
            self.assertIsNotNone(self._state(kindle, _prev(0.0)))
        self.assertEqual(kindle.downloads, [DOC])

    def test_an_unreadable_download_leaves_progress_alone(self):
        with self.assertLogs("src.sync_clients.kindle_sync_client", level="WARNING"):
            self.assertIsNone(self._state(_Kindle(mobi=b"not a mobi")))

    def test_a_position_after_the_last_word_is_the_end_of_the_book(self):
        self._cache()
        end = HTML.rindex(b"</p>")
        state = self._state(_Kindle([{"guid": GUID, "most_recent": end, "furthest": end}]), _prev(0.9))
        self.assertEqual(state.current["pct"], 1.0)
        text, _ = plain_text_map(mobi_html(_mobi_bytes()))
        self.assertEqual(self.client.get_text_from_current_state(self.book, state), text[-ksc.TEXT_WINDOW:])

    def test_the_first_reading_of_a_document_is_its_starting_point(self):
        self._cache()
        at = _Kindle([{"guid": GUID, "most_recent": _offset_of(PARAS[20]), "furthest": 0}])
        for label, prev in (("never read", None), ("another document", State(
                abs_id="harbor", client_name="kindle", percentage=0.9,
                locator_json=json.dumps({"kindle_doc": f"{SERIAL}:OTHERDOC"})))):
            with self.subTest(label):
                with self.assertLogs("src.sync_clients.kindle_sync_client", level="INFO") as logs:
                    state = self._state(at, prev)
                self.assertEqual(state.delta, 0.0)
                self.assertIn("starting point", "\n".join(logs.output))
                saved = self.svc.get_state("harbor", "kindle", user_id=self.reader.id)
                self.assertAlmostEqual(saved.percentage, state.current["pct"])
                self.assertEqual(json.loads(saved.locator_json)["kindle_doc"], BINDING)
        moved = self._state(_Kindle([{"guid": GUID, "most_recent": _offset_of(PARAS[30]), "furthest": 0}]))
        self.assertGreater(moved.delta, 0.2)

    def test_text_is_only_given_for_the_document_that_was_read(self):
        self._cache()
        state = self._state(_Kindle([{"guid": GUID, "most_recent": _offset_of(PARAS[20]), "furthest": 0}]), _prev(0.5))
        self.svc.update_kindle_link_status(self.reader.id, DOC, SERIAL, "dismissed")
        self.svc.save_kindle_link(self.reader.id, "NEWDOC", "harbor", SERIAL, "linked")
        with patch.object(ksc, "KindleClient", _Kindle()):
            self.assertIsNone(self.client.get_text_from_current_state(self.book, state))

    def test_amazon_throttling_pauses_this_readers_calls(self):
        self._cache()
        with self.assertLogs("src.sync_clients.kindle_sync_client", level="WARNING"):
            self.assertIsNone(self._state(_Kindle(error=KindleRateLimited(120))))
        kindle = _Kindle()
        self.assertIsNone(self._state(kindle))
        self.assertFalse(self._write(kindle, PARAS[3], 0.1).success)
        self.assertEqual(kindle.reads, 0)

    def test_only_linked_books_on_the_connected_device_take_part(self):
        self.assertTrue(self.client.is_configured())
        self.assertTrue(self.client.supports_book(self.book))
        other = Book(abs_id="storm", abs_title="Storm", ebook_filename="storm.epub")
        self.assertFalse(self.client.supports_book(other))
        self.svc.update_kindle_link_status(self.reader.id, DOC, SERIAL, "suggested")
        self.assertFalse(self.client.supports_book(self.book))
        self.assertIsNone(self._state(_Kindle()))
        self.svc.update_kindle_link_status(self.reader.id, DOC, SERIAL, "linked")
        for creds in ({"KINDLE_ENABLED": "false"}, {"KINDLE_ENABLED": "true", "KINDLE_DEVICE_SERIAL": "cd" * 16}):
            with self.subTest(creds):
                self.svc.set_user_credentials(self.reader.id, creds)
                self.assertFalse(self.client.is_configured() and self.client.supports_book(self.book))
        self.assertFalse(KindleSyncClient(self.parser).is_configured())


class KindleWriteTest(_Base):
    def test_the_leaders_text_is_written_at_its_block_start_with_a_fresh_guid(self):
        self._cache()
        target = PARAS[25]
        phrase = " ".join(target.split()[20:40])
        kindle = _Kindle([{"guid": "CR!FRESH", "most_recent": 100, "furthest": 100}])
        result = self._write(kindle, phrase, 0.6)
        block = HTML.rindex(b"<p", 0, _offset_of(phrase))
        self.assertEqual(kindle.writes, [(DOC, "CR!FRESH", block)])
        text, _ = plain_text_map(mobi_html(_mobi_bytes()))
        self.assertTrue(result.success)
        self.assertAlmostEqual(result.location, text.index(target) / len(text))
        self.assertEqual(result.updated_state, {"pct": result.location, "kindle_offset": block, "kindle_doc": BINDING,
                                                "_position_marker": f"{BINDING}:{block}"})
        recent = write_tracker.get_recent_write("Kindle", "harbor", suppression_window=60, user_id=self.reader.id)
        self.assertEqual(recent["marker"], f"{BINDING}:{block}")

    def test_the_written_position_reads_back_as_no_movement(self):
        self._cache()
        phrase = " ".join(PARAS[25].split()[20:40])
        kindle = _Kindle([{"guid": GUID, "most_recent": 100, "furthest": 100}])
        written = self._write(kindle, phrase, 0.6)
        state = self._state(_Kindle([{"guid": GUID, "most_recent": kindle.writes[0][2], "furthest": 0}]),
                            _prev(written.updated_state["pct"]))
        self.assertEqual(state.delta, 0.0)

    def test_text_not_found_leaves_the_kindle_where_it_is(self):
        self._cache()
        here = _offset_of(PARAS[7])
        kindle = _Kindle([{"guid": GUID, "most_recent": here, "furthest": here}])
        with self.assertLogs("src.sync_clients.kindle_sync_client", level="INFO") as logs:
            result = self._write(kindle, "words that are not in this document at all anywhere", 0.5)
        self.assertEqual(kindle.writes, [])
        self.assertTrue(result.success and result.skipped)
        self.assertEqual(result.updated_state["kindle_offset"], here)
        self.assertIn("left where it is", "\n".join(logs.output))

    def test_a_position_with_no_text_is_placed_by_percentage(self):
        self._cache()
        kindle = _Kindle([{"guid": GUID, "most_recent": 5000, "furthest": 5000}])
        self.assertEqual(self._write(kindle, "", 0.0).location, 0.0)
        self.assertEqual(kindle.writes, [(DOC, GUID, HTML.index(b'<p class="c0">'))])
        self.assertLess(abs(self._write(kindle, None, 0.5).location - 0.5), 0.05)

    def test_a_kindle_already_at_the_passage_is_not_written_again(self):
        self._cache()
        phrase = " ".join(PARAS[25].split()[20:40])
        block = HTML.rindex(b"<p", 0, _offset_of(phrase))
        text, offsets = plain_text_map(mobi_html(_mobi_bytes()))
        start = text.index(PARAS[25])
        for label, at, written in (
            ("exactly there", block, False),
            ("its own page position a few words on", offsets[start + 40], False),
            ("a page further on", offsets[start + 400], True),
            ("just before", block - 5, True),
        ):
            with self.subTest(label):
                kindle = _Kindle([{"guid": GUID, "most_recent": at, "furthest": at}])
                result = self._write(kindle, phrase, 0.6)
                self.assertTrue(result.success)
                self.assertEqual(bool(kindle.writes), written)
                if not written:
                    self.assertTrue(result.skipped)
                    self.assertEqual(result.updated_state["kindle_offset"], at)

    def test_a_document_never_opened_on_the_kindle_is_not_written(self):
        self._cache()
        for label, positions in (("no record", [None]), ("no guid", [{"guid": None, "most_recent": 1, "furthest": 1}])):
            self.client = KindleSyncClient(self.parser, database_service=self.svc, user_id=self.reader.id)
            get_persistent_condition_logger().reset()
            with self.subTest(label):
                kindle = _Kindle(positions)
                with self.assertLogs("src.sync_clients.kindle_sync_client", level="INFO") as logs:
                    result = self._write(kindle, PARAS[3], 0.1)
                self.assertFalse(result.success)
                self.assertEqual(kindle.writes, [])
                self.assertIn("open document", "\n".join(logs.output))

    def test_a_write_after_the_link_changed_is_dropped(self):
        self._cache()
        kindle = _Kindle()
        kindle.get_position = lambda doc_id: (
            self.svc.update_kindle_link_status(self.reader.id, DOC, SERIAL, "dismissed"),
            {"guid": GUID, "most_recent": 0, "furthest": 0})[1]
        self.assertFalse(self._write(kindle, PARAS[3], 0.1).success)
        self.assertEqual(kindle.writes, [])

    def test_an_unconfirmed_write_counts_as_ours_but_is_not_the_kindles_position(self):
        self._cache()
        kindle = _Kindle(confirm=False)
        with self.assertLogs("src.sync_clients.kindle_sync_client", level="INFO"):
            result = self._write(kindle, PARAS[3], 0.1)
        self.assertFalse(result.success)
        recent = write_tracker.get_recent_write("Kindle", "harbor", suppression_window=60, user_id=self.reader.id)
        self.assertEqual(recent["marker"], f"{BINDING}:{kindle.writes[0][2]}")

    def test_a_backward_write_is_made_and_logged(self):
        self._cache()
        kindle = _Kindle([{"guid": GUID, "most_recent": _offset_of(PARAS[30]), "furthest": 0}])
        with self.assertLogs("src.sync_clients.kindle_sync_client", level="INFO") as logs:
            result = self._write(kindle, PARAS[5], 0.15)
        self.assertTrue(result.success)
        self.assertEqual(len(kindle.writes), 1)
        self.assertIn("does not prompt for a backward move", "\n".join(logs.output))

    def test_a_failed_write_is_not_recorded(self):
        self._cache()
        kindle = _Kindle()
        kindle.set_position = Mock(side_effect=KindleError("Amazon returned HTTP 500"))
        with self.assertLogs("src.sync_clients.kindle_sync_client", level="WARNING"):
            self.assertFalse(self._write(kindle, PARAS[3], 0.1).success)
        self.assertIsNone(write_tracker.get_recent_write("Kindle", "harbor", suppression_window=60))


class _CycleBase(_Base):
    """A real sync cycle between KoSync and the Kindle, with only the services faked."""

    def setUp(self):
        super().setUp()
        from src.sync_clients.kosync_sync_client import KoSyncSyncClient
        from src.sync_manager import SyncManager
        from src.utils.user_context import reset_current_user_id, set_current_user_id

        self.book.kosync_doc_id = "kohash"
        self.svc.save_book(self.book)
        self._cache()
        token = set_current_user_id(self.reader.id)
        self.addCleanup(reset_current_user_id, token)
        self.kosync = Mock(spec=["is_configured", "check_connection", "get_progress", "update_progress"])
        self.kosync.is_configured.return_value = True
        self.kosync.update_progress.return_value = True
        epub = Path(self.tmp) / "books" / "harbor.epub"
        epub.parent.mkdir(parents=True, exist_ok=True)
        epub.write_bytes(b"stand-in")
        self.parser.resolve_book_path.return_value = epub
        self.manager = SyncManager(
            database_service=self.svc, ebook_parser=self.parser, abs_client=Mock(), transcriber=Mock(),
            sync_clients={"KoSync": KoSyncSyncClient(self.kosync, self.parser), "Kindle": self.client},
            epub_cache_dir=Path(self.tmp) / "epub_cache", data_dir=Path(self.tmp), books_dir=Path(self.tmp) / "books",
        )
        text, _ = plain_text_map(mobi_html(_mobi_bytes()))
        self.text = text
        self.start_pct = text.index(PARAS[8]) / len(text)
        self.svc.save_state(State(abs_id="harbor", client_name="kosync", percentage=0.2, last_updated=1.0))
        self.svc.save_state(State(abs_id="harbor", client_name="kindle", percentage=self.start_pct, last_updated=1.0,
                                  locator_json=json.dumps({"kindle_doc": BINDING})))

    def _saved(self, client):
        return next(s.percentage for s in self.svc.get_states_for_book("harbor") if s.client_name == client)

    def _cycle(self, kindle):
        with patch.object(ksc, "KindleClient", kindle):
            self.manager.sync_cycle(target_abs_id="harbor")

    def _kosync_at_60(self):
        self.kosync.get_progress.return_value = (0.6, "/body/DocFragment[3]/p[4]")
        leader_text = " ".join(PARAS[24].split()[:30])
        self.parser.resolve_xpath.return_value = leader_text
        self.parser.get_text_at_percentage.return_value = leader_text
        self.parser.find_text_location.return_value = LocatorResult(percentage=0.6, xpath="/body/DocFragment[3]/p[4]")
        self.parser.get_perfect_ko_xpath.return_value = "/body/DocFragment[3]/p[4]"


class KindleSyncCycleTest(_CycleBase):
    def test_kosync_leads_and_the_kindle_follows(self):
        self._kosync_at_60()
        kindle = _Kindle([{"guid": GUID, "most_recent": _offset_of(PARAS[8]), "furthest": 0}])
        self._cycle(kindle)
        self.assertEqual(kindle.writes, [(DOC, GUID, HTML.rindex(b"<p", 0, _offset_of(PARAS[24])))])
        self.assertAlmostEqual(self._saved("kindle"), self.text.index(PARAS[24]) / len(self.text))
        # The next cycle reads back what was written: nothing moves, nothing is written.
        self.kosync.update_progress.reset_mock()
        again = _Kindle([{"guid": GUID, "most_recent": kindle.writes[0][2], "furthest": 0}])
        self._cycle(again)
        self.assertEqual(again.writes, [])
        self.kosync.update_progress.assert_not_called()

    def test_an_unconfirmed_write_does_not_turn_the_old_position_into_a_leader(self):
        self._kosync_at_60()
        old = _offset_of(PARAS[8])
        kindle = _Kindle([{"guid": GUID, "most_recent": old, "furthest": 0}], confirm=False)
        self._cycle(kindle)
        self.assertEqual(len(kindle.writes), 1)
        self.assertAlmostEqual(self._saved("kindle"), self.start_pct)
        # Amazon still shows the old position: the Kindle has not moved, so nothing is pushed back to KoSync.
        self.kosync.update_progress.reset_mock()
        self._cycle(_Kindle([{"guid": GUID, "most_recent": old, "furthest": 0}]))
        self.kosync.update_progress.assert_not_called()

    def test_completion_is_never_written_to_the_kindle(self):
        # The phrase the completion write carries appears in the book: it must still not be written.
        self._cache(_mobi_bytes(HTML.replace(PARAS[2].encode(), b"Book finished " + PARAS[2].encode())))
        kindle = _Kindle()
        with patch.object(ksc, "KindleClient", kindle):
            failed = self.manager._propagate_completion(self.book, {"Kindle": self.client}, "KoSync", "harbor", "t", {})
        self.assertEqual((failed, kindle.writes), ({}, []))

    def test_the_kindle_leads_and_the_other_reader_follows(self):
        from src.sync_clients.sync_client_interface import ServiceState, SyncClient, SyncResult

        class _Follower(SyncClient):
            def __init__(self):
                super().__init__(None)
                self.requests = []

            def is_configured(self):
                return True

            def get_service_state(self, book, prev_state, title_snip="", bulk_context=None):
                return ServiceState(current={"pct": 0.2}, previous_pct=0.2, delta=0.0, threshold=0.01,
                                    is_configured=True, display=("Reader", "{prev:.4%} -> {curr:.4%}"),
                                    value_formatter=str)

            def get_text_from_current_state(self, book, state):
                return None

            def update_progress(self, book, request):
                self.requests.append(request)
                return SyncResult(request.locator_result.percentage, True)

        follower = _Follower()
        self.manager.sync_clients = {"Reader": follower, "Kindle": self.client}
        self.svc.save_state(State(abs_id="harbor", client_name="reader", percentage=0.2, last_updated=1.0))
        self.parser.find_text_location.return_value = LocatorResult(percentage=0.75, xpath="/body/DocFragment[3]/p[9]")
        kindle = _Kindle([{"guid": GUID, "most_recent": _offset_of(PARAS[30]), "furthest": 0}])
        self._cycle(kindle)
        searched = self.parser.find_text_location.call_args[0][1]
        self.assertTrue(searched.startswith(PARAS[30][:200]))
        self.assertEqual([r.locator_result.percentage for r in follower.requests], [0.75])
        self.assertEqual(kindle.writes, [])
        self.assertAlmostEqual(self._saved("kindle"), self.text.index(PARAS[30]) / len(self.text))


    def test_sent_kindle_is_filled_from_a_quiet_echoed_peer_without_rewriting_it(self):
        """A tiny peer jitter can initialize only the new Kindle, even when its position is our echo."""
        from src.services import write_tracker as tracker
        from src.sync_clients.sync_client_interface import ServiceState, SyncClient, SyncResult

        class _Reader(SyncClient):
            def __init__(self):
                super().__init__(None)
                self.requests = []

            def is_configured(self):
                return True

            def get_service_state(self, book, prev_state, title_snip="", bulk_context=None):
                return ServiceState(current={"pct": 0.091}, previous_pct=0.0909, delta=0.0001, threshold=0.01,
                                    is_configured=True, display=("Reader", "{prev:.4%} -> {curr:.4%}"),
                                    value_formatter=str)

            def get_text_from_current_state(self, book, state):
                return " ".join(PARAS[4].split()[:30])

            def get_locator_from_text(self, txt, epub, pct):
                return LocatorResult(percentage=0.091, xpath="/body/DocFragment[1]/p[5]")

            def update_progress(self, book, request):
                self.requests.append(request.locator_result.percentage)
                return SyncResult(request.locator_result.percentage, True)

        reader = _Reader()
        self.manager.sync_clients = {"Reader": reader, "Kindle": self.client}
        self.svc.save_state(State(abs_id="harbor", client_name="reader", percentage=0.0909, last_updated=1.0))
        tracker.record_write("Reader", "harbor", 0.0909, user_id=self.reader.id)
        self.svc.save_state(State(abs_id="harbor", client_name="kindle", percentage=0.0, last_updated=time.time(),
                                  user_id=self.reader.id,
                                  locator_json=json.dumps({"kindle_doc": BINDING, kindle_discovery.SENT_MARKER: True})))
        opened = _offset_of(PARAS[0])
        kindle = _Kindle([{"guid": GUID, "most_recent": opened, "furthest": opened}])
        self._cycle(kindle)
        self.assertEqual(len(kindle.writes), 1)
        self.assertGreater(kindle.writes[0][2], opened)
        self.assertEqual(reader.requests, [])
        self.assertAlmostEqual(self._saved("reader"), 0.0909)

class KindlePollerTest(_Base):
    """The Kindle is checked on its own timer; our own write does not bounce a sync back."""

    def _poll(self, kindle, poller):
        with patch.object(ksc, "KindleClient", kindle), patch("src.services.client_poller.threading.Thread") as thread:
            poller._poll_client_for_user("Kindle", self.client, self.reader.id, [self.book], False)
        return [c.kwargs["kwargs"] for c in thread.call_args_list]

    def test_movement_triggers_a_sync_and_our_own_write_does_not(self):
        from src.services.client_poller import ClientPoller
        self._cache()
        poller = ClientPoller(self.svc, Mock(), {})
        start = _Kindle([{"guid": GUID, "most_recent": _offset_of(PARAS[5]), "furthest": 0}])
        self.assertEqual(self._poll(start, poller), [])
        moved = _Kindle([{"guid": GUID, "most_recent": _offset_of(PARAS[20]), "furthest": 0}])
        self.assertEqual(self._poll(moved, poller), [{"target_abs_id": "harbor", "user_id": self.reader.id}])
        written = self._write(_Kindle(), " ".join(PARAS[33].split()[:25]), 0.8)
        echo = _Kindle([{"guid": GUID, "most_recent": written.updated_state["kindle_offset"], "furthest": 0}])
        self.assertEqual(self._poll(echo, poller), [])
        # A page turned right after our write: a few bytes on, well inside 1%, is still the reader moving.
        turned = _Kindle([{"guid": GUID, "most_recent": written.updated_state["kindle_offset"] + 200, "furthest": 0}])
        self.assertEqual(self._poll(turned, poller), [{"target_abs_id": "harbor", "user_id": self.reader.id}])

    def test_a_small_move_is_seen_without_a_write(self):
        from src.services.client_poller import ClientPoller
        self._cache()
        poller = ClientPoller(self.svc, Mock(), {})
        here = _offset_of(PARAS[5])
        self.assertEqual(self._poll(_Kindle([{"guid": GUID, "most_recent": here, "furthest": 0}]), poller), [])
        # Under the poller's 0.1% percentage threshold: only the offset shows the move.
        nudged = _Kindle([{"guid": GUID, "most_recent": here + 10, "furthest": 0}])
        self.assertEqual(self._poll(nudged, poller), [{"target_abs_id": "harbor", "user_id": self.reader.id}])

    def test_first_readable_sent_binding_schedules_fill_without_observation(self):
        from src.services.client_poller import ClientPoller
        self._cache()
        self.svc.save_state(State(abs_id="harbor", client_name="kindle", percentage=0.0, last_updated=time.time(),
                                  user_id=self.reader.id,
                                  locator_json=json.dumps({"kindle_doc": BINDING, kindle_discovery.SENT_MARKER: True})))
        poller = ClientPoller(self.svc, Mock(), {})
        # A previous document was cached before this Send-to-Kindle document became readable.
        poller._last_known[(self.reader.id, "Kindle", "harbor")] = (
            "state", 0.0, (("kindle_doc", f"{SERIAL}:previous-document"),)
        )
        kindle = _Kindle([{"guid": GUID, "most_recent": _offset_of(PARAS[0]), "furthest": 0}])
        with patch.object(ksc, "KindleClient", kindle), \
                patch("src.services.client_poller.threading.Thread") as thread, \
                patch("src.services.client_poller.observation_trail.record_observation") as observe:
            poller._poll_client_for_user("Kindle", self.client, self.reader.id, [self.book], False)
        thread.assert_called_once()
        self.assertEqual(thread.call_args.kwargs["kwargs"],
                         {"target_abs_id": "harbor", "user_id": self.reader.id})
        observe.assert_not_called()

    def test_the_kindle_is_never_checked_more_than_once_a_minute(self):
        from src.services.client_poller import ClientPoller
        poller = ClientPoller(self.svc, Mock(), {})
        with patch.dict(os.environ, {"KINDLE_POLL_SECONDS": "0", "STORYTELLER_POLL_SECONDS": "30"}):
            self.assertEqual(poller._get_interval("KINDLE"), 60)
            self.assertEqual(poller._get_interval("STORYTELLER"), 30)

    def test_the_kindle_has_its_own_five_minute_timer_by_default(self):
        from src.services.client_poller import ClientPoller
        from src.utils.config_loader import DEFAULT_CONFIG
        self.assertEqual(dict(ClientPoller._POLLABLE)["Kindle"], "KINDLE")
        self.assertEqual((DEFAULT_CONFIG["KINDLE_POLL_MODE"], DEFAULT_CONFIG["KINDLE_POLL_SECONDS"]), ("custom", "300"))


class KindleRegistryTest(unittest.TestCase):
    def test_each_readers_bundle_has_a_kindle_client(self):
        from src.services.user_client_registry import UserClientRegistry
        registry = UserClientRegistry.__new__(UserClientRegistry)
        for attr in ("ebook_parser", "alignment_service", "database_service", "transcriber", "ollama_client", "epub_cache_dir"):
            setattr(registry, attr, None)
        bundle = registry._build(7, {})
        self.assertIsInstance(bundle.sync_clients["Kindle"], KindleSyncClient)
        self.assertFalse(bundle.sync_clients["Kindle"].is_configured())


if __name__ == "__main__":
    unittest.main()


class _Peer:
    """Another reading app at a fixed position that has not moved since the last cycle."""

    def __init__(self, name, pct, para):
        from src.sync_clients.sync_client_interface import SyncClient
        self.name, self.pct, self.para, self.requests = name, pct, para, []
        self.__class__ = type("_PeerClient", (SyncClient,), dict(_Peer.__dict__))
        SyncClient.__init__(self, None)

    def is_configured(self):
        return True

    def get_service_state(self, book, prev_state, title_snip="", bulk_context=None):
        from src.sync_clients.sync_client_interface import ServiceState
        return ServiceState(current={"pct": self.pct}, previous_pct=self.pct, delta=0.0, threshold=0.01,
                            is_configured=True, display=(self.name, "{prev:.4%} -> {curr:.4%}"), value_formatter=str)

    def get_text_from_current_state(self, book, state):
        return " ".join(PARAS[self.para].split()[:30])

    def get_locator_from_text(self, txt, epub, pct):
        return LocatorResult(percentage=self.pct, xpath="/body/DocFragment[1]/p[1]")

    def update_progress(self, book, request):
        from src.sync_clients.sync_client_interface import SyncResult
        self.requests.append(request.locator_result.percentage)
        return SyncResult(request.locator_result.percentage, True)


class KindleWholeFeatureReviewTest(_CycleBase):
    """Codex whole-feature review: reading progress is never overwritten or lost."""

    def _sent_state(self, offset=None):
        metadata = {"kindle_doc": BINDING, kindle_discovery.SENT_MARKER: True}
        if offset is not None:
            metadata["kindle_offset"] = offset
        self.svc.save_state(State(abs_id="harbor", client_name="kindle", percentage=0.0, last_updated=time.time(),
                                  user_id=self.reader.id, locator_json=json.dumps(metadata)))

    def _kindle_metadata(self):
        return json.loads(self.svc.get_state("harbor", "kindle", user_id=self.reader.id).locator_json or "{}")

    def test_a_sync_while_the_sent_document_is_being_prepared_keeps_its_marker(self):
        self._kosync_at_60()
        self._sent_state()
        self._cycle(_Kindle(error=KindleDocumentNotFound(DOC)))
        metadata = self._kindle_metadata()
        self.assertEqual((metadata.get("kindle_doc"), metadata.get(kindle_discovery.SENT_MARKER)), (BINDING, True))

    def test_a_first_open_waiting_out_the_fill_cooldown_writes_nowhere(self):
        behind, ahead = _Peer("Behind", 0.3, 12), _Peer("Ahead", 0.5, 20)
        self.manager.sync_clients = {"Behind": behind, "Ahead": ahead, "Kindle": self.client}
        for name, pct in (("behind", 0.3), ("ahead", 0.5)):
            self.svc.save_state(State(abs_id="harbor", client_name=name, percentage=pct, last_updated=1.0))
        opened = _offset_of(PARAS[0])
        self._sent_state(opened)
        self.manager._follower_init_attempts[(self.reader.id, "harbor")] = time.monotonic()
        kindle = _Kindle([{"guid": GUID, "most_recent": opened, "furthest": opened}])
        self._cycle(kindle)
        self.assertEqual((behind.requests, ahead.requests, kindle.writes), ([], [], []))

    def test_a_first_open_fill_never_overwrites_a_reader_who_moved(self):
        opened, moved = _offset_of(PARAS[0]), _offset_of(PARAS[3])
        self._sent_state(opened)
        request = UpdateProgressRequest(locator_result=LocatorResult(percentage=0.6),
                                        txt=" ".join(PARAS[24].split()[:30]), fill_if_absent=True)
        kindle = _Kindle([{"guid": GUID, "most_recent": moved, "furthest": moved}])
        with patch.object(ksc, "KindleClient", kindle):
            result = self.client.update_progress(self.book, request)
        self.assertEqual((kindle.writes, result.skipped, result.location, result.updated_state or None), ([], True, None, None))
        still = _Kindle([{"guid": GUID, "most_recent": opened, "furthest": opened}])
        with patch.object(ksc, "KindleClient", still):
            self.client.update_progress(self.book, request)
        self.assertEqual(len(still.writes), 1)

    def test_a_target_inside_one_huge_block_is_not_moved_to_its_start(self):
        html = ("<html><body><div>" + "<br/>".join(PARAS) + "</div></body></html>").encode()
        self._cache(_mobi_bytes(html))
        ksc._document_map.cache_clear()
        here = html.index(PARAS[8].encode())
        kindle = _Kindle([{"guid": GUID, "most_recent": here, "furthest": here}])
        with patch.object(ksc, "KindleClient", kindle):
            result = self.client.update_progress(self.book, UpdateProgressRequest(
                locator_result=LocatorResult(percentage=0.6), txt=" ".join(PARAS[24].split()[:30])))
        self.assertEqual(kindle.writes, [])
        self.assertTrue(result.skipped)


class KindleRelinkPollerTest(_Base):
    def test_a_new_document_link_is_its_starting_point_not_a_sync(self):
        from src.services.client_poller import ClientPoller
        self._cache()
        self.svc.save_state(State(abs_id="harbor", client_name="kindle", percentage=0.9, last_updated=1.0,
                                  user_id=self.reader.id,
                                  locator_json=json.dumps({"kindle_doc": f"{SERIAL}:OLDDOC"})))
        poller = ClientPoller(self.svc, Mock(), {})
        poller._last_known[(self.reader.id, "Kindle", "harbor")] = (
            "state", 0.9, (("kindle_doc", f"{SERIAL}:OLDDOC"), ("kindle_offset", 5)))

        def poll(offset):
            kindle = _Kindle([{"guid": GUID, "most_recent": offset, "furthest": 0}])
            with patch.object(ksc, "KindleClient", kindle), \
                    patch("src.services.client_poller.threading.Thread") as thread:
                poller._poll_client_for_user("Kindle", self.client, self.reader.id, [self.book], False)
            return [c.kwargs["kwargs"] for c in thread.call_args_list]

        self.assertEqual(poll(_offset_of(PARAS[20])), [])
        self.assertEqual(poll(_offset_of(PARAS[30])), [{"target_abs_id": "harbor", "user_id": self.reader.id}])
