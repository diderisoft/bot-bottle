"""Unit tests for aws-sigv4 gateway behaviour (chunks 2-4 of PRD 0096).

Tests:
- Schema: aws-sigv4 routes parse and serialize correctly.
- Matching: aws-sigv4 routes return forward (not block) when AKID env is set.
- Request pipeline: sigv4_resign=True when route is aws-sigv4.
- Request pipeline: sigv4_credentials contains the values from env.
- Placeholder AKID check: foreign AKID is refused (403).
- Presigned URL refused.
- Session token added to headers when present.
- Missing Authorization header refused.
- Existing bearer/token routes unaffected.
"""

from __future__ import annotations

import unittest
from unittest.mock import MagicMock

from bot_bottle.gateway.egress.schema import load_config, route_to_yaml_dict
from bot_bottle.gateway.egress.types import ANY_REQUEST, Config, Route
from bot_bottle.gateway.egress.matching import decide
from bot_bottle.gateway.egress.request_pipeline import (
    evaluate_route_policy,
    RoutePolicyResult,
)
from bot_bottle.gateway.egress.sigv4 import SigV4Error, resign


# Synthetic test values — not real credentials.
AKID = "TESTAKID00000001"
SECRET = "testsecret-not-a-real-aws-key-xyzzy123"
SESSION = "test-session-token-not-real"
PLACEHOLDER_AKID = "BBPLACEHOLDER000001"
HOST = "s3.amazonaws.com"

# A placeholder Authorization header signed by the agent.
_PLACEHOLDER_AUTH = (
    f"AWS4-HMAC-SHA256 Credential={PLACEHOLDER_AKID}/20150830/us-east-1/s3/aws4_request,"
    f" SignedHeaders=host;x-amz-date,"
    f" Signature=aabbcc"
)

_REAL_AUTH_PREFIX = f"AWS4-HMAC-SHA256 Credential={AKID}/"


def _make_sigv4_route(**kwargs: object) -> Route:
    """Build an aws-sigv4 Route with the standard test fields."""
    defaults: dict[str, object] = {
        "host": HOST,
        "auth_scheme": "aws-sigv4",
        "token_env": "EGRESS_TOKEN_0_AKID",
        "aws_secret_env": "EGRESS_TOKEN_0_SECRET",
        "aws_session_env": "EGRESS_TOKEN_0_SESSION",
        "aws_placeholder_env": "BB_SIGV4_PLACEHOLDER_AKID",
        "matches": ANY_REQUEST,
    }
    defaults.update(kwargs)
    return Route(**defaults)  # type: ignore[arg-type]


def _make_env(
    akid: str = AKID,
    secret: str = SECRET,
    session: str = "",
    placeholder: str = PLACEHOLDER_AKID,
) -> dict[str, str]:
    env: dict[str, str] = {
        "EGRESS_TOKEN_0_AKID": akid,
        "EGRESS_TOKEN_0_SECRET": secret,
        "BB_SIGV4_PLACEHOLDER_AKID": placeholder,
    }
    if session:
        env["EGRESS_TOKEN_0_SESSION"] = session
    return env


# ---------------------------------------------------------------------------
# Schema tests
# ---------------------------------------------------------------------------

