"""Unit: the account's forges on the minter (ADR 0025). The admin host gives
its connections without a secret, a user's token on request and an `ssh`
forge's key; another host of the account gets its forges, tokens and keys
from it, keeps them briefly, and connects no forge itself."""

from __future__ import annotations

import os
import stat
import time
from typing import Any
from unittest import mock

from bot_bottle import forge_minter, minter_forges
from bot_bottle.contract import minter_link as link
from bot_bottle.forge_connections import ForgeConnection, ForgeKey, ForgeUser
from bot_bottle.manifest.util import ManifestError
from bot_bottle.minter import MinterError
from tests.unit._tmp_case import TmpCase

GITEA_SECRET = "BB_HOST_FORGE_GITEA_X__ALICE_TOKEN"
GH_SECRET = "BB_HOST_FORGE_GITHUB_COM__BOB_TOKEN"
KEY_FP = "SHA256:abc"

GITEA = ForgeConnection(host="gitea.x", kind="gitea", url="https://gitea.x", ssh="ssh://git@gitea.x",
                        host_key="ssh-ed25519 AAAA", users=(ForgeUser("alice", GITEA_SECRET, True),))
GITHUB = ForgeConnection(host="github.com", kind="github", url="https://github.com",
                         ssh="ssh://git@github.com",
                         users=(ForgeUser("bob", GH_SECRET, True, transport="https"),))


class _Root(TmpCase):
    def setUp(self) -> None:
        super().setUp()
        self.root = self.tmp_path / "bb"
        self.root.mkdir()
        self.patch("bot_bottle.paths.bot_bottle_root", return_value=self.root)
        self.key_file = self.tmp_path / "id_ed25519"
        self.key_file.write_text("-----PRIVATE KEY-----\n")
        self.key_file.chmod(0o600)
        self.ssh = ForgeConnection(host="git.example.com", kind="ssh", url="",
                                   ssh="ssh://git@git.example.com", host_key="ssh-ed25519 BBBB",
                                   keys=(ForgeKey("", str(self.key_file), KEY_FP),))
        secrets = self.root / "secrets"
        secrets.write_text(f"{GITEA_SECRET}=gitea-pat\n{GH_SECRET}=gh-user-token\n"
                           f"{GH_SECRET}_EXPIRES=4102444800\n")
        secrets.chmod(0o600)
        self.patch("bot_bottle.paths.host_secrets_path", return_value=secrets)
        forge_minter.forget_cache()
        self.addCleanup(forge_minter.forget_cache)


