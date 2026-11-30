"""Credential provider protocol: obtain, renew, retire.

A `CredentialProvider` knows how to make a `LiveCredential` from a
source declaration and base secrets. The host controller calls `obtain` at
launch, `renew` before the credential expires, and `retire` at teardown.
The registry discovers built-in and user-contributed providers.

Kind constants name what an obtained credential is:

- `token`   — one `token` field: a bearer/token/raw header value.
- `aws`     — `access_key_id`, `secret_access_key`, optional `session_token`.
- `ssh-key` — `private_key`, `public_key`: only git-gate uses it.

Built-in sources: `secret`, `prompt`, `host_login`, `file`,
`gitea_deploy_key`, `aws_role`, `aws_profile`.
"""

from __future__ import annotations

import importlib.util
import json
import logging
import subprocess
from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import ClassVar

from .secret_source import SecretSource

log = logging.getLogger(__name__)

# Credential kinds.
KIND_TOKEN = "token"
KIND_AWS = "aws"
KIND_SSH_KEY = "ssh-key"

KNOWN_KINDS = frozenset({KIND_TOKEN, KIND_AWS, KIND_SSH_KEY})

# Fields each kind carries in `LiveCredential.values`.
KIND_FIELDS: dict[str, tuple[str, ...]] = {
    KIND_TOKEN: ("token",),
    KIND_AWS: ("access_key_id", "secret_access_key"),
    KIND_SSH_KEY: ("private_key", "public_key"),
}

# Kinds accepted in each manifest position.
ENV_KINDS = frozenset({KIND_TOKEN})
AUTH_BEARER_KINDS = frozenset({KIND_TOKEN})
AUTH_AWS_KINDS = frozenset({KIND_AWS})
GIT_KEY_KINDS = frozenset({KIND_SSH_KEY})


@dataclass(frozen=True)
class Grant:
    """What a credential grants, for the trust prompt."""

    acts_as: str
    authority: str
    scope: str
    lifetime: str
    starts_from: str


@dataclass(frozen=True)
class LiveCredential:
    """A live credential the host controller holds."""

    kind: str
    # The kind's fields; values are never logged or repr'd.
    values: Mapping[str, str]
    expires_at: datetime | None
    # Who it acts as (for audit); never a secret value.
    principal: str
    # Opaque provider-specific data for `retire()` (e.g. a key_id to revoke).
    # Never forwarded to the agent or logged.
    retire_data: Mapping[str, str] = field(default_factory=dict)
    # Whether its issuer lets the agent read it: false refuses a bottle's
    # `agent_can_read` (the minter's policy says, PRD 0135).
    readable: bool = True

    def __repr__(self) -> str:
        return (f"LiveCredential(kind={self.kind!r}, "
                f"expires_at={self.expires_at!r}, principal={self.principal!r})")


# The class's name before 0.1.26, for user sources that import it.
MintedCredential = LiveCredential


class CredentialProvider(ABC):
    """Base class for credential sources."""

    def __init_subclass__(cls, **kwargs: object) -> None:
        # A user source written before 0.1.26 defines `mint(..., minted_creds=)`
        # where `obtain(..., obtained=)` is now: it keeps working, with a warning.
        super().__init_subclass__(**kwargs)
        legacy = cls.__dict__.get("mint")
        if legacy is None or "obtain" in cls.__dict__:
            return
        log.warning("credential source %s defines mint(); it's obtain() since 0.1.26",
                    getattr(cls, "source", cls.__name__))

        def obtain(self: "CredentialProvider", label: str, bottle_id: str,
                   settings: Mapping[str, object], secrets: SecretSource,
                   *, obtained: Mapping[str, LiveCredential] | None = None) -> LiveCredential:
            return legacy(self, label, bottle_id, settings, secrets, minted_creds=obtained)

        setattr(cls, "obtain", obtain)  # set before ABCMeta lists the abstract ones

    source: ClassVar[str]
    # What kinds this source can obtain. One entry means `kind` is implied.
    kinds: ClassVar[tuple[str, ...]]
    # Whether a project (repo) bottle may declare a credential with this source.
    project_definable: ClassVar[bool] = False
    # Settings that name files; their content is included in the trust hash.
    file_fields: ClassVar[tuple[str, ...]] = ()

    @abstractmethod
    def obtain(self, label: str, bottle_id: str,
               settings: Mapping[str, object], secrets: SecretSource,
               *, obtained: Mapping[str, "LiveCredential"] | None = None,
               ) -> LiveCredential:
        """Make a fresh credential. Raise on failure.

        `obtained` holds credentials already obtained earlier in the same
        launch pass, keyed by label. Providers that depend on another credential
        via `@label` read the base credential from here.
        """

    def renew(self, label: str, bottle_id: str, current: LiveCredential,
              settings: Mapping[str, object], secrets: SecretSource,
              *, obtained: Mapping[str, "LiveCredential"] | None = None,
              ) -> LiveCredential:
        """Refresh `current`. Default: obtain again."""
        return self.obtain(label, bottle_id, settings, secrets, obtained=obtained)

    def retire(self, label: str, bottle_id: str, current: LiveCredential) -> None:
        """Revoke or clean up `current`. Default: nothing."""

    @abstractmethod
    def describe(self, settings: Mapping[str, object]) -> Grant:
        """What this credential grants, for the trust prompt. Reads no secrets."""


