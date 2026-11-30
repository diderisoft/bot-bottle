"""Unit: the console's changes to the minter (ADR 0025): a vault value sealed
in the browser opens only on the admin host, for its label; each change is
checked before a passkey is asked for, and made once, for the session its
challenge was issued to, after the signature checks."""

from __future__ import annotations

import asyncio
import base64
import json
from types import SimpleNamespace
from typing import Any
from unittest import mock

from bot_bottle import admin_host
from bot_bottle.control.hostctl import minter_edit
from bot_bottle.control.hostctl.minter_edit import EditError, MinterEdits, check
from bot_bottle.minter import load_policy
from bot_bottle.vault_seal import SealError, open_sealed, seal
from tests.unit._tmp_case import TmpCase

NODE = "b" * 64


def _assertion(nonce: str) -> dict[str, object]:
    client = base64.urlsafe_b64encode(json.dumps({"challenge": nonce}).encode()).decode()
    return {"id": "cred-1", "response": {"clientDataJSON": client.rstrip("=")}}


class _Admin(TmpCase):
    def setUp(self) -> None:
        super().setUp()
        self.root = self.tmp_path / "bb"
        self.root.mkdir()
        self.patch("bot_bottle.paths.bot_bottle_root", return_value=self.root)
        admin_host.generate_age_key(self.root)
        self.public = bytes.fromhex(admin_host.age_public_key(self.root))
        self.private = admin_host._read_private_key(self.root)  # pylint: disable=protected-access


class Sealing(_Admin):
    def test_opens_for_its_label_only(self) -> None:
        sealed = seal("hunter2", "fly", self.public)
        self.assertNotIn("hunter2", sealed)
        self.assertEqual("hunter2", open_sealed(sealed, "fly", self.private))
        with self.assertRaisesRegex(SealError, "this label"):
            open_sealed(sealed, "other", self.private)

    def test_another_hosts_or_garbage_doesnt_open(self) -> None:
        other = self.tmp_path / "other"
        other.mkdir()
        admin_host.generate_age_key(other)
        sealed = seal("v", "fly", bytes.fromhex(admin_host.age_public_key(other)))
        with self.assertRaises(SealError):
            open_sealed(sealed, "fly", self.private)
        for bad in ("", "!!!", "QUJD", "A" * 70_000):
            with self.subTest(bad=bad[:8]), self.assertRaises(SealError):
                open_sealed(bad, "fly", self.private)


class Checking(_Admin):
    def test_each_change_is_checked_first(self) -> None:
        for change, says in (
                ("nope", "not a change"), ({"op": "drop_table"}, "not a change the minter takes"),
                ({"op": "set_credential", "label": "fly"}, "needs an entry"),
                ({"op": "set_credential", "label": "fly", "entry": {"source": "secret:X",
                                                                     "mint": "aws_role"}},
                 "not both"),
                ({"op": "set_host", "name": "delos", "node_id": "short"}, "node id"),
                ({"op": "vault_set", "label": "fly"}, "needs 'sealed'"),
                ({"op": "remove_host", "name": "nobody"}, "no host named")):
            with self.subTest(change=change), self.assertRaisesRegex(EditError, says):
                check(change, self.root)

    def test_each_change_is_made(self) -> None:
        for change in (
                {"op": "set_host", "name": "delos", "node_id": NODE},
                {"op": "set_credential", "label": "fly", "entry": {
                    "source": "vault:fly", "allow_hosts": ["delos"], "project_bottles": True}},
                {"op": "vault_set", "label": "fly", "sealed": seal("v1", "fly", self.public)},
                {"op": "vault_set", "label": "fly", "sealed": seal("v2", "fly", self.public)}):
            minter_edit.make(check(change, self.root), self.root)
        policy = load_policy(self.root)
        self.assertEqual(({"delos": NODE}, ["delos"], True),
                         (policy.hosts, policy.credentials["fly"].allow_hosts,
                          policy.credentials["fly"].project_bottles))
        self.assertEqual("v2", admin_host.vault_get("fly", self.root))  # rotated
        for change in ({"op": "remove_credential", "label": "fly"},
                       {"op": "remove_host", "name": "delos"},
                       {"op": "vault_delete", "label": "fly"}):
            minter_edit.make(check(change, self.root), self.root)
        self.assertEqual(({}, {}, []), (load_policy(self.root).credentials,
                                        load_policy(self.root).hosts,
                                        admin_host.vault_list(self.root)))

    def test_a_value_sealed_for_another_label_isnt_stored(self) -> None:
        with self.assertRaisesRegex(EditError, "this label"):
            minter_edit.make({"op": "vault_set", "label": "gh",
                              "sealed": seal("v", "fly", self.public)}, self.root)


