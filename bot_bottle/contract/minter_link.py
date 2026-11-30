"""The minter link's protocol: what an agent host and the account's minter,
on the admin host, say to each other (ADR 0025).

An agent host dials the admin host's iroh node on `ALPN`, and each end is
authenticated by its node id. Each request is one JSON line on its own bi
stream, answered by one JSON line. The requests:

- `obtain {credential, bottle, project_bottle}`: issue `credential` (a label
  in the minter's policy) for `bottle`. `obtained` answers it.
- `renew {lease}`: issue it again and extend the lease. `obtained` again.
- `retire {lease}`: end the lease, and revoke what it made. `retired`.

`obtained` carries `lease`, `kind`, `values`, `principal`, `readable` and
`expires_at` (the lease's end, ISO 8601, UTC).

The account's forge connections are the minter's too:

- `forges {}`: every connection, as `forge_connections.ForgeConnection`
  JSON with no secret: users by name and token secret name, an `ssh` forge's
  keys by fingerprint with no path. `forges` answers it.
- `forge_token {secret}`: a connected user's token, by its secret name, to
  use now (a GitHub user token lasts hours; a Gitea token is the token).
  `forge_token` answers it: `token`, `expires_at` or null.
- `forge_key {host, fingerprint}`: an `ssh` forge's key, its private half.
  `forge_key` answers it: `private_key`.

Any request may be answered `minter_error` with `code` (one of
`ERROR_CODES`) and `error`, plus `retry_after` (seconds) for `rate_limited`.
"""

from __future__ import annotations

ALPN = b"bot-bottle/minter/1"

OBTAIN = "obtain"
RENEW = "renew"
RETIRE = "retire"
FORGES = "forges"
FORGE_TOKEN = "forge_token"
FORGE_KEY = "forge_key"
FORGE_REQUESTS = frozenset({FORGES, FORGE_TOKEN, FORGE_KEY})
REQUESTS = frozenset({OBTAIN, RENEW, RETIRE}) | FORGE_REQUESTS

OBTAINED = "obtained"
RETIRED = "retired"
MINTER_ERROR = "minter_error"

# Why a request was refused.
DENIED = "denied"              # the policy doesn't give it to this host or bottle
UNKNOWN = "unknown"            # no such credential, or no such lease
RATE_LIMITED = "rate_limited"  # too many requests; `retry_after` says when to try
FAILED = "failed"              # the minter couldn't make it (its source failed)
BAD_REQUEST = "bad_request"    # not a request this protocol knows
ERROR_CODES = frozenset({DENIED, UNKNOWN, RATE_LIMITED, FAILED, BAD_REQUEST})

# A lease lasts this long from its issue or last renewal. A lease not renewed
# in time is retired (PRD 0135 Decisions, leases).
LEASE_SECONDS = 30 * 60

# Per requesting host (PRD 0135 Decisions, rate limits).
REQUESTS_PER_MINUTE = 60
REQUEST_BURST = 20
FAILURES_PER_MINUTE = 10
MAX_LIVE_LEASES = 500

# A request line's largest size, in bytes.
MAX_LINE = 64 * 1024

__all__ = [
    "ALPN", "BAD_REQUEST", "DENIED", "ERROR_CODES", "FAILED", "FAILURES_PER_MINUTE",
    "FORGES", "FORGE_KEY", "FORGE_REQUESTS", "FORGE_TOKEN",
    "LEASE_SECONDS", "MAX_LINE", "MAX_LIVE_LEASES", "MINTER_ERROR", "OBTAIN", "OBTAINED",
    "RATE_LIMITED", "RENEW", "REQUESTS", "REQUESTS_PER_MINUTE", "REQUEST_BURST", "RETIRE",
    "RETIRED", "UNKNOWN",
]
