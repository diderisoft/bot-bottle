"""Unit: aws-sigv4 at the gateway end to end (PRD 0096): the addon glue that
re-signs a live request (`addon_sigv4`), the signer's edge cases, and the
manifest's `auth: {type: aws-sigv4, keys: @label}` rules."""

from __future__ import annotations

import hashlib
import unittest
from types import SimpleNamespace
from typing import Any

from bot_bottle.contract import blocks
from bot_bottle.gateway.egress import sigv4
from bot_bottle.gateway.egress.addon_sigv4 import apply_sigv4_resign, redact_session
from bot_bottle.manifest.egress import _parse_auth  # pyright: ignore[reportPrivateUsage]
from bot_bottle.manifest.util import ManifestError

# Synthetic credentials: never valid with AWS.
PLACEHOLDER = "AKIAPLACEHOLDER00000"
REAL_AKID = "AKIDREALEXAMPLE00000"
REAL_SECRET = "bbtest/SyntheticExampleKeyForTestsOnly00"
DATE = "20150830"
AMZ_DATE = "20150830T123600Z"
HOST = "sts.amazonaws.com"


def _client_auth(akid: str = PLACEHOLDER) -> str:
    return (f"AWS4-HMAC-SHA256 Credential={akid}/{DATE}/us-east-1/sts/aws4_request,"
            f" SignedHeaders=host;x-amz-date, Signature=aabbcc")


def _flow(query: str = "", extra: dict[str, str] | None = None, path: str = "/",
          raw: bytes = b"Action=GetCallerIdentity") -> Any:
    headers = {"host": HOST, "x-amz-date": AMZ_DATE,
               "x-amz-security-token": "client-session", **(extra or {})}
    request = SimpleNamespace(method="POST", host=HOST,
                              path=path + (f"?{query}" if query else ""),
                              raw_content=raw, content=b"decoded, never signed",
                              headers=headers)
    return SimpleNamespace(request=request, metadata={}, response=None)


def _result(placeholder: str = PLACEHOLDER, session: str = "real-session") -> Any:
    return SimpleNamespace(sigv4_placeholder=placeholder,
                           sigv4_credentials=(REAL_AKID, REAL_SECRET, session))


class ApplyResign(unittest.TestCase):
    def setUp(self) -> None:
        self.blocked: list[tuple[str, str]] = []

    def block(self, _flow: Any, reason: str, _ctx: dict[str, object], *, code: str) -> None:
        self.blocked.append((reason, code))

    def test_a_request_is_re_signed_with_the_real_key(self) -> None:
        flow = _flow()
        self.assertTrue(apply_sigv4_resign(flow, _client_auth(), _result(), {}, self.block))
        auth = flow.request.headers["authorization"]
        self.assertTrue(auth.startswith(f"AWS4-HMAC-SHA256 Credential={REAL_AKID}/{DATE}/"))
        self.assertNotIn(PLACEHOLDER, auth)
        # The client's session token never reaches AWS; the real one does.
        self.assertEqual("real-session", flow.request.headers["x-amz-security-token"])
        self.assertEqual([], self.blocked)

    def test_without_a_real_session_token_the_clients_is_dropped(self) -> None:
        flow = _flow()
        self.assertTrue(apply_sigv4_resign(flow, _client_auth(), _result(session=""), {},
                                           self.block))
        self.assertNotIn("x-amz-security-token", flow.request.headers)

    def test_a_request_not_signed_with_the_placeholder_is_blocked(self) -> None:
        # The agent can't have signed with anything else it holds: refuse it.
        flow = _flow()
        self.assertFalse(apply_sigv4_resign(flow, _client_auth("AKIASOMEOTHERKEY0000"),
                                            _result(), {}, self.block))
        self.assertEqual(blocks.SECRET, self.blocked[0][1])
        self.assertIn("placeholder AKID", self.blocked[0][0])
        self.assertNotIn("authorization", flow.request.headers)  # left unsigned

    def test_the_placeholder_must_be_the_akid_not_just_in_the_header(self) -> None:
        flow = _flow()
        auth = _client_auth("AKIASOMEOTHERKEY0000") + f" {PLACEHOLDER}"
        self.assertFalse(apply_sigv4_resign(flow, auth, _result(), {}, self.block))
        self.assertIn("placeholder AKID", self.blocked[0][0])

    def test_the_body_hashed_is_the_one_sent(self) -> None:
        # Compressed on the wire: AWS hashes those bytes, not the decoded body.
        flow = _flow(raw=b"\x1f\x8bcompressed", extra={"x-amz-content-sha256": "x"})
        self.assertTrue(apply_sigv4_resign(flow, _client_auth(), _result(), {}, self.block))
        self.assertEqual(hashlib.sha256(b"\x1f\x8bcompressed").hexdigest(),
                         flow.request.headers["x-amz-content-sha256"])

    def test_the_session_token_is_redacted_from_the_response(self) -> None:
        # An S3 SignatureDoesNotMatch body carries the canonical request.
        flow = _flow()
        self.assertTrue(apply_sigv4_resign(flow, _client_auth(), _result(), {}, self.block))
        flow.response = SimpleNamespace(
            headers={"x-amz-echo": "tok real-session"},
            content=b"<CanonicalRequest>x-amz-security-token:real-session</CanonicalRequest>")
        redact_session(flow)
        self.assertNotIn(b"real-session", flow.response.content)
        self.assertEqual("tok [redacted]", flow.response.headers["x-amz-echo"])

    def test_a_flow_not_re_signed_is_left_alone(self) -> None:
        flow = _flow()
        flow.response = SimpleNamespace(headers={}, content=b"real-session")
        redact_session(flow)
        self.assertEqual(b"real-session", flow.response.content)

    def test_a_request_the_signer_refuses_is_blocked(self) -> None:
        flow = _flow(query="X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Signature=x")
        self.assertFalse(apply_sigv4_resign(flow, _client_auth(), _result(), {}, self.block))
        self.assertIn("presigned URLs", self.blocked[0][0])
        self.assertEqual(blocks.SECRET, self.blocked[0][1])


