"""bot-bottle minter: the account's minter (ADR 0025).

On any host:
  minter                     this host's node id, and which node it trusts as
                             the minter (or that this is the admin host)
  minter trust <node-id>     trust another node as the minter (after the
                             console names a new admin host)

On the admin host, the minter's policy (`~/.bot-bottle/minter.yml`):
  minter list                its credentials and hosts
  minter add <label> (--source vault:L|secret:N | --mint aws_role|gitea_deploy_key)
             [--set KEY=VALUE]... [--allow HOST]... [--project-bottles]
             [--agent-can-read] [--why TEXT]
  minter edit <label> [the same options; --allow replaces the list]
             [--no-project-bottles] [--no-agent-can-read] [--unset KEY]...
  minter remove <label>
  minter host add <name> <node-id>    name one of the account's hosts
  minter host remove <name>

A host is named by its node id, which `bot-bottle minter` prints on it. A
credential's `--allow` takes host names, node ids, or `*` for this host and
every named one. Values never go on the command line: store them with
`bot-bottle vault add` and point at them (`--source vault:<label>`).
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

_MINT_HELP = "aws_role or gitea_deploy_key: made per bottle"


def _root() -> Path:
    from ...paths import bot_bottle_root  # pylint: disable=import-outside-toplevel
    return bot_bottle_root()


def _error(message: str) -> int:
    print(f"error: {message}", file=sys.stderr)
    return 1


def _status() -> int:
    # pylint: disable=import-outside-toplevel
    from ...admin_host import is_admin_host
    from ...control.hostctl.minter_link import pinned
    from ...minter_service import this_host
    node = this_host()
    print(f"this host: node {node}" if node else
          "this host: no node id (pair it with a console: `bot-bottle pair`)")
    if is_admin_host():
        print("minter: this host (the admin host). `bot-bottle minter list` shows its policy.")
        return 0
    trusted = pinned()
    print(f"minter: node {trusted}" if trusted else
          "minter: none known yet; the console names it once the account has an admin host")
    return 0


def _trust(node_id: str) -> int:
    from ...control.hostctl.minter_link import pin  # pylint: disable=import-outside-toplevel
    try:
        pin(node_id)
    except ValueError as e:
        return _error(str(e))
    print(f"trusting node {node_id} as the account's minter")
    return 0


def _admin_only() -> str:
    from ...admin_host import is_admin_host  # pylint: disable=import-outside-toplevel
    if is_admin_host():
        return ""
    return ("this host isn't the admin host: the minter's policy is kept there "
            "(`bot-bottle vault init` makes a host the admin host)")


def _list() -> int:
    from ...minter import load_policy  # pylint: disable=import-outside-toplevel
    policy = load_policy(_root())
    if not policy.credentials:
        print("no credentials: `bot-bottle minter add <label> --source vault:<label>`")
    for label, e in sorted(policy.credentials.items()):
        what = f"mint {e.mint}" if e.mint else e.source
        flags = [f for f, on in (("project bottles", e.project_bottles),
                                 ("agent can read", e.agent_can_read)) if on]
        print(f"{label:<20} {what:<28} hosts: {', '.join(e.allow_hosts) or '(none)'}"
              + (f"  [{', '.join(flags)}]" if flags else ""))
        for key, value in sorted(e.settings.items()):
            print(f"{'':<20}   {key}: {value}")
    if policy.hosts:
        print("\nhosts:")
        for name, node in sorted(policy.hosts.items()):
            print(f"  {name:<18} {node}")
    return 0


def _parser(prog: str, *, editing: bool) -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog=prog, add_help=True)
    p.add_argument("label")
    what = p.add_mutually_exclusive_group(required=not editing)
    what.add_argument("--source", help="a stored value: vault:<label> or secret:<NAME>")
    what.add_argument("--mint", choices=("aws_role", "gitea_deploy_key"), help=_MINT_HELP)
    p.add_argument("--set", action="append", default=[], metavar="KEY=VALUE",
                   help="a setting (a mint's role_arn, repo, ...); a secret by reference")
    p.add_argument("--allow", action="append", default=None, metavar="HOST",
                   help="a host name, a node id, or * (repeat for more)")
    p.add_argument("--project-bottles", action="store_true", default=None,
                   help="a project bottle (a repo's own) may have it")
    p.add_argument("--agent-can-read", action="store_true", default=None,
                   help="a bottle may let its agent read the value")
    p.add_argument("--why", help="a note for people")
    if editing:
        p.add_argument("--no-project-bottles", dest="project_bottles", action="store_false")
        p.add_argument("--no-agent-can-read", dest="agent_can_read", action="store_false")
        p.add_argument("--unset", action="append", default=[], metavar="KEY")
    return p


def _settings(pairs: list[str]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for pair in pairs:
        key, sep, value = pair.partition("=")
        if not sep or not key:
            raise ValueError(f"--set takes KEY=VALUE (was {pair!r})")
        out[key] = {"true": True, "false": False}.get(value, value)
    return out


def _vault_hint(source: str) -> None:
    """Warn when `source` names a vault label the vault hasn't got."""
    if not source.startswith("vault:"):
        return
    from ...admin_host import vault_list  # pylint: disable=import-outside-toplevel
    label = source.removeprefix("vault:")
    try:
        known = {e["label"] for e in vault_list(_root())}
    except Exception:  # pylint: disable=broad-exception-caught  # a hint only
        return
    if label not in known:
        print(f"warning: the vault has no {label!r} yet: `bot-bottle vault add {label}`",
              file=sys.stderr)


