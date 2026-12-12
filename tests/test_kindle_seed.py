"""Seeding a sent, never-opened Kindle document with the reader's place before its first open."""

import json
import struct
import time
import unittest
from unittest.mock import Mock, patch

from src.api.kindle_client import KindleAuthError, KindleDocumentNotFound, KindleRateLimited
from src.db.models import Book, State
from src.services import kindle_discovery, write_tracker
from src.sync_clients import kindle_sync_client as ksc
from src.sync_clients.kindle_sync_client import SEED_KEY, STALE_KEY, KindleSyncClient
from src.sync_clients.sync_client_interface import LocatorResult, UpdateProgressRequest
from src.utils.logging_utils import get_persistent_condition_logger
from src.utils.mobi_text import mobi_guid, mobi_html, plain_text_map
from tests.test_kindle_client import _mobi
from tests.test_kindle_sync_client import (
    BINDING,
    DOC,
    HTML,
    PARAS,
    SERIAL,
    _Base,
    _CycleBase,
    _Kindle,
    _mobi_bytes,
    _offset_of,
    _Peer,
)

SEED_NAME = b"CR!N1GV6Q34S92WHEDS7JPJ3GV4T2EB"
SEED_GUID = "CR!N1GV6Q34S92WHEDS7JPJ3GV4T2EB:D6CE39B3"


def _converted(html: bytes = HTML, prefix: bytes = b"\xAA" * 60, name: bytes = SEED_NAME, uid: int = 0xD6CE39B3) -> bytes:
    """A MOBI shaped like Amazon's conversion of a sent document: its database name and MOBI UID make the guid."""
    data = bytearray(_mobi([html[i:i + 4096] for i in range(0, len(html), 4096)], len(html), flags=0,
                           compression=1, prefix=prefix, name=name))
    base = len(prefix)
    rec0 = base + struct.unpack(">I", data[base + 78:base + 82])[0]
    data[rec0 + 32:rec0 + 36] = struct.pack(">I", uid)
    return bytes(data)


SEED_MOBI = _converted()


def _block(phrase: str) -> int:
    return HTML.rindex(b"<p", 0, _offset_of(phrase))


class _Fresh(_Kindle):
    """A sent document Amazon answers "not found" for until a write lands; its download may still be converting."""

    def __init__(self, pending_downloads=0, mobi=SEED_MOBI, confirm=True, land=True, recheck=None):
        super().__init__(mobi=mobi, confirm=confirm)
        self.pending, self.land, self.recheck = pending_downloads, land, recheck
        self.sidecar = None
        self.download_tries = 0

    def get_position(self, doc_id):
        self.reads += 1
        if self.recheck is not None and self.reads > 1:
            return self.recheck()
        if self.sidecar is None:
            raise KindleDocumentNotFound(doc_id)
        return dict(self.sidecar)

    def download(self, doc_id, dest):
        self.download_tries += 1
        if self.pending:
            self.pending -= 1
            raise KindleDocumentNotFound(doc_id)
        return super().download(doc_id, dest)

    def set_position(self, doc_id, guid, pos):
        self.writes.append((doc_id, guid, pos))
        if self.land:
            self.sidecar = {"guid": guid, "most_recent": pos, "furthest": pos}
        return self.confirm


class MobiGuidTest(unittest.TestCase):
    def test_both_download_layouts_give_the_sidecar_guid(self):
        self.assertEqual(mobi_guid(SEED_MOBI), SEED_GUID)
        self.assertEqual(mobi_guid(_converted(prefix=b"")), SEED_GUID)
        self.assertEqual(mobi_guid(_converted(uid=0x0000A1B2)), "CR!N1GV6Q34S92WHEDS7JPJ3GV4T2EB:0000A1B2")

    def test_a_file_without_the_observed_layout_is_refused(self):
        def first_record_moved(data, offset):
            out = bytearray(data)
            out[60 + 78:60 + 82] = struct.pack(">I", offset)
            return bytes(out)

        def without_signature(data):
            out = bytearray(data)
            at = out.index(b"MOBI", 60 + 78)
            out[at:at + 4] = b"XXXX"
            return bytes(out)

        cases = {
            "not converted by Amazon": _mobi_bytes(),
            "lower-case name": _converted(name=SEED_NAME.lower()),
            "name too short": _converted(name=b"CR!N1GV6Q34"),
            "not a MOBI": b"PK\x03\x04" + b"\x00" * 200,
            "cut inside the header": SEED_MOBI[:60 + 80],
            "cut inside the first record": SEED_MOBI[:SEED_MOBI.index(b"MOBI", 60 + 78) + 10],
            "first record inside the record table": first_record_moved(SEED_MOBI, 80),
            "first record past the end": first_record_moved(SEED_MOBI, len(SEED_MOBI) + 10),
            "no MOBI header": without_signature(SEED_MOBI),
        }
        for label, data in cases.items():
            with self.subTest(label), self.assertRaises(ValueError):
                mobi_guid(data)

    def test_the_guid_reader_does_not_change_the_text(self):
        self.assertEqual(mobi_html(SEED_MOBI), HTML)


