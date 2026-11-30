"""Unit: the minter link (control/hostctl/minter_link.py, ADR 0025): which
node is the minter (pinned on first use), an agent host's request over real
iroh to an admin host serving its minter, and what a host that can't reach it
is told."""

from __future__ import annotations

import asyncio
import os
import threading
import unittest
from datetime import datetime, timezone
from typing import Any
from unittest import mock

from bot_bottle.contract import minter_link as link
from bot_bottle.control.hostctl import minter_link
from bot_bottle.minter import MinterPolicy, MinterPolicyEntry, save_policy
from bot_bottle.minter_service import MinterLeaseStore, MinterService
from tests.unit._tmp_case import TmpCase

try:
    import iroh  # pyright: ignore[reportMissingImports]
except ImportError:  # the remote extra: the iroh tests skip without it
    iroh = None

NODE_A = "a" * 64
NODE_B = "b" * 64


class _Root(TmpCase):
    def setUp(self) -> None:
        super().setUp()
        self.root = self.tmp_path / "bb"
        self.root.mkdir()
        self.patch("bot_bottle.paths.bot_bottle_root", return_value=self.root)

    def told(self, node: str) -> dict[str, Any]:
        return asyncio.run(minter_link.told({"type": "minter", "node_id": node}))


class Pinning(_Root):
    def test_the_first_node_named_is_pinned(self) -> None:
        self.assertTrue(self.told(NODE_A)["pinned"])
        self.assertEqual(NODE_A, minter_link.pinned())
        self.assertEqual(0o600, (self.root / minter_link.PIN_FILE).stat().st_mode & 0o777)

    def test_the_same_node_again_is_fine(self) -> None:
        self.told(NODE_A)
        self.assertTrue(self.told(NODE_A)["pinned"])

    def test_another_node_waits_for_this_host_to_accept_it(self) -> None:
        # A console can't move a host to a minter of its own.
        self.told(NODE_A)
        reply = self.told(NODE_B)
        self.assertFalse(reply["pinned"])
        self.assertIn("accept the new one on the host", reply["error"])
        self.assertEqual(NODE_A, minter_link.pinned())
        from bot_bottle.cli.commands.minter import cmd_minter
        with mock.patch("builtins.print"):
            self.assertEqual(0, cmd_minter(["trust", NODE_B]))
        self.assertEqual(NODE_B, minter_link.pinned())

    def test_what_isnt_a_node_id(self) -> None:
        self.assertFalse(self.told("../../etc/passwd")["pinned"])
        self.assertEqual("", minter_link.pinned())
        with self.assertRaises(ValueError):
            minter_link.pin("not a node")


class Unreachable(_Root):
    def test_none_pinned_yet(self) -> None:
        with self.assertRaisesRegex(minter_link.MinterUnreachable, "doesn't know"):
            minter_link.request({"type": "obtain"})

    def test_no_console_link(self) -> None:
        minter_link.pin(NODE_A)
        self.patch("bot_bottle.control.hostctl.minter_link._attached", None)
        with self.assertRaisesRegex(minter_link.MinterUnreachable, "isn't connected"):
            minter_link.request({"type": "obtain"})

    def test_the_provider_asks_over_the_link_off_the_admin_host(self) -> None:
        from bot_bottle.credentials import _MinterProvider  # pyright: ignore[reportPrivateUsage]
        from bot_bottle.secret_source import MappingSecrets
        self.patch("bot_bottle.admin_host.is_admin_host", return_value=False)
        ask = mock.Mock(return_value={
            "type": link.OBTAINED, "lease": "L", "kind": "token", "values": {"token": "t"},
            "principal": "minter:fly", "readable": False,
            "expires_at": datetime(2026, 12, 1, tzinfo=timezone.utc).isoformat()})
        self.patch("bot_bottle.control.hostctl.minter_link.request", ask)
        live = _MinterProvider().obtain("fly", "b1", {"credential": "fly"}, MappingSecrets({}))
        self.assertEqual(("t", "L"), (live.values["token"], live.retire_data["lease"]))
        self.assertEqual({"type": "obtain", "credential": "fly", "bottle": "b1",
                          "kind": "token", "project_bottle": False}, ask.call_args.args[0])

    def test_a_minter_that_cant_be_reached_fails_the_launch_saying_so(self) -> None:
        from bot_bottle.credentials import _MinterProvider  # pyright: ignore[reportPrivateUsage]
        from bot_bottle.secret_source import MappingSecrets
        self.patch("bot_bottle.admin_host.is_admin_host", return_value=False)
        with self.assertRaisesRegex(ValueError, "doesn't know its account's minter"):
            _MinterProvider().obtain("fly", "b1", {"credential": "fly"}, MappingSecrets({}))