class _SecretProvider(CredentialProvider):
    """Wraps a value already in the host secrets store.

    For `kind: token` (the default): `secret: NAME`.
    For `kind: aws`: `access_key_id: NAME`, `secret_access_key: NAME`
    (and optionally `session_token: NAME`).

    Equivalent to the existing `secret:NAME` / `token_ref` mechanism; chunk 1
    produces the same values as before.
    """

    source = "secret"
    kinds = (KIND_TOKEN, KIND_AWS, KIND_SSH_KEY)
    project_definable = True

    def obtain(self, label: str, bottle_id: str,
               settings: Mapping[str, object], secrets: SecretSource,
               *, obtained: Mapping[str, LiveCredential] | None = None,
               ) -> LiveCredential:
        kind = str(settings.get("kind", KIND_TOKEN))
        if kind == KIND_TOKEN:
            name = settings.get("secret")
            if not isinstance(name, str) or not name:
                raise ValueError(f"credential {label!r}: source 'secret' with kind 'token' "
                                 f"requires 'secret: NAME'")
            value = secrets.get(name) or ""
            return LiveCredential(KIND_TOKEN, {"token": value}, None, f"secret:{name}")
        if kind == KIND_AWS:
            key_id_name = settings.get("access_key_id")
            secret_name = settings.get("secret_access_key")
            if not isinstance(key_id_name, str) or not isinstance(secret_name, str):
                raise ValueError(f"credential {label!r}: source 'secret' with kind 'aws' "
                                 f"requires 'access_key_id: NAME' and 'secret_access_key: NAME'")
            session_name = settings.get("session_token")
            values: dict[str, str] = {
                "access_key_id": secrets.get(key_id_name) or "",
                "secret_access_key": secrets.get(secret_name) or "",
            }
            if isinstance(session_name, str) and session_name:
                values["session_token"] = secrets.get(session_name) or ""
            return LiveCredential(KIND_AWS, values, None,
                                    f"secret:{key_id_name}+{secret_name}")
        if kind == KIND_SSH_KEY:
            priv_name = settings.get("private_key")
            pub_name = settings.get("public_key")
            if not isinstance(priv_name, str) or not isinstance(pub_name, str):
                raise ValueError(f"credential {label!r}: source 'secret' with kind 'ssh-key' "
                                 f"requires 'private_key: NAME' and 'public_key: NAME'")
            return LiveCredential(KIND_SSH_KEY, {
                "private_key": secrets.get(priv_name) or "",
                "public_key": secrets.get(pub_name) or "",
            }, None, f"secret:{priv_name}")
        raise ValueError(f"credential {label!r}: source 'secret' does not support kind {kind!r}")

    def describe(self, settings: Mapping[str, object]) -> Grant:
        kind = str(settings.get("kind", KIND_TOKEN))
        if kind == KIND_TOKEN:
            name = settings.get("secret", "?")
            return Grant(acts_as="", authority="", scope="",
                         lifetime="doesn't expire", starts_from=f"secrets file {name}")
        if kind == KIND_AWS:
            key_name = settings.get("access_key_id", "?")
            return Grant(acts_as="", authority="", scope="",
                         lifetime="doesn't expire",
                         starts_from=f"secrets file {key_name} (AWS keys)")
        return Grant(acts_as="", authority="", scope="",
                     lifetime="doesn't expire", starts_from="secrets file")