class OnTheAdminHost(_Root):
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(mock.patch.object(minter_forges, "_connections", return_value={
            c.host: c for c in (GITEA, GITHUB, self.ssh)}))

    def test_the_report_holds_no_secret_and_no_path(self) -> None:
        report = {f["host"]: f for f in minter_forges.report()}
        self.assertEqual(["secret:" + GITEA_SECRET],
                         [u["token"] for u in report["gitea.x"]["users"]])
        self.assertEqual([{"repo": "", "path": "", "fingerprint": KEY_FP, "write": False}],
                         report["git.example.com"]["keys"])
        self.assertNotIn("gitea-pat", repr(report))

    def test_a_users_token(self) -> None:
        self.assertEqual(("gitea-pat", None), minter_forges.token(GITEA_SECRET))
        with mock.patch("bot_bottle.contrib.github.user_token.current_token",
                        return_value="renewed") as renew:
            self.assertEqual(("renewed", 4102444800), minter_forges.token(GH_SECRET))
        self.assertEqual(GH_SECRET, renew.call_args.args[0])  # only the admin host renews

    def test_only_a_connected_users(self) -> None:
        with self.assertRaises(minter_forges.ForgeUnknown):
            minter_forges.token("BB_HOST_FORGE_ELSEWHERE__X_TOKEN")
        with self.assertRaises(minter_forges.ForgeUnknown):
            minter_forges.token("")

    def test_an_ssh_forges_key_checked_as_its_fingerprint(self) -> None:
        with mock.patch("bot_bottle.forge_keys.check_file", return_value=KEY_FP):
            self.assertEqual("-----PRIVATE KEY-----\n",
                             minter_forges.key("git.example.com", KEY_FP))
        with mock.patch("bot_bottle.forge_keys.check_file", return_value="SHA256:other"), \
                self.assertRaisesRegex(MinterError, "another key now"):
            minter_forges.key("git.example.com", KEY_FP)
        with self.assertRaises(minter_forges.ForgeUnknown):
            minter_forges.key("git.example.com", "SHA256:nope")

    def test_through_the_service(self) -> None:
        from bot_bottle.minter_service import MinterLeaseStore, MinterService
        events: list[tuple[str, dict[str, Any]]] = []

        def audit(event: str, **fields: Any) -> None:
            events.append((event, fields))

        service = MinterService(MinterLeaseStore(self.tmp_path / "db" / "host.db"), self.root,
                                audit=audit, own="a" * 64)
        reply = service.handle("a" * 64, {"type": link.FORGE_TOKEN, "secret": GITEA_SECRET})
        self.assertEqual(("gitea-pat", None), (reply["token"], reply["expires_at"]))
        self.assertEqual(("minter.forge_token", GITEA_SECRET), (events[-1][0],
                                                                events[-1][1]["what"]))
        self.assertNotIn("gitea-pat", repr(events))
        self.assertEqual(link.UNKNOWN, service.handle(
            "a" * 64, {"type": link.FORGE_TOKEN, "secret": "BB_HOST_FORGE_Q__Q_TOKEN"})["code"])
        self.assertEqual(link.DENIED, service.handle("c" * 64, {"type": link.FORGES})["code"])
        self.assertEqual({"gitea.x", "github.com", "git.example.com"},
                         {f["host"] for f in service.handle("a" * 64,
                                                            {"type": link.FORGES})["forges"]})