class Signing(_Admin):
    def setUp(self) -> None:
        super().setUp()
        self.patch("bot_bottle.control.hostctl.audit_trust.load", return_value=SimpleNamespace(
            passkeys=[SimpleNamespace(id="cred-1")], rp_id="bot-bottle.app"))
        self.verify = self.enterContext(mock.patch(
            "bot_bottle.control.hostctl.minter_edit.verify_passkey", return_value="cred-1"))
        self.now = 0.0
        self.journal = mock.Mock()
        self.edits = MinterEdits(root=self.root, clock=lambda: self.now,
                                 audit=lambda: self.journal)
        self.change = {"op": "set_host", "name": "delos", "node_id": NODE}

    def test_a_signed_change_is_made_once(self) -> None:
        issued = self.edits.challenge("s1", self.change)
        self.assertEqual(["cred-1"], issued["credential_ids"])
        self.assertEqual({"op": "set_host"}, self.edits.change("s1", _assertion(
            str(issued["challenge"]))))
        self.assertEqual({"delos": NODE}, load_policy(self.root).hosts)
        self.assertTrue(self.verify.call_args.kwargs["require_uv"])
        self.journal.minter_change.assert_called_once_with(
            op="set_host", what="delos", credential_id="cred-1")
        with self.assertRaisesRegex(EditError, "expired or was used"):
            self.edits.change("s1", _assertion(str(issued["challenge"])))

    def test_only_for_its_session_and_in_time(self) -> None:
        issued = self.edits.challenge("s1", self.change)
        with self.assertRaisesRegex(EditError, "another session"):
            self.edits.change("s2", _assertion(str(issued["challenge"])))
        issued = self.edits.challenge("s1", self.change)
        self.now += minter_edit.CHALLENGE_SECONDS + 1
        with self.assertRaisesRegex(EditError, "expired"):
            self.edits.change("s1", _assertion(str(issued["challenge"])))
        self.assertEqual({}, load_policy(self.root).hosts)

    def test_a_bad_signature_changes_nothing(self) -> None:
        from bot_bottle.control.hostctl.audit_unlock import UnlockError
        self.verify.side_effect = UnlockError("that passkey isn't trusted by this host")
        issued = self.edits.challenge("s1", self.change)
        with self.assertRaisesRegex(EditError, "isn't trusted"):
            self.edits.change("s1", _assertion(str(issued["challenge"])))
        self.assertEqual({}, load_policy(self.root).hosts)

    def test_refused_off_the_admin_host_or_without_a_passkey(self) -> None:
        with mock.patch("bot_bottle.admin_host.is_admin_host", return_value=False), \
                self.assertRaisesRegex(EditError, "isn't the admin host"):
            self.edits.challenge("s1", self.change)
        with mock.patch("bot_bottle.control.hostctl.audit_trust.load",
                        return_value=SimpleNamespace(passkeys=[], rp_id="x")), \
                self.assertRaisesRegex(EditError, "trusts no passkey"):
            self.edits.challenge("s1", self.change)

    def test_through_the_admin_link_which_reports_again(self) -> None:
        from bot_bottle.control.hostctl.admin_service import AdminLink
        sent: list[dict[str, Any]] = []

        async def send(msg: dict[str, Any]) -> None:
            sent.append(msg)

        async def scene() -> None:
            link = AdminLink(send, root=self.root)
            link.edits = self.edits
            await link.handle({"type": "minter_change_challenge", "request_id": 1,
                               "session": "s1", "change": self.change})
            await link.handle({"type": "minter_change", "request_id": 2, "session": "s1",
                               "assertion": _assertion(str(sent[0]["challenge"]))})
            await link.handle({"type": "minter_change", "request_id": 3, "session": "s1"})

        asyncio.run(scene())
        self.assertEqual(["minter_change_challenge", "minter_changed", "minter_policy_report",
                          "minter_changed"], [m["type"] for m in sent])
        self.assertEqual([{"name": "delos", "node_id": NODE}], sent[2]["hosts"])
        self.assertEqual("no passkey assertion", sent[3]["error"])
