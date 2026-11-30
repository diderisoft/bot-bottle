"""Tests for bot_bottle/minter.py (PRD 0135 chunk 2)."""

from __future__ import annotations

import unittest
from pathlib import Path

from tests.unit._tmp_case import TmpCase

# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _root(tmp_path: Path) -> Path:
    r = tmp_path / "bb"
    r.mkdir()
    return r


def _policy_path(root: Path) -> Path:
    return root / "minter.yml"


# ---------------------------------------------------------------------------
# load_policy — empty / missing
# ---------------------------------------------------------------------------


class TestLoadPolicyEmpty(TmpCase):
    def test_missing_file_returns_empty_policy(self) -> None:
        tmp_path = self.tmp_path
        from bot_bottle.minter import load_policy
        policy = load_policy(_root(tmp_path))
        assert policy.credentials == {}

    def test_empty_yaml_returns_empty_policy(self) -> None:
        tmp_path = self.tmp_path
        from bot_bottle.minter import load_policy
        root = _root(tmp_path)
        _policy_path(root).write_text("", encoding="utf-8")
        policy = load_policy(root)
        assert policy.credentials == {}


# ---------------------------------------------------------------------------
# save_policy / load_policy roundtrip
# ---------------------------------------------------------------------------


class TestSaveLoadRoundtrip(TmpCase):
    def test_roundtrip_single_entry(self) -> None:
        tmp_path = self.tmp_path
        from bot_bottle.minter import MinterPolicy, MinterPolicyEntry, load_policy, save_policy
        root = _root(tmp_path)
        entry = MinterPolicyEntry(
            label="fly-token",
            source="vault:fly-token",
            allow_hosts=["*"],
            agent_can_read=False,
            why="FlyIO deploy",
        )
        policy = MinterPolicy(credentials={"fly-token": entry})
        save_policy(policy, root)
        back = load_policy(root)
        assert "fly-token" in back.credentials
        e = back.credentials["fly-token"]
        assert e.source == "vault:fly-token"
        assert e.allow_hosts == ["*"]
        assert e.agent_can_read is False
        assert e.why == "FlyIO deploy"

    def test_roundtrip_multiple_entries(self) -> None:
        tmp_path = self.tmp_path
        from bot_bottle.minter import MinterPolicy, MinterPolicyEntry, load_policy, save_policy
        root = _root(tmp_path)
        policy = MinterPolicy(credentials={
            "tok-a": MinterPolicyEntry(label="tok-a", source="vault:a", allow_hosts=["h1"]),
            "tok-b": MinterPolicyEntry(label="tok-b", source="secret:B", allow_hosts=["h2", "h3"]),
        })
        save_policy(policy, root)
        back = load_policy(root)
        assert set(back.credentials) == {"tok-a", "tok-b"}
        assert back.credentials["tok-b"].allow_hosts == ["h2", "h3"]

    def test_policy_file_is_0600(self) -> None:
        tmp_path = self.tmp_path
        import stat
        from bot_bottle.minter import MinterPolicy, save_policy
        root = _root(tmp_path)
        save_policy(MinterPolicy(), root)
        mode = stat.S_IMODE(_policy_path(root).stat().st_mode)
        assert mode == 0o600

    def test_roundtrip_with_settings(self) -> None:
        tmp_path = self.tmp_path
        from bot_bottle.minter import MinterPolicy, MinterPolicyEntry, load_policy, save_policy
        root = _root(tmp_path)
        entry = MinterPolicyEntry(
            label="aws-cred",
            source="vault:aws-key",
            settings={"kind": "aws", "region": "eu-west-1"},
            allow_hosts=["*"],
        )
        save_policy(MinterPolicy(credentials={"aws-cred": entry}), root)
        back = load_policy(root)
        assert back.credentials["aws-cred"].settings == {"kind": "aws", "region": "eu-west-1"}


# ---------------------------------------------------------------------------
# _parse_policy error cases
# ---------------------------------------------------------------------------


class TestParseErrors(TmpCase):
    def test_bad_label_raises(self) -> None:
        tmp_path = self.tmp_path
        from bot_bottle.minter import MinterError, load_policy
        root = _root(tmp_path)
        _policy_path(root).write_text(
            "credentials:\n  BAD_LABEL:\n    source: vault:x\n    allow_hosts: ['*']\n",
            encoding="utf-8")
        with self.assertRaisesRegex(MinterError, "label"):
            load_policy(root)

    def test_missing_source_raises(self) -> None:
        tmp_path = self.tmp_path
        from bot_bottle.minter import MinterError, load_policy
        root = _root(tmp_path)
        _policy_path(root).write_text(
            "credentials:\n  tok:\n    allow_hosts: ['*']\n",
            encoding="utf-8")
        with self.assertRaisesRegex(MinterError, "source"):
            load_policy(root)

    def test_credentials_not_mapping_raises(self) -> None:
        tmp_path = self.tmp_path
        from bot_bottle.minter import MinterError, load_policy
        root = _root(tmp_path)
        _policy_path(root).write_text(
            "credentials: hello\n",
            encoding="utf-8")
        with self.assertRaisesRegex(MinterError, "mapping"):
            load_policy(root)


