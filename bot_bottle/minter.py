"""Minter service: policy file, host authorization, credential issuance (PRD 0135).

The minter runs only on the admin host. Its policy file
(`~/.bot-bottle/minter.yml`) declares which credentials are available to which
agent hosts. When an agent host requests a credential, the minter:

  1. Checks the requesting host's label against the credential's `allow_hosts`.
  2. Resolves the credential's `source` to a value:
       vault:<label>   — reads from the admin host's encrypted vault
       secret:<NAME>   — reads from the host secrets store (FileSecrets)
  3. Returns a LiveCredential via the CredentialRegistry.

Policy file format (~/.bot-bottle/minter.yml):

  hosts:                          # the account's other hosts, by name (iroh node ids)
    delos: <node id>
    delphi: <node id>

  credentials:
    fly-token:
      source: vault:fly-token
      allow_hosts: ["*"]          # "*" = this host and every host named above
      agent_can_read: false
      why: "FlyIO deploy token"

    gh-token:
      source: secret:GH_PAT
      allow_hosts: ["delos"]      # by name, or a node id
      agent_can_read: false

Each `source` is a short sigil, for a stored value handed out as it is:
  vault:<label>   — from the admin vault (requires cryptography; admin host only)
  secret:<NAME>   — from the host secrets file

Or an entry says `mint:` in place of `source:`, for a credential the minter
makes per bottle (`minter_mint.py`):

    deploy-aws:
      mint: aws_role
      settings: {role_arn: "arn:aws:iam::123456789012:role/deploy",
                 access_key_id: "vault:aws-id", secret_access_key: "vault:aws-secret"}
      allow_hosts: ["*"]

    repo-key:
      mint: gitea_deploy_key
      settings: {repo: owner/repo, api_url: "https://gitea.example",
                 token: "vault:gitea-admin", read_only: true}
      allow_hosts: ["*"]
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .credentials import LiveCredential

_LABEL_RE = re.compile(r"^[a-z][a-z0-9-]*$")
_NODE_RE = re.compile(r"^[0-9a-z]{52,64}$")
_VAULT_PREFIX = "vault:"
_SECRET_PREFIX = "secret:"
_POLICY_FILENAME = "minter.yml"


class MinterError(ValueError):
    """Why a minter operation failed; the message is shown."""


class MinterNotAuthorized(MinterError):
    """The requesting host isn't authorised to receive this credential."""


# ---------------------------------------------------------------------------
# Policy data model
# ---------------------------------------------------------------------------


@dataclass
class MinterPolicyEntry:
    """One credential entry in the minter policy."""

    label: str
    source: str
    settings: dict[str, Any] = field(default_factory=dict)
    allow_hosts: list[str] = field(default_factory=list)
    agent_can_read: bool = False
    why: str = ""
    # Whether a project bottle (a repo's own) may be issued it. Default no.
    project_bottles: bool = False
    # What the minter makes per bottle (`minter_mint.MINTS`), in place of a
    # stored `source`; "" for a stored value.
    mint: str = ""

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = (
            {"mint": self.mint} if self.mint else {"source": self.source})
        out["allow_hosts"] = list(self.allow_hosts)
        out["agent_can_read"] = self.agent_can_read
        if self.project_bottles:
            out["project_bottles"] = True
        if self.settings:
            out["settings"] = dict(self.settings)
        if self.why:
            out["why"] = self.why
        return out


@dataclass
class MinterPolicy:
    """All credentials the minter can issue, and the hosts it knows by name
    (`hosts`: name -> iroh node id). The admin host itself is always known."""

    credentials: dict[str, MinterPolicyEntry] = field(default_factory=dict)
    hosts: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.hosts:
            out["hosts"] = dict(self.hosts)
        out["credentials"] = {label: e.to_dict() for label, e in self.credentials.items()}
        return out

    def known(self, node: str, own: str = "") -> bool:
        """Whether `node` is one of the minter's hosts: the admin host
        (`own`), one named in `hosts`, or one an entry names by node id."""
        return bool(node) and (node == own or node in self.hosts.values() or any(
            node in e.allow_hosts for e in self.credentials.values()))


# ---------------------------------------------------------------------------
# Policy file I/O
# ---------------------------------------------------------------------------


def _policy_path(root: Path) -> Path:
    return root / _POLICY_FILENAME