class _HostLoginProvider(CredentialProvider):
    """The host's own login for a named agent harness (e.g. Codex, Claude).

    `harness: codex` reads `~/.codex/auth.json` via the Codex agent provider,
    returning a short-lived JWT the renewal loop keeps current. Requires the
    host CLI to be logged in; raises `HostLoginError` if not.

    Not `project_definable`: it spends your personal login.
    """

    source = "host_login"
    kinds = (KIND_TOKEN,)
    project_definable = False

    def obtain(self, label: str, bottle_id: str,
               settings: Mapping[str, object], secrets: SecretSource,
               *, obtained: Mapping[str, LiveCredential] | None = None,
               ) -> LiveCredential:
        harness = str(settings.get("harness", ""))
        if not harness:
            raise ValueError(f"credential {label!r}: source 'host_login' requires 'harness: NAME'")
        # Deferred to avoid import-time circularity with agent_provider, which
        # imports from secret_source.
        from .agent_provider import get_provider  # pylint: disable=import-outside-toplevel
        from .errors import HostLoginError  # pylint: disable=import-outside-toplevel
        try:
            provider = get_provider(harness)
        except Exception as e:  # pylint: disable=broad-exception-caught
            raise ValueError(f"credential {label!r}: unknown harness {harness!r}: {e}") from e
        try:
            token, expires_at = provider.read_host_login()
        except (NotImplementedError, HostLoginError) as e:
            raise ValueError(
                f"credential {label!r}: harness {harness!r} host login: {e}"
            ) from e
        return LiveCredential(KIND_TOKEN, {"token": token}, expires_at,
                                f"host_login:{harness}")

    def describe(self, settings: Mapping[str, object]) -> Grant:
        harness = str(settings.get("harness", ""))
        return Grant(
            acts_as="", authority="", scope="",
            lifetime="until the host login expires",
            starts_from=f"host login ({harness})" if harness else "host login",
        )


class _FileProvider(CredentialProvider):
    """A credential read from files on the host.

    - `kind: ssh-key` (implied): `private_key_path:` names the private key;
      `public_key_path:` names the public half, defaulting to the private
      key's path plus `.pub` when that file exists (git-gate only needs the
      private key, so a missing public key is empty).
    - `kind: token`: `path:` names the file; its trimmed content is the token.

    `~` is expanded. The named files are part of the trust hash (`file_fields`).
    `renew` (the default, obtain again) re-reads them.

    Not `project_definable`: a long-lived personal key on the host shouldn't
    reach a project bottle.
    """

    source = "file"
    kinds = (KIND_SSH_KEY, KIND_TOKEN)
    project_definable = False
    file_fields: ClassVar[tuple[str, ...]] = ("path", "private_key_path", "public_key_path")

    def obtain(self, label: str, bottle_id: str,
               settings: Mapping[str, object], secrets: SecretSource,
               *, obtained: Mapping[str, LiveCredential] | None = None,
               ) -> LiveCredential:
        kind = str(settings.get("kind", KIND_SSH_KEY))
        if kind == KIND_TOKEN:
            path = _required_file(label, settings, "path", "kind 'token'")
            value = path.read_text(encoding="utf-8").strip()
            return LiveCredential(KIND_TOKEN, {"token": value}, None, f"file:{path}")
        if kind == KIND_SSH_KEY:
            priv_path = _required_file(label, settings, "private_key_path", "kind 'ssh-key'")
            pub_setting = settings.get("public_key_path")
            if isinstance(pub_setting, str) and pub_setting:
                pub_path = _required_file(label, settings, "public_key_path", "kind 'ssh-key'")
            else:
                pub_path = Path(str(priv_path) + ".pub")
            pub = pub_path.read_text(encoding="utf-8").strip() if pub_path.is_file() else ""
            return LiveCredential(KIND_SSH_KEY, {
                "private_key": priv_path.read_text(encoding="utf-8"),
                "public_key": pub,
            }, None, f"file:{priv_path}")
        raise ValueError(f"credential {label!r}: source 'file' does not support kind {kind!r}")

    def describe(self, settings: Mapping[str, object]) -> Grant:
        kind = str(settings.get("kind", KIND_SSH_KEY))
        where = settings.get("path" if kind == KIND_TOKEN else "private_key_path", "?")
        return Grant(acts_as="", authority="", scope="",
                     lifetime="doesn't expire", starts_from=f"file: {where}")


