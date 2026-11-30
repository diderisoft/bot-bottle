"""Obtaining and re-adopting `credentials:` block entries.

`obtain_cred_block` is called between `backend.prepare()` and `backend.launch()`
in the host controller launch path.  `recredential` and `recredential_block`
are called from `BottleService.adopt()` to re-establish the credential state
for bottles that survived a daemon restart.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ...credentials import (
    KIND_AWS, KIND_SSH_KEY, KIND_TOKEN,
    CredentialProvider, CredentialRegistry, LiveCredential,
    default_registry,
)
from ... import sigil_ref as _sigil_ref
from ...egress.service import cred_token_ref
from ...lib import log
from ... import sigil_ref
from ...manifest.credentials import is_cred_ref, parse_cred_label
from ...paths import host_secrets_path
from ...secret_source import SecretSource

if TYPE_CHECKING:
    from ...backend.plan import BottlePlan
    from ...manifest.credentials import ManifestCredential

# (label, live, provider, settings, renewal_secrets, slots)
# `slots` maps each kind field (usually "token") to the EGRESS_TOKEN_N names
# that carry it; the CredentialRenewer uses these when pushing renewed values.
CredEntry = tuple[
    str,
    LiveCredential,
    CredentialProvider,
    Mapping[str, object],
    SecretSource,
    dict[str, tuple[str, ...]],
]


def _topo_sort(label_settings: Mapping[str, Mapping[str, object]]) -> list[str]:
    """Return credential labels in dependency order: deps before dependents.

    Only considers `@label` refs in settings that point to another credential in
    the same block; other sigils and missing labels are ignored.
    """
    def _deps(settings: Mapping[str, object]) -> frozenset[str]:
        return frozenset(
            _sigil_ref.cred_label(str(v))
            for v in settings.values()
            if isinstance(v, str) and _sigil_ref.is_cred_ref(v)
            and _sigil_ref.cred_label(str(v)) in label_settings
        )

    result: list[str] = []
    visited: set[str] = set()

    def _visit(label: str) -> None:
        if label in visited:
            return
        visited.add(label)
        for dep in _deps(label_settings[label]):
            _visit(dep)
        result.append(label)

    for lbl in label_settings:
        _visit(lbl)
    return result


def obtain_cred_block(
    plan: "BottlePlan",
    identity: str,
    launch_secrets: SecretSource,
    *,
    registry: CredentialRegistry | None = None,
) -> tuple["BottlePlan", list[CredEntry]]:
    """Obtain all `credentials:` block entries that need live values.

    - `source: secret` token and aws credentials are skipped: they already
      resolve from the host secrets store via `EgressTokenSecrets._route_refs`.
      Their values are still collected for `@label` references.
    - `source: secret, kind: ssh-key` has no such path (git-gate reads the key
      from a file), so it is obtained here like every other source.
    - Token values go into `plan.obtained_cred_values` so `egress_secrets` can
      find them when `launch()` calls `registration_tokens()`; ssh-key values
      go into `plan.obtained_ssh_keys` for git-gate to write as key files.
    - Settings values of the form `@label` are resolved to the value of the
      credential named `label`, which must come earlier in the block
      (declaration order; unknown labels and cycles fail at manifest load).
    - `agent_can_read` credentials' values go into `plan.readable_cred_values`
      (with a warning), for the gateway's `/bb-credential` endpoint.
    - The returned `cred_entries` list is passed to `CredentialRenewer.add()`
      after the bottle is running.
    - `launch_secrets` (the launch-time `LaunchSecrets` with `request.answers`)
      is used for `obtain()`; renewal uses a fresh `FileSecrets` so the launch's
      transient answers aren't captured.
    """
    reg = registry or default_registry()
    credentials = getattr(plan.manifest.bottle, "credentials", {})
    if not credentials:
        return plan, []

    from ...secret_source import FileSecrets  # pylint: disable=import-outside-toplevel
    renewal_secrets = FileSecrets(host_secrets_path())

    # label -> token value, and label -> every field, for `@label` resolution.
    resolved_tokens: dict[str, str] = {}
    resolved_all_fields: dict[str, dict[str, str]] = {}

    obtained_values: dict[str, str] = {}
    obtained_ssh_keys: dict[str, dict[str, str]] = {}
    readable: dict[str, dict[str, str]] = {}  # label -> fields, for agent_can_read
    obtained_so_far: dict[str, LiveCredential] = {}
    cred_entries: list[CredEntry] = []

    sorted_labels = _topo_sort({lbl: c.settings for lbl, c in credentials.items()})
    referenced = {parse_cred_label(v) for c in credentials.values() for v in c.settings.values()
                  if isinstance(v, str) and is_cred_ref(v)}
    for label in sorted_labels:
        cred = credentials[label]
        if cred.source == "secret" and cred.kind != KIND_SSH_KEY:
            _collect_secret_tokens(label, cred, launch_secrets, resolved_tokens,
                                   resolved_all_fields)
            # For source:secret, kind:aws credentials that are used by an
            # aws-sigv4 route: write the per-field synthetic refs so the
            # EgressTokenSecrets resolver can find them in obtained_cred_values.
            if cred.kind == KIND_AWS:
                token_ref = cred_token_ref(label, cred)
                _write_aws_subfield_refs(obtained_values, token_ref,
                                         resolved_all_fields.get(label, {}))
            # Another credential may name it as its base (`@label`): at launch
            # and at each renewal, as an obtained one would be.
            as_obtained = LiveCredential(cred.kind, dict(resolved_all_fields.get(label, {})),
                                         None, f"secret:{label}")
            obtained_so_far[label] = as_obtained
            secret_provider = reg.get("secret")
            if label in referenced and secret_provider is not None:
                cred_entries.append((label, as_obtained, secret_provider, cred.settings,
                                     renewal_secrets, {}))
            if cred.agent_can_read:  # not live, but readable as any other
                readable[label] = dict(resolved_all_fields.get(label, {}))
                log.warn(f"credential {label!r}: agent_can_read is set; "
                         "the real credential value will be readable inside the bottle")
            continue

        provider = reg.get(cred.source)
        if provider is None:
            continue

        settings = _resolve_settings(cred.settings, resolved_tokens, resolved_all_fields)
        live = provider.obtain(label, identity, settings, launch_secrets,
                               obtained=obtained_so_far)
        obtained_so_far[label] = live
        resolved_all_fields[label] = dict(live.values)

        token_ref = cred_token_ref(label, cred)

        if cred.kind == KIND_TOKEN:
            token_val = live.values.get("token", "")
            resolved_tokens[label] = token_val
            obtained_values[token_ref] = token_val
        elif cred.kind == KIND_AWS:
            # For aws-sigv4 routes: write per-field synthetic refs into
            # obtained_cred_values so EgressTokenSecrets can resolve
            # __cred__LABEL__akid, __cred__LABEL__secret, __cred__LABEL__session.
            _write_aws_subfield_refs(obtained_values, token_ref, dict(live.values))
        elif cred.kind == KIND_SSH_KEY:
            obtained_ssh_keys[label] = dict(live.values)

        if cred.agent_can_read:
            if not live.readable:
                raise ValueError(
                    f"credential {label!r}: agent_can_read is set, but its issuer doesn't "
                    "let the agent read it (the admin host's minter policy says "
                    "agent_can_read: false)")
            readable[label] = dict(live.values)
            log.warn(
                f"credential {label!r}: agent_can_read is set; "
                "the real credential value will be readable inside the bottle"
            )

        slots = _build_slots(plan.egress_plan.token_env_map, token_ref, live)
        cred_entries.append((label, live, provider, settings, renewal_secrets, slots))

    if not obtained_values and not obtained_ssh_keys and not cred_entries and not readable:
        return plan, []

    updated = dataclasses.replace(
        plan,
        obtained_cred_values={**plan.obtained_cred_values, **obtained_values},
        obtained_ssh_keys={**plan.obtained_ssh_keys, **obtained_ssh_keys},
        readable_cred_values={**plan.readable_cred_values, **readable},
    )
    return updated, cred_entries


def _collect_secret_tokens(
    label: str,
    cred: "ManifestCredential",
    secrets: SecretSource,
    resolved_tokens: dict[str, str],
    resolved_all_fields: dict[str, dict[str, str]],
) -> None:
    """Add a `source: secret` credential's values to the resolution maps."""
    if cred.kind == KIND_TOKEN:
        name = cred.settings.get("secret")
        if isinstance(name, str):
            val = secrets.get(name) or ""
            resolved_tokens[label] = val
            resolved_all_fields[label] = {"token": val}
        return
    fields: dict[str, str] = {}
    for field_name in ("access_key_id", "secret_access_key", "session_token"):
        name = cred.settings.get(field_name)
        if isinstance(name, str):
            fields[field_name] = secrets.get(name) or ""
    resolved_all_fields[label] = fields