def load_policy(root: Path | None = None) -> MinterPolicy:
    """Read and parse `minter.yml`.  Returns an empty policy when absent."""
    if root is None:
        from .paths import bot_bottle_root  # pylint: disable=import-outside-toplevel
        root = bot_bottle_root()
    path = _policy_path(root)
    if not path.is_file():
        return MinterPolicy()
    from .contract.yaml_subset import parse_yaml_subset  # pylint: disable=import-outside-toplevel
    raw = parse_yaml_subset(path.read_text(encoding="utf-8"))
    return _parse_policy(raw)


def save_policy(policy: MinterPolicy, root: Path | None = None) -> None:
    """Write `policy` to `minter.yml` (atomic, 0600)."""
    if root is None:
        from .paths import bot_bottle_root  # pylint: disable=import-outside-toplevel
        root = bot_bottle_root()
    root.mkdir(parents=True, exist_ok=True)
    from .contract.yaml_subset import serialize_yaml_subset  # pylint: disable=import-outside-toplevel
    text = serialize_yaml_subset(policy.to_dict())
    path = _policy_path(root)
    _atomic_write(path, text, mode=0o600)


def _atomic_write(path: Path, text: str, *, mode: int) -> None:
    import os  # pylint: disable=import-outside-toplevel
    import stat  # pylint: disable=import-outside-toplevel
    import tempfile  # pylint: disable=import-outside-toplevel
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".minter-")
    try:
        os.fchmod(fd, stat.S_IRUSR | stat.S_IWUSR)  # 0600
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _parse_hosts(raw: object) -> dict[str, str]:
    if not raw:
        return {}
    if not isinstance(raw, dict):
        raise MinterError("minter.yml: 'hosts' must map names to node ids")
    hosts: dict[str, str] = {}
    for name, node in raw.items():
        if not isinstance(name, str) or not _LABEL_RE.match(name):
            raise MinterError(f"minter.yml: host name {name!r} must be lowercase letters, "
                              "digits and hyphens")
        if not isinstance(node, str) or not _NODE_RE.match(node):
            raise MinterError(f"minter.yml: host {name!r}: {node!r} isn't an iroh node id")
        hosts[name] = node
    return hosts


def _parse_policy(raw: dict[str, Any]) -> MinterPolicy:
    creds_raw = raw.get("credentials") or {}
    if not isinstance(creds_raw, dict):
        raise MinterError("minter.yml: 'credentials' must be a mapping")
    credentials: dict[str, MinterPolicyEntry] = {}
    for label, entry_raw in creds_raw.items():
        if not isinstance(label, str) or not _LABEL_RE.match(label):
            raise MinterError(
                f"minter.yml: credential label {label!r} must be lowercase letters, "
                "digits and hyphens")
        if not isinstance(entry_raw, dict):
            raise MinterError(f"minter.yml: credential {label!r} must be a mapping")
        source = str(entry_raw.get("source", "") or "")
        mint = str(entry_raw.get("mint", "") or "")
        if bool(source) == bool(mint):
            raise MinterError(f"minter.yml: credential {label!r} needs 'source' (a stored "
                              f"value) or 'mint' (made per bottle), not both")
        if mint:
            from .minter_mint import MINTS  # pylint: disable=import-outside-toplevel
            if mint not in MINTS:
                raise MinterError(f"minter.yml: credential {label!r}: unknown mint {mint!r}; "
                                  f"one of {', '.join(sorted(MINTS))}")
        allow_raw = entry_raw.get("allow_hosts") or []
        if isinstance(allow_raw, str):
            allow_raw = [allow_raw]
        allow_hosts = [str(h) for h in allow_raw]
        settings_raw = entry_raw.get("settings") or {}
        credentials[label] = MinterPolicyEntry(
            label=label,
            source=source,
            settings=dict(settings_raw) if isinstance(settings_raw, dict) else {},
            allow_hosts=allow_hosts,
            agent_can_read=bool(entry_raw.get("agent_can_read", False)),
            why=str(entry_raw.get("why", "")),
            project_bottles=entry_raw.get("project_bottles") is True,
            mint=mint,
        )
    return MinterPolicy(credentials=credentials, hosts=_parse_hosts(raw.get("hosts")))


