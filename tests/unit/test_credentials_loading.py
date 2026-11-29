"""Unit: a `credentials:` block as bottles load (PRD 0097): a project's bottle
(the repo's, `./<name>`) is held to the project rules, and `extends:` keeps
the parents' credentials."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from bot_bottle.manifest.loader import load_bottle_chain
from bot_bottle.manifest.util import ManifestError

_FILE_CRED = """---
credentials:
  key:
    source: file
    private_key_path: ~/.ssh/id_ed25519
---
"""


class _Dirs(unittest.TestCase):
    def setUp(self) -> None:
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.host, self.project = tmp / "host", tmp / "project"
        self.host.mkdir()
        self.project.mkdir()
        self.dirs = [(self.project, True), (self.host, False)]


class ProjectBottles(_Dirs):
    def test_a_project_bottle_cant_use_a_host_only_source(self) -> None:
        # A repo's bottle reading a file off the host (an SSH key) is what
        # `project_definable` exists to stop.
        (self.project / "main.md").write_text(_FILE_CRED)
        with self.assertRaisesRegex(ManifestError, "may not be used in a project bottle"):
            load_bottle_chain("./main", self.dirs)

    def test_a_project_bottle_cant_let_its_agent_read_a_value(self) -> None:
        (self.project / "main.md").write_text(
            "---\ncredentials:\n  tok:\n    source: secret\n    secret: TOK\n"
            "    agent_can_read: true\n---\n")
        with self.assertRaisesRegex(ManifestError, "agent_can_read"):
            load_bottle_chain("./main", self.dirs)

    def test_a_host_bottle_may(self) -> None:
        (self.host / "ops.md").write_text(_FILE_CRED)
        bottle, _ = load_bottle_chain("ops", self.dirs)
        self.assertEqual(["key"], list(bottle.credentials))

    def test_a_project_bottle_inherits_a_host_bottles(self) -> None:
        # The host's own bottle wrote that one: the project rules are for
        # what the repo writes.
        (self.host / "ops.md").write_text(_FILE_CRED)
        (self.project / "main.md").write_text("---\nextends: ops\n---\n")
        bottle, _ = load_bottle_chain("./main", self.dirs)
        self.assertEqual(["key"], list(bottle.credentials))


class Extends(_Dirs):
    def test_credentials_merge_per_label_the_child_winning(self) -> None:
        (self.host / "base.md").write_text(
            "---\ncredentials:\n  a:\n    source: secret\n    secret: A\n"
            "  b:\n    source: secret\n    secret: B_BASE\n---\n")
        (self.host / "child.md").write_text(
            "---\nextends: base\ncredentials:\n  b:\n    source: secret\n    secret: B_CHILD\n"
            "  c:\n    source: secret\n    secret: C\n---\n")
        bottle, _ = load_bottle_chain("child", self.dirs)
        self.assertEqual(["a", "b", "c"], sorted(bottle.credentials))
        self.assertEqual("B_CHILD", bottle.credentials["b"].settings["secret"])

    def test_two_parents_both_kept(self) -> None:
        (self.host / "one.md").write_text(
            "---\ncredentials:\n  a:\n    source: secret\n    secret: A\n---\n")
        (self.host / "two.md").write_text(
            "---\ncredentials:\n  b:\n    source: secret\n    secret: B\n---\n")
        (self.host / "child.md").write_text("---\nextends: [one, two]\n---\n")
        bottle, _ = load_bottle_chain("child", self.dirs)
        self.assertEqual(["a", "b"], sorted(bottle.credentials))


if __name__ == "__main__":
    unittest.main()
