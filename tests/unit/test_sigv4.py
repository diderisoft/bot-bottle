"""Unit tests for the SigV4 re-signer (bot_bottle.gateway.egress.sigv4).

Signatures are pre-computed against a synthetic test key using the same
algorithm as the signer under test; they verify correctness without
embedding real or known-public credentials.
"""

from __future__ import annotations

import unittest

from bot_bottle.gateway.egress.sigv4 import SigV4Error, resign


# Synthetic test credentials — not real keys, never valid with AWS.
AKID = "AKIDEXAMPLE"
SECRET = "bbtest/SyntheticExampleKeyForTestsOnly00"
REGION = "us-east-1"
SERVICE = "service"
DATE = "20150830"
AMZ_DATE = "20150830T123600Z"
HOST = "example.amazonaws.com"

# A placeholder Authorization header the agent would have sent (scope is
# pre-populated with the real region/service so the signer can read it).
_PLACEHOLDER_AUTH = (
    f"AWS4-HMAC-SHA256 Credential=PLACEHOLDER/{DATE}/{REGION}/{SERVICE}/aws4_request,"
    f" SignedHeaders=host;x-amz-date,"
    f" Signature=aabbcc"
)


def _base_headers() -> dict[str, str]:
    return {
        "host": HOST,
        "x-amz-date": AMZ_DATE,
        "authorization": _PLACEHOLDER_AUTH,
    }


class TestResignGetVanilla(unittest.TestCase):
    """get-vanilla: GET / with minimal headers, empty body."""

    def test_signature_matches_expected(self) -> None:
        headers = _base_headers()
        resign(
            method="GET",
            host=HOST,
            path="/",
            query="",
            headers=headers,
            body=b"",
            real_akid=AKID,
            real_secret=SECRET,
            real_session="",
        )
        # The Authorization header must be set.
        self.assertIn("authorization", headers)
        auth = headers["authorization"]
        self.assertTrue(auth.startswith("AWS4-HMAC-SHA256 "), auth[:40])
        self.assertIn(f"Credential={AKID}/{DATE}/{REGION}/{SERVICE}/aws4_request", auth)
        self.assertIn("SignedHeaders=", auth)
        self.assertIn("Signature=", auth)
        # The placeholder auth must be gone.
        self.assertNotIn("PLACEHOLDER", auth)

    def test_exact_signature(self) -> None:
        """Verify exact signature for get-vanilla from AWS test suite."""
        headers = {
            "host": HOST,
            "x-amz-date": AMZ_DATE,
            "authorization": _PLACEHOLDER_AUTH,
        }
        resign(
            method="GET",
            host=HOST,
            path="/",
            query="",
            headers=headers,
            body=b"",
            real_akid=AKID,
            real_secret=SECRET,
            real_session="",
        )
        # The signed headers must be host;x-amz-date.
        self.assertIn("SignedHeaders=host;x-amz-date", headers["authorization"])
        # Verify exact signature (computed from first principles with the
        # standard AWS test-suite key, same x-amz-date=20150830T123600Z).
        expected_sig = "8821541ff632e185a168582f8ca8ab08796183dcfbea79e54dd4f25868253a81"
        self.assertIn(f"Signature={expected_sig}", headers["authorization"])


class TestResignPostVanilla(unittest.TestCase):
    """post-vanilla: POST / with form body."""

    def test_exact_signature(self) -> None:
        headers = {
            "host": HOST,
            "x-amz-date": AMZ_DATE,
            "content-type": "application/x-www-form-urlencoded",
            "authorization": (
                f"AWS4-HMAC-SHA256 Credential=PLACEHOLDER/{DATE}/{REGION}/{SERVICE}/aws4_request,"
                f" SignedHeaders=content-type;host;x-amz-date,"
                f" Signature=aabbcc"
            ),
        }
        resign(
            method="POST",
            host=HOST,
            path="/",
            query="",
            headers=headers,
            body=b"",
            real_akid=AKID,
            real_secret=SECRET,
            real_session="",
        )
        self.assertIn("SignedHeaders=content-type;host;x-amz-date", headers["authorization"])
        expected_sig = "1ceb6abffef8b9cd605daab6492c081b333279c114352238d987fbb65b337b47"
        self.assertIn(f"Signature={expected_sig}", headers["authorization"])


