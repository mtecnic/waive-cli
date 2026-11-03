"""The Agent Client Protocol (agentclientprotocol.com), spoken by Zed, JetBrains and
VS Code clients: an editor drives ramp as its agent.

Mapping:

- `initialize` -> ramp's capabilities (sessions can be loaded; text, and embedded
  text resources, in prompts).
- `session/new {cwd}` -> a ramp session in that workspace (one runtime per directory).
- `session/load {sessionId, cwd}` -> the stored session, its history replayed as
  `session/update`s.
- `session/prompt` -> one turn. Text streams back as `agent_message_chunk`, thinking
  as `agent_thought_chunk`, each tool call as `tool_call` then `tool_call_update`,
  and the todo list as `plan`. The reply's `stopReason` is the turn's outcome.
- `session/cancel` -> stops the turn; the prompt answers `cancelled`.
- A permission question goes to the client as `session/request_permission`, with
  allow-once, allow-always and reject options.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ramp import __version__
from ramp.cli.headless import EventConsumer
from ramp.cli.runtime import Runtime
from ramp.permission.manager import PermissionRequest
from ramp.server.jsonrpc import Connection, RpcError
from ramp.session import events as ev
from ramp.util.log import get_logger
from ramp.util.rpc import INVALID_PARAMS

log = get_logger(__name__)

ACP_PROTOCOL_VERSION = 1
#: ACP's tool kinds, by ramp tool.
KINDS: dict[str, str] = {
    "read_file": "read", "list_dir": "search", "search_files": "search",
    "session_search": "search", "code_intel": "search", "write_file": "edit",
    "patch": "edit", "skill_write": "edit", "delete_file": "delete",
    "terminal": "execute", "process": "execute", "diagnostics": "execute",
    "web_search": "fetch", "web_fetch": "fetch", "browser": "fetch",
    "todo": "think", "memory": "think", "delegate": "think",
}
RuntimeFactory = Callable[[Path], Awaitable[Runtime]]


@dataclass
class _Session:
    id: str
    runtime: Runtime
    actor: Any
    loop: Any = None
    busy: asyncio.Lock = field(default_factory=asyncio.Lock)


@dataclass
class _Updates(EventConsumer):
    """Turns ramp's events into `session/update` notifications."""

    conn: Connection | None = None
    session_id: str = ""
    workdir: Path | None = None
    _sends: list[asyncio.Task[None]] = field(default_factory=list)

    def handle(self, event: ev.SessionEvent) -> None:
        update = _update_for(event, self.workdir)
        if update is not None and self.conn is not None:
            self._sends.append(
                asyncio.ensure_future(
                    self.conn.notify("session/update", {"sessionId": self.session_id, "update": update})
                )
            )

    async def flush(self) -> None:
        await asyncio.gather(*self._sends, return_exceptions=True)


def _text(content: str) -> dict[str, Any]:
    return {"type": "text", "text": content}


def _update_for(event: ev.SessionEvent, workdir: Path | None) -> dict[str, Any] | None:
    if isinstance(event, ev.TextDeltaEvent):
        return {"sessionUpdate": "agent_message_chunk", "content": _text(event.text)}
    if isinstance(event, ev.ReasoningDeltaEvent):
        return {"sessionUpdate": "agent_thought_chunk", "content": _text(event.text)}
    if isinstance(event, ev.ToolCallStartEvent):
        if not event.arguments:
            return None  # the name-only announcement; the full one follows
        return {
            "sessionUpdate": "tool_call",
            "toolCallId": event.call_id,
            "title": _title(event.name, event.arguments),
            "kind": KINDS.get(event.name, "other"),
            "status": "in_progress",
            "rawInput": event.arguments,
            "locations": _locations(event.arguments, workdir),
        }
    if isinstance(event, ev.ToolResultEvent):
        return {
            "sessionUpdate": "tool_call_update",
            "toolCallId": event.call_id,
            "status": "failed" if event.result.is_error else "completed",
            "content": [{"type": "content", "content": _text(event.result.content[:20_000])}],
        }
    return None


def _title(name: str, arguments: dict[str, Any]) -> str:
    for key in ("command", "path", "pattern", "query", "url"):
        if isinstance(arguments.get(key), str):
            return f"{name}: {arguments[key][:120]}"
    return name