def _add(argv: list[str]) -> int:
    from ...minter import MinterError, add_entry  # pylint: disable=import-outside-toplevel
    args = _parser("bot-bottle minter add", editing=False).parse_args(argv)
    try:
        add_entry(args.label, args.source or "", mint=args.mint or "",
                  settings=_settings(args.set), allow_hosts=args.allow or ["*"],
                  project_bottles=bool(args.project_bottles),
                  agent_can_read=bool(args.agent_can_read), why=args.why or "", root=_root())
    except (MinterError, ValueError) as e:
        return _error(str(e))
    _vault_hint(args.source or "")
    print(f"added {args.label}")
    return 0


def _edit(argv: list[str]) -> int:
    # pylint: disable-next=import-outside-toplevel
    from ...minter import MinterError, add_entry, load_policy
    args = _parser("bot-bottle minter edit", editing=True).parse_args(argv)
    entry = load_policy(_root()).credentials.get(args.label)
    if entry is None:
        return _error(f"no credential {args.label!r}: `bot-bottle minter add` adds one")
    settings = {k: v for k, v in entry.settings.items() if k not in args.unset}
    source, mint = entry.source, entry.mint
    if args.source or args.mint:
        source, mint = args.source or "", args.mint or ""
    try:
        settings.update(_settings(args.set))
        add_entry(args.label, source, mint=mint, settings=settings,
                  allow_hosts=entry.allow_hosts if args.allow is None else args.allow,
                  project_bottles=(entry.project_bottles if args.project_bottles is None
                                   else args.project_bottles),
                  agent_can_read=(entry.agent_can_read if args.agent_can_read is None
                                  else args.agent_can_read),
                  why=entry.why if args.why is None else args.why,
                  root=_root(), overwrite=True)
    except (MinterError, ValueError) as e:
        return _error(str(e))
    _vault_hint(args.source or "")
    print(f"changed {args.label}; leases the change no longer allows end within a minute")
    return 0


def _remove(label: str) -> int:
    from ...minter import MinterError, delete_entry  # pylint: disable=import-outside-toplevel
    try:
        delete_entry(label, _root())
    except MinterError as e:
        return _error(str(e))
    print(f"removed {label}; its leases end within a minute")
    return 0


def _host(argv: list[str]) -> int:
    from ...minter import MinterError, remove_host, set_host  # pylint: disable=import-outside-toplevel
    try:
        if argv[:1] == ["add"] and len(argv) == 3:
            set_host(argv[1], argv[2], _root())
            print(f"named {argv[1]}: node {argv[2]}")
            return 0
        if argv[:1] == ["remove"] and len(argv) == 2:
            remove_host(argv[1], _root())
            print(f"forgot host {argv[1]}; its leases end within a minute")
            return 0
    except MinterError as e:
        return _error(str(e))
    return _usage()


def _usage() -> int:
    print("usage: bot-bottle minter [trust <node-id> | list | add | edit | remove <label> | "
          "host add <name> <node-id> | host remove <name>]  (--help on add, edit)",
          file=sys.stderr)
    return 1


def cmd_minter(argv: list[str]) -> int | None:
    """Dispatch minter subcommands."""
    if not argv:
        return _status()
    sub, rest = argv[0], argv[1:]
    if sub == "trust" and len(rest) == 1:
        return _trust(rest[0])
    if sub not in ("list", "add", "edit", "remove", "host"):
        return _usage()
    refused = _admin_only()
    if refused:
        return _error(refused)
    if sub == "list" and not rest:
        return _list()
    if sub == "add":
        return _add(rest)
    if sub == "edit":
        return _edit(rest)
    if sub == "remove" and len(rest) == 1:
        return _remove(rest[0])
    if sub == "host":
        return _host(rest)
    return _usage()


__all__ = ["cmd_minter"]
