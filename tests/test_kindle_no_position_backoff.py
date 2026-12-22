"""No-position Kindle reads and writes share a per-reader retry window."""
import json
from unittest.mock import Mock, patch

import pytest

from src.api.kindle_client import KindleDocumentNotFound
from src.db.models import Book, State
from src.services import kindle_discovery
from src.sync_clients import kindle_sync_client as ksc
from src.sync_clients.sync_client_interface import LocatorResult, UpdateProgressRequest


@pytest.fixture
def kindle():
    db = Mock()
    db.get_state.return_value = None
    client = ksc.KindleSyncClient(Mock(), db, user_id=77)
    client._device = Mock(return_value={"device_serial": "serial"})
    client._link = Mock(return_value={"doc_id": "doc"})
    client._warn = Mock()
    client._resolve = Mock()
    client._document = Mock(return_value=(b"abc", "abc", [0, 1, 2]))
    book = Book(abs_id="a", abs_title="Book")
    api = Mock()
    api.get_position.return_value = None
    with patch.object(ksc, "KindleClient", return_value=api), \
            patch.object(ksc, "_throttled_until", {}), \
            patch.object(ksc.time, "monotonic", return_value=1000) as clock:
        yield client, book, api, clock


def test_read_and_write_backoff_doubles_and_caps(kindle):
    client, book, api, clock = kindle
    request = UpdateProgressRequest(locator_result=LocatorResult(percentage=0.5))
    for attempt, delay in enumerate((120, 240, 480, 960, 1800, 1800), 1):
        assert client.get_service_state(book, None) is None
        assert api.get_position.call_count == attempt
        clock.return_value += delay - 1
        assert client.get_service_state(book, None) is None
        assert not client.update_progress(book, request).success
        assert api.get_position.call_count == attempt
        clock.return_value += 1


def test_write_no_position_also_backs_off_reads(kindle):
    client, book, api, clock = kindle
    request = UpdateProgressRequest(locator_result=LocatorResult(percentage=0.5))
    assert not client.update_progress(book, request).success
    assert client.get_service_state(book, None) is None
    assert not client.update_progress(book, request).success
    assert api.get_position.call_count == 1
    clock.return_value += 120
    assert client.get_service_state(book, None) is None
    assert api.get_position.call_count == 2


def test_position_appearing_resets_delay(kindle):
    client, book, api, clock = kindle
    assert client.get_service_state(book, None) is None
    assert client.get_service_state(book, None) is None
    assert api.get_position.call_count == 1
    clock.return_value += 120
    assert client.get_service_state(book, None) is None
    clock.return_value += 240
    api.get_position.return_value = {"most_recent": 0, "guid": "guid"}
    assert client.get_service_state(book, None) is not None
    assert client.get_service_state(book, None) is not None
    assert api.get_position.call_count == 4
    api.get_position.return_value = None
    assert client.get_service_state(book, None) is None
    clock.return_value += 120
    assert client.get_service_state(book, None) is None
    assert api.get_position.call_count == 6


def test_binding_change_resets_wait_even_when_doc_id_is_reused(kindle):
    client, book, api, clock = kindle
    assert client.get_service_state(book, None) is None
    assert client.get_service_state(book, None) is None
    assert api.get_position.call_count == 1
    client._device.return_value = {"device_serial": "new-serial"}
    assert client.get_service_state(book, None) is None
    assert api.get_position.call_count == 2
    client._link.return_value = {"doc_id": "other"}
    assert client.get_service_state(book, None) is None
    assert api.get_position.call_count == 3
    client._link.return_value = {"doc_id": "doc"}
    assert client.get_service_state(book, None) is None
    assert api.get_position.call_count == 4


def test_relinked_sent_document_still_uses_preopen_seed_path(kindle):
    client, book, api, clock = kindle
    assert client.get_service_state(book, None) is None
    assert client.get_service_state(book, None) is None
    assert api.get_position.call_count == 1
    client._link.return_value = {"doc_id": "sent"}
    sent = State(abs_id="a", client_name="kindle", percentage=0,
                 locator_json=json.dumps({"kindle_doc": "serial:sent", kindle_discovery.SENT_MARKER: True}))
    api.get_position.side_effect = KindleDocumentNotFound("sent")
    client._seed_source = Mock(return_value=("path", (), (), "guid"))
    for _ in range(2):
        state = client.get_service_state(book, sent)
        assert state is not None and state.follower_only
        assert state.current[kindle_discovery.SENT_MARKER]
    assert client._seed_source.call_count == 2
    assert api.get_position.call_count == 3


def test_a_position_only_the_bridge_stored_still_backs_off(kindle):
    """Live 12-16: two seeded documents with a stored offset were asked about every ~20 s."""
    client, book, api, clock = kindle
    stored = State(abs_id="a", client_name="kindle", percentage=0.04,
                   locator_json=json.dumps({"kindle_doc": "serial:doc", "kindle_offset": 24557}))
    client._db.get_state.return_value = stored
    assert client.get_service_state(book, stored) is None
    assert client.get_service_state(book, stored) is None
    assert api.get_position.call_count == 1
    clock.return_value += 120
    assert client.get_service_state(book, stored) is None
    assert api.get_position.call_count == 2