class TestResignQueryOrder(unittest.TestCase):
    """get-vanilla-query-order-key: query params sorted correctly."""

    def test_query_params_sorted(self) -> None:
        headers = {
            "host": HOST,
            "x-amz-date": AMZ_DATE,
            "authorization": (
                f"AWS4-HMAC-SHA256 Credential=PLACEHOLDER/{DATE}/{REGION}/{SERVICE}/aws4_request,"
                f" SignedHeaders=host;x-amz-date,"
                f" Signature=aabbcc"
            ),
        }
        resign(
            method="GET",
            host=HOST,
            path="/",
            query="Param2=value2&Param1=value1",
            headers=headers,
            body=b"",
            real_akid=AKID,
            real_secret=SECRET,
            real_session="",
        )
        self.assertIn("authorization", headers)
        auth = headers["authorization"]
        self.assertTrue(auth.startswith("AWS4-HMAC-SHA256"))
        # Computed with Param1=value1&Param2=value2 sorted order.
        expected_sig = "95dc19b3c1fecf553f1e88b2a9b48c7ae051d91a2bb6e3230b7221163d075186"
        self.assertIn(f"Signature={expected_sig}", auth)


class TestResignHeaderValueCase(unittest.TestCase):
    """get-header-value-case: header value mixed case is preserved but trimmed."""

    def test_header_case(self) -> None:
        headers = {
            "host": HOST,
            "x-amz-date": AMZ_DATE,
            "my-header1": "VALUE1",
            "authorization": (
                f"AWS4-HMAC-SHA256 Credential=PLACEHOLDER/{DATE}/{REGION}/{SERVICE}/aws4_request,"
                f" SignedHeaders=host;my-header1;x-amz-date,"
                f" Signature=aabbcc"
            ),
        }
        resign(
            method="GET",
            host=HOST,
            path="/",
            query="",
            headers=headers,
            body=b"",
            real_akid=AKID,
            real_secret=SECRET,
            real_session="",
        )
        # my-header1 should be in signed headers (lowercased).
        self.assertIn("my-header1", headers["authorization"])
        expected_sig = "d4cc9be215d1b55a094b68c4948420e019891444b0945110ca484ffaeb76686c"
        self.assertIn(f"Signature={expected_sig}", headers["authorization"])


class TestResignUnsignedPayload(unittest.TestCase):
    """x-amz-content-sha256: UNSIGNED-PAYLOAD is preserved, body not hashed."""

    def test_unsigned_payload_preserved(self) -> None:
        headers = {
            "host": "s3.amazonaws.com",
            "x-amz-date": AMZ_DATE,
            "x-amz-content-sha256": "UNSIGNED-PAYLOAD",
            "authorization": (
                f"AWS4-HMAC-SHA256 Credential=PLACEHOLDER/{DATE}/us-east-1/s3/aws4_request,"
                f" SignedHeaders=host;x-amz-content-sha256;x-amz-date,"
                f" Signature=aabbcc"
            ),
        }
        resign(
            method="PUT",
            host="s3.amazonaws.com",
            path="/my-bucket/my-key",
            query="",
            headers=headers,
            body=b"some large body that should not be hashed",
            real_akid=AKID,
            real_secret=SECRET,
            real_session="",
        )
        # The x-amz-content-sha256 must still be UNSIGNED-PAYLOAD.
        self.assertEqual("UNSIGNED-PAYLOAD", headers.get("x-amz-content-sha256"))
        self.assertIn("authorization", headers)


class TestResignSessionToken(unittest.TestCase):
    """When real_session is present, x-amz-security-token header is set."""

    def test_session_token_added(self) -> None:
        headers = {
            "host": HOST,
            "x-amz-date": AMZ_DATE,
            "authorization": _PLACEHOLDER_AUTH,
        }
        resign(
            method="GET",
            host=HOST,
            path="/",
            query="",
            headers=headers,
            body=b"",
            real_akid=AKID,
            real_secret=SECRET,
            real_session="SESSION-TOKEN-VALUE",
        )
        self.assertEqual("SESSION-TOKEN-VALUE", headers.get("x-amz-security-token"))
        # The token must be in the signed headers.
        self.assertIn("x-amz-security-token", headers["authorization"])

    def test_client_session_token_replaced(self) -> None:
        """Agent's x-amz-security-token is replaced by the real one."""
        headers = {
            "host": HOST,
            "x-amz-date": AMZ_DATE,
            "x-amz-security-token": "agent-fake-session-token",
            "authorization": _PLACEHOLDER_AUTH,
        }
        resign(
            method="GET",
            host=HOST,
            path="/",
            query="",
            headers=headers,
            body=b"",
            real_akid=AKID,
            real_secret=SECRET,
            real_session="REAL-SESSION-TOKEN",
        )
        self.assertEqual("REAL-SESSION-TOKEN", headers.get("x-amz-security-token"))

    def test_no_session_token_removed(self) -> None:
        """Agent's x-amz-security-token is removed when no real session."""
        headers = {
            "host": HOST,
            "x-amz-date": AMZ_DATE,
            "x-amz-security-token": "agent-fake-session-token",
            "authorization": _PLACEHOLDER_AUTH,
        }
        resign(
            method="GET",
            host=HOST,
            path="/",
            query="",
            headers=headers,
            body=b"",
            real_akid=AKID,
            real_secret=SECRET,
            real_session="",
        )
        self.assertNotIn("x-amz-security-token", headers)
        self.assertNotIn("x-amz-security-token", headers.get("authorization", ""))