# ---------------------------------------------------------------------------
# Policy mutation helpers
# ---------------------------------------------------------------------------


def add_entry(
    label: str,
    source: str,
    *,
    settings: dict[str, Any] | None = None,
    allow_hosts: list[str] | None = None,
    agent_can_read: bool = False,
    why: str = "",
    root: Path | None = None,
    overwrite: bool = False,
    mint: str = "",
    project_bottles: bool = False,
) -> None:
    """Add or replace a credential entry in `minter.yml`: a stored `source`,
    or a `mint`. MinterError if the label already exists and `overwrite` is
    False, or the entry isn't one the policy takes."""
    if root is None:
        from .paths import bot_bottle_root  # pylint: disable=import-outside-toplevel
        root = bot_bottle_root()
    if not _LABEL_RE.match(label):
        raise MinterError(
            f"{label!r}: label must be lowercase letters, digits and hyphens")
    policy = load_policy(root)
    if label in policy.credentials and not overwrite:
        raise MinterError(
            f"credential {label!r} already in policy; set overwrite=True to replace it")
    if source and not source.startswith((_VAULT_PREFIX, _SECRET_PREFIX)):
        raise MinterError(f"source {source!r}: use 'vault:<label>' or 'secret:<NAME>'")
    entry = MinterPolicyEntry(
        label=label,
        source=source,
        settings=dict(settings or {}),
        allow_hosts=list(allow_hosts or []),
        agent_can_read=agent_can_read,
        why=why,
        project_bottles=project_bottles,
        mint=mint,
    )
    _parse_policy({"credentials": {label: entry.to_dict()}})  # as minter.yml would read it
    policy.credentials[label] = entry
    save_policy(policy, root)


def set_host(name: str, node_id: str, root: Path) -> None:
    """Name host `node_id` `name` in `minter.yml` (replacing that name)."""
    policy = load_policy(root)
    policy.hosts[name] = node_id
    _parse_hosts(policy.hosts)  # says what's wrong with either
    save_policy(policy, root)


def remove_host(name: str, root: Path) -> None:
    """Forget host `name`. MinterError if it isn't one, or an entry names it."""
    policy = load_policy(root)
    if name not in policy.hosts:
        raise MinterError(f"no host named {name!r}")
    using = sorted(label for label, e in policy.credentials.items() if name in e.allow_hosts)
    if using:
        raise MinterError(f"host {name!r} is in allow_hosts of {', '.join(using)}; "
                          f"take it out of those first")
    del policy.hosts[name]
    save_policy(policy, root)


def delete_entry(label: str, root: Path | None = None) -> None:
    """Remove a credential entry from `minter.yml`. MinterError if not found."""
    if root is None:
        from .paths import bot_bottle_root  # pylint: disable=import-outside-toplevel
        root = bot_bottle_root()
    policy = load_policy(root)
    if label not in policy.credentials:
        raise MinterError(f"credential {label!r} not found in policy")
    del policy.credentials[label]
    save_policy(policy, root)


# ---------------------------------------------------------------------------
# Source resolution
# ---------------------------------------------------------------------------


def resolve_source(source: str, settings: dict[str, Any], root: Path) -> str:
    """Resolve a credential `source` sigil to its plaintext value.

    Supported:
      vault:<label>   — from the admin vault (requires the age key on this host)
      secret:<NAME>   — from the host secrets store
    """
    if source.startswith(_VAULT_PREFIX):
        vault_label = source[len(_VAULT_PREFIX):].strip()
        if not vault_label:
            raise MinterError(f"source {source!r}: vault label must not be empty")
        from .admin_host import vault_get  # pylint: disable=import-outside-toplevel
        return vault_get(vault_label, root)

    if source.startswith(_SECRET_PREFIX):
        secret_name = source[len(_SECRET_PREFIX):].strip()
        if not secret_name:
            raise MinterError(f"source {source!r}: secret name must not be empty")
        from .secret_source import FileSecrets  # pylint: disable=import-outside-toplevel
        from .paths import host_secrets_path  # pylint: disable=import-outside-toplevel
        store = FileSecrets(host_secrets_path())
        value = store.get(secret_name)
        if value is None:
            raise MinterError(f"source {source!r}: secret {secret_name!r} not found")
        return value

    raise MinterError(
        f"source {source!r}: unknown scheme; "
        f"use 'vault:<label>' or 'secret:<NAME>'")


