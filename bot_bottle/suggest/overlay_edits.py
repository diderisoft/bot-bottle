"""Overlay edits: add apt packages or a Dockerfile to a host agent (PRD 0132).

An accepted overlay edit merges packages into the agent's
`agent_provider.overlay.apt` list (or sets `overlay.dockerfile`), writing
the agent file once the user accepts it on the review.
"""

from __future__ import annotations

import difflib
from pathlib import Path
from typing import Any

from ..contract.yaml_subset import parse_frontmatter, serialize_yaml_subset
from ..manifest.agent import APT_PACKAGE_RE, agent_from_frontmatter
from .proposal import ProposalOverlayEdit


class OverlayEditError(ValueError):
    """Why an overlay edit can't be made; the message is shown."""


def agent_path(edit: ProposalOverlayEdit, agent_dir: Path) -> Path:
    """The agent file `edit` modifies: one in `agent_dir`, never elsewhere
    (the architect names it; `../bottles/x` would edit a bottle)."""
    name = edit.agent
    if not name or name.startswith(".") or "/" in name or "\\" in name or "\0" in name:
        raise OverlayEditError(f"{name!r} isn't an agent name")
    return agent_dir / f"{name}.md"


def _edited_frontmatter(fm: dict[str, Any], edit: ProposalOverlayEdit) -> dict[str, Any]:
    """Return `fm` with `edit`'s overlay merged in."""
    out = dict(fm)
    provider = dict(out.get("agent_provider") or {})
    if edit.dockerfile:
        overlay: dict[str, Any] = {}
        overlay["dockerfile"] = edit.dockerfile
        provider["overlay"] = overlay
    elif edit.apt:
        overlay = dict(provider.get("overlay") or {})
        existing = list(overlay.get("apt") or [])
        for pkg in edit.apt:
            if pkg not in existing:
                existing.append(pkg)
        overlay["apt"] = existing
        provider["overlay"] = overlay
    out["agent_provider"] = provider
    return out


def edited_text(edit: ProposalOverlayEdit, path: Path) -> str:
    """The agent file once `edit` is accepted, its comments kept."""
    # pylint: disable=import-outside-toplevel
    from ..contract.yaml_comments import keep_comments
    original = path.read_text(encoding="utf-8")
    fm, body = parse_frontmatter(original)
    new_fm = _edited_frontmatter(dict(fm), edit)
    result = keep_comments(original, f"---\n{serialize_yaml_subset(new_fm)}---\n\n{body.strip()}\n")
    # What's written must read back as exactly the edit, and as an agent.
    fm_back, body_back = parse_frontmatter(result)
    if fm_back != new_fm or body_back.strip() != body.strip():
        raise OverlayEditError(f"the edited {edit.agent} doesn't read back as the edit")
    try:
        agent_from_frontmatter(edit.agent, fm_back, body_back)
    except Exception as e:  # pylint: disable=broad-exception-caught  # ManifestError and kin
        raise OverlayEditError(f"the edited {edit.agent} isn't a valid agent: {e}") from e
    return result


def diff(edit: ProposalOverlayEdit, agent_dir: Path) -> list[str]:
    """Unified diff for `edit`; a one-liner when the agent file isn't found."""
    try:
        path = agent_path(edit, agent_dir)
    except OverlayEditError as e:
        return [f"can't edit {edit.agent}: {e}"]
    if not path.is_file():
        return [f"can't edit {edit.agent}: agent file not found"]
    try:
        before = path.read_text(encoding="utf-8")
        after = edited_text(edit, path)
    except (OSError, ValueError) as e:
        return [f"can't edit {edit.agent}: {e}"]
    return [line.rstrip("\n") for line in difflib.unified_diff(
        before.splitlines(keepends=True), after.splitlines(keepends=True),
        fromfile=edit.agent, tofile=edit.agent, n=2)]


def summary(edit: ProposalOverlayEdit) -> str:
    """Short display: `+ apt: flyctl, curl` or `+ dockerfile`."""
    if edit.apt:
        return f"+ apt: {', '.join(edit.apt)}"
    if edit.dockerfile:
        n = len(edit.dockerfile.splitlines())
        return f"+ dockerfile ({n} line{'' if n == 1 else 's'}, replaces the overlay)"
    return "nothing"


def accept(edit: ProposalOverlayEdit, agent_dir: Path) -> None:
    """Write `edit` to its agent file. OverlayEditError / OSError on failure."""
    # pylint: disable=import-outside-toplevel
    from ..manifest.versions import record_or_warn
    path = agent_path(edit, agent_dir)
    if not path.is_file():
        raise OverlayEditError(f"agent {edit.agent!r} not found in {agent_dir}")
    if not edit.apt and not edit.dockerfile:
        raise OverlayEditError("overlay edit has nothing to add (no apt or dockerfile)")
    for pkg in edit.apt:
        if not APT_PACKAGE_RE.fullmatch(pkg):
            raise OverlayEditError(
                f"{pkg!r} is not a valid Debian package name "
                "(optionally with :arch and =version)")
    text = edited_text(edit, path)
    path.write_text(text, encoding="utf-8")
    record_or_warn(f"architect: overlay {edit.agent}", root=path.parent.parent)


def decided_line(edit: ProposalOverlayEdit) -> str:
    """What an accepted overlay edit says once written."""
    if edit.apt:
        return f"{edit.agent}: overlay updated (apt: {', '.join(edit.apt)})"
    return f"{edit.agent}: overlay updated (dockerfile)"


__all__ = [
    "OverlayEditError",
    "accept",
    "agent_path",
    "decided_line",
    "diff",
    "edited_text",
    "summary",
]