@unittest.skipIf(iroh is None, "the iroh bindings (remote extra) aren't installed")
class OverRealIroh(_Root):
    """An admin host's endpoint serving its minter; an agent host's asking."""

    def test_an_agent_host_obtains_renews_and_retires(self) -> None:
        secrets = self.root / "secrets"
        secrets.write_text("FLY=fly-1\n")
        secrets.chmod(0o600)
        self.patch("bot_bottle.paths.host_secrets_path", return_value=secrets)
        lib: Any = iroh
        replies: dict[str, Any] = {}

        async def scene() -> None:
            def options() -> Any:
                return lib.EndpointOptions(preset=lib.preset_n0(), secret_key=os.urandom(32),
                                           alpns=[], relay_mode=lib.RelayMode.disabled())
            admin = await lib.Endpoint.bind(options())
            agent = await lib.Endpoint.bind(options())
            save_policy(MinterPolicy(credentials={"fly": MinterPolicyEntry(
                label="fly", source="secret:FLY", allow_hosts=[str(agent.id())])}), self.root)
            service = MinterService(MinterLeaseStore(self.tmp_path / "db" / "host.db"),
                                    self.root)
            admin.set_alpns([link.ALPN])
            server = asyncio.ensure_future(minter_link.serve(admin, service.handle))
            # Dial the admin endpoint's own addresses (no relay in a test).
            borrowed = minter_link._Link(asyncio.get_running_loop(), agent, lib)  # pylint: disable=protected-access
            target = admin.addr()
            borrowed.endpoint = mock.Mock(wraps=agent)
            borrowed.endpoint.addr.return_value = mock.Mock(relay_url=lambda: None)
            original_addr = lib.EndpointAddr
            lib_view = mock.Mock(wraps=lib)
            def direct(node: Any, relay: Any, addrs: Any) -> Any:
                del addrs
                return original_addr(node, relay, list(target.direct_addresses()))
            lib_view.EndpointAddr = direct
            lib_view.EndpointId = lib.EndpointId
            borrowed.iroh = lib_view
            node = str(admin.id())
            replies["obtained"] = await borrowed.call(node, {
                "type": "obtain", "request_id": 1, "credential": "fly", "bottle": "b1"})
            replies["renewed"] = await borrowed.call(node, {
                "type": "renew", "request_id": 2, "lease": replies["obtained"]["lease"]})
            replies["retired"] = await borrowed.call(node, {
                "type": "retire", "request_id": 3, "lease": replies["obtained"]["lease"]})
            replies["leases"] = [l.node for l in service._store.all()]  # pylint: disable=protected-access
            replies["agent"] = str(agent.id())
            borrowed.close()
            server.cancel()
            await admin.close()
            await agent.close()

        done = threading.Event()
        errors: list[BaseException] = []

        def run() -> None:
            try:
                asyncio.run(asyncio.wait_for(scene(), 30))
            except BaseException as e:  # pylint: disable=broad-exception-caught
                errors.append(e)
            done.set()

        threading.Thread(target=run, daemon=True).start()
        self.assertTrue(done.wait(40), "the iroh scene didn't finish")
        if errors:
            raise errors[0]
        self.assertEqual((link.OBTAINED, {"token": "fly-1"}),
                         (replies["obtained"]["type"], replies["obtained"]["values"]))
        self.assertEqual(link.OBTAINED, replies["renewed"]["type"])
        self.assertEqual(link.RETIRED, replies["retired"]["type"])
        self.assertEqual([], replies["leases"])  # retired
        # The policy names only the agent's node id, so the obtain was checked
        # against the id iroh authenticated, not one the request claimed.


if __name__ == "__main__":
    unittest.main()
