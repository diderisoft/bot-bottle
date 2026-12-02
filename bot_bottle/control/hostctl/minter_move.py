"""Making a host the account's minter from the console (ADR 0025).

One passkey prompt moves the minter. The console asks each host it involves
for a challenge, the browser signs them all at once (`batch_digest`), and
each host checks its own is among them, with user verification, before it
acts. The console only relays: it can't make a host the minter, or move a
host to one, on its own.

- `minter_move_challenge` (`session`, `role`, `new_node`, and for the new
  host `old_node`, `old_name`) -> a challenge, once this host checks it can
  play `role`:
    new    this host becomes the admin host (not one now)
    old    this admin host hands its minter to `new_node`, a host its policy
           names (so a console can't send it to a node of its own)
    agent  this host switches to the minter on `new_node`
- `minter_move` (`session`, `assertion`, `challenges`) -> `minter_moved`
  (`role`, ...) or `error`. The console calls the new host first, then the
  old one, then the rest:
    new    with no old admin host, becomes the admin host now; else waits
           `HANDOVER_SECONDS` for the old host's handover (`accept_handover`,
           over the minter link), and becomes the admin host on it
    old    sends everything to the new host (`minter_handover.export`),
           steps aside once it's taken, and switches to the new minter
    agent  switches to the new minter (`minter_link.pin`)
"""

from __future__ import annotations

import hashlib
import re
import secrets
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ...lib import log
from . import audit_trust, minter_link
from .audit_unlock import UnlockError, challenge_of, verify_passkey
from .webauthn import b64url_encode

ROLES = ("new", "old", "agent")
CHALLENGE_SECONDS = 120.0
HANDOVER_SECONDS = 300.0
MAX_CHALLENGES = 8
_BATCH_PREFIX = "bot-bottle minter move v1\n"
_NAME_RE = re.compile(r"^[a-z][a-z0-9-]*$")


class MoveError(Exception):
    """Why this host can't take part; the message is shown."""


def batch_digest(challenges: list[str]) -> str:
    """What the passkey signs: SHA-256 of a fixed prefix and the challenges
    sorted, one per line, base64url (the console's `batchDigest`, with this
    prefix)."""
    text = _BATCH_PREFIX + "\n".join(sorted(challenges))
    return b64url_encode(hashlib.sha256(text.encode("utf-8")).digest())


# The new host, armed: which old host may hand it the minter, and until when.
_armed: dict[str, Any] = {}
_armed_lock = threading.Lock()


def _own_node() -> str:
    from ...minter_service import this_host  # pylint: disable=import-outside-toplevel
    return this_host()


def _is_admin(root: Path | None) -> bool:
    from ...admin_host import is_admin_host  # pylint: disable=import-outside-toplevel
    return is_admin_host(root)


def _check(params: dict[str, Any], root: Path | None) -> dict[str, str]:
    """`params` for this host's role, checked; MoveError saying why not."""
    from ...minter import load_policy  # pylint: disable=import-outside-toplevel
    role, new = params.get("role"), str(params.get("new_node") or "")
    if role not in ROLES:
        raise MoveError(f"not a role in moving the minter: {role!r}")
    if not minter_link.NODE_RE.match(new):
        raise MoveError("new_node isn't an iroh node id")
    own = _own_node()
    out = {"role": str(role), "new_node": new}
    if role == "new":
        if _is_admin(root):
            raise MoveError("this host is the admin host already")
        if new != own:
            raise MoveError("that challenge names another host as the new admin host")
        old, name = str(params.get("old_node") or ""), str(params.get("old_name") or "")
        if old and (not minter_link.NODE_RE.match(old) or not _NAME_RE.match(name)):
            raise MoveError("old_node and old_name (lowercase letters, digits, hyphens) "
                            "say which host hands it over")
        import importlib.util  # pylint: disable=import-outside-toplevel
        if importlib.util.find_spec("cryptography") is None:
            raise MoveError("this host lacks the `cryptography` package the vault needs "
                            "(the `remote` extra)")
        out.update(old_node=old, old_name=name)
    elif role == "old":
        if not _is_admin(root):
            raise MoveError("this host isn't the admin host")
        if new == own:
            raise MoveError("this host is the admin host already")
        if new not in load_policy(root).hosts.values():
            raise MoveError("the new host isn't one the minter names: name it on the Minter "
                            "page (or `bot-bottle minter host add`) first, so its secrets "
                            "go only to a host you named")
    elif _is_admin(root):
        raise MoveError("the admin host hands the minter over; it isn't switched to one")
    return out


