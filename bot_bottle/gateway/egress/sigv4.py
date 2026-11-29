"""AWS SigV4 request re-signer for the egress gateway.

Stdlib only: hmac, hashlib, urllib.parse, re, datetime.

Public API
----------
resign(method, host, path, query, headers, body,
       real_akid, real_secret, real_session, *, service, region) -> None

Re-signs an AWS SigV4 request in-place (sets headers["authorization"] and
removes the old one). Reads the existing scope (date/region/service) from
the Authorization header sent by the agent.

SigV4Error is raised for any condition that should produce a 403.
"""

from __future__ import annotations

import hashlib
import hmac
import re
from urllib.parse import parse_qsl, unquote


class SigV4Error(Exception):
    """Raised when the request cannot be re-signed: tells the gateway to 403."""


# Characters that MUST NOT be percent-encoded in a URI path/query value.
_UNRESERVED = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    "abcdefghijklmnopqrstuvwxyz"
    "0123456789"
    "-_.~"
)

# Regex matching a valid SigV4 Authorization header.
# AWS4-HMAC-SHA256 Credential=AKID/date/region/service/aws4_request,
# SignedHeaders=hdr1;hdr2;..., Signature=hex
# Services that sign the path encoded once (S3 and its variants).
_S3_SERVICES = frozenset({"s3", "s3-object-lambda", "s3express", "s3-outposts"})

_AUTH_RE = re.compile(
    r"^AWS4-HMAC-SHA256\s+"
    r"Credential=(?P<akid>[^/]+)/(?P<date>\d{8})/(?P<region>[^/]+)/(?P<service>[^/]+)/aws4_request\s*,\s*"
    r"SignedHeaders=(?P<signed_headers>[a-z0-9;:-]+)\s*,\s*"
    r"Signature=(?P<signature>[0-9a-f]+)$"
)

# Presigned URL detection
_PRESIGNED_ALG = re.compile(r"(?i)(^|&)X-Amz-Algorithm=")


def _uri_encode(value: str, *, double_encode: bool = True) -> str:
    """Percent-encode a string per SigV4 rules.

    For S3 paths (double_encode=False) we do NOT double-encode existing
    percent-encoded sequences. For everything else we encode them again.
    """
    if double_encode:
        # Encode every byte that is not unreserved.
        out = []
        for ch in value:
            if ch in _UNRESERVED:
                out.append(ch)
            else:
                # Encode each byte of the UTF-8 representation.
                for byte in ch.encode("utf-8"):
                    out.append(f"%{byte:02X}")
        return "".join(out)
    else:
        # S3 mode: decode then re-encode, preserving single encoding.
        decoded = unquote(value)
        out = []
        for ch in decoded:
            if ch in _UNRESERVED:
                out.append(ch)
            else:
                for byte in ch.encode("utf-8"):
                    out.append(f"%{byte:02X}")
        return "".join(out)


def _canonical_uri(path: str, *, double_encode_path: bool = True) -> str:
    """Canonical URI path: encode each segment."""
    if not path:
        return "/"
    # Normalize but do not resolve ".." — let the upstream handle that.
    # Encode path segments but NOT the "/" separators.
    encoded = "/".join(
        _uri_encode(seg, double_encode=double_encode_path)
        for seg in path.split("/")
    )
    return encoded or "/"


def _canonical_query(query: str) -> str:
    """Canonical query string: sort by key then value, URL-encode each."""
    if not query:
        return ""
    # Parse allowing multiple values for the same key.
    pairs = parse_qsl(query, keep_blank_values=True)
    # Sort by encoded key, then encoded value.
    encoded = [
        (_uri_encode(k), _uri_encode(v))
        for k, v in pairs
    ]
    encoded.sort()
    return "&".join(f"{k}={v}" for k, v in encoded)


def _canonical_headers(headers: dict[str, str]) -> tuple[str, str]:
    """Canonical headers string and signed-headers list.

    Returns (canonical_headers_str, signed_headers_str) where:
    - canonical_headers_str has one "name:value\\n" per header, sorted.
    - signed_headers_str is the ';'-joined sorted lowercase names.
    """
    normed: dict[str, str] = {}
    for name, value in headers.items():
        normed[name.lower()] = " ".join(value.split())
    sorted_names = sorted(normed)
    canon = "".join(f"{n}:{normed[n]}\n" for n in sorted_names)
    signed = ";".join(sorted_names)
    return canon, signed


def _payload_hash(headers: dict[str, str], body: bytes) -> str:
    """The x-amz-content-sha256 value or the hex SHA-256 of body."""
    existing = headers.get("x-amz-content-sha256", "")
    if existing in ("UNSIGNED-PAYLOAD", "STREAMING-UNSIGNED-PAYLOAD-TRAILER"):
        return existing
    # Every other STREAMING-* form (HMAC or ECDSA, with or without a trailer)
    # signs each chunk with the agent's key, which can't be re-signed here.
    if existing.startswith("STREAMING-"):
        raise SigV4Error(
            f"aws-sigv4: chunk-signed payloads ({existing}) "
            "are not supported at the egress gateway. Use UNSIGNED-PAYLOAD instead: "
            "set aws_request_checksum_calculation=when_required and "
            "aws_response_checksum_validation=when_required in your AWS config, "
            "or pass checksum_algorithm=None to the SDK call."
        )
    return hashlib.sha256(body).hexdigest()


