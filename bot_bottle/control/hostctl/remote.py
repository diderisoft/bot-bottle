"""Remote access: the host end of the console link over iroh (ADR 0007).

With `bot-bottle pair` (or `pair on`), the host controller dials its console on ALPN
`bb-console/1`. Dial-out only; a console whose node id isn't the one pinned at
login is refused. The console knows the host by its node id.

The control stream (JSON lines):

- `list_local` -> `local_definitions`: the agents under `~/.bot-bottle/`.
- `launch` -> runs a local agent by name as role `remote`, with optional
  `prompt`, `bottles`, `label` and `library_commit`; replies `agent_started` (bottle,
  `activation`, `writable`) or `agent_errored`. Agent and bottle content from
  the console is refused. While it starts, `agent_stage` (`stage`, `title`)
  reports each launch stage, as the CLI shows them.
- `stop` (`stop_children`) -> tears the bottle down, and with `stop_children` its running
  children too; `agent_stopped` follows for each (also when one exits itself).
- `resume` (`agent_id`, `bottle`, `library_commit`) -> relaunches a stopped bottle this host
  ran (`remote_requests`): `agent_started` (also for a repeat or a CLI resume of a console
  bottle) or `agent_errored`. A `library_commit` resolves library bottles and agents there.
- `hello` opens the stream, from both ends: each says its link `protocol`
  (`contract/console_link.py`, ADR 0024), and the host its `version`. Each
  (re)connect reports exits, reopens relays, sends `agents_running` and
  `host_stats` (each minute). `ping` -> `pong`.
- A type not in `CONSOLE_MESSAGES` -> `unsupported` (`message_type`, `error`).
- `agent_present` (from the host): a running session the console didn't launch, with a
  host-made `agent_id`, `bottle`, `parent`, `activation`, `label`, `definition`, `writable`
  and `origin`, on every (re)connect and start; from then on it's one of the link's agents.
- `attention` (from the host): a pending supervise request (`since`, `message`, `options`),
  `activity` once none waits; one no card could meet is refused (`remote_actions.vet`).
- `approval` -> `allow`, `allow_project` or `deny`, echoing `since` (no stale answers).
- Terminals relay on uni streams (`console_terminal`), opening at the size last asked;
  `input`, `resize` and `history` (`lines` -> `text`, `size`, `limit`) act on them.
- `audit_query` -> `audit_events` for the link's agents' bottles.
- `refresh_credentials` -> `credentials_refreshed`; `manifest` (`agent_id`) -> `manifest`.
- `forge_connect` -> `forge_connected`, `github_authorize_start` -> `github_authorize`;
  `github_status`, `forge_status` and `forge_repos` (`forge_link`, ADR 0021).
- Audit records out (`audit_record`) and passkey-unlocked reads (`audit_link`, ADR 0013).
- Upgrading bot-bottle to a newer release, signed by a passkey (`upgrade_link`, ADR 0022).
- `workspace_file` reads an image in the agent's bottle; `put_workspace_file` (`data` base64)
  writes under `/home/node/uploads/`, reply `workspace_file_put` (`workspace_files`).
- `metrics_watch` (`bottles`) -> `bottle_metrics` every 3 s for those running (`live_metrics`).
- `snapshot` -> `snapshot_taken`: workspace patch and conversation position (`snapshots`).
- `transcript`, `transcript_search`, `transcript_appended`, `agent_working` (`transcript_serve`).
- `library_sync`, `library_moved`, `library_conflict`, `library_pushed`, `library_held`,
  `library_builtins` (`library_link`); `projects` and `project_bottles` (`project_link`);
  a `launch` with `project`, `launch_trust`, `launch_trust_answer` (`project_launch`).

Pairing on disk is `pairing.py`; `iroh` (`bot-bottle[remote]`) is imported only when needed.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import sys
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol

from ...contract.console_link import CONSOLE_MESSAGES
from ...contract.hostctl import ORIGIN_CONSOLE, LaunchRequest
from . import (approval_answer, architect_setting, host_stats, link_protocol, link_relay,
               remote_actions)
from .children import child_agent_ids
from .link_refusal import refused_delay
from .live_metrics import MetricsWatch
from ...lib import log
from ...util import same_instant
from .audit_index import query_host_journal
from .agent_turns import AgentTurns
from .audit_link import AuditLink, audit_events
from .upgrade_link import UpgradeLink
from .block_link import BlockLink
from .canary_link import CanaryLink
from .library_link import LibraryLink
from .console_terminal import HISTORY_LINES, session_terminals, type_into, valid_size
from .pairing import (RemoteConfig, RemoteError, import_iroh, load_config, secret_key,
                      write_status)
from .project_link import ProjectLink
from .remote_requests import agent_allowed, launch_extras, local_agents, resume_request
from .transcript_serve import TranscriptLink

if TYPE_CHECKING:
    import iroh  # pyright: ignore[reportMissingImports]  # the optional `remote` extra

ALPN = b"bb-console/1"
ROLE_REMOTE = "remote"
# How often the pairing is reread, the reconnect backoff, and how often agents are checked.
POLL_SECONDS = 3.0
BACKOFF_SECONDS = (1.0, 2.0, 5.0, 10.0, 30.0)
WATCH_SECONDS = 2.0
STATS_SECONDS = 60.0
_REFUSED, _HOST_STOPPING = 1, 2  # application close codes


# --- the protocol ---


class Bottles(Protocol):
    """The part of `BottleService` the link drives."""

    def launch(self, request: LaunchRequest, role: str = ...) -> dict[str, object]: ...
    def teardown(self, bottle_id: str, role: str = ...) -> dict[str, object]: ...
    def session_state(self, session_id: str) -> dict[str, object]: ...
    def list(self) -> list[dict[str, object]]: ...


def terminal_agent_id(bottle: str, activation: str) -> str:
    """The console id of a session the console didn't launch: from its bottle
    and run, so a reconnect or restart names it the same, storing nothing."""
    digest = hashlib.sha256(f"{bottle}\0{activation}".encode()).hexdigest()[:32]
    return f"t-{digest}"


class Terminal(Protocol):
    """The relay of one session's terminal (`console_terminal.ConsoleTerminal`)."""

    writable: bool

    @property
    def closed(self) -> bool: ...
    def write(self, data: bytes) -> bool: ...
    def resize(self, cols: int, rows: int) -> None: ...
    def history(self, lines: int) -> tuple[str, int, int]: ...
    def close(self) -> None: ...