def _resolve_settings(
    settings: Mapping[str, object],
    resolved_tokens: Mapping[str, str],
    resolved_all_fields: Mapping[str, Mapping[str, str]],
) -> dict[str, object]:
    """`settings` with each `@label` value replaced by that credential's value.

    Single-field credentials (token): replaced with the token value.
    Multi-field credentials (aws): the `@label` is preserved so the provider
    can look up the full object via `obtained`. An unknown label passes
    through unchanged (manifest validation has already refused it); a leading
    `@@` becomes `@`."""
    out: dict[str, object] = {}
    for key, value in settings.items():
        if isinstance(value, str) and is_cred_ref(value):
            ref = parse_cred_label(value)
            if ref in resolved_tokens:
                out[key] = resolved_tokens[ref]
            elif ref in resolved_all_fields:
                fields = resolved_all_fields[ref]
                if len(fields) == 1:
                    out[key] = next(iter(fields.values()), "")
                else:
                    # Multi-field credential: preserve @label for obtained lookup.
                    out[key] = value
            else:
                out[key] = value
        elif isinstance(value, str):
            out[key] = sigil_ref.literal(value)  # `@@x` is a literal `@x`
        else:
            out[key] = value
    return out


def _write_aws_subfield_refs(
    obtained_values: dict[str, str],
    token_ref: str,
    fields: Mapping[str, str],
) -> None:
    """Write per-field synthetic refs for an aws credential into obtained_values.

    For token_ref = "__cred__aws-dev" this writes:
      "__cred__aws-dev__akid"    = access_key_id value
      "__cred__aws-dev__secret"  = secret_access_key value
      "__cred__aws-dev__session" = session_token value (or "" if absent)

    These are what egress_token_env_map maps the EGRESS_TOKEN_N_AKID/SECRET/SESSION
    slots to, so EgressTokenSecrets can resolve them.
    """
    obtained_values[f"{token_ref}__akid"] = fields.get("access_key_id", "")
    obtained_values[f"{token_ref}__secret"] = fields.get("secret_access_key", "")
    obtained_values[f"{token_ref}__session"] = fields.get("session_token", "")