class _SeedBase(_Base):
    def setUp(self):
        super().setUp()
        self._waits = dict(ksc._conversion_wait)
        ksc._conversion_wait.clear()

    def tearDown(self):
        ksc._conversion_wait.clear()
        ksc._conversion_wait.update(self._waits)
        super().tearDown()

    def _sent(self, **extra):
        metadata = {"kindle_doc": BINDING, kindle_discovery.SENT_MARKER: True, **extra}
        self.svc.save_state(State(abs_id="harbor", client_name="kindle", percentage=0.0, user_id=self.reader.id,
                                  last_updated=time.time(), locator_json=json.dumps(metadata)))
        return self.svc.get_state("harbor", "kindle", user_id=self.reader.id)

    def _metadata(self):
        return json.loads(self.svc.get_state("harbor", "kindle", user_id=self.reader.id).locator_json or "{}")

    def _fill(self, kindle, txt=None, pct=0.6):
        txt = " ".join(PARAS[24].split()[:30]) if txt is None else txt
        request = UpdateProgressRequest(locator_result=LocatorResult(percentage=pct), txt=txt, fill_if_absent=True)
        with patch.object(ksc, "KindleClient", kindle):
            return self.client.update_progress(self.book, request)


class SeedReadTest(_SeedBase):
    def test_conversion_pending_waits_quietly_then_the_ready_document_is_a_placeholder(self):
        stored = self._sent()
        kindle = _Fresh(pending_downloads=2)
        with self.assertLogs("src.sync_clients.kindle_sync_client", level="INFO") as logs:
            self.assertIsNone(self._state(kindle, stored))
        self.assertTrue(all(r.levelname == "INFO" for r in logs.records))
        self.assertIn("still being prepared by Amazon", logs.output[0])
        self.assertNotIn("open it once", logs.output[0])
        self.assertEqual(ksc._conversion_wait[(self.reader.id, DOC)][1], ksc._CONVERSION_WAIT_FIRST)
        # Inside the wait: no download is tried.
        self.assertIsNone(self._state(kindle, stored))
        self.assertEqual(kindle.download_tries, 1)
        # Still converting after the wait: the next wait is longer, and bounded.
        ksc._conversion_wait[(self.reader.id, DOC)] = (0.0, ksc._CONVERSION_WAIT_FIRST)
        self.assertIsNone(self._state(kindle, stored))
        self.assertEqual(ksc._conversion_wait[(self.reader.id, DOC)][1], 2 * ksc._CONVERSION_WAIT_FIRST)
        ksc._conversion_wait[(self.reader.id, DOC)] = (0.0, ksc._CONVERSION_WAIT_LONGEST)
        kindle.pending = 1
        self.assertIsNone(self._state(kindle, stored))
        self.assertEqual(ksc._conversion_wait[(self.reader.id, DOC)][1], ksc._CONVERSION_WAIT_LONGEST)
        # Converted: a follower-only placeholder with no Kindle position of its own.
        ksc._conversion_wait[(self.reader.id, DOC)] = (0.0, ksc._CONVERSION_WAIT_LONGEST)
        with self.assertLogs("src.sync_clients.kindle_sync_client", level="INFO") as logs:
            state = self._state(kindle, stored)
        self.assertIn("is ready for user", "\n".join(logs.output))
        self.assertTrue(state.follower_only)
        self.assertEqual(state.current, {"pct": 0.0, "kindle_doc": BINDING, kindle_discovery.SENT_MARKER: True})
        self.assertEqual(state.delta, 0.0)
        self.assertNotIn((self.reader.id, DOC), ksc._conversion_wait)
        self.assertEqual(kindle.writes, [])

    def test_a_document_whose_guid_cannot_be_derived_waits_for_its_first_open(self):
        stored = self._sent()
        kindle = _Fresh(mobi=_mobi_bytes())
        with self.assertLogs("src.sync_clients.kindle_sync_client", level="INFO") as logs:
            self.assertIsNone(self._state(kindle, stored))
        self.assertEqual([r.levelname for r in logs.records], ["INFO"])
        self.assertIn("open it once", logs.output[0])
        self.assertEqual(self._fill(kindle).skipped, True)
        self.assertEqual(kindle.writes, [])

    def test_an_underivable_cached_file_is_not_reread_inside_the_wait(self):
        stored = self._sent()
        kindle = _Fresh(mobi=_mobi_bytes())
        with self.assertLogs("src.sync_clients.kindle_sync_client", level="INFO"):
            self.assertIsNone(self._state(kindle, stored))
        self.assertEqual(ksc._conversion_wait[(self.reader.id, DOC)][1], ksc._CONVERSION_WAIT_FIRST)
        with patch.object(ksc, "mobi_guid", side_effect=AssertionError("re-read inside the wait")) as guid:
            self.assertIsNone(self._state(kindle, stored))
            self.assertTrue(self._fill(kindle).skipped)
        guid.assert_not_called()

    def test_throttling_while_downloading_pauses_this_readers_calls(self):
        stored = self._sent()
        kindle = _Fresh()
        kindle.download = Mock(side_effect=KindleRateLimited(120))
        with self.assertLogs("src.sync_clients.kindle_sync_client", level="WARNING"):
            self.assertIsNone(self._state(kindle, stored))
        self.assertTrue(self.client._throttled())

    def test_not_found_is_only_a_pending_send_for_a_sent_never_read_document(self):
        for label, stored in (("ordinary link", State(abs_id="harbor", client_name="kindle", percentage=0.3,
                                                       locator_json=json.dumps({"kindle_doc": BINDING}))),
                              ("sent and read", self._sent(kindle_offset=_offset_of(PARAS[3]))),
                              ("sent to another document", self._sent(kindle_doc=f"{SERIAL}:OTHERDOC"))):
            get_persistent_condition_logger().reset()
            with self.subTest(label), self.assertLogs("src.sync_clients.kindle_sync_client", level="INFO"):
                kindle = _Fresh()
                self.assertIsNone(self._state(kindle, stored))
                self.assertEqual(kindle.download_tries, 0)

    def test_another_readers_link_is_never_seeded(self):
        other = self.svc.create_user("other", "pw", role="user")
        self.svc.set_user_credentials(other.id, {"KINDLE_ENABLED": "true", "KINDLE_ADP_TOKEN": "T",
                                                 "KINDLE_DEVICE_KEY": "K", "KINDLE_DEVICE_SERIAL": SERIAL})
        self.svc.link_user_book(other.id, "harbor")
        self._sent()
        theirs = KindleSyncClient(self.parser, database_service=self.svc, user_id=other.id)
        kindle = _Fresh()
        request = UpdateProgressRequest(locator_result=LocatorResult(percentage=0.6), txt=PARAS[24], fill_if_absent=True)
        with patch.object(ksc, "KindleClient", kindle):
            self.assertIsNone(theirs.get_service_state(self.book, None))
            self.assertFalse(theirs.update_progress(self.book, request).success)
        self.assertEqual((kindle.reads, kindle.writes), (0, []))


