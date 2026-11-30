"""PRD 0135 integration tests (chunk 7): end-to-end flows across all chunks."""

from __future__ import annotations

import asyncio
import contextlib
import io
import unittest
from pathlib import Path
from typing import Any, cast
from unittest import mock

from tests.unit._tmp_case import TmpCase

# ---------------------------------------------------------------------------
# skip marker for tests that need cryptography
# ---------------------------------------------------------------------------

def _has_crypto() -> bool:
    try:
        import cryptography  # noqa: F401  # pyright: ignore[reportUnusedImport]
        return True
    except ImportError:
        return False


skip_no_crypto = unittest.skipIf(not _has_crypto(), "cryptography not installed")


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _make_admin_root(tmp_path: Path) -> Path:
    from bot_bottle.admin_host import generate_age_key
    root = tmp_path / "bb"
    root.mkdir()
    generate_age_key(root)
    return root


# ---------------------------------------------------------------------------
# Full flow: vault_add → add_entry → issue_credential → VaultProvider.mint
# (crypto-gated; runs locally once cryptography is available)
# ---------------------------------------------------------------------------


@skip_no_crypto
class TestEndToEndVaultToProvider(TmpCase):
    def test_vault_add_then_issue_credential(self) -> None:
        tmp_path = self.tmp_path
        from bot_bottle.admin_host import vault_add
        from bot_bottle.minter import add_entry, issue_credential
        from bot_bottle.credentials import KIND_TOKEN
        root = _make_admin_root(tmp_path)
        vault_add("fly-token", "tok_abc123", root)
        add_entry("fly-token", "vault:fly-token", allow_hosts=["*"], root=root)
        cred = issue_credential("fly-token", "some-host", root)
        assert cred.kind == KIND_TOKEN
        assert cred.values["token"] == "tok_abc123"
        assert cred.principal == "minter:fly-token"

    def test_vault_rotate_then_issue_gives_new_value(self) -> None:
        tmp_path = self.tmp_path
        from bot_bottle.admin_host import vault_add, vault_rotate
        from bot_bottle.minter import add_entry, issue_credential
        root = _make_admin_root(tmp_path)
        vault_add("tok", "old_value", root)
        add_entry("tok", "vault:tok", allow_hosts=["*"], root=root)
        vault_rotate("tok", "new_value", root)
        cred = issue_credential("tok", "h", root)
        assert cred.values["token"] == "new_value"

    def test_host_not_in_allow_hosts_cannot_issue(self) -> None:
        tmp_path = self.tmp_path
        from bot_bottle.admin_host import vault_add
        from bot_bottle.minter import MinterNotAuthorized, add_entry, issue_credential
        root = _make_admin_root(tmp_path)
        vault_add("tok", "secret", root)
        add_entry("tok", "vault:tok", allow_hosts=["allowed-only"], root=root)
        with self.assertRaises(MinterNotAuthorized):
            issue_credential("tok", "other-host", root)

    def test_wildcard_allow_hosts_works(self) -> None:
        tmp_path = self.tmp_path
        from bot_bottle.admin_host import vault_add
        from bot_bottle.minter import add_entry, issue_credential
        root = _make_admin_root(tmp_path)
        vault_add("tok", "val", root)
        add_entry("tok", "vault:tok", allow_hosts=["*"], root=root)
        cred = issue_credential("tok", "any-random-host", root)
        assert cred.values["token"] == "val"

    def test_multiple_credentials_independent(self) -> None:
        tmp_path = self.tmp_path
        from bot_bottle.admin_host import vault_add
        from bot_bottle.minter import add_entry, issue_credential
        root = _make_admin_root(tmp_path)
        vault_add("tok-a", "value-a", root)
        vault_add("tok-b", "value-b", root)
        add_entry("tok-a", "vault:tok-a", allow_hosts=["*"], root=root)
        add_entry("tok-b", "vault:tok-b", allow_hosts=["*"], root=root)
        assert issue_credential("tok-a", "h", root).values["token"] == "value-a"
        assert issue_credential("tok-b", "h", root).values["token"] == "value-b"