def _required_file(label: str, settings: Mapping[str, object], key: str, what: str) -> Path:
    """`settings[key]` as an existing file path, `~` expanded."""
    raw = settings.get(key)
    if not isinstance(raw, str) or not raw:
        raise ValueError(
            f"credential {label!r}: source 'file' with {what} requires "
            f"'{key}: /path/to/file'")
    path = Path(raw).expanduser()
    if not path.is_file():
        raise ValueError(f"credential {label!r}: source 'file': {key} not found: {path}")
    return path


class _GiteaDeployKeyProvider(CredentialProvider):
    """A per-bottle ed25519 deploy key on a Gitea repository.

    Mints a fresh keypair, registers the public half with the Gitea API, and
    revokes it at teardown. `token` must resolve to a Gitea personal access
    token (use `@label` for a credential defined earlier in the same block).

    `project_definable`: a scoped key, revoked at teardown, is safer than a
    raw secret.
    """

    source = "gitea_deploy_key"
    kinds = (KIND_SSH_KEY,)
    project_definable = True

    def obtain(self, label: str, bottle_id: str,
               settings: Mapping[str, object], secrets: SecretSource,
               *, obtained: Mapping[str, LiveCredential] | None = None,
               ) -> LiveCredential:
        del obtained  # a deploy key depends on no other credential
        api_url, token, repo, read_only = self._required(label, settings)
        from .deploy_key_provisioner import get_provisioner  # pylint: disable=import-outside-toplevel
        title = f"bot-bottle:{bottle_id}:{label}"
        prov = get_provisioner("gitea", token, api_url)
        # create() generates the keypair, registers the public half with Gitea,
        # and returns (key_id, private_key_bytes).
        from .deploy_key_provisioner import DeployKeyCollisionError  # pylint: disable=import-outside-toplevel
        try:
            key_id, priv_bytes = prov.create(repo, title, read_only=read_only)
        except DeployKeyCollisionError:
            # This bottle's own key from before its host controller restarted:
            # its private half is gone. Revoke it and make another.
            delete_titled = getattr(prov, "delete_titled", None)
            if delete_titled is None or not delete_titled(repo, title):
                raise
            key_id, priv_bytes = prov.create(repo, title, read_only=read_only)
        return LiveCredential(
            KIND_SSH_KEY,
            {"private_key": priv_bytes.decode(), "public_key": ""},
            None,
            f"gitea_deploy_key:{repo}",
            retire_data={"key_id": key_id, "api_url": api_url, "token": token, "repo": repo},
        )

    def retire(self, label: str, bottle_id: str, current: LiveCredential) -> None:
        rd = current.retire_data
        key_id = rd.get("key_id", "")
        api_url = rd.get("api_url", "")
        token = rd.get("token", "")
        repo = rd.get("repo", "")
        if not all([key_id, api_url, token, repo]):
            return
        from .deploy_key_provisioner import get_provisioner  # pylint: disable=import-outside-toplevel
        get_provisioner("gitea", token, api_url).delete(repo, key_id)
        log.info("credential %r: revoked Gitea deploy key %s on %s", label, key_id, repo)

    def describe(self, settings: Mapping[str, object]) -> Grant:
        repo = settings.get("repo", "?")
        api_url = settings.get("api_url", "")
        read_only = bool(settings.get("read_only", True))
        return Grant(
            acts_as=f"deploy key on {repo}",
            authority=str(api_url),
            scope="read-only" if read_only else "read-write",
            lifetime="until teardown (key revoked)",
            starts_from="Gitea API",
        )

    @staticmethod
    def _required(label: str, settings: Mapping[str, object]) -> tuple[str, str, str, bool]:
        api_url = str(settings.get("api_url", "")).strip()
        token = str(settings.get("token", "")).strip()
        repo = str(settings.get("repo", "")).strip()
        read_only = bool(settings.get("read_only", True))
        missing = [k for k, v in [("api_url", api_url), ("token", token), ("repo", repo)] if not v]
        if missing:
            raise ValueError(
                f"credential {label!r}: source 'gitea_deploy_key' requires: "
                + ", ".join(missing)
            )
        return api_url, token, repo, read_only


_AWS_CLI_TIMEOUT = 30


