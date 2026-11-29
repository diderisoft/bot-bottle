"""Unit: aws-sigv4 at the gateway end to end (PRD 0096): the addon glue that
re-signs a live request (`addon_sigv4`), the signer's edge cases, and the
manifest's `auth: {type: aws-sigv4, keys: @label}` rules."""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from typing import Any

from bot_bottle.contract import blocks
from bot_bottle.gateway.egress import sigv4
from bot_bottle.gateway.egress.addon_sigv4 import apply_sigv4_resign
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


def _flow(query: str = "", extra: dict[str, str] | None = None) -> Any:
    headers = {"host": HOST, "x-amz-date": AMZ_DATE,
               "x-amz-security-token": "client-session", **(extra or {})}
    request = SimpleNamespace(method="POST", host=HOST,
                              path="/" + (f"?{query}" if query else ""),
                              content=b"Action=GetCallerIdentity", headers=headers)
    return SimpleNamespace(request=request)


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

    def test_a_request_without_x_amz_date_or_host_still_signs(self) -> None:
        headers = {"authorization": _client_auth()}
        sigv4.resign("GET", HOST, "/", "", headers, b"", REAL_AKID, REAL_SECRET, "")
        self.assertTrue(headers["authorization"].startswith(
            f"AWS4-HMAC-SHA256 Credential={REAL_AKID}/{DATE}/"))
        self.assertIn("host", headers["authorization"])  # signed over the route's host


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