def _build_slots(
    token_env_map: dict[str, str],
    token_ref: str,
    live: LiveCredential,
) -> dict[str, tuple[str, ...]]:
    """The `EGRESS_TOKEN_N` slots that carry each of `live.values`'s fields.

    For kind:aws, the token_env_map has synthetic sub-ref entries
    (e.g. __cred__aws-dev__akid → EGRESS_TOKEN_0_AKID). Match each field
    to its sub-ref slot instead of trying to match the base token_ref.
    """
    if live.kind == KIND_AWS:
        # Synthetic sub-refs: __cred__LABEL__akid/secret/session
        from ...egress.service import AWS_FIELD_SUFFIXES as FIELD_TO_SUFFIX  # pylint: disable=import-outside-toplevel
        out: dict[str, tuple[str, ...]] = {}
        for field_name in live.values:
            suffix = FIELD_TO_SUFFIX.get(field_name)
            if suffix is None:
                continue
            sub_ref = f"{token_ref}{suffix}"
            slots = tuple(
                slot for slot, ref in token_env_map.items() if ref == sub_ref
            )
            if slots:
                out[field_name] = slots
        return out

    # For token / ssh-key kinds: all matching slots carry the same token_ref.
    matching = tuple(slot for slot, ref in token_env_map.items() if ref == token_ref)
    if not matching:
        return {}
    return {field: matching for field in live.values}


