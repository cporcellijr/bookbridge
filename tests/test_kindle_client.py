import base64
import hashlib
import json
import os
import struct
import tempfile
import time
import unittest
import urllib.parse
from unittest.mock import patch
from datetime import datetime, timedelta, timezone

import requests
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from src.api import kindle_client
from src.api.kindle_client import (
    KindleAuthError,
    KindleClient,
    KindleDocumentNotFound,
    KindleError,
    KindleRateLimited,
    KindleSendUncertain,
    annotation_write_body,
    build_login,
    last_read_body,
    register,
    send_digest_header,
    sign_headers,
)
from src.utils.mobi_text import _palmdoc_decompress, char_index_at, mobi_html, plain_text_map

DOC = "184926846E504E009C3A1C33F5B6EAA5"
GUID = "CR!N1GV6Q34S92WHEDS7JPJ3GV4T2EB:D6CE39B3"
SIDECAR_PATH = f"/FionaCDEServiceEngine/sidecar?type=PDOC&key={DOC}"


class _Resp:
    def __init__(self, status_code=200, content=b"", headers=None):
        self.status_code = status_code
        self.content = content
        self.headers = headers or {}

    def json(self):
        return json.loads(self.content)


class _Session:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def request(self, method, url, data=None, headers=None, timeout=None, allow_redirects=True):
        call = {"method": method, "url": url, "data": data, "headers": headers, "allow_redirects": allow_redirects}
        if method == "PUT":
            prepared = requests.Request(method, url, data=data, headers=headers).prepare()
            call["prepared_headers"] = prepared.headers
            call["prepared_body"] = prepared.body.read()
        self.calls.append(call)
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    def post(self, url, json=None, headers=None, timeout=None, allow_redirects=True):
        self.calls.append({"method": "POST", "url": url, "json": json, "headers": headers, "allow_redirects": allow_redirects})
        return self.responses.pop(0)


class _RedirectAdapter(requests.adapters.BaseAdapter):
    """Transport for a real requests.Session: records prepared requests and answers with a redirect."""

    def __init__(self):
        super().__init__()
        self.sent = []

    def send(self, request, **kwargs):
        self.sent.append(request)
        response = requests.Response()
        response.status_code = 302
        response.headers["Location"] = "https://elsewhere.example/collect"
        response._content = b""
        response.request, response.url = request, request.url
        return response

    def close(self):
        pass


def _sidecar(*records, guid=GUID):
    return json.dumps({"md5": "x", "payload": {"key": DOC, "guid": guid, "type": "PDOC", "records": list(records)}}).encode()


def _rec(kind, location, when="2026-12-08 18:57:39.0"):
    return {"creationTime": when, "type": kind, "location": str(location), "annotationId": "a"}


class _KeyMixin:
    @classmethod
    def setUpClass(cls):
        cls.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    def _der_b64(self, fmt=serialization.PrivateFormat.TraditionalOpenSSL):
        return base64.b64encode(self.key.private_bytes(serialization.Encoding.DER, fmt, serialization.NoEncryption())).decode()

    def _client(self, responses, session=None):
        session = session if session is not None else _Session(responses)
        creds = {"adp_token": "{enc:TOKEN}", "device_private_key": self._der_b64()}
        return KindleClient(creds, session=session), session

    def _assert_signed(self, call, method, path_and_query, body):
        self.assertEqual(call["method"], method)
        self.assertIs(call["allow_redirects"], False)
        signature, date = call["headers"]["x-adp-signature"].split(":", 1)
        message = b"\n".join([method.encode(), path_and_query.encode(), date.encode(), body, b"{enc:TOKEN}"])
        self.key.public_key().verify(base64.b64decode(signature), message, padding.PKCS1v15(), hashes.SHA256())


class KindleSigningTest(_KeyMixin, unittest.TestCase):
    def test_signs_exact_message_with_pkcs1_and_pkcs8_keys(self):
        now = datetime(2026, 12, 8, 19, 0, 0, tzinfo=timezone.utc)
        body = b'<annotations version="1.0"/>'
        expected = b"POST\n/FionaCDEServiceEngine/sidecar?type=PDOC\n2026-12-08T19:00:00Z\n" + body + b"\n{enc:TOKEN}"
        for name, fmt in (("pkcs1", serialization.PrivateFormat.TraditionalOpenSSL), ("pkcs8", serialization.PrivateFormat.PKCS8)):
            with self.subTest(key=name):
                private_key = kindle_client._load_private_key(self._der_b64(fmt))
                headers = sign_headers("POST", "/FionaCDEServiceEngine/sidecar?type=PDOC", body, "{enc:TOKEN}", private_key, now=now)
                self.assertEqual(headers["x-adp-token"], "{enc:TOKEN}")
                self.assertEqual(headers["x-adp-alg"], "SHA256withRSA:1.0")
                self.assertEqual(headers["User-Agent"], "okhttp/3.12.1")
                signature, date = headers["x-adp-signature"].split(":", 1)
                self.assertEqual(date, "2026-12-08T19:00:00Z")
                self.key.public_key().verify(base64.b64decode(signature), expected, padding.PKCS1v15(), hashes.SHA256())

    def test_signing_date_is_utc_whatever_the_input_zone(self):
        private_key = kindle_client._load_private_key(self._der_b64())
        now = datetime(2026, 12, 8, 13, 0, 0, tzinfo=timezone(timedelta(hours=-6)))
        headers = sign_headers("GET", "/x", b"", "{enc:TOKEN}", private_key, now=now)
        self.assertTrue(headers["x-adp-signature"].endswith(":2026-12-08T19:00:00Z"))

    def test_real_session_sends_the_signed_bytes_and_never_follows_redirects(self):
        session = requests.Session()
        adapter = _RedirectAdapter()
        session.mount("https://", adapter)
        client, _ = self._client([], session=session)
        with self.assertRaisesRegex(KindleError, "HTTP 302"):
            client.set_position(DOC, GUID, 93792)
        self.assertEqual(len(adapter.sent), 1)
        sent = adapter.sent[0]
        self.assertEqual((sent.method, sent.url), ("POST", "https://cde-ta-g7g.amazon.com/FionaCDEServiceEngine/sidecar?type=PDOC"))
        self.assertEqual(sent.headers["Content-Type"], "application/xml")
        self._assert_signed({"method": sent.method, "allow_redirects": False, "headers": sent.headers},
                            "POST", "/FionaCDEServiceEngine/sidecar?type=PDOC", sent.body)

    def test_malformed_credentials_are_refused_without_echoing_them(self):
        for creds in ({"adp_token": "{enc:SECRET}\nX", "device_private_key": self._der_b64()},
                      {"adp_token": "{enc:SECRET}", "device_private_key": "bm90IGEga2V5"}):
            with self.subTest(creds=sorted(creds)), self.assertRaises(KindleAuthError) as ctx:
                KindleClient(creds, session=_Session([]))
            self.assertNotIn("SECRET", str(ctx.exception))

    def test_transport_errors_do_not_carry_request_data(self):
        client, _ = self._client([requests.exceptions.InvalidHeader("header value {enc:TOKEN} is invalid")])
        with self.assertRaises(KindleError) as ctx:
            client.get_position(DOC)
        self.assertNotIn("TOKEN", str(ctx.exception))
        self.assertIsNone(ctx.exception.__cause__)
        self.assertTrue(ctx.exception.__suppress_context__)


