"""ManifestCredential: parsing the `credentials:` block.

A credential is a label, a source, its settings, and a kind. The source names
how it's made; the kind names what it is. When a source makes only one kind the
kind is implied, so `kind:` is usually omitted.

`@label` refs in `env:`, `auth.value`, `git_gate.repos.<name>.key` and other
credentials' settings point here. This module re-exports `is_cred_ref` and
`cred_label` from `sigil_ref` for callers that need to detect an `@label`
reference, and has `check_cred_refs` to validate them after both
`credentials:` and `env:`/`egress` are parsed.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass

from .. import sigil_ref
from ..credentials import (
    ENV_KINDS, KIND_AWS, KIND_TOKEN,
    KNOWN_KINDS, CredentialRegistry, default_registry,
)
from .util import ManifestError, as_json_object, as_value_dict

# Where a credential comes from (ADR 0025): the agent's own host, or the
# account's minter. A host credential has a `type`; a login, its `tool`.
ORIGIN_HOST = "host"
ORIGIN_MINTER = "minter"
HOST_TYPES = ("secret", "login", "file")
# A login's tool, and the provider that reads it.
LOGIN_TOOLS: dict[str, str] = {"claude": "host_login", "codex": "host_login",
                               "aws": "aws_profile"}

# Provider ids whose `kind` is implied (they obtain exactly one kind).
_IMPLIED_KINDS: dict[str, str] = {
    "host_login": KIND_TOKEN,
    "aws_role": "aws",
    "aws_profile": "aws",
    "file": "ssh-key",
    "gitea_deploy_key": "ssh-key",
    "minter": KIND_TOKEN,
    # `secret` can obtain any kind, so its kind is never implied.
}

# Sources by their names before `source: host|minter` (0.1.26), and earlier
# renames: each still loads, with a warning, and `bot-bottle bottles migrate`
# rewrites it (manifest/upgrade.py).
OLD_SOURCES = frozenset({"secret", "host_login", "file", "aws_profile", "profile",
                         "vault", "assume_role"})
# Provider ids by an old name a re-adoption record may still hold.
OLD_PROVIDER_IDS: dict[str, str] = {"vault": "minter", "profile": "aws_profile",
                                    "assume_role": "aws_role"}
_WARNED_OLD: set[tuple[str, str]] = set()


def _warn_old_source(bottle: str, label: str, old: str, new: Mapping[str, object]) -> None:
    """Once per bottle and credential: say the source's new form."""
    if (bottle, label) in _WARNED_OLD:
        return
    _WARNED_OLD.add((bottle, label))
    from ..lib.log import warn  # pylint: disable=import-outside-toplevel
    said = ", ".join(f"{k}: {new[k]}" for k in ("source", "type", "tool") if k in new)
    warn(f"bottle '{bottle}' credentials.{label}: source '{old}' is now '{said}'; "
         f"`bot-bottle bottles migrate {bottle}` rewrites it")


# Made on the agent host, deprecated in 0.1.26 for the minter's `mint:`
# (ADR 0025): each still works, with a warning, for one release.
MADE_ON_HOST = frozenset({"aws_role", "gitea_deploy_key"})


def _warn_made_on_host(bottle: str, label: str, source: str) -> None:
    """Once per bottle and credential: say where it moves."""
    if (bottle, label) in _WARNED_OLD:
        return
    _WARNED_OLD.add((bottle, label))
    from ..lib.log import warn  # pylint: disable=import-outside-toplevel
    warn(f"bottle '{bottle}' credentials.{label}: source '{source}' made on this host is "
         f"deprecated and stops working in the next release: put it in the admin host's "
         f"minter.yml as `mint: {source}`, and name it here as "
         f"`{{source: minter, credential: <its label>, kind: "
         f"{_IMPLIED_KINDS[source]}}}`")


def current_form(entry: Mapping[str, object]) -> dict[str, object]:
    """A credential entry written with an old source name, in the current form
    (`source: host` with its `type`, or `source: minter`); any other as it is."""
    d = dict(entry)
    old = d.get("source")
    if old not in OLD_SOURCES:
        return d
    rest = {k: v for k, v in d.items() if k != "source"}
    if old in ("secret", "file"):
        return {"source": ORIGIN_HOST, "type": old, **rest}
    if old == "host_login":
        if rest.get("harness") not in ("claude", "codex"):
            return d  # no login tool to name: the provider says what's wrong
        tool = rest.pop("harness")
        return {"source": ORIGIN_HOST, "type": "login", "tool": tool, **rest}
    if old in ("aws_profile", "profile"):
        return {"source": ORIGIN_HOST, "type": "login", "tool": "aws", **rest}
    if old == "vault":
        credential = rest.pop("label", "")
        return {"source": ORIGIN_MINTER, "credential": credential, **rest}
    return {"source": "aws_role", **rest}  # assume_role