# console agent id, bottle id -> a started relay, or None without a session.
TerminalFactory = Callable[[str, str], Awaitable["Terminal | None"]]


@dataclass
class LinkState:
    """What survives reconnects: running agents (console id -> bottle id),
    every bottle shown, and the `agent_present` of each session the console
    didn't launch, to send again on reconnect."""

    running: dict[str, str] = field(default_factory=dict)
    launched: set[str] = field(default_factory=set)
    present: dict[str, dict[str, Any]] = field(default_factory=dict)


class ConsoleLink:
    """Serves one connection's commands. `send` writes one message; `state`
    outlives the connection (see `resume`)."""

    def __init__(self, bottles: Bottles, send: Callable[[dict[str, Any]], Awaitable[None]],
                 agents: Callable[[], list[str]] | None = None, *,
                 requests: Callable[[], list[dict[str, Any]]] | None = None,
                 orchestrator: Callable[[str], Any] | None = None,
                 terminals: TerminalFactory | None = None,
                 audit: Callable[[str, str | None, int], list[dict[str, Any]]] | None = None,
                 state: "LinkState | None" = None,
                 ) -> None:
        self._bottles = bottles
        self._send = send
        self._agents = agents if agents is not None else local_agents
        self._requests = requests if requests is not None else _pending_requests
        self._orchestrator = orchestrator if orchestrator is not None else _orchestrator
        self._terminal_factory = terminals
        self._audit = audit if audit is not None else query_host_journal
        state = state if state is not None else LinkState()
        # console agent id -> bottle id
        self.running = state.running
        # Every bottle shown (launched or present); only their journals are read.
        self.launched = state.launched
        # console agent id -> its `agent_present`, for sessions found running
        self.present = state.present
        self.terminals: dict[str, Terminal] = {}  # console agent id -> its relay
        # The size each agent's viewer last asked for; a relay opened later takes it.
        self._sizes: dict[str, tuple[int, int]] = {}
        self._typed: dict[str, float] = {}  # when each was last typed into
        # console agent id -> the request raised for it
        self._asking: dict[str, Any] = {}
        # Being torn down: listed as running until gone, never presented again.
        self._stopping: set[str] = set()
        self._starting: set[str] = set()  # console agent ids mid-launch
        # When each console launch or resume started its agent, to tell one
        # that couldn't start from one that ran and ended.
        self._started_at: dict[str, float] = {}
        self.turns = AgentTurns()  # launches, resumes and stops, per agent
        self.transcripts = TranscriptLink(self._send)
        self.metrics = MetricsWatch(self._send, lambda: set(self.running.values()),
                                    getattr(bottles, "live_metrics", None))
        self.audit_link = AuditLink(self._send, lambda: {  # console agents' records only
            a: b for a, b in self.running.items() if a not in self.present}, bottles)
        self.upgrades = UpgradeLink(self._send, audit=lambda: getattr(bottles, "audit", None))
        self.library = LibraryLink(self._send, audit=lambda: getattr(bottles, "audit", None))
        self.projects = ProjectLink(self._send, start=self._start, running=lambda: self.running)
        self._last_stats: float = 0.0
        self.architect = architect_setting.LinkArchitect(self._send, self.push_host_stats)
        self.canaries = CanaryLink(self._send, lambda: self._orchestrator(""),
                                   lambda: self.running)

    # Wait on the bottle: minutes for a launch, for good if a teardown wedges.
    SLOW = frozenset({"launch", "resume", "stop", "launch_trust_answer",
                      "launch_bottle_answer"})
    # The types `handle` dispatches itself; `handles()` adds its links'.
    OWN = frozenset({"hello", "ping", "list_local", "launch", "resume", "stop", "approval",
                     "resolve_canary", "input", "resize", "history", "audit_query",
                     "metrics_watch", "snapshot", architect_setting.MESSAGE})

    @classmethod
    def handles(cls) -> frozenset[str]:
        """Every message type `handle` acts on: the contract's `CONSOLE_MESSAGES`."""
        return (cls.OWN | AuditLink.REQUESTS | UpgradeLink.REQUESTS | LibraryLink.REQUESTS
                | ProjectLink.REQUESTS | frozenset(TranscriptLink.REQUESTS)
                | frozenset(remote_actions.QUERIES) | frozenset(remote_actions.HOST_REQUESTS)
                | frozenset(remote_actions.ANSWERS))

    async def hello(self) -> None:
        """Open the stream from this end, before anything else is sent."""
        await self._send(link_protocol.hello())

    async def take(self, msg: dict[str, Any]) -> None:
        """Handle `msg` off the link: a slow one in its agent's turn (or the forge's), beside it."""
        kind = msg.get("type")
        if kind in self.SLOW or kind in remote_actions.BESIDE:
            self.turns.submit(str(msg.get("agent_id") or f"host:{kind}"), lambda: self.handle(msg))
        else:
            await self.handle(msg)

    async def handle(self, msg: dict[str, Any]) -> None:
        kind = msg.get("type")
        if kind not in CONSOLE_MESSAGES:
            await self._send(link_protocol.unsupported(msg))
        elif kind == "hello":
            link_protocol.console_hello(msg)
        elif kind == "ping":
            await self._send({"type": "pong", "request_id": msg.get("request_id")})
        elif kind == "list_local":
            await self._send({"type": "local_definitions", "request_id": msg.get("request_id"),
                              "definitions": [{"name": n} for n in self._agents()]})
        elif kind == "launch":
            await self._launch(str(msg.get("agent_id", "")), msg.get("definition"), msg)
        elif kind == "resume":
            await self._resume(str(msg.get("agent_id", "")), msg.get("bottle"), msg)
        elif kind == "stop":
            await self._stop(str(msg.get("agent_id", "")), bool(msg.get("stop_children")))
        elif kind == "approval":
            await self._approval(str(msg.get("agent_id", "")), str(msg.get("decision", "")),
                                 str(msg.get("since", "")), msg.get("request_id"))
        elif kind == "resolve_canary":
            await self.canaries.resolve(msg)
        elif kind == "input":
            await self._input(str(msg.get("agent_id", "")), msg.get("data"))
        elif kind == "resize":
            self._resize(str(msg.get("agent_id", "")), msg.get("cols"), msg.get("rows"))
        elif kind == "history":
            await self._history(str(msg.get("agent_id", "")), msg.get("request_id"),
                                msg.get("lines"))
        elif kind in AuditLink.REQUESTS | UpgradeLink.REQUESTS:  # passkey-gated (ADR 0013, 0022)
            await (self.audit_link if kind in AuditLink.REQUESTS else self.upgrades).handle(msg)
        elif kind in LibraryLink.REQUESTS | ProjectLink.REQUESTS:
            await (self.library if kind in LibraryLink.REQUESTS else self.projects).handle(msg)
        elif kind == "audit_query":
            await self._send(await audit_events(msg, self.launched, self._audit))
        elif kind == architect_setting.MESSAGE:  # and architect.set (architect_setting)
            await self.architect.handle(msg)
        elif kind == "metrics_watch":
            self.metrics.watch(msg.get("bottles"))
        elif kind in TranscriptLink.REQUESTS:
            await self.transcripts.handle(msg)
        elif kind in remote_actions.QUERIES:  # about one running agent
            await self._send(await remote_actions.QUERIES[kind](msg, self.running, self._bottles))
        elif kind in remote_actions.HOST_REQUESTS:  # about this host, not one agent
            await self._send(await remote_actions.HOST_REQUESTS[kind](msg))
        elif kind in remote_actions.ANSWERS:  # a card that takes more than allow/deny
            await self._send(await remote_actions.ANSWERS[kind](
                msg, self._asking, self._orchestrator, self._bottles))
        elif kind == "snapshot":
            await self._snapshot(msg)
        else:  # in the contract, but nothing here handles it
            await self._send(link_protocol.unsupported(msg))

    async def _errored(self, agent_id: str, message: str) -> None:
        await self._send({"type": "agent_errored", "agent_id": agent_id, "message": message})

    async def _launch(self, agent_id: str, definition: object, msg: dict[str, Any]) -> None:
        if not agent_id:
            return
        if "project" in msg:  # in a worktree of a checkout here (PRD 0131)
            await self.projects.launches.launch(agent_id, msg)
            return
        definition = definition if isinstance(definition, dict) else {}
        if "content" in definition:
            await self._errored(agent_id, "this host launches only its own agents, by name; "
                                          "console-defined agent content isn't accepted")
            return
        name, extras = definition.get("name"), launch_extras(msg)
        if isinstance(extras, str):
            await self._errored(agent_id, extras)
            return
        if not agent_allowed(name, self._agents, extras["library_commit"]):
            await self._errored(agent_id, f"no local agent named {name!r} on this host")
            return
        # The console click is the launch confirmation.
        request = LaunchRequest(agent=str(name), assume_yes=True, headless=False,
                                agent_id=agent_id, **extras)
        await self._start(agent_id, request)

    async def _resume(self, agent_id: str, bottle: object, msg: dict[str, Any]) -> None:
        """Relaunch a stopped bottle under its own identity, its conversation
        continuing (the console's Resume)."""
        if not agent_id:
            return
        if isinstance(bottle, str) and bottle and self.running.get(agent_id) == bottle:  # repeated
            await self._announce(agent_id, bottle, str(self.present.get(agent_id, {}).get(
                "activation", "")), await self._live_terminal(agent_id))
            return
        request = resume_request(
            agent_id, bottle, agents=self._agents, commit=msg.get("library_commit", ""),
            running=lambda b: b in self.running.values() or bool(
                self._bottles.session_state(b).get("running")))
        if isinstance(request, str):
            await self._errored(agent_id, request)
            return
        await self._start(agent_id, request)

    async def _start(self, agent_id: str, request: LaunchRequest) -> None:
        self._starting.add(agent_id)
        loop = asyncio.get_running_loop()

        async def say(message: dict[str, Any]) -> None:
            await self._send(message)

        def sink(line: str) -> None:
            # Each stage to the console as it starts; every line to the log.
            marker = log.parse_stage(line)
            if marker is not None:
                asyncio.run_coroutine_threadsafe(say(
                    {"type": "agent_stage", "agent_id": agent_id,
                     "stage": marker[0], "title": marker[1]}), loop)
            sys.stderr.write((f"bot-bottle: {marker[1]}" if marker else line) + "\n")

        def launch() -> dict[str, object]:
            with log.redirect(sink):
                return self._bottles.launch(request, ROLE_REMOTE)
        try:
            result = await asyncio.to_thread(launch)
        except (Exception, SystemExit) as e:  # pylint: disable=broad-exception-caught
            message = getattr(e, "message", "") or str(e) or type(e).__name__
            await self._errored(agent_id, f"launch failed: {message}"[:500])
            return
        finally:
            self._starting.discard(agent_id)
        bottle = str(result.get("bottle", ""))
        self.running[agent_id] = bottle
        self.launched.add(bottle)
        self._started_at[agent_id] = time.monotonic()
        self.transcripts.forget(agent_id)  # its working state goes out afresh
        await self._announce(agent_id, bottle, str(result.get("activation") or ""),
                             await self._open_terminal(agent_id, bottle))

    async def _announce(self, agent_id: str, bottle: str, activation: str,
                        terminal: "Terminal | None") -> None:
        started: dict[str, Any] = {"type": "agent_started", "agent_id": agent_id,
                                   "bottle": bottle,
                                   "writable": bool(terminal and terminal.writable),
                                   "transcript": await self.transcripts.available(agent_id)}
        if activation:
            started["activation"] = activation
        await self._send(started)

    async def _open_terminal(self, agent_id: str, bottle: str) -> "Terminal | None":
        if self._terminal_factory is None:
            return None
        try:
            terminal = await self._terminal_factory(agent_id, bottle)
        except Exception as e:  # pylint: disable=broad-exception-caught  # the agent still runs
            log.warn(f"remote: can't relay {bottle}'s terminal: {e}")
            return None
        if terminal is not None:
            self.terminals[agent_id] = terminal
            if size := self._sizes.get(agent_id):
                terminal.resize(*size)
        return terminal

    async def _live_terminal(self, agent_id: str) -> "Terminal | None":
        """The agent's relay, reopened if it has ended: a broken console stream
        ends it, and it would otherwise drop typing and output for good."""
        terminal = self.terminals.get(agent_id)
        if (terminal is None or terminal.closed) and agent_id in self.running:
            self.terminals.pop(agent_id, None)
            terminal = await self._open_terminal(agent_id, self.running[agent_id])
        return terminal

    def _close_terminal(self, agent_id: str) -> None:
        self._sizes.pop(agent_id, None)
        terminal = self.terminals.pop(agent_id, None)
        if terminal is not None:
            terminal.close()

    def close(self) -> None:
        """The console left: detach every relay (agents keep running)."""
        self.library.close()
        for agent_id in list(self.terminals):
            self._close_terminal(agent_id)
        self.projects.close()

    async def _input(self, agent_id: str, data: object) -> None:
        terminal = await self._live_terminal(agent_id)
        if terminal is None or not isinstance(data, str) or not data:
            return
        typed = await type_into(terminal, data, self._typed.get(agent_id, 0.0))
        if typed is None:
            log.debug(f"remote: dropped input for {agent_id}: the agent doesn't allow typing")
        elif wake := getattr(self._bottles, "wake_transcript", None):
            wake(self.running.get(agent_id, ""))  # its reply shows without the idle wait
        self._typed[agent_id] = typed or 0.0

    def _resize(self, agent_id: str, cols: object, rows: object) -> None:
        if (size := valid_size(cols, rows)) is not None and agent_id in self.running:
            self._sizes[agent_id] = size
            if (terminal := self.terminals.get(agent_id)) is not None:
                terminal.resize(*size)

    async def _history(self, agent_id: str, request_id: object, lines: object) -> None:
        terminal = self.terminals.get(agent_id)
        # pylint: disable-next=unidiomatic-typecheck  # bool is an int
        count = lines if type(lines) is int and lines > 0 else HISTORY_LINES
        text, size, limit = ("", 0, 0) if terminal is None else \
            await asyncio.to_thread(terminal.history, count)
        await self._send({"type": "history", "request_id": request_id, "text": text,
                          "size": size, "limit": limit})

    async def _snapshot(self, msg: dict[str, Any]) -> None:
        """Snapshot a running agent's workspace, pinned to its conversation's
        newest entry."""
        # pylint: disable=import-outside-toplevel
        from .snapshots import SnapshotUnavailable
        agent_id = str(msg.get("agent_id", ""))
        reply: dict[str, Any] = {"type": "snapshot_taken", "request_id": msg.get("request_id"),
                                 "agent_id": agent_id}
        bottle = self.running.get(agent_id)
        try:
            if not bottle:
                raise SnapshotUnavailable("that agent isn't running on this host")
            snapshot = getattr(self._bottles, "snapshot", None)  # BottleService.snapshot
            if snapshot is None:
                raise SnapshotUnavailable("this host controller can't take snapshots")
            seq = await asyncio.to_thread(self.transcripts.reader.last, agent_id)
            reply["snapshot"] = await asyncio.to_thread(snapshot, bottle, seq=seq)
        except SnapshotUnavailable as e:
            reply["error"] = str(e)
        except Exception as e:  # pylint: disable=broad-exception-caught  # reported to the console
            log.warn(f"remote: snapshot of {bottle} failed: {e}")
            reply["error"] = "the snapshot failed; see the host controller's log"
        await self._send(reply)

    async def push_host_stats(self) -> None:
        """This host's storage and memory, with its caps (`host_stats.snapshot`)."""
        try:
            stats = await asyncio.to_thread(host_stats.snapshot, self._bottles)  # type: ignore[arg-type]
        except Exception as e:  # pylint: disable=broad-exception-caught  # stats are best effort
            log.debug(f"remote: host stats collection failed: {e}")
            return
        self._last_stats = time.monotonic()
        await self._send({"type": "host_stats", **stats})

    async def push_host_stats_if_due(self) -> None:
        if time.monotonic() - self._last_stats >= STATS_SECONDS:
            await self.push_host_stats()

    async def push_transcripts(self) -> None:
        await self.transcripts.push(list(self.running))

    async def push_working(self) -> None:
        await self.transcripts.push_working(list(self.running))

    async def _stop(self, agent_id: str, stop_children: bool = False) -> None:
        bottle = self.running.pop(agent_id, "")
        self.present.pop(agent_id, None)
        self._started_at.pop(agent_id, None)
        self._close_terminal(agent_id)
        if not bottle:
            return
        child_ids = child_agent_ids(bottle, self.running) if stop_children else []
        exit_code = 0
        self._stopping.add(bottle)
        try:
            result = await asyncio.to_thread(self._bottles.teardown, bottle, ROLE_REMOTE)
            exit_info = result.get("exit")
            if isinstance(exit_info, dict):
                exit_code = int(exit_info.get("status", 0) or 0)  # type: ignore[arg-type]
        except (Exception, SystemExit) as e:  # pylint: disable=broad-exception-caught
            log.warn(f"remote: stopping {bottle} failed: {e}")
        finally:
            self._stopping.discard(bottle)
        await self._send({"type": "agent_stopped", "agent_id": agent_id, "exit_code": exit_code})
        await self.projects.launches.ended(agent_id)
        for child_id in child_ids:
            await self._stop(child_id)

    async def resume(self) -> None:
        """A (re)connected console: report agents that exited, reopen running
        ones' relays, present the sessions it didn't launch, send
        `agents_running` so the console can stop the rest, and the built-ins."""
        await self.reap()
        for agent_id in list(self.running):
            await self._live_terminal(agent_id)
        for agent_id, present in list(self.present.items()):
            if agent_id in self.running:
                await self._send(present)
        await self.discover()
        await self._send({"type": "agents_running", "agent_ids": sorted(self.running)})
        await self.push_host_stats()
        await self.library.connected()
        await self.projects.connected()

    async def discover(self) -> None:
        """Present each running session the console didn't launch (#717): the
        console shows every session on a paired host, wherever it started. A
        session the console did launch, which this link doesn't know (the host
        controller restarted), is taken up again under the console's id."""
        try:
            listed = await asyncio.to_thread(self._bottles.list)
        except Exception as e:  # pylint: disable=broad-exception-caught  # retried next round
            log.debug(f"remote: can't list sessions: {e}")
            return
        shown = set(self.running.values()) | self._stopping
        for entry in listed:
            bottle = str(entry.get("id", ""))
            session = entry.get("session")
            if (not bottle or bottle in shown
                    or not isinstance(session, dict) or not session.get("running")):
                continue
            if entry.get("origin") == ORIGIN_CONSOLE:
                # A launch in flight is recorded before it returns; it's _launch's.
                agent_id = str(entry.get("agent_id", ""))
                if agent_id and agent_id not in self._starting:
                    self.running[agent_id] = bottle
                    self.launched.add(bottle)
                    # CLI resume or restart: the console skips a run it has.
                    await self._announce(agent_id, bottle, str(entry.get("activation", "")),
                                         await self._open_terminal(agent_id, bottle))
                continue
            activation = str(entry.get("activation", ""))
            agent_id = terminal_agent_id(bottle, activation)
            self.running[agent_id] = bottle
            self.launched.add(bottle)
            self.transcripts.forget(agent_id)
            terminal = await self._open_terminal(agent_id, bottle)
            present: dict[str, Any] = {
                "type": "agent_present", "agent_id": agent_id, "bottle": bottle,
                "parent": str(entry.get("parent", "")),
                "label": str(entry.get("label", "")) or bottle,
                "definition": str(entry.get("agent", "")), "origin": str(entry.get("origin", "")),
                "writable": bool(terminal and terminal.writable),
                "transcript": await self.transcripts.available(agent_id)}
            if activation:
                present["activation"] = activation
            self.present[agent_id] = present
            await self._send(present)

    async def push_attention(self) -> None:
        """Raise each of the link's agents' oldest pending request as
        `attention`, or `activity` once nothing waits; only changes."""
        # pylint: disable=import-outside-toplevel  # the link's only approvals use
        from ...approvals import Request, card_message, keep_target, route_lines
        from ...contract.supervise import TOOL_GITLEAKS_ALLOW
        try:
            pending = [Request.from_dict(raw) for raw in await asyncio.to_thread(self._requests)]
        except Exception as e:  # pylint: disable=broad-exception-caught  # retried next round
            log.debug(f"remote: can't list requests: {e}")
            return
        for agent_id, bottle in list(self.running.items()):
            request = next((r for r in pending if r.session == bottle), None)
            shown = self._asking.get(agent_id)
            if request is None:
                if shown is not None:
                    self._asking.pop(agent_id, None)
                    await self._send({"type": "activity", "agent_id": agent_id})
                continue
            if shown is not None and shown.id == request.id and not (
                    await remote_actions.card_changed(request)):
                continue
            self._asking[agent_id] = request
            lines = [request.summary(), *route_lines(request)]
            if request.tool == TOOL_GITLEAKS_ALLOW:
                lines.extend(_gitleaks_card_lines(request.proposed))
            if request.justification.strip():
                lines.append(f"why: {request.justification.strip()}")
            target = keep_target(request.session) if request.can_save_to_project() else None
            if target is not None:
                lines.append(f"keep: in {target.label()}, from the next launch")
            options = ["allow_project"] if target is not None else []
            special = await remote_actions.special_card(request, self._orchestrator, self._bottles)
            if special == ([], []):
                continue  # refused for the operator, the agent told why
            lines, options = special or (lines, options)
            await self._send({"type": "attention", "agent_id": agent_id, "reason": "approval",
                              "since": request.arrived, "message": card_message(lines),
                              "options": options})

    async def _approval(self, agent_id: str, decision: str, since: str,
                        request_id: object = None) -> None:
        """The console's answer to `agent_id`'s raised approval. `since` must
        match the request still shown. A console that sent a `request_id`
        is told what happened (`approval_answer.reply`)."""
        request = self._asking.get(agent_id)
        if (request is None or decision not in approval_answer.DECISIONS
                or not same_instant(since, request.arrived)):
            log.warn(f"remote: ignoring a stale or unknown approval for {agent_id}")
            if (stale := approval_answer.reply(
                    request_id, agent_id, error="That request is no longer waiting.")):
                await self._send(stale)
            return
        message, error = await approval_answer.answer(request, decision, self._orchestrator,
                                                      self._bottles)
        if error:
            self._asking.pop(agent_id, None)  # still waiting: raise its card again
        if answered := approval_answer.reply(request_id, agent_id, message=message, error=error):
            await self._send(answered)
        await self.push_attention()

    async def reap(self) -> None:
        """Report agents that exited on their own."""
        for agent_id, bottle in list(self.running.items()):
            try:
                state = await asyncio.to_thread(self._bottles.session_state, bottle)
            except Exception:  # pylint: disable=broad-exception-caught  # retried next round
                continue
            if state.get("running"):
                await self._live_terminal(agent_id)
                continue
            self.running.pop(agent_id, None)
            self.present.pop(agent_id, None)
            self._close_terminal(agent_id)
            await self.projects.launches.ended(agent_id)
            exit_info = state.get("exit")
            code = int(exit_info.get("status", 0) or 0) if isinstance(exit_info, dict) else 0  # type: ignore[arg-type]
            started = self._started_at.pop(agent_id, None)
            last = str(exit_info.get("last_output") or "") if isinstance(exit_info, dict) else ""
            if code and started is not None and time.monotonic() - started < EARLY_EXIT_SECONDS:
                # It couldn't start (a missing harness exits 127): a launch that failed.
                await self._errored(agent_id, _exit_reason(code, last, at_once=True))
                continue
            stopped: dict[str, Any] = {"type": "agent_stopped", "agent_id": agent_id,
                                       "exit_code": code}
            if code:
                stopped["message"] = _exit_reason(code, last, at_once=False)
            await self._send(stopped)