class SeedWriteTest(_SeedBase):
    def test_the_seed_is_written_with_the_derived_guid_and_remembered(self):
        self._sent()
        kindle = _Fresh()
        with self.assertLogs("src.sync_clients.kindle_sync_client", level="INFO") as logs:
            result = self._fill(kindle)
        target = _block(PARAS[24])
        self.assertEqual(kindle.writes, [(DOC, SEED_GUID, target)])
        self.assertTrue(result.success and not result.skipped)
        self.assertEqual(result.updated_state["kindle_offset"], target)
        self.assertEqual(result.updated_state[SEED_KEY], target)
        self.assertNotIn(kindle_discovery.SENT_MARKER, result.updated_state)
        self.assertIn("before its first open", "\n".join(logs.output))
        recent = write_tracker.get_recent_write("Kindle", "harbor", suppression_window=60, user_id=self.reader.id)
        self.assertEqual(recent["marker"], f"{BINDING}:{target}")

    def test_a_reset_without_text_is_placed_by_percentage(self):
        self._sent()
        kindle = _Fresh()
        self.assertTrue(self._fill(kindle, txt="", pct=0.0).success)
        self.assertEqual(kindle.writes, [(DOC, SEED_GUID, HTML.index(b'<p class="c0">'))])

    def test_only_a_fill_seeds(self):
        self._sent()
        kindle = _Fresh()
        request = UpdateProgressRequest(locator_result=LocatorResult(percentage=0.6), txt=PARAS[24])
        with patch.object(ksc, "KindleClient", kindle), self.assertLogs("src.sync_clients.kindle_sync_client", level="INFO"):
            self.assertTrue(self.client.update_progress(self.book, request).skipped)
        self.assertEqual((kindle.writes, kindle.download_tries), ([], 0))

    def test_a_document_opened_or_unreadable_right_before_the_write_is_not_seeded(self):
        opened = {"guid": SEED_GUID, "most_recent": _offset_of(PARAS[2]), "furthest": 0}
        for label, recheck in (
            ("opened on the Kindle", lambda: opened),
            ("empty sidecar", lambda: None),
            ("sign-in refused", Mock(side_effect=KindleAuthError("refused"))),
            ("throttled", Mock(side_effect=KindleRateLimited(60))),
        ):
            ksc._throttled_until.clear()
            get_persistent_condition_logger().reset()
            self._sent()
            kindle = _Fresh(recheck=recheck)
            with self.subTest(label):
                with self.assertLogs("src.sync_clients.kindle_sync_client", level="INFO"):
                    result = self._fill(kindle)
                self.assertEqual(kindle.writes, [])
                self.assertFalse(result.success and not result.skipped)
                self.assertNotIn(SEED_KEY, self._metadata())

    def test_a_reader_whose_kindle_reading_arrived_during_preparation_is_not_seeded(self):
        self._sent()

        def read_meanwhile():
            self._sent(kindle_offset=_offset_of(PARAS[2]))
            raise KindleDocumentNotFound(DOC)

        kindle = _Fresh(recheck=read_meanwhile)
        with self.assertLogs("src.sync_clients.kindle_sync_client", level="INFO"):
            self.assertTrue(self._fill(kindle).skipped)
        self.assertEqual(kindle.writes, [])

    def test_a_relink_or_disconnect_during_preparation_drops_the_seed(self):
        changes = (
            lambda: self.svc.update_kindle_link_status(self.reader.id, DOC, SERIAL, "dismissed"),
            lambda: self.svc.set_user_credentials(self.reader.id, {"KINDLE_DEVICE_SERIAL": "cd" * 16}),
        )
        for change in changes:
            self.svc.update_kindle_link_status(self.reader.id, DOC, SERIAL, "linked")
            self.svc.set_user_credentials(self.reader.id, {"KINDLE_DEVICE_SERIAL": SERIAL})
            self._sent()
            kindle = _Fresh()
            real = ksc.block_start

            def changed_then_snap(markup, offset, change=change):
                change()
                return real(markup, offset)

            with self.subTest(change), patch.object(ksc, "block_start", changed_then_snap), \
                    self.assertLogs("src.sync_clients.kindle_sync_client", level="INFO"):
                self.assertFalse(self._fill(kindle).success)
            self.assertEqual(kindle.writes, [])

    def test_a_relink_during_the_amazon_recheck_writes_nothing(self):
        self._sent()

        def relink_then_missing():
            self.svc.update_kindle_link_status(self.reader.id, DOC, SERIAL, "dismissed")
            raise KindleDocumentNotFound(DOC)

        kindle = _Fresh(recheck=relink_then_missing)
        with self.assertLogs("src.sync_clients.kindle_sync_client", level="INFO"):
            self.assertFalse(self._fill(kindle).success)
        self.assertEqual(kindle.writes, [])
        self.assertNotIn(SEED_KEY, self._metadata())

    def test_a_file_replaced_during_preparation_drops_the_seed(self):
        self._sent()
        path = self._cache(SEED_MOBI)
        real = ksc.block_start

        def replaced_then_snap(markup, offset):
            path.write_bytes(_converted(uid=0x11111111) + b"\x00")
            return real(markup, offset)

        kindle = _Fresh()
        with patch.object(ksc, "block_start", replaced_then_snap), \
                self.assertLogs("src.sync_clients.kindle_sync_client", level="INFO") as logs:
            self.assertTrue(self._fill(kindle).skipped)
        self.assertEqual(kindle.writes, [])
        self.assertIn("changed on disk", "\n".join(logs.output))

    def test_an_unconfirmed_seed_is_ours_and_a_late_landing_is_not_movement(self):
        self._sent()
        kindle = _Fresh(confirm=False, land=False)
        with self.assertLogs("src.sync_clients.kindle_sync_client", level="INFO"):
            self.assertFalse(self._fill(kindle).success)
        target = _block(PARAS[24])
        self.assertEqual(len(kindle.writes), 1)
        self.assertEqual(self._metadata(), {"kindle_doc": BINDING, kindle_discovery.SENT_MARKER: True, SEED_KEY: target})
        recent = write_tracker.get_recent_write("Kindle", "harbor", suppression_window=60, user_id=self.reader.id)
        self.assertEqual(recent["marker"], f"{BINDING}:{target}")
        # Amazon still has nothing: the placeholder keeps the seed it is waiting for.
        state = self._state(kindle, self.svc.get_state("harbor", "kindle", user_id=self.reader.id))
        self.assertTrue(state.follower_only)
        self.assertEqual(state.current[SEED_KEY], target)
        # The write lands: its place is the Kindle's starting point, not a move, and no second write goes out.
        kindle.sidecar = {"guid": SEED_GUID, "most_recent": target, "furthest": target}
        with self.assertLogs("src.sync_clients.kindle_sync_client", level="INFO"):
            landed = self._state(kindle, self.svc.get_state("harbor", "kindle", user_id=self.reader.id))
        self.assertFalse(landed.follower_only)
        self.assertEqual(landed.delta, 0.0)
        self.assertEqual(self._metadata(), {"kindle_doc": BINDING, "kindle_offset": target, SEED_KEY: target})
        again = _Kindle([{"guid": SEED_GUID, "most_recent": target, "furthest": target}])
        with patch.object(ksc, "KindleClient", again):
            self.client.update_progress(self.book, UpdateProgressRequest(
                locator_result=LocatorResult(percentage=0.6), txt=" ".join(PARAS[24].split()[:30])))
        self.assertEqual(again.writes, [])

    def test_a_retry_after_an_unconfirmed_seed_rereads_amazon_first(self):
        self._sent()
        kindle = _Fresh(confirm=False, land=False)
        with self.assertLogs("src.sync_clients.kindle_sync_client", level="INFO"):
            self._fill(kindle)
        kindle.sidecar = {"guid": SEED_GUID, "most_recent": _block(PARAS[24]), "furthest": 0}
        with self.assertLogs("src.sync_clients.kindle_sync_client", level="INFO"):
            self.assertTrue(self._fill(kindle).skipped)
        self.assertEqual(len(kindle.writes), 1)


