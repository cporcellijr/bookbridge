"""The dashboard sign-in cookie has its own name, and old sign-ins carry over.

Browsers share cookies across ports on one host, so a Flask app such as
Calibre-Web on the same host replaced BookBridge's default ``session`` cookie
and signed the user out.
"""

import sys
from pathlib import Path

from flask import Flask, session
from flask.sessions import SecureCookieSessionInterface

sys.path.insert(0, str(Path(__file__).parent.parent))

from src.web.session_cookie import (  # noqa: E402
    LEGACY_SESSION_COOKIE_NAME,
    SESSION_COOKIE_NAME,
    BookBridgeSessionInterface,
)

SECRET = "test-secret-key"


def _app(secret=SECRET):
    app = Flask(__name__)
    app.secret_key = secret
    app.config["SESSION_COOKIE_NAME"] = SESSION_COOKIE_NAME
    app.session_interface = BookBridgeSessionInterface()

    @app.route("/whoami")
    def whoami():
        return {"user_id": session.get("user_id")}

    @app.route("/login")
    def login():
        session["user_id"] = 7
        session.permanent = True
        return "ok"

    @app.route("/logout")
    def logout():
        session.clear()
        return "bye"

    return app


def _signed(data, secret=SECRET):
    """A cookie value signed the way Flask's default sessions sign it."""
    signer = Flask(__name__)
    signer.secret_key = secret
    return SecureCookieSessionInterface().get_signing_serializer(signer).dumps(data)


def _set_cookies(response):
    return {
        header.split("=", 1)[0]: header
        for header in response.headers.getlist("Set-Cookie")
    }


def test_the_cookie_is_not_flasks_default_name():
    assert SESSION_COOKIE_NAME == "bookbridge_session"
    assert SESSION_COOKIE_NAME != LEGACY_SESSION_COOKIE_NAME


def test_sign_in_is_written_under_the_bookbridge_name():
    client = _app().test_client()
    response = client.get("/login")
    cookies = _set_cookies(response)
    assert SESSION_COOKIE_NAME in cookies
    assert LEGACY_SESSION_COOKIE_NAME not in cookies
    assert client.get("/whoami").json == {"user_id": 7}


def test_another_apps_session_cookie_does_not_sign_the_user_out():
    """Calibre-Web on the same host writes its own ``session`` cookie."""
    client = _app().test_client()
    client.get("/login")
    client.set_cookie(LEGACY_SESSION_COOKIE_NAME, _signed({"_user_id": "1"}, secret="calibre-web"))
    assert client.get("/whoami").json == {"user_id": 7}


def test_a_sign_in_from_before_the_rename_carries_over():
    client = _app().test_client()
    client.set_cookie(LEGACY_SESSION_COOKIE_NAME, _signed({"user_id": 7, "_permanent": True}))
    response = client.get("/whoami")
    assert response.json == {"user_id": 7}
    cookies = _set_cookies(response)
    assert SESSION_COOKIE_NAME in cookies
    assert "Expires=" in cookies[SESSION_COOKIE_NAME]


def test_sign_out_sticks_after_a_sign_in_carried_over():
    """The old cookie is BookBridge's own once it verifies, so it is removed on adoption."""
    client = _app().test_client()
    client.set_cookie(LEGACY_SESSION_COOKIE_NAME, _signed({"user_id": 7, "_permanent": True}))
    response = client.get("/whoami")
    assert response.json == {"user_id": 7}
    assert "Expires=Thu, 01 Jan 1970" in _set_cookies(response)[LEGACY_SESSION_COOKIE_NAME]
    client.get("/logout")
    assert client.get("/whoami").json == {"user_id": None}


def test_another_apps_session_cookie_is_not_adopted():
    client = _app().test_client()
    client.set_cookie(LEGACY_SESSION_COOKIE_NAME, _signed({"user_id": 7}, secret="calibre-web"))
    response = client.get("/whoami")
    assert response.json == {"user_id": None}
    assert SESSION_COOKIE_NAME not in _set_cookies(response)
    assert LEGACY_SESSION_COOKIE_NAME not in _set_cookies(response), "another app's cookie is left alone"


def test_a_legacy_cookie_without_a_sign_in_is_not_adopted():
    client = _app().test_client()
    client.set_cookie(LEGACY_SESSION_COOKIE_NAME, _signed({"csrf_token": "abc"}))
    response = client.get("/whoami")
    assert response.json == {"user_id": None}
    assert SESSION_COOKIE_NAME not in _set_cookies(response)


def test_the_current_cookie_wins_over_a_legacy_one():
    client = _app().test_client()
    client.get("/login")
    client.set_cookie(LEGACY_SESSION_COOKIE_NAME, _signed({"user_id": 99}))
    assert client.get("/whoami").json == {"user_id": 7}


def test_create_app_uses_the_bookbridge_cookie():
    source = (Path(__file__).parent.parent / "src" / "web_server.py").read_text(encoding="utf-8")
    assert "SESSION_COOKIE_NAME=SESSION_COOKIE_NAME," in source
    assert "app.session_interface = BookBridgeSessionInterface()" in source
