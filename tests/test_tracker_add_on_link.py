"""The add-on-link reader preference, as the two tracker clients read it (#479)."""

import pytest

from src.api.hardcover_client import HardcoverClient
from src.api.storygraph_client import StorygraphClient

CLIENTS = [(HardcoverClient, "HARDCOVER_ADD_ON_LINK"), (StorygraphClient, "STORYGRAPH_ADD_ON_LINK")]


@pytest.mark.parametrize("client,key", CLIENTS)
@pytest.mark.parametrize("value,expected", [(None, True), ("true", True), ("on", True), ("false", False), ("off", False)])
def test_server_wide_value(monkeypatch, client, key, value, expected):
    monkeypatch.delenv(key, raising=False)
    if value is not None:
        monkeypatch.setenv(key, value)
    assert client(credentials={}).adds_on_link() is expected


@pytest.mark.parametrize("client,key", CLIENTS)
@pytest.mark.parametrize("own,server", [("false", "true"), ("true", "false")])
def test_a_readers_own_value_beats_the_server_wide_one(monkeypatch, client, key, own, server):
    monkeypatch.setenv(key, server)
    assert client(credentials={key: own}).adds_on_link() is (own == "true")
