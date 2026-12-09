"""Amazon Kindle cloud client for Send-to-Kindle documents (type PDOC).

BookBridge registers as one more Kindle app (legacy "Kindle for iOS") on the
reader's Amazon account and uses the same signed endpoints the apps use: the
library listing, the per-document sidecar (reading positions) and the content
download. A PDOC position is a byte offset into the document's decoded MOBI HTML.

Every rule below fails silently on Amazon's side (HTTP 200, nothing stored), so
the request bytes are pinned by tests: the signature input, the write body, the
write URL without ``key=`` and the timestamp formats.
"""

import base64
import copy
import hashlib
import json
import logging
import os
import re
import secrets
import tempfile
import threading
import time
import urllib.parse
from datetime import datetime, timezone
from typing import BinaryIO, Callable, Optional
from xml.etree import ElementTree
from xml.sax.saxutils import escape

import requests
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from src.utils.mobi_text import mobi_html

logger = logging.getLogger(__name__)

# shortcut: amazon.com accounts only (assoc handle + hosts); add a domain map when another store is needed.
DOMAIN = "amazon.com"
DEVICE_TYPE = "AGZZ1ST63LKBW"  # legacy Kindle for iOS: PDOCs download as plain MOBI
APP_NAME = "Kindle for iOS"
APP_VERSION = "6.38.0.100"
SOFTWARE_VERSION = "1184366692"
DEFAULT_DEVICE_NAME = "BookBridge"
USER_AGENT = "okhttp/3.12.1"
TODO_URL = "https://todo-ta-g7g.amazon.com"
CDE_URL = "https://cde-ta-g7g.amazon.com"
SEND_URL = "https://kd.amazon.com"
MIN_LISTING_INTERVAL = 300
# Amazon's Send to Kindle size limit.
MAX_SEND_BYTES = 200 * 1024 * 1024
# The Send to Kindle service expects a desktop Send to Kindle app's client description.
_SEND_CLIENT_INFO = {"appName": "ShellExtension", "appVersion": "1.1.1.253",
                     "os": "MacOSX_10.14.6_x64", "osArchitecture": "x64"}
_SEND_ID = re.compile(r"[0-9A-Za-z]{10,64}")
# Verified Send to Kindle upload origin for the supported amazon.com workflow.
_STORAGE_HOST = "zme-caps.amazon.com"

_REQUEST_TIMEOUT = 30
_DOWNLOAD_TIMEOUT = 120

_listing_lock = threading.Lock()
_next_listing_at: dict = {}
_recent_listing: dict = {}


class KindleError(Exception):
    """Base class for Kindle cloud errors."""


class KindleAuthError(KindleError):
    """Sign-in or device registration failed."""


class KindleDocumentNotFound(KindleError):
    """Amazon no longer knows the document id."""


class KindleSendRefused(KindleError):
    """Send to Kindle answered with a non-zero status: the request was not carried out."""


class KindleSendUncertain(KindleError):
    """The final Send to Kindle call may have reached Amazon: the book may be in the library."""


class KindleRateLimited(KindleError):
    """The library listing is cooling down (Amazon's minimum interval or its own throttling)."""

    def __init__(self, retry_after: float) -> None:
        super().__init__(f"Kindle library listing allowed again in {int(retry_after)}s")
        self.retry_after = retry_after


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def build_login() -> tuple[str, dict]:
    """Return the Amazon sign-in URL and the PKCE state to keep until ``register``."""
    serial = secrets.token_hex(16)
    verifier = _b64url(secrets.token_bytes(32))
    challenge = _b64url(hashlib.sha256(verifier.encode()).digest())
    client_id = f"{serial}#{DEVICE_TYPE}".encode().hex()
    params = [
        ("openid.ns", "http://specs.openid.net/auth/2.0"),
        ("openid.mode", "checkid_setup"),
        ("openid.claimed_id", "http://specs.openid.net/auth/2.0/identifier_select"),
        ("openid.identity", "http://specs.openid.net/auth/2.0/identifier_select"),
        ("openid.assoc_handle", "amzn_device_us"),
        ("openid.return_to", f"https://www.{DOMAIN}/ap/maplanding"),
        ("openid.pape.max_auth_age", "0"),
        ("openid.ns.oa2", "http://www.amazon.com/ap/ext/oauth/2"),
        ("openid.oa2.response_type", "code"),
        ("openid.oa2.code_challenge_method", "S256"),
        ("openid.oa2.code_challenge", challenge),
        ("openid.oa2.client_id", "device:" + client_id),
        ("openid.oa2.scope", "device_auth_access"),
        ("openid.ns.pape", "http://specs.openid.net/extensions/pape/1.0"),
        ("accountStatusPolicy", "P1"),
        ("pageId", "amzn_device_common_dark"),
        ("language", "en_US"),
    ]
    url = f"https://www.{DOMAIN}/ap/signin?" + urllib.parse.urlencode(params)
    return url, {"serial": serial, "verifier": verifier, "client_id": client_id}