def _locations(arguments: dict[str, Any], workdir: Path | None) -> list[dict[str, Any]]:
    path = arguments.get("path")
    if not isinstance(path, str):
        return []
    full = Path(path) if Path(path).is_absolute() or workdir is None else workdir / path
    return [{"path": str(full)}]


def _prompt_text(blocks: Any) -> str:
    """ACP content blocks as one prompt: text as text, embedded text resources quoted
    with their URI, resource links named."""
    if not isinstance(blocks, list):
        raise RpcError(INVALID_PARAMS, "prompt must be a list of content blocks")
    parts: list[str] = []
    for block in blocks:
        if not isinstance(block, dict):
            continue
        kind = block.get("type")
        if kind == "text" and isinstance(block.get("text"), str):
            parts.append(block["text"])
        elif kind == "resource" and isinstance(block.get("resource"), dict):
            resource = block["resource"]
            if isinstance(resource.get("text"), str):
                parts.append(f"<file uri=\"{resource.get('uri', '')}\">\n{resource['text']}\n</file>")
        elif kind == "resource_link" and block.get("uri"):
            parts.append(f"(see {block['uri']})")
    if not parts:
        raise RpcError(INVALID_PARAMS, "the prompt has no text")
    return "\n\n".join(parts)


class AcpAgent:
    def __init__(self, conn: Connection, *, runtime_factory: RuntimeFactory | None = None) -> None:
        self.conn = conn
        self.runtime_factory = runtime_factory or (lambda cwd: Runtime.create(workdir=cwd))
        self.runtimes: dict[Path, Runtime] = {}
        self.sessions: dict[str, _Session] = {}
        #: The session each runtime is running a prompt for, so its permission question
        #: goes to the right place.
        self._prompting: dict[int, str] = {}
        conn.requests.update({
            "initialize": self.initialize,
            "authenticate": self.authenticate,
            "session/new": self.new_session,
            "session/load": self.load_session,
            "session/prompt": self.prompt,
        })
        conn.notifications["session/cancel"] = self.cancel

    async def initialize(self, params: dict[str, Any]) -> dict[str, Any]:
        return {
            "protocolVersion": ACP_PROTOCOL_VERSION,
            "agentCapabilities": {
                "loadSession": True,
                "promptCapabilities": {"image": False, "audio": False, "embeddedContext": True},
            },
            "authMethods": [],
            "agentInfo": {"name": "waive", "version": __version__},
        }

    async def authenticate(self, params: dict[str, Any]) -> dict[str, Any]:
        return {}

    async def _runtime(self, cwd: Any) -> Runtime:
        if not isinstance(cwd, str) or not Path(cwd).is_absolute():
            raise RpcError(INVALID_PARAMS, "cwd must be an absolute path")
        key = Path(cwd).resolve()
        if key not in self.runtimes:
            runtime = await self.runtime_factory(key)
            runtime.set_confirm_handler(self._asker(runtime))
            self.runtimes[key] = runtime
        return self.runtimes[key]

    def _asker(self, runtime: Runtime) -> Callable[[PermissionRequest], Awaitable[tuple[bool, bool]]]:
        async def ask(request: PermissionRequest) -> tuple[bool, bool]:
            session_id = self._prompting.get(id(runtime), "")
            options = [
                {"optionId": "allow_once", "name": "Allow once", "kind": "allow_once"},
                {"optionId": "allow_always", "name": "Always allow this", "kind": "allow_always"},
                {"optionId": "reject_once", "name": "Reject", "kind": "reject_once"},
            ]
            try:
                answer = await self.conn.request("session/request_permission", {
                    "sessionId": session_id,
                    "toolCall": {
                        "toolCallId": f"permission-{request.tool_name or request.action}",
                        "title": request.describe(),
                        "kind": KINDS.get(request.tool_name or "", "other"),
                        "rawInput": {"detail": request.prompt_detail or ""},
                    },
                    "options": options,
                })
            except Exception as exc:
                log.warning("permission request failed: %s", exc)
                return False, False
            outcome = (answer or {}).get("outcome") or {}
            chosen = outcome.get("optionId") if outcome.get("outcome") == "selected" else None
            return chosen in ("allow_once", "allow_always"), chosen == "allow_always"

        return ask

    async def new_session(self, params: dict[str, Any]) -> dict[str, Any]:
        runtime = await self._runtime(params.get("cwd"))
        session, actor, loop = await runtime.start_session()
        self.sessions[session.id] = _Session(session.id, runtime, actor, loop)
        return {"sessionId": session.id}

    async def load_session(self, params: dict[str, Any]) -> None:
        runtime = await self._runtime(params.get("cwd"))
        wanted = params.get("sessionId")
        if not isinstance(wanted, str) or await runtime.store.get_session(wanted) is None:
            raise RpcError(INVALID_PARAMS, f"no session {wanted!r} in {params.get('cwd')}")
        for message in await runtime.store.get_messages(wanted):
            if message.hidden or not message.content:
                continue
            kind = {"user": "user_message_chunk", "assistant": "agent_message_chunk"}.get(message.role.value)
            if kind:
                await self.conn.notify("session/update", {
                    "sessionId": wanted, "update": {"sessionUpdate": kind, "content": _text(message.content)},
                })
        session, actor, loop = await runtime.start_session(wanted)
        self.sessions[session.id] = _Session(session.id, runtime, actor, loop)
        return None

    async def prompt(self, params: dict[str, Any]) -> dict[str, Any]:
        session = self.sessions.get(str(params.get("sessionId")))
        if session is None:
            raise RpcError(INVALID_PARAMS, "unknown sessionId")
        text = _prompt_text(params.get("prompt"))
        async with session.busy:
            self._prompting[id(session.runtime)] = session.id
            consumer = _Updates(conn=self.conn, session_id=session.id, workdir=session.runtime.workdir)
            try:
                await consumer.run(session.actor, text)
            finally:
                await consumer.flush()
            await self._send_plan(session)
        if consumer.last_cancelled:
            return {"stopReason": "cancelled"}
        if consumer.last_complete is not None and consumer.last_complete.hit_iteration_limit:
            return {"stopReason": "max_turn_requests"}
        if consumer.last_error is not None and consumer.last_complete is None:
            raise RpcError(-32000, str(consumer.last_error.error))
        return {"stopReason": "end_turn"}

    async def _send_plan(self, session: _Session) -> None:
        """The todo list, if the turn kept one, as an ACP plan."""
        todos = getattr(getattr(session.loop, "tool_context", None), "todos", None)
        items = getattr(todos, "items", None) or []
        if not items:
            return
        entries = [
            {"content": text, "priority": "medium", "status": str(state)}
            for text, state in items
        ]
        await self.conn.notify("session/update", {
            "sessionId": session.id, "update": {"sessionUpdate": "plan", "entries": entries},
        })

    async def cancel(self, params: dict[str, Any]) -> None:
        session = self.sessions.get(str(params.get("sessionId")))
        if session is not None:
            await session.actor.request_cancel("cancelled by the client")

    async def close(self) -> None:
        for session in self.sessions.values():
            try:
                await session.actor.stop()
            except Exception:
                log.debug("stopping %s failed", session.id)
        for runtime in self.runtimes.values():
            await runtime.aclose()