# ---------------------------------------------------------------------------
# add_entry / delete_entry
# ---------------------------------------------------------------------------


class TestAddDeleteEntry(TmpCase):
    def test_add_entry(self) -> None:
        tmp_path = self.tmp_path
        from bot_bottle.minter import add_entry, load_policy
        root = _root(tmp_path)
        add_entry("tok", "vault:tok", allow_hosts=["*"], root=root)
        policy = load_policy(root)
        assert "tok" in policy.credentials
        assert policy.credentials["tok"].source == "vault:tok"

    def test_add_duplicate_raises(self) -> None:
        tmp_path = self.tmp_path
        from bot_bottle.minter import MinterError, add_entry
        root = _root(tmp_path)
        add_entry("tok", "vault:tok", allow_hosts=["*"], root=root)
        with self.assertRaisesRegex(MinterError, "already in policy"):
            add_entry("tok", "vault:tok2", allow_hosts=["*"], root=root)

    def test_add_duplicate_with_overwrite(self) -> None:
        tmp_path = self.tmp_path
        from bot_bottle.minter import add_entry, load_policy
        root = _root(tmp_path)
        add_entry("tok", "vault:old", allow_hosts=["*"], root=root)
        add_entry("tok", "vault:new", allow_hosts=["*"], root=root, overwrite=True)
        policy = load_policy(root)
        assert policy.credentials["tok"].source == "vault:new"

    def test_add_bad_label_raises(self) -> None:
        tmp_path = self.tmp_path
        from bot_bottle.minter import MinterError, add_entry
        root = _root(tmp_path)
        with self.assertRaisesRegex(MinterError, "label must be"):
            add_entry("BAD_LABEL", "vault:x", root=root)

    def test_delete_entry(self) -> None:
        tmp_path = self.tmp_path
        from bot_bottle.minter import add_entry, delete_entry, load_policy
        root = _root(tmp_path)
        add_entry("tok", "vault:tok", root=root)
        delete_entry("tok", root=root)
        policy = load_policy(root)
        assert "tok" not in policy.credentials

    def test_delete_missing_raises(self) -> None:
        tmp_path = self.tmp_path
        from bot_bottle.minter import MinterError, delete_entry
        root = _root(tmp_path)
        with self.assertRaisesRegex(MinterError, "not found"):
            delete_entry("missing", root=root)


# ---------------------------------------------------------------------------
# resolve_source
# ---------------------------------------------------------------------------


class TestResolveSource(TmpCase):
    def test_unknown_scheme_raises(self) -> None:
        tmp_path = self.tmp_path
        from bot_bottle.minter import MinterError, resolve_source
        root = _root(tmp_path)
        with self.assertRaisesRegex(MinterError, "unknown scheme"):
            resolve_source("env:FOO", {}, root)

    def test_vault_empty_label_raises(self) -> None:
        tmp_path = self.tmp_path
        from bot_bottle.minter import MinterError, resolve_source
        root = _root(tmp_path)
        with self.assertRaisesRegex(MinterError, "vault label must not be empty"):
            resolve_source("vault:", {}, root)

    def test_secret_empty_name_raises(self) -> None:
        tmp_path = self.tmp_path
        from bot_bottle.minter import MinterError, resolve_source
        root = _root(tmp_path)
        with self.assertRaisesRegex(MinterError, "secret name must not be empty"):
            resolve_source("secret:", {}, root)

    def test_secret_source_reads_secrets_file(self) -> None:
        tmp_path = self.tmp_path
        from bot_bottle.minter import resolve_source
        root = _root(tmp_path)
        secrets_file = root / "secrets"
        secrets_file.write_text("MY_TOK=abc123\n", encoding="utf-8")
        secrets_file.chmod(0o600)
        self.patch("bot_bottle.paths.host_secrets_path", return_value=secrets_file)
        self.assertEqual("abc123", resolve_source("secret:MY_TOK", {}, root))

    def test_secret_source_missing_raises(self) -> None:
        tmp_path = self.tmp_path
        from bot_bottle.minter import MinterError, resolve_source
        root = _root(tmp_path)
        secrets_file = root / "secrets"
        secrets_file.write_text("OTHER=val\n", encoding="utf-8")
        secrets_file.chmod(0o600)
        # Patch the host_secrets_path to our file.
        self.patch("bot_bottle.paths.host_secrets_path", lambda: secrets_file)
        with self.assertRaisesRegex(MinterError, "not found"):
            resolve_source("secret:MISSING", {}, root)


# ---------------------------------------------------------------------------
# host_allowed: `*` is the minter's hosts, never any node
# ---------------------------------------------------------------------------

_OWN, _NAMED, _STRANGER = "a" * 64, "b" * 64, "c" * 64


