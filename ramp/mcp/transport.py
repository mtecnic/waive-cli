"""The two ways to reach an MCP server: a spawned process, or an HTTP endpoint.

Both carry JSON-RPC messages; only the framing differs. `MCPClient` correlates
responses to requests by id over whichever transport it is given, so the client is
written once and the server's location is a config detail.

**stdio**: the server is a child process; a message is one line on its stdin or
stdout. **Streamable HTTP** (MCP 2025-03-26): every client message is a POST to one
endpoint, and the server answers each with either a single JSON body or an SSE
stream carrying one or more messages. The server may hand out an `Mcp-Session-Id`
on the initialize response, which then rides on every request; a DELETE with it
ends the session. Bearer tokens come from a `TokenSource` -- a static header, or an
OAuth grant that refreshes itself -- and a 401 is retried once with a fresh token
before it is reported.

Nothing here is the official SDK. The surface ramp needs is small and the SSE
decoder is the one `parse_sse` already uses for providers, minus the OpenAI shape.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any, Protocol

import httpx

from ramp.error.types import ToolError, ToolErrorKind
from ramp.util import install
from ramp.util.env import Passthrough, child_env
from ramp.util.log import get_logger
from ramp.util.proc import release

log = get_logger(__name__)

#: Per-line ceiling for a server's stdout. One JSON-RPC response is one line, and a tool
#: returning a file easily passes asyncio's 64 KiB default.
MAX_LINE_BYTES = 8 * 1024 * 1024
#: The protocol revision that introduced streamable HTTP; sent back as a header once
#: the server has agreed to a version.
HTTP_PROTOCOL_VERSION = "2025-03-26"
SESSION_HEADER = "mcp-session-id"
PROTOCOL_HEADER = "mcp-protocol-version"

#: Yields the bearer for the next request; `None` when the server takes none.
TokenSource = Callable[[], Awaitable[str | None]]


class Transport(Protocol):
    """One connection's framing. `messages` yields every inbound message until the
    connection ends; `send` writes one outbound message."""

    async def start(self) -> None: ...

    async def send(self, message: dict[str, Any]) -> None: ...

    def messages(self) -> AsyncIterator[dict[str, Any]]: ...

    async def close(self) -> None: ...

    @property
    def alive(self) -> bool: ...


def _decode(line: str) -> dict[str, Any] | None:
    try:
        payload = json.loads(line)
    except json.JSONDecodeError:
        return None
    return payload if isinstance(payload, dict) else None


# --- stdio ----------------------------------------------------------------------------


class StdioTransport:
    """A spawned server, one JSON-RPC message per line."""

    def __init__(
        self,
        name: str,
        command: str,
        args: list[str],
        env: dict[str, str],
        *,
        env_passthrough: Passthrough = (),
    ) -> None:
        self.name = name
        self.command = command
        self.args = args
        self.env = env
        self._env_passthrough = env_passthrough
        self.process: asyncio.subprocess.Process | None = None

    @property
    def alive(self) -> bool:
        return self.process is not None and self.process.returncode is None

    async def start(self) -> None:
        try:
            self.process = await asyncio.create_subprocess_exec(
                self.command,
                *self.args,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=child_env(self._env_passthrough, extra=self.env),
                start_new_session=True,  # never share the agent's process group
                # asyncio's StreamReader defaults to 64 KiB per line, and one JSON-RPC
                # response is one line. An MCP tool returning a file or a rendered page
                # routinely exceeds that, and the reader died on it -- see `messages`.
                limit=MAX_LINE_BYTES,
            )
        except (OSError, FileNotFoundError) as exc:
            detail = f"could not start MCP server {self.name!r}: {exc}"
            if isinstance(exc, FileNotFoundError):
                detail += "\n" + install.missing_program(
                    self.command, f"the {self.name!r} MCP server"
                )
            raise ToolError(ToolErrorKind.SERVICE_UNAVAILABLE, detail, source=exc) from exc

    async def send(self, message: dict[str, Any]) -> None:
        if self.process is None or self.process.stdin is None:
            raise ToolError(ToolErrorKind.SERVICE_UNAVAILABLE, "MCP server is not running")
        self.process.stdin.write((json.dumps(message) + "\n").encode())
        await self.process.stdin.drain()

    async def messages(self) -> AsyncIterator[dict[str, Any]]:
        process = self.process
        if process is None or process.stdout is None:
            return
        while True:
            try:
                line = await process.stdout.readline()
            except (ValueError, asyncio.LimitOverrunError) as exc:
                # A line past the buffer limit. This used to escape the loop entirely, so
                # the cleanup never ran: `connected` kept reporting healthy, and every
                # later call sat out the full timeout against a reader that no longer
                # existed. Treated as a closed connection, which is what it is.
                log.warning(
                    "MCP server %r sent a line larger than %d bytes: %s",
                    self.name, MAX_LINE_BYTES, exc,
                )
                return
            if not line:
                return
            message = _decode(line.decode("utf-8", "replace"))
            if message is not None:
                yield message

    async def close(self) -> None:
        process = self.process
        self.process = None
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


# --- streamable HTTP ------------------------------------------------------------------


class HttpTransport:
    """One MCP endpoint over streamable HTTP."""

    def __init__(
        self,
        name: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        token_source: TokenSource | None = None,
        client: httpx.AsyncClient | None = None,
        timeout: float = 120.0,
    ) -> None:
        self.name = name
        self.url = url
        self.headers = dict(headers or {})
        self._token_source = token_source
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(timeout=httpx.Timeout(timeout, connect=10.0))
        self._inbox: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        self.session_id: str | None = None
        #: Sent from the first request on -- some servers reject a session-less POST
        #: without it (hermes-agent's finding) -- and replaced by what the server agrees.
        self.protocol_version: str | None = HTTP_PROTOCOL_VERSION
        self._open = False

    @property
    def alive(self) -> bool:
        return self._open

    async def start(self) -> None:
        self._open = True

    async def _headers(self, token: str | None) -> dict[str, str]:
        headers = {
            "content-type": "application/json",
            "accept": "application/json, text/event-stream",
            **self.headers,
        }
        if token:
            headers["authorization"] = f"Bearer {token}"
        if self.session_id:
            headers[SESSION_HEADER] = self.session_id
        if self.protocol_version:
            headers[PROTOCOL_HEADER] = self.protocol_version
        return headers

    async def send(self, message: dict[str, Any]) -> None:
        """POST one message; whatever the server answers with lands in the inbox."""
        if not self._open:
            raise ToolError(ToolErrorKind.SERVICE_UNAVAILABLE, "MCP connection is closed")
        token = await self._token_source() if self._token_source else None
        response = await self._post(message, token)
        if response.status_code == 401 and self._token_source is not None:
            # Once: a token that expired between the check and the request.
            await response.aclose()
            token = await self._token_source()
            response = await self._post(message, token)
        try:
            await self._consume(message, response)
        finally:
            await response.aclose()

    async def _post(self, message: dict[str, Any], token: str | None) -> httpx.Response:
        request = self._client.build_request(
            "POST", self.url, content=json.dumps(message).encode(), headers=await self._headers(token)
        )
        try:
            return await self._client.send(request, stream=True)
        except httpx.HTTPError as exc:
            raise ToolError(
                ToolErrorKind.SERVICE_UNAVAILABLE,
                f"MCP server {self.name!r} unreachable at {self.url}: {exc}",
                source=exc,
            ) from exc

    async def _consume(self, message: dict[str, Any], response: httpx.Response) -> None:
        if response.status_code == 401:
            challenge = response.headers.get("www-authenticate", "")
            raise ToolError(
                ToolErrorKind.PERMISSION_DENIED,
                f"MCP server {self.name!r} refused the credentials (401"
                + (f"; {challenge[:120]}" if challenge else "")
                + f"); run `waive mcp login {self.name}` or set a header",
            )
        if response.status_code == 404 and self.session_id and message.get("method") != "initialize":
            raise ToolError(
                ToolErrorKind.SERVICE_UNAVAILABLE,
                f"MCP server {self.name!r} no longer knows session {self.session_id[:8]}; reconnect",
            )
        if response.status_code >= 400:
            body = (await response.aread()).decode("utf-8", "replace")[:300]
            raise ToolError(
                ToolErrorKind.SERVICE_UNAVAILABLE,
                f"MCP server {self.name!r} answered HTTP {response.status_code}: {body}",
            )
        if message.get("method") == "initialize":
            session = response.headers.get(SESSION_HEADER)
            if session:
                self.session_id = session
        if response.status_code == 202 or "id" not in message:
            # A notification accepted, nothing to read.
            return
        content_type = response.headers.get("content-type", "").split(";")[0].strip()
        if content_type == "text/event-stream":
            async for line in response.aiter_lines():
                stripped = line.strip()
                if stripped.startswith("data:"):
                    decoded = _decode(stripped[5:].strip())
                    if decoded is not None:
                        self._inbox.put_nowait(decoded)
            return
        raw = await response.aread()
        decoded = _decode(raw.decode("utf-8", "replace"))
        if decoded is None:
            raise ToolError(
                ToolErrorKind.SERVICE_UNAVAILABLE,
                f"MCP server {self.name!r} answered with something other than JSON-RPC",
            )
        self._inbox.put_nowait(decoded)

    async def messages(self) -> AsyncIterator[dict[str, Any]]:
        while True:
            message = await self._inbox.get()
            if message is None:
                return
            yield message

    async def close(self) -> None:
        if not self._open:
            return
        self._open = False
        self._inbox.put_nowait(None)
        if self.session_id:
            with contextlib.suppress(httpx.HTTPError):
                token = await self._token_source() if self._token_source else None
                await self._client.delete(self.url, headers=await self._headers(token), timeout=5.0)
        if self._owns_client:
            await self._client.aclose()