def _provider_form(ctx: str, d: Mapping[str, object]) -> tuple[str, str, dict[str, object]]:
    """`d` (the current form) as (provider id, origin, its other keys, settings
    as the provider takes them). ManifestError for a `type` or `tool` it
    doesn't name."""
    source = d.get("source")
    rest = {k: v for k, v in d.items() if k not in ("source", "type", "tool")}
    if source == ORIGIN_MINTER:
        if "credential" in rest and (not isinstance(rest["credential"], str)
                                     or not rest["credential"]):
            raise ManifestError(f"{ctx}: 'credential' must name a minter credential")
        if "credential" not in rest:
            raise ManifestError(f"{ctx}: source minter needs 'credential: LABEL', "
                                f"a credential in the minter's policy")
        return "minter", ORIGIN_MINTER, rest
    if source != ORIGIN_HOST:
        return str(source), ORIGIN_HOST, {k: v for k, v in d.items() if k != "source"}
    typ = d.get("type")
    if typ not in HOST_TYPES:
        raise ManifestError(f"{ctx}: source host needs 'type': one of {', '.join(HOST_TYPES)}")
    if typ != "login":
        if "tool" in d:
            raise ManifestError(f"{ctx}: 'tool' is for type login")
        return str(typ), ORIGIN_HOST, rest
    tool = d.get("tool")
    if tool not in LOGIN_TOOLS:
        raise ManifestError(f"{ctx}: type login needs 'tool': one of "
                            f"{', '.join(LOGIN_TOOLS)}")
    if "kind" in rest:
        raise ManifestError(f"{ctx}: a login's kind follows from its tool; drop 'kind'")
    if tool == "aws":
        return "aws_profile", ORIGIN_HOST, {"profile": "default", **rest}
    if "profile" in rest:
        raise ManifestError(f"{ctx}: 'profile' is for tool aws")
    return "host_login", ORIGIN_HOST, {"harness": tool, **rest}


# The built-in providers' ids (anything else in the registry is a user source).
_BUILT_IN = frozenset({"secret", "host_login", "aws_profile", "file", "minter",
                       "aws_role", "gitea_deploy_key"})

_SOURCE_SETTINGS: dict[str, frozenset[str]] = {
    "secret": frozenset({"kind", "secret", "access_key_id", "secret_access_key",
                         "session_token", "private_key", "public_key"}),
    "host_login": frozenset({"harness"}),
    "file": frozenset({"path", "private_key_path", "public_key_path"}),
    "gitea_deploy_key": frozenset({"api_url", "token", "repo", "read_only"}),
    "aws_profile": frozenset({"profile"}),
    "aws_role": frozenset({"role_arn", "base", "session_name",
                              "duration_seconds", "external_id", "region"}),
    # `minter`: credential (a label in the minter's policy). The host asking is
    # this one, never a setting. No kind: always token.
    "minter": frozenset({"credential"}),
}


# Re-exported from `sigil_ref`, where `@label` is parsed with the other value
# forms, for callers that import them from here.
is_cred_ref = sigil_ref.is_cred_ref
cred_label = sigil_ref.cred_label
parse_cred_label = sigil_ref.cred_label


