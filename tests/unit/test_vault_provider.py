"""Tests for the vault CredentialProvider (chunk 3) and AdminLink (chunk 6)."""

from __future__ import annotations

import asyncio
import unittest
from collections.abc import Coroutine
from pathlib import Path
from typing import Any

from tests.unit._tmp_case import TmpCase

# ---------------------------------------------------------------------------
# _MinterProvider in credentials.py
# ---------------------------------------------------------------------------


class TestVaultProvider(TmpCase):
    def test_registered_in_registry(self) -> None:
        from bot_bottle.credentials import default_registry
        reg = default_registry()
        p = reg.get("minter")
        assert p is not None
        assert p.source == "minter"

    def test_kinds_is_token(self) -> None:
        from bot_bottle.credentials import _MinterProvider, KIND_TOKEN
        assert _MinterProvider.kinds == (KIND_TOKEN,)

    def test_not_project_definable(self) -> None:
        from bot_bottle.credentials import _MinterProvider
        assert _MinterProvider.project_definable is False

    def test_describe_returns_grant(self) -> None:
        from bot_bottle.credentials import _MinterProvider
        p = _MinterProvider()
        g = p.describe({"label": "fly-token"})
        assert "vault" in g.starts_from.lower() or "minter" in g.authority.lower()
        assert "fly-token" in g.starts_from

    def test_describe_no_label(self) -> None:
        from bot_bottle.credentials import _MinterProvider
        g = _MinterProvider().describe({})
        assert g is not None

    def test_mint_raises_on_non_admin_host(self) -> None:
        from bot_bottle.credentials import _MinterProvider
        from bot_bottle.secret_source import MappingSecrets
        self.patch("bot_bottle.admin_host.is_admin_host", return_value=False)
        p = _MinterProvider()
        with self.assertRaisesRegex(ValueError, "admin host"):
            p.obtain("fly-token", "bottle-id", {"label": "fly-token"}, MappingSecrets({}))

    def test_mint_calls_issue_credential_on_admin_host(self) -> None:
        from bot_bottle.credentials import _MinterProvider, LiveCredential, KIND_TOKEN
        from bot_bottle.secret_source import MappingSecrets
        self.patch("bot_bottle.admin_host.is_admin_host", return_value=True)
        fake_cred = LiveCredential(
            kind=KIND_TOKEN, values={"token": "tok123"}, expires_at=None,
            principal="minter:fly-token")
        self.patch("bot_bottle.minter.issue_credential",
                            return_value=fake_cred)
        p = _MinterProvider()
        result = p.obtain("fly-token", "bottle-id", {"label": "fly-token"},
                          MappingSecrets({}))
        assert result.values["token"] == "tok123"

    def test_mint_uses_label_setting(self) -> None:
        from bot_bottle.credentials import _MinterProvider, LiveCredential, KIND_TOKEN
        from bot_bottle.secret_source import MappingSecrets
        self.patch("bot_bottle.admin_host.is_admin_host", return_value=True)
        called_with: list[str] = []
        def fake_issue(label: str, host: str, root: Path | None = None) -> LiveCredential:
            called_with.append(label)
            return LiveCredential(KIND_TOKEN, {"token": "v"}, None, "minter:x")
        self.patch("bot_bottle.minter.issue_credential", fake_issue)
        p = _MinterProvider()
        p.obtain("cred-label", "bottle", {"label": "policy-label"}, MappingSecrets({}))
        assert called_with == ["policy-label"]

    def test_mint_falls_back_to_cred_label_when_no_label_setting(self) -> None:
        from bot_bottle.credentials import _MinterProvider, LiveCredential, KIND_TOKEN
        from bot_bottle.secret_source import MappingSecrets
        self.patch("bot_bottle.admin_host.is_admin_host", return_value=True)
        called_with: list[str] = []
        def fake_issue(label: str, host: str, root: Path | None = None) -> LiveCredential:
            called_with.append(label)
            return LiveCredential(KIND_TOKEN, {"token": "v"}, None, "minter:x")
        self.patch("bot_bottle.minter.issue_credential", fake_issue)
        p = _MinterProvider()
        p.obtain("my-cred", "bottle", {}, MappingSecrets({}))
        assert called_with == ["my-cred"]

    def test_minter_error_becomes_value_error(self) -> None:
        from bot_bottle.credentials import _MinterProvider
        from bot_bottle.secret_source import MappingSecrets
        from bot_bottle.minter import MinterError
        self.patch("bot_bottle.admin_host.is_admin_host", return_value=True)
        self.patch("bot_bottle.minter.issue_credential",
                            side_effect=MinterError("oops"))
        p = _MinterProvider()
        with self.assertRaisesRegex(ValueError, "oops"):
            p.obtain("tok", "bot", {}, MappingSecrets({}))


