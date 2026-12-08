"""Stock Kindle account connection: Amazon sign-in, paste-back, disconnect.

The pending sign-in (PKCE verifier and device serial) is kept here, server-side,
bound to the signed-in BookBridge user, for ``_PENDING_TTL`` seconds, and used once.
While Amazon registers the device the attempt stays in ``_registering``; a newer
start or a disconnect removes it, and the finishing request then saves nothing.
"""

import logging
import threading
import time
from typing import Any

from flask_babel import gettext as _

from src.api import kindle_client
from src.utils import secret_store

logger = logging.getLogger(__name__)

_WEB_MODULE = None
_PENDING_TTL = 600
_pending_lock = threading.Lock()
_pending: dict = {}
_registering: dict = {}

KINDLE_CREDENTIAL_KEYS = ("KINDLE_ADP_TOKEN", "KINDLE_DEVICE_KEY", "KINDLE_DEVICE_SERIAL", "KINDLE_DEVICE_NAME")


def _web_server():
    """Return the registering web module (``__main__`` in production)."""
    if _WEB_MODULE is not None:
        return _WEB_MODULE
    from importlib import import_module

    return import_module("src.web_server")


def register(app: Any, web_module: Any) -> None:
    """Register the Kindle connection endpoints."""
    global _WEB_MODULE
    _WEB_MODULE = web_module
    app.add_url_rule('/api/kindle/connect/start', 'api_kindle_connect_start', api_kindle_connect_start, methods=['POST'])
    app.add_url_rule('/api/kindle/connect/finish', 'api_kindle_connect_finish', api_kindle_connect_finish, methods=['POST'])
    app.add_url_rule('/api/kindle/disconnect', 'api_kindle_disconnect', api_kindle_disconnect, methods=['POST'])


def _signed_in_user():
    web = _web_server()
    user = web.current_user()
    if user is None:
        return None, (web.jsonify({"ok": False, "message": _("Sign in to connect a Kindle")}), 401)
    return user, None


def _invalidate_clients(user_id: int) -> None:
    web = _web_server()
    try:
        web.container.user_client_registry().invalidate(user_id)
    except Exception as e:
        logger.debug("Could not invalidate client bundle after Kindle change for user %s: %s", user_id, e)


def _forget_attempt(user_id: int, state: dict) -> None:
    with _pending_lock:
        if _registering.get(user_id) is state:
            del _registering[user_id]


def _encrypts(value: str) -> bool:
    """Whether ``value`` would be stored encrypted (``secret_store.encrypt`` falls back to plaintext)."""
    return secret_store.is_encrypted(secret_store.encrypt(value))


def api_kindle_connect_start() -> object:
    """Begin an Amazon sign-in for the current user; return the address to open."""
    user, refusal = _signed_in_user()
    if refusal:
        return refusal
    url, state = kindle_client.build_login()
    now = time.monotonic()
    with _pending_lock:
        for uid in [uid for uid, (_state, expires_at) in _pending.items() if expires_at < now]:
            del _pending[uid]
        _pending[user.id] = (state, now + _PENDING_TTL)
        _registering.pop(user.id, None)
    return _web_server().jsonify({"ok": True, "url": url})


def api_kindle_connect_finish() -> object:
    """Register a Kindle device from the pasted ``/ap/maplanding`` address and store it."""
    web = _web_server()
    user, refusal = _signed_in_user()
    if refusal:
        return refusal
    payload = web.request.get_json(silent=True)
    pasted = payload.get("url") if isinstance(payload, dict) else None
    if not isinstance(pasted, str) or not pasted.strip():
        return web.jsonify({"ok": False, "message": _("Paste the address Amazon showed after you signed in")}), 400
    with _pending_lock:
        state, expires_at = _pending.pop(user.id, (None, 0.0))
        if state is not None and expires_at >= time.monotonic():
            _registering[user.id] = state
        else:
            state = None
    if state is None:
        return web.jsonify({"ok": False, "message": _("This Kindle sign-in expired or was already used. Start again.")}), 400
    try:
        creds = kindle_client.register(pasted, state)
        kindle_client.KindleClient(creds)
    except kindle_client.KindleAuthError as e:
        _forget_attempt(user.id, state)
        logger.warning("📱 Kindle connection failed for user %s: %s", user.id, e, exc_info=True)
        # Client messages are fixed text (no pasted or Amazon-supplied content).
        return web.jsonify({"ok": False, "message": str(e)}), 400
    if not _encrypts(creds["adp_token"]) or not _encrypts(creds["device_private_key"]):
        _forget_attempt(user.id, state)
        logger.error("📱 Kindle connection refused for user %s: credential encryption is unavailable", user.id)
        return web.jsonify({"ok": False, "message": _("BookBridge cannot encrypt the Kindle credentials, so it did not store them. Ask the admin to check the encryption key.")}), 503
    with _pending_lock:
        # Saved under the lock, so a disconnect or a newer start cannot interleave.
        if _registering.get(user.id) is not state:
            logger.info("📱 Kindle connection for user %s was cancelled before it finished", user.id)
            return web.jsonify({"ok": False, "message": _("This Kindle sign-in was cancelled. Start again.")}), 409
        del _registering[user.id]
        saved = web.database_service.set_user_credentials(user.id, {
            "KINDLE_ADP_TOKEN": creds["adp_token"],
            "KINDLE_DEVICE_KEY": creds["device_private_key"],
            "KINDLE_DEVICE_SERIAL": creds["device_serial"],
            "KINDLE_DEVICE_NAME": creds["device_name"],
            "KINDLE_ENABLED": "true",
        })
    if not saved:
        return web.jsonify({"ok": False, "message": _("Your account no longer exists")}), 404
    _invalidate_clients(user.id)
    logger.info("📱 Kindle connected for user %s as device %s", user.id, creds["device_name"])
    return web.jsonify({"ok": True, "device_name": creds["device_name"]})


def api_kindle_disconnect() -> object:
    """Forget the current user's Kindle device credentials."""
    web = _web_server()
    user, refusal = _signed_in_user()
    if refusal:
        return refusal
    with _pending_lock:
        _pending.pop(user.id, None)
        _registering.pop(user.id, None)
        web.database_service.set_user_credentials(user.id, {key: "" for key in KINDLE_CREDENTIAL_KEYS})
    _invalidate_clients(user.id)
    logger.info("📱 Kindle disconnected for user %s", user.id)
    return web.jsonify({"ok": True})
