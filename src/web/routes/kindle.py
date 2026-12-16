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
from src.services import kindle_discovery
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
    app.add_url_rule('/api/kindle/discover', 'api_kindle_discover', api_kindle_discover, methods=['POST'])
    app.add_url_rule('/api/kindle/links', 'api_kindle_links', api_kindle_links, methods=['GET'])
    app.add_url_rule('/api/kindle/links/<doc_id>/<action>', 'api_kindle_link_action', api_kindle_link_action, methods=['POST'])
    app.add_url_rule('/api/kindle/send/<abs_id>', 'api_kindle_send', api_kindle_send, methods=['POST'])
    app.add_url_rule('/api/kindle/send-missing', 'api_kindle_send_missing_preview', api_kindle_send_missing_preview,
                     methods=['GET'])
    app.add_url_rule('/api/kindle/send-missing', 'api_kindle_send_missing', api_kindle_send_missing, methods=['POST'])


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
    if not kindle_client.AMAZON_ACCESS_ENABLED:
        return _web_server().jsonify({"ok": False, "message": _(kindle_client.DISABLED_MESSAGE)}), 403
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
        previous_serial = (web.database_service.get_user_credentials(user.id) or {}).get("KINDLE_DEVICE_SERIAL")
        saved = web.database_service.set_user_credentials(user.id, {
            "KINDLE_ADP_TOKEN": creds["adp_token"],
            "KINDLE_DEVICE_KEY": creds["device_private_key"],
            "KINDLE_DEVICE_SERIAL": creds["device_serial"],
            "KINDLE_DEVICE_NAME": creds["device_name"],
            "KINDLE_ENABLED": "true",
        })
    if not saved:
        return web.jsonify({"ok": False, "message": _("Your account no longer exists")}), 404
    if previous_serial and previous_serial != creds["device_serial"]:
        kindle_discovery.forget_device(web.database_service, user.id, previous_serial)
    # The new device starts with no links or send records: books sent before must not be sent again.
    kindle_discovery.restart_send_on_match(web.database_service, user.id)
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
        serial = (web.database_service.get_user_credentials(user.id) or {}).get("KINDLE_DEVICE_SERIAL")
        web.database_service.set_user_credentials(user.id, {key: "" for key in KINDLE_CREDENTIAL_KEYS})
    kindle_discovery.forget_device(web.database_service, user.id, serial)
    _invalidate_clients(user.id)
    logger.info("📱 Kindle disconnected for user %s", user.id)
    return web.jsonify({"ok": True})


def api_kindle_discover() -> object:
    """Start finding which of the reader's Kindle documents are which books (in the background)."""
    web = _web_server()
    user, refusal = _signed_in_user()
    if refusal:
        return refusal
    if kindle_discovery.connected_device(web.database_service, user.id) is None:
        return web.jsonify({"ok": False, "message": _("Connect a Kindle and switch it on first")}), 400
    # Reserved before replying, so the page's first poll already sees the run.
    if not kindle_discovery.reserve(user.id):
        return web.jsonify({"ok": True, "running": True}), 202
    try:
        web._spawn_user_background(kindle_discovery.discover, web.database_service, web.container.ebook_parser(),
                                   user.id, True, label="kindle discovery")
    except Exception:
        kindle_discovery.release(user.id)
        raise
    return web.jsonify({"ok": True, "running": True}), 202


def api_kindle_links() -> object:
    """The reader's Kindle documents found so far, with the book each is paired with."""
    web = _web_server()
    user, refusal = _signed_in_user()
    if refusal:
        return refusal
    device = kindle_discovery.connected_device(web.database_service, user.id)
    links = [{key: link[key] for key in ("doc_id", "status", "title", "author", "abs_id")}
             | {"book_title": link["book_title"] or link["abs_id"]}
             for link in (web.database_service.get_kindle_links(user.id, device["device_serial"]) if device else [])]
    return web.jsonify({"ok": True, "connected": device is not None, "links": links,
                        **kindle_discovery.discovery_state(user.id)})


def api_kindle_link_action(doc_id: str, action: str) -> object:
    """Confirm (``confirm``) or reject (``dismiss``) the book paired with one Kindle document."""
    web = _web_server()
    user, refusal = _signed_in_user()
    if refusal:
        return refusal
    status = {"confirm": "linked", "dismiss": "dismissed"}.get(action)
    device = kindle_discovery.connected_device(web.database_service, user.id)
    saved = (web.database_service.update_kindle_link_status(user.id, doc_id, device["device_serial"], status)
             if status and device else None)
    if saved is None:
        return web.jsonify({"ok": False, "message": _("That Kindle document is not paired with a book")}), 404
    if status == "linked" and saved["status"] != "linked":
        return web.jsonify({"ok": False, "message": _("That book already syncs with another Kindle document"),
                            "status": saved["status"]}), 409
    if saved["status"] == "linked":
        kindle_discovery.mark_on_kindle(user.id, device["device_serial"], saved["abs_id"], doc_id)
    elif saved["status"] == "dismissed":
        kindle_discovery.forget_found(user.id, device["device_serial"], saved["abs_id"], doc_id)
    logger.info("📱 Kindle document %s %s by user %s", doc_id, saved["status"], user.id)
    return web.jsonify({"ok": True, "status": saved["status"]})


