"""The account's forge connections, as the minter gives them (ADR 0025).

The admin host keeps its forges as any host does (`forge_connections`: the
host DB's rows, tokens in its secrets file). Other hosts of the account get
them from it over the minter link (`forge_minter.py` asks):

- `forges`: the connections without a secret: users by name and their token
  secrets' names; an `ssh` forge's keys by fingerprint, with no path.
- `forge_token`: a connected user's token, for a host to use now. GitHub's
  is the 8-hour user token, which only the admin host refreshes (its refresh
  token rotates, so it can have one holder). A Gitea token can't be minted
  short-lived from a personal access token: it's handed out as it is.
- `forge_key`: an `ssh` forge's key file, its private half.
"""

from __future__ import annotations

from typing import Any

from .contract import minter_link as link
from .minter import MinterError


class ForgeUnknown(MinterError):
    """No connection here has that token or key."""


def _connections() -> dict[str, Any]:
    from .forge_connections import connections  # pylint: disable=import-outside-toplevel
    return connections()


def report() -> list[dict[str, Any]]:
    """Every connection, with no secret and no path."""
    out: list[dict[str, Any]] = []
    for conn in _connections().values():
        body = conn.to_json()
        body["keys"] = [{**k, "path": ""} for k in body.get("keys", [])]
        out.append(body)
    return out


def token(secret: str) -> tuple[str, int | None]:
    """The token in `secret`, a connected user's, and when it expires
    (epoch seconds) if it does. MinterError when no connection has it."""
    # pylint: disable=import-outside-toplevel
    from .contrib.github.user_token import EXPIRES_SUFFIX, current_token
    from .paths import host_secrets_path
    from .secret_source import FileSecrets
    found = [(conn, user) for conn in _connections().values() for user in conn.users
             if user.token_secret == secret]
    if not secret or not found:
        raise ForgeUnknown(f"no forge user connected here has token {secret!r}")
    conn, _ = found[0]
    secrets = FileSecrets(host_secrets_path())
    value = current_token(secret, secrets) if conn.kind == "github" else secrets.get(secret)
    if not value:
        raise MinterError(f"{conn.host}'s token isn't in the admin host's secrets: connect "
                          f"it again (`bot-bottle forge connect {conn.url}`)")
    expires = FileSecrets(host_secrets_path()).get(secret + EXPIRES_SUFFIX) or ""
    return value, int(expires) if expires.isdigit() else None


def key(host: str, fingerprint: str) -> str:
    """The private key of `host`'s key with `fingerprint`, read now and
    checked to be that key. MinterError when it isn't connected or the file
    no longer holds it."""
    # pylint: disable-next=import-outside-toplevel
    from .forge_keys import KeyFileError, check_file
    conn = _connections().get(host)
    found = [k for k in (conn.keys if conn else ()) if k.fingerprint == fingerprint]
    if not found:
        raise ForgeUnknown(f"no key {fingerprint} is connected for {host}")
    try:
        now = check_file(found[0].path)
    except KeyFileError as e:
        raise MinterError(f"{host}'s key {e.reason}, on the admin host") from e
    if now != fingerprint:
        raise MinterError(f"{host}'s key file on the admin host is another key now "
                          f"({now}): add it again (`bot-bottle forge key add`)")
    with open(found[0].path, encoding="utf-8") as f:
        return f.read()


def answer(kind: str, msg: dict[str, Any]) -> dict[str, Any]:
    """The reply to forge request `msg` (`kind` one of FORGE_REQUESTS).
    MinterError when it can't be given."""
    if kind == link.FORGES:
        return {"type": link.FORGES, "forges": report()}
    if kind == link.FORGE_TOKEN:
        value, expires = token(str(msg.get("secret") or ""))
        return {"type": link.FORGE_TOKEN, "token": value, "expires_at": expires}
    return {"type": link.FORGE_KEY,
            "private_key": key(str(msg.get("host") or ""), str(msg.get("fingerprint") or ""))}


__all__ = ["ForgeUnknown", "answer", "key", "report", "token"]