def _hmac_sha256(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def _signing_key(secret: str, date: str, region: str, service: str) -> bytes:
    """Derive the SigV4 signing key."""
    k_date = _hmac_sha256(("AWS4" + secret).encode("utf-8"), date)
    k_region = _hmac_sha256(k_date, region)
    k_service = _hmac_sha256(k_region, service)
    k_signing = _hmac_sha256(k_service, "aws4_request")
    return k_signing


def resign(
    method: str,
    host: str,
    path: str,
    query: str,
    headers: dict[str, str],
    body: bytes,
    real_akid: str,
    real_secret: str,
    real_session: str,
    *,
    service: str | None = None,
    region: str | None = None,
    double_encode_path: bool | None = None,
) -> None:
    """Re-sign a SigV4 request in-place.

    Reads the scope (date/region/service) from the existing Authorization
    header. Sets headers["authorization"] to the new signature. The
    caller must apply the returned header dict back onto the flow (or the
    dict passed in is already the live one, since it is mutated).

    Raises SigV4Error for any condition that cannot be re-signed.
    """
    # --- guard against presigned URLs ---
    if _PRESIGNED_ALG.search(query):
        raise SigV4Error(
            "aws-sigv4: presigned URLs (X-Amz-Algorithm in query) are not "
            "supported at the egress gateway; use standard request signing instead."
        )

    # --- parse existing Authorization header ---
    existing_auth = headers.get("authorization", "")
    if not existing_auth:
        raise SigV4Error(
            "aws-sigv4: request has no Authorization header; the agent must sign "
            "requests with the placeholder AKID before sending them through egress."
        )

    m = _AUTH_RE.match(existing_auth.strip())
    if m is None:
        raise SigV4Error(
            f"aws-sigv4: Authorization header is not in SigV4 format "
            f"(expected AWS4-HMAC-SHA256 Credential=…): {existing_auth[:80]!r}"
        )

    scope_date = m.group("date")
    scope_region = region or m.group("region")
    scope_service = service or m.group("service")
    if double_encode_path is None:
        # S3 signs the path as sent, encoded once; every other service
        # encodes it again (the SigV4 spec's exception).
        double_encode_path = scope_service not in _S3_SERVICES

    # --- build the datetime strings ---
    # Use the date from the scope (which came from the agent) so the
    # re-signed request matches the x-amz-date header the agent sent.
    # If we used now() we'd diverge from the x-amz-date the agent embedded
    # and the server would reject us.
    amz_date = next((v for k, v in headers.items() if k.lower() == "x-amz-date"), "")
    if len(amz_date) != 16 or not amz_date.startswith(scope_date):
        # A made-up time would be signed but not sent, and AWS refuses that.
        raise SigV4Error(
            "aws-sigv4: the request needs an x-amz-date header (YYYYMMDDTHHMMSSZ) "
            "on its Authorization header's scope date")

    # --- normalize headers for signing ---
    # Work on a copy: lowercase all names for the canonical form.
    sign_headers: dict[str, str] = {}
    for k, v in headers.items():
        sign_headers[k.lower()] = v

    # Ensure host is in headers for signing.
    if "host" not in sign_headers:
        sign_headers["host"] = host

    # Remove the old authorization header (we'll replace it).
    sign_headers.pop("authorization", None)

    # Handle session token: remove any the client sent; add the real one.
    sign_headers.pop("x-amz-security-token", None)
    if real_session:
        sign_headers["x-amz-security-token"] = real_session

    # --- compute payload hash ---
    payload_hash = _payload_hash(sign_headers, body)

    # Update x-amz-content-sha256 if it was present.
    if "x-amz-content-sha256" in sign_headers:
        sign_headers["x-amz-content-sha256"] = payload_hash

    # --- build canonical request ---
    canonical_uri = _canonical_uri(path, double_encode_path=double_encode_path)
    canonical_query_str = _canonical_query(query)
    canonical_headers_str, signed_headers = _canonical_headers(sign_headers)

    canonical_request = "\n".join([
        method.upper(),
        canonical_uri,
        canonical_query_str,
        canonical_headers_str,
        signed_headers,
        payload_hash,
    ])

    # --- string to sign ---
    scope = f"{scope_date}/{scope_region}/{scope_service}/aws4_request"
    cr_hash = hashlib.sha256(canonical_request.encode("utf-8")).hexdigest()
    string_to_sign = "\n".join([
        "AWS4-HMAC-SHA256",
        amz_date,
        scope,
        cr_hash,
    ])

    # --- signing key & signature ---
    key = _signing_key(real_secret, scope_date, scope_region, scope_service)
    sig = hmac.new(key, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()

    # --- build Authorization header ---
    auth_header = (
        f"AWS4-HMAC-SHA256 Credential={real_akid}/{scope},"
        f" SignedHeaders={signed_headers},"
        f" Signature={sig}"
    )

    # --- write back to the caller's dict ---
    # We need to update the original headers dict (which may have mixed case)
    # with the sign_headers changes (lowercase). We do this by:
    # 1. Removing keys that sign_headers removed (authorization, x-amz-security-token)
    # 2. Setting new/updated keys
    # 3. Setting the new authorization header
    removed_keys = set()
    removed_keys.add("authorization")
    if not real_session:
        removed_keys.add("x-amz-security-token")

    # Remove headers that were stripped (case-insensitive).
    for k in list(headers.keys()):
        if k.lower() in removed_keys:
            del headers[k]

    # Apply session token if added.
    if real_session:
        # Find existing x-amz-security-token (any case) and update it; or add.
        found = False
        for k in list(headers.keys()):
            if k.lower() == "x-amz-security-token":
                headers[k] = real_session
                found = True
                break
        if not found:
            headers["x-amz-security-token"] = real_session

    # The payload hash signed is the one sent (the agent's may not match the
    # body, as sent).
    for k in list(headers.keys()):
        if k.lower() == "x-amz-content-sha256":
            headers[k] = payload_hash

    # Set the new Authorization header.
    headers["authorization"] = auth_header