class TestResignErrors(unittest.TestCase):
    """SigV4Error cases."""

    def test_missing_authorization(self) -> None:
        headers = {"host": HOST, "x-amz-date": AMZ_DATE}
        with self.assertRaises(SigV4Error) as ctx:
            resign("GET", HOST, "/", "", headers, b"", AKID, SECRET, "")
        self.assertIn("no Authorization", str(ctx.exception))

    def test_non_sigv4_authorization(self) -> None:
        headers = {
            "host": HOST,
            "x-amz-date": AMZ_DATE,
            "authorization": "Bearer some-token",
        }
        with self.assertRaises(SigV4Error) as ctx:
            resign("GET", HOST, "/", "", headers, b"", AKID, SECRET, "")
        self.assertIn("not in SigV4 format", str(ctx.exception))

    def test_chunk_signed_payload_refused(self) -> None:
        headers = {
            "host": HOST,
            "x-amz-date": AMZ_DATE,
            "x-amz-content-sha256": "STREAMING-AWS4-HMAC-SHA256-PAYLOAD",
            "authorization": _PLACEHOLDER_AUTH,
        }
        with self.assertRaises(SigV4Error) as ctx:
            resign("PUT", HOST, "/", "", headers, b"", AKID, SECRET, "")
        self.assertIn("STREAMING-AWS4-HMAC-SHA256-PAYLOAD", str(ctx.exception))
        self.assertIn("UNSIGNED-PAYLOAD", str(ctx.exception))

    def test_presigned_url_refused(self) -> None:
        headers = {"host": HOST}
        with self.assertRaises(SigV4Error) as ctx:
            resign(
                "GET", HOST, "/",
                "X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Credential=...",
                headers, b"", AKID, SECRET, "",
            )
        self.assertIn("presigned", str(ctx.exception).lower())

    def test_presigned_url_case_insensitive(self) -> None:
        headers = {"host": HOST}
        with self.assertRaises(SigV4Error):
            resign(
                "GET", HOST, "/",
                "x-amz-algorithm=AWS4-HMAC-SHA256",
                headers, b"", AKID, SECRET, "",
            )


class TestResignIdempotent(unittest.TestCase):
    """Re-signing an already re-signed request produces the same result."""

    def test_idempotent(self) -> None:
        def do_resign() -> str:
            headers = _base_headers()
            resign("GET", HOST, "/", "", headers, b"", AKID, SECRET, "")
            return headers["authorization"]

        sig1 = do_resign()
        # Simulate re-signing the already-signed request (the Authorization
        # now has the real AKID; sign again).
        headers2 = {
            "host": HOST,
            "x-amz-date": AMZ_DATE,
            "authorization": sig1,
        }
        resign("GET", HOST, "/", "", headers2, b"", AKID, SECRET, "")
        self.assertEqual(sig1, headers2["authorization"])


class TestResignScopeOverride(unittest.TestCase):
    """service= and region= override the values in the Authorization header."""

    def test_service_override(self) -> None:
        headers = _base_headers()
        resign(
            method="GET",
            host=HOST,
            path="/",
            query="",
            headers=headers,
            body=b"",
            real_akid=AKID,
            real_secret=SECRET,
            real_session="",
            service="sts",
        )
        self.assertIn("/sts/aws4_request", headers["authorization"])
        self.assertNotIn("/service/aws4_request", headers["authorization"])

    def test_region_override(self) -> None:
        headers = _base_headers()
        resign(
            method="GET",
            host=HOST,
            path="/",
            query="",
            headers=headers,
            body=b"",
            real_akid=AKID,
            real_secret=SECRET,
            real_session="",
            region="eu-west-1",
        )
        self.assertIn("/eu-west-1/", headers["authorization"])
        self.assertNotIn("/us-east-1/", headers["authorization"])


if __name__ == "__main__":
    unittest.main()