# ---------------------------------------------------------------------------
# manifest/credentials.py schema wiring
# ---------------------------------------------------------------------------


class TestManifestVaultSource(TmpCase):
    def test_vault_in_implied_kinds(self) -> None:
        from bot_bottle.manifest.credentials import _IMPLIED_KINDS
        from bot_bottle.credentials import KIND_TOKEN
        assert _IMPLIED_KINDS.get("minter") == KIND_TOKEN

    def test_vault_in_source_settings(self) -> None:
        from bot_bottle.manifest.credentials import _SOURCE_SETTINGS
        assert "minter" in _SOURCE_SETTINGS
        allowed = _SOURCE_SETTINGS["minter"]
        assert "credential" in allowed
        # The host asking is this one, never a name the manifest gives.
        assert "host" not in allowed

    def test_a_vault_credential_is_read_again_before_long(self) -> None:
        # So a rotated value reaches running bottles: the renewer renews it.
        from datetime import datetime, timezone
        from bot_bottle.credentials import (VAULT_RECHECK, _MinterProvider,  # pyright: ignore[reportPrivateUsage]
                                            LiveCredential, KIND_TOKEN)
        from bot_bottle.secret_source import MappingSecrets
        self.patch("bot_bottle.admin_host.is_admin_host", return_value=True)
        self.patch("bot_bottle.control.hostctl.pairing.node_id", return_value="n")
        self.patch("bot_bottle.minter.issue_credential", return_value=LiveCredential(
            KIND_TOKEN, {"token": "v"}, None, "minter:tok"))
        before = datetime.now(timezone.utc)
        cred = _MinterProvider().obtain("tok", "b", {"label": "tok"}, MappingSecrets({}))
        assert cred.expires_at is not None
        assert before + VAULT_RECHECK <= cred.expires_at <= datetime.now(timezone.utc) + VAULT_RECHECK

    def test_mint_asks_as_this_hosts_node_id(self) -> None:
        from bot_bottle.credentials import _MinterProvider, LiveCredential, KIND_TOKEN
        from bot_bottle.secret_source import MappingSecrets
        self.patch("bot_bottle.admin_host.is_admin_host", return_value=True)
        self.patch("bot_bottle.control.hostctl.pairing.node_id", return_value="node-abc")
        asked: list[str] = []
        def fake_issue(label: str, host: str, root: Path | None = None) -> LiveCredential:
            asked.append(host)
            return LiveCredential(KIND_TOKEN, {"token": "v"}, None, "minter:x")
        self.patch("bot_bottle.minter.issue_credential", fake_issue)
        _MinterProvider().obtain("tok", "bottle-id", {"label": "tok"}, MappingSecrets({}))
        assert asked == ["node-abc"]

    def test_a_host_without_a_node_id_asks_as_no_one(self) -> None:
        from bot_bottle.control.hostctl.pairing import RemoteError
        from bot_bottle.credentials import _this_host  # pyright: ignore[reportPrivateUsage]
        self.patch("bot_bottle.control.hostctl.pairing.node_id",
                   side_effect=RemoteError("no iroh"))
        assert _this_host() == ""

    def test_vault_known_to_registry(self) -> None:
        from bot_bottle.credentials import default_registry
        assert default_registry().get("minter") is not None


# ---------------------------------------------------------------------------
# AdminLink
# ---------------------------------------------------------------------------


