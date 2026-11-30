"""What the minter makes per bottle (ADR 0025): a policy entry's `mint:`.

- `aws_role`: STS AssumeRole into `role_arn`, as base keys the minter holds
  (`access_key_id`, `secret_access_key` and, optionally, `session_token`:
  each `vault:<label>` or `secret:<NAME>`). Temporary keys, made again at
  each renewal; nothing to revoke, they run out.
- `gitea_deploy_key`: the agent host's public key registered as a deploy key
  on `repo` (`owner/repo`) at `api_url`, with the forge token the minter holds
  (`token`, a stored-value reference). The private half never leaves the
  agent host. Revoked when the lease ends.

`mint` returns the credential and what it made (`made`, kept on the lease,
never a secret: references, not values), which `revoke` undoes.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .minter import MinterError, MinterPolicyEntry, resolve_source

if TYPE_CHECKING:
    from .credentials import LiveCredential

AWS_ROLE = "aws_role"
GITEA_DEPLOY_KEY = "gitea_deploy_key"
# Each mint, and the kind of credential it makes.
MINTS: dict[str, str] = {AWS_ROLE: "aws", GITEA_DEPLOY_KEY: "ssh-key"}


def _setting(entry: MinterPolicyEntry, key: str, *, required: bool = True) -> str:
    value = str(entry.settings.get(key, "") or "").strip()
    if required and not value:
        raise MinterError(f"credential {entry.label!r} (mint {entry.mint}) needs "
                          f"settings.{key}")
    return value


def _stored(entry: MinterPolicyEntry, key: str, root: Path, *,
            required: bool = True) -> str:
    """The value a setting names (`vault:<label>` or `secret:<NAME>`)."""
    ref = _setting(entry, key, required=required)
    return resolve_source(ref, {}, root) if ref else ""


def mint(entry: MinterPolicyEntry, root: Path, *, bottle: str,
         public_key: str = "") -> tuple[LiveCredential, dict[str, str]]:
    """Make `entry`'s credential for `bottle`. MinterError when it can't."""
    if entry.mint == AWS_ROLE:
        return _aws_role(entry, root), {}
    if entry.mint == GITEA_DEPLOY_KEY:
        return _deploy_key(entry, root, bottle, public_key)
    raise MinterError(f"credential {entry.label!r}: unknown mint {entry.mint!r}")


def renews_in_place(made: dict[str, str]) -> bool:
    """Whether a lease's credential stays as it is on renewal (a registered
    key) rather than being made again (STS keys)."""
    return bool(made.get("key_id"))


def _aws_role(entry: MinterPolicyEntry, root: Path) -> LiveCredential:
    # pylint: disable=import-outside-toplevel
    from .aws_sts import assume_role
    from .credentials import KIND_AWS, LiveCredential
    role_arn = _setting(entry, "role_arn")
    try:
        result = assume_role(
            _stored(entry, "access_key_id", root), _stored(entry, "secret_access_key", root),
            _stored(entry, "session_token", root, required=False) or None,
            role_arn=role_arn,
            session_name=(_setting(entry, "session_name", required=False)
                          or entry.label).replace("-", "_"),
            duration_seconds=int(entry.settings.get("duration_seconds") or 3600),
            external_id=_setting(entry, "external_id", required=False) or None,
            region=_setting(entry, "region", required=False) or "us-east-1")
    except ValueError as e:
        raise MinterError(f"credential {entry.label!r}: {e}") from e
    expires = result["expires_at"]
    return LiveCredential(
        KIND_AWS,
        {k: str(result[k]) for k in ("access_key_id", "secret_access_key", "session_token")},
        expires if isinstance(expires, datetime) else None,
        f"aws_role:{role_arn}", readable=entry.agent_can_read)


def _provisioner(api_url: str, token: str) -> Any:
    from .deploy_key_provisioner import get_provisioner  # pylint: disable=import-outside-toplevel
    return get_provisioner("gitea", token, api_url)


def _deploy_key(entry: MinterPolicyEntry, root: Path, bottle: str,
                public_key: str) -> tuple[LiveCredential, dict[str, str]]:
    # pylint: disable=import-outside-toplevel
    from .credentials import KIND_SSH_KEY, LiveCredential
    from .deploy_key_provisioner import DeployKeyCollisionError
    if not public_key.startswith("ssh-") or "\n" in public_key or len(public_key) > 1000:
        raise MinterError(f"credential {entry.label!r}: a deploy key needs the agent "
                          f"host's public key (one OpenSSH line)")
    repo, api_url = _setting(entry, "repo"), _setting(entry, "api_url")
    read_only = entry.settings.get("read_only", True) is not False
    prov = _provisioner(api_url, _stored(entry, "token", root))
    title = f"bot-bottle:{bottle}:{entry.label}"
    try:
        try:
            key_id = prov.register(repo, title, public_key, read_only=read_only)
        except DeployKeyCollisionError:
            # This bottle's key from before: a host controller restarted.
            if not prov.delete_titled(repo, title):
                raise
            key_id = prov.register(repo, title, public_key, read_only=read_only)
    except (RuntimeError, ValueError) as e:
        raise MinterError(f"credential {entry.label!r}: {e}") from e
    made = {"mint": GITEA_DEPLOY_KEY, "key_id": key_id, "repo": repo, "api_url": api_url,
            "token": _setting(entry, "token")}
    return LiveCredential(KIND_SSH_KEY, {"public_key": public_key}, None,
                          f"gitea_deploy_key:{repo}"), made


def revoke(made: dict[str, str], root: Path) -> None:
    """Undo what a lease made. Raises when it couldn't (so it's tried again)."""
    if made.get("mint") != GITEA_DEPLOY_KEY:
        return
    token = resolve_source(made["token"], {}, root)
    _provisioner(made["api_url"], token).delete(made["repo"], made["key_id"])


__all__ = ["AWS_ROLE", "GITEA_DEPLOY_KEY", "MINTS", "mint", "renews_in_place", "revoke"]