def register(pasted_url: str, login_state: dict, device_name: str = DEFAULT_DEVICE_NAME,
             session: Optional[requests.Session] = None) -> dict:
    """Register a device from the pasted ``/ap/maplanding`` address; return its credentials.

    Error messages are fixed text: nothing from the pasted address or Amazon's reply.
    """
    code = _authorization_code(pasted_url)
    body = {
        "requested_token_type": ["bearer", "mac_dms", "website_cookies", "store_authentication_cookie"],
        "cookies": {"website_cookies": [], "domain": "." + DOMAIN},
        "registration_data": {
            "domain": "Device", "app_version": APP_VERSION, "device_type": DEVICE_TYPE,
            "device_name": device_name, "os_version": "17.0", "device_serial": login_state["serial"],
            "device_model": "iPhone", "app_name": APP_NAME, "software_version": SOFTWARE_VERSION,
        },
        "auth_data": {
            "client_id": login_state["client_id"], "authorization_code": code,
            "code_verifier": login_state["verifier"], "code_algorithm": "SHA-256",
            "client_domain": "DeviceLegacy",
        },
        "requested_extensions": ["device_info", "customer_info"],
    }
    try:
        # no redirects: the body carries the auth code and PKCE verifier
        r = (session or requests).post(f"https://api.{DOMAIN}/auth/register", json=body, timeout=_REQUEST_TIMEOUT,
                                       allow_redirects=False, headers={
            "Accept-Language": "en-US",
            "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15",
        })
    except requests.RequestException as exc:
        raise KindleAuthError(f"Kindle registration request failed ({type(exc).__name__})") from None
    try:
        resp = _dict(_dict(r.json()).get("response"))
    except ValueError:
        resp = {}
    success = _dict(resp.get("success"))
    mac_dms = _dict(_dict(success.get("tokens")).get("mac_dms"))
    token, key = mac_dms.get("adp_token"), mac_dms.get("device_private_key")
    if r.status_code != 200 or not (isinstance(token, str) and token) or not (isinstance(key, str) and key):
        raise KindleAuthError(f"Amazon refused the device registration (HTTP {r.status_code})")
    name = _dict(_dict(success.get("extensions")).get("device_info")).get("device_name")
    return {
        "adp_token": token,
        "device_private_key": key,
        "device_serial": login_state["serial"],
        "device_type": DEVICE_TYPE,
        "device_name": name.strip()[:100] if isinstance(name, str) and name.strip() else device_name,
    }


def _dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def _authorization_code(pasted_url) -> str:
    """The one authorization code in an ``https://www.amazon.com/ap/maplanding`` address."""
    refusal = "Paste the full address Amazon showed after you signed in (it starts with https://www.amazon.com/ap/maplanding)"
    if not isinstance(pasted_url, str) or len(pasted_url) > 8192:
        raise KindleAuthError(refusal)
    try:
        parts = urllib.parse.urlsplit(pasted_url.strip())
        host = parts.hostname
    except ValueError:
        raise KindleAuthError(refusal) from None
    if parts.scheme != "https" or host != f"www.{DOMAIN}" or parts.path != "/ap/maplanding":
        raise KindleAuthError(refusal)
    codes = urllib.parse.parse_qs(parts.query).get("openid.oa2.authorization_code") or []
    if len(codes) != 1 or not codes[0]:
        raise KindleAuthError("The pasted address has no authorization code")
    return codes[0]


