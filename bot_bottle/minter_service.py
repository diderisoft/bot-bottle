"""The minter's requests (ADR 0025, `contract/minter_link.py`): what the admin
host answers an agent host's `obtain`, `renew` and `retire`, by node id.

Each issue is a lease: which host and bottle has which credential, until
when. A lease ends `LEASE_SECONDS` after its issue or last renewal. `sweep`
retires leases that ran out, and ones the policy no longer allows (a host
dropped from `allow_hosts`, a credential removed). Retiring revokes what the
lease made (a deploy key), where that can be revoked. Every request is checked
against the policy as it stands, so a policy edit stops renewal at once.

`MinterService.handle` is what both the network (an agent host's request)
and the admin host itself (its own bottles) call.
"""

from __future__ import annotations

import dataclasses
import json
import secrets
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .contract import minter_link as link
from .lib.db_store import MACHINE_SPECIFIC, DbStore
from .lib.migrations import TableMigrations
from .minter import (MinterError, MinterNotAuthorized, authorize, host_allowed,
                     issue_credential, load_policy)
from .minter_mint import MINTS, mint, renews_in_place, revoke


@dataclass(frozen=True)
class Lease:
    """One issue of a credential to a host's bottle."""

    lease_id: str
    node: str
    bottle: str
    credential: str
    project_bottle: bool
    ends: datetime
    # What the issue made, to revoke at retirement; never a secret value.
    made: dict[str, str]


class MinterLeaseStore(DbStore):
    """The admin host's leases (`minter_leases`, in the host DB)."""

    TABLES = {"minter_leases": MACHINE_SPECIFIC}

    def __init__(self, db_path: Path) -> None:
        super().__init__(db_path, TableMigrations("minter_leases", [
            """
            CREATE TABLE minter_leases (
                lease_id TEXT PRIMARY KEY,
                node TEXT NOT NULL,
                bottle TEXT NOT NULL,
                credential TEXT NOT NULL,
                project_bottle INTEGER NOT NULL,
                ends TEXT NOT NULL,
                made TEXT NOT NULL
            )
            """,
        ]))
        self.migrate()

    def put(self, lease: Lease) -> None:
        with self._connection() as conn:
            conn.execute("INSERT OR REPLACE INTO minter_leases VALUES (?, ?, ?, ?, ?, ?, ?)",
                         (lease.lease_id, lease.node, lease.bottle, lease.credential,
                          int(lease.project_bottle), lease.ends.isoformat(),
                          json.dumps(lease.made)))
        self._chmod()

    def get(self, lease_id: str) -> Lease | None:
        with self._connection() as conn:
            row = conn.execute("SELECT * FROM minter_leases WHERE lease_id = ?",
                               (lease_id,)).fetchone()
        return _lease(row) if row is not None else None

    def all(self) -> list[Lease]:
        with self._connection() as conn:
            return [_lease(r) for r in conn.execute("SELECT * FROM minter_leases")]

    def count(self, node: str) -> int:
        with self._connection() as conn:
            row = conn.execute("SELECT COUNT(*) FROM minter_leases WHERE node = ?",
                               (node,)).fetchone()
        return int(row[0])

    def delete(self, lease_id: str) -> None:
        with self._connection() as conn:
            conn.execute("DELETE FROM minter_leases WHERE lease_id = ?", (lease_id,))


def _lease(row: Any) -> Lease:
    return Lease(lease_id=row["lease_id"], node=row["node"], bottle=row["bottle"],
                 credential=row["credential"], project_bottle=bool(row["project_bottle"]),
                 ends=datetime.fromisoformat(row["ends"]), made=json.loads(row["made"]))


def _no_audit(event: str, **fields: object) -> None:
    del event, fields


