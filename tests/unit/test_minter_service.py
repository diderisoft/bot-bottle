"""Unit: the minter's requests (minter_service, ADR 0025): issuing as leases,
the policy checked on every request, renewal, retirement, the sweep, and the
per-host rate limits."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from bot_bottle.contract import minter_link as link
from bot_bottle.minter import MinterPolicy, MinterPolicyEntry, save_policy
from bot_bottle.minter_service import MinterLeaseStore, MinterService
from tests.unit._tmp_case import TmpCase

# The admin host's own node, another of the account's hosts, and a node
# anyone could run.
ME, OTHER, STRANGER = "a" * 64, "b" * 64, "c" * 64
T0 = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)


class _Minter(TmpCase):
    def setUp(self) -> None:
        super().setUp()
        self.root = self.tmp_path / "bb"
        self.root.mkdir()
        self.secrets = self.root / "secrets"
        self.secrets.write_text("FLY=fly-1\nGH=gh-1\n")
        self.secrets.chmod(0o600)
        self.patch("bot_bottle.paths.host_secrets_path", return_value=self.secrets)
        self.policy({"fly": MinterPolicyEntry(label="fly", source="secret:FLY",
                                              allow_hosts=[ME]),
                     "gh": MinterPolicyEntry(label="gh", source="secret:GH",
                                             allow_hosts=["*"], project_bottles=True)})
        self.now = T0
        self.ticks = 0.0
        self.events: list[tuple[str, dict[str, Any]]] = []
        self.service = MinterService(
            MinterLeaseStore(self.tmp_path / "db" / "host.db"), self.root,
            now=lambda: self.now, monotonic=lambda: self.ticks,
            audit=self.record, own=ME)

    def record(self, event: str, **fields: Any) -> None:
        self.events.append((event, fields))

    def policy(self, entries: dict[str, MinterPolicyEntry]) -> None:
        save_policy(MinterPolicy(credentials=entries, hosts={"other": OTHER}), self.root)

    def ask(self, node: str, **msg: Any) -> dict[str, Any]:
        return self.service.handle(node, {"request_id": "r", **msg})

    def obtain(self, credential: str = "fly", node: str = ME, **kw: Any) -> dict[str, Any]:
        return self.ask(node, type="obtain", credential=credential, bottle="b1", **kw)


class Obtain(_Minter):
    def test_a_credential_is_issued_on_a_lease(self) -> None:
        reply = self.obtain()
        self.assertEqual((link.OBTAINED, "r", {"token": "fly-1"}, "minter:fly"),
                         (reply["type"], reply["request_id"], reply["values"],
                          reply["principal"]))
        self.assertEqual((T0 + timedelta(seconds=link.LEASE_SECONDS)).isoformat(),
                         reply["expires_at"])
        self.assertEqual("issued", self.events[-1][0].split(".")[1])

    def test_a_host_the_policy_doesnt_name_is_denied(self) -> None:
        reply = self.obtain(node=OTHER)
        self.assertEqual((link.MINTER_ERROR, link.DENIED), (reply["type"], reply["code"]))

    def test_a_project_bottle_only_where_the_policy_says(self) -> None:
        self.assertEqual(link.DENIED, self.obtain(project_bottle=True)["code"])
        self.assertEqual(link.OBTAINED, self.obtain("gh", project_bottle=True)["type"])

    def test_no_such_credential(self) -> None:
        self.assertEqual(link.UNKNOWN, self.obtain("nope")["code"])

    def test_a_request_it_doesnt_know(self) -> None:
        self.assertEqual(link.BAD_REQUEST, self.ask(ME, type="mint")["code"])
        self.assertEqual(link.BAD_REQUEST, self.ask(ME, type="obtain")["code"])


class Hosts(_Minter):
    def test_a_node_the_minter_doesnt_know_is_turned_away(self) -> None:
        # `*` is the account's hosts, not any iroh node that dials in.
        reply = self.obtain("gh", node=STRANGER)
        self.assertEqual(link.DENIED, reply["code"])
        self.assertIn(f"minter host add <name> {STRANGER}", reply["error"])
        self.assertEqual("minter.unknown_host", self.events[-1][0])

    def test_star_is_this_host_and_the_named_ones(self) -> None:
        for node in (ME, OTHER):
            self.assertEqual(link.OBTAINED, self.obtain("gh", node=node)["type"])

    def test_a_host_by_name(self) -> None:
        self.policy({"fly": MinterPolicyEntry(label="fly", source="secret:FLY",
                                              allow_hosts=["other"])})
        self.assertEqual(link.OBTAINED, self.obtain(node=OTHER)["type"])
        self.assertEqual(link.DENIED, self.obtain(node=ME)["code"])


class RenewAndRetire(_Minter):
    def test_renewing_issues_it_again_and_extends_the_lease(self) -> None:
        lease = self.obtain()["lease"]
        self.secrets.write_text("FLY=fly-2\nGH=gh-1\n")  # rotated meanwhile
        self.now = T0 + timedelta(minutes=20)
        reply = self.ask(ME, type="renew", lease=lease)
        self.assertEqual(({"token": "fly-2"}, lease), (reply["values"], reply["lease"]))
        self.assertEqual((self.now + timedelta(seconds=link.LEASE_SECONDS)).isoformat(),
                         reply["expires_at"])

    def test_a_policy_change_stops_renewal_and_ends_the_lease(self) -> None:
        lease = self.obtain()["lease"]
        self.policy({"fly": MinterPolicyEntry(label="fly", source="secret:FLY",
                                              allow_hosts=[OTHER])})
        self.assertEqual(link.DENIED, self.ask(ME, type="renew", lease=lease)["code"])
        self.assertEqual(link.UNKNOWN, self.ask(ME, type="renew", lease=lease)["code"])

    def test_a_lease_that_ran_out_isnt_renewed(self) -> None:
        lease = self.obtain()["lease"]
        self.now = T0 + timedelta(seconds=link.LEASE_SECONDS + 1)
        self.assertEqual(link.UNKNOWN, self.ask(ME, type="renew", lease=lease)["code"])

    def test_only_the_host_holding_a_lease_can_use_it(self) -> None:
        lease = self.obtain("gh")["lease"]
        self.assertEqual(link.UNKNOWN, self.ask(OTHER, type="renew", lease=lease)["code"])
        self.ask(OTHER, type="retire", lease=lease)
        self.assertEqual(link.OBTAINED, self.ask(ME, type="renew", lease=lease)["type"])

    def test_retiring_ends_it_and_again_is_harmless(self) -> None:
        lease = self.obtain()["lease"]
        self.assertEqual(link.RETIRED, self.ask(ME, type="retire", lease=lease)["type"])
        self.assertEqual(link.RETIRED, self.ask(ME, type="retire", lease=lease)["type"])
        self.assertEqual(link.UNKNOWN, self.ask(ME, type="renew", lease=lease)["code"])


class Sweep(_Minter):
    def test_retires_what_ran_out_and_what_the_policy_dropped(self) -> None:
        old = self.obtain()["lease"]
        self.now = T0 + timedelta(minutes=20)
        kept = self.obtain("gh")["lease"]
        dropped = self.obtain("gh", project_bottle=True)["lease"]
        self.policy({"fly": MinterPolicyEntry(label="fly", source="secret:FLY", allow_hosts=[ME]),
                     "gh": MinterPolicyEntry(label="gh", source="secret:GH", allow_hosts=["*"])})
        self.now = T0 + timedelta(seconds=link.LEASE_SECONDS + 1)
        self.assertEqual(2, self.service.sweep())
        self.assertEqual(link.OBTAINED, self.ask(ME, type="renew", lease=kept)["type"])
        for gone in (old, dropped):
            self.assertEqual(link.UNKNOWN, self.ask(ME, type="renew", lease=gone)["code"])


class RateLimits(_Minter):
    def test_a_burst_then_a_minutes_rate(self) -> None:
        for _ in range(link.REQUEST_BURST):
            self.assertEqual(link.OBTAINED, self.obtain("gh")["type"])
        reply = self.obtain("gh")
        self.assertEqual(link.RATE_LIMITED, reply["code"])
        self.assertGreater(reply["retry_after"], 0)
        self.ticks += 60.0 / link.REQUESTS_PER_MINUTE  # one more allowed a second later
        self.assertEqual(link.OBTAINED, self.obtain("gh")["type"])

    def test_failures_have_their_own_limit(self) -> None:
        for _ in range(link.FAILURES_PER_MINUTE):
            self.assertEqual(link.DENIED, self.obtain(node=OTHER)["code"])
        self.assertEqual(link.RATE_LIMITED, self.obtain("gh", node=OTHER)["code"])
        self.assertEqual(link.OBTAINED, self.obtain("gh")["type"])  # another host isn't held

    def test_a_host_holds_at_most_so_many_leases(self) -> None:
        self.patch("bot_bottle.contract.minter_link.MAX_LIVE_LEASES", 2)
        self.obtain("gh")
        self.ticks += 10
        self.obtain("gh")
        self.ticks += 10
        self.assertEqual(link.RATE_LIMITED, self.obtain("gh")["code"])


class TheProvider(_Minter):
    """`source: minter` on the admin host, through the service."""

    def setUp(self) -> None:
        super().setUp()
        self.patch("bot_bottle.admin_host.is_admin_host", return_value=True)
        self.patch("bot_bottle.control.hostctl.pairing.node_id", return_value=ME)
        self.patch("bot_bottle.minter_service.local_service", return_value=self.service)
        self.patch("bot_bottle.host_access.in_host_controller", return_value=True)

    def test_obtain_renew_retire(self) -> None:
        from bot_bottle.credentials import _MinterProvider  # pyright: ignore[reportPrivateUsage]
        from bot_bottle.secret_source import MappingSecrets
        provider, secrets = _MinterProvider(), MappingSecrets({})
        live = provider.obtain("fly", "b1", {"credential": "fly"}, secrets)
        self.assertEqual("fly-1", live.values["token"])
        self.assertEqual(T0 + timedelta(seconds=link.LEASE_SECONDS), live.expires_at)
        self.now = T0 + timedelta(seconds=link.LEASE_SECONDS + 5)  # ran out: obtained anew
        again = provider.renew("fly", "b1", live, {"credential": "fly"}, secrets)
        self.assertNotEqual(live.retire_data["lease"], again.retire_data["lease"])
        provider.retire("fly", "b1", again)
        self.assertEqual(link.UNKNOWN,
                         self.ask(ME, type="renew", lease=again.retire_data["lease"])["code"])

    def test_a_refusal_fails_the_launch_saying_why(self) -> None:
        from bot_bottle.credentials import _MinterProvider  # pyright: ignore[reportPrivateUsage]
        from bot_bottle.secret_source import MappingSecrets
        with self.assertRaisesRegex(ValueError, "isn't for project bottles"):
            _MinterProvider().obtain("fly", "b1", {"credential": "fly", "project_bottle": True},
                                     MappingSecrets({}))