def _load_private_key(raw: str) -> rsa.RSAPrivateKey:
    try:
        raw = raw.strip()
        if raw.startswith("-----BEGIN"):
            key = serialization.load_pem_private_key(raw.encode(), None)
        else:
            key = serialization.load_der_private_key(base64.b64decode(raw), None)
    except (ValueError, TypeError, AttributeError):
        key = None
    if not isinstance(key, rsa.RSAPrivateKey):
        raise KindleAuthError("Stored Kindle device key is not a usable RSA key")
    return key


def sign_headers(method: str, path_and_query: str, body: bytes, adp_token: str, private_key: rsa.RSAPrivateKey,
                 now: Optional[datetime] = None) -> dict:
    """Headers that sign ``METHOD\\npath?query\\nDATE\\nBODY\\nadp_token`` with RSA SHA-256."""
    date = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    message = b"\n".join([method.encode(), path_and_query.encode(), date.encode(), body, adp_token.encode()])
    signature = private_key.sign(message, padding.PKCS1v15(), hashes.SHA256())
    return {
        "x-adp-token": adp_token,
        "x-adp-alg": "SHA256withRSA:1.0",
        "x-adp-signature": base64.b64encode(signature).decode() + ":" + date,
        "User-Agent": USER_AGENT,
    }


def _is_storage_url(url: object) -> bool:
    """An https upload address on the verified Send to Kindle storage host."""
    if not isinstance(url, str):
        return False
    try:
        parts = urllib.parse.urlsplit(url)
        port = parts.port
    except ValueError:
        return False
    host = (parts.hostname or "").lower()
    if (parts.scheme != "https" or port not in (None, 443) or parts.username or parts.password
            or host != _STORAGE_HOST):
        logger.warning("📱 Send to Kindle offered an upload address on an unexpected host; not uploading")
        return False
    return True


def send_digest_header(method: str, path: str, body: bytes, adp_token: str, private_key: rsa.RSAPrivateKey,
                       now: Optional[datetime] = None) -> str:
    """``X-ADP-Request-Digest`` for the Send to Kindle service: ``base64(signature):DATE``.

    Same message as :func:`sign_headers`, but the signature is PKCS#1 v1.5 over the
    bare SHA-256 digest (no DigestInfo), which ``cryptography`` does not offer.
    """
    date = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    digest = hashlib.sha256(b"\n".join([method.encode(), path.encode(), date.encode(), body, adp_token.encode()])).digest()
    numbers = private_key.private_numbers()
    modulus = numbers.public_numbers.n
    size = (modulus.bit_length() + 7) // 8
    block = b"\x00\x01" + b"\xff" * (size - 3 - len(digest)) + b"\x00" + digest
    signature = pow(int.from_bytes(block, "big"), numbers.d, modulus).to_bytes(size, "big")
    return base64.b64encode(signature).decode() + ":" + date


def last_read_body(doc_id: str, guid: str, pos: int, now: Optional[datetime] = None) -> bytes:
    """The exact sidecar write body: no prolog, no whitespace, local time with a colon-less offset."""
    when = now if now is not None and now.tzinfo is not None else (now or datetime.now()).astimezone()
    stamp = when.strftime("%Y-%m-%dT%H:%M:%S%z")
    q = lambda v: escape(str(v), {'"': "&quot;"})
    return (f'<annotations version="1.0" timestamp="{q(stamp)}">'
            f'<book key="{q(doc_id)}" type="PDOC" guid="{q(guid)}">'
            f'<last_read begin="{pos}" pos="{pos}" timestamp="{q(stamp)}"/></book></annotations>').encode()


# (element, action, first byte, inclusive last byte, note text)
AnnotationWrite = tuple[str, str, int, int, Optional[str]]


