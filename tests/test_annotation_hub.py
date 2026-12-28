"""
Annotation hub tests: DB exchange semantics (two devices + tombstones),
the BookOrbit spoke service, and key/normalization helpers.
"""

import logging
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent.parent))

os.environ.setdefault('DATA_DIR', 'test_data')
os.environ.setdefault('BOOKS_DIR', 'test_data')

DOC = "a" * 32


def _entry(datetime="2026-07-01 10:00:00", pos0="/body/DocFragment[7]/p[3]/text().0",
           pos1="/body/DocFragment[7]/p[3]/text().42", **kw):
    entry = {
        "datetime": datetime,
        "drawer": "lighten",
        "posFormat": "xpointer",
        "pos0": pos0,
        "pos1": pos1,
        "text": "highlighted words",
    }
    entry.update(kw)
    return entry


def _book(changes=None, keys=None, keys_complete=True):
    return {
        "hash": DOC,
        "keys": keys or [],
        "keysComplete": keys_complete,
        "changes": changes or [],
    }


def _keys_for(db, changes):
    return [
        {"k": db.compute_annotation_key(c["datetime"], c["pos0"]), "dt": c["datetime"]}
        for c in changes
    ]


class AnnotationHubBase(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        from src.db.database_service import DatabaseService
        self.db = DatabaseService(str(Path(self.temp_dir) / 'test.db'))

    def tearDown(self):
        if hasattr(self.db, 'db_manager'):
            self.db.db_manager.close()
        import shutil
        shutil.rmtree(self.temp_dir, ignore_errors=True)


class TestDeviceExchange(AnnotationHubBase):
    def test_upload_then_second_device_receives_add(self):
        change = _entry()
        result = self.db.exchange_koreader_annotations(
            user_id=None, device_key="kobo",
            books=[_book(changes=[change], keys=_keys_for(self.db, [change]))],
        )
        # Uploader gets nothing back — it already has its own highlight.
        self.assertEqual(result["books"][0]["toApply"], {"add": [], "edit": [], "delete": []})

        result_b = self.db.exchange_koreader_annotations(
            user_id=None, device_key="kindle", books=[_book()],
        )
        adds = result_b["books"][0]["toApply"]["add"]
        self.assertEqual(len(adds), 1)
        self.assertEqual(adds[0]["pos0"], change["pos0"])
        self.assertEqual(adds[0]["text"], "highlighted words")
        self.assertEqual(adds[0]["version"], 1)

    def test_ack_stops_redelivery(self):
        change = _entry()
        self.db.exchange_koreader_annotations(
            user_id=None, device_key="kobo",
            books=[_book(changes=[change], keys=_keys_for(self.db, [change]))],
        )
        result_b = self.db.exchange_koreader_annotations(
            user_id=None, device_key="kindle", books=[_book()],
        )
        add = result_b["books"][0]["toApply"]["add"][0]
        self.db.ack_koreader_annotations(
            user_id=None, device_key="kindle",
            books=[{"hash": DOC, "applied": [{"serverId": add["serverId"], "version": add["version"], "status": "applied"}], "deleted": []}],
        )
        again = self.db.exchange_koreader_annotations(
            user_id=None, device_key="kindle", books=[_book()],
        )
        self.assertEqual(again["books"][0]["toApply"], {"add": [], "edit": [], "delete": []})

    def test_ack_counts_only_for_the_hash_the_row_was_offered_under(self):
        change = _entry()
        self.db.exchange_koreader_annotations(
            user_id=None, device_key="kobo",
            books=[_book(changes=[change], keys=_keys_for(self.db, [change]))],
        )
        server_id = self.db.get_user_annotations_for_book(None, DOC)[0].id
        for book in ({"hash": "f" * 32, "applied": [{"serverId": server_id, "version": 1}]},
                     {"applied": [{"serverId": server_id, "version": 1}],
                      "deleted": [{"serverId": server_id}]}):
            self.assertEqual(self.db.ack_koreader_annotations(None, "kindle", [book])["acked"], 0)
        # A hash-less ack must not match a malformed row stored under an empty hash either.
        from src.db.models import KoreaderAnnotation
        with self.db.get_session() as session:
            blank = KoreaderAnnotation(md5="", user_id=None, ann_key="b" * 32,
                                       datetime="2026-07-01 10:00:00", pos0="/body/p[1]")
            session.add(blank)
            session.flush()
            blank_id = blank.id
        self.assertEqual(self.db.ack_koreader_annotations(
            None, "kindle", [{"applied": [{"serverId": blank_id, "version": 1}]}])["acked"], 0)

        # The Kindle was never credited with it, so its complete empty list deletes nothing.
        self.db.exchange_koreader_annotations(user_id=None, device_key="kindle", books=[_book()])
        self.assertFalse(self.db.get_user_annotations_for_book(None, DOC, include_deleted=True)[0].deleted)

    def test_edit_bumps_version_and_flows_as_edit(self):
        change = _entry()
        self.db.exchange_koreader_annotations(
            user_id=None, device_key="kobo",
            books=[_book(changes=[change], keys=_keys_for(self.db, [change]))],
        )
        # kindle applies + acks v1
        result_b = self.db.exchange_koreader_annotations(user_id=None, device_key="kindle", books=[_book()])
        add = result_b["books"][0]["toApply"]["add"][0]
        self.db.ack_koreader_annotations(
            user_id=None, device_key="kindle",
            books=[{"hash": DOC, "applied": [{"serverId": add["serverId"], "version": 1, "status": "applied"}], "deleted": []}],
        )
        # kobo edits the note
        edited = _entry(note="a new note", datetimeUpdated="2026-07-01 11:00:00")
        self.db.exchange_koreader_annotations(
            user_id=None, device_key="kobo",
            books=[_book(changes=[edited], keys=_keys_for(self.db, [edited]))],
        )
        again = self.db.exchange_koreader_annotations(user_id=None, device_key="kindle", books=[_book(
            keys=_keys_for(self.db, [edited]),
        )])
        to_apply = again["books"][0]["toApply"]
        self.assertEqual(len(to_apply["edit"]), 1)
        self.assertEqual(to_apply["edit"][0]["note"], "a new note")
        self.assertEqual(to_apply["edit"][0]["version"], 2)
        self.assertEqual(to_apply["add"], [])

    def test_stale_edit_does_not_overwrite_newer(self):
        newer = _entry(note="new", datetimeUpdated="2026-07-01 12:00:00")
        self.db.exchange_koreader_annotations(
            user_id=None, device_key="kobo",
            books=[_book(changes=[newer], keys=_keys_for(self.db, [newer]))],
        )
        stale = _entry(note="old", datetimeUpdated="2026-07-01 11:00:00")
        self.db.exchange_koreader_annotations(
            user_id=None, device_key="kindle",
            books=[_book(changes=[stale], keys=_keys_for(self.db, [stale]))],
        )
        rows = self.db.get_user_annotations_for_book(None, DOC)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].note, "new")

    def test_deletion_propagates_as_tombstone(self):
        change = _entry()
        self.db.exchange_koreader_annotations(
            user_id=None, device_key="kobo",
            books=[_book(changes=[change], keys=_keys_for(self.db, [change]))],
        )
        # kindle receives + acks
        result_b = self.db.exchange_koreader_annotations(user_id=None, device_key="kindle", books=[_book()])
        add = result_b["books"][0]["toApply"]["add"][0]
        self.db.ack_koreader_annotations(
            user_id=None, device_key="kindle",
            books=[{"hash": DOC, "applied": [{"serverId": add["serverId"], "version": 1, "status": "applied"}], "deleted": []}],
        )
        # kobo deletes: complete key list no longer contains the key
        self.db.exchange_koreader_annotations(
            user_id=None, device_key="kobo", books=[_book(keys=[], keys_complete=True)],
        )
        rows = self.db.get_user_annotations_for_book(None, DOC, include_deleted=True)
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0].deleted)
        # kindle is told to delete
        again = self.db.exchange_koreader_annotations(user_id=None, device_key="kindle", books=[_book(
            keys=_keys_for(self.db, [change]),
        )])
        deletes = again["books"][0]["toApply"]["delete"]
        self.assertEqual(len(deletes), 1)
        self.assertEqual(deletes[0]["datetime"], change["datetime"])

    def test_unknown_device_key_omission_does_not_delete(self):
        """A device that never had an annotation can't delete it by omission."""
        change = _entry()
        self.db.exchange_koreader_annotations(
            user_id=None, device_key="kobo",
            books=[_book(changes=[change], keys=_keys_for(self.db, [change]))],
        )
        # A brand-new device syncs with an empty (complete) key list.
        self.db.exchange_koreader_annotations(
            user_id=None, device_key="fresh-device", books=[_book(keys=[], keys_complete=True)],
        )
        rows = self.db.get_user_annotations_for_book(None, DOC)
        self.assertEqual(len(rows), 1)
        self.assertFalse(rows[0].deleted)

    def test_incomplete_key_list_skips_deletion_detection(self):
        change = _entry()
        self.db.exchange_koreader_annotations(
            user_id=None, device_key="kobo",
            books=[_book(changes=[change], keys=_keys_for(self.db, [change]))],
        )
        self.db.exchange_koreader_annotations(
            user_id=None, device_key="kobo", books=[_book(keys=[], keys_complete=False)],
        )
        rows = self.db.get_user_annotations_for_book(None, DOC)
        self.assertFalse(rows[0].deleted)

    def test_users_are_isolated(self):
        change = _entry()
        self.db.exchange_koreader_annotations(
            user_id=1, device_key="kobo",
            books=[_book(changes=[change], keys=_keys_for(self.db, [change]))],
        )
        other = self.db.exchange_koreader_annotations(user_id=2, device_key="kindle", books=[_book()])
        self.assertEqual(other["books"][0]["toApply"]["add"], [])

    def test_key_is_stable_across_xpointer_reserialization(self):
        """The reported data-loss bug: crengine re-serializes xpointers (drops a
        trailing .0, strips [1]) when a receiving device re-reads an applied
        highlight, so the identity key must normalize both forms to one."""
        dt = "2026-07-01 10:00:00"
        base = "/body/DocFragment[12]/body/section/p[5]/text()"
        self.assertEqual(
            self.db.compute_annotation_key(dt, base + ".0"),
            self.db.compute_annotation_key(dt, base),
        )
        self.assertEqual(
            self.db.compute_annotation_key(dt, "/body/DocFragment[12]/body/section/p[1]/text().0"),
            self.db.compute_annotation_key(dt, "/body/DocFragment[12]/body/section/p/text()"),
        )
        # A genuine text offset is preserved (distinct highlights stay distinct).
        self.assertNotEqual(
            self.db.compute_annotation_key(dt, base + ".331"),
            self.db.compute_annotation_key(dt, base + ".187"),
        )

    def test_received_highlight_not_deleted_after_reserialization(self):
        """Full two-device reproduction: A creates a highlight (pos0 ends .0);
        B receives + acks it, then re-syncs with the re-serialized pos0 (no .0)
        in its complete key list. Pre-fix this tombstoned it (and propagated the
        deletion back to A); with normalization the keys match and it survives."""
        created = _entry(pos0="/body/DocFragment[9]/body/p[4]/text().0",
                         pos1="/body/DocFragment[9]/body/p[4]/text().40")
        self.db.exchange_koreader_annotations(
            user_id=None, device_key="deviceA",
            books=[_book(changes=[created], keys=_keys_for(self.db, [created]))],
        )
        pull = self.db.exchange_koreader_annotations(user_id=None, device_key="deviceB", books=[_book()])
        add = pull["books"][0]["toApply"]["add"][0]
        self.db.ack_koreader_annotations(
            user_id=None, device_key="deviceB",
            books=[{"hash": DOC, "applied": [{"serverId": add["serverId"], "version": add["version"], "status": "applied"}], "deleted": []}],
        )
        # B re-syncs: its sidecar reserialized pos0 to the no-".0" form.
        reserialized = dict(created, pos0="/body/DocFragment[9]/body/p[4]/text()")
        again = self.db.exchange_koreader_annotations(
            user_id=None, device_key="deviceB",
            books=[_book(keys=_keys_for(self.db, [reserialized]), keys_complete=True)],
        )
        # Not deleted, and B is told nothing to delete.
        rows = self.db.get_user_annotations_for_book(None, DOC, include_deleted=True)
        self.assertEqual(len(rows), 1)
        self.assertFalse(rows[0].deleted)
        self.assertEqual(again["books"][0]["toApply"]["delete"], [])


