"""bot-bottle vault — manage the admin host's encrypted secret vault (PRD 0135).

Subcommands:
  init                  generate an age key pair and create an empty vault
  add  <label> <value>  store a new secret
  rotate <label> <val>  update an existing secret's value
  delete <label>        remove a secret
  list                  print labels and creation dates (no values)
"""

from __future__ import annotations

import sys


def _usage() -> int:
    print("usage: bot-bottle vault <init|add|rotate|delete|list>", file=sys.stderr)
    print("       bot-bottle vault add <label> <value>", file=sys.stderr)
    print("       bot-bottle vault rotate <label> <new-value>", file=sys.stderr)
    print("       bot-bottle vault delete <label>", file=sys.stderr)
    return 1


def cmd_vault(argv: list[str]) -> int | None:
    """Dispatch vault subcommands."""
    # pylint: disable=import-outside-toplevel
    from ...admin_host import (
        VaultError,
        generate_age_key,
        is_admin_host,
        vault_add,
        vault_delete,
        vault_list,
        vault_rotate,
    )
    from ...paths import bot_bottle_root

    if not argv:
        return _usage()

    sub = argv[0]
    rest = argv[1:]

    root = bot_bottle_root()

    try:
        if sub == "init":
            if rest:
                return _usage()
            if is_admin_host(root):
                print("error: age key already exists; this host is already an admin host",
                      file=sys.stderr)
                return 1
            pub = generate_age_key(root)
            print(f"admin host initialised")
            print(f"public key: {pub}")
            return 0

        if sub == "add":
            if len(rest) != 2:
                print("usage: bot-bottle vault add <label> <value>", file=sys.stderr)
                return 1
            label, value = rest
            vault_add(label, value, root)
            print(f"added {label!r}")
            return 0

        if sub == "rotate":
            if len(rest) != 2:
                print("usage: bot-bottle vault rotate <label> <new-value>", file=sys.stderr)
                return 1
            label, value = rest
            vault_rotate(label, value, root)
            print(f"rotated {label!r}")
            return 0

        if sub == "delete":
            if len(rest) != 1:
                print("usage: bot-bottle vault delete <label>", file=sys.stderr)
                return 1
            vault_delete(rest[0], root)
            print(f"deleted {rest[0]!r}")
            return 0

        if sub == "list":
            if rest:
                return _usage()
            entries = vault_list(root)
            if not entries:
                print("vault is empty")
            else:
                for e in entries:
                    rot = f"  rotated {e['rotated']}" if "rotated" in e else ""
                    print(f"  {e['label']:<30}  created {e['created']}{rot}")
            return 0

        print(f"error: unknown vault command {sub!r}", file=sys.stderr)
        return _usage()

    except VaultError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


__all__ = ["cmd_vault"]