def annotation_write_body(doc_id: str, guid: str, writes: list[AnnotationWrite],
                          now: Optional[datetime] = None) -> bytes:
    """Build a compact PDOC highlight/note create or delete request.

    A note delete must carry its exact current text; an empty note is not a
    supported operation. Never emit a colour or a modify action.
    """
    if not doc_id or not guid or not writes:
        raise ValueError("Kindle annotation write requires a document, guid and operation")
    when = now if now is not None and now.tzinfo is not None else (now or datetime.now()).astimezone()
    stamp = when.strftime("%Y-%m-%dT%H:%M:%S%z")
    def q(value: str) -> str:
        return escape(value, {'"': "&quot;", "\t": "&#9;", "\n": "&#10;", "\r": "&#13;"})

    children = []
    for kind, action, begin, end, note in writes:
        if (kind not in {"highlight", "note"} or action not in {"create", "delete"}
                or type(begin) is not int or type(end) is not int or not 0 <= begin <= end):
            raise ValueError("Invalid Kindle annotation operation")
        head = f'<{kind} action="{action}" begin="{begin}" end="{end}" timestamp="{stamp}"'
        if kind == "highlight":
            if note is not None:
                raise ValueError("Kindle highlights cannot contain note text")
            children.append(head + "/>")
        else:
            if not isinstance(note, str) or not note:
                raise ValueError("Kindle note writes require text")
            if re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]", note):
                raise ValueError("Kindle note contains invalid XML characters")
            children.append(head + ">" + escape(note, {"\r": "&#13;"}) + "</note>")
    return (f'<annotations version="1.0" timestamp="{stamp}">'
            f'<book key="{q(doc_id)}" type="PDOC" guid="{q(guid)}">'
            + "".join(children) + "</book></annotations>").encode("utf-8")


def _local_tag(element) -> str:
    return element.tag.rsplit("}", 1)[-1]


def _int_or_none(raw) -> Optional[int]:
    """Whole numbers only (an int or digit string); booleans and fractions are not positions."""
    if isinstance(raw, bool) or (isinstance(raw, float) and not raw.is_integer()):
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