class SeedGuardTest(_SeedBase):
    """After a seed, a Kindle reading behind it is a first open that ignored it, never the reader going back."""

    def _seeded(self, target=None):
        target = _block(PARAS[24]) if target is None else target
        self._cache(SEED_MOBI)
        text, offsets = plain_text_map(mobi_html(SEED_MOBI))
        pct = ksc.char_index_at(offsets, target) / len(text)
        self.svc.save_state(State(abs_id="harbor", client_name="kindle", percentage=pct, user_id=self.reader.id,
                                  last_updated=time.time(), locator_json=json.dumps(
                                      {"kindle_doc": BINDING, "kindle_offset": target, SEED_KEY: target})))
        return target, pct

    def _read(self, offset):
        kindle = _Kindle([{"guid": SEED_GUID, "most_recent": offset, "furthest": offset}], mobi=SEED_MOBI)
        return self._state(kindle, self.svc.get_state("harbor", "kindle", user_id=self.reader.id))

    def test_the_seed_echo_keeps_the_guard(self):
        target, _ = self._seeded()
        state = self._read(target)
        self.assertEqual((state.follower_only, state.delta, state.current[SEED_KEY]), (False, 0.0, target))

    def test_a_reading_behind_the_seed_is_a_first_open_to_fill_again(self):
        for label, offset in (("the start", 0), ("an earlier chapter", _offset_of(PARAS[3]))):
            target, _ = self._seeded()
            with self.subTest(label):
                with self.assertLogs("src.sync_clients.kindle_sync_client", level="INFO") as logs:
                    state = self._read(offset)
                self.assertTrue(state.follower_only)
                self.assertEqual(state.current[kindle_discovery.SENT_MARKER], True)
                self.assertIn("behind the", "\n".join(logs.output))
                metadata = self._metadata()
                self.assertEqual((metadata["kindle_offset"], metadata[kindle_discovery.SENT_MARKER]), (offset, True))
                self.assertEqual((metadata[SEED_KEY], metadata[STALE_KEY]), (target, offset))

    def test_reading_of_its_own_retires_the_guard(self):
        target, _ = self._seeded()
        for label, offset in (("forward", _offset_of(PARAS[30])),
                              ("its own page a little before the block", target - 3)):
            self._seeded()
            with self.subTest(label):
                state = self._read(offset)
                self.assertFalse(state.follower_only)
                self.assertNotIn(SEED_KEY, state.current)

    def test_bookbridge_writes_before_the_kindle_reads_keep_the_guard(self):
        target, _ = self._seeded()
        kindle = _Kindle([{"guid": SEED_GUID, "most_recent": target, "furthest": target}], mobi=SEED_MOBI)
        with patch.object(ksc, "KindleClient", kindle):
            result = self.client.update_progress(self.book, UpdateProgressRequest(
                locator_result=LocatorResult(percentage=0.8), txt=" ".join(PARAS[32].split()[:30])))
        self.assertEqual(result.updated_state[SEED_KEY], target)


    def _write(self, kindle, txt, pct):
        request = UpdateProgressRequest(locator_result=LocatorResult(percentage=pct), txt=txt)
        with patch.object(ksc, "KindleClient", kindle):
            return self.client.update_progress(self.book, request)

    def test_every_write_outcome_that_returns_a_state_keeps_the_guard(self):
        target, _ = self._seeded()
        sidecar = [{"guid": SEED_GUID, "most_recent": target, "furthest": target}]
        already = self._write(_Kindle(sidecar, mobi=SEED_MOBI), " ".join(PARAS[24].split()[:30]), 0.6)
        missing = self._write(_Kindle(sidecar, mobi=SEED_MOBI), "zebra quartz nowhere in this book at all", 0.6)
        huge_html = b"<html><body><div>" + b"word " * 5000 + b"<br/>needle here</div></body></html>"
        huge = _Kindle([{"guid": SEED_GUID, "most_recent": 10, "furthest": 10}], mobi=_converted(huge_html))
        self._cache(_converted(huge_html))
        too_long = self._write(huge, "needle here", 0.99)
        for label, result in (("already there", already), ("not found", missing), ("block too long", too_long)):
            with self.subTest(label):
                self.assertTrue(result.skipped)
                self.assertEqual(result.updated_state[SEED_KEY], target)

    def test_a_second_ignored_open_at_the_same_offset_never_leads(self):
        target, _ = self._seeded()
        with self.assertLogs("src.sync_clients.kindle_sync_client", level="INFO"):
            self._read(0)
        for _ in range(2):
            state = self._read(0)
            self.assertTrue(state.follower_only)
            self.assertEqual((state.current[SEED_KEY], state.current[STALE_KEY]), (target, 0))

    def test_a_second_ignored_open_a_few_bytes_off_the_first_never_leads(self):
        target, _ = self._seeded()
        with self.assertLogs("src.sync_clients.kindle_sync_client", level="INFO"):
            self._read(0)
        state = self._read(7)
        self.assertTrue(state.follower_only)
        self.assertEqual((state.current[SEED_KEY], state.current[STALE_KEY]), (target, 0))

    def test_an_unconfirmed_seed_the_reader_already_read_on_from_is_not_a_move_back(self):
        self._sent()
        kindle = _Fresh(confirm=False, land=False)
        with self.assertLogs("src.sync_clients.kindle_sync_client", level="INFO"):
            self._fill(kindle)
        target = _block(PARAS[24])
        text, offsets = plain_text_map(mobi_html(SEED_MOBI))
        seed_pct = ksc.char_index_at(offsets, target) / len(text)
        kindle.sidecar = {"guid": SEED_GUID, "most_recent": _offset_of(PARAS[30]), "furthest": 0}
        state = self._state(kindle, self.svc.get_state("harbor", "kindle", user_id=self.reader.id))
        self.assertFalse(state.follower_only)
        self.assertAlmostEqual(state.previous_pct, seed_pct)
        self.assertNotIn(SEED_KEY, state.current)