class TestSigV4Schema(unittest.TestCase):

    def test_parse_aws_sigv4_route(self) -> None:
        """aws-sigv4 routes parse successfully from YAML."""
        yaml = f"""
routes:
  - host: {HOST}
    inspect:
      auth_scheme: aws-sigv4
      token_env: EGRESS_TOKEN_0_AKID
      aws_secret_env: EGRESS_TOKEN_0_SECRET
      aws_session_env: EGRESS_TOKEN_0_SESSION
      aws_placeholder_env: BB_SIGV4_PLACEHOLDER_AKID
"""
        cfg = load_config(yaml)
        self.assertEqual(1, len(cfg.routes))
        r = cfg.routes[0]
        self.assertEqual("aws-sigv4", r.auth_scheme)
        self.assertEqual("EGRESS_TOKEN_0_AKID", r.token_env)
        self.assertEqual("EGRESS_TOKEN_0_SECRET", r.aws_secret_env)
        self.assertEqual("EGRESS_TOKEN_0_SESSION", r.aws_session_env)
        self.assertEqual("BB_SIGV4_PLACEHOLDER_AKID", r.aws_placeholder_env)
        self.assertTrue(r.injects_auth)

    def test_route_to_yaml_dict_includes_sigv4_fields(self) -> None:
        """route_to_yaml_dict serializes aws-sigv4 supplementary fields."""
        route = _make_sigv4_route()
        d = route_to_yaml_dict(route)
        inspect = d.get("inspect", {})
        assert isinstance(inspect, dict)
        self.assertEqual("aws-sigv4", inspect.get("auth_scheme"))
        self.assertEqual("EGRESS_TOKEN_0_AKID", inspect.get("token_env"))
        self.assertEqual("EGRESS_TOKEN_0_SECRET", inspect.get("aws_secret_env"))
        self.assertEqual("EGRESS_TOKEN_0_SESSION", inspect.get("aws_session_env"))
        self.assertEqual("BB_SIGV4_PLACEHOLDER_AKID", inspect.get("aws_placeholder_env"))

    def test_round_trip(self) -> None:
        """A sigv4 route parses then serializes back to the same values."""
        yaml = f"""
routes:
  - host: {HOST}
    inspect:
      auth_scheme: aws-sigv4
      token_env: EGRESS_TOKEN_0_AKID
      aws_secret_env: EGRESS_TOKEN_0_SECRET
      aws_session_env: EGRESS_TOKEN_0_SESSION
      aws_placeholder_env: BB_SIGV4_PLACEHOLDER_AKID
"""
        cfg = load_config(yaml)
        d = route_to_yaml_dict(cfg.routes[0])
        # Re-parse from the serialized form:
        import json  # pylint: disable=import-outside-toplevel
        from bot_bottle.gateway.egress.schema import parse_routes  # pylint: disable=import-outside-toplevel
        routes2 = parse_routes(json.loads(json.dumps({"routes": [d]})))
        r = routes2[0]
        self.assertEqual("EGRESS_TOKEN_0_SECRET", r.aws_secret_env)
        self.assertEqual("EGRESS_TOKEN_0_SESSION", r.aws_session_env)
        self.assertEqual("BB_SIGV4_PLACEHOLDER_AKID", r.aws_placeholder_env)

    def test_non_sigv4_route_defaults(self) -> None:
        """Non-sigv4 routes default aws_ fields to empty string."""
        yaml = """
routes:
  - host: api.example.com
    inspect:
      auth_scheme: Bearer
      token_env: MY_TOKEN
"""
        cfg = load_config(yaml)
        r = cfg.routes[0]
        self.assertEqual("", r.aws_secret_env)
        self.assertEqual("", r.aws_session_env)
        self.assertEqual("", r.aws_placeholder_env)


# ---------------------------------------------------------------------------
# Matching tests
# ---------------------------------------------------------------------------

class TestSigV4Matching(unittest.TestCase):

    def test_sigv4_route_forwards_when_akid_set(self) -> None:
        """decide() returns forward for a valid aws-sigv4 route."""
        route = _make_sigv4_route()
        decision = decide(
            (route,),
            HOST,
            "/my-bucket/key",
            _make_env(),
            request_method="PUT",
        )
        self.assertEqual("forward", decision.action)
        # inject_authorization is NOT set for aws-sigv4 (re-signing handled later).
        self.assertIsNone(decision.inject_authorization)

    def test_sigv4_route_blocks_when_akid_missing(self) -> None:
        """decide() blocks if the AKID token_env is unset."""
        route = _make_sigv4_route()
        decision = decide(
            (route,),
            HOST,
            "/",
            {},  # empty env
            request_method="GET",
        )
        self.assertEqual("block", decision.action)
        self.assertIn("AKID", decision.reason)


# ---------------------------------------------------------------------------
# Request pipeline tests
# ---------------------------------------------------------------------------

class TestSigV4RequestPipeline(unittest.TestCase):

    def _evaluate(
        self,
        route: Route,
        env: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
        method: str = "GET",
        path: str = "/",
    ) -> RoutePolicyResult:
        config = Config(routes=(route,))
        return evaluate_route_policy(
            config,
            route,
            host=route.host,
            request_path=path,
            method=method,
            headers=headers or {"authorization": _PLACEHOLDER_AUTH},
            env=env or _make_env(),
        )

    def test_sigv4_resign_true(self) -> None:
        """evaluate_route_policy sets sigv4_resign=True for aws-sigv4 routes."""
        route = _make_sigv4_route()
        result = self._evaluate(route)
        self.assertTrue(result.sigv4_resign)

    def test_sigv4_inject_authorization_is_none(self) -> None:
        """inject_authorization is not set for aws-sigv4 routes."""
        route = _make_sigv4_route()
        result = self._evaluate(route)
        self.assertIsNone(result.inject_authorization)

    def test_sigv4_credentials_populated(self) -> None:
        """sigv4_credentials contains (akid, secret, session) from env."""
        route = _make_sigv4_route()
        env = _make_env(akid=AKID, secret=SECRET, session=SESSION)
        result = self._evaluate(route, env=env)
        self.assertEqual((AKID, SECRET, SESSION), result.sigv4_credentials)

    def test_sigv4_no_session_token(self) -> None:
        """session_token is '' when EGRESS_TOKEN_0_SESSION is unset."""
        route = _make_sigv4_route()
        env = _make_env()  # no session
        result = self._evaluate(route, env=env)
        akid, secret, session = result.sigv4_credentials
        self.assertEqual(AKID, akid)
        self.assertEqual(SECRET, secret)
        self.assertEqual("", session)

    def test_sigv4_placeholder_populated(self) -> None:
        """sigv4_placeholder contains the placeholder AKID from env."""
        route = _make_sigv4_route()
        env = _make_env(placeholder=PLACEHOLDER_AKID)
        result = self._evaluate(route, env=env)
        self.assertEqual(PLACEHOLDER_AKID, result.sigv4_placeholder)

    def test_strip_authorization_true(self) -> None:
        """Agent auth headers are stripped even for sigv4 routes."""
        route = _make_sigv4_route()
        result = self._evaluate(route)
        self.assertTrue(result.strip_authorization)
        self.assertIn("authorization", result.strip_headers)

    def test_non_sigv4_route_unaffected(self) -> None:
        """Bearer routes still produce inject_authorization, not sigv4_resign."""
        route = Route(
            host="api.example.com",
            auth_scheme="Bearer",
            token_env="API_TOKEN",
            matches=ANY_REQUEST,
        )
        config = Config(routes=(route,))
        result = evaluate_route_policy(
            config,
            route,
            host="api.example.com",
            request_path="/v1/chat",
            method="POST",
            headers={"authorization": "Bearer old-token"},
            env={"API_TOKEN": "gateway-token"},
        )
        self.assertFalse(result.sigv4_resign)
        self.assertEqual("Bearer gateway-token", result.inject_authorization)