def _rewrite_cred_key_files(
    slug: str, entry: Any, live: LiveCredential,
) -> None:
    """Re-write the SSH key file(s) for a credential-backed git-gate repo after
    a daemon restart.  `entry.git_entry_names` names the repos; each gets a
    `{name}-key` file in the git-gate stage dir for the bottle `slug`."""
    git_names = getattr(entry, "git_entry_names", ())
    if not git_names:
        return
    private_key = live.values.get("private_key", "")
    if not private_key:
        log.warn(f"bottle {slug}: credential {entry.label!r} obtained no private_key; "
                 f"git-gate repos {list(git_names)} may lose SSH access after restart")
        return
    from ...bottle_state import git_gate_state_dir  # pylint: disable=import-outside-toplevel
    stage_dir = git_gate_state_dir(slug)
    try:
        stage_dir.mkdir(parents=True, exist_ok=True)
        for git_name in git_names:
            key_file = stage_dir / f"{git_name}-key"
            key_file.write_text(private_key)
            key_file.chmod(0o600)
    except OSError as exc:
        log.warn(f"bottle {slug}: couldn't re-write credential key files for "
                 f"{entry.label!r}: {exc}")


def recredential(
    record: Any,
    backend: Any,
    credentials: Any,
) -> None:
    """Re-establish a re-adopted bottle's forwarded host login."""
    from ...backend import adoption  # pylint: disable=import-outside-toplevel
    adopted = adoption.read(record.id)
    if adopted is None or adopted.credentials is None:
        return
    try:
        bottle = backend.attach_adopted(record.id, adopted)
    except Exception as e:  # pylint: disable=broad-exception-caught
        log.warn(f"bottle {record.id}: can't refresh its host login: {e}")
        return
    if bottle is not None:
        credentials.add(record.id, adopted.credentials,
                        registry_id=adopted.registry_id, bottle=bottle)


