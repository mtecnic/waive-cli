"""MCP stdio client (ARCH.md §13).

Speaks JSON-RPC over a spawned process's stdin/stdout. Responses are correlated by id
through a reader task, so several calls can be in flight at once -- a naive
write-then-read-one-line client deadlocks the moment a server sends a notification
between a request and its response.
"""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass, field
from typing import Any

from ramp.error.types import ToolError, ToolErrorKind
from ramp.mcp.protocol import (
    MCPToolSpec,
    Notification,
    Request,
    Response,
    extract_text,
    initialize_params,
)
from ramp.util import install
from ramp.util.env import Passthrough, child_env
from ramp.util.log import get_logger
from ramp.util.proc import release

log = get_logger(__name__)

# 15, not 30: a healthy stdio server initializes in about a second (measured), and a
# cold `npx` fetch fits comfortably. The cost of too-long is real -- a dead server
# used to hold startup for the full window -- while too-short only delays one
# optional extension until the next launch.
CONNECT_TIMEOUT = 15.0
CALL_TIMEOUT = 120.0
#: Per-line ceiling for a server's stdout. One JSON-RPC response is one line, and a tool
#: returning a file easily passes asyncio's 64 KiB default.
MAX_LINE_BYTES = 8 * 1024 * 1024


@dataclass(slots=True)
class MCPServerConfig:
    name: str
    command: str
    args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    enabled: bool = True


