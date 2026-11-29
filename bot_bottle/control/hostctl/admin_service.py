"""Admin host service: announce role and report minter policy on connect (PRD 0135).

When the host controller connects to the console (or reconnects), it says
whether it's the admin host (the age key is present), and when it is, sends
its minter policy:

  admin_host_announce   {"admin": true, "public_key": "<hex>"} or {"admin": false}
      Whether this host holds the age key and runs the minter. The console
      sets hosts.role = 'admin' for it, or clears the role (and the policy it
      reported) from a host that no longer is.

  minter_policy_report  {"credentials": [{label, source, settings,
                                           allow_hosts, agent_can_read}]}
      The current minter policy, so the console can persist it and show it in
      account settings.  Values are never included.

Both messages are fire-and-forget (no request_id); the console ignores unknown
message types if it predates PRD 0135.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

Send = Callable[[dict[str, Any]], Awaitable[None]]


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
        try:
            from ...minter import policy_report  # pylint: disable=import-outside-toplevel
            report = policy_report(root=self._root)
            await self._send({"type": "minter_policy_report", "credentials": report})
        except Exception as exc:  # pylint: disable=broad-exception-caught
            log.debug("minter_policy_report: send failed: %s", exc)


__all__ = ["AdminLink"]