class TestAdminLink(TmpCase):
    def _run(self, coro: Coroutine[Any, Any, None]) -> None:
        return asyncio.run(coro)

    def test_connected_says_its_not_the_admin_host(self) -> None:
        tmp_path = self.tmp_path
        from bot_bottle.control.hostctl.admin_service import AdminLink
        sent: list[Any] = []
        async def fake_send(msg: Any) -> None: sent.append(msg)
        self.patch("bot_bottle.admin_host.is_admin_host", return_value=False)
        link = AdminLink(fake_send, root=tmp_path)
        self._run(link.connected())
        # So a console clears a host that stopped being the admin host.
        assert sent == [{"type": "admin_host_announce", "admin": False}]

    def test_connected_sends_announce_and_policy_on_admin_host(self) -> None:
        tmp_path = self.tmp_path
        from bot_bottle.control.hostctl.admin_service import AdminLink
        sent: list[Any] = []
        async def fake_send(msg: Any) -> None: sent.append(msg)
        self.patch("bot_bottle.admin_host.is_admin_host", return_value=True)
        self.patch("bot_bottle.admin_host.age_public_key", return_value="aabbcc")
        self.patch("bot_bottle.minter.policy_report",
                            return_value=[{"label": "tok", "source": "vault:tok",
                                                      "settings": {}, "allow_hosts": ["*"],
                                                      "agent_can_read": False}])
        link = AdminLink(fake_send, root=tmp_path)
        self._run(link.connected())
        types = [m["type"] for m in sent]
        assert "admin_host_announce" in types
        assert "minter_policy_report" in types

    def test_announce_contains_public_key(self) -> None:
        tmp_path = self.tmp_path
        from bot_bottle.control.hostctl.admin_service import AdminLink
        sent: list[Any] = []
        async def fake_send(msg: Any) -> None: sent.append(msg)
        self.patch("bot_bottle.admin_host.is_admin_host", return_value=True)
        self.patch("bot_bottle.admin_host.age_public_key", return_value="deadbeef")
        self.patch("bot_bottle.minter.policy_report", return_value=[])
        link = AdminLink(fake_send, root=tmp_path)
        self._run(link.connected())
        announce = next(m for m in sent if m["type"] == "admin_host_announce")
        assert announce["public_key"] == "deadbeef"

    def test_policy_report_contains_credentials(self) -> None:
        tmp_path = self.tmp_path
        from bot_bottle.control.hostctl.admin_service import AdminLink
        sent: list[Any] = []
        async def fake_send(msg: Any) -> None: sent.append(msg)
        self.patch("bot_bottle.admin_host.is_admin_host", return_value=True)
        self.patch("bot_bottle.admin_host.age_public_key", return_value="00")
        fake_creds = [{"label": "fly", "source": "vault:fly",
                       "settings": {}, "allow_hosts": ["*"], "agent_can_read": False}]
        self.patch("bot_bottle.minter.policy_report", return_value=fake_creds)
        link = AdminLink(fake_send, root=tmp_path)
        self._run(link.connected())
        report = next(m for m in sent if m["type"] == "minter_policy_report")
        assert report["credentials"] == fake_creds

    def test_send_error_does_not_propagate(self) -> None:
        tmp_path = self.tmp_path
        from bot_bottle.control.hostctl.admin_service import AdminLink
        async def bad_send(msg: Any) -> None: raise OSError("broken pipe")
        self.patch("bot_bottle.admin_host.is_admin_host", return_value=True)
        self.patch("bot_bottle.admin_host.age_public_key", return_value="00")
        link = AdminLink(bad_send, root=tmp_path)
        self._run(link.connected())  # must not raise


# ---------------------------------------------------------------------------
# HOST_PUSH_MESSAGES in console_link.py
# ---------------------------------------------------------------------------


class TestHostPushMessages(TmpCase):
    def test_admin_messages_in_host_push(self) -> None:
        from bot_bottle.contract.console_link import HOST_PUSH_MESSAGES
        assert "admin_host_announce" in HOST_PUSH_MESSAGES
        assert "minter_policy_report" in HOST_PUSH_MESSAGES

    def test_admin_messages_not_in_console_messages(self) -> None:
        from bot_bottle.contract.console_link import CONSOLE_MESSAGES
        assert "admin_host_announce" not in CONSOLE_MESSAGES
        assert "minter_policy_report" not in CONSOLE_MESSAGES


if __name__ == "__main__":
    unittest.main()