def _gitleaks_card_lines(proposed: str) -> list[str]:
    """Extract compact finding lines from a gitleaks proposed_file payload.
    Returns one "gitleaks: rule=X file=Y line=N" string per finding."""
    result: list[str] = []
    current: dict[str, str] = {}
    in_finding = False
    for raw in proposed.splitlines():
        stripped = raw.strip()
        if stripped.startswith("finding ") and stripped.endswith(":"):
            if in_finding and all(k in current for k in ("file", "rule", "line")):
                result.append(
                    f"gitleaks: rule={current['rule']}"
                    f" file={current['file']} line={current['line']}"
                )
            current = {}
            in_finding = True
        elif in_finding:
            for key in ("file", "line", "rule"):
                if stripped.startswith(f"{key}: "):
                    current[key] = stripped[len(key) + 2:]
    if in_finding and all(k in current for k in ("file", "rule", "line")):
        result.append(
            f"gitleaks: rule={current['rule']}"
            f" file={current['file']} line={current['line']}"
        )
    return result


# An agent that exits non-zero this soon after it started couldn't start.
EARLY_EXIT_SECONDS = 30.0


def _exit_reason(code: int, last_output: str, *, at_once: bool) -> str:
    """Why an agent ended, for the console: its exit status (127: its command
    wasn't found) and the last lines it printed."""
    what = "the agent exited at once" if at_once else "the agent exited"
    hint = " (its command wasn't found)" if code == 127 else ""
    tail = "\n".join(last_output.strip().splitlines()[-5:])
    return (f"{what} with status {code}{hint}" + (f": {tail}" if tail else ""))[:500]


