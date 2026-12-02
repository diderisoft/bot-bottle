"""The minter link (ADR 0025): agent hosts reach the account's minter, on the
admin host, over iroh (`contract/minter_link.py`).

- **The admin host serves it.** The endpoint the console link binds also
  accepts `minter_link.ALPN`, on every host. Each request is one JSON line on
  its own bi stream, answered by `minter_service` with the asking host's node
  id, which iroh authenticates, on the admin host only. A `handover` (the old
  admin host's minter, when it moves) is taken by a host waiting for it from
  that node (`minter_move`).
- **An agent host asks it** (`request`): the provider, on a worker thread,
  hands the call to the link's event loop, which dials the minter's node on
  the same endpoint. The console never carries a request.
- **Which node is the minter** comes from the console (`minter`), and is
  pinned on first use in `~/.bot-bottle/minter_node`. A different one later
  is refused until it's accepted on this host (`bot-bottle minter trust`):
  a console can't move a host to a minter of its own.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
from collections.abc import Callable, Mapping
from typing import Any

from ...contract import minter_link as link
from ...lib import log

PIN_FILE = "minter_node"
# How long a request may take, connecting included.
REQUEST_SECONDS = 20.0
# A handover carries a whole minter: the vault, policy, leases and forges.
HANDOVER_MAX = 16 * 1024 * 1024
HANDOVER_SECONDS = 120.0
# An iroh node id, as the console and `trust` give it.
NODE_RE = re.compile(r"^[0-9a-z]{52,64}$")


class MinterUnreachable(ValueError):
    """This host can't ask the minter: none known yet, or it can't be reached.
    The message says which and what to do."""


# --- which node is the minter -------------------------------------------------

def _pin_path() -> "os.PathLike[str]":
    from ...paths import bot_bottle_root  # pylint: disable=import-outside-toplevel
    return bot_bottle_root() / PIN_FILE


def pinned() -> str:
    """The minter node this host trusts, or ""."""
    try:
        with open(_pin_path(), encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def pin(node_id: str) -> None:
    """Trust `node_id` as the account's minter (0600)."""
    if not NODE_RE.match(node_id):
        raise ValueError(f"{node_id!r} isn't an iroh node id")
    path = _pin_path()
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(node_id + "\n")


async def told(msg: Mapping[str, Any]) -> dict[str, Any]:
    """The console's `minter` (`node_id`): pin it the first time; a different
    one waits for `bot-bottle minter trust` on this host."""
    node = str(msg.get("node_id", "")).strip()
    reply: dict[str, Any] = {"type": "minter_noted", "request_id": msg.get("request_id"),
                             "node_id": node}
    if not NODE_RE.match(node):
        return {**reply, "pinned": False, "error": "not an iroh node id"}
    now = pinned()
    if not now:
        pin(node)
        log.info(f"minter: pinned the account's minter, node {node[:10]}")
        return {**reply, "pinned": True}
    if now == node:
        return {**reply, "pinned": True}
    log.warn(f"minter: the console names node {node[:10]} as the minter, not the pinned "
             f"{now[:10]}; on this host, `bot-bottle minter trust {node}` accepts it")
    return {**reply, "pinned": False,
            "error": "this host pins another minter; accept the new one on the host"}


# --- serving (the admin host) ---------------------------------------------------

def is_admin() -> bool:
    """Whether this host is its account's admin host, so serves the minter."""
    from ...admin_host import is_admin_host  # pylint: disable=import-outside-toplevel
    return is_admin_host()


Handler = Callable[[str, dict[str, Any]], dict[str, Any]]


async def serve(endpoint: Any, handle: Handler) -> None:
    """Accept minter connections on `endpoint` until cancelled."""
    while True:
        incoming = await endpoint.accept_next()
        if incoming is None:
            return
        asyncio.ensure_future(_accept(incoming, handle))


async def _accept(incoming: Any, handle: Handler) -> None:
    try:
        accepting = await incoming.accept()
        if await accepting.alpn() != link.ALPN:
            return
        conn = await accepting.connect()
    except Exception as e:  # pylint: disable=broad-exception-caught  # one caller's trouble
        log.debug(f"minter: a connection failed its handshake: {e}")
        return
    node = str(conn.remote_id())
    while True:
        try:
            bi = await conn.accept_bi()
        except Exception:  # pylint: disable=broad-exception-caught  # the caller went
            return
        asyncio.ensure_future(_answer(bi, node, handle))


async def _answer(bi: Any, node: str, handle: Handler) -> None:
    try:
        raw = await bi.recv().read_to_end(HANDOVER_MAX)
        try:
            msg = json.loads(raw)
        except ValueError:
            msg = None
        if isinstance(msg, dict) and msg.get("type") != "handover" and len(raw) > link.MAX_LINE:
            msg = None  # only a handover may be large
        reply = (await asyncio.to_thread(handle, node, msg) if isinstance(msg, dict)
                 else {"type": link.MINTER_ERROR, "code": link.BAD_REQUEST,
                       "error": "not a JSON request"})
        await bi.send().write_all(json.dumps(reply).encode() + b"\n")
        await bi.send().finish()
    except Exception as e:  # pylint: disable=broad-exception-caught  # one request's trouble
        log.debug(f"minter: couldn't answer a request: {e}")