class SeedPollerTest(_SeedBase):
    def _poll(self, poller, kindle):
        with patch.object(ksc, "KindleClient", kindle), patch("src.services.client_poller.threading.Thread") as thread:
            poller._poll_client_for_user("Kindle", self.client, self.reader.id, [self.book], False)
        return [c.kwargs["kwargs"] for c in thread.call_args_list]

    def test_a_converted_send_schedules_one_fill_and_a_pending_one_none(self):
        from src.services.client_poller import ClientPoller
        self._sent()
        poller = ClientPoller(self.svc, Mock(), {})
        kindle = _Fresh(pending_downloads=1)
        with self.assertLogs("src.sync_clients.kindle_sync_client", level="INFO"):
            self.assertEqual(self._poll(poller, kindle), [])
        ksc._conversion_wait.clear()
        self.assertEqual(self._poll(poller, kindle), [{"target_abs_id": "harbor", "user_id": self.reader.id}])
        self.assertEqual(self._poll(poller, kindle), [])

    def test_a_just_sent_book_is_one_of_the_two_checked_every_half_minute(self):
        from src.services.client_poller import ClientPoller
        for abs_id in ("storm", "fjord"):
            self.svc.save_book(Book(abs_id=abs_id, abs_title=abs_id, ebook_filename=f"{abs_id}.epub"))
            self.svc.link_user_book(self.reader.id, abs_id)
            self.svc.save_kindle_link(self.reader.id, f"DOC{abs_id.upper()}", abs_id, SERIAL, "linked")
            self.svc.save_state(State(abs_id=abs_id, client_name="kosync", percentage=0.4, user_id=self.reader.id,
                                      last_updated=time.time() - 3600))
        self._sent()
        poller = ClientPoller(self.svc, Mock(), {})
        with patch.object(poller, "_poll_client_for_user", return_value=0) as polled:
            poller._watch_kindle_account_for_user(self.reader.id, self.client)
        self.assertIn("harbor", [book.abs_id for book in polled.call_args.args[3]])