# ---------------------------------------------------------------------------
# VaultProvider via monkeypatched admin_host + minter
# (runs without cryptography)
# ---------------------------------------------------------------------------


class TestVaultProviderIntegration(TmpCase):
    def test_vault_provider_in_registry(self) -> None:
        from bot_bottle.credentials import default_registry
        assert default_registry().get("minter") is not None

    def test_vault_provider_mint_on_admin_host(self) -> None:
        from bot_bottle.credentials import _MinterProvider, LiveCredential, KIND_TOKEN
        from bot_bottle.secret_source import MappingSecrets
        self.patch("bot_bottle.admin_host.is_admin_host", return_value=True)
        fake = LiveCredential(KIND_TOKEN, {"token": "tok"}, None, "minter:fly")
        self.patch("bot_bottle.minter.issue_credential", return_value=fake)
        result = _MinterProvider().obtain("fly", "b", {"label": "fly-token"}, MappingSecrets({}))
        assert result.values["token"] == "tok"


# ---------------------------------------------------------------------------
# bot-bottle vault CLI (cmd_vault)
# ---------------------------------------------------------------------------


class TestCmdVault(TmpCase):
    def setUp(self) -> None:
        super().setUp()
        for redirect in (contextlib.redirect_stdout, contextlib.redirect_stderr):
            quiet = redirect(io.StringIO())
            quiet.__enter__()
            self.addCleanup(quiet.__exit__, None, None, None)

    def test_no_args_returns_error(self) -> None:
        from bot_bottle.cli.commands.vault import cmd_vault
        result = cmd_vault([])
        assert result == 1

    def test_unknown_subcommand_returns_error(self) -> None:
        from bot_bottle.cli.commands.vault import cmd_vault
        result = cmd_vault(["frobnicate"])
        assert result == 1

    def test_add_wrong_args(self) -> None:
        from bot_bottle.cli.commands.vault import cmd_vault
        result = cmd_vault(["add"])
        assert result == 1

    def _vault_root(self) -> Path:
        from bot_bottle.admin_host import generate_age_key
        root = self.tmp_path / "bb"
        generate_age_key(root)
        self.patch("bot_bottle.paths.bot_bottle_root", return_value=root)
        return root

    def _stdin(self, text: str, *, tty: bool = False) -> None:
        stdin = io.StringIO(text)
        stdin.isatty = lambda: tty  # type: ignore[method-assign]
        self.patch("sys.stdin", stdin)

    @skip_no_crypto
    def test_a_value_as_an_argument_is_refused(self) -> None:
        # It would show in ps to every local user, and in shell history.
        from bot_bottle.admin_host import vault_list
        from bot_bottle.cli.commands.vault import cmd_vault
        root = self._vault_root()
        self._stdin("")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(1, cmd_vault(["add", "fly-token", "s3cret"]))
            self.assertEqual(1, cmd_vault(["rotate", "fly-token", "s3cret"]))
        self.assertIn("not as an argument", err.getvalue())
        self.assertNotIn("s3cret", err.getvalue())
        self.assertEqual([], vault_list(root))

    @skip_no_crypto
    def test_add_and_rotate_read_stdin(self) -> None:
        from bot_bottle.admin_host import vault_get
        from bot_bottle.cli.commands.vault import cmd_vault
        root = self._vault_root()
        self._stdin("tok_one\n")
        self.assertEqual(0, cmd_vault(["add", "fly-token"]))
        self._stdin("tok_two")
        self.assertEqual(0, cmd_vault(["rotate", "fly-token"]))
        self.assertEqual("tok_two", vault_get("fly-token", root))

    @skip_no_crypto
    def test_on_a_terminal_the_value_is_prompted_for_unechoed(self) -> None:
        from bot_bottle.admin_host import vault_get
        from bot_bottle.cli.commands.vault import cmd_vault
        root = self._vault_root()
        self._stdin("", tty=True)
        self.patch("getpass.getpass", return_value="typed")
        self.assertEqual(0, cmd_vault(["add", "fly-token"]))
        self.assertEqual("typed", vault_get("fly-token", root))

    @skip_no_crypto
    def test_an_empty_value_is_refused(self) -> None:
        from bot_bottle.admin_host import vault_list
        from bot_bottle.cli.commands.vault import cmd_vault
        root = self._vault_root()
        self._stdin("\n")
        self.assertEqual(1, cmd_vault(["add", "fly-token"]))
        self.assertEqual([], vault_list(root))

    def test_vault_registered_in_commands(self) -> None:
        from bot_bottle.cli.commands import COMMANDS
        assert "vault" in COMMANDS

    def test_init_idempotency_raises_on_second_call(self) -> None:
        tmp_path = self.tmp_path
        from bot_bottle.cli.commands.vault import cmd_vault
        root = tmp_path / "bb"
        root.mkdir()
        # bot_bottle_root is imported lazily; patch the source module.
        self.patch("bot_bottle.paths.bot_bottle_root", lambda: root)
        # First init should succeed.
        r1 = cmd_vault(["init"])
        # Second init should fail because the key exists.
        r2 = cmd_vault(["init"])
        assert r1 == 0
        assert r2 == 1