@dataclass(frozen=True)
class ManifestCredential:
    """One entry under `credentials:`."""

    label: str
    # The provider that obtains it: `secret`, `host_login`, `aws_profile`,
    # `file`, `minter`, `aws_role`, `gitea_deploy_key` or a user source.
    source: str
    # Resolved kind; never empty after `from_dict`.
    kind: str
    # Raw settings dict (source-specific keys and values).
    settings: Mapping[str, object]
    # `agent_can_read: true` lets the agent pull the real value via a helper.
    # Chunk 1: always False (the field is validated and rejected in project
    # bottles, but accepted in host bottles for forward-compatibility).
    agent_can_read: bool = False
    # Where it comes from (ADR 0025): ORIGIN_HOST or ORIGIN_MINTER.
    origin: str = ORIGIN_HOST

    @classmethod
    def from_dict(
        cls,
        label: str,
        bottle: str,
        raw: object,
        *,
        project_bottle: bool = False,
        registry: CredentialRegistry | None = None,
    ) -> "ManifestCredential":
        ctx = f"bottle '{bottle}' credentials.{label}"
        d = as_json_object(raw, ctx)
        reg = registry or default_registry()

        # --- source ---
        source_raw = d.get("source")
        if not isinstance(source_raw, str) or not source_raw:
            raise ManifestError(f"{ctx}: 'source' is required: host or minter")
        if source_raw in OLD_SOURCES:
            d = current_form(d)
            _warn_old_source(bottle, label, source_raw, d)
        source, origin, d = _provider_form(ctx, d)
        if source in MADE_ON_HOST:
            _warn_made_on_host(bottle, label, source)

        provider = reg.get(source)
        if provider is None:
            known = ", ".join(sorted(set(reg.known_sources()) - _BUILT_IN))
            raise ManifestError(
                f"{ctx}: unknown source {source!r}; it's host (with a type: "
                f"{', '.join(HOST_TYPES)}) or minter"
                + (f"; user sources here are {known}" if known else "")
            )

        # --- project_definable ---
        if project_bottle and not provider.project_definable:
            raise ManifestError(
                f"{ctx}: {_said(source)} may not be used in a project bottle"
            )

        # --- kind ---
        implied = _IMPLIED_KINDS.get(source)
        kind_raw = d.get("kind")
        if kind_raw is None:
            if len(provider.kinds) == 1:
                kind = provider.kinds[0]
            elif implied is not None:
                kind = implied
            elif source == "secret":
                kind = KIND_TOKEN  # default for secret source
            else:
                kinds_str = ", ".join(provider.kinds)
                raise ManifestError(
                    f"{ctx}: 'kind' is required for {_said(source)}; "
                    f"one of {kinds_str}"
                )
        else:
            if not isinstance(kind_raw, str):
                raise ManifestError(f"{ctx}: 'kind' must be a string")
            kind = kind_raw
            if kind not in KNOWN_KINDS:
                raise ManifestError(
                    f"{ctx}: unknown kind {kind!r}; "
                    f"one of {', '.join(sorted(KNOWN_KINDS))}"
                )
            if kind not in provider.kinds:
                raise ManifestError(
                    f"{ctx}: {_said(source)} cannot make kind {kind!r}; "
                    f"it makes {', '.join(provider.kinds)}"
                )

        # --- agent_can_read ---
        acr_raw = d.get("agent_can_read", False)
        if not isinstance(acr_raw, bool):
            raise ManifestError(f"{ctx}: 'agent_can_read' must be true or false")
        if acr_raw and project_bottle:
            raise ManifestError(
                f"{ctx}: 'agent_can_read' may not be set in a project bottle"
            )

        # --- settings (source-specific) ---
        allowed = _SOURCE_SETTINGS.get(source)
        settings_keys = frozenset(d) - {"kind", "agent_can_read"}
        if allowed is not None:
            unknown = settings_keys - allowed
            if unknown:
                raise ManifestError(
                    f"{ctx}: unknown setting(s) {sorted(unknown)} for {_said(source)}"
                )

        settings: dict[str, object] = {
            k: v for k, v in d.items()
            if k not in ("kind", "agent_can_read")
        }

        # Source-specific required settings.
        if source == "secret":
            _check_secret_settings(ctx, kind, settings)
        elif source == "file":
            _check_file_settings(ctx, kind, settings)
        else:
            # For non-secret sources, validate every string value as a valid
            # sigil expression (secret:NAME, ${VAR}, ?message, @label, literal).
            # source:secret is exempt — its values are always bare secret names.
            settings = dict(as_value_dict(settings, ctx))
            if source == "aws_role":
                _check_aws_role_settings(ctx, settings)

        # Keep the resolved kind in the settings, so `provider.obtain()` (at
        # launch and when a re-adopted bottle is re-obtained) receives it even
        # when the manifest left it implied.
        settings["kind"] = kind
        if source == "minter":
            # The minter's policy decides whether a project bottle may have it.
            settings["project_bottle"] = project_bottle

        return cls(
            label=label, source=source, kind=kind,
            settings=settings, agent_can_read=acr_raw, origin=origin,
        )


