"""aws-sigv4 re-signing helper for the egress addon (PRD 0096).

Extracted from addon.py to stay within the runtime module size ceiling.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from mitmproxy import http  # type: ignore[import-not-found]

    from .request_pipeline import RoutePolicyResult

# The real session token, kept on a flow re-signed with it, so the
# response's echo of it (an S3 SignatureDoesNotMatch body carries the
# canonical request) is redacted before the agent sees it.
_SESSION_KEY = "bot_bottle.sigv4_session"
_AKID_RE = re.compile(r"Credential=([^/,\s]+)/")


def apply_sigv4_resign(
    flow: "http.HTTPFlow",
    client_auth: str,
    result: "RoutePolicyResult",
    req_ctx: dict[str, object],
    block_fn: Callable[..., object],  # EgressAddon._block
) -> bool:
    """Re-sign the request with real AWS credentials after DLP/stripping.

    Returns True if the request may proceed, False if it was blocked (a 403
    response has already been set on `flow`).

    `block_fn` is `self._block` from EgressAddon, passed in to avoid a
    circular dependency.
    """
    from bot_bottle.contract import blocks  # pylint: disable=import-outside-toplevel
    from .sigv4 import SigV4Error, resign  # pylint: disable=import-outside-toplevel

    # `block_fn` has the signature _block(flow, reason, ctx, *, code, anomaly).
    _block = block_fn

    # Defense-in-depth: verify the client used the placeholder AKID.
    if result.sigv4_placeholder and client_auth:
        akid = _AKID_RE.search(client_auth)
        if akid is None or akid.group(1) != result.sigv4_placeholder:
            _block(
                flow,
                "egress: aws-sigv4: request Authorization header does not "
                "contain the bottle's placeholder AKID. The agent must sign "
                "requests with the placeholder credentials provided in "
                "AWS_ACCESS_KEY_ID.",
                req_ctx,
                code=blocks.SECRET,
            )
            return False

    # Build the headers dict for re-signing (copy from the flow).
    headers = dict(flow.request.headers)

    # Restore the client's Authorization header (stripped above) so the
    # signer can read the scope (date/region/service) from it.
    if client_auth:
        headers["authorization"] = client_auth

    path, _, query = flow.request.path.partition("?")
    akid, secret, session = result.sigv4_credentials
    try:
        resign(
            method=flow.request.method,
            host=flow.request.host,
            path=path,
            query=query,
            headers=headers,
            # The bytes as sent (still compressed, if they are): what AWS hashes.
            body=flow.request.raw_content or b"",
            real_akid=akid,
            real_secret=secret,
            real_session=session,
        )
    except SigV4Error as exc:
        _block(
            flow,
            f"egress: aws-sigv4: {exc}",
            req_ctx,
            code=blocks.SECRET,
        )
        return False

    # Apply the re-signed headers back onto the flow:
    # Remove headers that sign removed (old authorization, security token).
    signed_lower = {k.lower() for k in headers}
    for name in list(flow.request.headers.keys()):
        if name.lower() not in signed_lower:
            flow.request.headers.pop(name, None)
    # Set new/updated headers.
    for name, value in headers.items():
        flow.request.headers[name] = value
    if session:
        flow.metadata[_SESSION_KEY] = session
    return True


def redact_session(flow: "http.HTTPFlow") -> None:
    """Take the real session token out of a re-signed flow's response, its
    headers and body (an AWS error can echo the canonical request)."""
    session = flow.metadata.get(_SESSION_KEY)
    if not session or flow.response is None:
        return
    for name, value in list(flow.response.headers.items()):
        if session in value:
            flow.response.headers[name] = value.replace(session, "[redacted]")
    body = flow.response.content
    if body and session.encode() in body:
        flow.response.content = body.replace(session.encode(), b"[redacted]")