class TestBookOrbitSpokeDb(AnnotationHubBase):
    def test_apply_spoke_add_flows_to_devices(self):
        acks = self.db.apply_spoke_annotations(
            None, DOC, "@bookorbit",
            adds=[dict(_entry(), serverId=77, version=3)], edits=[], deletes=[],
        )
        self.assertEqual(acks["applied"], [{"serverId": 77, "version": 3, "status": "applied"}])
        result = self.db.exchange_koreader_annotations(user_id=None, device_key="kindle", books=[_book()])
        adds = result["books"][0]["toApply"]["add"]
        self.assertEqual(len(adds), 1)
        self.assertEqual(adds[0]["text"], "highlighted words")

    def test_device_annotation_uploads_to_spoke_once(self):
        change = _entry()
        self.db.exchange_koreader_annotations(
            user_id=None, device_key="kobo",
            books=[_book(changes=[change], keys=_keys_for(self.db, [change]))],
        )
        state = self.db.get_annotation_spoke_state(None, DOC, "@bookorbit")
        self.assertEqual(len(state["changes"]), 1)
        ann_id = state["changes"][0]["_id"]
        self.db.mark_spoke_annotations_uploaded(None, "@bookorbit", [ann_id])
        state2 = self.db.get_annotation_spoke_state(None, DOC, "@bookorbit")
        self.assertEqual(state2["changes"], [])
        self.assertEqual(len(state2["keys"]), 1)

    def test_spoke_delete_tombstones_and_reaches_devices(self):
        acks = self.db.apply_spoke_annotations(
            None, DOC, "@bookorbit",
            adds=[dict(_entry(), serverId=77, version=1)], edits=[], deletes=[],
        )
        # device receives + acks
        result = self.db.exchange_koreader_annotations(user_id=None, device_key="kindle", books=[_book()])
        add = result["books"][0]["toApply"]["add"][0]
        self.db.ack_koreader_annotations(
            user_id=None, device_key="kindle",
            books=[{"hash": DOC, "applied": [{"serverId": add["serverId"], "version": add["version"], "status": "applied"}], "deleted": []}],
        )
        # BookOrbit deletes it
        acks = self.db.apply_spoke_annotations(None, DOC, "@bookorbit", adds=[], edits=[], deletes=[{"serverId": 77}])
        self.assertEqual(acks["deleted"], [{"serverId": 77, "status": "applied"}])
        again = self.db.exchange_koreader_annotations(user_id=None, device_key="kindle", books=[_book(keys=_keys_for(self.db, [_entry()]))])
        self.assertEqual(len(again["books"][0]["toApply"]["delete"]), 1)

    def test_local_tombstone_omitted_from_spoke_keys(self):
        change = _entry()
        self.db.exchange_koreader_annotations(
            user_id=None, device_key="kobo",
            books=[_book(changes=[change], keys=_keys_for(self.db, [change]))],
        )
        # kobo deletes it
        self.db.exchange_koreader_annotations(
            user_id=None, device_key="kobo", books=[_book(keys=[], keys_complete=True)],
        )
        state = self.db.get_annotation_spoke_state(None, DOC, "@bookorbit")
        self.assertEqual(state["keys"], [])
        self.assertEqual(len(state["pending_delete_acks"]), 1)


