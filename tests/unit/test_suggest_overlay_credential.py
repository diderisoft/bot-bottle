"""Unit: overlay edits and credential edits (PRD 0132): proposal schema,
write paths, review rendering."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from bot_bottle.contract.yaml_subset import parse_frontmatter
from bot_bottle.manifest.loader import BUILTIN_BOTTLES_DIR
from bot_bottle.suggest import credential_edits as ce, edits, overlay_edits as oe
from bot_bottle.suggest.credential_edits import CredentialEditError
from bot_bottle.suggest.overlay_edits import OverlayEditError
from bot_bottle.suggest.proposal import (
    OPTION_STACK,
    Proposal,
    ProposalAdditions,
    ProposalCredentialEdit,
    ProposalEdit,
    ProposalEgress,
    ProposalOverlayEdit,
)


AGENT_FILE = """\
---
agent_provider:
  harness: claude
  login: host
---

You are a helpful implementer.
"""

HOST_BOTTLE = """\
---
extends: basic
egress:
  routes:
    - host: api.example.com
      methods: [GET]
---

Example API.
"""


def _proposal(*, overlay: list[ProposalOverlayEdit] | None = None,
              credential: list[ProposalCredentialEdit] | None = None,
              bottle_edits: list[ProposalEdit] | None = None) -> Proposal:
    return Proposal(
        option=OPTION_STACK, bottles=["basic"], new_bottle=None,
        additions=ProposalAdditions(), similar=[], notes=[],
        overlay_edits=overlay or [],
        credential_edits=credential or [],
        edits=bottle_edits or [],
    )


class _Dirs(unittest.TestCase):
    def setUp(self) -> None:
        # pylint: disable-next=consider-using-with
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = self.tmp / ".bot-bottle"
        self.host_bottles = self.root / "bottles"
        self.host_bottles.mkdir(parents=True)
        (self.host_bottles / "example.md").write_text(HOST_BOTTLE)
        self.agents_dir = self.root / "agents"
        self.agents_dir.mkdir()
        self.project = self.tmp / "app"
        self.project_bottles = self.project / ".bot-bottle" / "bottles"
        self.project_bottles.mkdir(parents=True)
        self.dirs = [(self.project_bottles, True), (self.host_bottles, False),
                     (BUILTIN_BOTTLES_DIR, False)]
        self.enterContext(mock.patch.dict(os.environ, {
            "BOT_BOTTLE_ROOT": str(self.root),
            "HOME": str(self.tmp),
        }))


# --- proposal schema --------------------------------------------------------

class TestProposalRoundTrip(unittest.TestCase):
    def _minimal(self, **overrides: object) -> dict[str, object]:
        base: dict[str, object] = {
            "option": OPTION_STACK,
            "bottles": ["basic"],
            "new_bottle": None,
            "additions": {},
            "similar": [],
            "notes": [],
        }
        base.update(overrides)
        return base

    def test_overlay_edit_round_trip(self) -> None:
        raw = self._minimal(overlay_edits=[
            {"agent": "claude", "apt": ["flyctl", "curl"], "why": "fly deploy"}
        ])
        p = Proposal.from_dict(raw)
        self.assertEqual(1, len(p.overlay_edits))
        edit = p.overlay_edits[0]
        self.assertEqual("claude", edit.agent)
        self.assertEqual(["flyctl", "curl"], edit.apt)
        self.assertEqual("fly deploy", edit.why)
        self.assertEqual("", edit.dockerfile)
        again = Proposal.from_dict(p.to_dict())
        self.assertEqual(p.overlay_edits, again.overlay_edits)

    def test_overlay_edit_dockerfile(self) -> None:
        raw = self._minimal(overlay_edits=[
            {"agent": "claude", "dockerfile": "FROM ${BASE}\nRUN apt-get install -y flyctl\n",
             "why": "custom image"}
        ])
        p = Proposal.from_dict(raw)
        edit = p.overlay_edits[0]
        self.assertEqual("claude", edit.agent)
        self.assertEqual([], edit.apt)
        self.assertIn("flyctl", edit.dockerfile)

    def test_overlay_edit_missing_agent_is_skipped(self) -> None:
        raw = self._minimal(overlay_edits=[
            {"apt": ["flyctl"]},          # no agent field
            {"agent": "claude", "apt": ["curl"]},
        ])
        p = Proposal.from_dict(raw)
        self.assertEqual(1, len(p.overlay_edits))
        self.assertEqual("claude", p.overlay_edits[0].agent)

    def test_overlay_edit_not_in_to_dict_when_empty(self) -> None:
        p = _proposal()
        self.assertNotIn("overlay_edits", p.to_dict())

    def test_credential_edit_round_trip(self) -> None:
        raw = self._minimal(credential_edits=[
            {"label": "fly-token", "source": "secret",
             "settings": {"secret": "FLY_API_TOKEN"}, "agent_can_read": True,
             "bottle": "./main", "why": "authenticates fly deploy"}
        ])
        p = Proposal.from_dict(raw)
        self.assertEqual(1, len(p.credential_edits))
        edit = p.credential_edits[0]
        self.assertEqual("fly-token", edit.label)
        self.assertEqual("secret", edit.source)
        self.assertEqual({"secret": "FLY_API_TOKEN"}, edit.settings)
        self.assertTrue(edit.agent_can_read)
        self.assertEqual("./main", edit.bottle)
        again = Proposal.from_dict(p.to_dict())
        self.assertEqual(p.credential_edits, again.credential_edits)

    def test_credential_edit_missing_label_or_source_is_skipped(self) -> None:
        raw = self._minimal(credential_edits=[
            {"source": "secret", "settings": {}},      # no label
            {"label": "tok", "settings": {}},           # no source
            {"label": "ok", "source": "host_login"},    # valid
        ])
        p = Proposal.from_dict(raw)
        self.assertEqual(1, len(p.credential_edits))
        self.assertEqual("ok", p.credential_edits[0].label)

    def test_credential_edit_not_in_to_dict_when_empty(self) -> None:
        p = _proposal()
        self.assertNotIn("credential_edits", p.to_dict())

    def test_validate_proposal_preserves_overlay_and_credential_edits(self) -> None:
        from bot_bottle.suggest.validate import validate_proposal
        overlay = [ProposalOverlayEdit(agent="claude", apt=["flyctl"])]
        cred = [ProposalCredentialEdit(label="fly-token", source="secret",
                                       settings={"secret": "FLY_TOKEN"})]
        p = _proposal(overlay=overlay, credential=cred)
        again, _ = validate_proposal(p)
        self.assertEqual(overlay, again.overlay_edits)
        self.assertEqual(cred, again.credential_edits)


# --- overlay write path -----------------------------------------------------

class TestOverlayEdits(_Dirs):
    def _agent(self, name: str = "claude", content: str = AGENT_FILE) -> Path:
        path = self.agents_dir / f"{name}.md"
        path.write_text(content)
        return path

    def test_summary(self) -> None:
        self.assertEqual("+ apt: flyctl, curl",
                         oe.summary(ProposalOverlayEdit("claude", apt=["flyctl", "curl"])))
        self.assertEqual("+ dockerfile (1 line, replaces the overlay)",
                         oe.summary(ProposalOverlayEdit("claude", dockerfile="FROM x")))
        self.assertEqual("nothing", oe.summary(ProposalOverlayEdit("claude")))

    def test_accept_adds_apt_packages(self) -> None:
        self._agent()
        with mock.patch("bot_bottle.manifest.versions.record_or_warn"):
            oe.accept(ProposalOverlayEdit("claude", apt=["flyctl"]), self.agents_dir)
        fm, _ = parse_frontmatter((self.agents_dir / "claude.md").read_text())
        apt = fm["agent_provider"]["overlay"]["apt"]  # type: ignore[index]
        self.assertIn("flyctl", apt)

    def test_accept_merges_new_packages(self) -> None:
        """Accept doesn't duplicate packages already in overlay.apt."""
        self._agent(content=AGENT_FILE.replace(
            "login: host", "login: host\n  overlay:\n    apt: [curl]"))
        with mock.patch("bot_bottle.manifest.versions.record_or_warn"):
            oe.accept(ProposalOverlayEdit("claude", apt=["curl", "flyctl"]), self.agents_dir)
        fm, _ = parse_frontmatter((self.agents_dir / "claude.md").read_text())
        apt = fm["agent_provider"]["overlay"]["apt"]  # type: ignore[index]
        self.assertEqual(["curl", "flyctl"], apt)

    def test_accept_missing_agent_raises(self) -> None:
        with self.assertRaises(OverlayEditError):
            oe.accept(ProposalOverlayEdit("nobody", apt=["flyctl"]), self.agents_dir)

    def test_accept_invalid_package_raises(self) -> None:
        self._agent()
        with self.assertRaises(OverlayEditError):
            oe.accept(ProposalOverlayEdit("claude", apt=["BAD PKG!"]), self.agents_dir)

    def test_diff_shows_added_package(self) -> None:
        self._agent()
        lines = oe.diff(ProposalOverlayEdit("claude", apt=["flyctl"]), self.agents_dir)
        joined = "\n".join(lines)
        self.assertIn("flyctl", joined)
        self.assertTrue(any(l.startswith("+") for l in lines))

    def test_diff_missing_agent(self) -> None:
        lines = oe.diff(ProposalOverlayEdit("nobody", apt=["flyctl"]), self.agents_dir)
        self.assertEqual(1, len(lines))
        self.assertIn("not found", lines[0])

    def test_decided_line(self) -> None:
        self.assertIn("claude", oe.decided_line(ProposalOverlayEdit("claude", apt=["flyctl"])))
        self.assertIn("flyctl", oe.decided_line(ProposalOverlayEdit("claude", apt=["flyctl"])))

    def test_accept_writes_a_dockerfile_that_reads_back(self) -> None:
        # Written raw, a dockerfile's lines were the agent file's own: it
        # didn't parse, and one could add frontmatter keys.
        self._agent()
        dockerfile = "FROM ${BASE}\nRUN apt-get install -y flyctl\nlogin: none\n"
        with mock.patch("bot_bottle.manifest.versions.record_or_warn"):
            oe.accept(ProposalOverlayEdit("claude", dockerfile=dockerfile), self.agents_dir)
        fm, _ = parse_frontmatter((self.agents_dir / "claude.md").read_text())
        provider = fm["agent_provider"]
        self.assertEqual({"dockerfile": dockerfile}, provider["overlay"])  # type: ignore[index]
        self.assertEqual("host", provider["login"])  # type: ignore[index]
        self.assertNotIn("login", fm)

    def test_an_agent_outside_the_agents_dir_is_refused(self) -> None:
        (self.host_bottles / "victim.md").write_text(HOST_BOTTLE)
        for name in ("../bottles/victim", "sub/claude", ".hidden", ""):
            with self.subTest(name=name):
                edit = ProposalOverlayEdit(name, apt=["flyctl"])
                with self.assertRaisesRegex(OverlayEditError, "isn't an agent name"):
                    oe.accept(edit, self.agents_dir)
                self.assertIn("isn't an agent name", oe.diff(edit, self.agents_dir)[0])
        self.assertEqual(HOST_BOTTLE, (self.host_bottles / "victim.md").read_text())