def _said(provider_id: str) -> str:
    """A provider id as the manifest writes it, for messages."""
    return {"secret": "type secret", "file": "type file", "host_login": "a Claude or Codex login",
            "aws_profile": "an AWS login", "minter": "source minter"}.get(
                provider_id, f"source {provider_id!r}")


def parse_credentials_block(
    bottle: str,
    raw: object,
    *,
    project_bottle: bool = False,
    registry: CredentialRegistry | None = None,
) -> dict[str, ManifestCredential]:
    """Parse `credentials:` → `{label: ManifestCredential}`.

    Labels are kebab-case (the same pattern as bottle names). An empty block
    is fine; None is treated as absent.
    """
    if raw is None:
        return {}
    d = as_json_object(raw, f"bottle '{bottle}' credentials")
    out: dict[str, ManifestCredential] = {}
    for label, entry in d.items():
        if not re.match(r"^[a-z][a-z0-9-]*$", label):
            raise ManifestError(
                f"bottle '{bottle}' credentials: label {label!r} must be "
                f"kebab-case (a-z, 0-9, hyphen, starting with a letter)"
            )
        out[label] = ManifestCredential.from_dict(
            label, bottle, entry,
            project_bottle=project_bottle,
            registry=registry,
        )
    return out


def check_cred_refs(
    bottle: str,
    credentials: Mapping[str, ManifestCredential],
    env_cred_vars: Mapping[str, str],
    route_cred_labels: frozenset[str],
    git_key_cred_labels: frozenset[str],
    route_sigv4_labels: frozenset[str] = frozenset(),
) -> None:
    """Cross-validate `@label` references after all blocks are parsed.

    - Every `@label` names an existing credential.
    - Kind checks: `env` and bearer/token/header auth take `token` credentials;
      `aws-sigv4` auth takes `aws` credentials; git-gate keys take `ssh-key`.
    - Unswappable placeholder: an `@label` in `env:` must have at least one
      egress route or git-gate key that uses the same credential (otherwise
      the placeholder the agent holds has nowhere to be swapped).
    - A credential's settings may use `@label` (a deploy key obtained with an
      API token credential): each must name a declared credential, and the
      references must not form a cycle.
    """
    all_labels = (
        frozenset(env_cred_vars.values())
        | route_cred_labels
        | git_key_cred_labels
        | route_sigv4_labels
    )
    for label in all_labels:
        if label not in credentials:
            raise ManifestError(
                f"bottle '{bottle}': credential {label!r} is used but not "
                f"declared in 'credentials:'"
            )

    # Kind checks for env vars.
    for var, label in env_cred_vars.items():
        cred = credentials[label]
        if cred.kind not in ENV_KINDS:
            raise ManifestError(
                f"bottle '{bottle}' env {var}: credential {label!r} is kind "
                f"{cred.kind!r}; env vars only accept {', '.join(sorted(ENV_KINDS))}"
            )

    # Kind checks for bearer/token/header auth routes: must be `token` kind.
    bearer_route_labels = route_cred_labels - route_sigv4_labels
    for label in bearer_route_labels:
        cred = credentials[label]
        if cred.kind not in ENV_KINDS:
            raise ManifestError(
                f"bottle '{bottle}' egress route auth: credential {label!r} is kind "
                f"{cred.kind!r}; bearer/token/header auth requires kind "
                f"{', '.join(sorted(ENV_KINDS))}"
            )

    # Kind checks for aws-sigv4 auth routes: must be `aws` kind.
    for label in route_sigv4_labels:
        cred = credentials[label]
        if cred.kind != KIND_AWS:
            raise ManifestError(
                f"bottle '{bottle}' egress route auth (type: aws-sigv4): "
                f"credential {label!r} is kind {cred.kind!r}; "
                f"aws-sigv4 requires kind 'aws'"
            )

    # Kind checks for git-gate keys.
    for label in git_key_cred_labels:
        cred = credentials[label]
        if cred.kind != "ssh-key":
            raise ManifestError(
                f"bottle '{bottle}' git_gate.repos key: credential {label!r} is "
                f"kind {cred.kind!r}; git-gate keys require kind 'ssh-key'"
            )

    # Unswappable placeholder check: every env credential must be used in
    # at least one egress route or git-gate key so the gateway can swap it.
    swappable = route_cred_labels | git_key_cred_labels
    for var, label in env_cred_vars.items():
        if label not in swappable:
            raise ManifestError(
                f"bottle '{bottle}' env {var}: credential {label!r}'s placeholder "
                f"is never swapped — add an egress route that uses {label!r} in "
                f"its auth, or remove it from env"
            )

    # @label refs in settings: each names a credential, and no cycles.
    dep_graph: dict[str, frozenset[str]] = {}
    for label, cred in credentials.items():
        deps = settings_cred_deps(cred.settings)
        for dep in sorted(deps):
            if dep not in credentials:
                raise ManifestError(
                    f"bottle '{bottle}' credentials.{label}: @{dep} names no "
                    f"declared credential"
                )
        dep_graph[label] = deps
    _check_cycles(bottle, dep_graph)


