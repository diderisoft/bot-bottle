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
                         "hosts": [{name, node_id}]}
      The current minter policy, so the console can persist it and show it in
      account settings.  Values are never included. Sent again whenever
      `minter.yml` changes (`bot-bottle minter add`, an edit by hand).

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

    REQUESTS: frozenset[str] = frozenset()  # no inbound messages handled here

    def __init__(
        self,
        send: Send,
        *,
        root: Path | None = None,
    ) -> None:
        self._send = send
        self._root = root
        self._watcher: asyncio.Task[None] | None = None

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
        """Report the policy again whenever `minter.yml` changes from `seen`."""
        while True:
            await asyncio.sleep(POLICY_CHECK_SECONDS)
            now = self._policy_mtime()
            if now != seen:
                seen = now
                await self._report()

    async def _report(self) -> None:
        try:
            # pylint: disable-next=import-outside-toplevel
            from ...minter import load_policy, policy_report
            policy = load_policy(self._root)
            await self._send({
                "type": "minter_policy_report", "credentials": policy_report(policy),
                "hosts": [{"name": n, "node_id": node} for n, node in sorted(policy.hosts.items())]})
        except Exception as exc:  # pylint: disable=broad-exception-caught
            log.debug("minter_policy_report: send failed: %s", exc)


__all__ = ["AdminLink"]