class SeedCycleTest(_CycleBase):
    """Real sync cycles: the seed writes only the Kindle, and a Kindle zero after it never rewinds anyone."""

    def setUp(self):
        super().setUp()
        self._waits = dict(ksc._conversion_wait)
        ksc._conversion_wait.clear()
        self._cache(SEED_MOBI)
        self.audio = _Peer("ABS", 0.6, 24)
        self.manager.sync_clients = {"ABS": self.audio, "KoSync": self.manager.sync_clients["KoSync"],
                                     "Kindle": self.client}
        self._kosync_at_60()
        for name in ("abs", "kosync"):
            self.svc.save_state(State(abs_id="harbor", client_name=name, percentage=0.6, last_updated=1.0))
        self.svc.save_state(State(abs_id="harbor", client_name="kindle", percentage=0.0, user_id=self.reader.id,
                                  last_updated=time.time(), locator_json=json.dumps(
                                      {"kindle_doc": BINDING, kindle_discovery.SENT_MARKER: True})))
        self.target = _block(PARAS[24])

    def tearDown(self):
        ksc._conversion_wait.clear()
        ksc._conversion_wait.update(self._waits)
        super().tearDown()

    def _kindle_metadata(self):
        return json.loads(self.svc.get_state("harbor", "kindle", user_id=self.reader.id).locator_json or "{}")

    def _quiet(self):
        self.kosync.update_progress.reset_mock()
        self.audio.requests.clear()

    def _assert_nobody_else_written(self):
        self.kosync.update_progress.assert_not_called()
        self.assertEqual(self.audio.requests, [])
        self.assertAlmostEqual(self._saved("kosync"), 0.6)
        self.assertAlmostEqual(self._saved("abs"), 0.6)

    def _restart(self):
        from src.sync_manager import SyncManager
        self.client = KindleSyncClient(self.parser, database_service=self.svc, user_id=self.reader.id)
        self.manager = SyncManager(
            database_service=self.svc, ebook_parser=self.parser, abs_client=Mock(), transcriber=Mock(),
            sync_clients={"ABS": self.audio, "KoSync": self.manager.sync_clients["KoSync"], "Kindle": self.client},
            epub_cache_dir=self.manager.epub_cache_dir, data_dir=self.manager.data_dir, books_dir=self.manager.books_dir,
        )

    def _seed(self):
        kindle = _Fresh()
        self._cycle(kindle)
        return kindle

    def test_a_fresh_send_gets_the_readers_place_and_nothing_else_is_written(self):
        kindle = self._seed()
        self.assertEqual(kindle.writes, [(DOC, SEED_GUID, self.target)])
        self._assert_nobody_else_written()
        metadata = self._kindle_metadata()
        self.assertEqual((metadata["kindle_offset"], metadata[SEED_KEY]), (self.target, self.target))
        self.assertNotIn(kindle_discovery.SENT_MARKER, metadata)
        self.assertAlmostEqual(self._saved("kindle"), self.text.index(PARAS[24]) / len(self.text))
        # Its echo next cycle: nothing moves, nothing is written.
        self._quiet()
        echo = _Kindle([{"guid": SEED_GUID, "most_recent": self.target, "furthest": self.target}], mobi=SEED_MOBI)
        self._cycle(echo)
        self.assertEqual(echo.writes, [])
        self._assert_nobody_else_written()

    def test_a_conversion_delay_does_not_spend_the_fill_cooldown(self):
        (self._cache(SEED_MOBI)).unlink()
        ksc._document_map.cache_clear()
        kindle = _Fresh(pending_downloads=1)
        with self.assertLogs("src.sync_clients.kindle_sync_client", level="INFO"):
            self._cycle(kindle)
        self.assertEqual(kindle.writes, [])
        self.assertEqual(self.manager._follower_init_attempts, {})
        ksc._conversion_wait.clear()
        self._cycle(kindle)
        self.assertEqual(kindle.writes, [(DOC, SEED_GUID, self.target)])
        self._assert_nobody_else_written()

    def test_with_no_place_elsewhere_the_send_stays_pending(self):
        for name in ("abs", "kosync"):
            self.svc.save_state(State(abs_id="harbor", client_name=name, percentage=0.0, last_updated=1.0))
        self.audio.pct = 0.0
        self.kosync.get_progress.return_value = (0.0, None)
        kindle = _Fresh()
        self._cycle(kindle)
        self.assertEqual(kindle.writes, [])
        self.assertEqual(self._kindle_metadata(), {"kindle_doc": BINDING, kindle_discovery.SENT_MARKER: True})
        # The reader starts elsewhere: the still-unopened Kindle copy gets that place.
        for name in ("abs", "kosync"):
            self.svc.save_state(State(abs_id="harbor", client_name=name, percentage=0.6, last_updated=1.0))
        self.audio.pct = 0.6
        self._kosync_at_60()
        self._cycle(kindle)
        self.assertEqual(kindle.writes, [(DOC, SEED_GUID, self.target)])

    def test_a_kindle_zero_after_the_seed_never_rewinds_abs_or_koreader(self):
        for restart in (False, True):
            with self.subTest(restart=restart):
                self.svc.save_state(State(abs_id="harbor", client_name="kindle", percentage=0.0, user_id=self.reader.id,
                                          last_updated=time.time(), locator_json=json.dumps(
                                              {"kindle_doc": BINDING, kindle_discovery.SENT_MARKER: True})))
                self._seed()
                if restart:
                    self._restart()
                self._quiet()
                zero = _Kindle([{"guid": SEED_GUID, "most_recent": 0, "furthest": 0}], mobi=SEED_MOBI)
                self._cycle(zero)
                self._assert_nobody_else_written()
                # The Kindle is given the reader's place again, as for any first open.
                self.assertEqual(zero.writes, [(DOC, SEED_GUID, self.target)])

    def test_a_small_move_then_a_kindle_zero_never_rewinds_anyone(self):
        for env in ({}, {"SYNC_REWIND_HOLD_SECONDS": "0"}):
            with self.subTest(env=env):
                self.svc.save_state(State(abs_id="harbor", client_name="kindle", percentage=0.0, user_id=self.reader.id,
                                          last_updated=time.time(), locator_json=json.dumps(
                                              {"kindle_doc": BINDING, kindle_discovery.SENT_MARKER: True})))
                self._seed()
                self._quiet()
                # KoSync moves 2%, still inside the seeded paragraph: the Kindle is "already there".
                self.kosync.get_progress.return_value = (0.62, "/body/DocFragment[3]/p[4]")
                self._cycle(_Kindle([{"guid": SEED_GUID, "most_recent": self.target, "furthest": self.target}],
                                    mobi=SEED_MOBI))
                self.assertEqual(self._kindle_metadata().get(SEED_KEY), self.target)
                self._quiet()
                with patch.dict("os.environ", env):
                    self._cycle(_Kindle([{"guid": SEED_GUID, "most_recent": 0, "furthest": self.target}],
                                        mobi=SEED_MOBI))
                self.assertEqual(self.audio.requests, [])
                self.kosync.update_progress.assert_not_called()

    def test_a_second_kindle_zero_after_the_refill_never_rewinds_anyone(self):
        self._seed()
        self._quiet()
        zero = _Kindle([{"guid": SEED_GUID, "most_recent": 0, "furthest": self.target}], mobi=SEED_MOBI)
        self._cycle(zero)
        self.assertEqual(zero.writes, [(DOC, SEED_GUID, self.target)])
        self._assert_nobody_else_written()
        self._quiet()
        again = _Kindle([{"guid": SEED_GUID, "most_recent": 0, "furthest": self.target}], mobi=SEED_MOBI)
        with patch.dict("os.environ", {"SYNC_REWIND_HOLD_SECONDS": "0"}):
            self._cycle(again)
        self._assert_nobody_else_written()
        self.assertEqual(again.writes, [])
        self.assertEqual(self._kindle_metadata().get(SEED_KEY), self.target)
        # Reading of its own, behind the seed but not at the ignored offset, retires the guard and leads.
        self._quiet()
        self.audio.pct = 0.6
        elsewhere = _Kindle([{"guid": SEED_GUID, "most_recent": _offset_of(PARAS[5]), "furthest": 0}], mobi=SEED_MOBI)
        self.parser.find_text_location.return_value = LocatorResult(percentage=0.2, xpath="/body/DocFragment[1]/p[2]")
        with patch.dict("os.environ", {"SYNC_REWIND_HOLD_SECONDS": "0"}):
            self._cycle(elsewhere)
        metadata = self._kindle_metadata()
        self.assertNotIn(SEED_KEY, metadata)
        self.assertNotIn(STALE_KEY, metadata)
        self.assertTrue(self.audio.requests)

    def test_a_follower_whose_placeholder_changed_is_filled_inside_the_cooldown(self):
        from src.sync_clients.sync_client_interface import ServiceState

        def config(**current):
            return {"ABS": ServiceState(current={"pct": 0.6}, previous_pct=0.6, delta=0.0, threshold=0.01,
                                        is_configured=True, display=("ABS", ""), value_formatter=str),
                    "Kindle": ServiceState(current={"pct": 0.0, **current}, previous_pct=0.0, delta=0.0,
                                           threshold=0.01, is_configured=True, display=("Kindle", ""),
                                           value_formatter=str, follower_only=True)}

        placeholder = config(kindle_doc=BINDING)
        self.assertTrue(self.manager._should_initialize_followers(placeholder, "harbor", "Harbor"))
        self.assertFalse(self.manager._should_initialize_followers(config(kindle_doc=BINDING), "harbor", "Harbor"))
        opened = config(kindle_doc=BINDING, kindle_offset=0, kindle_ignored_at=0)
        self.assertTrue(self.manager._should_initialize_followers(opened, "harbor", "Harbor"))
        self.assertFalse(self.manager._should_initialize_followers(opened, "harbor", "Harbor"))

    def test_a_follower_missing_for_one_cycle_does_not_bypass_the_cooldown(self):
        from src.sync_clients.sync_client_interface import ServiceState

        def state(pct, follower=False, **current):
            return ServiceState(current={"pct": pct, **current}, previous_pct=pct, delta=0.0, threshold=0.01,
                                is_configured=True, display=("x", ""), value_formatter=str, follower_only=follower)

        both = {"ABS": state(0.6), "KoSync": state(0.0, True, xpath=None),
                "Kindle": state(0.0, True, kindle_doc=BINDING)}
        without_kindle = {name: value for name, value in both.items() if name != "Kindle"}
        self.assertTrue(self.manager._should_initialize_followers(both, "harbor", "Harbor"))
        # An Amazon error drops the Kindle for a cycle, then it comes back unchanged: no extra attempts.
        self.assertFalse(self.manager._should_initialize_followers(without_kindle, "harbor", "Harbor"))
        self.assertFalse(self.manager._should_initialize_followers(both, "harbor", "Harbor"))
        # A follower that is new to the attempt is filled.
        joined = {**both, "Reader": state(0.0, True)}
        self.assertTrue(self.manager._should_initialize_followers(joined, "harbor", "Harbor"))

    def test_a_kindle_still_reporting_the_ignored_open_gets_the_readers_later_place(self):
        self._seed()
        self._cycle(_Kindle([{"guid": SEED_GUID, "most_recent": 0, "furthest": self.target}], mobi=SEED_MOBI))
        self._quiet()
        again = _Kindle([{"guid": SEED_GUID, "most_recent": 0, "furthest": self.target}], mobi=SEED_MOBI)
        self._cycle(again)
        self.assertEqual((again.writes, self.audio.requests), ([], []))
        self.assertEqual(self._kindle_metadata()[STALE_KEY], 0)
        # The reader listens on elsewhere: the Kindle, still at the ignored open, is given that place.
        self._quiet()
        self.kosync.get_progress.return_value = (0.75, "/body/DocFragment[3]/p[9]")
        leader_text = " ".join(PARAS[30].split()[:30])
        self.parser.resolve_xpath.return_value = leader_text
        self.parser.get_text_at_percentage.return_value = leader_text
        self.parser.find_text_location.return_value = LocatorResult(percentage=0.75, xpath="/body/DocFragment[3]/p[9]")
        later = _Kindle([{"guid": SEED_GUID, "most_recent": 0, "furthest": self.target}], mobi=SEED_MOBI)
        self._cycle(later)
        self.assertEqual(later.writes, [(DOC, SEED_GUID, _block(PARAS[30]))])
        metadata = self._kindle_metadata()
        self.assertEqual((metadata[SEED_KEY], metadata[STALE_KEY]), (self.target, 0))

    def test_genuine_kindle_reading_leads_forward_and_back(self):
        self._seed()
        self._quiet()
        ahead = _Kindle([{"guid": SEED_GUID, "most_recent": _offset_of(PARAS[30]), "furthest": 0}], mobi=SEED_MOBI)
        self.parser.find_text_location.return_value = LocatorResult(percentage=0.75, xpath="/body/DocFragment[3]/p[9]")
        self._cycle(ahead)
        self.assertEqual(self.audio.requests, [0.75])
        self.assertNotIn(SEED_KEY, self._kindle_metadata())
        # The guard is gone: a deliberate move back on the Kindle is ordinary reading. It meets the
        # engine's usual hold for a lone backward jump (#215), set to no wait here, and then leads.
        self._quiet()
        self.audio.pct = 0.75
        self.svc.save_state(State(abs_id="harbor", client_name="abs", percentage=0.75, last_updated=2.0))
        back = _Kindle([{"guid": SEED_GUID, "most_recent": _offset_of(PARAS[10]), "furthest": 0}], mobi=SEED_MOBI)
        self.parser.find_text_location.return_value = LocatorResult(percentage=0.25, xpath="/body/DocFragment[1]/p[2]")
        with patch.dict("os.environ", {"SYNC_REWIND_HOLD_SECONDS": "0"}):
            self._cycle(back)
        self.assertEqual(self.audio.requests, [0.25])
        self.assertEqual(back.writes, [])
        self.assertNotIn(kindle_discovery.SENT_MARKER, self._kindle_metadata())