class KindleLoginTest(unittest.TestCase):
    def test_login_url_carries_pkce_challenge_and_device_client_id(self):
        url, state = build_login()
        parts = urllib.parse.urlsplit(url)
        self.assertEqual(f"{parts.scheme}://{parts.netloc}{parts.path}", "https://www.amazon.com/ap/signin")
        params = dict(urllib.parse.parse_qsl(parts.query))
        challenge = base64.urlsafe_b64encode(hashlib.sha256(state["verifier"].encode()).digest()).rstrip(b"=").decode()
        self.assertEqual(state["client_id"], f"{state['serial']}#AGZZ1ST63LKBW".encode().hex())
        self.assertEqual(params, {
            "openid.ns": "http://specs.openid.net/auth/2.0",
            "openid.mode": "checkid_setup",
            "openid.claimed_id": "http://specs.openid.net/auth/2.0/identifier_select",
            "openid.identity": "http://specs.openid.net/auth/2.0/identifier_select",
            "openid.assoc_handle": "amzn_device_us",
            "openid.return_to": "https://www.amazon.com/ap/maplanding",
            "openid.pape.max_auth_age": "0",
            "openid.ns.oa2": "http://www.amazon.com/ap/ext/oauth/2",
            "openid.oa2.response_type": "code",
            "openid.oa2.code_challenge_method": "S256",
            "openid.oa2.code_challenge": challenge,
            "openid.oa2.client_id": "device:" + state["client_id"],
            "openid.oa2.scope": "device_auth_access",
            "openid.ns.pape": "http://specs.openid.net/extensions/pape/1.0",
            "accountStatusPolicy": "P1",
            "pageId": "amzn_device_common_dark",
            "language": "en_US",
        })

    def test_register_posts_code_from_pasted_url_and_returns_credentials(self):
        state = {"serial": "ab" * 16, "verifier": "VERIFIER", "client_id": "CLIENT"}
        ok = {"response": {"success": {
            "tokens": {"mac_dms": {"adp_token": "TOKEN", "device_private_key": "KEY"}},
            "extensions": {"device_info": {"device_name": "Reader's 2nd BookBridge"}},
        }}}
        session = _Session([_Resp(200, json.dumps(ok).encode())])
        pasted = "https://www.amazon.com/ap/maplanding?openid.oa2.authorization_code=AN%2Bcode&openid.mode=id_res"
        creds = register(pasted, state, device_name="BookBridge", session=session)
        self.assertEqual(creds, {"adp_token": "TOKEN", "device_private_key": "KEY", "device_serial": "ab" * 16,
                                 "device_type": "AGZZ1ST63LKBW", "device_name": "Reader's 2nd BookBridge"})
        call = session.calls[0]
        self.assertEqual(call["url"], "https://api.amazon.com/auth/register")
        self.assertIs(call["allow_redirects"], False)
        self.assertEqual(call["json"], {
            "requested_token_type": ["bearer", "mac_dms", "website_cookies", "store_authentication_cookie"],
            "cookies": {"website_cookies": [], "domain": ".amazon.com"},
            "registration_data": {
                "domain": "Device", "app_version": "6.38.0.100", "device_type": "AGZZ1ST63LKBW",
                "device_name": "BookBridge", "os_version": "17.0", "device_serial": "ab" * 16,
                "device_model": "iPhone", "app_name": "Kindle for iOS", "software_version": "1184366692",
            },
            "auth_data": {"client_id": "CLIENT", "authorization_code": "AN+code", "code_verifier": "VERIFIER",
                          "code_algorithm": "SHA-256", "client_domain": "DeviceLegacy"},
            "requested_extensions": ["device_info", "customer_info"],
        })

    def test_register_failures_raise_auth_error(self):
        state = {"serial": "s", "verifier": "v", "client_id": "c"}
        with self.assertRaises(KindleAuthError):
            register("https://www.amazon.com/ap/maplanding?openid.mode=cancel", state, session=_Session([]))
        landing = "https://www.amazon.com/ap/maplanding?openid.oa2.authorization_code=C"
        # Amazon's reply never reaches the message: it is logged and shown in the browser.
        refused = {"response": {"error": {"code": "ANsecretcodeSENTINEL", "message": "ANsecretcodeSENTINEL"}}}
        session = _Session([_Resp(400, json.dumps(refused).encode())])
        with self.assertRaisesRegex(KindleAuthError, r"^Amazon refused the device registration \(HTTP 400\)$"):
            register(landing, state, session=session)
        with self.assertRaisesRegex(KindleAuthError, "HTTP 307"):
            register(landing, state, session=_Session([_Resp(307, b"")]))
        for label, body in (("list", b"[1]"), ("token not text", json.dumps({"response": {"success": {"tokens": {
                "mac_dms": {"adp_token": 7, "device_private_key": "k"}}}}}).encode())):
            with self.subTest(label), self.assertRaisesRegex(KindleAuthError, "HTTP 200"):
                register(landing, state, session=_Session([_Resp(200, body)]))

    def test_register_accepts_only_amazons_landing_address(self):
        state = {"serial": "s", "verifier": "v", "client_id": "c"}
        code = "openid.oa2.authorization_code=C"
        for label, pasted in (
            ("other host", f"https://evil.example/ap/maplanding?{code}"),
            ("lookalike host", f"https://www.amazon.com.evil.example/ap/maplanding?{code}"),
            ("plain http", f"http://www.amazon.com/ap/maplanding?{code}"),
            ("other path", f"https://www.amazon.com/ap/signin?{code}"),
            ("bad IPv6 host", f"https://[::1/ap/maplanding?{code}"),
            ("two codes", f"https://www.amazon.com/ap/maplanding?{code}&{code}"),
            ("too long", f"https://www.amazon.com/ap/maplanding?{code}&x={'a' * 9000}"),
            ("not text", ["https://www.amazon.com/ap/maplanding"]),
        ):
            with self.subTest(label), self.assertRaises(KindleAuthError) as ctx:
                register(pasted, state, session=_Session([]))
            self.assertNotIn("C&", str(ctx.exception))


