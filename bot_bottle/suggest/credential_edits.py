"""Credential edits: persist a credential into a bottle's credentials: block
(PRD 0132).

An accepted credential edit writes the entry into the target bottle file.
The bottle still needs an env var or egress auth that uses `@label`.
"""

from __future__ import annotations

import difflib
import re
from pathlib import Path
from typing import Any

from ..manifest.loader import BUILTIN_BOTTLES_DIR, PROJECT_BOTTLE, PROJECT_PREFIX, find_bottle
from .proposal import ProposalCredentialEdit

LABEL_RE = re.compile(r"^[a-z][a-z0-9-]*$")
# Set by the edit's own fields, never by its settings: a setting named one of
# these would quietly change what the summary shows (a `secret` that's really
# a `file`, readable by the agent).
_NOT_SETTINGS = frozenset({"source", "agent_can_read"})

Dirs = list[tuple[Path, bool]]


class CredentialEditError(ValueError):
    """Why a credential edit can't be made; the message is shown."""


def _first_project_dir(dirs: Dirs) -> Path | None:
    return next((d for d, project in dirs if project), None)


def _target_path(edit: ProposalCredentialEdit, dirs: Dirs) -> tuple[Path, bool]:
    """Return (file, is_project).  CredentialEditError when unresolvable."""
    bottle = edit.bottle

    if bottle:
        # Normalize ./main shorthand to the project bottle path.
        if bottle in (f"{PROJECT_PREFIX}{PROJECT_BOTTLE}", "./main"):
            project = _first_project_dir(dirs)
            if project is not None:
                return project / f"{PROJECT_BOTTLE}.md", True

        found = find_bottle(bottle, dirs)
        if found is None:
            raise CredentialEditError(f"no bottle {bottle!r} to add credential to")
        path, project = found
        if BUILTIN_BOTTLES_DIR in path.parents or path.parent == BUILTIN_BOTTLES_DIR:
            raise CredentialEditError(
                f"{bottle} is built in; edit a host bottle that extends it")
        return path, project

    # No bottle specified: use the first project bottle (./main).
    project = _first_project_dir(dirs)
    if project is not None:
        return project / f"{PROJECT_BOTTLE}.md", True
    raise CredentialEditError(
        "no project bottle found; specify 'bottle' in the credential edit")


def _cred_entry(edit: ProposalCredentialEdit) -> dict[str, Any]:
    """The credentials block dict for `edit`."""
    out: dict[str, Any] = {"source": edit.source, **edit.settings}
    if edit.agent_can_read:
        out["agent_can_read"] = True
    return out


def check(edit: ProposalCredentialEdit, path: Path, project: bool) -> None:
    """Refuse an edit whose entry the bottle wouldn't accept (as the manifest
    parses it: a project bottle can't use host-only sources or agent_can_read).
    CredentialEditError."""
    # pylint: disable=import-outside-toplevel
    from ..manifest.credentials import ManifestCredential
    if not LABEL_RE.match(edit.label):
        raise CredentialEditError(
            f"{edit.label!r} isn't a valid credential label "
            "(lowercase letters, digits, hyphens, starting with a letter)")
    if not edit.source:
        raise CredentialEditError("credential source must be non-empty")
    if clash := sorted(_NOT_SETTINGS & set(edit.settings)):
        raise CredentialEditError(f"settings may not set {', '.join(clash)}")
    try:
        ManifestCredential.from_dict(edit.label, path.stem, _cred_entry(edit),
                                     project_bottle=project)
    except Exception as e:  # pylint: disable=broad-exception-caught  # ManifestError and kin
        raise CredentialEditError(str(e)) from e


def _edited_frontmatter(fm: dict[str, Any], edit: ProposalCredentialEdit) -> dict[str, Any]:
    """Return `fm` with `edit`'s credential added (existing label not overwritten)."""
    out = dict(fm)
    creds = dict(out.get("credentials") or {})
    creds.setdefault(edit.label, _cred_entry(edit))
    out["credentials"] = creds
    return out


def edited_text(edit: ProposalCredentialEdit, path: Path, *, exists: bool) -> str:
    """The bottle file once `edit` is accepted, its comments kept."""
    # pylint: disable=import-outside-toplevel
    from ..approvals import bottle_text, read_bottle
    from ..contract.yaml_comments import keep_comments
    fm, body = read_bottle(path)
    text = bottle_text(_edited_frontmatter(dict(fm), edit), body)
    if exists and path.is_file():
        text = keep_comments(path.read_text(encoding="utf-8"), text)
    return text


def diff(edit: ProposalCredentialEdit, dirs: Dirs) -> list[str]:
    """Unified diff for `edit`."""
    try:
        path, project = _target_path(edit, dirs)
        check(edit, path, project)
        exists = path.is_file()
        before = path.read_text(encoding="utf-8") if exists else ""
        after = edited_text(edit, path, exists=exists)
    except (CredentialEditError, OSError, ValueError) as e:
        return [f"can't add credential: {e}"]
    name = path.stem
    return [line.rstrip("\n") for line in difflib.unified_diff(
        before.splitlines(keepends=True), after.splitlines(keepends=True),
        fromfile=name if exists else "/dev/null", tofile=name, n=2)]


def summary(edit: ProposalCredentialEdit) -> str:
    """Short display: `+ fly-token  secret:FLY_API_TOKEN  agent_can_read`."""
    settings_str = " ".join(f"{k}:{v}" for k, v in sorted(edit.settings.items()))
    source_part = f"{edit.source}:{settings_str}" if settings_str else edit.source
    parts = [f"+ {edit.label}", source_part]
    if edit.agent_can_read:
        parts.append("agent_can_read")
    return "  ".join(parts)


def accept(edit: ProposalCredentialEdit, dirs: Dirs) -> tuple[Path, bool]:
    """Write `edit` to its target bottle. Returns (path, existed).
    CredentialEditError / OSError on failure."""
    # pylint: disable=import-outside-toplevel
    from ..approvals import trust_project_bottle
    from ..manifest.versions import record_or_warn
    path, project = _target_path(edit, dirs)
    check(edit, path, project)
    existed = path.is_file()
    text = edited_text(edit, path, exists=existed)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    if project:
        trust_project_bottle(path.parent.parent.parent, path.stem)
    else:
        record_or_warn(f"architect: credential {edit.label} in {path.stem}",
                       root=path.parent.parent)
    return path, existed


def decided_line(edit: ProposalCredentialEdit, existed: bool) -> str:
    """What an accepted credential edit says once written."""
    bottle = edit.bottle or "./main"
    action = "edited" if existed else "made"
    return f"{bottle}: credential {edit.label!r} added ({action})"


__all__ = [
    "CredentialEditError",
    "accept",
    "check",
    "decided_line",
    "diff",
    "edited_text",
    "summary",
]