class _Limiter:
    """Per-host token buckets: requests, and failed requests."""

    def __init__(self, clock: Callable[[], float]) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._buckets: dict[tuple[str, str], tuple[float, float]] = {}

    def take(self, node: str, what: str, per_minute: int, burst: int) -> float:
        """0 when `node` may make one more `what`, else the seconds until it
        may."""
        now = self._clock()
        rate = per_minute / 60.0
        with self._lock:
            tokens, at = self._buckets.get((node, what), (float(burst), now))
            tokens = min(float(burst), tokens + (now - at) * rate)
            if tokens >= 1.0:
                self._buckets[(node, what)] = (tokens - 1.0, now)
                return 0.0
            self._buckets[(node, what)] = (tokens, now)
            return (1.0 - tokens) / rate

    def waiting(self, node: str, what: str, per_minute: int, burst: int) -> float:
        """The seconds until `node` may make another `what` (0: now), without
        spending one."""
        now = self._clock()
        with self._lock:
            tokens, at = self._buckets.get((node, what), (float(burst), now))
        tokens = min(float(burst), tokens + (now - at) * (per_minute / 60.0))
        return 0.0 if tokens >= 1.0 else (1.0 - tokens) / (per_minute / 60.0)


def _error(request_id: object, code: str, message: str, **extra: object) -> dict[str, Any]:
    return {"type": link.MINTER_ERROR, "request_id": request_id, "code": code,
            "error": message, **extra}