class KindlePositionTest(_KeyMixin, unittest.TestCase):
    def test_account_counter_padded_and_unpadded(self):
        raw = base64.b64encode(b"12345678-1234-1234-1234-123456789abc~~44087").decode()
        for token in (raw, raw.rstrip("=")):
            with self.subTest(token=token):
                client, session = self._client([_Resp(200, json.dumps({"payload": {"syncToken": token}}).encode())])
                self.assertEqual(client.get_account_change_counter(DOC), 44087)
                self._assert_signed(session.calls[0], "GET", SIDECAR_PATH, b"")
                self.assertEqual(len(session.calls), 1)

    def test_malformed_account_counter_is_not_a_change(self):
        for token in (None, 123, "", "!!", base64.b64encode(b"uuid~~not-int").decode(),
                      base64.b64encode(b"1234").decode(), base64.b64encode(b"uuid~~-1").decode()):
            with self.subTest(token=token):
                client, _ = self._client([_Resp(200, json.dumps({"payload": {"syncToken": token}}).encode())])
                self.assertIsNone(client.get_account_change_counter(DOC))
        client, _ = self._client([_Resp(200, b""), _Resp(200, b"<html>"), _Resp(404)])
        self.assertIsNone(client.get_account_change_counter(DOC))
        self.assertIsNone(client.get_account_change_counter(DOC))
        with self.assertRaises(KindleDocumentNotFound):
            client.get_account_change_counter(DOC)

    def test_reads_both_records(self):
        client, session = self._client([_Resp(200, _sidecar(_rec("kindle.lpr", 50000), _rec("kindle.most_recent_read", 46401)))])
        self.assertEqual(client.get_position(DOC), {"guid": GUID, "most_recent": 46401, "furthest": 50000})
        call = session.calls[0]
        self.assertEqual(call["url"], "https://cde-ta-g7g.amazon.com" + SIDECAR_PATH)
        self._assert_signed(call, "GET", SIDECAR_PATH, b"")

    def test_annotation_records_keep_every_highlight_and_note(self):
        records = [
            {"type": "kindle.highlight", "annotationId": "a1", "startPosition": "10", "endPosition": "20"},
            {"type": "kindle.highlight", "annotationId": "a2", "startPosition": "30", "endPosition": "40"},
            {"type": "kindle.note", "annotationId": "n1", "startPosition": "40", "endPosition": "40", "text": "note "},
        ]
        client, session = self._client([_Resp(200, _sidecar(*records))])
        self.assertEqual(client.get_annotation_records(DOC), {"guid": GUID, "records": records})
        self._assert_signed(session.calls[0], "GET", SIDECAR_PATH, b"")

    def test_annotation_records_distinguish_empty_from_malformed_snapshot(self):
        client, _ = self._client([_Resp(200, b""), _Resp(200, _sidecar()),
                                  _Resp(200, b'{"payload":{"guid":"x"}}'),
                                  _Resp(200, _sidecar(None)),
                                  _Resp(200, b'{"payload":{"guid":"x","type":"EBOK","records":[]}}')])
        self.assertIsNone(client.get_annotation_records(DOC))
        self.assertEqual(client.get_annotation_records(DOC), {"guid": GUID, "records": []})
        for _ in range(3):
            with self.assertRaises(KindleError):
                client.get_annotation_records(DOC)

    def test_lpr_only(self):
        client, _ = self._client([_Resp(200, _sidecar(_rec("kindle.lpr", 46401)))])
        self.assertEqual(client.get_position(DOC), {"guid": GUID, "most_recent": None, "furthest": 46401})

    def test_never_opened_document_has_empty_body(self):
        client, _ = self._client([_Resp(200, b"")])
        self.assertIsNone(client.get_position(DOC))

    def test_unknown_document_raises_not_found(self):
        client, _ = self._client([_Resp(404, b"<ResourceNotAvailableException/>")])
        with self.assertRaises(KindleDocumentNotFound):
            client.get_position(DOC)

    def test_redirect_is_an_error_not_an_empty_position(self):
        client, _ = self._client([_Resp(302, b"", {"Location": "https://elsewhere.example/"})])
        with self.assertRaisesRegex(KindleError, "HTTP 302"):
            client.get_position(DOC)

    def test_malformed_sidecars_are_kindle_errors(self):
        for label, body in (("not JSON", b"<html>"), ("a list", b"[]"), ("payload not an object", b'{"payload": 3}'),
                            ("records not a list", b'{"payload": {"records": {"type": "kindle.lpr"}}}')):
            client, _ = self._client([_Resp(200, body)])
            with self.subTest(label), self.assertRaises(KindleError):
                client.get_position(DOC)

    def test_only_whole_numbers_are_positions(self):
        body = json.dumps({"payload": {"guid": GUID, "records": [
            {"type": "kindle.most_recent_read", "location": True}, {"type": "kindle.lpr", "location": 12.5}]}}).encode()
        client, _ = self._client([_Resp(200, body)])
        self.assertEqual(client.get_position(DOC), {"guid": GUID, "most_recent": None, "furthest": None})

    def test_a_refused_sign_in_is_an_auth_error(self):
        for status in (401, 403):
            client, _ = self._client([_Resp(status, b"")])
            with self.subTest(status), self.assertRaises(KindleAuthError):
                client.get_position(DOC)


