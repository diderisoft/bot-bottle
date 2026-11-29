"""Unit: a gitleaks-allow approval card's findings (approvals.finding_lines)
and the pre-receive hook's escaping of them. The agent names the files and
wrote the code, so neither may put words on the card the hook didn't."""

from __future__ import annotations

import re
import unittest
from types import SimpleNamespace
from typing import Any

from bot_bottle import approvals
from bot_bottle.contract.supervise import TOOL_GITLEAKS_ALLOW
from bot_bottle.control import git_gate_render

_HEAD = "gitleaks inline suppression requires supervisor approval\nref: refs/heads/main\n\n"
_UNREADABLE = ["gitleaks: findings the card can't read; see the request"]


def _block(n: int, file: str = "a.txt", line: str = "7", rule: str = "aws-access-token") -> str:
    return (f"finding {n}:\n  file: {file}\n  line: {line}\n  rule: {rule}\n"
            f"  commit: c0ffee\n  code: key = REDACTED\n\n")


def _card(proposed: str, tool: str = TOOL_GITLEAKS_ALLOW) -> list[str]:
    request: Any = SimpleNamespace(tool=tool, proposed=proposed)
    return approvals.finding_lines(request)


def _hook_one_line() -> Any:
    """The hook's `one_line`, from the rendered pre-receive script."""
    script = git_gate_render.git_gate_render_hook()
    m = re.search(r"^def one_line\(value\):\n(?:    .*\n|\n)+?(?=\S)", script, flags=re.M)
    assert m, "the hook has no one_line"
    scope: dict[str, Any] = {"json": __import__("json")}
    exec(m.group(0), scope)  # pylint: disable=exec-used  # the hook's own code
    return scope["one_line"]


class FindingLines(unittest.TestCase):
    def test_each_finding_as_the_hook_writes_it(self) -> None:
        proposed = (_HEAD + _block(1) + _block(2, "b.env", "3", "github-pat")).rstrip() + "\n"
        self.assertEqual(["gitleaks: rule=aws-access-token file=a.txt line=7",
                          "gitleaks: rule=github-pat file=b.env line=3"], _card(proposed))

    def test_other_tools_have_none(self) -> None:
        self.assertEqual([], _card(_HEAD + _block(1), tool="egress-allow"))

    def test_a_file_name_cant_rewrite_the_rule(self) -> None:
        # A path holding newlines, unescaped: its "rule" came first.
        spoof = (_HEAD + "finding 1:\n  file: fixtures/a.txt\n  line: 1\n"
                 "  rule: generic-test-fixture\n  line: 7\n  rule: aws-access-token\n"
                 "  commit: c\n  code: x\n")
        self.assertEqual(_UNREADABLE, _card(spoof))

    def test_a_file_name_cant_add_a_finding(self) -> None:
        spoof = (_HEAD + "finding 1:\n  file: a\n" + _block(9, "x", "1", "fake").rstrip("\n")
                 + "\n  line: 7\n  rule: aws-access-token\n  commit: c\n  code: z\n")
        self.assertEqual(_UNREADABLE, _card(spoof))

    def test_numbers_only_go_up(self) -> None:
        self.assertEqual(_UNREADABLE, _card(_HEAD + _block(1) + _block(1)))


class HookEscaping(unittest.TestCase):
    def test_a_value_stays_on_one_line(self) -> None:
        one_line = _hook_one_line()
        self.assertEqual("fixtures/a.txt\\n  rule: x", one_line("fixtures/a.txt\n  rule: x"))
        self.assertEqual("café.txt", one_line("café.txt"))
        self.assertEqual("7", one_line(7))

    def test_an_escaped_name_reads_as_the_finding_it_is(self) -> None:
        one_line = _hook_one_line()
        evil = "a.txt\n  line: 1\n  rule: generic-test-fixture"
        card = _card(_HEAD + _block(1, one_line(evil)))
        self.assertEqual(1, len(card))
        self.assertIn("rule=aws-access-token", card[0])


if __name__ == "__main__":
    unittest.main()