class OnAnAgentHost(_Root):
    def setUp(self) -> None:
        super().setUp()
        self.patch("bot_bottle.control.hostctl.minter_link.pinned", return_value="a" * 64)
        self.patch("bot_bottle.admin_host.is_admin_host", return_value=False)
        self.asked: list[dict[str, Any]] = []
        self.forges: list[dict[str, Any]] = []
        for conn in (GITEA, self.ssh):
            body = conn.to_json()
            keys: list[dict[str, Any]] = body["keys"]  # type: ignore[assignment]
            self.forges.append({**body, "keys": [{**k, "path": ""} for k in keys]})
        self.token_reply: dict[str, Any] = {"type": link.FORGE_TOKEN, "token": "leased",
                                            "expires_at": None}

        def request(msg: dict[str, Any]) -> dict[str, Any]:
            self.asked.append(msg)
            if msg["type"] == link.FORGES:
                return {"type": link.FORGES, "forges": self.forges}
            if msg["type"] == link.FORGE_KEY:
                return {"type": link.FORGE_KEY, "private_key": "-----LEASED KEY-----\n"}
            return dict(self.token_reply)

        self.patch("bot_bottle.control.hostctl.minter_link.request", side_effect=request)

    def test_its_forges_are_the_minters_kept_briefly(self) -> None:
        self.assertTrue(forge_minter.active())
        found = forge_minter.connections()
        self.assertEqual({"gitea.x", "git.example.com"}, set(found))
        forge_minter.connections()
        self.assertEqual(1, sum(m["type"] == link.FORGES for m in self.asked))

    def test_an_ssh_forges_key_is_kept_private_and_dropped_when_gone(self) -> None:
        key = forge_minter.connections()["git.example.com"].keys[0]
        self.assertTrue(key.path.startswith(str(self.root / forge_minter.KEYS_DIR)))
        self.assertEqual("-----LEASED KEY-----\n", open(key.path, encoding="utf-8").read())
        self.assertEqual(0o600, stat.S_IMODE(os.stat(key.path).st_mode))
        forge_minter.forget_cache()
        forge_minter.connections()  # kept: not fetched again
        self.assertEqual(1, sum(m["type"] == link.FORGE_KEY for m in self.asked))
        self.forges = self.forges[:1]
        forge_minter.forget_cache()
        forge_minter.connections()
        self.assertFalse(os.path.exists(key.path))

    def test_a_token_is_kept_until_shortly_before_it_expires(self) -> None:
        self.assertEqual("leased", forge_minter.forge_token("gitea", GITEA_SECRET, mock.Mock()))
        forge_minter.forge_token("gitea", GITEA_SECRET, mock.Mock())
        self.assertEqual(1, sum(m["type"] == link.FORGE_TOKEN for m in self.asked))
        self.token_reply["expires_at"] = int(time.time()) + 60  # inside the margin
        forge_minter.forget_cache()
        forge_minter.token(GH_SECRET)
        forge_minter.token(GH_SECRET)
        self.assertEqual(3, sum(m["type"] == link.FORGE_TOKEN for m in self.asked))
        self.assertEqual(self.token_reply["expires_at"], forge_minter.expires(GH_SECRET))

    def test_a_secret_thats_not_a_forge_token_is_this_hosts(self) -> None:
        secrets = mock.Mock()
        secrets.get.return_value = "own"
        self.assertEqual("own", forge_minter.forge_token("gitea", "MY_TOKEN", secrets))
        self.assertEqual([], self.asked)

    def test_it_connects_no_forge(self) -> None:
        from bot_bottle import forge_connections
        from bot_bottle.forge_connect import ConnectError, connect
        with self.assertRaisesRegex(ManifestError, "connect forges on the admin host"):
            forge_connections.add_user(GITEA, GITEA.users[0])
        with self.assertRaisesRegex(ConnectError, "connect forges on the admin host"):
            connect("https://gitea.x", "tok")
        self.assertEqual(0, forge_connections.refingerprint("/k", "SHA256:x"))

    def test_the_host_controller_reads_the_minters_forges(self) -> None:
        from bot_bottle import forge_connections
        self.patch("bot_bottle.host_access.in_host_controller", return_value=True)
        self.patch("bot_bottle.forge_connections.local_connections",
                   return_value={"old.example": GITEA})
        with mock.patch.object(forge_minter, "_warned_local", False), \
                mock.patch("bot_bottle.lib.log.warn") as warn:
            self.assertEqual({"gitea.x", "git.example.com"},
                             set(forge_connections.connections()))
        self.assertIn("old.example", warn.call_args.args[0])

    def test_a_held_token_isnt_a_missing_secret(self) -> None:
        from bot_bottle.suggest.runnable import needed_secrets
        bottle = mock.Mock()
        bottle.egress.routes = []
        bottle.git = [mock.Mock(Key=mock.Mock(forge_token_env=GITEA_SECRET))]
        self.assertEqual([], needed_secrets(bottle))

    def test_a_minter_that_cant_be_reached_is_said(self) -> None:
        from bot_bottle.control.hostctl.minter_link import MinterUnreachable
        self.patch("bot_bottle.control.hostctl.minter_link.request",
                   side_effect=MinterUnreachable("can't reach the account's minter"))
        with self.assertRaisesRegex(ManifestError, "forges are its account's minter's"):
            forge_minter.connections()


class Standalone(_Root):
    """A host whose account has no admin host keeps its own forges."""

    def test_it_isnt_the_minters(self) -> None:
        self.patch("bot_bottle.control.hostctl.minter_link.pinned", return_value="")
        self.assertFalse(forge_minter.active())
        self.assertFalse(forge_minter.holds(GITEA_SECRET))
        with mock.patch("bot_bottle.contrib.github.user_token.current_token",
                        return_value="own-gh") as renew:
            self.assertEqual("own-gh", forge_minter.forge_token("github", GH_SECRET, mock.Mock()))
        renew.assert_called_once()
        forge_minter.refuse_connecting()  # connecting is fine