class SeedAfterBulkSendTest(unittest.TestCase):
    """Books sent by "Send my books to Kindle", and ones still pending after a restart, take the same path."""

    def test_bulk_sent_books_are_seeded_with_their_own_guids(self):
        from tests.test_kindle_discovery import _Numbered, _SendMissingBase

        class _Case(_SendMissingBase):
            def runTest(self):
                pass

        case = _Case()
        case.setUp()
        self.addCleanup(case.tearDown)
        waits = dict(ksc._conversion_wait)
        ksc._conversion_wait.clear()
        self.addCleanup(lambda: (ksc._conversion_wait.clear(), ksc._conversion_wait.update(waits)))
        self.addCleanup(ksc._document_map.cache_clear)
        with patch.object(kindle_discovery, "KindleClient", _Numbered()):
            result = kindle_discovery.send_missing(case.svc, case.parser, case.reader.id)
        self.assertEqual(result["sent"], 2)
        serial = kindle_discovery.connected_device(case.svc, case.reader.id)["device_serial"]
        links = {link["abs_id"]: link["doc_id"] for link in case.svc.get_kindle_links(case.reader.id, serial)}
        # A new client and no in-memory state: what a restart sees.
        client = KindleSyncClient(case.parser, database_service=case.svc, user_id=case.reader.id)
        for uid, abs_id in enumerate(sorted(links), start=1):
            book = case.svc.get_book(abs_id)
            kindle = _Fresh(mobi=_converted(uid=uid))
            with patch.object(ksc, "KindleClient", kindle):
                state = client.get_service_state(book, None)
                self.assertTrue(state.follower_only)
                result = client.update_progress(book, UpdateProgressRequest(
                    locator_result=LocatorResult(percentage=0.5), txt="", fill_if_absent=True))
            self.assertTrue(result.success)
            self.assertEqual([(doc, guid) for doc, guid, _pos in kindle.writes],
                             [(links[abs_id], f"{SEED_NAME.decode()}:{uid:08X}")])


if __name__ == "__main__":
    unittest.main()
