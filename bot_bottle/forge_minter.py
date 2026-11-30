"""A host's forges when they're its account's minter's (ADR 0025).

A host whose account has an admin host, and that isn't it (it trusts a
minter: `minter_link.pinned`), doesn't connect forges itself. It gets them
from the minter (`minter_forges` answers there):

- `connections()`: the account's forges, asked for at most every
  `FORGES_SECONDS`. An `ssh` forge's keys are fetched once each and kept in
  `~/.bot-bottle/minter-forge-keys/` (0600), where git-gate copies them from.
- `token(name)`: a connected user's token, kept in memory until shortly
  before it expires (a GitHub user token) or for `TOKEN_SECONDS` (a Gitea
  token, which doesn't expire). Every forge API call on this host (deploy
  keys, repo creation, the console's repo picker) uses one, so the minter
  isn't in their path.

A host with no admin host in its account keeps its own connections.
"""

from __future__ import annotations

import hashlib
import os
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .contract import minter_link as link
from .lib import log
from .manifest.util import ManifestError

if TYPE_CHECKING:
    from .forge_connections import ForgeConnection
    from .secret_source import SecretSource

FORGES_SECONDS = 30.0
# A token that doesn't expire is asked for again after this long.
TOKEN_SECONDS = 600.0
# A token that does is asked for again this long before it expires.
TOKEN_MARGIN_SECONDS = 300.0
KEYS_DIR = "minter-forge-keys"

_lock = threading.Lock()
_forges: tuple[float, dict[str, ForgeConnection]] | None = None
_tokens: dict[str, tuple[float, str, int | None]] = {}
_warned_local = False


def active() -> bool:
    """Whether this host's forges are its account's minter's: it trusts a
    minter and isn't the admin host."""
    # pylint: disable=import-outside-toplevel
    from .admin_host import is_admin_host
    from .control.hostctl.minter_link import pinned
    return bool(pinned()) and not is_admin_host()


def holds(name: str) -> bool:
    """Whether secret `name` is a forge user's token the minter holds for
    this host (so it isn't in this host's secrets file)."""
    return name.startswith("BB_HOST_FORGE_") and active()


def _ask(msg: dict[str, Any]) -> dict[str, Any]:
    """The minter's answer, ManifestError saying why there's none."""
    # pylint: disable-next=import-outside-toplevel
    from .control.hostctl.minter_link import MinterUnreachable, request
    try:
        reply = request(msg)
    except MinterUnreachable as e:
        raise ManifestError(f"this host's forges are its account's minter's: {e}") from e
    if reply.get("type") == link.MINTER_ERROR:
        raise ManifestError(f"the minter: {reply.get('error') or reply.get('code')}")
    return reply


def _keys_dir() -> Path:
    from .paths import bot_bottle_root  # pylint: disable=import-outside-toplevel
    return bot_bottle_root() / KEYS_DIR


def _key_path(host: str, fingerprint: str) -> Path:
    digest = hashlib.sha256(f"{host}\0{fingerprint}".encode()).hexdigest()[:32]
    return _keys_dir() / digest


def _keep_key(host: str, fingerprint: str) -> str:
    """The local file holding `host`'s key `fingerprint`, fetched from the
    minter the first time."""
    path = _key_path(host, fingerprint)
    if path.is_file():
        return str(path)
    private = str(_ask({"type": link.FORGE_KEY, "host": host,
                        "fingerprint": fingerprint}).get("private_key") or "")
    if not private:
        raise ManifestError(f"the minter gave no key for {host}")
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(private)
    os.replace(tmp, path)
    return str(path)


def _local_note() -> None:
    """Once: this host's own connections are ignored now."""
    global _warned_local  # pylint: disable=global-statement  # once per process
    if _warned_local:
        return
    _warned_local = True
    # pylint: disable-next=import-outside-toplevel
    from .forge_connections import local_connections
    try:
        local = sorted(local_connections())
    except Exception:  # pylint: disable=broad-exception-caught  # a note only
        return
    if local:
        log.warn(f"this host's own forge connections ({', '.join(local)}) are ignored: its "
                 f"forges are its account's minter's. `bot-bottle forge remove <host>` drops "
                 f"them; connect forges on the admin host")