# ---------------------------------------------------------------------------
# Host authorization
# ---------------------------------------------------------------------------


def host_allowed(entry: MinterPolicyEntry, node: str, policy: MinterPolicy,
                 own: str = "") -> bool:
    """Whether `entry.allow_hosts` lets host `node` have it: `*` is any of
    the minter's hosts (`policy.known`), a name is that host in
    `policy.hosts`, anything else a node id. An unknown node never matches
    `*`: an iroh node anyone can run isn't one of the account's hosts."""
    for pattern in entry.allow_hosts:
        if pattern == "*" and policy.known(node, own):
            return True
        if node and (pattern == node or policy.hosts.get(pattern) == node):
            return True
    return False


# ---------------------------------------------------------------------------
# Credential issuance
# ---------------------------------------------------------------------------


def authorize(label: str, requesting_host: str, root: Path, *,
              project_bottle: bool = False, own: str = "") -> MinterPolicyEntry:
    """`label`'s policy entry, if `requesting_host` may have it (for a project
    bottle when `project_bottle`).

    Raises:
      MinterError         — label not in policy
      MinterNotAuthorized — host not in allow_hosts, or a project bottle the
                            entry doesn't allow
    """
    policy = load_policy(root)
    entry = policy.credentials.get(label)
    if entry is None:
        raise MinterError(f"credential {label!r} is not in the minter policy")
    if not host_allowed(entry, requesting_host, policy, own):
        raise MinterNotAuthorized(
            f"host {requesting_host!r} is not authorised to receive credential {label!r}")
    if project_bottle and not entry.project_bottles:
        raise MinterNotAuthorized(
            f"credential {label!r} isn't for project bottles "
            f"(its policy entry hasn't project_bottles: true)")
    return entry


def issue_credential(
    label: str,
    requesting_host: str,
    root: Path | None = None,
    *,
    project_bottle: bool = False,
    own: str = "",
) -> LiveCredential:
    """Issue the stored credential named `label` to `requesting_host`, as
    `authorize` allows (`own`: the admin host's node id). A `mint:` entry is made per bottle by the minter's
    service instead (`minter_mint.mint`): MinterError here."""
    if root is None:
        from .paths import bot_bottle_root  # pylint: disable=import-outside-toplevel
        root = bot_bottle_root()

    from .credentials import LiveCredential, KIND_TOKEN  # pylint: disable=import-outside-toplevel

    entry = authorize(label, requesting_host, root, project_bottle=project_bottle, own=own)
    if entry.mint:
        raise MinterError(f"credential {label!r} is minted per bottle ({entry.mint}); "
                          f"ask the minter's service for it")
    value = resolve_source(entry.source, entry.settings, root)
    return LiveCredential(
        kind=KIND_TOKEN,
        values={"token": value},
        expires_at=None,
        principal=f"minter:{label}",
        readable=entry.agent_can_read,
    )


# ---------------------------------------------------------------------------
# Console reporting
# ---------------------------------------------------------------------------


def policy_report(policy: MinterPolicy | None = None,
                  root: Path | None = None) -> list[dict[str, Any]]:
    """The minter policy as a list of dicts, suitable for the
    `minter_policy_report` console message payload.

    Each entry: label, source, settings, allow_hosts, agent_can_read.
    Values are intentionally absent."""
    if policy is None:
        policy = load_policy(root)
    out = []
    for label, entry in sorted(policy.credentials.items()):
        out.append({
            "label": label,
            # A minted entry as `mint:<what>`, so a console that knows only
            # `source` still lists it.
            "source": entry.source or f"mint:{entry.mint}",
            "mint": entry.mint,
            "settings": dict(entry.settings),
            "allow_hosts": list(entry.allow_hosts),
            "agent_can_read": entry.agent_can_read,
            "project_bottles": entry.project_bottles,
        })
    return out


__all__ = [
    "MinterError",
    "MinterNotAuthorized",
    "MinterPolicy",
    "MinterPolicyEntry",
    "add_entry",
    "authorize",
    "delete_entry",
    "host_allowed",
    "issue_credential",
    "load_policy",
    "policy_report",
    "remove_host",
    "resolve_source",
    "save_policy",
    "set_host",
]