class _ProfileProvider(CredentialProvider):
    """AWS credentials from a named profile on the host.

    `profile: NAME` reads from `~/.aws/credentials` / `~/.aws/config` via
    the AWS CLI. Unlike `aws_role`, no new session is created; the profile's
    credentials (which may themselves be from SSO or a `credential_process`)
    are read directly. `renew` re-reads the profile.

    Not `project_definable`: a whole profile gives full access; use
    `aws_role` with a narrow role instead.
    """

    source = "aws_profile"
    kinds = (KIND_AWS,)
    project_definable = False

    def obtain(self, label: str, bottle_id: str,
               settings: Mapping[str, object], secrets: SecretSource,
               *, obtained: Mapping[str, LiveCredential] | None = None,
               ) -> LiveCredential:
        profile = str(settings.get("profile", "")).strip()
        if not profile:
            raise ValueError(f"credential {label!r}: source 'aws_profile' requires 'profile: NAME'")
        cmd = ["aws", "configure", "export-credentials",
               "--profile", profile, "--format", "process"]
        try:
            out = subprocess.check_output(cmd, timeout=_AWS_CLI_TIMEOUT, stderr=subprocess.PIPE)
        except FileNotFoundError as e:
            raise ValueError(
                f"credential {label!r}: 'aws' CLI not found; install awscli"
            ) from e
        except subprocess.CalledProcessError as e:
            raise ValueError(
                f"credential {label!r}: aws configure export-credentials failed: "
                f"{e.stderr.decode(errors='replace').strip()}"
            ) from e
        creds = json.loads(out)
        expires_str = creds.get("Expiration", "")
        expires_at: datetime | None = None
        if expires_str:
            expires_at = datetime.fromisoformat(expires_str.replace("Z", "+00:00"))
        values: dict[str, str] = {
            "access_key_id": creds["AccessKeyId"],
            "secret_access_key": creds["SecretAccessKey"],
        }
        if "SessionToken" in creds:
            values["session_token"] = creds["SessionToken"]
        return LiveCredential(KIND_AWS, values, expires_at, f"aws_profile:{profile}")

    def describe(self, settings: Mapping[str, object]) -> Grant:
        profile = settings.get("profile", "?")
        return Grant(
            acts_as="",
            authority="",
            scope="",
            lifetime="until the profile credentials expire",
            starts_from=f"AWS profile {profile!r}",
        )