def api_kindle_send(abs_id: str) -> object:
    """Send the book's EPUB to the reader's Kindle library and link the new document to the book."""
    web = _web_server()
    user, refusal = _signed_in_user()
    if refusal:
        return refusal
    # The link needs the reader's own claim, admins included: check before anything reaches Amazon.
    if not web.database_service.is_user_linked(user.id, abs_id):
        return web._forbidden_book_response(json_response=True)
    payload = web.request.get_json(silent=True)
    retry = isinstance(payload, dict) and payload.get("retry_uncertain") is True
    result = kindle_discovery.send_book(web.database_service, web.container.ebook_parser(), user.id, abs_id,
                                        retry_uncertain=retry)
    if result["status"] == "sent":
        return web.jsonify({"ok": True, "doc_id": result["doc_id"],
                            "message": _("Sent. BookBridge sets your place in it once Amazon has prepared it")})
    if result["status"] == "failed" and result.get("reason") == "auth":
        result["status"] = "reconnect"
    if result["status"] == "failed" and result.get("reason") == "throttled":
        result["status"] = "throttled"
    code, message = {
        "not_connected": (400, _("Connect a Kindle and switch it on first")),
        "not_found": (404, _("Book not found")),
        "not_claimed": (403, _("Add this book to your library first")),
        "already_linked": (409, _("This book already syncs with a Kindle document")),
        "suggested": (409, _("There is already a matching Kindle document. Review it under Integrations")),
        "no_epub": (400, _("This book has no EPUB file to send")),
        "too_large": (400, _("This book is larger than Amazon's 200 MB Send to Kindle limit")),
        "running": (409, _("This book is already being sent")),
        "uncertain": (409, _("Amazon may already have this book. Check your Kindle library and use Find my Kindle "
                             "books under Integrations before sending it again")),
        "not_linked": (409, _("Sent to your Kindle, but not linked yet. Try again to link the existing document")),
        "reconnect": (502, _("Amazon refused the Kindle sign-in. Reconnect your Kindle under Integrations")),
        "throttled": (429, _("Amazon is limiting Kindle requests. Try again later")),
        "failed": (502, _("Amazon did not accept the book. Try again later")),
    }[result["status"]]
    return web.jsonify({"ok": False, "status": result["status"], "message": message,
                        "can_retry": result.get("can_retry", False)}), code


def api_kindle_send_missing_preview() -> object:
    """The reader's books "Send my books to Kindle" would send, and the current or last run."""
    web = _web_server()
    user, refusal = _signed_in_user()
    if refusal:
        return refusal
    state = kindle_discovery.send_missing_state(user.id)
    if web.request.args.get("books") == "0":  # progress polling: no book list
        return web.jsonify({"ok": True, **state})
    connected = kindle_discovery.connected_device(web.database_service, user.id) is not None
    books = [{"abs_id": book.abs_id, "title": book.abs_title or book.abs_id}
             for book in kindle_discovery.missing_books(web.database_service, user.id)]
    return web.jsonify({"ok": True, "connected": connected, "books": books, "count": len(books),
                        "limit": kindle_discovery.SEND_BACKFILL_LIMIT, **state})


def api_kindle_send_missing() -> object:
    """Start sending the reader's books that are not on the Kindle yet (in the background)."""
    web = _web_server()
    user, refusal = _signed_in_user()
    if refusal:
        return refusal
    device = kindle_discovery.connected_device(web.database_service, user.id)
    if device is None:
        return web.jsonify({"ok": False, "message": _("Connect a Kindle and switch it on first")}), 400
    # Books already on the Kindle are paired by discovery (of this Kindle connection) first, so they are not sent twice.
    discovery = kindle_discovery.discovery_state(user.id, device["device_serial"])
    found = discovery["result"] or {}
    if discovery["running"] or found.get("status") != "done":
        return web.jsonify({"ok": False, "message": _("Run Find my Kindle books first")}), 409
    if found.get("skipped"):
        return web.jsonify({"ok": False, "message": _("Some Kindle documents could not be checked yet. Run Find my "
                                                      "Kindle books again first")}), 409
    # Only the books the reader was shown and confirmed.
    abs_ids = (web.request.get_json(silent=True) or {}).get("abs_ids")
    if (not isinstance(abs_ids, list) or not abs_ids or len(abs_ids) > kindle_discovery.SEND_BACKFILL_LIMIT
            or not all(isinstance(abs_id, str) for abs_id in abs_ids)):
        return web.jsonify({"ok": False, "message": _("Reload the page and choose the books to send again")}), 400
    if not kindle_discovery.reserve_send(user.id):
        if kindle_discovery.send_missing_state(user.id)["running"]:
            return web.jsonify({"ok": True, "running": True}), 202
        return web.jsonify({"ok": False, "message": _("BookBridge is sending your new matches to the Kindle. "
                                                      "Try again in a few minutes")}), 409
    try:
        web._spawn_user_background(kindle_discovery.send_missing, web.database_service, web.container.ebook_parser(),
                                   user.id, None, kindle_discovery.SEND_BACKFILL_LIMIT, True,
                                   kindle_discovery.BACKFILL, abs_ids, label="kindle send missing")
    except Exception:
        kindle_discovery.release_send(user.id)
        raise
    return web.jsonify({"ok": True, "running": True}), 202