# ---------------------------------------------------------------------------
# End-to-end sigv4 re-sign tests (sigv4.resign directly)
# ---------------------------------------------------------------------------

class TestSigV4ResignIntegration(unittest.TestCase):
    """Test the resign function directly for the gateway flow."""

    def test_resign_replaces_placeholder_with_real_akid(self) -> None:
        headers = {
            "host": HOST,
            "x-amz-date": "20150830T123600Z",
            "authorization": _PLACEHOLDER_AUTH,
        }
        resign(
            method="PUT",
            host=HOST,
            path="/my-bucket/my-key",
            query="",
            headers=headers,
            body=b"some body content",
            real_akid=AKID,
            real_secret=SECRET,
            real_session="",
        )
        auth = headers["authorization"]
        self.assertIn(f"Credential={AKID}/", auth)
        self.assertNotIn(PLACEHOLDER_AKID, auth)

    def test_resign_with_session_token(self) -> None:
        headers = {
            "host": HOST,
            "x-amz-date": "20150830T123600Z",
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
            real_session=SESSION,
        )
        self.assertEqual(SESSION, headers.get("x-amz-security-token"))
        self.assertIn("x-amz-security-token", headers["authorization"])

    def test_resign_refuses_presigned_url(self) -> None:
        headers = {"host": HOST}
        with self.assertRaises(SigV4Error) as ctx:
            resign(
                method="GET",
                host=HOST,
                path="/my-bucket/my-key",
                query="X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Credential=...",
                headers=headers,
                body=b"",
                real_akid=AKID,
                real_secret=SECRET,
                real_session="",
            )
        self.assertIn("presigned", str(ctx.exception).lower())

    def test_resign_refuses_missing_auth(self) -> None:
        headers = {
            "host": HOST,
            "x-amz-date": "20150830T123600Z",
        }
        with self.assertRaises(SigV4Error) as ctx:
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
        self.assertIn("no Authorization", str(ctx.exception))

    def test_resign_refuses_chunk_signed(self) -> None:
        headers = {
            "host": HOST,
            "x-amz-date": "20150830T123600Z",
            "x-amz-content-sha256": "STREAMING-AWS4-HMAC-SHA256-PAYLOAD",
            "authorization": _PLACEHOLDER_AUTH,
        }
        with self.assertRaises(SigV4Error) as ctx:
            resign(
                method="PUT",
                host=HOST,
                path="/my-bucket/my-key",
                query="",
                headers=headers,
                body=b"",
                real_akid=AKID,
                real_secret=SECRET,
                real_session="",
            )
        self.assertIn("STREAMING-AWS4-HMAC-SHA256-PAYLOAD", str(ctx.exception))

    def test_resign_unsigned_payload(self) -> None:
        """UNSIGNED-PAYLOAD is kept as-is; body is not hashed."""
        headers = {
            "host": HOST,
            "x-amz-date": "20150830T123600Z",
            "x-amz-content-sha256": "UNSIGNED-PAYLOAD",
            "authorization": _PLACEHOLDER_AUTH,
        }
        resign(
            method="PUT",
            host=HOST,
            path="/my-bucket/key",
            query="",
            headers=headers,
            body=b"huge body that must not be sha256'd",
            real_akid=AKID,
            real_secret=SECRET,
            real_session="",
        )
        self.assertEqual("UNSIGNED-PAYLOAD", headers.get("x-amz-content-sha256"))
        self.assertIn(AKID, headers["authorization"])


if __name__ == "__main__":
    unittest.main()