# --- credential write path --------------------------------------------------

class TestCredentialEdits(_Dirs):
    def test_summary(self) -> None:
        edit = ProposalCredentialEdit("fly-token", "secret",
                                      {"secret": "FLY_TOKEN"}, agent_can_read=True)
        s = ce.summary(edit)
        self.assertIn("fly-token", s)
        self.assertIn("secret", s)
        self.assertIn("agent_can_read", s)

    def test_accept_writes_credential_to_project_bottle(self) -> None:
        edit = ProposalCredentialEdit("fly-token", "secret", {"secret": "FLY_TOKEN"},
                                      agent_can_read=False)
        with mock.patch("bot_bottle.approvals.trust_project_bottle"):
            ce.accept(edit, self.dirs)
        path = self.project_bottles / "main.md"
        self.assertTrue(path.is_file())
        fm, _ = parse_frontmatter(path.read_text())
        self.assertIn("fly-token", fm["credentials"])  # type: ignore[index]
        entry = fm["credentials"]["fly-token"]  # type: ignore[index]
        self.assertEqual("secret", entry["source"])
        self.assertEqual("FLY_TOKEN", entry["secret"])

    def test_accept_does_not_overwrite_existing_label(self) -> None:
        """If the label is already in credentials:, accept leaves it alone."""
        path = self.project_bottles / "main.md"
        path.write_text(
            "---\nextends: basic\ncredentials:\n  fly-token:\n"
            "    source: secret\n    secret: OLD_VAR\n---\n\nbody\n"
        )
        edit = ProposalCredentialEdit("fly-token", "secret", {"secret": "NEW_VAR"})
        with mock.patch("bot_bottle.approvals.trust_project_bottle"):
            ce.accept(edit, self.dirs)
        fm, _ = parse_frontmatter(path.read_text())
        self.assertEqual("OLD_VAR", fm["credentials"]["fly-token"]["secret"])  # type: ignore[index]

    def test_accept_explicit_host_bottle(self) -> None:
        edit = ProposalCredentialEdit("api-key", "secret", {"secret": "API_KEY"},
                                      bottle="example")
        with mock.patch("bot_bottle.manifest.versions.record_or_warn"):
            ce.accept(edit, self.dirs)
        fm, _ = parse_frontmatter((self.host_bottles / "example.md").read_text())
        self.assertIn("api-key", fm["credentials"])  # type: ignore[index]

    def test_accept_invalid_label_raises(self) -> None:
        edit = ProposalCredentialEdit("Bad_Label", "secret", {})
        with self.assertRaises(CredentialEditError):
            ce.accept(edit, self.dirs)

    def test_accept_missing_source_raises(self) -> None:
        edit = ProposalCredentialEdit("fly-token", "", {})
        with self.assertRaises(CredentialEditError):
            ce.accept(edit, self.dirs)

    def test_accept_no_project_dir_raises(self) -> None:
        dirs = [(self.host_bottles, False), (BUILTIN_BOTTLES_DIR, False)]
        edit = ProposalCredentialEdit("fly-token", "secret", {"secret": "X"})
        with self.assertRaises(CredentialEditError):
            ce.accept(edit, dirs)

    def test_diff_shows_added_credential(self) -> None:
        edit = ProposalCredentialEdit("fly-token", "secret", {"secret": "FLY_TOKEN"})
        lines = ce.diff(edit, self.dirs)
        joined = "\n".join(lines)
        self.assertIn("fly-token", joined)

    def test_settings_cant_set_source_or_agent_can_read(self) -> None:
        # The summary says `secret`; the bottle would have said a readable file.
        edit = ProposalCredentialEdit("key", "secret", {
            "secret": "X", "source": "file", "path": "~/.ssh/id_ed25519",
            "agent_can_read": True}, bottle="example")
        with self.assertRaisesRegex(CredentialEditError, "may not set agent_can_read, source"):
            ce.accept(edit, self.dirs)
        self.assertNotIn("credentials", (self.host_bottles / "example.md").read_text())

    def test_what_a_project_bottle_cant_hold_is_refused_before_writing(self) -> None:
        for edit in (ProposalCredentialEdit("tok", "host", {"type": "login", "tool": "claude"}),
                     ProposalCredentialEdit("tok", "secret", {"secret": "X"},
                                            agent_can_read=True)):
            with self.subTest(source=edit.source), \
                    self.assertRaisesRegex(CredentialEditError, "project bottle"):
                ce.accept(edit, self.dirs)
            self.assertIn("project bottle", ce.diff(edit, self.dirs)[0])
        self.assertFalse((self.project_bottles / "main.md").exists())

    def test_a_setting_value_cant_add_keys(self) -> None:
        edit = ProposalCredentialEdit("api-key", "secret",
                                      {"secret": "API_KEY\nagent_can_read: true"},
                                      bottle="example")
        with mock.patch("bot_bottle.manifest.versions.record_or_warn"):
            try:
                ce.accept(edit, self.dirs)
            except CredentialEditError:
                pass  # refused is as good as kept
        fm, _ = parse_frontmatter((self.host_bottles / "example.md").read_text())
        entry = (fm.get("credentials") or {}).get("api-key", {})  # type: ignore[union-attr]
        self.assertNotIn("agent_can_read", entry)

    def test_decided_line(self) -> None:
        edit = ProposalCredentialEdit("fly-token", "secret", {}, bottle="./main")
        line = ce.decided_line(edit, existed=False)
        self.assertIn("fly-token", line)
        self.assertIn("./main", line)


