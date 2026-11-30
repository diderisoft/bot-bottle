"""Unit: what the minter makes per bottle (minter_mint, ADR 0025): `mint:`
in the policy, AWS roles assumed with the minter's base keys, deploy keys
registered from the agent host's public half and revoked when the lease ends,
and the bottle's `kind` checked against what the minter makes."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any
from unittest import mock

from bot_bottle.contract import minter_link as link
from bot_bottle.minter import MinterError, MinterPolicy, MinterPolicyEntry, load_policy, \
    policy_report, save_policy
from bot_bottle.minter_service import MinterLeaseStore, MinterService
from tests.unit._tmp_case import TmpCase

ME = "a" * 64  # the admin host's own node
T0 = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
PUB = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIExample host"

_ROLE = MinterPolicyEntry(
    label="deploy-aws", source="", mint="aws_role", allow_hosts=["*"],
    settings={"role_arn": "arn:aws:iam::1:role/deploy", "access_key_id": "secret:AWS_ID",
              "secret_access_key": "secret:AWS_SECRET"})
_KEY = MinterPolicyEntry(
    label="repo-key", source="", mint="gitea_deploy_key", allow_hosts=["*"],
    settings={"repo": "o/r", "api_url": "https://gitea.test", "token": "secret:GITEA"})


class _Minter(TmpCase):
    def setUp(self) -> None:
        super().setUp()
        self.root = self.tmp_path / "bb"
        self.root.mkdir()
        secrets = self.root / "secrets"
        secrets.write_text("AWS_ID=AKIDBASE\nAWS_SECRET=base-secret\nGITEA=gitea-tok\n")
        secrets.chmod(0o600)
        self.patch("bot_bottle.paths.host_secrets_path", return_value=secrets)
        save_policy(MinterPolicy(credentials={"deploy-aws": _ROLE, "repo-key": _KEY}),
                    self.root)
        self.now = T0
        self.service = MinterService(MinterLeaseStore(self.tmp_path / "db" / "host.db"),
                                     self.root, now=lambda: self.now, own=ME)
        self.sts = self.enterContext(mock.patch("bot_bottle.aws_sts.assume_role", return_value={
            "access_key_id": "ASIATEMP", "secret_access_key": "temp-secret",
            "session_token": "temp-session", "expires_at": T0 + timedelta(hours=1)}))
        self.prov = mock.Mock()
        self.prov.register.return_value = "42"
        self.got_provisioner = self.enterContext(mock.patch(
            "bot_bottle.deploy_key_provisioner.get_provisioner", return_value=self.prov))

    def ask(self, **msg: Any) -> dict[str, Any]:
        return self.service.handle(ME, {"request_id": "r", **msg})

    def obtain(self, credential: str, **kw: Any) -> dict[str, Any]:
        return self.ask(type="obtain", credential=credential, bottle="b1", **kw)


class Policy(_Minter):
    def test_mint_reads_and_writes(self) -> None:
        self.assertEqual("aws_role", load_policy(self.root).credentials["deploy-aws"].mint)
        self.assertEqual("mint:gitea_deploy_key",
                         {e["label"]: e for e in policy_report(root=self.root)}
                         ["repo-key"]["source"])

    def test_source_or_mint_not_both_and_known(self) -> None:
        from bot_bottle.minter import _parse_policy  # pyright: ignore[reportPrivateUsage]
        for entry, says in (({"source": "secret:X", "mint": "aws_role"}, "not both"),
                            ({}, "not both"),
                            ({"mint": "gcp_role"}, "unknown mint")):
            with self.subTest(entry=entry), self.assertRaisesRegex(MinterError, says):
                _parse_policy({"credentials": {"x": entry}})


class AwsRole(_Minter):
    def test_assumed_with_the_minters_base_keys(self) -> None:
        reply = self.obtain("deploy-aws", kind="aws")
        self.assertEqual(("aws", "ASIATEMP", "aws_role:arn:aws:iam::1:role/deploy"),
                         (reply["kind"], reply["values"]["access_key_id"], reply["principal"]))
        self.assertEqual(("AKIDBASE", "base-secret", None), self.sts.call_args.args)
        self.assertEqual("deploy_aws", self.sts.call_args.kwargs["session_name"])

    def test_renewal_assumes_it_again(self) -> None:
        lease = self.obtain("deploy-aws")["lease"]
        self.ask(type="renew", lease=lease)
        self.assertEqual(2, self.sts.call_count)

    def test_expires_with_the_keys_when_they_end_first(self) -> None:
        self.sts.return_value = {**self.sts.return_value,
                                 "expires_at": T0 + timedelta(minutes=15)}
        self.assertEqual((T0 + timedelta(minutes=15)).isoformat(),
                         self.obtain("deploy-aws")["expires_at"])

    def test_sts_refusing_is_a_failure_said(self) -> None:
        self.sts.side_effect = ValueError("STS AssumeRole failed: AccessDenied")
        reply = self.obtain("deploy-aws")
        self.assertEqual(link.FAILED, reply["code"])
        self.assertIn("AccessDenied", reply["error"])


class DeployKey(_Minter):
    def test_the_agent_hosts_public_half_is_registered(self) -> None:
        reply = self.obtain("repo-key", kind="ssh-key", public_key=PUB)
        self.assertEqual(link.OBTAINED, reply["type"])
        self.assertEqual({"public_key": PUB}, reply["values"])  # never a private half
        self.prov.register.assert_called_once_with("o/r", "bot-bottle:b1:repo-key", PUB,
                                                   read_only=True)
        self.got_provisioner.assert_called_with("gitea", "gitea-tok", "https://gitea.test")

    def test_without_a_public_key_it_fails(self) -> None:
        self.assertEqual(link.FAILED, self.obtain("repo-key", kind="ssh-key")["code"])
        self.assertEqual(link.FAILED,
                         self.obtain("repo-key", public_key="-----BEGIN PRIVATE")["code"])

    def test_a_key_left_from_before_is_replaced(self) -> None:
        from bot_bottle.deploy_key_provisioner import DeployKeyCollisionError
        self.prov.register.side_effect = [DeployKeyCollisionError("taken"), "43"]
        self.prov.delete_titled.return_value = 1
        self.assertEqual(link.OBTAINED, self.obtain("repo-key", public_key=PUB)["type"])
        self.prov.delete_titled.assert_called_once_with("o/r", "bot-bottle:b1:repo-key")

    def test_renewal_keeps_the_key_and_retiring_revokes_it(self) -> None:
        lease = self.obtain("repo-key", public_key=PUB)["lease"]
        renewed = self.ask(type="renew", lease=lease)
        self.assertEqual((link.OBTAINED, {}), (renewed["type"], renewed["values"]))
        self.assertEqual(1, self.prov.register.call_count)
        self.ask(type="retire", lease=lease)
        self.prov.delete.assert_called_once_with("o/r", "42")

    def test_a_revoke_that_fails_is_tried_again_by_the_sweep(self) -> None:
        lease = self.obtain("repo-key", public_key=PUB)["lease"]
        self.prov.delete.side_effect = [RuntimeError("gitea down"), None]
        self.ask(type="retire", lease=lease)
        self.assertEqual(1, self.service.sweep())  # the second try revokes it
        self.assertEqual(2, self.prov.delete.call_count)
        self.assertEqual(0, self.service.sweep())

    def test_a_policy_that_drops_it_revokes_it(self) -> None:
        self.obtain("repo-key", public_key=PUB)
        save_policy(MinterPolicy(credentials={"deploy-aws": _ROLE}), self.root)
        self.assertEqual(1, self.service.sweep())
        self.prov.delete.assert_called_once_with("o/r", "42")


class Kinds(_Minter):
    def test_the_bottles_kind_must_be_what_the_minter_makes(self) -> None:
        reply = self.obtain("deploy-aws", kind="token")
        self.assertEqual(link.FAILED, reply["code"])
        self.assertIn("is a aws credential", reply["error"])
        self.sts.assert_not_called()


class OnTheAgentHost(_Minter):
    """`{source: minter, kind: ssh-key}`: the key pair is made on the agent
    host, its public half sent, its private half kept."""

    def setUp(self) -> None:
        super().setUp()
        self.patch("bot_bottle.admin_host.is_admin_host", return_value=True)
        self.patch("bot_bottle.control.hostctl.pairing.node_id", return_value=ME)
        self.patch("bot_bottle.minter_service.local_service", return_value=self.service)
        self.patch("bot_bottle.host_access.in_host_controller", return_value=True)
        self.patch("bot_bottle.deploy_key_provisioner.generate_keypair",
                   return_value=(b"PRIVATE KEY", PUB))

    def test_a_deploy_key(self) -> None:
        from bot_bottle.credentials import _MinterProvider  # pyright: ignore[reportPrivateUsage]
        from bot_bottle.secret_source import MappingSecrets
        provider, secrets = _MinterProvider(), MappingSecrets({})
        settings = {"credential": "repo-key", "kind": "ssh-key"}
        live = provider.obtain("key", "b1", settings, secrets)
        self.assertEqual({"private_key": "PRIVATE KEY", "public_key": PUB}, live.values)
        self.assertEqual(PUB, self.prov.register.call_args.args[2])
        again = provider.renew("key", "b1", live, settings, secrets)
        self.assertEqual(live.values, again.values)


class Deprecated(TmpCase):
    def test_made_on_the_host_warns_where_it_moves(self) -> None:
        from bot_bottle.manifest.credentials import ManifestCredential
        with mock.patch("bot_bottle.lib.log.warn") as warn:
            ManifestCredential.from_dict("key", "dep-bottle", {
                "source": "gitea_deploy_key", "repo": "o/r", "api_url": "https://g",
                "token": "secret:T"})
        said = warn.call_args.args[0]
        self.assertIn("deprecated", said)
        self.assertIn("mint: gitea_deploy_key", said)
        self.assertIn("kind: ssh-key", said)
