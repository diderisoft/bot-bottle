"""Unit: a credential's `source` is where it comes from, `host` (with a
`type`, and a login's `tool`) or `minter` (ADR 0025); old source names load,
with a warning, as their current form."""

from __future__ import annotations

import unittest
from typing import Any
from unittest import mock

from bot_bottle.manifest import credentials as mc
from bot_bottle.manifest.credentials import (
    ORIGIN_HOST, ORIGIN_MINTER, current_form, parse_credentials_block,
)
from bot_bottle.manifest.util import ManifestError


def _one(entry: dict[str, Any], *, project: bool = False) -> mc.ManifestCredential:
    return parse_credentials_block("b", {"c": entry}, project_bottle=project)["c"]


class CurrentForms(unittest.TestCase):
    def test_each_reads_as_its_provider_origin_and_kind(self) -> None:
        cases = [
            ({"source": "host", "type": "secret", "secret": "X"},
             ("secret", ORIGIN_HOST, "token", {"secret": "X"})),
            ({"source": "host", "type": "secret", "kind": "aws",
              "access_key_id": "K", "secret_access_key": "S"},
             ("secret", ORIGIN_HOST, "aws", {"access_key_id": "K", "secret_access_key": "S"})),
            ({"source": "host", "type": "login", "tool": "claude"},
             ("host_login", ORIGIN_HOST, "token", {"harness": "claude"})),
            ({"source": "host", "type": "login", "tool": "codex"},
             ("host_login", ORIGIN_HOST, "token", {"harness": "codex"})),
            ({"source": "host", "type": "login", "tool": "aws", "profile": "dev"},
             ("aws_profile", ORIGIN_HOST, "aws", {"profile": "dev"})),
            ({"source": "host", "type": "login", "tool": "aws"},
             ("aws_profile", ORIGIN_HOST, "aws", {"profile": "default"})),
            ({"source": "host", "type": "file", "kind": "ssh-key", "private_key_path": "~/.ssh/k"},
             ("file", ORIGIN_HOST, "ssh-key", {"private_key_path": "~/.ssh/k"})),
            ({"source": "minter", "credential": "fly"},
             ("minter", ORIGIN_MINTER, "token", {"credential": "fly", "project_bottle": False})),
        ]
        for entry, (source, origin, kind, settings) in cases:
            with self.subTest(entry=entry):
                c = _one(entry)
                self.assertEqual((source, origin, kind), (c.source, c.origin, c.kind))
                self.assertEqual({**settings, "kind": kind}, dict(c.settings))

    def test_what_it_refuses(self) -> None:
        cases = [
            ({"source": "host"}, "needs 'type'"),
            ({"source": "host", "type": "vault"}, "needs 'type'"),
            ({"source": "host", "type": "login"}, "needs 'tool'"),
            ({"source": "host", "type": "login", "tool": "gh"}, "needs 'tool'"),
            ({"source": "host", "type": "login", "tool": "claude", "profile": "x"},
             "'profile' is for tool aws"),
            ({"source": "host", "type": "login", "tool": "aws", "kind": "aws"},
             "kind follows from its tool"),
            ({"source": "host", "type": "secret", "tool": "claude", "secret": "X"},
             "'tool' is for type login"),
            ({"source": "minter"}, "needs 'credential"),
            ({"source": "minter", "credential": ""}, "must name a minter credential"),
            ({"source": "nowhere"}, "host .* or minter"),
            ({}, "'source' is required"),
        ]
        for entry, message in cases:
            with self.subTest(entry=entry), self.assertRaisesRegex(ManifestError, message):
                _one(entry)

    def test_a_project_bottle_keeps_to_its_own(self) -> None:
        _one({"source": "host", "type": "secret", "secret": "X"}, project=True)
        # The minter's policy decides for a minter credential, so the request says.
        self.assertIs(True, _one({"source": "minter", "credential": "fly"},
                                 project=True).settings["project_bottle"])
        for entry in ({"source": "host", "type": "login", "tool": "claude"},
                      {"source": "host", "type": "login", "tool": "aws"},
                      {"source": "host", "type": "file", "path": "~/t"}):
            with self.subTest(entry=entry), self.assertRaisesRegex(
                    ManifestError, "may not be used in a project bottle"):
                _one(entry, project=True)


class OldNames(unittest.TestCase):
    def setUp(self) -> None:
        mc._WARNED_OLD.clear()  # pylint: disable=protected-access

    def test_each_old_name_has_its_current_form(self) -> None:
        cases = [
            ({"source": "secret", "secret": "X"},
             {"source": "host", "type": "secret", "secret": "X"}),
            ({"source": "host_login", "harness": "claude"},
             {"source": "host", "type": "login", "tool": "claude"}),
            ({"source": "aws_profile", "profile": "dev"},
             {"source": "host", "type": "login", "tool": "aws", "profile": "dev"}),
            ({"source": "profile", "profile": "dev"},
             {"source": "host", "type": "login", "tool": "aws", "profile": "dev"}),
            ({"source": "file", "path": "~/t"}, {"source": "host", "type": "file", "path": "~/t"}),
            ({"source": "vault", "label": "fly"}, {"source": "minter", "credential": "fly"}),
            ({"source": "assume_role", "role_arn": "a"}, {"source": "aws_role", "role_arn": "a"}),
        ]
        for old, new in cases:
            with self.subTest(old=old):
                self.assertEqual(new, current_form(old))
                self.assertEqual(new, current_form(new))  # the current form stays

    def test_an_old_name_loads_as_its_current_form_and_says_so(self) -> None:
        with mock.patch("bot_bottle.lib.log.warn") as warn:
            old = _one({"source": "host_login", "harness": "codex"})
        self.assertEqual(_one({"source": "host", "type": "login", "tool": "codex"}), old)
        said = warn.call_args.args[0]
        self.assertIn("source 'host_login' is now 'source: host, type: login, tool: codex'", said)
        self.assertIn("bottles migrate b", said)

    def test_warned_once_per_credential(self) -> None:
        with mock.patch("bot_bottle.lib.log.warn") as warn:
            _one({"source": "secret", "secret": "X"})
            _one({"source": "secret", "secret": "X"})
        self.assertEqual(1, warn.call_count)


class StatusSaysWhereFrom(unittest.TestCase):
    def test_minter_or_host(self) -> None:
        from bot_bottle.control.hostctl.credential_renewer import CredentialRenewer
        from bot_bottle.credentials import KIND_TOKEN, LiveCredential
        renewer = CredentialRenewer(mock.Mock())
        live = LiveCredential(KIND_TOKEN, {"token": "t"}, None, "p")
        renewer.add("b1", "reg", "ev", [
            ("m", live, mock.Mock(source="minter"), {}, None, {}),  # type: ignore[list-item]
            ("h", live, mock.Mock(source="host_login"), {}, None, {}),  # type: ignore[list-item]
        ])
        self.assertEqual({"m": "minter", "h": "host"},
                         {s["label"]: s["source"] for s in renewer.status_for("b1")})


if __name__ == "__main__":
    unittest.main()