class TestLossyPositionSpokeDb(AnnotationHubBase):
    """Grimmory-style spokes (trust_positions=False): CFI round-trips never
    reproduce the device's xpointer serialization, so a pull echo must not
    rewrite canonical identity — that made the device's next complete key
    list look like a deletion and tombstoned the row everywhere."""

    BOOKLORE_KW = dict(
        server_id_field="booklore_server_id",
        version_field="booklore_version",
        synced_at_field="booklore_synced_at",
    )

    def _echo(self, server_id=501, **kw):
        # What _entry_from_booklore_annotation produces for an annotation the
        # bridge itself pushed: Grimmory's createdAt as datetime and a
        # reconstructed (mangled) xpointer — both differ from the canonical row.
        return dict(_entry(
            datetime="2026-07-01 10:05:09",
            pos0="/body/DocFragment[7]/p[3]/text().1",
            pos1="/body/DocFragment[7]/p[3]/text().41",
        ), serverId=server_id, version=1, **kw)

    def _seed_device_annotation(self):
        change = _entry()
        self.db.exchange_koreader_annotations(
            user_id=None, device_key="kobo",
            books=[_book(changes=[change], keys=_keys_for(self.db, [change]))],
        )
        state = self.db.get_annotation_spoke_state(
            None, DOC, "@booklore",
            server_id_field="booklore_server_id", version_field="booklore_version",
        )
        ann_id = state["changes"][0]["_id"]
        self.db.mark_spoke_annotations_uploaded(
            None, "@booklore", [ann_id],
            server_ids_by_annotation_id={str(ann_id): 501},
            **self.BOOKLORE_KW,
        )
        return change, ann_id

    def _fresh_device_adds(self):
        result = self.db.exchange_koreader_annotations(
            user_id=None, device_key="fresh", books=[_book()],
        )
        return result["books"][0]["toApply"]["add"]

    def test_pull_echo_preserves_identity_key(self):
        change, _ = self._seed_device_annotation()
        self.db.apply_spoke_annotations(
            None, DOC, "@booklore",
            adds=[self._echo()], edits=[], deletes=[],
            trust_positions=False, **self.BOOKLORE_KW,
        )
        # The originating device syncs with its complete key list — the echo
        # must not have rewritten the key, or this tombstones the row.
        self.db.exchange_koreader_annotations(
            user_id=None, device_key="kobo",
            books=[_book(keys=_keys_for(self.db, [change]))],
        )
        adds = self._fresh_device_adds()
        self.assertEqual(len(adds), 1)
        self.assertEqual(adds[0]["pos0"], change["pos0"])
        self.assertEqual(adds[0]["datetime"], change["datetime"])
        self.assertEqual(adds[0]["version"], 1)  # echo is not an edit

    def test_remote_note_edit_merges_content_only(self):
        change, _ = self._seed_device_annotation()
        self.db.apply_spoke_annotations(
            None, DOC, "@booklore",
            adds=[self._echo(note="from grimmory")], edits=[], deletes=[],
            trust_positions=False, **self.BOOKLORE_KW,
        )
        adds = self._fresh_device_adds()
        self.assertEqual(len(adds), 1)
        self.assertEqual(adds[0]["note"], "from grimmory")
        self.assertEqual(adds[0]["version"], 2)
        # position and identity stay canonical
        self.assertEqual(adds[0]["pos0"], change["pos0"])
        self.assertEqual(adds[0]["datetime"], change["datetime"])

    def test_unrecorded_server_id_matches_by_text(self):
        # Server id never recorded (e.g. restart mid-push): the echo must
        # attach by text-within-fragment instead of creating a duplicate.
        change = _entry()
        self.db.exchange_koreader_annotations(
            user_id=None, device_key="kobo",
            books=[_book(changes=[change], keys=_keys_for(self.db, [change]))],
        )
        self.db.apply_spoke_annotations(
            None, DOC, "@booklore",
            adds=[self._echo(server_id=777)], edits=[], deletes=[],
            trust_positions=False, **self.BOOKLORE_KW,
        )
        adds = self._fresh_device_adds()
        self.assertEqual(len(adds), 1)
        self.assertEqual(adds[0]["pos0"], change["pos0"])

    def test_stale_echo_does_not_revive_tombstone(self):
        self._seed_device_annotation()
        # kobo deletes the highlight (complete empty key list)
        self.db.exchange_koreader_annotations(
            user_id=None, device_key="kobo", books=[_book(keys=[], keys_complete=True)],
        )
        # Grimmory still echoes its copy — the remote delete hasn't run yet
        self.db.apply_spoke_annotations(
            None, DOC, "@booklore",
            adds=[self._echo()], edits=[], deletes=[],
            trust_positions=False, **self.BOOKLORE_KW,
        )
        self.assertEqual(self._fresh_device_adds(), [])
        state = self.db.get_annotation_spoke_state(
            None, DOC, "@booklore",
            server_id_field="booklore_server_id", version_field="booklore_version",
        )
        self.assertEqual(len(state["pending_deletes"]), 1)
        self.assertEqual(state["pending_deletes"][0]["serverId"], 501)


class TestAnnotationSyncService(unittest.TestCase):
    def _service_with_db(self, db):
        from src.services.annotation_sync_service import AnnotationSyncService
        return AnnotationSyncService(db)

    def test_sync_user_exchanges_and_applies(self):
        db = MagicMock()
        db.get_annotation_spoke_state.return_value = {
            "keys": [{"k": "k1", "dt": "2026-07-01 10:00:00"}],
            "changes": [dict(_entry(), _id=5, serverId=None, version=None)],
            "pending_delete_acks": [],
        }
        db.apply_spoke_annotations.return_value = {
            "applied": [{"serverId": 9, "version": 1, "status": "applied"}],
            "deleted": [],
        }
        client = MagicMock()
        client.koreader_exchange_annotations.return_value = {
            "results": [{"hash": DOC, "toApply": {"add": [dict(_entry(datetime="2026-07-01 09:00:00"), serverId=9, version=1)], "edit": [], "delete": []}, "more": False}],
            "unmatched": [],
        }

        service = self._service_with_db(db)
        service._candidate_hashes = lambda user_id: {DOC: None}
        service.sync_user(1, client, "carl", "deadbeef" * 4)

        sent_books = client.koreader_exchange_annotations.call_args[0][2]
        self.assertEqual(sent_books[0]["hash"], DOC)
        self.assertTrue(sent_books[0]["keysComplete"])
        # internal _id + null fields stripped from the wire payload
        self.assertNotIn("_id", sent_books[0]["changes"][0])
        self.assertNotIn("_spoke_server_id", sent_books[0]["changes"][0])
        self.assertNotIn("_spoke_version", sent_books[0]["changes"][0])
        self.assertNotIn("serverId", sent_books[0]["changes"][0])
        db.apply_spoke_annotations.assert_called_once()
        db.mark_spoke_annotations_uploaded.assert_called_once()
        client.koreader_exchange_annotations_ack.assert_called_once()

    def test_refused_login_stops_the_pass_but_a_failed_chunk_does_not(self):
        """Fleet 11939: every chunk of a reader's books was sent to a login BookOrbit had just
        refused, until it answered 429."""
        from src.api.bookorbit_client import BookOrbitClient

        db = MagicMock()
        db.get_annotation_spoke_state.return_value = {"keys": [], "changes": [], "pending_delete_acks": []}
        service = self._service_with_db(db)
        service._candidate_hashes = lambda user_id: {f"{n:032x}": None for n in range(45)}
        service._readalong_probes = lambda user_id, client: {}
        for status, requests_sent in ((401, 1), (400, 3)):
            client = BookOrbitClient()
            client._get_base_url = lambda: "https://bookorbit.test"
            client.session.post = MagicMock(return_value=SimpleNamespace(status_code=status, text="refused"))
            service.sync_user(1, client, f"reader-{status}", "key")
            self.assertEqual(client.session.post.call_count, requests_sent, status)

    def test_audio_bookmark_tombstone_marks_known_sidecar_and_hides_private_marker(self):
        db = MagicMock()
        change = dict(_entry(), _id=5, _audio_bookmark=True)
        db.get_annotation_spoke_state.return_value = {
            "keys": [], "changes": [change], "pending_delete_acks": [6],
            "pending_deletes": [{"_id": 6, "serverId": 77}],
            "_audio_bookmark_server_ids": [77],
            "has_pending_audio_bookmark_deletes": True,
        }
        client = MagicMock()
        client.koreader_exchange_annotations.return_value = {"results": [], "unmatched": []}
        service = self._service_with_db(db)

        service._exchange_chunk(1, client, "carl", "deadbeef" * 4, [DOC])

        sent = client.koreader_exchange_annotations.call_args.args[2][0]
        self.assertEqual(sent["sidecarState"], "known")
        self.assertNotIn("_audio_bookmark", sent["changes"][0])

    def test_old_bookorbit_api_retries_without_sidecar_state_after_dto_rejection(self):
        from src.api.bookorbit_client import BookOrbitClient

        client = BookOrbitClient()
        client._get_base_url = lambda: "https://bookorbit.test"
        client._koreader_device_fields = lambda: {"deviceId": "bridge"}
        client._parse_json = lambda _response: {"results": []}
        rejected = SimpleNamespace(status_code=400, text="property sidecarState should not exist")
        accepted = SimpleNamespace(status_code=200, text="{}")
        client.session.post = MagicMock(side_effect=[rejected, accepted])

        result = client.koreader_exchange_annotations("reader", "key", [{
            "hash": DOC, "keys": [], "keysComplete": True, "changes": [],
            "sidecarState": "known",
        }])

        self.assertEqual(result, {"results": []})
        self.assertEqual(client.session.post.call_count, 2)
        first_payload = client.session.post.call_args_list[0].kwargs["json"]
        retry_payload = client.session.post.call_args_list[1].kwargs["json"]
        self.assertEqual(first_payload["books"][0]["sidecarState"], "known")
        self.assertNotIn("sidecarState", retry_payload["books"][0])

    def test_run_cycle_skips_mismatched_bookorbit_owner(self):
        db = MagicMock()
        db.list_users.return_value = [SimpleNamespace(id=1, active=1, is_admin=False)]
        db.get_user_credentials.return_value = {
            "BOOKORBIT_SERVER": "http://bookorbit",
            "BOOKORBIT_USER": "Cporcellijr",
            "BOOKORBIT_KOSYNC_USER": "bridgesync",
            "BOOKORBIT_KOSYNC_KEY": "secret",
        }

        service = self._service_with_db(db)
        service.sync_user = MagicMock()
        result = service.run_cycle()

        self.assertEqual(result["users"], 0)
        service.sync_user.assert_not_called()

    def test_run_cycle_allows_explicit_matching_bookorbit_owner(self):
        db = MagicMock()
        db.list_users.return_value = [SimpleNamespace(id=1, active=1, is_admin=False)]
        db.get_user_credentials.return_value = {
            "BOOKORBIT_SERVER": "http://bookorbit",
            "BOOKORBIT_USER": "Cporcellijr",
            "BOOKORBIT_KOSYNC_USER": "bridgesync",
            "BOOKORBIT_KOSYNC_KEY": "secret",
            "BOOKORBIT_KOSYNC_OWNER": "cporcellijr",
        }

        service = self._service_with_db(db)
        service.sync_user = MagicMock()
        result = service.run_cycle()

        self.assertEqual(result["users"], 1)
        service.sync_user.assert_called_once()

    def test_run_cycle_allows_same_kosync_and_bookorbit_username(self):
        db = MagicMock()
        db.list_users.return_value = [SimpleNamespace(id=1, active=1, is_admin=False)]
        db.get_user_credentials.return_value = {
            "BOOKORBIT_SERVER": "http://bookorbit",
            "BOOKORBIT_USER": "reader",
            "BOOKORBIT_KOSYNC_USER": "Reader",
            "BOOKORBIT_KOSYNC_KEY": "secret",
        }

        service = self._service_with_db(db)
        service.sync_user = MagicMock()
        result = service.run_cycle()

        self.assertEqual(result["users"], 1)
        service.sync_user.assert_called_once()

    def test_unmatched_hash_is_skipped_afterwards(self):
        db = MagicMock()
        db.get_annotation_spoke_state.return_value = {"keys": [], "changes": [], "pending_delete_acks": []}
        client = MagicMock()
        client.koreader_exchange_annotations.return_value = {"results": [], "unmatched": [DOC]}

        service = self._service_with_db(db)
        service._candidate_hashes = lambda user_id: {DOC: None}
        service.sync_user(1, client, "carl", "deadbeef" * 4)
        self.assertIn((1, DOC), service._unmatched)
        client.koreader_exchange_annotations.reset_mock()
        service.sync_user(1, client, "carl", "deadbeef" * 4)
        client.koreader_exchange_annotations.assert_not_called()

    def test_unmatched_hash_is_reprobed_after_ttl(self):
        """A book added to BookOrbit later must be picked up once the TTL lapses."""
        import time as _time
        from src.services import annotation_sync_service as mod
        db = MagicMock()
        db.get_annotation_spoke_state.return_value = {"keys": [], "changes": [], "pending_delete_acks": []}
        client = MagicMock()
        client.koreader_exchange_annotations.return_value = {"results": [], "unmatched": [DOC]}

        service = self._service_with_db(db)
        service._candidate_hashes = lambda user_id: {DOC: None}
        service.sync_user(1, client, "carl", "deadbeef" * 4)
        # Age the entry past the recheck TTL.
        service._unmatched[(1, DOC)] = _time.time() - mod._UNMATCHED_RECHECK_SECONDS - 1
        client.koreader_exchange_annotations.reset_mock()
        service.sync_user(1, client, "carl", "deadbeef" * 4)
        client.koreader_exchange_annotations.assert_called_once()

    def test_normalize_kosync_key(self):
        from src.api.bookorbit_client import BookOrbitClient
        hashed = "5b5b5bfa3a0b6794b518e9d531f47f8c"
        self.assertEqual(BookOrbitClient.normalize_kosync_key(hashed), hashed)
        import hashlib
        self.assertEqual(
            BookOrbitClient.normalize_kosync_key("hunter2"),
            hashlib.md5(b"hunter2").hexdigest(),
        )
        self.assertEqual(BookOrbitClient.normalize_kosync_key(""), "")