class KindleClient:
    """Signed calls for one registered device (credentials: ``adp_token``, ``device_private_key``)."""

    def __init__(self, credentials: dict, session: Optional[requests.Session] = None) -> None:
        token = str(credentials.get("adp_token") or "")
        if not token or not token.isprintable() or any(ch.isspace() for ch in token):
            raise KindleAuthError("Stored Kindle device token is malformed")
        self._adp_token = token
        self._key = _load_private_key(str(credentials.get("device_private_key") or ""))
        self.session = session or requests.Session()
        # The upload goes to Amazon's storage: no cookies from the account calls, no proxy/.netrc
        # credentials. An injected session is a test transport and serves both.
        self._storage_session = session
        if self._storage_session is None:
            self._storage_session = requests.Session()
            self._storage_session.trust_env = False

    def _signed(self, method: str, base: str, path_and_query: str, body: bytes = b"",
                content_type: Optional[str] = None, timeout: int = _REQUEST_TIMEOUT,
                doc_id: Optional[str] = None) -> requests.Response:
        """Send a signed request; raise a Kindle error (never carrying request data) unless it is 2xx."""
        headers = sign_headers(method, path_and_query, body, self._adp_token, self._key)
        if content_type:
            headers["Content-Type"] = content_type
        return self._request(method, base + path_and_query, body or None, headers, timeout, doc_id)

    def _request(self, method: str, url: str, data, headers: dict, timeout: int,
                 doc_id: Optional[str] = None, storage: bool = False) -> requests.Response:
        """Send one request; raise a Kindle error (never carrying request data) unless it is 2xx.

        ``storage`` marks the unsigned upload to Amazon's file storage: there a 401/403
        means an expired or refused upload slot, not a Kindle sign-in problem.
        """
        session = self._storage_session if storage else self.session
        try:
            # no redirects: signed headers or the reader's file must never follow a request to another host
            r = session.request(method, url, data=data, headers=headers, timeout=timeout, allow_redirects=False)
        except requests.RequestException as exc:
            raise KindleError(f"Kindle request failed ({type(exc).__name__})") from None
        if storage and not 200 <= r.status_code < 300:
            raise KindleError(f"Amazon's upload storage refused the file (HTTP {r.status_code})")
        if r.status_code == 404 and doc_id:
            raise KindleDocumentNotFound(doc_id)
        if r.status_code in (429, 503) and "Retry-After" in (r.headers or {}):
            raise KindleRateLimited(_int_or_none(r.headers.get("Retry-After")) or MIN_LISTING_INTERVAL)
        if r.status_code == 429:
            raise KindleRateLimited(MIN_LISTING_INTERVAL)
        if r.status_code in (401, 403):
            raise KindleAuthError(f"Amazon refused the Kindle device sign-in (HTTP {r.status_code})")
        if not 200 <= r.status_code < 300:
            raise KindleError(f"Amazon returned HTTP {r.status_code}")
        return r

    def _listing_key(self) -> str:
        return hashlib.sha256(self._adp_token.encode()).hexdigest()[:16]

    def list_documents(self, allow_recent: bool = False) -> dict:
        """Send-to-Kindle documents: ``{"documents": [...], "complete": bool}``.

        Each document has ``doc_id``, ``title``, ``authors``, ``content_size``.
        ``complete`` is False when Amazon reports more pages (paging is not known)
        or does not say, so callers must not treat a missing document as deleted.
        A reply that is not a ``<response>`` listing raises ``KindleError``. Amazon allows one
        listing per ``min_sync_metadata_request_interval`` (300 s); an earlier call,
        or Amazon's own throttling, raises ``KindleRateLimited``; with ``allow_recent``
        a listing this device fetched less than 300 s ago is returned instead, when there is one.
        """
        key = self._listing_key()
        with _listing_lock:
            now = time.monotonic()
            wait = _next_listing_at.get(key, 0.0) - now
            if wait > 0:
                fetched_at, recent = _recent_listing.get(key, (None, None))
                if allow_recent and fetched_at is not None and now - fetched_at < MIN_LISTING_INTERVAL:
                    return copy.deepcopy(recent)
                raise KindleRateLimited(wait)
            _next_listing_at[key] = time.monotonic() + MIN_LISTING_INTERVAL
        try:
            r = self._signed("GET", TODO_URL, "/FionaTodoListProxy/syncMetaData?type=EBOK")
        except KindleRateLimited as exc:
            with _listing_lock:
                _next_listing_at[key] = time.monotonic() + max(exc.retry_after, MIN_LISTING_INTERVAL)
            raise
        try:
            root = ElementTree.fromstring(r.content)
        except ElementTree.ParseError:
            raise KindleError("Amazon's Kindle library listing could not be read") from None
        if _local_tag(root) != "response":
            raise KindleError("Amazon's Kindle library listing could not be read")
        docs, interval, has_more = [], None, None
        for el in root.iter():
            tag = _local_tag(el)
            if tag == "min_sync_metadata_request_interval":
                interval = _int_or_none(el.text)
            elif tag == "has_more":
                has_more = {"true": True, "false": False}.get((el.text or "").strip().lower())
            elif tag == "meta_data":
                fields = {_local_tag(child): child for child in el}
                if (fields.get("cde_contenttype") is None or fields["cde_contenttype"].text != "PDOC"
                        or fields.get("ASIN") is None):
                    continue
                authors = fields.get("authors")
                docs.append({
                    "doc_id": (fields["ASIN"].text or "").strip(),
                    "title": (fields["title"].text or "").strip() if fields.get("title") is not None else "",
                    "authors": [(a.text or "").strip() for a in (authors if authors is not None else []) if a.text],
                    "content_size": _int_or_none(fields["content_size"].text) if fields.get("content_size") is not None else None,
                })
        if interval and interval > MIN_LISTING_INTERVAL:
            with _listing_lock:
                _next_listing_at[key] = time.monotonic() + interval
        if has_more is not False:
            logger.info("📚 Kindle library listing reports more pages; only the first page was read (%d documents)", len(docs))
        listing = {"documents": docs, "complete": has_more is False}
        with _listing_lock:
            now = time.monotonic()
            for stale in [k for k, (fetched_at, _l) in _recent_listing.items() if now - fetched_at >= MIN_LISTING_INTERVAL]:
                del _recent_listing[stale]
            for stale in [k for k, until in _next_listing_at.items() if until <= now]:
                del _next_listing_at[stale]
            _recent_listing[key] = (now, copy.deepcopy(listing))
        return listing

    def get_account_change_counter(self, doc_id: str) -> Optional[int]:
        """Read the account-wide change counter from one linked PDOC sidecar."""
        path = f"/FionaCDEServiceEngine/sidecar?type=PDOC&key={urllib.parse.quote(doc_id, safe='')}"
        response = self._signed("GET", CDE_URL, path, doc_id=doc_id)
        if not response.content.strip():
            return None
        try:
            body = response.json()
            payload = body.get("payload") if isinstance(body, dict) else None
            token = payload.get("syncToken") if isinstance(payload, dict) else None
            if not isinstance(token, str) or not token:
                return None
            decoded = base64.b64decode(token + "=" * (-len(token) % 4), validate=True).decode()
            prefix, sep, counter = decoded.rpartition("~~")
            if not prefix or not sep or not re.fullmatch(r"[0-9]+", counter):
                return None
            return int(counter)
        except (ValueError, UnicodeError):
            return None

    def get_position(self, doc_id: str) -> Optional[dict]:
        """Positions of one document: ``guid``, ``most_recent``, ``furthest`` (MOBI byte offsets).

        No timestamp: each record's ``creationTime`` is fixed when the record is
        created and does not move when its location changes. Returns None when the
        document was never opened (empty body); raises ``KindleDocumentNotFound``
        when Amazon no longer knows the id.
        """
        r = self._signed("GET", CDE_URL, f"/FionaCDEServiceEngine/sidecar?type=PDOC&key={urllib.parse.quote(doc_id, safe='')}",
                         doc_id=doc_id)
        if not r.content.strip():
            return None
        try:
            body = r.json()
        except ValueError:
            raise KindleError(f"Kindle position of {doc_id} is not JSON") from None
        payload = body.get("payload") if isinstance(body, dict) else None
        records = payload.get("records") if isinstance(payload, dict) else None
        if not isinstance(payload, dict) or not isinstance(records or [], list):
            raise KindleError(f"Kindle position of {doc_id} has an unexpected shape")
        records = {rec.get("type"): rec for rec in records or [] if isinstance(rec, dict)}
        most_recent = records.get("kindle.most_recent_read") or {}
        furthest = records.get("kindle.lpr") or {}
        guid = payload.get("guid")
        return {
            "guid": guid if isinstance(guid, str) and guid else None,
            "most_recent": _int_or_none(most_recent.get("location")),
            "furthest": _int_or_none(furthest.get("location")),
        }

    def get_annotation_records(self, doc_id: str) -> Optional[dict]:
        """Read the complete PDOC sidecar without collapsing repeated record types.

        An unopened document returns None, never an empty annotation snapshot.
        Reject malformed snapshots so a caller cannot mistake them for deletions.
        """
        path = f"/FionaCDEServiceEngine/sidecar?type=PDOC&key={urllib.parse.quote(doc_id, safe='')}"
        response = self._signed("GET", CDE_URL, path, doc_id=doc_id)
        if not response.content.strip():
            return None
        try:
            body = response.json()
        except ValueError:
            raise KindleError(f"Kindle annotations of {doc_id} are not JSON") from None
        payload = body.get("payload") if isinstance(body, dict) else None
        records = payload.get("records") if isinstance(payload, dict) else None
        if (not isinstance(records, list) or any(
            not isinstance(record, dict) or not isinstance(record.get("type"), str) for record in records
        ) or payload.get("type", "PDOC") != "PDOC" or payload.get("key", doc_id) != doc_id):
            raise KindleError(f"Kindle annotations of {doc_id} have an unexpected shape")
        guid = payload.get("guid")
        return {"guid": guid if isinstance(guid, str) and guid else None, "records": records}

    def write_annotations(self, doc_id: str, guid: str, writes: list[AnnotationWrite]) -> None:
        """Submit one annotation operation; only a later sidecar read confirms it."""
        self._signed("POST", CDE_URL, "/FionaCDEServiceEngine/sidecar?type=PDOC",
                     annotation_write_body(doc_id, guid, writes), content_type="application/xml")

    def _send_post(self, path: str, payload: dict) -> dict:
        """One Send to Kindle service call; its JSON reply, which must report ``statusCode`` 0."""
        body = json.dumps({"clientInfo": _SEND_CLIENT_INFO, **payload}, indent=4).encode()
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Accept-Language": "en-US,*",
            "User-Agent": "Mozilla/5.0",
            "X-ADP-Authentication-Token": self._adp_token,
            "X-ADP-Request-Digest": send_digest_header("POST", path, body, self._adp_token, self._key),
        }
        r = self._request("POST", SEND_URL + path, body, headers, _REQUEST_TIMEOUT)
        try:
            reply = r.json()
        except ValueError:
            raise KindleError("Send to Kindle reply is not JSON") from None
        status = reply.get("statusCode") if isinstance(reply, dict) else None
        if type(status) is not int:
            raise KindleError("Send to Kindle reply has no status")
        if status != 0:
            raise KindleSendRefused(f"Send to Kindle refused the request (status {status})")
        return reply

    def send_document(self, fh: BinaryIO, size: int, title: str, author: str, file_format: str = "epub",
                      before_send: Optional[Callable[[], bool]] = None) -> str:
        """Add an open file of ``size`` bytes to the reader's Kindle library; return its document id.

        ``before_send`` is asked right before the final call; False cancels the send
        (``KindleError``) with nothing added. A failure of that final call that may still
        have reached Amazon raises ``KindleSendUncertain``. The id is the one sidecar and
        download calls use, but Amazon answers 404 for it until it has converted the file
        (minutes), and it has no position until the first open.
        """
        if type(size) is not int or size < 0:
            raise KindleError("The ebook file size is invalid")
        if size > MAX_SEND_BYTES:
            raise KindleError(f"The file is larger than Amazon's {MAX_SEND_BYTES // (1024 * 1024)} MB Send to Kindle limit")
        slot = self._send_post("/import/upload-url", {"fileSize": size})
        upload_url, token = slot.get("uploadUrl"), slot.get("stkToken")
        if not isinstance(token, str) or not token or not _is_storage_url(upload_url):
            raise KindleError("Send to Kindle gave no usable upload address")
        fh.seek(0)
        if os.fstat(fh.fileno()).st_size != size:
            raise KindleError("The ebook file changed while it was being sent")
        self._request("PUT", upload_url, fh, {"Content-Length": str(size)}, _DOWNLOAD_TIMEOUT, storage=True)
        if before_send is not None and not before_send():
            raise KindleError("The book or the Kindle connection changed while sending; nothing was sent")
        try:
            sent = self._send_post("/import/kindle-doc/send-to-kindle", {
                "archive": True,
                "fileSize": size,
                "forceConvert": False,
                "shouldExtractWebContent": False,
                "stkToken": token,
                "targetDevices": [],
                "documentMetadata": {"author": author, "title": title, "inputFormat": file_format, "crc32": 0},
            })
        except (KindleAuthError, KindleRateLimited, KindleSendRefused):
            raise
        except KindleError as e:
            raise KindleSendUncertain(f"Amazon's answer to the send was lost ({e})") from None
        doc_id = sent.get("sku")
        if not isinstance(doc_id, str) or not _SEND_ID.fullmatch(doc_id):
            raise KindleSendUncertain("Send to Kindle returned no document id")
        return doc_id

    def download(self, doc_id: str, dest: str) -> str:
        """Download the document's MOBI to ``dest``; return ``dest``.

        The file replaces ``dest`` only if it decodes, through a unique temporary
        file, so an error page or a concurrent download never leaves a broken copy.
        """
        r = self._signed("GET", CDE_URL, f"/FionaCDEServiceEngine/FSDownloadContent?type=PDOC&key={urllib.parse.quote(doc_id, safe='')}",
                         timeout=_DOWNLOAD_TIMEOUT, doc_id=doc_id)
        try:
            mobi_html(r.content)
        except ValueError as exc:
            raise KindleError(f"Kindle download of {doc_id} is not a readable MOBI") from exc
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(os.path.abspath(dest)), suffix=".part")
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(r.content)
            os.replace(tmp, dest)
        except OSError:
            if os.path.exists(tmp):
                os.remove(tmp)
            raise
        return dest

    def set_position(self, doc_id: str, guid: str, pos: int) -> bool:
        """Write most-recent-read, then read it back; True only if the read-back shows ``pos``.

        A failed POST raises. False means the POST was accepted but not confirmed:
        it may still land, so callers record it as their own write either way.
        """
        if not guid:
            raise ValueError("A Kindle document needs its guid before a write (open it once on the Kindle)")
        pos = int(pos)
        if pos < 0:
            raise ValueError("A Kindle position cannot be negative")
        self._signed("POST", CDE_URL, "/FionaCDEServiceEngine/sidecar?type=PDOC",
                     last_read_body(doc_id, guid, pos), content_type="application/xml")
        try:
            after = self.get_position(doc_id) or {}
        except (KindleError, ValueError):
            logger.warning("⚠️ Kindle write not confirmed for %s: read-back failed", doc_id, exc_info=True)
            return False
        if after.get("most_recent") != pos:
            logger.warning("⚠️ Kindle write not confirmed for %s: wrote %d, read back %s", doc_id, pos, after.get("most_recent"))
            return False
        return True
