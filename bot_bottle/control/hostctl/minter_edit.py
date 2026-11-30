"""Changing the minter from the console (ADR 0025): one passkey per change.

The console can ask the admin host to change its minter's policy or vault,
and each change needs a passkey this host trusts (as upgrades and audit reads
do, ADR 0013), signed over a challenge issued for that one change:

- `minter_change_challenge` (`session`, `change`) -> `minter_change_challenge`
  (`challenge`, `rp_id`, `credential_ids`, `expires_in`) or `error`: the change
  is checked first, so a passkey is never asked for one that would fail.
- `minter_change` (`session`, `assertion`) -> `minter_changed` (`op`) or
  `error`: the host checks the signature (with user verification) and makes
  the change it issued the challenge for.

A change is one of (`op`):

  set_credential   {label, entry: minter.yml's entry (source or mint, settings,
                    allow_hosts, agent_can_read, project_bottles, why)}
  remove_credential {label}
  set_host          {name, node_id}
  remove_host       {name}
  vault_set         {label, sealed}: a value sealed in the browser to this
                    host (`vault_seal`), added or replacing the label's
  vault_delete      {label}

The console sees no vault value: only the browser and this host do.
"""

from __future__ import annotations

import secrets
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ...lib import log
from .audit_unlock import UnlockError, challenge_of, verify_passkey
from .webauthn import b64url_encode

CHALLENGE_SECONDS = 120.0
MAX_CHALLENGES = 8
OPS = ("set_credential", "remove_credential", "set_host", "remove_host", "vault_set",
       "vault_delete")


class EditError(Exception):
    """Why a change was refused; the message is shown."""


def _root(root: Path | None) -> Path:
    from ...paths import bot_bottle_root  # pylint: disable=import-outside-toplevel
    return root or bot_bottle_root()


def _str(change: dict[str, Any], key: str) -> str:
    value = change.get(key)
    if not isinstance(value, str) or not value:
        raise EditError(f"{change.get('op')} needs {key!r}")
    return value


def check(change: object, root: Path | None = None) -> dict[str, Any]:
    """`change`, checked as it would be made; EditError saying what's wrong."""
    # pylint: disable=import-outside-toplevel
    from ...minter import MinterError, _parse_hosts, _parse_policy, load_policy
    if not isinstance(change, dict):
        raise EditError("not a change")
    op = change.get("op")
    if op not in OPS:
        raise EditError(f"not a change the minter takes: {op!r}")
    try:
        if op == "set_credential":
            entry = change.get("entry")
            if not isinstance(entry, dict):
                raise EditError("set_credential needs an entry")
            _parse_policy({"credentials": {_str(change, "label"): entry}})
        elif op == "set_host":
            _parse_hosts({_str(change, "name"): _str(change, "node_id")})
        elif op in ("remove_credential", "vault_delete", "vault_set"):
            _str(change, "label")
            if op == "vault_set":
                _str(change, "sealed")
        else:
            name = _str(change, "name")
            if name not in load_policy(_root(root)).hosts:
                raise EditError(f"no host named {name!r}")
    except MinterError as e:
        raise EditError(str(e)) from e
    return dict(change)


def make(change: dict[str, Any], root: Path | None = None) -> None:
    """Make a checked `change`. EditError when it can't be made."""
    # pylint: disable=import-outside-toplevel
    from ... import admin_host, minter
    from ...vault_seal import SealError, open_sealed
    where = _root(root)
    op = change["op"]
    try:
        if op == "set_credential":
            entry = minter._parse_policy(  # pylint: disable=protected-access
                {"credentials": {change["label"]: change["entry"]}}).credentials[change["label"]]
            minter.add_entry(entry.label, entry.source, mint=entry.mint, settings=entry.settings,
                             allow_hosts=entry.allow_hosts, agent_can_read=entry.agent_can_read,
                             project_bottles=entry.project_bottles, why=entry.why,
                             root=where, overwrite=True)
        elif op == "remove_credential":
            minter.delete_entry(change["label"], where)
        elif op == "set_host":
            minter.set_host(change["name"], change["node_id"], where)
        elif op == "remove_host":
            minter.remove_host(change["name"], where)
        elif op == "vault_set":
            value = open_sealed(change["sealed"], change["label"],
                                admin_host._read_private_key(where))  # pylint: disable=protected-access
            known = {e["label"] for e in admin_host.vault_list(where)}
            (admin_host.vault_rotate if change["label"] in known else admin_host.vault_add)(
                change["label"], value, where)
        else:
            admin_host.vault_delete(change["label"], where)
    except (minter.MinterError, admin_host.VaultError, SealError) as e:
        raise EditError(str(e)) from e


class MinterEdits:
    """The admin host's half of a console's minter changes."""

    def __init__(self, *, root: Path | None = None, db_path: Path | None = None,
                 clock: Callable[[], float] = time.monotonic,
                 audit: Callable[[], Any] = lambda: None) -> None:
        self._root = root
        self._db_path = db_path
        self._clock = clock
        self._audit = audit
        self._lock = threading.Lock()
        # nonce -> (expires, session, change): a signature makes only the
        # change its challenge was issued for.
        self._challenges: dict[str, tuple[float, str, dict[str, Any]]] = {}

    def challenge(self, session: str, change: object) -> dict[str, object]:
        # pylint: disable=import-outside-toplevel
        from ...admin_host import is_admin_host
        from . import audit_trust
        if not session:
            raise EditError("no console session")
        if not is_admin_host(self._root):
            raise EditError("this host isn't the admin host")
        checked = check(change, self._root)
        trust = audit_trust.load(self._db_path)
        if not trust.passkeys:
            raise EditError("this host trusts no passkey yet: run "
                            "`bot-bottle audit passkeys --trust` on it")
        nonce = b64url_encode(secrets.token_bytes(32))
        now = self._clock()
        with self._lock:
            self._challenges = {n: v for n, v in self._challenges.items() if v[0] > now}
            if len(self._challenges) >= MAX_CHALLENGES:
                raise EditError("too many changes at once; try again in a minute")
            self._challenges[nonce] = (now + CHALLENGE_SECONDS, session, checked)
        return {"challenge": nonce, "rp_id": trust.rp_id,
                "credential_ids": [p.id for p in trust.passkeys],
                "expires_in": int(CHALLENGE_SECONDS)}

    def change(self, session: str, assertion: dict[str, object]) -> dict[str, object]:
        response = assertion.get("response")
        client = response.get("clientDataJSON") if isinstance(response, dict) else None
        nonce = challenge_of(str(client or ""))
        with self._lock:
            issued = self._challenges.pop(nonce, None)  # single use, even if it fails below
        if issued is None or issued[0] <= self._clock():
            raise EditError("that challenge expired or was used; try again")
        if issued[1] != session:
            raise EditError("that challenge was issued to another session")
        try:
            credential = verify_passkey(assertion, nonce, self._db_path, require_uv=True)
        except UnlockError as e:
            raise EditError(str(e)) from e
        change = issued[2]
        make(change, self._root)
        what = change.get("label") or change.get("name") or ""
        log.info(f"remote: minter {change['op']} {what} (authorized by passkey "
                 f"{credential[:12]}…)")
        audit = self._audit()
        if audit is not None and hasattr(audit, "minter_change"):
            audit.minter_change(op=change["op"], what=str(what), credential_id=credential)
        return {"op": change["op"]}


__all__ = ["CHALLENGE_SECONDS", "EditError", "MinterEdits", "OPS", "check", "make"]