class TestHostAllowed(TmpCase):
    def _check(self, allow_hosts: list[str], node: str) -> bool:
        from bot_bottle.minter import MinterPolicy, MinterPolicyEntry, host_allowed
        entry = MinterPolicyEntry(label="tok", source="vault:tok", allow_hosts=allow_hosts)
        policy = MinterPolicy(credentials={"tok": entry}, hosts={"delos": _NAMED})
        return host_allowed(entry, node, policy, own=_OWN)

    def test_wildcard_is_this_host_and_the_named_ones(self) -> None:
        assert self._check(["*"], _OWN) is True
        assert self._check(["*"], _NAMED) is True
        assert self._check(["*"], _STRANGER) is False
        assert self._check(["*"], "") is False

    def test_by_name_or_node_id(self) -> None:
        assert self._check(["delos"], _NAMED) is True
        assert self._check(["delos"], _OWN) is False
        assert self._check([_STRANGER], _STRANGER) is True  # named outright

    def test_empty_allow_blocks_all(self) -> None:
        assert self._check([], _OWN) is False

    def test_hosts_read_write_and_are_checked(self) -> None:
        from bot_bottle.minter import MinterError, load_policy, remove_host, set_host, add_entry
        root = self.tmp_path
        set_host("delos", _NAMED, root)
        self.assertEqual({"delos": _NAMED}, load_policy(root).hosts)
        with self.assertRaisesRegex(MinterError, "isn't an iroh node id"):
            set_host("bad", "not-a-node", root)
        add_entry("tok", "vault:tok", allow_hosts=["delos"], root=root)
        with self.assertRaisesRegex(MinterError, "take it out of those first"):
            remove_host("delos", root)
        with self.assertRaisesRegex(MinterError, "no host named"):
            remove_host("nope", root)


# ---------------------------------------------------------------------------
# issue_credential
# ---------------------------------------------------------------------------


class TestIssueCredential(TmpCase):
    def test_says_whether_the_agent_may_read_it(self) -> None:
        from bot_bottle.minter import (MinterPolicy, MinterPolicyEntry, issue_credential,
                                       save_policy)
        root = self.tmp_path / "bb"
        root.mkdir()
        (root / "secrets").write_text("A=1\nB=2\n", encoding="utf-8")
        (root / "secrets").chmod(0o600)
        self.patch("bot_bottle.paths.host_secrets_path", return_value=root / "secrets")
        save_policy(MinterPolicy(credentials={
            "a": MinterPolicyEntry(label="a", source="secret:A", allow_hosts=["*"]),
            "b": MinterPolicyEntry(label="b", source="secret:B", allow_hosts=["*"],
                                   agent_can_read=True),
        }), root)
        self.assertFalse(issue_credential("a", "node", root, own="node").readable)
        self.assertTrue(issue_credential("b", "node", root, own="node").readable)

    def test_missing_label_raises(self) -> None:
        tmp_path = self.tmp_path
        from bot_bottle.minter import MinterError, issue_credential
        root = _root(tmp_path)
        with self.assertRaisesRegex(MinterError, "not in the minter policy"):
            issue_credential("missing", "some-host", root)

    def test_unauthorized_host_raises(self) -> None:
        tmp_path = self.tmp_path
        from bot_bottle.minter import MinterNotAuthorized, add_entry, issue_credential
        root = _root(tmp_path)
        add_entry("tok", "vault:tok", allow_hosts=["allowed-host"], root=root)
        with self.assertRaisesRegex(MinterNotAuthorized, "not authorised"):
            issue_credential("tok", "other-host", root)

    def test_policy_report_no_values(self) -> None:
        from bot_bottle.minter import MinterPolicy, MinterPolicyEntry, policy_report
        policy = MinterPolicy(credentials={
            "b-tok": MinterPolicyEntry(label="b-tok", source="vault:b", allow_hosts=["*"]),
            "a-tok": MinterPolicyEntry(label="a-tok", source="secret:A", allow_hosts=[]),
        })
        report = policy_report(policy)
        # Sorted by label.
        assert [r["label"] for r in report] == ["a-tok", "b-tok"]
        # No 'value' key in any entry.
        for r in report:
            assert "value" not in r
            assert "token" not in r
        assert report[1]["source"] == "vault:b"
        assert report[1]["allow_hosts"] == ["*"]


# ---------------------------------------------------------------------------
# to_dict
# ---------------------------------------------------------------------------


class TestToDict(TmpCase):
    def test_policy_entry_to_dict(self) -> None:
        from bot_bottle.minter import MinterPolicyEntry
        entry = MinterPolicyEntry(
            label="tok", source="vault:tok",
            allow_hosts=["*"], agent_can_read=True, why="reason")
        d = entry.to_dict()
        assert d["source"] == "vault:tok"
        assert d["allow_hosts"] == ["*"]
        assert d["agent_can_read"] is True
        assert d["why"] == "reason"
        assert "label" not in d  # label is the dict key, not inside

    def test_policy_to_dict_has_credentials_key(self) -> None:
        from bot_bottle.minter import MinterPolicy, MinterPolicyEntry
        policy = MinterPolicy(credentials={
            "tok": MinterPolicyEntry(label="tok", source="vault:tok", allow_hosts=["*"])
        })
        d = policy.to_dict()
        assert "credentials" in d
        assert "tok" in d["credentials"]


if __name__ == "__main__":
    unittest.main()