def _pending_requests() -> list[dict[str, Any]]:
    from .requests import orchestrator_pending  # pylint: disable=import-outside-toplevel
    return orchestrator_pending()


def _orchestrator(url: str = "") -> Any:
    """A client for the orchestrator holding a request (`url`), else the
    environment's."""
    # pylint: disable=import-outside-toplevel  # only when a request is answered
    from ..client import OrchestratorClient, env_orchestrator_url
    return OrchestratorClient(url or env_orchestrator_url())


# --- the connection ---


async def _read_lines(recv: "iroh.RecvStream") -> AsyncIterator[bytes]:
    buf = b""
    while True:
        chunk = await recv.read(4096)
        if not chunk:
            return
        buf += chunk
        while b"\n" in buf:
            line, buf = buf.split(b"\n", 1)
            if line.strip():
                yield line


async def serve_connection(conn: "iroh.Connection", bottles: Bottles,
                           agents: Callable[[], list[str]] | None = None,
                           state: LinkState | None = None) -> None:
    """Serve one console connection until it closes (`hello` resumes it)."""
    control = await conn.accept_bi()
    send_stream = control.send()

    async def send(message: dict[str, Any]) -> None:
        await send_stream.write_all(json.dumps(message).encode() + b"\n")

    sessions = getattr(bottles, "sessions", None)
    link = ConsoleLink(bottles, send, agents, state=state,
                       terminals=session_terminals(conn, sessions) if sessions else None)
    await link.hello()
    await link.resume()
    blocks = BlockLink(send, lambda: link.running)

    async def watch() -> None:
        while True:
            await asyncio.sleep(WATCH_SECONDS)
            await link.reap()
            await link.discover()
            await link.push_attention()
            await link.canaries.push()
            await blocks.push()
            await link.push_transcripts()
            await link.push_working()
            await link.audit_link.push()
            await link.library.tick()
            await link.projects.tick()
            await link.push_host_stats_if_due()

    watcher, sampler = asyncio.create_task(watch()), asyncio.create_task(link.metrics.run())
    architect_link = architect_setting.attach(send)  # for `config set` (architect.set)
    try:
        async for line in _read_lines(control.recv()):
            try:
                msg = json.loads(line)
            except ValueError:
                log.warn("remote: dropped a malformed console message")
                continue
            if isinstance(msg, dict):
                await link.take(msg)
    finally:
        architect_setting.detach(architect_link)
        watcher.cancel()
        sampler.cancel()
        link.close()