class MinterService:
    """The admin host's minter: answers requests, keeps the leases."""

    def __init__(self, store: MinterLeaseStore, root: Path, *,
                 now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
                 monotonic: Callable[[], float] = time.monotonic,
                 audit: Callable[..., None] | None = None, own: str = "") -> None:
        self._store = store
        self._root = root
        self._own = own  # the admin host's own node id: always one of its hosts
        self._now = now
        self._limits = _Limiter(monotonic)
        self._audit: Callable[..., None] = audit or _no_audit

    def handle(self, node: str, msg: dict[str, Any]) -> dict[str, Any]:
        """The answer to `msg` from the host whose node id is `node`."""
        request_id = msg.get("request_id")
        kind = msg.get("type")
        if kind not in link.REQUESTS:
            return _error(request_id, link.BAD_REQUEST, f"not a minter request: {kind!r}")
        wait = self._limits.waiting(node, "failure", link.FAILURES_PER_MINUTE,
                                    link.FAILURES_PER_MINUTE)
        wait = wait or self._limits.take(node, "request", link.REQUESTS_PER_MINUTE,
                                         link.REQUEST_BURST)
        if wait:
            self._audit("minter.rate_limited", node=node, request=str(kind))
            return _error(request_id, link.RATE_LIMITED, "too many requests from this host",
                          retry_after=round(wait, 1))
        if not load_policy(self._root).known(node, self._own):
            # Anyone can run an iroh node and dial this one: only the
            # account's hosts, named on the admin host, are answered.
            self._audit("minter.unknown_host", node=node, request=str(kind))
            reply = _error(None, link.DENIED, "this host isn't one of the minter's hosts: "
                           "on the admin host, `bot-bottle minter host add <name> "
                           f"{node or '<node-id>'}`")
        elif kind in link.FORGE_REQUESTS:
            reply = self._forge(node, str(kind), msg)
        else:
            reply = (self._obtain(node, msg) if kind == link.OBTAIN
                     else self._renew(node, msg) if kind == link.RENEW
                     else self._retire(node, msg))
        if reply.get("type") == link.MINTER_ERROR:
            self._limits.take(node, "failure", link.FAILURES_PER_MINUTE,
                              link.FAILURES_PER_MINUTE)
        reply["request_id"] = request_id
        return reply

    def _forge(self, node: str, kind: str, msg: dict[str, Any]) -> dict[str, Any]:
        """The account's forges, a user's token or an `ssh` forge's key, for
        any of the minter's hosts (`minter_forges`)."""
        from . import minter_forges  # pylint: disable=import-outside-toplevel
        try:
            reply = minter_forges.answer(kind, msg)
        except minter_forges.ForgeUnknown as e:
            return _error(None, link.UNKNOWN, str(e))
        except MinterError as e:
            return _error(None, link.FAILED, str(e))
        if kind != link.FORGES:  # what was handed out, never the value
            self._audit(f"minter.{kind}", node=node,
                        what=str(msg.get("secret") or msg.get("fingerprint") or ""))
        return reply

    def _issue(self, node: str, credential: str, project_bottle: bool, *, bottle: str,
               kind: object = None, public_key: str = "") -> tuple[Any, dict[str, str]]:
        """`credential` for `node`'s `bottle`, and what was made for it."""
        entry = authorize(credential, node, self._root, project_bottle=project_bottle,
                          own=self._own)
        made_kind = MINTS.get(entry.mint, "token")
        if isinstance(kind, str) and kind and kind != made_kind:
            # The bottle routes it by the kind it names; another would go astray.
            raise MinterError(f"credential {credential!r} is a {made_kind} credential; "
                              f"the bottle says kind {kind}")
        if entry.mint:
            return mint(entry, self._root, bottle=bottle, public_key=public_key)
        return issue_credential(credential, node, self._root, project_bottle=project_bottle,
                                own=self._own), {}

    def _obtain(self, node: str, msg: dict[str, Any]) -> dict[str, Any]:
        credential, bottle = msg.get("credential"), msg.get("bottle")
        if not isinstance(credential, str) or not credential or not isinstance(bottle, str):
            return _error(None, link.BAD_REQUEST, "obtain needs 'credential' and 'bottle'")
        project_bottle = msg.get("project_bottle") is True
        if self._store.count(node) >= link.MAX_LIVE_LEASES:
            return _error(None, link.RATE_LIMITED,
                          f"this host holds {link.MAX_LIVE_LEASES} leases already",
                          retry_after=float(link.LEASE_SECONDS))
        public_key = msg.get("public_key")
        try:
            live, made = self._issue(
                node, credential, project_bottle, bottle=bottle, kind=msg.get("kind"),
                public_key=public_key if isinstance(public_key, str) else "")
        except MinterNotAuthorized as e:
            self._audit("minter.denied", node=node, credential=credential, bottle=bottle)
            return _error(None, link.DENIED, str(e))
        except MinterError as e:
            code = link.UNKNOWN if "not in the minter policy" in str(e) else link.FAILED
            return _error(None, code, str(e))
        lease = Lease(lease_id=secrets.token_hex(16), node=node, bottle=bottle,
                      credential=credential, project_bottle=project_bottle,
                      ends=self._now() + timedelta(seconds=link.LEASE_SECONDS), made=made)
        self._store.put(lease)
        self._audit("minter.issued", node=node, credential=credential, bottle=bottle,
                    lease=lease.lease_id)
        return _obtained(lease, live)

    def _lease_of(self, node: str, msg: dict[str, Any]) -> Lease | dict[str, Any]:
        lease_id = msg.get("lease")
        lease = self._store.get(lease_id) if isinstance(lease_id, str) else None
        # Another host's lease is answered as no lease: it isn't this one's to see.
        if lease is None or lease.node != node:
            return _error(None, link.UNKNOWN, "no such lease")
        return lease

    def _renew(self, node: str, msg: dict[str, Any]) -> dict[str, Any]:
        lease = self._lease_of(node, msg)
        if isinstance(lease, dict):
            return lease
        if lease.ends <= self._now():
            self._end(lease, "expired")
            return _error(None, link.UNKNOWN, "the lease ran out; obtain it again")
        try:
            if renews_in_place(lease.made):  # a registered key stays; the policy still decides
                entry = authorize(lease.credential, node, self._root,
                                  project_bottle=lease.project_bottle, own=self._own)
                from .credentials import LiveCredential  # pylint: disable=import-outside-toplevel
                live = LiveCredential(MINTS[entry.mint], {}, None,
                                      f"{entry.mint}:{lease.made.get('repo', '')}")
            else:
                live, _ = self._issue(node, lease.credential, lease.project_bottle,
                                      bottle=lease.bottle)
        except MinterNotAuthorized as e:
            self._end(lease, "denied")
            return _error(None, link.DENIED, str(e))
        except MinterError as e:
            return _error(None, link.FAILED, str(e))
        renewed = dataclasses.replace(
            lease, ends=self._now() + timedelta(seconds=link.LEASE_SECONDS))
        self._store.put(renewed)
        return _obtained(renewed, live)

    def _retire(self, node: str, msg: dict[str, Any]) -> dict[str, Any]:
        lease = self._lease_of(node, msg)
        if isinstance(lease, dict):
            return {"type": link.RETIRED}  # already gone: retiring it is done
        self._end(lease, "retired")
        return {"type": link.RETIRED}

    def _end(self, lease: Lease, why: str) -> bool:
        """Retire `lease`: revoke what it made, and forget it. When revoking
        fails, the lease is kept, run out, for the sweep to try again."""
        try:
            revoke(lease.made, self._root)
        except Exception as e:  # pylint: disable=broad-exception-caught  # tried again
            self._store.put(dataclasses.replace(lease, ends=min(lease.ends, self._now())))
            self._audit("minter.revoke_failed", node=lease.node, credential=lease.credential,
                        bottle=lease.bottle, lease=lease.lease_id, reason=str(e)[:300])
            return False
        self._store.delete(lease.lease_id)
        self._audit("minter.retired", node=lease.node, credential=lease.credential,
                    bottle=lease.bottle, lease=lease.lease_id, reason=why)
        return True

    def sweep(self) -> int:
        """Retire leases that ran out or that the policy no longer allows.
        Returns how many."""
        policy = load_policy(self._root)
        now = self._now()
        ended = 0
        for lease in self._store.all():
            entry = policy.credentials.get(lease.credential)
            allowed = entry is not None and host_allowed(
                entry, lease.node, policy, self._own) and (
                not lease.project_bottle or entry.project_bottles)
            if (lease.ends <= now or not allowed) and self._end(
                    lease, "expired" if allowed else "policy"):
                ended += 1
        return ended


