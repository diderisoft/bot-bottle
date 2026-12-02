"""Unit: moving the account's minter to another host (ADR 0025). The old
admin host hands over its vault, policy, leases and forges, host to host; the
new one becomes the admin host; the old one steps aside; the rest switch.
Each host acts only on one passkey's signature over every host's challenge,
and checks its own part: a handover only from the host it awaits, a minter's
secrets only to a host its policy names."""

from __future__ import annotations

import asyncio
import base64
import json
import os
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from collections.abc import Generator
from typing import Any
from unittest import mock

from bot_bottle import admin_host, minter_handover
from bot_bottle.control.hostctl import minter_link, minter_move
from bot_bottle.control.hostctl.minter_move import MinterMove, MoveError, batch_digest
from bot_bottle.forge_connections import ForgeConnection, ForgeKey, ForgeStore, ForgeUser
from bot_bottle.minter import MinterPolicy, MinterPolicyEntry, load_policy, save_policy
from bot_bottle.minter_service import Lease, MinterLeaseStore
from bot_bottle.secret_source import FileSecrets, write_secret
from tests.unit._tmp_case import TmpCase

OLD, NEW, AGENT = "a" * 64, "b" * 64, "c" * 64
GITEA_SECRET = "BB_HOST_FORGE_GITEA_X__ALICE_TOKEN"
GH_SECRET = "BB_HOST_FORGE_GITHUB_COM__BOB_TOKEN"


class _Hosts(TmpCase):
    """Two hosts' roots in one process: `with self.on(root)` is that host."""

    def setUp(self) -> None:
        super().setUp()
        self.old, self.new = self.tmp_path / "old", self.tmp_path / "new"
        for root in (self.old, self.new):
            (root / "db").mkdir(parents=True)
        self.patch("bot_bottle.host_access.in_host_controller", return_value=True)

    @contextmanager
    def on(self, root: Path) -> Generator[None, None, None]:
        with mock.patch.dict(os.environ, {"BOT_BOTTLE_ROOT": str(root)}):
            yield

    def make_old_admin(self) -> None:
        with self.on(self.old):
            admin_host.generate_age_key(self.old)
            admin_host.vault_add("fly", "fly-value", self.old)
            save_policy(MinterPolicy(
                credentials={"fly": MinterPolicyEntry(label="fly", source="vault:fly",
                                                      allow_hosts=["*"])},
                hosts={"new": NEW, "agent": AGENT}), self.old)
            MinterLeaseStore(self.old / "db" / "bot-bottle.db").put(Lease(
                lease_id="L1", node=AGENT, bottle="b1", credential="fly", project_bottle=False,
                ends=datetime(2026, 12, 2, tzinfo=timezone.utc) + timedelta(hours=1), made={}))
            secrets = self.old / "secrets"
            for name, value in ((GITEA_SECRET, "gitea-pat"), (GH_SECRET, "gh-token"),
                                (GH_SECRET + "_REFRESH", "gh-refresh"),
                                (GH_SECRET + "_EXPIRES", "4102444800")):
                write_secret(secrets, name, value)
            key = self.tmp_path / "id_ed25519"
            key.write_text("-----PRIVATE-----\n")
            key.chmod(0o600)
            store = ForgeStore(self.old / "db" / "bot-bottle.db")
            store.add_user(ForgeConnection("gitea.x", "gitea", "https://gitea.x", "ssh://git@gitea.x"),
                           ForgeUser("alice", GITEA_SECRET, True))
            store.add_user(ForgeConnection("github.com", "github", "https://github.com",
                                           "ssh://git@github.com"),
                           ForgeUser("bob", GH_SECRET, True, app="bot-bottle", transport="https"))
            store.connect_server(ForgeConnection("git.example.com", "ssh", "",
                                                 "ssh://git@git.example.com"))
            store.add_key("git.example.com", ForgeKey("", str(key), "SHA256:k"))