class _Stopped(Exception):
    """`stop` was set while the link was dialing or serving."""


async def _unless_stopped(coro: Awaitable[Any], stopped: "asyncio.Future[Any]") -> Any:
    """`coro`'s result, or `_Stopped` (with `coro` cancelled) once `stopped`
    resolves. `stopped` is shared and never cancelled here."""
    task = asyncio.ensure_future(coro)
    await asyncio.wait({task, stopped}, return_when=asyncio.FIRST_COMPLETED)
    if task.done():
        return task.result()
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError, Exception):
        await task
    raise _Stopped


async def run(config: RemoteConfig, bottles: Bottles, stop: threading.Event) -> None:
    """Dial the pinned console and serve it, reconnecting until `stop`. A
    `stop` while connected ends the connection at once, so the host
    controller shuts down without waiting on the console."""
    iroh = import_iroh()
    endpoint = await link_relay.bind(iroh, config.url, secret_key())  # the console's relay
    attempt = 0
    state = LinkState()  # the link's agents, across reconnects
    # One waiter for the whole loop: a thread blocked on `stop` per attempt
    # would pile up across reconnects.
    stopped = asyncio.ensure_future(asyncio.to_thread(stop.wait))
    try:
        while not stop.is_set():
            conn = None
            try:
                addr = iroh.EndpointTicket.from_string(config.console_ticket).endpoint_addr()
                conn = await _unless_stopped(endpoint.connect(addr, ALPN), stopped)
                remote = str(conn.remote_id())
                if remote != config.console_node_id:
                    conn.close(_REFUSED, b"unexpected console")
                    raise RemoteError(f"console node id {remote[:10]} isn't the pinned one")
                attempt = 0
                write_status(connected=True, console_node_id=remote)
                log.info("remote: connected to the console")
                await _unless_stopped(serve_connection(conn, bottles, state=state), stopped)
                write_status(connected=False, error="console closed the connection")
            except _Stopped:
                if conn is not None:
                    conn.close(_HOST_STOPPING, b"host controller stopping")
                break
            except Exception as e:  # pylint: disable=broad-exception-caught
                write_status(connected=False, error=str(e)[:300] or type(e).__name__)
                log.debug(f"remote: link down: {e}")
            # A console that no longer knows this host: report it, ask again rarely.
            delay = refused_delay(conn) or BACKOFF_SECONDS[min(attempt, len(BACKOFF_SECONDS) - 1)]
            attempt += 1
            await asyncio.to_thread(stop.wait, delay)
    finally:
        await endpoint.close()


