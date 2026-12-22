"""READEST_API_URL points sync and storage calls at a self-hosted Readest (#708)."""

from unittest.mock import MagicMock, patch

import pytest

from src.api.readest_client import ReadestClient
from src.services.integration_connection_probes import _test_readest


def _client(creds: dict) -> ReadestClient:
    client = ReadestClient(credentials=creds)
    client.ensure_authenticated = lambda: True
    client._auth_headers = lambda: {}
    return client


def _resp(status: int = 200, payload: dict | None = None, content_type: str = "application/json") -> MagicMock:
    resp = MagicMock(status_code=status, headers={"Content-Type": content_type}, text="")
    resp.json.return_value = payload if payload is not None else {}
    return resp


@pytest.fixture(autouse=True)
def _no_global_api_url(monkeypatch):
    monkeypatch.delenv("READEST_API_URL", raising=False)


@pytest.mark.parametrize("configured, expected", [
    (None, "https://web.readest.com/api"),
    ("https://readest.example.com/api/", "https://readest.example.com/api"),
])
def test_every_sync_and_storage_call_uses_configured_api_url(monkeypatch, configured, expected):
    if configured:
        monkeypatch.setenv("READEST_API_URL", configured)
    client = _client({"READEST_SUPABASE_URL": "https://supabase.example.com"})
    ok = _resp(payload={"notes": [], "books": [], "files": [], "uploadUrl": "https://upload.example.com/x"})

    with patch("src.api.readest_client.requests.get", return_value=ok) as get, \
            patch("src.api.readest_client.requests.post", return_value=ok) as post, \
            patch("src.api.readest_client.requests.delete", return_value=ok) as delete:
        client.pull_notes("hash")
        client.pull_books()
        client.list_files("hash")
        client.push_notes([{"id": "n1"}])
        client.push_books([{"hash": "h"}])
        client.get_upload_url("book.epub", 10, "hash")
        client.delete_file("key")

    assert [c.args[0] for c in get.call_args_list] == [f"{expected}/sync", f"{expected}/sync", f"{expected}/storage/list"]
    assert [c.args[0] for c in post.call_args_list] == [f"{expected}/sync", f"{expected}/sync", f"{expected}/storage/upload"]
    assert delete.call_args.args[0] == f"{expected}/storage/delete?fileKey=key"


def test_url_change_applies_to_an_existing_client(monkeypatch):
    client = _client({})
    with patch("src.api.readest_client.requests.get", return_value=_resp(payload={"notes": []})) as get:
        client.pull_notes("hash")
        monkeypatch.setenv("READEST_API_URL", "https://readest.example.com/api")
        client.pull_notes("hash")
    assert [c.args[0] for c in get.call_args_list] == [
        "https://web.readest.com/api/sync", "https://readest.example.com/api/sync",
    ]


@pytest.mark.parametrize("status, content_type, reachable", [
    (403, "application/json", True),   # web.readest.com refuses an unauthenticated read this way
    (401, "application/json", True),
    (404, "text/html; charset=utf-8", False),
    (200, "text/html", False),
])
def test_api_reachable_recognises_a_readest_sync_endpoint(status, content_type, reachable):
    with patch("src.api.readest_client.requests.get", return_value=_resp(status, content_type=content_type)):
        assert ReadestClient(credentials={}).api_reachable() is reachable


def test_connection_test_fails_when_sign_in_works_but_the_api_url_is_wrong():
    with patch.object(ReadestClient, "login", return_value=True), \
            patch("src.api.readest_client.requests.get", return_value=_resp(404, content_type="text/html")) as get:
        result = _test_readest("me@example.com", "pw", "", "https://readest.example.com/wrong")
    assert result["ok"] is False
    assert "https://readest.example.com/wrong" in result["message"]
    assert get.call_args.args[0] == "https://readest.example.com/wrong/sync"

    with patch.object(ReadestClient, "login", return_value=True), \
            patch("src.api.readest_client.requests.get", return_value=_resp(403)):
        assert _test_readest("me@example.com", "pw", "", "https://readest.example.com/api")["ok"] is True


def test_settings_test_button_passes_the_api_url_from_the_form():
    from flask import Flask

    from src.web import connection_tests

    with Flask(__name__).app_context(), \
            patch.object(connection_tests, "_test_readest", return_value={"ok": True, "message": ""}) as probe:
        connection_tests._run_test_connection("readest", {
            "READEST_EMAIL": "me@example.com", "READEST_PASSWORD": "pw",
            "READEST_API_URL": "https://readest.example.com/api/",
        })
    assert probe.call_args.args[3] == "https://readest.example.com/api"
