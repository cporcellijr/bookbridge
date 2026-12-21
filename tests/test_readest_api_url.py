"""READEST_API_URL points sync and storage calls at a self-hosted Readest (#708)."""

from unittest.mock import MagicMock, patch

import pytest

from src.api.readest_client import ReadestClient


def _client(creds: dict) -> ReadestClient:
    client = ReadestClient(credentials=creds)
    client.ensure_authenticated = lambda: True
    client._auth_headers = lambda: {}
    return client


def _ok(payload: dict) -> MagicMock:
    resp = MagicMock(status_code=200)
    resp.json.return_value = payload
    return resp


@pytest.fixture(autouse=True)
def _no_global_api_url(monkeypatch):
    monkeypatch.delenv("READEST_API_URL", raising=False)


@pytest.mark.parametrize("configured, expected", [
    (None, "https://web.readest.com/api"),
    ("https://readest.example.com/api/", "https://readest.example.com/api"),
])
def test_sync_and_storage_calls_use_configured_api_url(monkeypatch, configured, expected):
    if configured:
        monkeypatch.setenv("READEST_API_URL", configured)
    client = _client({"READEST_SUPABASE_URL": "https://supabase.example.com"})

    with patch("src.api.readest_client.requests.get", return_value=_ok({"notes": [], "files": []})) as get, \
            patch("src.api.readest_client.requests.post", return_value=_ok({})) as post:
        client.pull_notes("hash")
        client.push_notes([{"id": "n1"}])
        client.list_files("hash")

    assert get.call_args_list[0].args[0] == f"{expected}/sync"
    assert post.call_args.args[0] == f"{expected}/sync"
    assert get.call_args_list[1].args[0] == f"{expected}/storage/list"
