"""Tests for the vault CredentialProvider (chunk 3) and AdminLink (chunk 6)."""

from __future__ import annotations

import asyncio
import unittest
from collections.abc import Coroutine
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

    def test_kinds_are_what_the_minter_hands_out_or_makes(self) -> None:
        from bot_bottle.credentials import (  # pyright: ignore[reportPrivateUsage]
            KIND_AWS, KIND_SSH_KEY, KIND_TOKEN, _MinterProvider)
        assert _MinterProvider.kinds == (KIND_TOKEN, KIND_AWS, KIND_SSH_KEY)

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

    def test_a_host_without_a_node_id_asks_as_no_one(self) -> None:
        from bot_bottle.control.hostctl.pairing import RemoteError
        from bot_bottle.minter_service import this_host as _this_host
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
