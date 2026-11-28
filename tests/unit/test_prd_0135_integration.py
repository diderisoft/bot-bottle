"""PRD 0135 integration tests (chunk 7): end-to-end flows across all chunks."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest


# ---------------------------------------------------------------------------
# skip marker for tests that need cryptography
# ---------------------------------------------------------------------------

def _has_crypto() -> bool:
    try:
        import cryptography  # noqa: F401
        return True
    except ImportError:
        return False


skip_no_crypto = pytest.mark.skipif(not _has_crypto(), reason="cryptography not installed")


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
class TestEndToEndVaultToProvider:
    def test_vault_add_then_issue_credential(self, tmp_path: Path) -> None:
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

    def test_vault_rotate_then_issue_gives_new_value(self, tmp_path: Path) -> None:
        from bot_bottle.admin_host import vault_add, vault_rotate
        from bot_bottle.minter import add_entry, issue_credential
        root = _make_admin_root(tmp_path)
        vault_add("tok", "old_value", root)
        add_entry("tok", "vault:tok", allow_hosts=["*"], root=root)
        vault_rotate("tok", "new_value", root)
        cred = issue_credential("tok", "h", root)
        assert cred.values["token"] == "new_value"

    def test_host_not_in_allow_hosts_cannot_issue(self, tmp_path: Path) -> None:
        from bot_bottle.admin_host import vault_add
        from bot_bottle.minter import MinterNotAuthorized, add_entry, issue_credential
        root = _make_admin_root(tmp_path)
        vault_add("tok", "secret", root)
        add_entry("tok", "vault:tok", allow_hosts=["allowed-only"], root=root)
        with pytest.raises(MinterNotAuthorized):
            issue_credential("tok", "other-host", root)

    def test_wildcard_allow_hosts_works(self, tmp_path: Path) -> None:
        from bot_bottle.admin_host import vault_add
        from bot_bottle.minter import add_entry, issue_credential
        root = _make_admin_root(tmp_path)
        vault_add("tok", "val", root)
        add_entry("tok", "vault:tok", allow_hosts=["*"], root=root)
        cred = issue_credential("tok", "any-random-host", root)
        assert cred.values["token"] == "val"

    def test_multiple_credentials_independent(self, tmp_path: Path) -> None:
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


class TestVaultProviderIntegration:
    def test_vault_provider_in_registry(self) -> None:
        from bot_bottle.credentials import default_registry
        assert default_registry().get("vault") is not None

    def test_vault_provider_mint_on_admin_host(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from bot_bottle.credentials import _VaultProvider, MintedCredential, KIND_TOKEN
        from bot_bottle.secret_source import MappingSecrets
        monkeypatch.setattr("bot_bottle.admin_host.is_admin_host", lambda root=None: True)
        fake = MintedCredential(KIND_TOKEN, {"token": "tok"}, None, "minter:fly")
        monkeypatch.setattr("bot_bottle.minter.issue_credential", lambda *a, **kw: fake)
        result = _VaultProvider().mint("fly", "b", {"label": "fly-token"}, MappingSecrets({}))
        assert result.values["token"] == "tok"


# ---------------------------------------------------------------------------
# bot-bottle vault CLI (cmd_vault)
# ---------------------------------------------------------------------------


class TestCmdVault:
    def _run(self, argv: list[str], root: Path) -> int | None:
        import sys
        from bot_bottle.cli.commands.vault import cmd_vault
        old = sys.argv[:]
        try:
            with pytest.MonkeyPatch().context() as mp:
                mp.setattr("bot_bottle.cli.commands.vault.bot_bottle_root", lambda: root)
                return cmd_vault(argv)
        finally:
            sys.argv = old

    def _run_with_root(self, argv, root):
        from bot_bottle.cli.commands.vault import cmd_vault
        import bot_bottle.cli.commands.vault as _vault_mod
        import bot_bottle.paths as _paths_mod
        orig = _paths_mod.bot_bottle_root
        _paths_mod.bot_bottle_root = lambda: root
        try:
            return cmd_vault(argv)
        finally:
            _paths_mod.bot_bottle_root = orig

    def test_no_args_returns_error(self, tmp_path: Path, capsys) -> None:
        from bot_bottle.cli.commands.vault import cmd_vault
        result = cmd_vault([])
        assert result == 1

    def test_unknown_subcommand_returns_error(self, tmp_path: Path, capsys) -> None:
        from bot_bottle.cli.commands.vault import cmd_vault
        result = cmd_vault(["frobnicate"])
        assert result == 1

    def test_add_wrong_args(self, tmp_path: Path, capsys) -> None:
        from bot_bottle.cli.commands.vault import cmd_vault
        result = cmd_vault(["add", "only-one"])
        assert result == 1

    def test_vault_registered_in_commands(self) -> None:
        from bot_bottle.cli.commands import COMMANDS
        assert "vault" in COMMANDS

    def test_init_idempotency_raises_on_second_call(
            self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
        from bot_bottle.cli.commands.vault import cmd_vault
        root = tmp_path / "bb"
        root.mkdir()
        # bot_bottle_root is imported lazily; patch the source module.
        monkeypatch.setattr("bot_bottle.paths.bot_bottle_root", lambda: root)
        # First init should succeed.
        r1 = cmd_vault(["init"])
        # Second init should fail because the key exists.
        r2 = cmd_vault(["init"])
        assert r1 == 0
        assert r2 == 1


# ---------------------------------------------------------------------------
# AdminLink + ConsoleLink integration
# ---------------------------------------------------------------------------


class TestAdminLinkInConsoleLink:
    def test_consolelink_has_admin_attribute(self) -> None:
        from bot_bottle.control.hostctl.remote import ConsoleLink
        from bot_bottle.control.hostctl.admin_service import AdminLink
        import inspect
        src = inspect.getsource(ConsoleLink.__init__)
        assert "AdminLink" in src

    def test_resume_calls_admin_connected(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from bot_bottle.control.hostctl.remote import ConsoleLink
        connected_called = []
        async def fake_connected(): connected_called.append(True)
        async def fake_send(msg): pass
        # Minimal stubs to satisfy ConsoleLink.__init__.
        class FakeBottles:
            live_metrics = None
            audit = None
            async def list(self): return []
        link = ConsoleLink(FakeBottles(), fake_send)
        link.admin.connected = fake_connected  # type: ignore[method-assign]
        # Stub out the other async methods called in resume().
        async def noop(): pass
        link.reap = noop  # type: ignore[method-assign]
        link.discover = noop  # type: ignore[method-assign]
        link.push_host_stats = noop  # type: ignore[method-assign]
        link.library.connected = noop  # type: ignore[method-assign]
        link.projects.connected = noop  # type: ignore[method-assign]
        link.transcripts.push = lambda agents: None  # type: ignore[assignment]
        asyncio.run(link.resume())
        assert connected_called == [True]


# ---------------------------------------------------------------------------
# Minter policy_report round-trip via console message shape
# ---------------------------------------------------------------------------


class TestPolicyReportShape:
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