class KindleWriteTest(_KeyMixin, unittest.TestCase):
    def test_write_body_is_exact(self):
        now = datetime(2026, 12, 8, 13, 8, 0, tzinfo=timezone(timedelta(hours=-6)))
        self.assertEqual(
            last_read_body(DOC, GUID, 93792, now=now),
            b'<annotations version="1.0" timestamp="2026-12-08T13:08:00-0600">'
            b'<book key="184926846E504E009C3A1C33F5B6EAA5" type="PDOC" guid="CR!N1GV6Q34S92WHEDS7JPJ3GV4T2EB:D6CE39B3">'
            b'<last_read begin="93792" pos="93792" timestamp="2026-12-08T13:08:00-0600"/></book></annotations>',
        )

    def test_annotation_create_delete_xml_exact_and_escaped(self):
        now = datetime(2026, 12, 9, 13, 8, 0, tzinfo=timezone(timedelta(hours=-6)))
        prefix = (b'<annotations version="1.0" timestamp="2026-12-09T13:08:00-0600">'
                  b'<book key="D&amp;&quot;" type="PDOC" guid="G&lt;&quot;">')
        for action in ("create", "delete"):
            with self.subTest(action=action):
                body = annotation_write_body('D&"', 'G<"', [
                    ("highlight", action, 10, 27, None),
                    ("note", action, 25, 27, 'A < B & "quoted" '),
                ], now=now)
                suffix = (f'<highlight action="{action}" begin="10" end="27" timestamp="2026-12-09T13:08:00-0600"/>'
                          f'<note action="{action}" begin="25" end="27" timestamp="2026-12-09T13:08:00-0600">'
                          'A &lt; B &amp; "quoted" </note></book></annotations>').encode()
                self.assertEqual(body, prefix + suffix)
                self.assertNotIn(b"color", body)

    def test_annotation_post_uses_signed_pdoc_url_and_no_readback_claim(self):
        client, session = self._client([_Resp(200, b"")])
        self.assertIsNone(client.write_annotations(DOC, GUID, [("note", "delete", 5, 7, "raw ")]))
        self.assertEqual(len(session.calls), 1)
        post = session.calls[0]
        self.assertEqual(post["url"], "https://cde-ta-g7g.amazon.com/FionaCDEServiceEngine/sidecar?type=PDOC")
        self.assertEqual(post["headers"]["Content-Type"], "application/xml")
        self.assertIn(b">raw </note>", post["data"])
        self._assert_signed(post, "POST", "/FionaCDEServiceEngine/sidecar?type=PDOC", post["data"])

    def test_annotation_write_rejects_empty_note_delete_and_modify(self):
        client, session = self._client([])
        for writes in ([("note", "delete", 2, 2, "")],
                       [("note", "modify", 2, 2, "x")],
                       [("highlight", "create", 3, 2, None)],
                       [("note", "create", 2, 2, "\x00")]):
            with self.subTest(writes=writes), self.assertRaises(ValueError):
                client.write_annotations(DOC, GUID, writes)
        self.assertEqual(session.calls, [])

    def test_naive_write_time_still_gets_an_offset(self):
        self.assertRegex(last_read_body(DOC, GUID, 1, now=datetime(2026, 12, 8, 13, 8, 0)),
                         rb'timestamp="2026-12-08T13:08:00[+-]\d{4}"')

    def test_set_position_posts_signed_xml_without_key_and_confirms_read_back(self):
        client, session = self._client([_Resp(200, b""), _Resp(200, _sidecar(_rec("kindle.most_recent_read", 93792)))])
        self.assertTrue(client.set_position(DOC, GUID, 93792))
        post = session.calls[0]
        self.assertEqual(post["url"], "https://cde-ta-g7g.amazon.com/FionaCDEServiceEngine/sidecar?type=PDOC")
        self.assertEqual(post["headers"]["Content-Type"], "application/xml")
        self.assertRegex(post["data"], rb'^<annotations version="1\.0" timestamp="\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d[+-]\d{4}">'
                                        rb'<book key="184926846E504E009C3A1C33F5B6EAA5" type="PDOC" guid="CR!N1GV6Q34S92WHEDS7JPJ3GV4T2EB:D6CE39B3">'
                                        rb'<last_read begin="93792" pos="93792" timestamp="[^"]+"/></book></annotations>$')
        self._assert_signed(post, "POST", "/FionaCDEServiceEngine/sidecar?type=PDOC", post["data"])
        self.assertEqual(session.calls[1]["url"], "https://cde-ta-g7g.amazon.com" + SIDECAR_PATH)
        self._assert_signed(session.calls[1], "GET", SIDECAR_PATH, b"")

    def test_read_back_mismatch_is_failure(self):
        client, _ = self._client([_Resp(200, b""), _Resp(200, _sidecar(_rec("kindle.most_recent_read", 46401)))])
        with self.assertLogs("src.api.kindle_client", level="WARNING"):
            self.assertFalse(client.set_position(DOC, GUID, 93792))

    def test_failed_read_back_after_accepted_post_is_unconfirmed_not_raised(self):
        client, _ = self._client([_Resp(200, b""), _Resp(500, b"")])
        with self.assertLogs("src.api.kindle_client", level="WARNING"):
            self.assertFalse(client.set_position(DOC, GUID, 93792))

    def test_malformed_read_back_after_accepted_post_is_unconfirmed_not_raised(self):
        client, _ = self._client([_Resp(200, b""), _Resp(200, b"<html>not json</html>")])
        with self.assertLogs("src.api.kindle_client", level="WARNING"):
            self.assertFalse(client.set_position(DOC, GUID, 93792))

    def test_failed_post_raises(self):
        client, _ = self._client([_Resp(500, b"")])
        with self.assertRaisesRegex(KindleError, "HTTP 500"):
            client.set_position(DOC, GUID, 93792)

    def test_bad_write_inputs_refuse_without_request(self):
        client, session = self._client([])
        with self.assertRaises(ValueError):
            client.set_position(DOC, None, 93792)
        with self.assertRaises(ValueError):
            client.set_position(DOC, GUID, -1)
        self.assertEqual(session.calls, [])