class TestBookOrbitSiblingDiscovery(unittest.TestCase):
    """A BookOrbit rewrite leaves the book's primary on an old hash; the current
    hash is a linked sibling that must be probed safely."""

    OLD, CUR, FOREIGN = "1" * 32, "2" * 32, "3" * 32

    def setUp(self):
        from src.db.database_service import DatabaseService
        from src.db.models import Book, KosyncDocument
        self.temp_dir = tempfile.mkdtemp()
        self.db = DatabaseService(str(Path(self.temp_dir) / "test.db"))
        self.reader = self.db.create_user("reader", "pw", role="user")
        other = self.db.create_user("other", "pw", role="user")
        book = Book(abs_id="bookorbit:5817", abs_title="Book", ebook_filename="Book.epub",
                    original_ebook_filename="Book.epub", ebook_source="BookOrbit",
                    ebook_source_id="3546", kosync_doc_id=self.OLD, status="active",
                    sync_mode="ebook_only")
        self.db.save_book(book)
        self.db.link_user_book(self.reader.id, book.abs_id)
        self.db.link_user_book(other.id, book.abs_id)
        for doc_hash, owner in ((self.OLD, self.reader.id), (self.CUR, self.reader.id),
                                (self.FOREIGN, other.id)):
            self.db.save_kosync_document(KosyncDocument(doc_hash, linked_abs_id=book.abs_id, user_id=owner))
        self.web_highlight = dict(_entry(datetime="2026-12-03 23:44:04"), serverId=58, version=1)
        self.sent = []
        self.client = MagicMock()
        self.client.koreader_exchange_annotations.side_effect = self._exchange
        self.offers = {self.CUR: ("3546", [self.web_highlight])}
        self.position_incompatible = [self.OLD]

    def tearDown(self):
        import shutil
        if hasattr(self.db, "db_manager"):
            self.db.db_manager.close()
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def _exchange(self, _user, _key, books):
        self.sent.append({b["hash"]: b for b in books})
        results = [
            {"hash": h, "bookId": int(self.offers[h][0]),
             "toApply": {"add": [dict(e) for e in self.offers[h][1]], "edit": [], "delete": []}, "more": False}
            for h in self.sent[-1] if h in self.offers
        ]
        return {"results": results, "unmatched": [],
                "positionIncompatible": [h for h in self.sent[-1] if h in self.position_incompatible]}

    def _sync(self):
        from src.services.annotation_sync_service import AnnotationSyncService
        service = AnnotationSyncService(self.db)
        service.sync_user(self.reader.id, self.client, "reader", "deadbeef" * 4)
        return service

    def _rows(self):
        return self.db.get_user_annotations_for_md5s(
            self.reader.id, [self.OLD, self.CUR, self.FOREIGN], include_deleted=True)

    def _acked(self):
        return [(b["hash"], [a["serverId"] for a in b["applied"]])
                for call in self.client.koreader_exchange_annotations_ack.call_args_list
                for b in call.args[2]]

    def test_first_web_highlight_on_current_hash_is_pulled(self):
        service = self._sync()

        self.assertEqual(set(self.sent[0]), {self.OLD, self.CUR})
        self.assertEqual(self.sent[0][self.CUR]["keys"], [])
        self.assertFalse(self.sent[0][self.CUR]["keysComplete"])
        self.assertEqual([(r.md5, r.bookorbit_server_id) for r in self._rows()], [(self.CUR, 58)])
        self.assertEqual(self._acked(), [(self.CUR, [58])])
        # The rewrite-history hash is cached like an unmatched one.
        self.assertTrue(service._is_unmatched(self.reader.id, self.OLD))

        # BookOrbit re-offers it: the current hash now lists it completely, still one row.
        self._sync()
        self.assertEqual(len(self.sent[-1][self.CUR]["keys"]), 1)
        self.assertTrue(self.sent[-1][self.CUR]["keysComplete"])
        self.assertEqual(len(self._rows()), 1)

    def test_highlight_already_under_another_hash_is_not_moved_or_acked(self):
        self.db.apply_spoke_annotations(self.reader.id, self.OLD, "@bookorbit",
                                        adds=[dict(self.web_highlight)], edits=[], deletes=[])
        self.offers[self.CUR] = ("3546", [dict(self.web_highlight, pos0="/body/DocFragment[9]/p[1]/text().0")])

        self._sync()

        rows = self._rows()
        self.assertEqual([(r.md5, r.bookorbit_server_id, r.pos0, r.deleted) for r in rows],
                         [(self.OLD, 58, self.web_highlight["pos0"], False)])
        self.assertNotIn((self.CUR, [58]), self._acked())

    def test_sibling_resolving_to_another_bookorbit_book_is_ignored(self):
        self.offers[self.CUR] = ("9999", [self.web_highlight])

        service = self._sync()

        self.assertEqual(self._rows(), [])
        self.assertEqual(self._acked(), [])
        self.assertTrue(service._is_unmatched(self.reader.id, self.CUR))

    def test_sibling_without_reader_bookorbit_mapping_is_not_probed(self):
        self.db.set_user_bookorbit_link(self.reader.id, "bookorbit:5817", ebook_id=None, audio_id="1")
        self.db.set_user_bookorbit_link(self.reader.id + 1, "bookorbit:5817", ebook_id="3546")

        self._sync()

        self.assertNotIn(self.CUR, self.sent[0])

    def test_malformed_sibling_hash_is_not_sent(self):
        from src.db.models import KosyncDocument
        self.db.save_kosync_document(KosyncDocument("z" * 32, linked_abs_id="bookorbit:5817",
                                                    user_id=self.reader.id))

        self._sync()

        self.assertEqual(set(self.sent[0]), {self.OLD, self.CUR})

    def test_changes_are_capped_per_request_not_only_per_book(self):
        from src.services.annotation_sync_service import AnnotationSyncService
        db = MagicMock()
        db.get_annotation_spoke_state.side_effect = lambda _u, md5, _s: {
            "keys": [], "pending_delete_acks": [],
            "changes": [dict(_entry(datetime=f"2026-07-01 10:{i:02d}:00"), _id=i) for i in range(30)],
        }
        client = MagicMock()
        client.koreader_exchange_annotations.return_value = {"results": [], "unmatched": []}

        AnnotationSyncService(db)._exchange_chunk(1, client, "reader", "key", ["a" * 32, "b" * 32])

        books = client.koreader_exchange_annotations.call_args.args[2]
        self.assertEqual([len(b["changes"]) for b in books], [30, 20])