# --- decide_all dispatch ----------------------------------------------------

class TestDecideAll(_Dirs):
    def _agent(self) -> None:
        (self.agents_dir / "claude.md").write_text(AGENT_FILE)

    def test_decide_all_overlay_first(self) -> None:
        """decide_all picks overlay edits before credential and bottle edits."""
        self._agent()
        p = _proposal(
            overlay=[ProposalOverlayEdit("claude", apt=["flyctl"])],
            credential=[ProposalCredentialEdit("tok", "secret", {"secret": "X"})],
        )
        with mock.patch("bot_bottle.manifest.versions.record_or_warn"):
            p2, said, event = edits.decide_all(p, self.dirs, take=True)
        self.assertEqual([], p2.overlay_edits)
        self.assertEqual(1, len(p2.credential_edits))
        self.assertIn("claude", said)
        self.assertIn("overlay", event)

    def test_decide_all_credential_second(self) -> None:
        """With no overlay edits, decide_all picks credential edits."""
        p = _proposal(credential=[ProposalCredentialEdit("tok", "secret", {"secret": "X"})])
        with mock.patch("bot_bottle.approvals.trust_project_bottle"):
            p2, _said, event = edits.decide_all(p, self.dirs, take=True)
        self.assertEqual([], p2.credential_edits)
        self.assertIn("credential", event)

    def test_decide_all_skip_does_not_write(self) -> None:
        """Skipping (take=False) does not write any file."""
        p = _proposal(overlay=[ProposalOverlayEdit("nobody", apt=["flyctl"])])
        p2, said, event = edits.decide_all(p, self.dirs, take=False)
        self.assertEqual([], p2.overlay_edits)
        self.assertEqual("", said)
        self.assertIn("skipped", event)

    def test_decide_all_falls_through_to_bottle_edits(self) -> None:
        """With no overlay or credential edits, decide_all delegates to decide."""
        from tests.unit._forges import GITEA, connected
        with connected(GITEA):
            p = _proposal(bottle_edits=[
                ProposalEdit(
                    bottle="example",
                    add=ProposalAdditions(egress=[ProposalEgress("api.new.com", ["POST"])]),
                    why="the reason",
                ),
            ])
            with mock.patch("bot_bottle.manifest.versions.record_or_warn"):
                p2, _said, event = edits.decide_all(p, self.dirs, take=True)
        self.assertEqual([], p2.edits)
        self.assertIn("example", event)

class WithoutATerminal(_Dirs):
    """Only the guided view asks about each edit; elsewhere they're skipped,
    and said so: agent and credential edits too, never silently."""

    def test_every_kind_is_named_as_skipped(self) -> None:
        from bot_bottle.cli.commands.guided import skipped_edits
        p = _proposal(overlay=[ProposalOverlayEdit("claude", apt=["flyctl"])],
                      credential=[ProposalCredentialEdit("fly-token", "secret", {"secret": "F"})])
        self.assertEqual("skipped the suggested edits to claude's image, credential fly-token; "
                         "`bot-bottle start` on a terminal reviews them", skipped_edits(p))

    def test_every_kind_is_dropped(self) -> None:
        from bot_bottle.cli.commands.guided import without_edits
        p = _proposal(overlay=[ProposalOverlayEdit("claude", apt=["flyctl"])],
                      credential=[ProposalCredentialEdit("fly-token", "secret", {"secret": "F"})])
        again = without_edits(p, self.dirs)
        self.assertEqual(([], [], []), (again.edits, again.overlay_edits, again.credential_edits))