async def serve_stdio(runtime_factory: RuntimeFactory | None = None) -> None:
    """`waive acp`: one client, on stdin/stdout."""
    import sys

    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader(limit=16 * 1024 * 1024)
    await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin)
    transport, protocol = await loop.connect_write_pipe(asyncio.streams.FlowControlMixin, sys.stdout)
    writer = asyncio.StreamWriter(transport, protocol, reader, loop)
    conn = Connection(reader, writer)
    agent = AcpAgent(conn, runtime_factory=runtime_factory)
    try:
        await conn.serve()
    finally:
        await agent.close()


async def serve_socket(path: Path, runtime_factory: RuntimeFactory | None = None) -> None:
    """`waive serve`: any number of clients on a Unix socket, each its own agent."""
    import contextlib
    import os

    path.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(FileNotFoundError):
        path.unlink()

    async def client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        conn = Connection(reader, writer)
        agent = AcpAgent(conn, runtime_factory=runtime_factory)
        try:
            await conn.serve()
        finally:
            await agent.close()
            writer.close()

    server = await asyncio.start_unix_server(client, path=str(path), limit=16 * 1024 * 1024)
    os.chmod(path, 0o600)
    log.info("waive serve listening on %s", path)
    async with server:
        await server.serve_forever()


__all__ = ["AcpAgent", "serve_socket", "serve_stdio"]