class TestBookOrbitReadalongDiscovery(unittest.TestCase):
    """A read-along EPUB sits on the reader's BookOrbit audio entry, under its own hash
    that nothing links to the book, so its highlights were never asked for (#654)."""

    PRIMARY, READALONG = "1" * 32, "4" * 32
    ABS_ID = "bookorbit:6374"

    def setUp(self):
        import time as _time
        from src.db.database_service import DatabaseService
        from src.db.models import Book, State
        self.temp_dir = tempfile.mkdtemp()
        self.db = DatabaseService(str(Path(self.temp_dir) / "test.db"))
        self.addCleanup(self.db.db_manager.close)
        self.reader = self.db.create_user("reader", "pw", role="user")
        self.db.save_book(Book(abs_id=self.ABS_ID, abs_title="Book", ebook_filename="Book.epub",
                               original_ebook_filename="Book.epub", ebook_source="BookOrbit",
                               ebook_source_id="6369", kosync_doc_id=self.PRIMARY, status="active",
                               audio_source="BookOrbit", audio_source_id="6374"))
        self.db.link_user_book(self.reader.id, self.ABS_ID)
        self.db.set_user_bookorbit_link(self.reader.id, self.ABS_ID, ebook_id="6369", audio_id="6374")
        self.db.save_state(State(abs_id=self.ABS_ID, client_name="abs", user_id=self.reader.id,
                                 last_updated=_time.time(), percentage=0.5))
        self.highlight = dict(_entry(datetime="2026-12-11 22:20:00"), serverId=91, version=1)
        self.offers = {self.READALONG: ("6374", [self.highlight])}
        self.sent = []
        self.client = MagicMock()
        self.client.koreader_exchange_annotations.side_effect = self._exchange
        self.client.get_book_detail.side_effect = lambda book_id, **_: {"id": book_id, "files": [
            {"id": 1, "filename": "Book.readalong.epub", "fileHash": self.READALONG},
            {"id": 2, "filename": "Book.m4b", "fileHash": "5" * 32},
        ]} if str(book_id) == "6374" else None

    def _exchange(self, _user, _key, books):
        self.sent.append({b["hash"]: b for b in books})
        results = [
            {"hash": h, "bookId": int(self.offers[h][0]),
             "toApply": {"add": [dict(e) for e in self.offers[h][1]], "edit": [], "delete": []}, "more": False}
            for h in self.sent[-1] if h in self.offers
        ]
        return {"results": results, "unmatched": []}

    def _sync(self):
        from src.services.annotation_sync_service import AnnotationSyncService
        AnnotationSyncService(self.db).sync_user(self.reader.id, self.client, "reader", "deadbeef" * 4)

    def _rows(self):
        return self.db.get_user_annotations_for_md5s(self.reader.id, [self.READALONG], include_deleted=True)

    def test_readalong_highlight_is_pulled_and_its_hash_linked_once_confirmed(self):
        from src.db.repositories._common import READALONG_DOC_SOURCE
        from src.services.highlights_markdown import book_document_md5s

        self._sync()

        self.assertIn(self.READALONG, self.sent[0])
        self.assertNotIn("5" * 32, self.sent[0])
        self.assertEqual([r.bookorbit_server_id for r in self._rows()], [91])
        doc = self.db.get_kosync_document(self.READALONG)
        self.assertEqual((doc.linked_abs_id, doc.user_id, doc.source, doc.filename),
                         (self.ABS_ID, self.reader.id, READALONG_DOC_SOURCE, "Book.readalong.epub"))
        self.assertIn(self.READALONG, book_document_md5s(self.db, self.db.get_book(self.ABS_ID)))

    def test_linked_readalong_without_highlights_is_still_asked_against_the_audio_entry(self):
        # Sibling discovery would expect the ebook entry (6369) and reject BookOrbit's answer.
        self.db.link_readalong_document(self.READALONG, self.ABS_ID, self.reader.id, "Book.readalong.epub")

        self._sync()

        self.assertEqual([r.bookorbit_server_id for r in self._rows()], [91])

    def test_readalong_resolving_to_another_bookorbit_book_is_neither_pulled_nor_linked(self):
        self.offers[self.READALONG] = ("9999", [self.highlight])

        self._sync()

        self.assertEqual(self._rows(), [])
        self.assertIsNone(self.db.get_kosync_document(self.READALONG))

    def test_idle_book_is_not_looked_up_and_its_linked_readalong_is_not_sibling_probed(self):
        from src.db.models import State
        self.db.link_readalong_document(self.READALONG, self.ABS_ID, self.reader.id, "Book.readalong.epub")
        self.db.save_state(State(abs_id=self.ABS_ID, client_name="abs", user_id=self.reader.id,
                                 last_updated=1.0, percentage=0.5))

        self._sync()

        self.client.get_book_detail.assert_not_called()
        self.assertNotIn(self.READALONG, self.sent[0])

    def test_hash_linked_to_another_book_is_not_relinked_or_probed(self):
        from src.db.models import Book, KosyncDocument
        self.db.save_book(Book(abs_id="other", abs_title="Other", kosync_doc_id="6" * 32, status="active"))
        self.db.save_kosync_document(KosyncDocument(self.READALONG, linked_abs_id="other",
                                                    user_id=self.reader.id))

        self._sync()

        self.assertNotIn(self.READALONG, self.sent[0])
        self.assertEqual(self.db.get_kosync_document(self.READALONG).linked_abs_id, "other")

    def test_combined_entry_leaves_its_epub_to_sibling_discovery(self):
        self.db.set_user_bookorbit_link(self.reader.id, self.ABS_ID, ebook_id="6374", audio_id="6374")

        self._sync()

        self.client.get_book_detail.assert_not_called()
        self.assertIsNone(self.db.get_kosync_document(self.READALONG))

    def test_linking_keeps_an_existing_rows_progress_and_respects_its_owner(self):
        from src.db.models import KosyncDocument
        from src.db.repositories._common import READALONG_DOC_SOURCE
        other = self.db.create_user("other", "pw", role="user")
        self.db.save_kosync_document(KosyncDocument(self.READALONG, progress="/body/p[2]", percentage=0.4,
                                                    device="Kobo", user_id=None))
        self.assertTrue(self.db.link_readalong_document(self.READALONG, self.ABS_ID, self.reader.id, "x.epub"))
        doc = self.db.get_kosync_document(self.READALONG)
        self.assertEqual((doc.linked_abs_id, doc.progress, float(doc.percentage), doc.device, doc.filename),
                         (self.ABS_ID, "/body/p[2]", 0.4, "Kobo", None))

        self.assertEqual(doc.source, READALONG_DOC_SOURCE)
        self.assertFalse(self.db.link_readalong_document(self.READALONG, self.ABS_ID, self.reader.id, "x.epub"))

        # Already linked here before the mark existed: marked once; a row with its own source is left alone.
        unmarked, filesystem = "8" * 32, "9" * 32
        self.db.save_kosync_document(KosyncDocument(unmarked, linked_abs_id=self.ABS_ID, percentage=0.3,
                                                    user_id=self.reader.id))
        self.db.save_kosync_document(KosyncDocument(filesystem, linked_abs_id=self.ABS_ID, source="filesystem"))
        self.assertTrue(self.db.link_readalong_document(unmarked, self.ABS_ID, self.reader.id, "x.epub"))
        self.assertFalse(self.db.link_readalong_document(unmarked, self.ABS_ID, self.reader.id, "x.epub"))
        self.assertFalse(self.db.link_readalong_document(filesystem, self.ABS_ID, self.reader.id, "x.epub"))
        self.assertEqual(self.db.get_kosync_document(unmarked).source, READALONG_DOC_SOURCE)
        self.assertEqual(float(self.db.get_kosync_document(unmarked).percentage), 0.3)
        self.assertEqual(self.db.get_kosync_document(filesystem).source, "filesystem")

        theirs = "7" * 32
        self.db.save_kosync_document(KosyncDocument(theirs, user_id=other.id))
        self.assertFalse(self.db.link_readalong_document(theirs, self.ABS_ID, self.reader.id, "x.epub"))
        self.assertIsNone(self.db.get_kosync_document(theirs).linked_abs_id)


