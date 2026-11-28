"""The guided start's review, talking with the architect (PRD 0118): the
conversation's lines above the gist, and each edit the proposal makes to
another bottle, accepted or skipped one at a time.

  › use the gitea mirror instead
  Builds on ./main. Adds the Gitea forge to ./main so the agent can push.

  edit ./main  + didericis/bot-bottle (push)
               the project's forge
  ✓    bot-bottle-dev: edited (a new version)

`a` accepts the first pending edit (written then), `x` skips it, `r` replies.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from .. import screen

if TYPE_CHECKING:
    from ...suggest.proposal import Proposal
    from ...suggest.turns import Turn

EDIT_KEYS = "a accept · x skip · r reply · d diff · q cancel"
EDIT_CONNECT_KEYS = "c connect · x skip · r reply · d diff · q cancel"
_LABEL = 5
_SHOWN_TURNS = 3


def turn_lines(turns: "list[Turn]", width: int, style: screen.Style) -> list[str]:
    """Each reply so far, a line each (the last few), dim."""
    shown = [style.dim(screen.fit(f"› {t.reply}", width)) for t in turns[-_SHOWN_TURNS:]]
    if len(turns) > _SHOWN_TURNS:
        shown.insert(0, style.dim(f"  ({len(turns) - _SHOWN_TURNS} earlier)"))
    return shown


def hanging(label: str, text: str, width: int, *, paint_label: Callable[[str], str],
            paint: Callable[[str], str], label_width: int = _LABEL) -> list[str]:
    """`text` after `label`, its wrapped lines under the text."""
    rows = screen.wrap(text, max(width - label_width, 8)) or [""]
    return ([paint_label(label.ljust(label_width)) + paint(rows[0])]
            + [" " * label_width + paint(r) for r in rows[1:]])


def edit_lines(proposal: "Proposal", decided: list[str], width: int,
               style: screen.Style) -> list[str]:
    """The edits decided so far (✓), then each pending one in order
    (overlay → credential → bottle).  The first pending is amber; the rest
    are dim.  `a`/`x` acts on the first pending one."""
    # pylint: disable=import-outside-toplevel
    from ...suggest import credential_edits as ce, edits, overlay_edits as oe
    lines: list[str] = []
    for line in decided:
        lines += hanging("✓", line, width, paint_label=style.green, paint=style.dim)
    is_first = True
    for edit in proposal.overlay_edits:
        label = f"overlay {edit.agent}"
        indent = min(len(label) + 2, 24)
        paint_label = style.amber if is_first else style.dim
        paint = str if is_first else style.dim
        lines += hanging(label, oe.summary(edit), width, label_width=indent,
                         paint_label=paint_label, paint=paint)
        if edit.why:
            lines.append(" " * indent + style.dim(screen.fit(edit.why, width - indent)))
        is_first = False
    for edit in proposal.credential_edits:
        label = "credential"
        indent = min(len(label) + 2, 24)
        paint_label = style.amber if is_first else style.dim
        paint = str if is_first else style.dim
        lines += hanging(label, ce.summary(edit), width, label_width=indent,
                         paint_label=paint_label, paint=paint)
        if edit.why:
            lines.append(" " * indent + style.dim(screen.fit(edit.why, width - indent)))
        is_first = False
    for edit in proposal.edits:
        label = f"edit {edit.bottle}"
        indent = min(len(label) + 2, 24)
        paint_label = style.amber if is_first else style.dim
        paint = str if is_first else style.dim
        lines += hanging(label, edits.summary(edit), width, label_width=indent,
                         paint_label=paint_label, paint=paint)
        if edit.why:
            lines.append(" " * indent + style.dim(screen.fit(edit.why, width - indent)))
        is_first = False
    return lines


def diff_lines(proposal: "Proposal", dirs: list[tuple[Path, bool]], width: int,
               style: screen.Style) -> list[str]:
    """The first pending edit (overlay → credential → bottle) as a diff."""
    # pylint: disable=import-outside-toplevel
    from ...paths import bot_bottle_root
    from ...suggest import credential_edits as ce, edits, overlay_edits as oe

    def _paint(lines: list[str], header: str) -> list[str]:
        out = [style.amber(header)]
        for line in lines:
            text = screen.fit(line, width)
            if line.startswith("+") and not line.startswith("+++"):
                out.append(style.green(text))
            elif line.startswith("-") and not line.startswith("---"):
                out.append(style.red(text))
            else:
                out.append(style.dim(text))
        return out + [""]

    if proposal.overlay_edits:
        edit = proposal.overlay_edits[0]
        agent_dir = bot_bottle_root() / "agents"
        return _paint(oe.diff(edit, agent_dir), f"overlay {edit.agent}")
    if proposal.credential_edits:
        edit = proposal.credential_edits[0]
        return _paint(ce.diff(edit, dirs), "credential")
    if not proposal.edits:
        return []
    edit = proposal.edits[0]
    return _paint(edits.diff(edit, dirs, proposal.forges), f"edit {edit.bottle}")


__all__ = ["EDIT_CONNECT_KEYS", "EDIT_KEYS", "diff_lines", "edit_lines",
           "hanging", "turn_lines"]
