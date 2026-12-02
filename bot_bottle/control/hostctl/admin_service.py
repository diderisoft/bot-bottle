"""Admin host service: announce role and report minter policy on connect (PRD 0135).

When the host controller connects to the console (or reconnects), it says
whether it's the admin host (the age key is present), and when it is, sends
its minter policy:

  admin_host_announce   {"admin": true, "public_key": "<hex>"} or {"admin": false}
      Whether this host holds the age key and runs the minter. The console
      sets hosts.role = 'admin' for it, or clears the role (and the policy it
      reported) from a host that no longer is.

  minter_policy_report  {"credentials": [{label, source, mint, settings,
                                           allow_hosts, agent_can_read,
                                           project_bottles}],
                         "hosts": [{name, node_id}],
                         "vault": [{label, created, rotated?}]}
      The current minter policy and vault labels, so the console can persist
      them and show them in account settings.  Values are never included.
      Sent again whenever `minter.yml` changes (`bot-bottle minter add`, an
      edit by hand) and after a console's change.

It also takes the console's changes to the minter, each signed with a passkey
(`minter_edit.py`): `minter_change_challenge` and `minter_change`; and its part
in moving the minter to another host, one passkey for every host involved
(`minter_move.py`): `minter_move_challenge` and `minter_move`.

Both messages are fire-and-forget (no request_id); the console ignores unknown
message types if it predates PRD 0135.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

Send = Callable[[dict[str, Any]], Awaitable[None]]
# How often an admin host looks for a changed minter policy to report.
POLICY_CHECK_SECONDS = 5.0


class AdminLink:
    """Handles outbound admin-host messages on one console link."""

    REQUESTS: frozenset[str] = frozenset({"minter_change_challenge", "minter_change",
                                          "minter_move_challenge", "minter_move"})

    def __init__(
        self,
        send: Send,
        *,
        root: Path | None = None,
    ) -> None:
        self._send = send
        self._root = root
        self._watcher: asyncio.Task[None] | None = None
        from .minter_edit import MinterEdits  # pylint: disable=import-outside-toplevel
        from .minter_move import MinterMove  # pylint: disable=import-outside-toplevel
        self.edits = MinterEdits(root=root)
        self.moves = MinterMove(root=root)

    async def handle(self, msg: dict[str, Any]) -> None:
        """A console's change to the minter, or this host's part in moving it."""
        if str(msg.get("type")).startswith("minter_move"):
            await self._move(msg)
            return
        await self._change(msg)

    async def _move(self, msg: dict[str, Any]) -> None:
        from .minter_move import MoveError  # pylint: disable=import-outside-toplevel
        kind = msg.get("type")
        reply: dict[str, Any] = {"type": kind, "request_id": msg.get("request_id")}
        session = str(msg.get("session") or "")
        try:
            if kind == "minter_move_challenge":
                params = {k: msg.get(k) for k in ("role", "new_node", "old_node", "old_name")}
                reply.update(await asyncio.to_thread(self.moves.challenge, session, params))
            else:
                reply["type"] = "minter_moved"
                assertion, challenges = msg.get("assertion"), msg.get("challenges")
                if not isinstance(assertion, dict) or not isinstance(challenges, list):
                    raise MoveError("no passkey assertion over the challenges")
                reply.update(await asyncio.to_thread(
                    self.moves.move, session, assertion, [str(c) for c in challenges][:64]))
        except MoveError as e:
            reply["error"] = str(e)
        except Exception as e:  # pylint: disable=broad-exception-caught  # reported, not raised
            log.warning("minter move failed: %s: %s", type(e).__name__, e)
            reply["error"] = "this host couldn't do its part; see the host controller's log"
        await self._send(reply)
        if reply.get("waiting"):  # the old host's handover makes this the admin host
            asyncio.ensure_future(self._await_admin())
        elif reply.get("type") == "minter_moved" and "error" not in reply:
            await self.connected()  # it's the admin host now, or isn't any more

    async def _await_admin(self) -> None:
        """Announce this host as the admin host once a handover makes it one."""
        # pylint: disable=import-outside-toplevel
        from ...admin_host import is_admin_host
        from .minter_move import HANDOVER_SECONDS
        for _ in range(int(HANDOVER_SECONDS / POLICY_CHECK_SECONDS) + 1):
            await asyncio.sleep(POLICY_CHECK_SECONDS)
            if is_admin_host(self._root):
                await self.connected()
                return

    async def _change(self, msg: dict[str, Any]) -> None:
        """A console's change to the minter: its challenge, or the change."""
        from .minter_edit import EditError  # pylint: disable=import-outside-toplevel
        kind = msg.get("type")
        reply: dict[str, Any] = {"type": kind, "request_id": msg.get("request_id")}
        session = str(msg.get("session") or "")
        try:
            if kind == "minter_change_challenge":
                reply.update(await asyncio.to_thread(self.edits.challenge, session,
                                                     msg.get("change")))
            else:
                reply["type"] = "minter_changed"
                assertion = msg.get("assertion")
                if not isinstance(assertion, dict):
                    raise EditError("no passkey assertion")
                reply.update(await asyncio.to_thread(self.edits.change, session, assertion))
        except EditError as e:
            reply["error"] = str(e)
        except Exception as e:  # pylint: disable=broad-exception-caught  # reported, not raised
            log.warning("minter change failed: %s: %s", type(e).__name__, e)
            reply["error"] = "the change couldn't be made; see the host controller's log"
        await self._send(reply)
        if reply.get("type") == "minter_changed" and "error" not in reply:
            await self._report()

    async def connected(self) -> None:
        """Called on each (re)connect.  Sends admin_host_announce, saying
        whether this is the admin host (so a console can tell a host that
        stopped being one), and minter_policy_report when it is."""
        from ...admin_host import age_public_key, is_admin_host  # pylint: disable=import-outside-toplevel
        if not is_admin_host(self._root):
            try:
                await self._send({"type": "admin_host_announce", "admin": False})
            except Exception as exc:  # pylint: disable=broad-exception-caught
                log.debug("admin_host_announce: send failed: %s", exc)
            return
        pub = age_public_key(self._root)
        try:
            await self._send({"type": "admin_host_announce", "admin": True, "public_key": pub})
        except Exception as exc:  # pylint: disable=broad-exception-caught
            log.debug("admin_host_announce: send failed: %s", exc)
            return
        await self._report()
        if self._watcher is not None:
            self._watcher.cancel()
        self._watcher = asyncio.ensure_future(self._watch(self._policy_mtime()))

    def _policy_mtime(self) -> float:
        from ...paths import bot_bottle_root  # pylint: disable=import-outside-toplevel
        try:
            return ((self._root or bot_bottle_root()) / "minter.yml").stat().st_mtime
        except OSError:
            return 0.0

    async def _watch(self, seen: float) -> None:
        """Report the policy again whenever `minter.yml` changes from `seen`,
        and announce again when this host stops being the admin host."""
        from ...admin_host import is_admin_host  # pylint: disable=import-outside-toplevel
        while True:
            await asyncio.sleep(POLICY_CHECK_SECONDS)
            if not is_admin_host(self._root):
                self._watcher = None
                await self.connected()  # says so; no watcher on a host that isn't
                return
            now = self._policy_mtime()
            if now != seen:
                seen = now
                await self._report()

    async def _report(self) -> None:
        try:
            # pylint: disable-next=import-outside-toplevel
            from ...admin_host import vault_list
            from ...minter import load_policy, policy_report
            policy = load_policy(self._root)
            try:
                vault = vault_list(self._root)
            except Exception:  # pylint: disable=broad-exception-caught  # no vault, no labels
                vault = []
            await self._send({
                "type": "minter_policy_report", "credentials": policy_report(policy),
                "hosts": [{"name": n, "node_id": node} for n, node in sorted(policy.hosts.items())],
                "vault": vault})
        except Exception as exc:  # pylint: disable=broad-exception-caught
            log.debug("minter_policy_report: send failed: %s", exc)


__all__ = ["AdminLink"]