class TestGrimmoryAnnotationSyncService(unittest.TestCase):
    def _service_with_db(self, db):
        from src.services.annotation_sync_service import AnnotationSyncService
        return AnnotationSyncService(db, ebook_parser=MagicMock(), epub_cache_dir=Path("test_data"))

    def test_booklore_pushes_local_add_then_pulls_remote(self):
        db = MagicMock()
        db.get_annotation_spoke_state.return_value = {
            "keys": [],
            "changes": [dict(_entry(), _id=5, _spoke_server_id=None, _spoke_version=None, color="yellow")],
            "pending_delete_acks": [],
            "pending_deletes": [],
        }
        db.get_spoke_server_ids_for_book.side_effect = (
            lambda user_id, doc_md5, server_id_field="bookorbit_server_id":
            [101] if server_id_field == "booklore_server_id" else []
        )
        client = MagicMock()
        client.download_book.return_value = b"epub"
        client.get_book_notes.return_value = []
        client.get_annotations.side_effect = [
            [],
            [{
                "id": 101,
                "bookId": 22,
                "createdAt": "2026-07-01T10:00:00Z",
                "updatedAt": "2026-07-01T10:00:00Z",
                "cfi": "remote-cfi",
                "text": "web words",
                "note": "web note",
                "chapterTitle": "Chapter",
                "color": "#FFC107",
                "style": "highlight",
            }],
        ]
        client.create_annotation.return_value = {"id": 101}

        resolver = MagicMock()
        resolver.xpointer_range_to_cfi.return_value = "local-cfi"
        resolver.cfi_range_to_xpointers.return_value = ("xp0", "xp1")

        service = self._service_with_db(db)
        service._resolve_booklore_epub_path = MagicMock(return_value=Path("book.epub"))
        with patch("src.services.annotation_sync_service.GrimmoryCFIResolver", return_value=resolver):
            did_work = service.sync_booklore_book(
                7,
                client,
                {"doc_md5": DOC, "book_id": "22", "filename": "book.epub", "title": "Book"},
            )

        self.assertTrue(did_work)
        client.create_annotation.assert_called_once_with(
            "22", "local-cfi", None, "highlighted words", "#FFC107", "highlight", None
        )
        db.mark_spoke_annotations_uploaded.assert_called_once()
        db.apply_spoke_annotations.assert_called_once()
        applied = db.apply_spoke_annotations.call_args.kwargs["adds"]
        self.assertEqual(applied[0]["serverId"], 101)
        self.assertEqual(applied[0]["pos0"], "xp0")
        self.assertEqual(applied[0]["drawer"], "lighten")

    def test_generated_bookmark_does_not_adopt_reader_annotation_after_409(self):
        db = MagicMock()
        change = dict(_entry(), _id=5, _spoke_server_id=None, _spoke_version=None,
                      _audio_bookmark=True, color="yellow")
        db.get_annotation_spoke_state.return_value = {
            "keys": [], "changes": [change], "pending_delete_acks": [], "pending_deletes": [],
        }
        db.get_spoke_server_ids_for_book.return_value = []
        client = MagicMock()
        reader_annotation = {
            "id": 77, "cfi": "local-cfi", "text": "highlighted words",
            "chapterTitle": None, "createdAt": "2026-07-01T10:00:00Z",
            "updatedAt": None, "color": "#FFC107", "style": "highlight",
        }
        client.get_annotations.side_effect = [[], [reader_annotation], [reader_annotation]]
        client.create_annotation.return_value = None
        client.get_book_notes.return_value = []
        resolver = MagicMock()
        resolver.xpointer_range_to_cfi.return_value = "local-cfi"
        resolver.cfi_range_to_xpointers.return_value = ("xp0", "xp1")

        service = self._service_with_db(db)
        service._resolve_booklore_epub_path = MagicMock(return_value=Path("book.epub"))
        with patch("src.services.annotation_sync_service.GrimmoryCFIResolver", return_value=resolver):
            service.sync_booklore_book(
                7, client, {"doc_md5": DOC, "book_id": "22", "filename": "book.epub", "title": "Book"},
            )

        client.create_annotation.assert_called_once()
        client.update_annotation.assert_not_called()
        db.mark_spoke_annotations_uploaded.assert_not_called()

    def test_cfi_taken_by_a_different_remote_warns_once_and_changes_nothing(self):
        """Fleet finding 11052: Grimmory answers 409 for a second annotation at one CFI
        (existsByCfiAndBookIdAndUserId). A copy there with other text was never adopted,
        so every cycle logged 'annotation create failed ... status=409'."""
        from src.api.booklore_client import BookloreClient
        from src.utils.logging_utils import get_persistent_condition_logger

        get_persistent_condition_logger().reset()
        self.addCleanup(get_persistent_condition_logger().reset)
        db = MagicMock()
        db.get_annotation_spoke_state.return_value = {
            "keys": [], "pending_delete_acks": [], "pending_deletes": [],
            "changes": [dict(_entry(), _id=5, _spoke_server_id=None, _spoke_version=None, color="yellow")],
        }
        db.get_spoke_server_ids_for_book.return_value = []
        taken = {"id": 77, "cfi": "local-cfi", "text": "other capture of the words", "chapterTitle": None,
                 "createdAt": "2026-07-01T10:00:00Z", "updatedAt": None, "color": "#FFC107", "style": "highlight"}
        client = MagicMock()
        client.get_annotations.return_value = [taken]
        client.get_book_notes.return_value = []
        conflict = MagicMock(status_code=409)
        client.create_annotation.side_effect = (
            lambda *a: BookloreClient.create_annotation(SimpleNamespace(
                _make_request=lambda *_: conflict), *a))
        resolver = MagicMock()
        resolver.xpointer_range_to_cfi.return_value = "local-cfi"
        resolver.cfi_range_to_xpointers.return_value = ("xp0", "xp1")
        service = self._service_with_db(db)
        service._resolve_booklore_epub_path = MagicMock(return_value=Path("book.epub"))

        with self.assertLogs("src", level="DEBUG") as captured, \
                patch("src.services.annotation_sync_service.GrimmoryCFIResolver", return_value=resolver):
            for _ in range(2):
                service.sync_booklore_book(
                    7, client, {"doc_md5": DOC, "book_id": "22", "filename": "book.epub", "title": "Book"},
                )

        warnings = [r.getMessage() for r in captured.records if r.levelno >= logging.WARNING]
        self.assertEqual(warnings, ["Grimmory already has a different highlight at the same spot in book 22; "
                                    "local highlight 5 is not synced (its text or chapter differs)"])
        client.update_annotation.assert_not_called()
        client.delete_annotation.assert_not_called()
        self.assertEqual(client.create_annotation.call_count, 0,
                         "a CFI Grimmory already holds must not be POSTed (409) again")

    def test_a_taken_cfi_uses_no_push_slot(self):
        from src.services import annotation_sync_service as module

        db = MagicMock()
        db.get_annotation_spoke_state.return_value = {
            "keys": [], "pending_delete_acks": [], "pending_deletes": [],
            "changes": [
                dict(_entry(), _id=5, _spoke_server_id=None, _spoke_version=None, color="yellow"),
                dict(_entry(), _id=6, _spoke_server_id=None, _spoke_version=None, color="yellow"),
            ],
        }
        db.get_spoke_server_ids_for_book.return_value = []
        taken = {"id": 77, "cfi": "taken-cfi", "text": "other capture of the words", "chapterTitle": None,
                 "createdAt": "2026-07-01T10:00:00Z", "updatedAt": None, "color": "#FFC107", "style": "highlight"}
        client = MagicMock()
        client.get_annotations.return_value = [taken]
        client.get_book_notes.return_value = []
        client.create_annotation.return_value = {"id": 90}
        resolver = MagicMock()
        resolver.xpointer_range_to_cfi.side_effect = ["taken-cfi", "free-cfi"]
        resolver.cfi_range_to_xpointers.return_value = ("xp0", "xp1")
        service = self._service_with_db(db)
        service._resolve_booklore_epub_path = MagicMock(return_value=Path("book.epub"))

        with patch.object(module, "_MAX_CHANGES_PER_BOOK", 1),                 patch("src.services.annotation_sync_service.GrimmoryCFIResolver", return_value=resolver):
            service.sync_booklore_book(
                7, client, {"doc_md5": DOC, "book_id": "22", "filename": "book.epub", "title": "Book"},
            )

        self.assertEqual([c.args[1] for c in client.create_annotation.call_args_list], ["free-cfi"])

    def test_unbound_reader_annotation_does_not_adopt_generated_id_created_earlier(self):
        db = MagicMock()
        generated = dict(_entry(), _id=5, _spoke_server_id=None, _spoke_version=None,
                         _audio_bookmark=True, color="yellow")
        ordinary = dict(_entry(datetime="2026-07-01 10:01:00"), _id=6,
                        _spoke_server_id=None, _spoke_version=None, color="yellow")
        db.get_annotation_spoke_state.return_value = {
            "keys": [], "changes": [generated, ordinary], "pending_delete_acks": [],
            "pending_deletes": [], "_audio_bookmark_server_ids": [],
        }
        db.get_spoke_server_ids_for_book.return_value = []
        client = MagicMock()
        client.get_annotations.side_effect = [[], [], []]
        client.create_annotation.side_effect = [{"id": 77}, {"id": 88}]
        client.get_book_notes.return_value = []
        resolver = MagicMock()
        resolver.xpointer_range_to_cfi.return_value = "local-cfi"
        resolver.cfi_range_to_xpointers.return_value = ("xp0", "xp1")

        service = self._service_with_db(db)
        service._resolve_booklore_epub_path = MagicMock(return_value=Path("book.epub"))
        with patch("src.services.annotation_sync_service.GrimmoryCFIResolver", return_value=resolver):
            service.sync_booklore_book(
                7, client, {"doc_md5": DOC, "book_id": "22", "filename": "book.epub", "title": "Book"},
            )

        self.assertEqual(client.create_annotation.call_count, 2)
        client.update_annotation.assert_not_called()
        mapping = db.mark_spoke_annotations_uploaded.call_args.kwargs["server_ids_by_annotation_id"]
        self.assertEqual(mapping, {"5": 77, "6": 88})

    def test_booklore_remote_missing_id_tombstones_local(self):
        db = MagicMock()
        db.get_annotation_spoke_state.return_value = {
            "keys": [],
            "changes": [],
            "pending_delete_acks": [],
            "pending_deletes": [],
        }
        db.get_spoke_server_ids_for_book.side_effect = (
            lambda user_id, doc_md5, server_id_field="bookorbit_server_id":
            [101, 102] if server_id_field == "booklore_server_id" else []
        )
        client = MagicMock()
        client.get_book_notes.return_value = []
        client.get_annotations.return_value = [{
            "id": 101,
            "createdAt": "2026-07-01T10:00:00Z",
            "updatedAt": None,
            "cfi": "remote-cfi",
            "text": "web words",
            "note": None,
            "chapterTitle": None,
            "color": "#4ADE80",
            "style": "underline",
        }]
        resolver = MagicMock()
        resolver.cfi_range_to_xpointers.return_value = ("xp0", "xp1")

        service = self._service_with_db(db)
        service._resolve_booklore_epub_path = MagicMock(return_value=Path("book.epub"))
        with patch("src.services.annotation_sync_service.GrimmoryCFIResolver", return_value=resolver):
            service.sync_booklore_book(
                7,
                client,
                {"doc_md5": DOC, "book_id": "22", "filename": "book.epub", "title": "Book"},
            )

        deletes = db.apply_spoke_annotations.call_args.kwargs["deletes"]
        self.assertEqual(deletes, [{"serverId": 102}])