def accept_handover(node: str, msg: dict[str, Any], root: Path | None = None) -> dict[str, Any]:
    """The old admin host's handover, over the minter link from `node` (iroh
    authenticates it): taken in only by a host armed for it from that node."""
    # pylint: disable-next=import-outside-toplevel
    from ...minter_handover import HandoverError, take_in
    with _armed_lock:
        armed = dict(_armed)
        if not armed or armed.get("old_node") != node or armed["until"] < time.monotonic():
            return {"type": minter_link.link.MINTER_ERROR, "code": minter_link.link.DENIED,
                    "error": "this host isn't waiting for a handover from that host"}
        _armed.clear()
    bundle = msg.get("bundle")
    if not isinstance(bundle, dict):
        return {"type": minter_link.link.MINTER_ERROR, "code": minter_link.link.BAD_REQUEST,
                "error": "no handover in it"}
    try:
        counts = take_in(bundle, own_node=_own_node(), old_node=node,
                         old_name=armed["old_name"], root=armed.get("root") or root)
    except (HandoverError, ValueError, KeyError, TypeError) as e:
        log.warn(f"minter: the handover from {node[:10]} couldn't be taken in: {e}")
        return {"type": minter_link.link.MINTER_ERROR, "code": minter_link.link.FAILED,
                "error": f"the new host couldn't take it in: {e}"}
    log.info(f"minter: this host is the account's minter now, from {node[:10]} ({counts})")
    return {"type": "handed_over", **counts}


class MinterMove:
    """One host's part in moving the account's minter."""

    def __init__(self, *, root: Path | None = None, db_path: Path | None = None,
                 clock: Callable[[], float] = time.monotonic,
                 handover: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None
                 ) -> None:
        self._root = root
        self._db_path = db_path
        self._clock = clock
        self._handover = handover or minter_link.send_to
        self._lock = threading.Lock()
        self._challenges: dict[str, tuple[float, str, dict[str, str]]] = {}

    def challenge(self, session: str, params: dict[str, Any]) -> dict[str, object]:
        if not session:
            raise MoveError("no console session")
        checked = _check(params, self._root)
        trust = audit_trust.load(self._db_path)
        if not trust.passkeys:
            raise MoveError("this host trusts no passkey yet: run "
                            "`bot-bottle audit passkeys --trust` on it")
        nonce = b64url_encode(secrets.token_bytes(32))
        now = self._clock()
        with self._lock:
            self._challenges = {n: v for n, v in self._challenges.items() if v[0] > now}
            if len(self._challenges) >= MAX_CHALLENGES:
                raise MoveError("too many requests at once; try again in a minute")
            self._challenges[nonce] = (now + CHALLENGE_SECONDS, session, checked)
        return {"challenge": nonce, "rp_id": trust.rp_id,
                "credential_ids": [p.id for p in trust.passkeys],
                "expires_in": int(CHALLENGE_SECONDS), "batch": 1}

    def move(self, session: str, assertion: dict[str, object],
             challenges: list[str]) -> dict[str, object]:
        response = assertion.get("response")
        client = response.get("clientDataJSON") if isinstance(response, dict) else None
        if challenge_of(str(client or "")) != batch_digest(challenges):
            raise MoveError("that signature isn't over these challenges")
        with self._lock:  # single use, even if it fails below; exactly one is this host's
            mine = [self._challenges.pop(c) for c in challenges if c in self._challenges]
        issued = mine[0] if len(mine) == 1 else None
        if issued is None or issued[0] <= self._clock():
            raise MoveError("that challenge expired or was used; try again")
        if issued[1] != session:
            raise MoveError("that challenge was issued to another session")
        try:
            credential = verify_passkey(assertion, batch_digest(challenges), self._db_path,
                                        require_uv=True)
        except UnlockError as e:
            raise MoveError(str(e)) from e
        params = issued[2]
        log.info(f"remote: moving the minter, as {params['role']} (authorized by passkey "
                 f"{credential[:12]}…)")
        return getattr(self, f"_as_{params['role']}")(params)

    def _as_new(self, params: dict[str, str]) -> dict[str, object]:
        from ...admin_host import generate_age_key  # pylint: disable=import-outside-toplevel
        from ...paths import bot_bottle_root  # pylint: disable=import-outside-toplevel
        if not params["old_node"]:  # the account's first: nothing to hand over
            generate_age_key(self._root or bot_bottle_root())
            return {"role": "new", "admin": True}
        with _armed_lock:
            _armed.update(old_node=params["old_node"], old_name=params["old_name"],
                          until=self._clock() + HANDOVER_SECONDS, root=self._root)
        return {"role": "new", "admin": False, "waiting": True}

    def _as_old(self, params: dict[str, str]) -> dict[str, object]:
        # pylint: disable-next=import-outside-toplevel
        from ...minter_handover import HandoverError, export, retire
        try:
            bundle = export(self._root)
        except HandoverError as e:
            raise MoveError(str(e)) from e
        reply = self._handover(params["new_node"], {"type": "handover", "bundle": bundle})
        if reply.get("type") != "handed_over":
            raise MoveError(f"the new host didn't take the minter: "
                            f"{reply.get('error') or reply}; nothing changed here")
        retire(self._root)
        minter_link.pin(params["new_node"])
        return {"role": "old", **{k: v for k, v in reply.items() if k != "type"}}

    def _as_agent(self, params: dict[str, str]) -> dict[str, object]:
        minter_link.pin(params["new_node"])
        return {"role": "agent"}


__all__ = ["HANDOVER_SECONDS", "MinterMove", "MoveError", "ROLES", "accept_handover",
           "batch_digest"]