class MCPClient:
    """One connection to one MCP server."""

    def __init__(self, config: MCPServerConfig, *, env_passthrough: Passthrough = ()) -> None:
        self.config = config
        self._env_passthrough = env_passthrough
        self.tools: list[MCPToolSpec] = []
        self._process: asyncio.subprocess.Process | None = None
        self._reader: asyncio.Task[None] | None = None
        self._pending: dict[int, asyncio.Future[Response]] = {}
        self._next_id = 0
        self._connected = False

    @property
    def connected(self) -> bool:
        return self._connected and self._process is not None and self._process.returncode is None

    async def connect(self) -> list[MCPToolSpec]:
        """Spawn the server, handshake, and list its tools."""
        try:
            self._process = await asyncio.create_subprocess_exec(
                self.config.command,
                *self.config.args,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=child_env(self._env_passthrough, extra=self.config.env),
                start_new_session=True,  # never share the agent's process group
                # asyncio's StreamReader defaults to 64 KiB per line, and one JSON-RPC
                # response is one line. An MCP tool returning a file or a rendered page
                # routinely exceeds that, and the reader died on it -- see `_read_loop`.
                limit=MAX_LINE_BYTES,
            )
        except (OSError, FileNotFoundError) as exc:
            detail = f"could not start MCP server {self.config.name!r}: {exc}"
            if isinstance(exc, FileNotFoundError):
                detail += "\n" + install.missing_program(
                    self.config.command, f"the {self.config.name!r} MCP server"
                )
            raise ToolError(
                ToolErrorKind.SERVICE_UNAVAILABLE, detail, source=exc
            ) from exc

        self._reader = asyncio.create_task(self._read_loop(), name=f"mcp-{self.config.name}")

        try:
            await self._request("initialize", initialize_params(), timeout=CONNECT_TIMEOUT)
            await self._notify("notifications/initialized")
            result = await self._request("tools/list", {}, timeout=CONNECT_TIMEOUT)
        except BaseException:
            # BaseException, not Exception: a cancellation lands here too -- `aclose`
            # cancels a connect still in flight -- and the server it spawned is not in
            # any registry yet, so nothing else will ever stop it. Left running, its
            # transport was finalised after the loop closed and printed `RuntimeError:
            # Event loop is closed` under every short-lived command (`ramp sessions`).
            await self.disconnect()
            raise

        raw = result.get("tools") if isinstance(result, dict) else None
        self.tools = [
            spec
            for entry in (raw or [])
            if isinstance(entry, dict) and (spec := MCPToolSpec.from_payload(entry)) is not None
        ]
        self._connected = True
        log.info(
            "MCP %s: %d tool(s); %d env name(s) from its config, passthrough %s",
            self.config.name,
            len(self.tools),
            len(self.config.env),
            "all" if self._env_passthrough == "all" else len(self._env_passthrough),
        )
        return self.tools

    async def call(self, name: str, arguments: dict[str, Any]) -> str:
        if not self.connected:
            raise ToolError(
                ToolErrorKind.SERVICE_UNAVAILABLE,
                f"MCP server {self.config.name!r} is not connected",
            )

        result = await self._request(
            "tools/call", {"name": name, "arguments": arguments}, timeout=CALL_TIMEOUT
        )
        if result.get("isError"):
            raise ToolError(ToolErrorKind.EXECUTION_ERROR, extract_text(result))
        return extract_text(result)

    async def disconnect(self) -> None:
        self._connected = False

        if self._reader is not None:
            self._reader.cancel()
            await asyncio.gather(self._reader, return_exceptions=True)
            self._reader = None

        for future in self._pending.values():
            if not future.done():
                future.cancel()
        self._pending.clear()

        process = self._process
        self._process = None
        if process is None:
            return

        # Released whatever happens, including for a server that had already exited on
        # its own -- reaping a child does not close its pipes, and those keep the whole
        # transport alive past `asyncio.run`.
        try:
            if process.returncode is None:
                with contextlib.suppress(ProcessLookupError, OSError):
                    process.terminate()
                try:
                    await asyncio.wait_for(process.wait(), timeout=5.0)
                except TimeoutError:
                    with contextlib.suppress(ProcessLookupError, OSError):
                        process.kill()
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(process.wait(), timeout=5.0)
        finally:
            release(process)

    # --- transport -------------------------------------------------------------------

    async def _request(
        self,
        method: str,
        params: dict[str, Any],
        *,
        timeout: float,
    ) -> dict[str, Any]:
        if self._process is None or self._process.stdin is None:
            raise ToolError(ToolErrorKind.SERVICE_UNAVAILABLE, "MCP server is not running")

        self._next_id += 1
        request = Request(method=method, params=params, id=self._next_id)
        future: asyncio.Future[Response] = asyncio.get_running_loop().create_future()
        self._pending[request.id] = future

        self._process.stdin.write(request.encode())
        await self._process.stdin.drain()

        try:
            response = await asyncio.wait_for(future, timeout=timeout)
        except TimeoutError:
            self._pending.pop(request.id, None)
            raise ToolError(
                ToolErrorKind.TIMEOUT,
                f"MCP server {self.config.name!r} did not answer {method} within "
                f"{timeout:.0f}s",
            ) from None

        if not response.ok:
            raise ToolError(
                ToolErrorKind.EXECUTION_ERROR,
                f"MCP {method} failed: {response.error_message}",
            )
        return response.result or {}

    async def _notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        if self._process is None or self._process.stdin is None:
            return
        self._process.stdin.write(Notification(method, params or {}).encode())
        await self._process.stdin.drain()

    async def _read_loop(self) -> None:
        """Match responses to their pending futures by id."""
        process = self._process
        if process is None or process.stdout is None:
            return

        while True:
            try:
                line = await process.stdout.readline()
            except (ValueError, asyncio.LimitOverrunError) as exc:
                # A line past the buffer limit. This used to escape the loop entirely, so
                # the cleanup below never ran: `_connected` stayed True, `connected` kept
                # reporting healthy, and every later call sat out the full 120-second
                # timeout against a reader that no longer existed. Treated as a closed
                # connection, which is what it is.
                log.warning(
                    "MCP server %r sent a line larger than %d bytes: %s",
                    self.config.name, MAX_LINE_BYTES, exc,
                )
                break
            if not line:
                break

            response = Response.decode(line.decode("utf-8", "replace"))
            if response is None or response.id is None:
                continue  # a notification from the server; nothing to correlate

            future = self._pending.pop(int(response.id), None)
            if future is not None and not future.done():
                future.set_result(response)

        # Server exited: fail everything still waiting rather than hanging.
        for future in self._pending.values():
            if not future.done():
                future.set_exception(
                    ToolError(
                        ToolErrorKind.SERVICE_UNAVAILABLE,
                        f"MCP server {self.config.name!r} closed the connection",
                    )
                )
        self._pending.clear()
        self._connected = False
