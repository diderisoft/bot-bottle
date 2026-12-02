"""What moves when the account's minter moves to another host (ADR 0025).

The old admin host gathers everything its minter holds (`export`) and sends
it to the new one over the minter link, host to host; the console never
carries it. The new host takes it in (`take_in`) and becomes the admin
host; the old one then steps aside (`retire`).

- the vault's values, re-encrypted under the new host's key;
- the minter's policy (`minter.yml`), its hosts adjusted: the new admin
  isn't one of its own hosts, and the old one becomes one;
- the live leases, so running bottles keep renewing;
- the forge connections: their rows, their users' tokens (with a GitHub
  token's refresh companions: it has one holder, now the new host) and an
  `ssh` forge's key files, kept under `~/.bot-bottle/forge-keys/`.

The old host's files are moved aside (renamed `*.moved-<time>`), not
deleted, and its forge connections forgotten.
"""

from __future__ import annotations

import hashlib
import os
import time
from pathlib import Path
from typing import Any

# A GitHub user token's companions in the secrets file.
_COMPANIONS = ("", "_REFRESH", "_EXPIRES", "_CLIENT_ID")
KEYS_DIR = "forge-keys"
_MOVED = ("age_key", "age_key.pub", "vault.age", "minter.yml")


class HandoverError(ValueError):
    """Why the minter can't move; the message is shown."""


def _root(root: Path | None) -> Path:
    # pylint: disable=import-outside-toplevel
    from .host_access import in_host_controller
    from .paths import bot_bottle_root
    if not in_host_controller():  # only it opens the host DB (ADR 0020)
        raise HandoverError("the minter moves in the host controller")
    return root or bot_bottle_root()


def _secrets() -> Any:
    # pylint: disable=import-outside-toplevel
    from .paths import host_secrets_path
    from .secret_source import FileSecrets
    return FileSecrets(host_secrets_path())


def _leases() -> Any:
    # pylint: disable=import-outside-toplevel
    from .minter_service import MinterLeaseStore
    from .paths import host_db_path
    return MinterLeaseStore(host_db_path())


def _forges() -> Any:
    from .forge_connections import ForgeStore  # pylint: disable=import-outside-toplevel
    from .paths import host_db_path  # pylint: disable=import-outside-toplevel
    return ForgeStore(host_db_path())


def export(root: Path | None = None) -> dict[str, Any]:
    """Everything this admin host's minter holds, to send to the new one."""
    # pylint: disable=import-outside-toplevel,protected-access
    from . import admin_host
    from .minter import load_policy
    where = _root(root)
    secrets = _secrets()
    forges, tokens, keys = [], {}, {}
    for conn in _forges().connections().values():
        forges.append(conn.to_json())
        for user in conn.users:
            for suffix in _COMPANIONS:
                value = secrets.get(user.token_secret + suffix)
                if value:
                    tokens[user.token_secret + suffix] = value
        for key in conn.keys:
            try:
                keys[f"{conn.host}\0{key.fingerprint}"] = Path(key.path).read_text(encoding="utf-8")
            except OSError as e:
                raise HandoverError(f"{conn.host}'s key file {key.path} can't be read: "
                                    f"{e.strerror}") from e
    return {
        "vault": admin_host._read_vault_data(where),
        "policy": load_policy(where).to_dict(),
        "leases": [{**lease.__dict__, "ends": lease.ends.isoformat()}
                   for lease in _leases().all()],
        "forges": forges, "tokens": tokens, "keys": keys,
    }


def _keep_key(root: Path, host: str, fingerprint: str, text: str) -> str:
    folder = root / KEYS_DIR
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = folder / hashlib.sha256(f"{host}\0{fingerprint}".encode()).hexdigest()[:32]
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    return str(path)


def take_in(bundle: dict[str, Any], *, own_node: str, old_node: str, old_name: str,
            root: Path | None = None) -> dict[str, int]:
    """Become the admin host with the old one's minter, from `bundle`
    (`export`'s). Counts of what came across."""
    # pylint: disable=import-outside-toplevel,protected-access
    import dataclasses
    from datetime import datetime
    from . import admin_host
    from .forge_connections import ForgeConnection, ForgeKey
    from .minter import _parse_policy, save_policy
    from .minter_service import Lease
    from .paths import host_secrets_path
    from .secret_source import write_secret
    where = _root(root)
    policy = _parse_policy(bundle.get("policy") or {})  # checked before anything is written
    if not admin_host.is_admin_host(where):
        admin_host.generate_age_key(where)
    vault = bundle.get("vault") or {}
    if isinstance(vault, dict) and vault:
        admin_host._write_vault_data(where, {**admin_host._read_vault_data(where), **vault})
    policy.hosts = {n: node for n, node in policy.hosts.items() if node != own_node}
    if old_node and old_node not in policy.hosts.values():
        policy.hosts[old_name if old_name not in policy.hosts else f"{old_name}-{old_node[:6]}"] = \
            old_node
    save_policy(policy, where)
    leases = _leases()
    for raw in bundle.get("leases") or []:
        leases.put(Lease(lease_id=str(raw["lease_id"]), node=str(raw["node"]),
                         bottle=str(raw["bottle"]), credential=str(raw["credential"]),
                         project_bottle=raw.get("project_bottle") is True,
                         ends=datetime.fromisoformat(str(raw["ends"])),
                         made={str(k): str(v) for k, v in (raw.get("made") or {}).items()}))
    for name, value in (bundle.get("tokens") or {}).items():
        write_secret(host_secrets_path(), name, str(value))
    store, keys = _forges(), bundle.get("keys") or {}
    for raw in bundle.get("forges") or []:
        conn = ForgeConnection.from_json({**raw, "keys": [{**k, "path": "/"} for k in raw.get("keys") or []]})
        if conn.kind == "ssh":
            store.connect_server(dataclasses.replace(conn, keys=()))
            for key in conn.keys:
                text = keys.get(f"{conn.host}\0{key.fingerprint}")
                if text:
                    store.add_key(conn.host, ForgeKey(key.repo, _keep_key(
                        where, conn.host, key.fingerprint, text), key.fingerprint, key.write))
        else:
            for user in conn.users:
                store.add_user(dataclasses.replace(conn, users=()), user, make_default=user.default)
    return {"vault": len(vault), "credentials": len(policy.credentials),
            "leases": len(bundle.get("leases") or []), "forges": len(bundle.get("forges") or [])}


def retire(root: Path | None = None) -> None:
    """Step aside once the new host has it all: the key, vault and policy
    moved aside, the leases and forge connections forgotten here."""
    # pylint: disable-next=import-outside-toplevel
    from .forge_connections import forget
    where = _root(root)
    stamp = time.strftime("%Y%m%dT%H%M%S")
    for name in _MOVED:
        path = where / name
        if path.exists():
            path.rename(where / f"{name}.moved-{stamp}")
    store = _leases()
    for lease in store.all():
        store.delete(lease.lease_id)  # the new minter holds them now; nothing's revoked
    for host in list(_forges().connections()):
        forget(host)


__all__ = ["HandoverError", "KEYS_DIR", "export", "retire", "take_in"]
