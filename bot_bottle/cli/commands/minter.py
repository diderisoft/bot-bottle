"""bot-bottle minter: this host and its account's minter (ADR 0025).

Subcommands:
  (none)                which minter node this host trusts
  trust <node-id>       trust another node as the minter (after the console
                        names a new admin host)
"""

from __future__ import annotations

import sys


def _usage() -> int:
    print("usage: bot-bottle minter [trust <node-id>]", file=sys.stderr)
    return 1


def cmd_minter(argv: list[str]) -> int | None:
    """Dispatch minter subcommands."""
    # pylint: disable-next=import-outside-toplevel
    from ...control.hostctl.minter_link import pin, pinned
    if not argv:
        node = pinned()
        print(f"minter: node {node}" if node else
              "minter: none known yet; the console names it once the account has an "
              "admin host")
        return 0
    if argv[0] == "trust" and len(argv) == 2:
        try:
            pin(argv[1])
        except ValueError as e:
            print(f"error: {e}", file=sys.stderr)
            return 1
        print(f"trusting node {argv[1]} as the account's minter")
        return 0
    return _usage()


__all__ = ["cmd_minter"]