class TestGrimmoryNotesSubSpoke(unittest.TestCase):
    """book_notes_v2 sub-spoke: Grimmory's web reader saves its notes to a
    second store with its own id space — pulled into the hub, device edits
    written back, deletions propagated both ways, never re-exported into the
    annotations store."""

    def _service_with_db(self, db):
        from src.services.annotation_sync_service import AnnotationSyncService
        return AnnotationSyncService(db, ebook_parser=MagicMock(), epub_cache_dir=Path("test_data"))

    @staticmethod
    def _state(changes=None, pending_deletes=None):
        return {
            "keys": [],
            "changes": changes or [],
            "pending_delete_acks": [],
            "pending_deletes": pending_deletes or [],
        }

    @staticmethod
    def _note(note_id=7, **kw):
        note = {
            "id": note_id,
            "bookId": 22,
            "createdAt": "2026-07-04T09:05:41",
            "updatedAt": "2026-07-04T09:05:41",
            "cfi": "note-cfi",
            "selectedText": "picked words",
            "noteContent": "from web",
            "chapterTitle": "Chapter I",
            "color": "#FFC107",
        }
        note.update(kw)
        return note

    def _run(self, db, client):
        resolver = MagicMock()
        resolver.cfi_range_to_xpointers.return_value = ("xp0", "xp1")
        service = self._service_with_db(db)
        return service.sync_booklore_notes(7, client, DOC, "22", resolver)

    def test_web_note_pull_applies_to_hub(self):
        db = MagicMock()
        db.get_annotation_spoke_state.return_value = self._state()
        db.get_spoke_server_ids_for_book.return_value = []
        client = MagicMock()
        client.get_book_notes.return_value = [self._note()]

        self.assertTrue(self._run(db, client))
        kwargs = db.apply_spoke_annotations.call_args.kwargs
        self.assertEqual(kwargs["server_id_field"], "booklore_note_id")
        self.assertFalse(kwargs["trust_positions"])
        add = kwargs["adds"][0]
        self.assertEqual(add["serverId"], 7)
        self.assertEqual(add["note"], "from web")
        self.assertEqual(add["text"], "picked words")
        self.assertEqual(add["pos0"], "xp0")
        client.update_book_note.assert_not_called()
        client.delete_book_note.assert_not_called()

    def test_device_edit_writes_back_to_note(self):
        db = MagicMock()
        db.get_annotation_spoke_state.return_value = self._state(changes=[
            dict(_entry(note="edited on device", color="yellow"),
                 _id=9, _spoke_server_id=7, _spoke_version=None),
        ])
        db.get_spoke_server_ids_for_book.return_value = [7]
        client = MagicMock()
        client.get_book_notes.side_effect = [
            [self._note()],
            [self._note(noteContent="edited on device")],
        ]
        client.update_book_note.return_value = True

        self.assertTrue(self._run(db, client))
        client.update_book_note.assert_called_once_with(
            7, note_content="edited on device", color="#FFC107")
        marked = db.mark_spoke_annotations_uploaded.call_args.kwargs
        self.assertEqual(marked["annotation_ids"], [9])
        self.assertEqual(marked["server_id_field"], "booklore_note_id")
        self.assertEqual(client.get_book_notes.call_count, 2)

    def test_note_behind_fifty_plain_highlights_is_still_written_back(self):
        db = MagicMock()
        plain = [dict(_entry(), _id=100 + i, _spoke_server_id=None, _spoke_version=None) for i in range(60)]
        linked = dict(_entry(note="edited on device", color="yellow"), _id=9, _spoke_server_id=7, _spoke_version=None)
        db.get_annotation_spoke_state.return_value = self._state(changes=plain + [linked])
        db.get_spoke_server_ids_for_book.return_value = [7]
        client = MagicMock()
        client.get_book_notes.side_effect = [[self._note()], [self._note(noteContent="edited on device")]]
        client.update_book_note.return_value = True
        self._run(db, client)
        client.update_book_note.assert_called_once_with(7, note_content="edited on device", color="#FFC107")

    def test_rows_not_owned_by_notes_are_never_pushed(self):
        # A device-authored change without a note id belongs to the
        # annotations store — the notes spoke must not touch it.
        db = MagicMock()
        db.get_annotation_spoke_state.return_value = self._state(changes=[
            dict(_entry(), _id=9, _spoke_server_id=None, _spoke_version=None),
        ])
        db.get_spoke_server_ids_for_book.return_value = []
        client = MagicMock()
        client.get_book_notes.return_value = []

        self._run(db, client)
        client.update_book_note.assert_not_called()
        db.mark_spoke_annotations_uploaded.assert_not_called()

    def test_device_delete_deletes_remote_note(self):
        db = MagicMock()
        db.get_annotation_spoke_state.return_value = self._state(
            pending_deletes=[{"_id": 9, "serverId": 7}])
        db.get_spoke_server_ids_for_book.return_value = []
        client = MagicMock()
        client.get_book_notes.side_effect = [[self._note()], []]
        client.delete_book_note.return_value = True

        self.assertTrue(self._run(db, client))
        client.delete_book_note.assert_called_once_with(7)
        marked = db.mark_spoke_annotations_uploaded.call_args.kwargs
        self.assertEqual(marked["tombstone_ids"], [9])
        db.apply_spoke_annotations.assert_not_called()

    def test_web_deleted_note_tombstones_hub(self):
        db = MagicMock()
        db.get_annotation_spoke_state.return_value = self._state()
        db.get_spoke_server_ids_for_book.return_value = [7]
        client = MagicMock()
        client.get_book_notes.return_value = []

        self.assertTrue(self._run(db, client))
        kwargs = db.apply_spoke_annotations.call_args.kwargs
        self.assertEqual(kwargs["deletes"], [{"serverId": 7}])
        self.assertEqual(kwargs["server_id_field"], "booklore_note_id")


class TestNotesExclusionDb(AnnotationHubBase):
    def test_note_owned_rows_flow_to_devices_but_not_annotations_store(self):
        # A web note lands in the hub under the notes sub-spoke...
        self.db.apply_spoke_annotations(
            None, DOC, "@booklore-notes",
            adds=[dict(_entry(note="web note"), serverId=7, version=1)],
            edits=[], deletes=[],
            server_id_field="booklore_note_id",
            version_field="booklore_version",
            synced_at_field="booklore_synced_at",
            trust_positions=False,
        )
        # ...devices receive it...
        result = self.db.exchange_koreader_annotations(
            user_id=None, device_key="kindle", books=[_book()])
        adds = result["books"][0]["toApply"]["add"]
        self.assertEqual(len(adds), 1)
        self.assertEqual(adds[0]["note"], "web note")
        # ...but the annotations-store push must skip it, or every web note
        # would be duplicated into Grimmory's other store.
        state = self.db.get_annotation_spoke_state(
            None, DOC, "@booklore",
            server_id_field="booklore_server_id",
            version_field="booklore_version",
            exclude_if_set="booklore_note_id",
        )
        self.assertEqual(state["changes"], [])
        self.assertEqual(len(state["keys"]), 1)  # still counted as alive