class Handover(_Hosts):
    def test_everything_moves_and_the_old_host_steps_aside(self) -> None:
        self.make_old_admin()
        with self.on(self.old):
            bundle = minter_handover.export(self.old)
        bundle = json.loads(json.dumps(bundle))  # as it travels
        with self.on(self.new):
            counts = minter_handover.take_in(bundle, own_node=NEW, old_node=OLD,
                                             old_name="delphi", root=self.new)
            self.assertEqual({"vault": 1, "credentials": 1, "leases": 1, "forges": 3}, counts)
            self.assertTrue(admin_host.is_admin_host(self.new))
            self.assertEqual("fly-value", admin_host.vault_get("fly", self.new))  # its own key
            self.assertEqual({"agent": AGENT, "delphi": OLD}, load_policy(self.new).hosts)
            self.assertEqual(["L1"], [l.lease_id for l in
                                      MinterLeaseStore(self.new / "db" / "bot-bottle.db").all()])
            secrets = FileSecrets(self.new / "secrets")
            self.assertEqual(("gitea-pat", "gh-refresh"),
                             (secrets.get(GITEA_SECRET), secrets.get(GH_SECRET + "_REFRESH")))
            forges = ForgeStore(self.new / "db" / "bot-bottle.db").connections()
            self.assertEqual({"gitea.x", "github.com", "git.example.com"}, set(forges))
            key = forges["git.example.com"].keys[0]
            self.assertTrue(key.path.startswith(str(self.new / minter_handover.KEYS_DIR)))
            self.assertEqual("-----PRIVATE-----\n", Path(key.path).read_text())
            self.assertEqual(0o600, os.stat(key.path).st_mode & 0o777)
        with self.on(self.old):
            minter_handover.retire(self.old)
            self.assertFalse(admin_host.is_admin_host(self.old))
            self.assertTrue(any(p.name.startswith("vault.age.moved-") for p in self.old.iterdir()))
            self.assertEqual([], MinterLeaseStore(self.old / "db" / "bot-bottle.db").all())
            self.assertEqual({}, ForgeStore(self.old / "db" / "bot-bottle.db").connections())
            # A rotating refresh token has one holder: it's gone from here.
            self.assertIsNone(FileSecrets(self.old / "secrets").get(GH_SECRET + "_REFRESH"))
            self.assertTrue((self.tmp_path / "id_ed25519").exists())  # the user's own key stays

    def test_a_bad_policy_changes_nothing_on_the_new_host(self) -> None:
        from bot_bottle.minter import MinterError
        with self.on(self.new), self.assertRaises(MinterError):
            minter_handover.take_in({"policy": {"credentials": {"x": {}}}}, own_node=NEW,
                                    old_node=OLD, old_name="delphi", root=self.new)
        self.assertFalse(admin_host.is_admin_host(self.new))


def _assertion(digest: str) -> dict[str, object]:
    client = base64.urlsafe_b64encode(json.dumps({"challenge": digest}).encode()).decode()
    return {"id": "cred-1", "response": {"clientDataJSON": client.rstrip("=")}}


