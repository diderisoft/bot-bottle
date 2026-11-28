"""Admin host service: announce role and report minter policy on connect (PRD 0135).

When the host controller connects to the console (or reconnects), and this host
is an admin host (the age key is present), it sends two messages:

  admin_host_announce   {"public_key": "<hex>"}
      Tells the console that this host holds the age key and runs the minter.
      The console sets hosts.role = 'admin' for this host.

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
        """Called on each (re)connect.  Sends admin_host_announce and
        minter_policy_report if this is the admin host."""
        from ...admin_host import age_public_key, is_admin_host  # pylint: disable=import-outside-toplevel
        if not is_admin_host(self._root):
            return
        pub = age_public_key(self._root)
        try:
            await self._send({"type": "admin_host_announce", "public_key": pub})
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
