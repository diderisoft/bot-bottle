"""Tests for the vault CredentialProvider (chunk 3) and AdminLink (chunk 6)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


# ---------------------------------------------------------------------------
# _VaultProvider in credentials.py
# ---------------------------------------------------------------------------


class TestVaultProvider:
    def test_registered_in_registry(self) -> None:
        from bot_bottle.credentials import default_registry
        reg = default_registry()
        p = reg.get("vault")
        assert p is not None
        assert p.source == "vault"

    def test_kinds_is_token(self) -> None:
        from bot_bottle.credentials import _VaultProvider, KIND_TOKEN
        assert _VaultProvider.kinds == (KIND_TOKEN,)

    def test_not_project_definable(self) -> None:
        from bot_bottle.credentials import _VaultProvider
        assert _VaultProvider.project_definable is False

    def test_describe_returns_grant(self) -> None:
        from bot_bottle.credentials import _VaultProvider
        p = _VaultProvider()
        g = p.describe({"label": "fly-token"})
        assert "vault" in g.starts_from.lower() or "minter" in g.authority.lower()
        assert "fly-token" in g.starts_from

    def test_describe_no_label(self) -> None:
        from bot_bottle.credentials import _VaultProvider
        g = _VaultProvider().describe({})
        assert g is not None

    def test_mint_raises_on_non_admin_host(self, tmp_path: Path,
                                           monkeypatch: pytest.MonkeyPatch) -> None:
        from bot_bottle.credentials import _VaultProvider
        from bot_bottle.secret_source import MappingSecrets
        monkeypatch.setattr("bot_bottle.admin_host.is_admin_host", lambda root=None: False)
        p = _VaultProvider()
        with pytest.raises(ValueError, match="admin host"):
            p.mint("fly-token", "bottle-id", {"label": "fly-token"}, MappingSecrets({}))

    def test_mint_calls_issue_credential_on_admin_host(
            self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from bot_bottle.credentials import _VaultProvider, MintedCredential, KIND_TOKEN
        from bot_bottle.secret_source import MappingSecrets
        monkeypatch.setattr("bot_bottle.admin_host.is_admin_host", lambda root=None: True)
        fake_cred = MintedCredential(
            kind=KIND_TOKEN, values={"token": "tok123"}, expires_at=None,
            principal="minter:fly-token")
        monkeypatch.setattr("bot_bottle.minter.issue_credential",
                            lambda label, host, root=None: fake_cred)
        p = _VaultProvider()
        result = p.mint("fly-token", "bottle-id", {"label": "fly-token"},
                        MappingSecrets({}))
        assert result.values["token"] == "tok123"

    def test_mint_uses_label_setting(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from bot_bottle.credentials import _VaultProvider, MintedCredential, KIND_TOKEN
        from bot_bottle.secret_source import MappingSecrets
        monkeypatch.setattr("bot_bottle.admin_host.is_admin_host", lambda root=None: True)
        called_with: list[str] = []
        def fake_issue(label: str, host: str, root=None) -> MintedCredential:
            called_with.append(label)
            return MintedCredential(KIND_TOKEN, {"token": "v"}, None, "minter:x")
        monkeypatch.setattr("bot_bottle.minter.issue_credential", fake_issue)
        p = _VaultProvider()
        p.mint("cred-label", "bottle", {"label": "policy-label"}, MappingSecrets({}))
        assert called_with == ["policy-label"]

    def test_mint_falls_back_to_cred_label_when_no_label_setting(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        from bot_bottle.credentials import _VaultProvider, MintedCredential, KIND_TOKEN
        from bot_bottle.secret_source import MappingSecrets
        monkeypatch.setattr("bot_bottle.admin_host.is_admin_host", lambda root=None: True)
        called_with: list[str] = []
        def fake_issue(label: str, host: str, root=None) -> MintedCredential:
            called_with.append(label)
            return MintedCredential(KIND_TOKEN, {"token": "v"}, None, "minter:x")
        monkeypatch.setattr("bot_bottle.minter.issue_credential", fake_issue)
        p = _VaultProvider()
        p.mint("my-cred", "bottle", {}, MappingSecrets({}))
        assert called_with == ["my-cred"]

    def test_minter_error_becomes_value_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from bot_bottle.credentials import _VaultProvider
        from bot_bottle.secret_source import MappingSecrets
        from bot_bottle.minter import MinterError
        monkeypatch.setattr("bot_bottle.admin_host.is_admin_host", lambda root=None: True)
        monkeypatch.setattr("bot_bottle.minter.issue_credential",
                            lambda *a, **kw: (_ for _ in ()).throw(MinterError("oops")))
        p = _VaultProvider()
        with pytest.raises(ValueError, match="oops"):
            p.mint("tok", "bot", {}, MappingSecrets({}))


# ---------------------------------------------------------------------------
# manifest/credentials.py schema wiring
# ---------------------------------------------------------------------------


class TestManifestVaultSource:
    def test_vault_in_implied_kinds(self) -> None:
        from bot_bottle.manifest.credentials import _IMPLIED_KINDS
        from bot_bottle.credentials import KIND_TOKEN
        assert _IMPLIED_KINDS.get("vault") == KIND_TOKEN

    def test_vault_in_source_settings(self) -> None:
        from bot_bottle.manifest.credentials import _SOURCE_SETTINGS
        assert "vault" in _SOURCE_SETTINGS
        allowed = _SOURCE_SETTINGS["vault"]
        assert "label" in allowed
        assert "host" in allowed

    def test_vault_known_to_registry(self) -> None:
        from bot_bottle.credentials import default_registry
        assert default_registry().get("vault") is not None


# ---------------------------------------------------------------------------
# AdminLink
# ---------------------------------------------------------------------------


class TestAdminLink:
    def _run(self, coro):
        return asyncio.run(coro)

    def test_connected_no_op_when_not_admin(self, tmp_path: Path,
                                            monkeypatch: pytest.MonkeyPatch) -> None:
        from bot_bottle.control.hostctl.admin_service import AdminLink
        sent: list[Any] = []
        async def fake_send(msg): sent.append(msg)
        monkeypatch.setattr("bot_bottle.admin_host.is_admin_host", lambda root=None: False)
        link = AdminLink(fake_send, root=tmp_path)
        self._run(link.connected())
        assert sent == []

    def test_connected_sends_announce_and_policy_on_admin_host(
            self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from bot_bottle.control.hostctl.admin_service import AdminLink
        sent: list[Any] = []
        async def fake_send(msg): sent.append(msg)
        monkeypatch.setattr("bot_bottle.admin_host.is_admin_host", lambda root=None: True)
        monkeypatch.setattr("bot_bottle.admin_host.age_public_key", lambda root=None: "aabbcc")
        monkeypatch.setattr("bot_bottle.minter.policy_report",
                            lambda root=None, **kw: [{"label": "tok", "source": "vault:tok",
                                                      "settings": {}, "allow_hosts": ["*"],
                                                      "agent_can_read": False}])
        link = AdminLink(fake_send, root=tmp_path)
        self._run(link.connected())
        types = [m["type"] for m in sent]
        assert "admin_host_announce" in types
        assert "minter_policy_report" in types

    def test_announce_contains_public_key(self, tmp_path: Path,
                                          monkeypatch: pytest.MonkeyPatch) -> None:
        from bot_bottle.control.hostctl.admin_service import AdminLink
        sent: list[Any] = []
        async def fake_send(msg): sent.append(msg)
        monkeypatch.setattr("bot_bottle.admin_host.is_admin_host", lambda root=None: True)
        monkeypatch.setattr("bot_bottle.admin_host.age_public_key", lambda root=None: "deadbeef")
        monkeypatch.setattr("bot_bottle.minter.policy_report", lambda **kw: [])
        link = AdminLink(fake_send, root=tmp_path)
        self._run(link.connected())
        announce = next(m for m in sent if m["type"] == "admin_host_announce")
        assert announce["public_key"] == "deadbeef"

    def test_policy_report_contains_credentials(self, tmp_path: Path,
                                                monkeypatch: pytest.MonkeyPatch) -> None:
        from bot_bottle.control.hostctl.admin_service import AdminLink
        sent: list[Any] = []
        async def fake_send(msg): sent.append(msg)
        monkeypatch.setattr("bot_bottle.admin_host.is_admin_host", lambda root=None: True)
        monkeypatch.setattr("bot_bottle.admin_host.age_public_key", lambda root=None: "00")
        fake_creds = [{"label": "fly", "source": "vault:fly",
                       "settings": {}, "allow_hosts": ["*"], "agent_can_read": False}]
        monkeypatch.setattr("bot_bottle.minter.policy_report", lambda **kw: fake_creds)
        link = AdminLink(fake_send, root=tmp_path)
        self._run(link.connected())
        report = next(m for m in sent if m["type"] == "minter_policy_report")
        assert report["credentials"] == fake_creds

    def test_send_error_does_not_propagate(self, tmp_path: Path,
                                           monkeypatch: pytest.MonkeyPatch) -> None:
        from bot_bottle.control.hostctl.admin_service import AdminLink
        async def bad_send(msg): raise OSError("broken pipe")
        monkeypatch.setattr("bot_bottle.admin_host.is_admin_host", lambda root=None: True)
        monkeypatch.setattr("bot_bottle.admin_host.age_public_key", lambda root=None: "00")
        link = AdminLink(bad_send, root=tmp_path)
        self._run(link.connected())  # must not raise


# ---------------------------------------------------------------------------
# HOST_PUSH_MESSAGES in console_link.py
# ---------------------------------------------------------------------------


class TestHostPushMessages:
    def test_admin_messages_in_host_push(self) -> None:
        from bot_bottle.contract.console_link import HOST_PUSH_MESSAGES
        assert "admin_host_announce" in HOST_PUSH_MESSAGES
        assert "minter_policy_report" in HOST_PUSH_MESSAGES

    def test_admin_messages_not_in_console_messages(self) -> None:
        from bot_bottle.contract.console_link import CONSOLE_MESSAGES
        assert "admin_host_announce" not in CONSOLE_MESSAGES
        assert "minter_policy_report" not in CONSOLE_MESSAGES