class Moving(_Hosts):
    def setUp(self) -> None:
        super().setUp()
        self.patch("bot_bottle.control.hostctl.audit_trust.load", return_value=SimpleNamespace(
            passkeys=[SimpleNamespace(id="cred-1")], rp_id="bot-bottle.app"))
        self.verify = self.enterContext(mock.patch(
            "bot_bottle.control.hostctl.minter_move.verify_passkey", return_value="cred-1"))
        self.pinned: list[str] = []
        self.patch("bot_bottle.control.hostctl.minter_link.pin", side_effect=self.pinned.append)
        self.addCleanup(minter_move._armed.clear)  # pylint: disable=protected-access

    def as_host(self, node: str) -> None:
        self.patch("bot_bottle.minter_service.this_host", return_value=node)

    def sign(self, mover: MinterMove, params: dict[str, Any]) -> dict[str, object]:
        nonce = str(mover.challenge("s1", params)["challenge"])
        batch = [nonce, "another-hosts-challenge"]
        return mover.move("s1", _assertion(batch_digest(batch)), batch)

    def test_the_accounts_first_minter(self) -> None:
        self.as_host(NEW)
        with self.on(self.new):
            reply = self.sign(MinterMove(root=self.new), {"role": "new", "new_node": NEW})
            self.assertEqual({"role": "new", "admin": True}, reply)
            self.assertTrue(admin_host.is_admin_host(self.new))
        self.assertTrue(self.verify.call_args.kwargs["require_uv"])

    def test_the_whole_move(self) -> None:
        self.make_old_admin()
        self.as_host(NEW)
        with self.on(self.new):
            reply = self.sign(MinterMove(root=self.new), {"role": "new", "new_node": NEW,
                                                          "old_node": OLD, "old_name": "delphi"})
            self.assertEqual({"role": "new", "admin": False, "waiting": True}, reply)
            self.assertFalse(admin_host.is_admin_host(self.new))  # not until it's handed over

        def deliver(node: str, msg: dict[str, Any]) -> dict[str, Any]:
            self.assertEqual(NEW, node)
            with self.on(self.new):
                return minter_move.accept_handover(OLD, json.loads(json.dumps(msg)))

        self.as_host(OLD)
        with self.on(self.old):
            reply = self.sign(MinterMove(root=self.old, handover=deliver),
                              {"role": "old", "new_node": NEW})
        self.assertEqual("old", reply["role"])
        self.assertEqual(1, reply["vault"])
        self.assertTrue(admin_host.is_admin_host(self.new))
        self.assertFalse(admin_host.is_admin_host(self.old))
        self.assertEqual([NEW], self.pinned)  # the old host uses the new minter now

    def test_a_handover_refused_changes_nothing_on_the_old_host(self) -> None:
        self.make_old_admin()
        self.as_host(OLD)
        with self.on(self.old), self.assertRaisesRegex(MoveError, "nothing changed here"):
            self.sign(MinterMove(root=self.old, handover=lambda n, m: {
                "type": "minter_error", "error": "busy"}), {"role": "old", "new_node": NEW})
        self.assertTrue(admin_host.is_admin_host(self.old))
        self.assertEqual([], self.pinned)

    def test_a_handover_only_from_the_host_awaited_in_time(self) -> None:
        self.as_host(NEW)
        clock = [0.0]
        with self.on(self.new):
            self.sign(MinterMove(root=self.new, clock=lambda: clock[0]),
                      {"role": "new", "new_node": NEW, "old_node": OLD, "old_name": "delphi"})
            self.assertEqual("denied", minter_move.accept_handover(AGENT, {"bundle": {}})["code"])
            self.assertFalse(admin_host.is_admin_host(self.new))
        with self.on(self.new), mock.patch.object(minter_move.time, "monotonic",
                                                 return_value=minter_move.HANDOVER_SECONDS + 1):
            self.assertEqual("denied", minter_move.accept_handover(OLD, {"bundle": {}})["code"])
        with self.on(self.new):  # unarmed now: nothing more is taken
            self.assertEqual("denied", minter_move.accept_handover(OLD, {"bundle": {}})["code"])

    def test_an_agent_switches(self) -> None:
        self.as_host(AGENT)
        with self.on(self.new):
            self.assertEqual({"role": "agent"}, self.sign(MinterMove(root=self.new),
                                                          {"role": "agent", "new_node": NEW}))
        self.assertEqual([NEW], self.pinned)

    def test_each_host_checks_its_part(self) -> None:
        self.make_old_admin()
        cases = (
            (NEW, self.new, {"role": "boss", "new_node": NEW}, "not a role"),
            (NEW, self.new, {"role": "new", "new_node": "short"}, "isn't an iroh node id"),
            (NEW, self.new, {"role": "new", "new_node": AGENT}, "names another host"),
            (NEW, self.new, {"role": "new", "new_node": NEW, "old_node": OLD}, "old_name"),
            (OLD, self.old, {"role": "new", "new_node": OLD}, "admin host already"),
            (NEW, self.new, {"role": "old", "new_node": AGENT}, "isn't the admin host"),
            (OLD, self.old, {"role": "old", "new_node": "d" * 64}, "name it on the Minter page"),
            (OLD, self.old, {"role": "agent", "new_node": NEW}, "the admin host hands"),
        )
        for node, root, params, says in cases:
            self.as_host(node)
            with self.subTest(params=params), self.on(root), self.assertRaisesRegex(MoveError, says):
                MinterMove(root=root).challenge("s1", params)

    def test_a_signature_counts_once_for_its_session(self) -> None:
        self.as_host(AGENT)
        mover = MinterMove(root=self.new)
        nonce = str(mover.challenge("s1", {"role": "agent", "new_node": NEW})["challenge"])
        with self.assertRaisesRegex(MoveError, "isn't over these challenges"):
            mover.move("s1", _assertion("not-the-digest"), [nonce])
        nonce = str(mover.challenge("s1", {"role": "agent", "new_node": NEW})["challenge"])
        with self.assertRaisesRegex(MoveError, "another session"):
            mover.move("s2", _assertion(batch_digest([nonce])), [nonce])
        with self.assertRaisesRegex(MoveError, "expired or was used"):
            mover.move("s1", _assertion(batch_digest([nonce])), [nonce])
        self.assertEqual([], self.pinned)


class OverTheLink(TmpCase):
    def test_a_handover_goes_to_the_mover_and_a_non_admin_answers_nothing_else(self) -> None:
        self.patch("bot_bottle.admin_host.is_admin_host", return_value=False)
        with mock.patch("bot_bottle.control.hostctl.minter_move.accept_handover",
                        return_value={"type": "handed_over"}) as accept:
            self.assertEqual({"type": "handed_over"},
                             minter_link._dispatch(OLD, {"type": "handover"}))  # pylint: disable=protected-access
        accept.assert_called_once()
        reply = minter_link._dispatch(OLD, {"type": "obtain"})  # pylint: disable=protected-access
        self.assertIn("isn't the account's minter", reply["error"])


class ThroughTheAdminLink(_Hosts):
    def test_a_move_announces_the_host_again(self) -> None:
        from bot_bottle.control.hostctl.admin_service import AdminLink
        sent: list[dict[str, Any]] = []

        async def send(msg: dict[str, Any]) -> None:
            sent.append(msg)

        async def scene() -> None:
            link = AdminLink(send, root=self.new)
            link.moves = mock.Mock()
            link.moves.challenge.return_value = {"challenge": "n"}
            link.moves.move.return_value = {"role": "agent"}
            await link.handle({"type": "minter_move_challenge", "request_id": 1, "session": "s",
                               "role": "agent", "new_node": NEW})
            await link.handle({"type": "minter_move", "request_id": 2, "session": "s",
                               "assertion": {}, "challenges": ["n"]})
            await link.handle({"type": "minter_move", "request_id": 3, "session": "s"})

        with self.on(self.new):
            asyncio.run(scene())
        self.assertEqual(["minter_move_challenge", "minter_moved", "admin_host_announce",
                          "minter_moved"], [m["type"] for m in sent])
        self.assertEqual("no passkey assertion over the challenges", sent[-1]["error"])