# --- asking (an agent host) ---------------------------------------------------

class _Link:
    """The console link's endpoint, borrowed to reach the minter."""

    def __init__(self, loop: asyncio.AbstractEventLoop, endpoint: Any, iroh: Any) -> None:
        self.loop, self.endpoint, self.iroh = loop, endpoint, iroh
        self.server: asyncio.Task[None] | None = None
        self._conns: dict[str, Any] = {}

    async def call(self, node: str, msg: dict[str, Any]) -> dict[str, Any]:
        for attempt in (0, 1):
            conn = self._conns.get(node)
            try:
                if conn is None:
                    relay = self.endpoint.addr().relay_url()  # the console's
                    addr = self.iroh.EndpointAddr(self.iroh.EndpointId.from_string(node),
                                                  relay, [])
                    conn = await self.endpoint.connect(addr, link.ALPN)
                    self._conns[node] = conn
                bi = await conn.open_bi()
                await bi.send().write_all(json.dumps(msg).encode() + b"\n")
                await bi.send().finish()
                reply = json.loads(await bi.recv().read_to_end(HANDOVER_MAX))
                return reply if isinstance(reply, dict) else {}
            except Exception:  # pylint: disable=broad-exception-caught  # dial again, once
                self._conns.pop(node, None)
                if attempt:
                    raise
        return {}

    def close(self) -> None:
        if self.server is not None:
            self.server.cancel()
        for conn in self._conns.values():
            with contextlib.suppress(Exception):
                conn.close(0, b"link closing")
        self._conns.clear()


_attached: _Link | None = None


def _dispatch(node: str, msg: dict[str, Any]) -> dict[str, Any]:
    """A minter request on this host: a handover, if one is awaited from
    `node`; else the minter's answer, on the admin host only."""
    # pylint: disable=import-outside-toplevel
    from ...minter_service import local_service
    from .minter_move import accept_handover
    if msg.get("type") == "handover":
        return accept_handover(node, msg)
    if not is_admin():
        return {"type": link.MINTER_ERROR, "code": link.DENIED, "request_id": msg.get("request_id"),
                "error": "this host isn't the account's minter"}
    return local_service().handle(node, msg)


def attach(endpoint: Any, iroh: Any) -> _Link:
    """Lend the console link's `endpoint` to the minter link, from its event
    loop, and serve minter requests on it: the minter's on the admin host, a
    handover on a host becoming it."""
    global _attached  # pylint: disable=global-statement  # one link per host controller
    attached = _Link(asyncio.get_running_loop(), endpoint, iroh)
    endpoint.set_alpns([link.ALPN])
    attached.server = asyncio.ensure_future(serve(endpoint, _dispatch))
    _attached = attached
    return attached


def detach(attached: _Link) -> None:
    global _attached  # pylint: disable=global-statement
    attached.close()
    if _attached is attached:
        _attached = None


def request(msg: dict[str, Any], timeout: float = REQUEST_SECONDS) -> dict[str, Any]:
    """Ask the pinned minter `msg`, from any thread. MinterUnreachable when
    there's none pinned yet or it can't be reached."""
    node = pinned()
    if not node:
        raise MinterUnreachable(
            "this host doesn't know its account's minter yet: the console names it "
            "once the account has an admin host (`bot-bottle vault init` on one)")
    return send_to(node, msg, timeout)


def send_to(node: str, msg: dict[str, Any], timeout: float = HANDOVER_SECONDS) -> dict[str, Any]:
    """Send `msg` to host `node` over the minter link, from any thread: the
    pinned minter (`request`), or the new admin host in a handover."""
    attached = _attached
    if attached is None:
        raise MinterUnreachable("this host isn't connected to its console, so it can't "
                                "reach the minter; `bot-bottle pair` connects it")
    try:
        on_loop = asyncio.get_running_loop() is attached.loop
    except RuntimeError:
        on_loop = False
    if on_loop:  # it would wait on itself: a caller's bug, said rather than hung
        raise RuntimeError("the minter is asked from a worker thread, never the link's loop")
    future = asyncio.run_coroutine_threadsafe(attached.call(node, msg), attached.loop)
    try:
        return future.result(timeout)
    except Exception as e:  # pylint: disable=broad-exception-caught  # said as unreachable
        future.cancel()
        raise MinterUnreachable(f"can't reach the account's minter (node {node[:10]}) on "
                                f"its admin host: {e or type(e).__name__}") from e


__all__ = ["HANDOVER_MAX", "MinterUnreachable", "NODE_RE", "PIN_FILE", "attach", "detach",
           "is_admin", "pin", "pinned", "request", "send_to", "serve", "told"]