class SignerEdges(unittest.TestCase):
    def test_s3_paths_are_encoded_once_others_twice(self) -> None:
        canonical = sigv4._canonical_uri  # pyright: ignore[reportPrivateUsage]
        self.assertEqual("/a%20b/c%20d", canonical("/a%20b/c d", double_encode_path=False))
        self.assertEqual("/a%2520b/c%20d", canonical("/a%20b/c d"))
        self.assertEqual("/", canonical(""))

    def test_a_request_without_host_signs_over_the_routes(self) -> None:
        headers = {"authorization": _client_auth(), "x-amz-date": AMZ_DATE}
        sigv4.resign("GET", HOST, "/", "", headers, b"", REAL_AKID, REAL_SECRET, "")
        self.assertTrue(headers["authorization"].startswith(
            f"AWS4-HMAC-SHA256 Credential={REAL_AKID}/{DATE}/"))
        self.assertIn("host", headers["authorization"])

    def test_a_request_without_x_amz_date_is_refused(self) -> None:
        # A time made up here would be signed but never sent: AWS refuses it.
        for headers in ({"authorization": _client_auth()},
                        {"authorization": _client_auth(), "x-amz-date": "20990101T000000Z"}):
            with self.subTest(headers=headers), self.assertRaisesRegex(sigv4.SigV4Error,
                                                                       "x-amz-date"):
                sigv4.resign("GET", HOST, "/", "", headers, b"", REAL_AKID, REAL_SECRET, "")

    def test_s3_is_signed_over_the_path_as_sent(self) -> None:
        def signed(service: str) -> str:
            auth = _client_auth().replace("/sts/", f"/{service}/")
            headers = {"authorization": auth, "x-amz-date": AMZ_DATE}
            sigv4.resign("GET", HOST, "/my%20key", "", headers, b"", REAL_AKID, REAL_SECRET, "")
            return headers["authorization"]
        s3 = signed("s3")
        headers = {"authorization": _client_auth().replace("/sts/", "/s3/"), "x-amz-date": AMZ_DATE}
        sigv4.resign("GET", HOST, "/my%20key", "", headers, b"", REAL_AKID, REAL_SECRET, "",
                     double_encode_path=False)
        self.assertEqual(headers["authorization"], s3)
        headers = {"authorization": _client_auth(), "x-amz-date": AMZ_DATE}
        sigv4.resign("GET", HOST, "/my%20key", "", headers, b"", REAL_AKID, REAL_SECRET, "",
                     double_encode_path=True)
        self.assertEqual(headers["authorization"], signed("sts"))


class ChunkSigned(unittest.TestCase):
    def test_every_chunk_signed_form_is_refused(self) -> None:
        for value in ("STREAMING-AWS4-HMAC-SHA256-PAYLOAD",
                      "STREAMING-AWS4-HMAC-SHA256-PAYLOAD-TRAILER",
                      "STREAMING-AWS4-ECDSA-P256-SHA256-PAYLOAD",
                      "STREAMING-AWS4-ECDSA-P256-SHA256-PAYLOAD-TRAILER"):
            headers = {"authorization": _client_auth(), "x-amz-date": AMZ_DATE,
                       "x-amz-content-sha256": value}
            with self.subTest(value=value), self.assertRaisesRegex(sigv4.SigV4Error, value):
                sigv4.resign("PUT", HOST, "/k", "", headers, b"", REAL_AKID, REAL_SECRET, "")

    def test_unsigned_chunks_with_a_trailer_pass(self) -> None:
        headers = {"authorization": _client_auth(), "x-amz-date": AMZ_DATE,
                   "x-amz-content-sha256": "STREAMING-UNSIGNED-PAYLOAD-TRAILER"}
        sigv4.resign("PUT", HOST, "/k", "", headers, b"", REAL_AKID, REAL_SECRET, "")
        self.assertEqual("STREAMING-UNSIGNED-PAYLOAD-TRAILER", headers["x-amz-content-sha256"])


class ManifestAuth(unittest.TestCase):
    def parse(self, auth: dict[str, object]) -> tuple[str, str, str, bool, str]:
        return _parse_auth("bottle 'b' egress route sts.amazonaws.com", "b",
                           "sts.amazonaws.com", auth)

    def test_a_credential_reference(self) -> None:
        self.assertEqual(("aws-sigv4", "", "", False, "aws-prod"),
                         self.parse({"type": "aws-sigv4", "keys": "@aws-prod"}))

    def test_only_type_and_keys(self) -> None:
        with self.assertRaisesRegex(ManifestError, "unknown key 'value'"):
            self.parse({"type": "aws-sigv4", "keys": "@aws-prod", "value": "x"})

    def test_keys_is_required(self) -> None:
        missing: tuple[dict[str, object], ...] = (
            {"type": "aws-sigv4"}, {"type": "aws-sigv4", "keys": ""},
            {"type": "aws-sigv4", "keys": 5})
        for auth in missing:
            with self.subTest(auth=auth), self.assertRaisesRegex(ManifestError,
                                                                 "auth.keys is required"):
                self.parse(auth)

    def test_keys_is_a_credential_reference_never_a_secret(self) -> None:
        for keys in ("secret:AWS_KEYS", "AKIDLITERAL"):
            with self.subTest(keys=keys), self.assertRaisesRegex(
                    ManifestError, "must be a credential reference"):
                self.parse({"type": "aws-sigv4", "keys": keys})


if __name__ == "__main__":
    unittest.main()