def connections() -> dict[str, ForgeConnection]:
    """The account's forges, from the minter. ManifestError when it can't
    be asked and none were had in the last `FORGES_SECONDS`."""
    global _forges  # pylint: disable=global-statement  # one cache per process
    # pylint: disable-next=import-outside-toplevel
    from .forge_connections import ForgeConnection
    import dataclasses  # pylint: disable=import-outside-toplevel
    with _lock:
        if _forges is not None and time.monotonic() - _forges[0] < FORGES_SECONDS:
            return dict(_forges[1])
    _local_note()
    found = _ask({"type": link.FORGES}).get("forges")
    out: dict[str, ForgeConnection] = {}
    kept: set[str] = set()
    for raw in (found if isinstance(found, list) else []):
        if not isinstance(raw, dict):
            continue
        body = dict(raw)
        keys = [{**k, "path": "/"} for k in body.get("keys") or [] if isinstance(k, dict)]
        conn = ForgeConnection.from_json({**body, "keys": keys})
        if conn.keys:
            local = tuple(dataclasses.replace(k, path=_keep_key(conn.host, k.fingerprint))
                          for k in conn.keys)
            kept.update(k.path for k in local)
            conn = dataclasses.replace(conn, keys=local)
        out[conn.host] = conn
    _drop_keys_but(kept)
    with _lock:
        _forges = (time.monotonic(), out)
    return dict(out)


def _drop_keys_but(kept: set[str]) -> None:
    """Remove kept key files the minter no longer has."""
    folder = _keys_dir()
    if not folder.is_dir():
        return
    for path in folder.iterdir():
        if str(path) not in kept:
            path.unlink(missing_ok=True)


def token(name: str) -> str | None:
    """Forge token `name` from the minter, kept while it's good."""
    with _lock:
        held = _tokens.get(name)
        if held is not None and time.monotonic() < held[0]:
            return held[1]
    reply = _ask({"type": link.FORGE_TOKEN, "secret": name})
    value = str(reply.get("token") or "")
    if not value:
        return None
    expires = reply.get("expires_at")
    expires = expires if isinstance(expires, int) else None
    keep = (TOKEN_SECONDS if expires is None
            else max(0.0, expires - time.time() - TOKEN_MARGIN_SECONDS))
    with _lock:
        _tokens[name] = (time.monotonic() + keep, value, expires)
    return value


def expires(name: str) -> int | None:
    """When forge token `name` expires (epoch seconds), as the minter said."""
    if token(name) is None:
        return None
    with _lock:
        held = _tokens.get(name)
    return held[2] if held else None


def forge_token(kind: str, name: str, secrets: SecretSource) -> str | None:
    """A connected forge user's token, wherever this host keeps it: from the
    minter (`token`), else its own secrets (GitHub's renewed when it's about
    to expire)."""
    if holds(name):
        return token(name)
    if kind == "github":
        # pylint: disable-next=import-outside-toplevel
        from .contrib.github.user_token import current_token
        return current_token(name, secrets)
    return secrets.get(name)


def refuse_connecting() -> None:
    """ManifestError when this host's forges are the minter's: they're
    connected on the admin host."""
    if active():
        raise ManifestError("this host's forges are its account's minter's: connect forges on "
                            "the admin host (`bot-bottle forge connect` there), and every "
                            "host of the account gets them")


def forget_cache() -> None:
    """Drop what's kept (tests, a changed minter)."""
    global _forges  # pylint: disable=global-statement
    with _lock:
        _forges = None
        _tokens.clear()


__all__ = ["FORGES_SECONDS", "KEYS_DIR", "TOKEN_SECONDS", "active", "connections", "expires",
           "forge_token", "forget_cache", "holds", "refuse_connecting", "token"]