SKU = "38FD3B47052C47E2AF47793F7CAD4411"
UPLOAD = "https://zme-caps.amazon.com/slot?signature=abc"


class KindleSendTest(_KeyMixin, unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(suffix=".epub")
        os.write(fd, b"PK-epub-bytes")
        os.close(fd)
        self.addCleanup(os.remove, self.path)

    def _open_padding(self, header):
        signature, date = header.split(":", 1)
        numbers = self.key.public_key().public_numbers()
        size = (numbers.n.bit_length() + 7) // 8
        return pow(int.from_bytes(base64.b64decode(signature), "big"), numbers.e, numbers.n).to_bytes(size, "big"), date

    def test_digest_header_is_pkcs1_padding_over_the_bare_sha256_digest(self):
        now = datetime(2026, 12, 8, 19, 0, 0, tzinfo=timezone.utc)
        header = send_digest_header("POST", "/import/upload-url", b'{"a": 1}', "{enc:TOKEN}", self.key, now=now)
        block, date = self._open_padding(header)
        digest = hashlib.sha256(b'POST\n/import/upload-url\n2026-12-08T19:00:00Z\n{"a": 1}\n{enc:TOKEN}').digest()
        self.assertEqual(date, "2026-12-08T19:00:00Z")
        self.assertEqual(block, b"\x00\x01" + b"\xff" * (len(block) - 35) + b"\x00" + digest)

    def _replies(self, sku=SKU, upload=UPLOAD):
        return [_Resp(200, json.dumps({"statusCode": 0, "uploadUrl": upload, "stkToken": "STK", "expiryTime": 60}).encode()),
                _Resp(200), _Resp(200, json.dumps({"statusCode": 0, "sku": sku}).encode())]

    def _send(self, client, title="T", author="A", size=None, before_send=None):
        with open(self.path, "rb") as fh:
            return client.send_document(fh, os.path.getsize(self.path) if size is None else size,
                                        title, author, before_send=before_send)

    def test_send_asks_for_a_slot_uploads_the_file_then_sends_it(self):
        client, session = self._client(self._replies())
        self.assertEqual(self._send(client, "The Silent Harbor", "Ann Writer"), SKU)
        slot, put, send = session.calls
        self.assertEqual([c["method"] for c in session.calls], ["POST", "PUT", "POST"])
        self.assertEqual([c["url"] for c in session.calls], [
            "https://kd.amazon.com/import/upload-url", UPLOAD, "https://kd.amazon.com/import/kindle-doc/send-to-kindle"])
        self.assertTrue(all(c["allow_redirects"] is False for c in session.calls))
        for call, path in ((slot, "/import/upload-url"), (send, "/import/kindle-doc/send-to-kindle")):
            self.assertEqual(call["headers"]["X-ADP-Authentication-Token"], "{enc:TOKEN}")
            block, date = self._open_padding(call["headers"]["X-ADP-Request-Digest"])
            message = b"\n".join([b"POST", path.encode(), date.encode(), call["data"], b"{enc:TOKEN}"])
            self.assertEqual(block[-32:], hashlib.sha256(message).digest())
            self.assertEqual(json.loads(call["data"])["clientInfo"]["appName"], "ShellExtension")
        self.assertEqual(json.loads(slot["data"])["fileSize"], 13)
        self.assertEqual(put["prepared_headers"]["Content-Length"], "13")
        self.assertEqual(put["prepared_body"], b"PK-epub-bytes")
        self.assertNotIn("X-ADP-Authentication-Token", put["headers"])
        body = json.loads(send["data"])
        self.assertEqual((body["stkToken"], body["fileSize"], body["archive"], body["targetDevices"]), ("STK", 13, True, []))
        self.assertEqual(body["documentMetadata"],
                         {"author": "Ann Writer", "title": "The Silent Harbor", "inputFormat": "epub", "crc32": 0})

    def test_upload_address_must_be_the_verified_https_origin(self):
        for label, upload in (("http", "http://zme-caps.amazon.com/slot"),
                              ("other Amazon host", "https://evil.amazon.com/slot"),
                              ("Amazon subdomain", "https://zme-caps.amazon.com.evil.test/slot"),
                              ("credentials", "https://user:pass@zme-caps.amazon.com/slot"),
                              ("nonstandard port", "https://zme-caps.amazon.com:444/slot")):
            with self.subTest(label):
                client, session = self._client(self._replies(upload=upload)[:1])
                with self.assertRaises(KindleError):
                    self._send(client)
                self.assertEqual(len(session.calls), 1)
                self.assertEqual(session.calls[0]["method"], "POST")

    def test_storage_403_is_not_reported_as_a_device_auth_failure(self):
        client, session = self._client(self._replies()[:1] + [_Resp(403)])
        with self.assertRaises(KindleError) as ctx:
            self._send(client)
        self.assertNotIsInstance(ctx.exception, KindleAuthError)
        self.assertEqual(len(session.calls), 2)

    def test_malformed_status_code_is_rejected_without_echoing_reply_data(self):
        for status in (None, False, 0.0, "secret-reply-value"):
            with self.subTest(status=status):
                body = json.dumps({"statusCode": status}).encode()
                client, session = self._client([_Resp(200, body)])
                with self.assertRaises(KindleError) as ctx:
                    self._send(client)
                self.assertNotIn("secret-reply-value", str(ctx.exception))
                self.assertEqual(len(session.calls), 1)

    def test_final_timeout_is_uncertain_and_does_not_expose_transport_details(self):
        client, session = self._client(self._replies()[:2] + [requests.Timeout("secret-token-value")])
        with self.assertRaises(KindleSendUncertain) as ctx:
            self._send(client)
        self.assertNotIn("secret-token-value", str(ctx.exception))
        self.assertEqual([c["method"] for c in session.calls], ["POST", "PUT", "POST"])

    def test_before_send_cancellation_never_calls_final_endpoint(self):
        client, session = self._client(self._replies())
        with self.assertRaisesRegex(KindleError, "nothing was sent"):
            self._send(client, before_send=lambda: False)
        self.assertEqual([c["method"] for c in session.calls], ["POST", "PUT"])

    def test_declared_size_must_match_file_before_upload(self):
        client, session = self._client(self._replies()[:1])
        with self.assertRaisesRegex(KindleError, "file changed"):
            self._send(client, size=12)
        self.assertEqual([c["method"] for c in session.calls], ["POST"])

    def test_send_refusals_raise_kindle_errors(self):
        refused = [_Resp(200, json.dumps({"statusCode": 1}).encode())]
        cases = (
            ("slot refused", refused, 1),
            ("slot not json", [_Resp(200, b"<html>")], 1),
            ("plain http upload", self._replies(upload="http://zme-caps.amazon.com/slot")[:1], 1),
            ("upload rejected", self._replies()[:1] + [_Resp(500)], 2),
            ("bad sku", self._replies(sku="../x"), 3),
            ("no sku", self._replies(sku=None), 3),
            ("throttled", [_Resp(429)], 1),
        )
        for label, replies, calls in cases:
            with self.subTest(label):
                client, session = self._client(replies)
                with self.assertRaises(KindleError):
                    self._send(client)
                self.assertEqual(len(session.calls), calls)

    def test_a_file_over_the_limit_is_not_sent(self):
        client, session = self._client([])
        with patch.object(kindle_client, "MAX_SEND_BYTES", 12), self.assertRaises(KindleError):
            self._send(client)
        self.assertEqual(session.calls, [])

    def test_invalid_size_is_rejected_before_request(self):
        client, session = self._client([])
        for size in (-1, True, 1.5):
            with self.subTest(size=size), self.assertRaises(KindleError):
                self._send(client, size=size)
        self.assertEqual(session.calls, [])


_LIBRARY = b"""<?xml version="1.0" encoding="UTF-8"?>
<response syncType="full"><has_more>%s</has_more><min_sync_metadata_request_interval>%d</min_sync_metadata_request_interval>
<add_update_list>
<meta_data><ASIN>184926846E504E009C3A1C33F5B6EAA5</ASIN><title>A Sent Document</title><authors><author>First Author</author><author>Second Author</author></authors><publishers /><cde_contenttype>PDOC</cde_contenttype><content_type>application/x-mobipocket-ebook</content_type><content_size>534592</content_size></meta_data>
<meta_data><ASIN>B00STOREBOOK</ASIN><title>A Store Book</title><authors><author>Someone</author></authors><cde_contenttype>EBOK</cde_contenttype><content_size>1</content_size></meta_data>
</add_update_list></response>"""


class KindleLibraryTest(_KeyMixin, unittest.TestCase):
    def setUp(self):
        self._saved = dict(kindle_client._next_listing_at), dict(kindle_client._recent_listing)
        kindle_client._next_listing_at.clear()
        kindle_client._recent_listing.clear()

    def tearDown(self):
        kindle_client._next_listing_at.clear()
        kindle_client._next_listing_at.update(self._saved[0])
        kindle_client._recent_listing.clear()
        kindle_client._recent_listing.update(self._saved[1])

    def test_recent_listing_is_reused_during_the_cooldown_only_when_asked(self):
        client, session = self._client([_Resp(200, _LIBRARY % (b"false", 300))])
        first = client.list_documents()
        first["documents"].clear()
        with self.assertRaises(KindleRateLimited):
            client.list_documents()
        again = client.list_documents(allow_recent=True)
        self.assertEqual(len(session.calls), 1)
        self.assertEqual((len(again["documents"]), again["complete"]), (1, True))
        again["documents"][0]["authors"].clear()
        self.assertEqual(client.list_documents(allow_recent=True)["documents"][0]["authors"],
                         ["First Author", "Second Author"])
        # A listing fetched 300 s or more ago is not reused, even while Amazon still says wait.
        key = client._listing_key()
        fetched_at, listing = kindle_client._recent_listing[key]
        kindle_client._recent_listing[key] = (fetched_at - kindle_client.MIN_LISTING_INTERVAL, listing)
        with self.assertRaises(KindleRateLimited):
            client.list_documents(allow_recent=True)
        # Another device's cooldown has no listing of its own to fall back on.
        other, _ = self._client([])
        other._listing_key = lambda: "another device"
        kindle_client._next_listing_at["another device"] = time.monotonic() + 60
        with self.assertRaises(KindleRateLimited):
            other.list_documents(allow_recent=True)

    def test_lists_pdocs_only_flags_partial_listing_and_enforces_floor(self):
        client, session = self._client([_Resp(200, _LIBRARY % (b"true", 300))])
        with self.assertLogs("src.api.kindle_client", level="INFO"):
            listing = client.list_documents()
        self.assertEqual(listing, {"complete": False, "documents": [
            {"doc_id": DOC, "title": "A Sent Document", "authors": ["First Author", "Second Author"], "content_size": 534592}]})
        self.assertEqual(session.calls[0]["url"], "https://todo-ta-g7g.amazon.com/FionaTodoListProxy/syncMetaData?type=EBOK")
        self._assert_signed(session.calls[0], "GET", "/FionaTodoListProxy/syncMetaData?type=EBOK", b"")
        with self.assertRaises(KindleRateLimited) as ctx:
            client.list_documents()
        self.assertGreater(ctx.exception.retry_after, 290)
        self.assertEqual(len(session.calls), 1)

    def test_complete_listing_and_longer_amazon_interval(self):
        client, _ = self._client([_Resp(200, _LIBRARY % (b"false", 900))])
        self.assertTrue(client.list_documents()["complete"])
        with self.assertRaises(KindleRateLimited) as ctx:
            client.list_documents()
        self.assertGreater(ctx.exception.retry_after, 890)

    def test_unreadable_listing_is_a_kindle_error(self):
        for label, body in (("malformed", b"<html>Service unavailable"),
                            ("well-formed, not a listing", b"<html><body>Service unavailable</body></html>")):
            kindle_client._next_listing_at.clear()
            client, _ = self._client([_Resp(200, body)])
            with self.subTest(label), self.assertRaisesRegex(KindleError, "could not be read"):
                client.list_documents()

    def test_listing_is_complete_only_when_amazon_says_so(self):
        empty = b"<response><has_more>false</has_more><add_update_list /></response>"
        silent = b"<response><add_update_list /></response>"
        for label, body, complete in (("empty library", empty, True), ("no has_more", silent, False)):
            kindle_client._next_listing_at.clear()
            client, _ = self._client([_Resp(200, body)])
            with self.subTest(label):
                self.assertEqual(client.list_documents(), {"documents": [], "complete": complete})

    def test_amazon_throttle_retry_after_is_honoured(self):
        client, session = self._client([_Resp(429, b"", {"Retry-After": "900"})])
        with self.assertRaises(KindleRateLimited) as ctx:
            client.list_documents()
        self.assertEqual(ctx.exception.retry_after, 900)
        with self.assertRaises(KindleRateLimited) as ctx:
            client.list_documents()
        self.assertGreater(ctx.exception.retry_after, 890)
        self.assertEqual(len(session.calls), 1)

    def test_amazon_throttle_without_retry_after_waits_the_floor(self):
        client, session = self._client([_Resp(429, b"")])
        with self.assertRaises(KindleRateLimited) as ctx:
            client.list_documents()
        self.assertEqual(ctx.exception.retry_after, kindle_client.MIN_LISTING_INTERVAL)
        with self.assertRaises(KindleRateLimited):
            client.list_documents()
        self.assertEqual(len(session.calls), 1)

    def test_expired_cooldowns_and_listings_are_pruned(self):
        kindle_client._next_listing_at["gone"] = time.monotonic() - 1
        kindle_client._recent_listing["gone"] = (time.monotonic() - kindle_client.MIN_LISTING_INTERVAL, {})
        client, _ = self._client([_Resp(200, _LIBRARY % (b"false", 300))])
        client.list_documents()
        self.assertEqual(set(kindle_client._next_listing_at), {client._listing_key()})
        self.assertEqual(set(kindle_client._recent_listing), {client._listing_key()})


def _mobi(text_records, text_length, flags=0x3, prefix=b"\xAA" * 60, compression=2, header_length=0xE8, name=b"fixture"):
    rec0 = bytearray(struct.pack(">HHIHHH", compression, 0, text_length, len(text_records), 4096, 0) + b"\x00\x00")
    rec0 += b"MOBI" + struct.pack(">III", header_length, 2, 65001)
    rec0 += b"\x00" * (16 + 0xE8 - len(rec0))
    rec0[0xF2:0xF4] = struct.pack(">H", flags)
    records = [bytes(rec0)] + text_records
    header = bytearray(78)
    header[0:len(name)] = name
    header[60:68] = b"BOOKMOBI"
    header[76:78] = struct.pack(">H", len(records))
    table, pos = b"", 78 + 8 * len(records) + 2
    for record in records:
        table += struct.pack(">II", pos, 0)
        pos += len(record)
    return prefix + bytes(header) + table + b"\x00\x00" + b"".join(records)


def _shuffled_offsets():
    """Two records where record 2 starts before record 1: without the order check it decodes as plausible text."""
    data = bytearray(_mobi([b"<p>x</p>", b"<p>y</p>"], 16, flags=0, compression=1, prefix=b""))
    first = struct.unpack(">I", data[78 + 8:78 + 12])[0]
    data[78 + 16:78 + 20] = struct.pack(">I", first - 4)
    return bytes(data)


class KindleDownloadTest(_KeyMixin, unittest.TestCase):
    def test_download_replaces_file_only_with_a_readable_mobi(self):
        good = _mobi([b"<p>x</p>"], 8, flags=0, compression=1)
        client, session = self._client([_Resp(200, good), _Resp(200, b"<html>Service unavailable</html>"), _Resp(404, b"")])
        with tempfile.TemporaryDirectory() as tmp:
            dest = os.path.join(tmp, "doc.mobi")
            self.assertEqual(client.download(DOC, dest), dest)
            with self.assertRaises(KindleError):
                client.download(DOC, dest)
            with self.assertRaises(KindleDocumentNotFound):
                client.download(DOC, dest)
            with open(dest, "rb") as fh:
                self.assertEqual(fh.read(), good)
            self.assertEqual(os.listdir(tmp), ["doc.mobi"])
        path = f"/FionaCDEServiceEngine/FSDownloadContent?type=PDOC&key={DOC}"
        self.assertEqual(session.calls[0]["url"], "https://cde-ta-g7g.amazon.com" + path)
        self._assert_signed(session.calls[0], "GET", path, b"")


class MobiTextTest(unittest.TestCase):
    def test_decodes_palmdoc_records_and_strips_trailing_entries(self):
        # literals, 0xE3 = space + 'c', 0x8020 = copy 3 bytes from 4 back, 0x02 = 2 raw bytes (é)
        record1 = b"<p>ab" + b"\xe3" + b"\x80\x20" + b"\x02\xc3\xa9" + b"</p>"
        record1 += b"\x00" + b"\x11\x22\x83"  # multibyte entry (1 byte) + 3-byte entry, one-byte varint
        record2 = b"<p>&amp; z</p>" + b"\x00" + b"x" * 128 + b"\x81\x02"  # 130-byte entry, two-byte varint
        # record2 goes first: textlen truncation would hide leftover entry bytes in the last record
        expected = b"<p>&amp; z</p><p>ab cab \xc3\xa9</p>"
        self.assertEqual(mobi_html(_mobi([record2, record1], len(expected))), expected)
        self.assertEqual(mobi_html(_mobi([record2, record1], len(expected), prefix=b"")), expected)

    def test_uncompressed_text_and_extra_flags_header_boundary(self):
        record = b"<p>x</p>" + b"\x00\x81"
        self.assertEqual(mobi_html(_mobi([record], 8, compression=1, header_length=0xE4)), b"<p>x</p>")
        self.assertEqual(mobi_html(_mobi([record], 10, compression=1, header_length=0xE3)), record)

    def test_marker_is_checked_at_its_real_offset(self):
        self.assertEqual(mobi_html(_mobi([b"<p>x</p>"], 8, flags=0, compression=1, prefix=b"", name=b"BOOKMOBI copy")), b"<p>x</p>")

    def test_malformed_palmdoc_is_rejected(self):
        for data in (b"\x02a", b"\x80", b"a\x80\x00", b"a\x80\x10"):
            with self.subTest(data=data.hex()), self.assertRaises(ValueError):
                _palmdoc_decompress(data)

    def test_malformed_files_are_rejected(self):
        oversized_entry = b"<p>x</p>" + b"\x00" + b"\xff"  # 127-byte entry in a 10-byte record
        cases = {
            "not mobi": b"PK\x03\x04 not a mobi",
            "truncated header": (b"\x00" * 60 + b"BOOKMOBI")[:70],
            "oversized trailing entry": _mobi([oversized_entry], 8, compression=1),
            "short text": _mobi([b"<p>x</p>"], 100, flags=0, compression=1),
            "missing records": _mobi([b"<p>x</p>"], 8, flags=0, compression=1)[:-20],
            "oversized entry without multibyte flag": _mobi([b"<p>x</p>\xff"], 8, flags=0x2, compression=1),
            "record offsets out of order": _shuffled_offsets(),
        }
        for label, data in cases.items():
            with self.subTest(case=label), self.assertRaises(ValueError):
                mobi_html(data)

    def test_plain_text_map_gives_byte_offsets(self):
        markup = b"<p>ab  c&amp;\xc3\xa9d</p>\n<p>e</p>"
        text, offsets = plain_text_map(markup)
        self.assertEqual(text, "ab c&\u00e9d e")
        self.assertEqual(list(offsets), [3, 4, 5, 7, 8, 13, 15, 16, 24])
        self.assertEqual(char_index_at(offsets, 14), 6)
        self.assertEqual(char_index_at(offsets, 0), 0)

    def test_plain_text_map_follows_what_the_reader_shows(self):
        markup = (b"<html><head><title>Hidden</title><guide><reference filepos=1 /></guide></head><body>"
                  b"<p>un<i>believ</i>able</p><p title=\"a>b\">real&nbsp; x</p><p>&bogus;</p></body></html>")
        text, offsets = plain_text_map(markup)
        self.assertEqual(text, "unbelievable real x &bogus;")
        self.assertEqual(markup[offsets[text.index("real")]:][:4], b"real")
        bogus = text.index("&bogus;")
        self.assertEqual([markup[offsets[bogus + k]:offsets[bogus + k] + 1] for k in range(7)], [bytes([c]) for c in b"&bogus;"])


if __name__ == "__main__":
    unittest.main()