class Supervisor:
    """Runs the link while the pairing enables it, rereading every
    `POLL_SECONDS`."""

    def __init__(self, bottles: Bottles) -> None:
        self._bottles = bottles
        self._closed = threading.Event()
        self._link: tuple[threading.Thread, threading.Event, RemoteConfig] | None = None

    def start(self) -> None:
        threading.Thread(target=self._loop, daemon=True, name="hostctl-remote").start()

    def close(self) -> None:
        self._closed.set()
        self._stop_link()

    def _loop(self) -> None:
        while not self._closed.is_set():
            config = load_config()
            current = self._link[2] if self._link else None
            if config != current:
                self._stop_link()
                if config.enabled and config.console_ticket and config.console_node_id:
                    self._start_link(config)
            self._closed.wait(POLL_SECONDS)

    def _start_link(self, config: RemoteConfig) -> None:
        stop = threading.Event()

        def target() -> None:
            try:
                asyncio.run(run(config, self._bottles, stop))
            except RemoteError as e:
                write_status(connected=False, error=str(e))
                log.warn(f"remote: {e}")

        thread = threading.Thread(target=target, daemon=True, name="hostctl-remote-link")
        self._link = (thread, stop, config)
        thread.start()

    def _stop_link(self) -> None:
        if self._link is None:
            return
        thread, stop, _config = self._link
        stop.set()
        thread.join(timeout=10)
        self._link = None
        write_status(connected=False, error="remote access disabled")


__all__ = [
    "ALPN", "AgentTurns", "ConsoleLink", "ROLE_REMOTE", "Supervisor", "serve_connection",
    "terminal_agent_id",
]