class TestGrimmoryCFIResolver(unittest.TestCase):
    def test_simple_xpointer_cfi_round_trip(self):
        from lxml import html
        from src.utils.grimmory_cfi import GrimmoryCFIResolver

        class Parser:
            CRENGINE_FRAGILE_INLINE_TAGS = set()

            def extract_text_and_map(self, path):
                return "Hello world", [{
                    "spine_index": 1,
                    "content": b"<html><body><p>Hello world</p></body></html>",
                    "start": 0,
                    "end": 11,
                }]

            def _split_xpath_char_offset(self, relative_path):
                return self._split(relative_path)

            @staticmethod
            def _split(relative_path):
                import re
                match = re.search(r"\.(\d+)$", relative_path)
                offset = int(match.group(1)) if match else 0
                clean = re.sub(r"(?:/text\(\)(?:\[\d+\])?)?\.\d+$", "", relative_path)
                return clean, offset

            def _resolve_xpath_target_node(self, filename, spine_map, reported_spine_index, clean_xpath):
                item = spine_map[0]
                tree = html.fromstring(item["content"])
                return item, tree, tree.xpath(clean_xpath)[0]

            def _build_xpath(self, element):
                parts = []
                current = element
                while current is not None and current.tag != "html":
                    parts.insert(0, current.tag)
                    current = current.getparent()
                return "/".join(parts)

        resolver = GrimmoryCFIResolver(Parser(), Path("book.epub"))
        cfi = resolver.xpointer_range_to_cfi(
            "/body/DocFragment[1]/body/p/text().0",
            "/body/DocFragment[1]/body/p/text().5",
        )
        self.assertEqual(
            resolver.cfi_range_to_xpointers(cfi),
            (
                "/body/DocFragment[1]/body/p/text().0",
                "/body/DocFragment[1]/body/p/text().5",
            ),
        )


class TestGrimmoryCFIRealParser(unittest.TestCase):
    def setUp(self):
        from src.utils.ebook_utils import EbookParser
        from src.utils.grimmory_cfi import GrimmoryCFIResolver

        self.temp_dir = tempfile.TemporaryDirectory()
        self.parser = EbookParser(books_dir=self.temp_dir.name)
        self.resolver_class = GrimmoryCFIResolver

    def tearDown(self):
        self.temp_dir.cleanup()

    def resolver(self, content, spine=8):
        spine_map = [{"spine_index": spine, "content": content.encode(),
                      "start": 0, "end": 10000}]
        with patch.object(self.parser, "extract_text_and_map", return_value=("", spine_map)):
            return self.resolver_class(self.parser, Path(self.temp_dir.name) / "test.epub")

    def test_report_paragraph_second_text_node_exact_cfi(self):
        paragraphs = "".join("<p>other</p>" for _ in range(23))
        content = ("<html><head><title>Fixture</title></head><body><div><div>" + paragraphs
                   + "<p>" + "a" * 143 + "<i>Journal of Psychosomatic Research</i>"
                   + "b" * 226 + "</p></div></div></body></html>")
        resolver = self.resolver(content)
        base = "/body/DocFragment[8]/body/div/div/p[24]"
        self.assertEqual(resolver.xpointer_range_to_cfi(base + "/text().0", base + "/text()[2].226"),
                         "epubcfi(/6/16!/4/2/2/48,/1:0,/3:226)")

    def test_grimmory_second_text_node_reverse(self):
        paragraphs = "".join("<p>other</p>" for _ in range(28))
        content = ("<html><head><title>Fixture</title></head><body><div><div id='chapter001'>"
                   + paragraphs + "<p>before<i>title</i>" + "x" * 700
                   + "</p></div></div></body></html>")
        resolver = self.resolver(content, spine=7)
        cfi = "epubcfi(/6/14!/4/2/2[chapter001]/58,/3:286,/3:652)"
        self.assertEqual(resolver.cfi_range_to_xpointers(cfi), (
            "/body/DocFragment[7]/body/div/div/p[29]/text()[2].286",
            "/body/DocFragment[7]/body/div/div/p[29]/text()[2].652"))

    def test_inline_span_third_child_both_directions(self):
        content = ("<html><head><title>Fixture</title></head><body><div><p>first<span>x</span><span>y</span>"
                   "<span>inline words</span>last</p></div></body></html>")
        resolver = self.resolver(content)
        xp = "/body/DocFragment[8]/body/div/p/span[3]/text().8"
        cfi = resolver.xpointer_to_cfi(xp)
        self.assertEqual(cfi, "epubcfi(/6/16!/4/2/2/6/1:8)")
        self.assertEqual(resolver._cfi_point_to_xpointer(cfi), xp)

    def test_third_text_node_and_explicit_first(self):
        content = "<html><head><title>Fixture</title></head><body><p>one<br/>two<em>three</em>four</p></body></html>"
        resolver = self.resolver(content)
        root = "/body/DocFragment[8]/body/p"
        self.assertEqual(resolver.xpointer_to_cfi(root + "/text()[3].3"),
                         "epubcfi(/6/16!/4/2/5:3)")
        self.assertEqual(resolver.xpointer_to_cfi(root + "/text()[1].1"),
                         "epubcfi(/6/16!/4/2/1:1)")
        self.assertEqual(resolver._cfi_point_to_xpointer("epubcfi(/6/16!/4/2/5:3)"),
                         root + "/text()[3].3")

    def test_image_anchor_round_trips_as_the_bare_element(self):
        """#535 follow-up: an image-anchored device highlight converted to '.../1:0' and
        could not convert back, logging 'Grimmory annotation CFI conversion failed' every cycle."""
        resolver = self.resolver("<html><head><title>Fixture</title></head><body><div>"
                                 "<p>text</p><img src='a.png'/></div></body></html>")
        xp = "/body/DocFragment[8]/body/div/img"
        cfi = resolver.xpointer_to_cfi(xp)
        self.assertEqual(cfi, "epubcfi(/6/16!/4/2/4/1:0)")
        self.assertEqual(resolver._cfi_point_to_xpointer(cfi), xp)
        with self.assertRaises(ValueError):
            resolver._cfi_point_to_xpointer("epubcfi(/6/16!/4/2/4/1:garbage)")

    def test_unresolved_text_node_fails_closed(self):
        resolver = self.resolver("<html><head><title>Fixture</title></head><body><p>one<br/>two</p></body></html>")
        with self.assertRaises(ValueError):
            resolver.xpointer_to_cfi("/body/DocFragment[8]/body/p/text()[3].1")
        with self.assertRaises(ValueError):
            resolver._cfi_point_to_xpointer("epubcfi(/6/16!/4/2/7:1)")

    def test_reverse_position_does_not_rekey_existing_hub_row(self):
        resolver = self.resolver("<html><head><title>Fixture</title></head><body><p>one<i>title</i>two</p></body></html>")
        pos0 = resolver._cfi_point_to_xpointer("epubcfi(/6/16!/4/2/3:1)")
        self.assertEqual(pos0, "/body/DocFragment[8]/body/p/text()[2].1")
        with tempfile.TemporaryDirectory() as temp:
            from src.db.database_service import DatabaseService
            db = DatabaseService(str(Path(temp) / "test.db"))
            original = _entry(pos0="/body/DocFragment[8]/body/p/text().0",
                              pos1="/body/DocFragment[8]/body/p/text()[2].3")
            db.exchange_koreader_annotations(None, "kobo", [_book(changes=[original], keys=_keys_for(db, [original]))])
            state = db.get_annotation_spoke_state(None, DOC, "@booklore",
                                                   server_id_field="booklore_server_id",
                                                   version_field="booklore_version")
            ann_id = state["changes"][0]["_id"]
            db.mark_spoke_annotations_uploaded(None, "@booklore", [ann_id],
                server_ids_by_annotation_id={str(ann_id): 501},
                server_id_field="booklore_server_id", version_field="booklore_version",
                synced_at_field="booklore_synced_at")
            db.apply_spoke_annotations(None, DOC, "@booklore",
                adds=[dict(_entry(datetime="2026-07-01 12:00:00", pos0=pos0), serverId=501,
                           version=1)], edits=[], deletes=[], server_id_field="booklore_server_id",
                version_field="booklore_version", synced_at_field="booklore_synced_at",
                trust_positions=False)
            rows = db.get_user_annotations_for_book(None, DOC)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0].pos0, original["pos0"])
            self.assertEqual(rows[0].datetime, original["datetime"])
            db.db_manager.close()


if __name__ == '__main__':
    unittest.main()
