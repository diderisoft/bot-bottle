"""Egress launch types: `EgressRoute` and `EgressPlan`."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from ..gateway.egress.types import Route


@dataclass(frozen=True)
class EgressRoute(Route):
    """Host-side extension of the wire `Route`; the fields here never reach the
    gateway. `token_ref` is the host secret forwarded under `token_env`.
    `roles` is reserved and always empty."""

    token_ref: str = ""
    roles: tuple[str, ...] = ()
    # Set for aws-sigv4 routes by _assign_token_slots to record the base slot
    # index (e.g. "0") so sub-slots _AKID/_SECRET/_SESSION can be derived.
    # Only used on the host side; never forwarded to the gateway.
    aws_cred_base_slot: str = ""


@dataclass(frozen=True)
class EgressPlan:
    slug: str
    routes_path: Path
    routes: tuple[EgressRoute, ...]
    token_env_map: dict[str, str]
    mitmproxy_ca_cert_only_host_path: Path = Path()
    log: int = 0
    canary: str = ""
    canary_env: str = ""
    # `audit.delivery`, defaulted from the host.
    audit_delivery: str = "best_effort"
    # `audit.firehose`: `full`, or `metadata` to keep bodies and headers out.
    firehose: str = "full"
    # Placeholder AKID injected into the agent env for aws-sigv4 routes.
    # Empty when no aws-sigv4 routes exist. The gateway reads the real AKID
    # from EGRESS_TOKEN_N_AKID; the agent gets this fake AKID so stock AWS
    # tooling sends a recognizable credential the gateway can verify.
    aws_placeholder_akid: str = ""
