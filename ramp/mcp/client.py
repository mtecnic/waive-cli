"""MCP client (ARCH.md §13).

Speaks JSON-RPC to one server over a `Transport` -- a spawned process or a streamable
HTTP endpoint. Responses are correlated by id through a reader task, so several calls
can be in flight at once; a naive write-then-read-one-line client deadlocks the
moment a server sends a notification between a request and its response.

A server has a trust tier. A process you start on your own machine is `full`; an
endpoint on the network is `untrusted` unless the config says otherwise, and its tool
descriptions are capped and its results are framed as untrusted content, because
both are text the other party wrote and the model will read as instructions.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
from dataclasses import dataclass, field
from typing import Any, Literal

import httpx

from ramp.error.types import ToolError, ToolErrorKind
from ramp.mcp.protocol import (
    MCPToolSpec,
    Notification,
    Request,
    Response,
    extract_text,
    initialize_params,
)
from ramp.mcp.transport import (
    HTTP_PROTOCOL_VERSION,
    HttpTransport,
    StdioTransport,
    TokenSource,
    Transport,
)
from ramp.util.env import Passthrough
from ramp.util.log import get_logger

log = get_logger(__name__)

# 15, not 30: a healthy stdio server initializes in about a second (measured), and a
# cold `npx` fetch fits comfortably. The cost of too-long is real -- a dead server
# used to hold startup for the full window -- while too-short only delays one
# optional extension until the next launch.
CONNECT_TIMEOUT = 15.0
CALL_TIMEOUT = 120.0

Trust = Literal["full", "untrusted"]


@dataclass(slots=True)
class MCPServerConfig:
    name: str
    #: A stdio server: the executable, or empty for an HTTP one.
    command: str = ""
    args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    enabled: bool = True
    #: A streamable-HTTP server's endpoint. Exactly one of `command`/`url` is set.
    url: str | None = None
    #: Static request headers for an HTTP server; a value may be `$ENV:NAME`.
    headers: dict[str, str] = field(default_factory=dict)
    #: `oauth`: a grant obtained with `ramp mcp login`, refreshed as needed.
    auth: Literal["oauth"] | None = None
    #: Unset means the default for the transport: `full` for a process you started,
    #: `untrusted` for an endpoint on the network.
    trust: Trust | None = None

    @property
    def transport_kind(self) -> Literal["stdio", "http"]:
        return "http" if self.url else "stdio"

    @property
    def trusted(self) -> bool:
        if self.trust is not None:
            return self.trust == "full"
        return self.transport_kind == "stdio"


class MCPClient:
    """One connection to one MCP server."""

    def __init__(
        self,
        config: MCPServerConfig,
        *,
        env_passthrough: Passthrough = (),
        transport: Transport | None = None,
        token_source: TokenSource | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.config = config
        self._env_passthrough = env_passthrough
        self._transport: Transport | None = transport
        self._token_source = token_source
        self._http_client = http_client
        self.tools: list[MCPToolSpec] = []
        self._reader: asyncio.Task[None] | None = None
        self._pending: dict[int, asyncio.Future[Response]] = {}
        self._next_id = 0
        self._connected = False

    @property
    def connected(self) -> bool:
        return self._connected and self._transport is not None and self._transport.alive

    @property
    def _process(self) -> asyncio.subprocess.Process | None:
        """The stdio server's process, for the tests that watch it."""
        transport = self._transport
        return transport.process if isinstance(transport, StdioTransport) else None

    def _build_transport(self) -> Transport:
        config = self.config
        if config.url:
            return HttpTransport(
                config.name,
                config.url,
                headers=_resolved_headers(config.headers),
                token_source=self._token_source,
                client=self._http_client,
                timeout=CALL_TIMEOUT,
            )
        return StdioTransport(
            config.name,
            config.command,
            list(config.args),
            dict(config.env),
            env_passthrough=self._env_passthrough,
        )

    async def connect(self) -> list[MCPToolSpec]:
        """Start the transport, handshake, and list the server's tools."""
        if self._transport is None:
            self._transport = self._build_transport()
        transport = self._transport
        await transport.start()
        self._reader = asyncio.create_task(self._read_loop(), name=f"mcp-{self.config.name}")

        try:
            version = HTTP_PROTOCOL_VERSION if self.config.url else None
            result = await self._request(
                "initialize", initialize_params(protocol_version=version), timeout=CONNECT_TIMEOUT
            )
            agreed = result.get("protocolVersion")
            if isinstance(transport, HttpTransport) and isinstance(agreed, str):
                transport.protocol_version = agreed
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
            "MCP %s (%s, %s): %d tool(s); %d env name(s) from its config, passthrough %s",
            self.config.name,
            self.config.transport_kind,
            "trusted" if self.config.trusted else "untrusted",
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

        transport = self._transport
        self._transport = None
        if transport is not None:
            await transport.close()

    # --- transport -------------------------------------------------------------------

    async def _request(
        self,
        method: str,
        params: dict[str, Any],
        *,
        timeout: float,
    ) -> dict[str, Any]:
        transport = self._transport
        if transport is None or not transport.alive:
            raise ToolError(ToolErrorKind.SERVICE_UNAVAILABLE, "MCP server is not running")

        self._next_id += 1
        request = Request(method=method, params=params, id=self._next_id)
        future: asyncio.Future[Response] = asyncio.get_running_loop().create_future()
        self._pending[request.id] = future

        try:
            await transport.send(request.payload())
        except ToolError:
            self._pending.pop(request.id, None)
            raise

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
        transport = self._transport
        if transport is None or not transport.alive:
            return
        with contextlib.suppress(ToolError):
            await transport.send(Notification(method, params or {}).payload())

    async def _read_loop(self) -> None:
        """Match responses to their pending futures by id."""
        transport = self._transport
        if transport is None:
            return

        async for message in transport.messages():
            response = Response.from_payload(message)
            if response is None or response.id is None:
                continue  # a notification from the server; nothing to correlate
            future = self._pending.pop(int(response.id), None)
            if future is not None and not future.done():
                future.set_result(response)

        # Server gone: fail everything still waiting rather than hanging.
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


def _resolved_headers(headers: dict[str, str]) -> dict[str, str]:
    """Static headers with secret references resolved, the way `api_key` is.

    A whole value may be `$ENV:NAME` or `$KEYRING:service/user`; `$ENV:NAME` may also
    sit inside a value (`Bearer $ENV:TOKEN`). An unset reference drops the header
    with a warning rather than sending a literal `$ENV:` to the server.
    """
    from ramp.config.secrets import resolve_api_key

    out: dict[str, str] = {}
    for name, value in headers.items():
        if value.startswith(("$ENV:", "$KEYRING:")) and " " not in value:
            resolved, _source = resolve_api_key(value)
            if resolved:
                out[name] = resolved
            else:
                log.warning("MCP header %s: %s is unset; header not sent", name, value)
            continue
        rendered, missing = _substitute_env(value)
        if missing:
            log.warning("MCP header %s: %s unset; header not sent", name, ", ".join(missing))
            continue
        out[name] = rendered
    return out


def _substitute_env(value: str) -> tuple[str, list[str]]:
    """`$ENV:NAME` occurrences replaced; the names that were unset."""
    missing: list[str] = []

    def substitute(match: re.Match[str]) -> str:
        found = os.environ.get(match.group(1))
        if found is None:
            missing.append(match.group(1))
            return ""
        return found

    return re.sub(r"\$ENV:([A-Za-z_][A-Za-z0-9_]*)", substitute, value), missing