# ---------------------------------------------------------------------------
# AdminLink + ConsoleLink integration
# ---------------------------------------------------------------------------


class TestAdminLinkInConsoleLink(TmpCase):
    def test_consolelink_has_admin_attribute(self) -> None:
        from bot_bottle.control.hostctl.remote import ConsoleLink
        import inspect
        src = inspect.getsource(ConsoleLink.__init__)
        assert "AdminLink" in src

    def test_resume_calls_admin_connected(self) -> None:
        from bot_bottle.control.hostctl.remote import ConsoleLink
        connected_called: list[bool] = []
        async def fake_connected() -> None: connected_called.append(True)
        async def fake_send(msg: Any) -> None: pass
        # Minimal stubs to satisfy ConsoleLink.__init__.
        class FakeBottles:
            live_metrics = None
            audit = None
            async def list(self): return []
        link = ConsoleLink(cast(Any, FakeBottles()), fake_send)
        link.admin.connected = fake_connected  # type: ignore[method-assign]
        # Stub out the other async methods called in resume().
        async def noop() -> None: pass
        link.reap = noop  # type: ignore[method-assign]
        link.discover = noop  # type: ignore[method-assign]
        link.push_host_stats = noop  # type: ignore[method-assign]
        link.library.connected = noop  # type: ignore[method-assign]
        link.projects.connected = noop  # type: ignore[method-assign]
        link.transcripts.push = mock.Mock(return_value=None)  # type: ignore[method-assign]
        asyncio.run(link.resume())
        assert connected_called == [True]


# ---------------------------------------------------------------------------
# Minter policy_report round-trip via console message shape
# ---------------------------------------------------------------------------


class TestPolicyReportShape(TmpCase):
    def test_report_entries_have_no_values(self) -> None:
        from bot_bottle.minter import MinterPolicy, MinterPolicyEntry, policy_report
        policy = MinterPolicy(credentials={
            "tok": MinterPolicyEntry(
                label="tok", source="vault:tok",
                allow_hosts=["*"], agent_can_read=False),
        })
        report = policy_report(policy)
        assert len(report) == 1
        entry = report[0]
        assert set(entry.keys()) == {"label", "source", "settings", "allow_hosts", "agent_can_read"}
        assert "token" not in entry
        assert "value" not in entry

    def test_report_serialisable_as_json(self) -> None:
        import json
        from bot_bottle.minter import MinterPolicy, MinterPolicyEntry, policy_report
        policy = MinterPolicy(credentials={
            "a": MinterPolicyEntry(label="a", source="vault:a", allow_hosts=["h1", "h2"]),
        })
        report = policy_report(policy)
        # Ensure the whole report can be JSON-serialised (for the console message).
        serialised = json.dumps({"type": "minter_policy_report", "credentials": report})
        back = json.loads(serialised)
        assert back["credentials"][0]["label"] == "a"


if __name__ == "__main__":
    unittest.main()