def recredential_block(
    record: Any,
    backend: Any,
    cred_renewer: Any,
    push: Callable[[str, dict[str, str], str], None],
    secrets_path: Path | None = None,
    *,
    registry: CredentialRegistry | None = None,
    readable_push: Callable[[str, str, dict[str, str]], None] | None = None,
) -> None:
    """Re-obtain a re-adopted bottle's `credentials:` block and register them."""
    # pylint: disable=import-outside-toplevel
    from ...backend import adoption
    from ...credentials import default_registry as _reg
    from ...secret_source import FileSecrets
    from .credential_refresh import read_env_var_secret

    adopted = adoption.read(record.id)
    if adopted is None or adopted.cred_block is None or not adopted.cred_block.entries:
        return
    readable_push = readable_push or push_readable_credential
    try:
        bottle = backend.attach_adopted(record.id, adopted)
    except Exception as e:  # pylint: disable=broad-exception-caught
        log.warn(f"bottle {record.id}: can't re-obtain its credentials: {e}")
        return
    if bottle is None:
        return
    env_var_secret = read_env_var_secret(bottle)
    reg = registry or _reg()
    secrets = FileSecrets(secrets_path or host_secrets_path())
    cred_entries = []
    entries_by_label = {e.label: e for e in adopted.cred_block.entries}
    sorted_labels = _topo_sort({lbl: e.settings for lbl, e in entries_by_label.items()})
    obtained_so_far: dict[str, LiveCredential] = {}
    resolved_tokens: dict[str, str] = {}
    resolved_all_fields: dict[str, dict[str, str]] = {}
    readable: set[str] = set()
    for label in sorted_labels:
        entry = entries_by_label[label]
        # pylint: disable-next=import-outside-toplevel
        from ...manifest.credentials import OLD_PROVIDER_IDS
        provider = reg.get(OLD_PROVIDER_IDS.get(entry.source, entry.source))
        if provider is None:
            log.warn(f"bottle {record.id}: credential {entry.label!r}: "
                     f"unknown source {entry.source!r}; skipping re-obtain")
            continue
        try:
            # `@label` settings resolved as at launch; a `secret` takes its
            # kind from its settings.
            settings = _resolve_settings(entry.settings, resolved_tokens, resolved_all_fields)
            if entry.source == "secret":
                settings = {**settings, "kind": entry.kind}
            live = provider.obtain(entry.label, record.id, settings, secrets,
                                   obtained=obtained_so_far)
            obtained_so_far[label] = live
            resolved_all_fields[label] = dict(live.values)
            if entry.kind == KIND_TOKEN:
                resolved_tokens[label] = live.values.get("token", "")
            if entry.kind == KIND_SSH_KEY:
                _rewrite_cred_key_files(record.id, entry, live)
            slots = {slot: live.values.get(field_name, "")
                     for field_name, slot_list in entry.slots.items() for slot in slot_list}
            if slots:  # at once: the credential's parts, never some old and some new
                push(adopted.registry_id, slots, env_var_secret)
            if entry.agent_can_read:
                # The orchestrator kept them in memory; give them again.
                readable.add(entry.label)
                try:
                    readable_push(adopted.registry_id, entry.label, dict(live.values))
                except Exception as e:  # pylint: disable=broad-exception-caught  # renewal pushes again
                    log.warn(f"bottle {record.id}: couldn't push readable credential "
                             f"{entry.label!r}: {e}")
            cred_entries.append((entry.label, live, provider, settings,
                                 secrets, {k: tuple(v) for k, v in entry.slots.items()}))
        except Exception as e:  # pylint: disable=broad-exception-caught
            log.warn(f"bottle {record.id}: couldn't re-obtain credential {entry.label!r}: {e}")
    if cred_entries:
        cred_renewer.add(record.id, adopted.registry_id, env_var_secret, cred_entries,
                         readable_labels=frozenset(readable))


def audit_cred_entries(
    cred_entries: "list[CredEntry]",
    audit: Any,
    identity: str,
    activation: str,
) -> None:
    """Emit `credential.obtained` audit events for each newly obtained entry."""
    for lbl, live, prov, *_ in cred_entries:
        audit.credential_event(
            "credential.obtained", bottle=identity, activation=activation,
            harness="credentials", label=lbl, cred_kind=live.kind,
            source=prov.source, principal=live.principal)


def push_readable_credential(bottle_id: str, label: str, values: dict[str, str]) -> None:
    """Push an `agent_can_read` credential's (renewed) values to the orchestrator."""
    # pylint: disable=import-outside-toplevel
    from ..client import for_bottle
    for_bottle(lambda client: client.push_readable_credential(bottle_id, label, values),
               what=f"bottle {bottle_id}")


def start_cred_block(
    cred_renewer: Any,
    audit: Any,
    cred_entries: "list[CredEntry] | None",
    plan: Any,
    *,
    identity: str,
    bottle: Any,
    activation: str,
) -> None:
    """After a launch: keep its obtained credentials renewed, audit them, and hand
    the `agent_can_read` ones' values to the orchestrator for `bb-credential`.
    `plan` may be a stand-in without `readable_cred_values`."""
    readable: Mapping[str, dict[str, str]] = getattr(plan, "readable_cred_values", {})
    if cred_entries:
        cred_renewer.add(identity, bottle.registry_id, bottle.env_var_secret, cred_entries,
                         readable_labels=frozenset(readable))
        audit_cred_entries(cred_entries, audit, identity, activation)
    for lbl, vals in readable.items():
        try:
            push_readable_credential(bottle.registry_id, lbl, vals)
        except Exception as e:  # pylint: disable=broad-exception-caught
            log.warn(f"bottle {identity}: couldn't push readable credential {lbl!r}: {e}")


__all__ = [
    "CredEntry", "audit_cred_entries", "obtain_cred_block", "push_readable_credential",
    "recredential", "recredential_block", "start_cred_block",
]
