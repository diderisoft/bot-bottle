"""Unit: `bot-bottle minter` (ADR 0025): this host's node and minter, the
admin host's policy edited by name (credentials and hosts), refused on any
other host; and the admin host reporting its policy again when it changes."""

from __future__ import annotations

import asyncio
import contextlib
import io
import os
from typing import Any
from unittest import mock

from bot_bottle.cli.commands.minter import cmd_minter
from bot_bottle.minter import load_policy
from tests.unit._tmp_case import TmpCase

NODE = "b" * 64


class _Cli(TmpCase):
    def setUp(self) -> None:
        super().setUp()
        self.root = self.tmp_path / "bb"
        self.root.mkdir()
        self.patch("bot_bottle.paths.bot_bottle_root", return_value=self.root)
        self.admin = self.enterContext(mock.patch("bot_bottle.admin_host.is_admin_host",
                                                  return_value=True))
        self.patch("bot_bottle.minter_service.this_host", return_value="a" * 64)

    def run_cli(self, *argv: str) -> tuple[int | None, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = cmd_minter(list(argv))
            except SystemExit as e:  # argparse
                code = int(e.code or 0)
        return code, out.getvalue(), err.getvalue()


class Status(_Cli):
    def test_the_admin_host_says_so(self) -> None:
        code, out, _ = self.run_cli()
        self.assertEqual(0, code)
        self.assertIn(f"this host: node {'a' * 64}", out)
        self.assertIn("the admin host", out)

    def test_an_agent_host_names_its_minter(self) -> None:
        self.admin.return_value = False
        self.run_cli("trust", NODE)
        self.assertIn(f"minter: node {NODE}", self.run_cli()[1])


class Credentials(_Cli):
    def test_add_list_edit_remove(self) -> None:
        self.assertEqual(0, self.run_cli("add", "fly", "--source", "secret:FLY")[0])
        entry = load_policy(self.root).credentials["fly"]
        self.assertEqual(("secret:FLY", ["*"], False), (entry.source, entry.allow_hosts,
                                                         entry.project_bottles))
        self.assertEqual(0, self.run_cli("edit", "fly", "--allow", "delos", "--allow", NODE,
                                         "--project-bottles", "--why", "deploys")[0])
        entry = load_policy(self.root).credentials["fly"]
        self.assertEqual((["delos", NODE], True, "deploys", "secret:FLY"),
                         (entry.allow_hosts, entry.project_bottles, entry.why, entry.source))
        out = self.run_cli("list")[1]
        self.assertIn("fly", out)
        self.assertIn("project bottles", out)
        self.assertEqual(0, self.run_cli("remove", "fly")[0])
        self.assertEqual({}, load_policy(self.root).credentials)

    def test_a_mint_with_its_settings(self) -> None:
        code, _, err = self.run_cli("add", "deploy-aws", "--mint", "aws_role",
                                    "--set", "role_arn=arn:aws:iam::1:role/d",
                                    "--set", "access_key_id=vault:aws-id")
        self.assertEqual((0, ""), (code, err))
        entry = load_policy(self.root).credentials["deploy-aws"]
        self.assertEqual(("aws_role", "arn:aws:iam::1:role/d"),
                         (entry.mint, entry.settings["role_arn"]))
        self.run_cli("edit", "deploy-aws", "--unset", "access_key_id", "--set", "region=eu-west-1")
        self.assertEqual({"role_arn": "arn:aws:iam::1:role/d", "region": "eu-west-1"},
                         load_policy(self.root).credentials["deploy-aws"].settings)

    def test_mistakes_say_so(self) -> None:
        code, _, err = self.run_cli("add", "fly", "--source", "plain")
        self.assertEqual(1, code)
        self.assertIn("use 'vault:<label>' or 'secret:<NAME>'", err)
        self.assertEqual(1, self.run_cli("edit", "nope", "--why", "x")[0])
        self.assertEqual(1, self.run_cli("add", "fly", "--source", "secret:A",
                                         "--set", "novalue")[0])
        self.assertNotEqual(0, self.run_cli("add", "fly")[0])  # --source or --mint

    def test_a_vault_label_not_stored_yet_is_pointed_out(self) -> None:
        self.patch("bot_bottle.admin_host.vault_list", return_value=[])
        err = self.run_cli("add", "fly", "--source", "vault:fly")[2]
        self.assertIn("bot-bottle vault add fly", err)

    def test_only_on_the_admin_host(self) -> None:
        self.admin.return_value = False
        code, _, err = self.run_cli("add", "fly", "--source", "secret:FLY")
        self.assertEqual(1, code)
        self.assertIn("isn't the admin host", err)


class Hosts(_Cli):
    def test_named_then_forgotten(self) -> None:
        self.assertEqual(0, self.run_cli("host", "add", "delos", NODE)[0])
        self.assertEqual({"delos": NODE}, load_policy(self.root).hosts)
        self.assertIn(NODE, self.run_cli("list")[1])
        self.assertEqual(1, self.run_cli("host", "add", "delos", "nope")[0])
        self.assertEqual(0, self.run_cli("host", "remove", "delos")[0])
        self.assertEqual({}, load_policy(self.root).hosts)
        self.assertEqual(1, self.run_cli("host")[0])


class PolicyReportedAgain(_Cli):
    def test_a_changed_policy_is_sent_again(self) -> None:
        from bot_bottle.control.hostctl import admin_service
        self.patch("bot_bottle.admin_host.age_public_key", return_value="ab" * 32)
        self.patch("bot_bottle.control.hostctl.admin_service.POLICY_CHECK_SECONDS", 0.01)
        sent: list[dict[str, Any]] = []

        async def send(msg: dict[str, Any]) -> None:
            sent.append(msg)

        async def scene() -> None:
            link = admin_service.AdminLink(send, root=self.root)
            await link.connected()
            self.run_cli("host", "add", "delos", NODE)
            policy = self.root / "minter.yml"
            os.utime(policy, (policy.stat().st_atime, policy.stat().st_mtime + 5))
            for _ in range(100):
                await asyncio.sleep(0.01)
                if len([m for m in sent if m["type"] == "minter_policy_report"]) > 1:
                    break

        asyncio.run(scene())
        reports = [m for m in sent if m["type"] == "minter_policy_report"]
        self.assertGreater(len(reports), 1)
        self.assertEqual([{"name": "delos", "node_id": NODE}], reports[-1]["hosts"])

    def test_not_sent_by_a_host_that_isnt_admin(self) -> None:
        from bot_bottle.control.hostctl import admin_service
        self.admin.return_value = False
        sent: list[dict[str, Any]] = []

        async def send(msg: dict[str, Any]) -> None:
            sent.append(msg)

        asyncio.run(admin_service.AdminLink(send, root=self.root).connected())
        self.assertEqual([{"type": "admin_host_announce", "admin": False}], sent)

