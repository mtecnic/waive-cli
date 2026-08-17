"""MCP stdio client (ARCH.md §13).

Speaks JSON-RPC over a spawned process's stdin/stdout. Responses are correlated by id
through a reader task, so several calls can be in flight at once -- a naive
write-then-read-one-line client deadlocks the moment a server sends a notification
between a request and its response.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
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
from ramp.util.log import get_logger

log = get_logger(__name__)

CONNECT_TIMEOUT = 30.0
CALL_TIMEOUT = 120.0


@dataclass(slots=True)
class MCPServerConfig:
    name: str
    command: str
    args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    enabled: bool = True


class MCPClient:
    """One connection to one MCP server."""

    def __init__(self, config: MCPServerConfig) -> None:
        self.config = config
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
                env={**os.environ, **self.config.env},
                start_new_session=True,  # never share the agent's process group
            )
        except (OSError, FileNotFoundError) as exc:
            raise ToolError(
                ToolErrorKind.SERVICE_UNAVAILABLE,
                f"could not start MCP server {self.config.name!r}: {exc}",
                source=exc,
            ) from exc

        self._reader = asyncio.create_task(self._read_loop(), name=f"mcp-{self.config.name}")

        try:
            await self._request("initialize", initialize_params(), timeout=CONNECT_TIMEOUT)
            await self._notify("notifications/initialized")
            result = await self._request("tools/list", {}, timeout=CONNECT_TIMEOUT)
        except Exception:
            await self.disconnect()
            raise

        raw = result.get("tools") if isinstance(result, dict) else None
        self.tools = [
            spec
            for entry in (raw or [])
            if isinstance(entry, dict) and (spec := MCPToolSpec.from_payload(entry)) is not None
        ]
        self._connected = True
        log.info("MCP %s: %d tool(s)", self.config.name, len(self.tools))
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
        if process is None or process.returncode is not None:
            return

        with contextlib.suppress(ProcessLookupError, OSError):
            process.terminate()
        try:
            await asyncio.wait_for(process.wait(), timeout=5.0)
        except TimeoutError:
            with contextlib.suppress(ProcessLookupError, OSError):
                process.kill()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(process.wait(), timeout=5.0)

        # Reaping the process is not the same as releasing its pipes. Those stay
        # registered with the event loop as readers, which keeps the whole transport
        # alive past `asyncio.run`; it is then finalised at interpreter shutdown, where
        # its close() calls call_soon on a dead loop and prints
        # `RuntimeError: Event loop is closed` as an ignored-exception traceback. Every
        # `ramp run` ended with one. asyncio offers no public close for a subprocess
        # transport, hence the private attribute.
        transport = getattr(process, "_transport", None)
        if transport is not None:
            with contextlib.suppress(Exception):
                transport.close()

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
            line = await process.stdout.readline()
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