def _sts_assume_role(
    access_key_id: str,
    secret_access_key: str,
    session_token: str | None,
    *,
    role_arn: str,
    session_name: str,
    duration_seconds: int = 3600,
    external_id: str | None = None,
    region: str = "us-east-1",
) -> dict[str, object]:
    """Call AWS STS AssumeRole using stdlib only (no boto3 required).

    Returns a dict with keys: access_key_id, secret_access_key, session_token,
    expires_at (datetime). Raises ValueError on API errors.
    """
    import hashlib  # pylint: disable=import-outside-toplevel
    import hmac  # pylint: disable=import-outside-toplevel
    import urllib.error  # pylint: disable=import-outside-toplevel
    import urllib.parse  # pylint: disable=import-outside-toplevel
    import urllib.request  # pylint: disable=import-outside-toplevel
    import xml.etree.ElementTree as ET  # pylint: disable=import-outside-toplevel
    from datetime import datetime, timezone  # pylint: disable=import-outside-toplevel

    now = datetime.now(timezone.utc)
    amz_date = now.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = now.strftime("%Y%m%d")
    host = "sts.amazonaws.com" if region == "us-east-1" else f"sts.{region}.amazonaws.com"

    params: dict[str, str] = {
        "Action": "AssumeRole",
        "DurationSeconds": str(duration_seconds),
        "RoleArn": role_arn,
        "RoleSessionName": session_name,
        "Version": "2011-06-15",
    }
    if external_id:
        params["ExternalId"] = external_id
    body = urllib.parse.urlencode(sorted(params.items()))
    payload_hash = hashlib.sha256(body.encode()).hexdigest()

    # Build canonical headers sorted by name; host must be included for signing
    # but NOT passed to urllib.request (it adds Host itself).
    sign_hdrs: list[tuple[str, str]] = [
        ("content-type", "application/x-www-form-urlencoded"),
        ("host", host),
        ("x-amz-date", amz_date),
    ]
    if session_token:
        sign_hdrs.append(("x-amz-security-token", session_token))
    sign_hdrs.sort()

    canonical_headers = "".join(f"{k}:{v}\n" for k, v in sign_hdrs)
    signed_headers = ";".join(k for k, _ in sign_hdrs)

    canonical_request = "\n".join([
        "POST", "/", "",
        canonical_headers,
        signed_headers,
        payload_hash,
    ])

    credential_scope = f"{date_stamp}/{region}/sts/aws4_request"
    string_to_sign = "\n".join([
        "AWS4-HMAC-SHA256",
        amz_date,
        credential_scope,
        hashlib.sha256(canonical_request.encode()).hexdigest(),
    ])

    def _sign(key: bytes, msg: str) -> bytes:
        return hmac.new(key, msg.encode(), hashlib.sha256).digest()

    sk = _sign(_sign(_sign(_sign(
        f"AWS4{secret_access_key}".encode(),
        date_stamp), region), "sts"), "aws4_request")
    signature = hmac.new(sk, string_to_sign.encode(), hashlib.sha256).hexdigest()

    auth = (
        f"AWS4-HMAC-SHA256 Credential={access_key_id}/{credential_scope}, "
        f"SignedHeaders={signed_headers}, Signature={signature}"
    )
    http_headers = {k.title(): v for k, v in sign_hdrs if k != "host"}
    http_headers["Authorization"] = auth

    req = urllib.request.Request(
        f"https://{host}/",
        data=body.encode(),
        headers=http_headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            xml_bytes = resp.read()
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            root = ET.fromstring(raw)
            ns = "https://sts.amazonaws.com/doc/2011-06-15/"
            code = root.findtext(f".//{{{ns}}}Code") or "Unknown"
            msg = root.findtext(f".//{{{ns}}}Message") or str(exc)
        except ET.ParseError:
            code, msg = "Unknown", str(exc)
        raise ValueError(f"STS AssumeRole: {code}: {msg}") from exc

    root = ET.fromstring(xml_bytes)
    ns = "https://sts.amazonaws.com/doc/2011-06-15/"
    creds_el = root.find(f".//{{{ns}}}Credentials")
    if creds_el is None:
        raise ValueError("STS AssumeRole: no Credentials in response")

    def _t(tag: str) -> str:
        el = creds_el.find(f"{{{ns}}}{tag}")
        return el.text or "" if el is not None else ""

    expires_str = _t("Expiration")
    expires_at: datetime | None = None
    if expires_str:
        expires_at = datetime.fromisoformat(expires_str.replace("Z", "+00:00"))

    return {
        "access_key_id": _t("AccessKeyId"),
        "secret_access_key": _t("SecretAccessKey"),
        "session_token": _t("SessionToken"),
        "expires_at": expires_at,
    }


class _AssumeRoleProvider(CredentialProvider):
    """Assumes an AWS IAM role, obtaining temporary credentials via STS AssumeRole.

    Required settings:
      role_arn: arn:aws:iam::123456789012:role/my-role

    Optional settings:
      base: @my-aws          — @label ref to an aws credential to use as the caller;
                               if absent, falls back to AWS_* environment variables.
      session_name: my-sess  — STS session name (default: the credential label).
      duration_seconds: 3600 — session lifetime in seconds (default 3600, max 43200).
      external_id: ...       — STS ExternalId condition key.
      region: us-east-1      — STS regional endpoint (default: global us-east-1).
    """

    source = "aws_role"
    kinds = (KIND_AWS,)
    project_definable = True

    def obtain(self, label: str, bottle_id: str,
               settings: Mapping[str, object], secrets: SecretSource,
               *, obtained: Mapping[str, LiveCredential] | None = None,
               ) -> LiveCredential:
        import os  # pylint: disable=import-outside-toplevel
        from . import sigil_ref  # pylint: disable=import-outside-toplevel

        role_arn = str(settings.get("role_arn", ""))
        if not role_arn:
            raise ValueError(f"credential {label!r}: source 'aws_role' requires 'role_arn'")

        session_name = str(settings.get("session_name", "") or label).replace("-", "_")
        duration = int(str(settings.get("duration_seconds") or 3600))
        external_id = settings.get("external_id")
        region = str(settings.get("region", "us-east-1") or "us-east-1")

        # Resolve the base AWS credential.
        base_ref = str(settings.get("base", "") or "")
        base_label = sigil_ref.cred_label(base_ref) if base_ref else ""
        base = (obtained or {}).get(base_label) if base_label else None

        if base_label and base is None:
            # Named but not found: never fall back to the host's own AWS
            # identity in its place.
            raise ValueError(f"credential {label!r}: base {base_ref!r} isn't a credential "
                             f"this bottle has obtained")
        if base is not None:
            access_key_id = str(base.values.get("access_key_id", ""))
            secret_access_key = str(base.values.get("secret_access_key", ""))
            session_token: str | None = base.values.get("session_token") or None  # type: ignore[assignment]
        else:
            access_key_id = os.environ.get("AWS_ACCESS_KEY_ID", "")
            secret_access_key = os.environ.get("AWS_SECRET_ACCESS_KEY", "")
            session_token = os.environ.get("AWS_SESSION_TOKEN") or None
            if not access_key_id or not secret_access_key:
                raise ValueError(
                    f"credential {label!r}: source 'aws_role' needs a 'base: @label' "
                    f"pointing to an aws credential, or AWS_ACCESS_KEY_ID / "
                    f"AWS_SECRET_ACCESS_KEY in the environment"
                )

        result = _sts_assume_role(
            access_key_id, secret_access_key, session_token,
            role_arn=role_arn,
            session_name=session_name,
            duration_seconds=duration,
            external_id=str(external_id) if external_id else None,
            region=region,
        )
        values = {
            "access_key_id": str(result["access_key_id"]),
            "secret_access_key": str(result["secret_access_key"]),
            "session_token": str(result["session_token"]),
        }
        return LiveCredential(KIND_AWS, values, result["expires_at"],  # type: ignore[arg-type]
                                f"aws_role:{role_arn}")

    def describe(self, settings: Mapping[str, object]) -> Grant:
        role_arn = str(settings.get("role_arn", "?"))
        role_name = role_arn.split("/")[-1] if "/" in role_arn else role_arn
        return Grant(
            acts_as=role_name,
            authority="AWS STS",
            scope="",
            lifetime="~1 hour (renewed before expiry)",
            starts_from=f"aws_role {role_arn}",
        )


class _MinterProvider(CredentialProvider):
    """`source: minter`: a credential the account's minter issues, named by its
    label in the minter's policy (`credential:`; `label:` before 0.1.26).

    Each issue is a lease (`minter_service`): the credential expires when the
    lease does, renewing extends both, and retiring ends the lease. On the
    admin host the minter is asked in-process. An agent host's request goes
    to the admin host over iroh (ADR 0025); until that link is here, it says
    this host isn't the admin host.

    `project_definable`: the policy's `project_bottles` decides whether a
    project bottle may have it, not the manifest.
    """

    source = "minter"
    kinds = (KIND_TOKEN,)
    project_definable = True

    @staticmethod
    def _ask(label: str, msg: dict[str, object]) -> dict[str, object]:
        # pylint: disable=import-outside-toplevel
        from .admin_host import is_admin_host
        from .minter_service import local_service, this_host
        if not is_admin_host():
            raise ValueError(
                f"credential {label!r}: source minter needs the account's minter, on "
                f"its admin host; this host isn't it")
        return local_service().handle(this_host(), msg)

    @staticmethod
    def _live(label: str, reply: dict[str, object]) -> LiveCredential:
        from .contract import minter_link as link  # pylint: disable=import-outside-toplevel
        if reply.get("type") != link.OBTAINED:
            raise ValueError(f"credential {label!r}: minter: {reply.get('error') or reply}")
        values = reply.get("values")
        return LiveCredential(
            str(reply.get("kind") or KIND_TOKEN),
            {str(k): str(v) for k, v in values.items()} if isinstance(values, dict) else {},
            datetime.fromisoformat(str(reply["expires_at"])),
            str(reply.get("principal") or f"minter:{label}"),
            retire_data={"lease": str(reply.get("lease", ""))},
            readable=reply.get("readable") is True)

    def obtain(self, label: str, bottle_id: str,
               settings: Mapping[str, object], secrets: SecretSource,
               *, obtained: Mapping[str, LiveCredential] | None = None,
               ) -> LiveCredential:
        credential = str(settings.get("credential") or settings.get("label") or label)
        return self._live(label, self._ask(label, {
            "type": "obtain", "credential": credential, "bottle": bottle_id,
            "project_bottle": settings.get("project_bottle") is True}))

    def renew(self, label: str, bottle_id: str, current: LiveCredential,
              settings: Mapping[str, object], secrets: SecretSource,
              *, obtained: Mapping[str, LiveCredential] | None = None,
              ) -> LiveCredential:
        from .contract import minter_link as link  # pylint: disable=import-outside-toplevel
        lease = current.retire_data.get("lease", "")
        reply = self._ask(label, {"type": "renew", "lease": lease})
        if reply.get("type") == link.MINTER_ERROR and reply.get("code") == link.UNKNOWN:
            # The lease ran out (or the minter forgot it): obtain a new one.
            return self.obtain(label, bottle_id, settings, secrets, obtained=obtained)
        return self._live(label, reply)

    def retire(self, label: str, bottle_id: str, current: LiveCredential) -> None:
        lease = current.retire_data.get("lease", "")
        if lease:
            self._ask(label, {"type": "retire", "lease": lease})

    def describe(self, settings: Mapping[str, object]) -> Grant:
        vault_label = str(settings.get("label", ""))
        return Grant(
            acts_as="",
            authority="minter",
            scope="",
            lifetime="until rotated (read again every few minutes)",
            starts_from=f"admin vault{f': {vault_label}' if vault_label else ''}",
        )


_BUILTIN_PROVIDERS: tuple[CredentialProvider, ...] = (
    _SecretProvider(),
    _HostLoginProvider(),
    _FileProvider(),
    _GiteaDeployKeyProvider(),
    _AssumeRoleProvider(),
    _ProfileProvider(),
    _MinterProvider(),
)


class CredentialRegistry:
    """Maps `source:` strings to their providers. Built-ins first; a user
    plugin under `~/.bot-bottle/contrib/<name>/credential_provider.py` shadows
    a built-in with the same `source` name."""

    def __init__(self, contrib_root: Path | None = None) -> None:
        self._providers: dict[str, CredentialProvider] = {
            p.source: p for p in _BUILTIN_PROVIDERS
        }
        self._load_user_contrib(contrib_root)

    def get(self, source: str) -> CredentialProvider | None:
        """The provider for `source`, or None."""
        return self._providers.get(source)

    def known_sources(self) -> frozenset[str]:
        return frozenset(self._providers)

    def _load_user_contrib(self, contrib_root: Path | None) -> None:
        if contrib_root is None:
            try:
                from .paths import bot_bottle_root  # pylint: disable=import-outside-toplevel
                contrib_root = bot_bottle_root() / "contrib"
            except Exception:  # noqa: BLE001
                return
        if not contrib_root.is_dir():
            return
        for entry in sorted(contrib_root.iterdir()):
            plugin = entry / "credential_provider.py"
            if not plugin.is_file():
                continue
            try:
                spec = importlib.util.spec_from_file_location(
                    f"bb_user_cred_{entry.name}", plugin)
                if spec is None or spec.loader is None:
                    continue
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)  # type: ignore[union-attr]
                for attr in vars(mod).values():
                    if (isinstance(attr, type) and issubclass(attr, CredentialProvider)
                            and attr is not CredentialProvider
                            and hasattr(attr, "source")):
                        provider = attr()
                        self._providers[provider.source] = provider
            except Exception as exc:  # noqa: BLE001
                log.warning("credential_provider %s: %s", plugin, exc)


# A module-level default registry; the host controller may build its own with
# a custom contrib_root.
_default_registry: CredentialRegistry | None = None


def default_registry() -> CredentialRegistry:
    global _default_registry  # noqa: PLW0603
    if _default_registry is None:
        _default_registry = CredentialRegistry()
    return _default_registry


__all__ = [
    "AUTH_AWS_KINDS", "AUTH_BEARER_KINDS", "ENV_KINDS", "GIT_KEY_KINDS",
    "CredentialProvider", "CredentialRegistry",
    "Grant", "KIND_AWS", "KIND_SSH_KEY", "KIND_TOKEN", "KIND_FIELDS",
    "KNOWN_KINDS", "LiveCredential", "MintedCredential", "default_registry",
    "_AssumeRoleProvider", "_FileProvider", "_ProfileProvider", "_MinterProvider",
    "_sts_assume_role",
]