def settings_cred_deps(settings: Mapping[str, object]) -> frozenset[str]:
    """The credential labels a credential's settings reference with `@label`."""
    return frozenset(
        parse_cred_label(v) for v in settings.values()
        if isinstance(v, str) and is_cred_ref(v)
    )


def _check_cycles(bottle: str, graph: Mapping[str, frozenset[str]]) -> None:
    """Fail on a cycle in the credential dependency graph (depth-first)."""
    visiting: set[str] = set()
    visited: set[str] = set()

    def dfs(node: str, path: list[str]) -> None:
        if node in visiting:
            cycle = " → ".join(path[path.index(node):] + [node])
            raise ManifestError(f"bottle '{bottle}': credential cycle: {cycle}")
        if node in visited:
            return
        visiting.add(node)
        path.append(node)
        for dep in sorted(graph.get(node, frozenset())):
            dfs(dep, path)
        path.pop()
        visiting.discard(node)
        visited.add(node)

    for node in sorted(graph):
        dfs(node, [])


def _check_aws_role_settings(ctx: str, settings: Mapping[str, object]) -> None:
    role_arn = settings.get("role_arn")
    if not isinstance(role_arn, str) or not role_arn:
        raise ManifestError(
            f"{ctx}: source 'aws_role' requires 'role_arn: arn:aws:iam::ACCOUNT:role/NAME'"
        )
    base = settings.get("base")
    if base is not None and not sigil_ref.is_cred_ref(str(base)):
        raise ManifestError(
            f"{ctx}: 'base' must be an @label credential reference (e.g. 'base: @my-aws'), "
            f"got {base!r}"
        )


def _check_file_settings(ctx: str, kind: str, settings: Mapping[str, object]) -> None:
    """`file` needs `path` for a token and `private_key_path` for an ssh-key;
    `public_key_path` is optional (defaults to the private key's `.pub`)."""
    required = "path" if kind == KIND_TOKEN else "private_key_path"
    for key in (required, "public_key_path"):
        val = settings.get(key)
        if key == "public_key_path" and val is None:
            continue
        if not isinstance(val, str) or not val:
            raise ManifestError(
                f"{ctx}: source 'file' with kind {kind!r} requires "
                f"'{key}: /path/to/file' (a non-empty string)"
            )


def _check_secret_settings(ctx: str, kind: str, settings: Mapping[str, object]) -> None:
    if kind == KIND_TOKEN:
        if "secret" not in settings:
            raise ManifestError(
                f"{ctx}: source 'secret' with kind 'token' requires 'secret: NAME'"
            )
        name = settings["secret"]
        if not isinstance(name, str) or not name:
            raise ManifestError(f"{ctx}: 'secret' must be a non-empty string")
    elif kind == "aws":
        for field in ("access_key_id", "secret_access_key"):
            val = settings.get(field)
            if not isinstance(val, str) or not val:
                raise ManifestError(
                    f"{ctx}: source 'secret' with kind 'aws' requires "
                    f"'{field}: NAME' (a non-empty string)"
                )
    elif kind == "ssh-key":
        for field in ("private_key", "public_key"):
            val = settings.get(field)
            if not isinstance(val, str) or not val:
                raise ManifestError(
                    f"{ctx}: source 'secret' with kind 'ssh-key' requires "
                    f"'{field}: NAME' (a non-empty string)"
                )


__all__ = [
    "OLD_SOURCES",
    "ManifestCredential",
    "check_cred_refs",
    "cred_label",
    "is_cred_ref",
    "parse_cred_label",
    "parse_credentials_block",
    "settings_cred_deps",
]