# How often the admin host retires leases that ran out or lost their policy.
SWEEP_SECONDS = 60.0

_service: MinterService | None = None
_service_lock = threading.Lock()


def this_host() -> str:
    """This host's iroh node id, which a minter's `allow_hosts` names; "" when
    it has none (no remote extra), so only `*` lets it in."""
    # pylint: disable=import-outside-toplevel
    from .control.hostctl.pairing import RemoteError, node_id
    try:
        return node_id()
    except (RemoteError, OSError):
        return ""


def _log_event(event: str, **fields: object) -> None:
    from .lib import log  # pylint: disable=import-outside-toplevel
    log.info(f"minter: {event} " + " ".join(f"{k}={v}" for k, v in fields.items()))


def local_service() -> MinterService:
    """This host controller's minter (its leases in the host DB, its policy
    under the bot-bottle root). Only the admin host's is ever asked, and only
    the host controller opens the host DB (ADR 0020)."""
    global _service  # pylint: disable=global-statement  # one per process
    # pylint: disable=import-outside-toplevel
    from .host_access import in_host_controller
    if not in_host_controller():
        raise RuntimeError("the minter runs in the host controller")
    with _service_lock:
        if _service is None:
            from .paths import bot_bottle_root, host_db_path
            _service = MinterService(MinterLeaseStore(host_db_path()), bot_bottle_root(),
                                     audit=_log_event, own=this_host())
        return _service


def start_sweeper(stop: threading.Event | None = None) -> threading.Event:
    """Sweep the leases every SWEEP_SECONDS while this is the admin host."""
    stop = stop or threading.Event()

    def loop() -> None:
        # pylint: disable=import-outside-toplevel
        from .admin_host import is_admin_host
        from .lib import log
        while not stop.wait(SWEEP_SECONDS):
            if not is_admin_host():
                continue
            try:
                local_service().sweep()
            except Exception as e:  # pylint: disable=broad-exception-caught  # next round
                log.warn(f"minter: couldn't sweep its leases: {e}")
    threading.Thread(target=loop, daemon=True, name="hostctl-minter-sweep").start()
    return stop


def _obtained(lease: Lease, live: Any) -> dict[str, Any]:
    # Renewed before whichever ends first: the lease, or what was made (STS keys).
    ends = min(lease.ends, live.expires_at) if live.expires_at else lease.ends
    return {"type": link.OBTAINED, "lease": lease.lease_id, "kind": live.kind,
            "values": dict(live.values), "principal": live.principal,
            "readable": live.readable, "expires_at": ends.isoformat()}


__all__ = ["Lease", "MinterLeaseStore", "MinterService", "SWEEP_SECONDS", "local_service",
           "start_sweeper", "this_host"]
