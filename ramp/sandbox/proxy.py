"""The egress gate for `sandbox.network: allowlist`.

An HTTP proxy -- `CONNECT host:port` for TLS, absolute-URI requests for plain HTTP --
listening on a Unix socket the sandbox can reach while its own network namespace has
no route out. Only hosts in `sandbox.network_allow` get through; every refusal is
recorded so `waive doctor`, the terminal tool and the user can see what was blocked.

Loopback and private addresses are refused unless listed by name: inside the sandbox
`127.0.0.1` is the sandbox's own loopback, and reaching the *host's* through the proxy
would be a way around everything else.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import os
from dataclasses import dataclass, field
from pathlib import Path

from ramp.config.schema import _DEFAULT_ALLOW
from ramp.util.log import get_logger

log = get_logger(__name__)

#: What a fresh allowlist holds: package registries and git hosts, so installs and
#: clones work and little else does. Defined beside the config key it defaults.
DEFAULT_ALLOW: tuple[str, ...] = _DEFAULT_ALLOW
DENIED_BODY = b"Waive sandbox: this host is not in sandbox.network_allow\n"
HEADER_LIMIT = 64 * 1024
UPSTREAM_TIMEOUT = 15.0


def allowed(host: str, rules: tuple[str, ...]) -> bool:
    """`example.com` matches itself; `*.example.com` and `.example.com` match its
    subdomains (not itself); `*` matches everything. Case-insensitive."""
    host = host.strip("[]").lower().rstrip(".")
    for rule in rules:
        rule = rule.lower().strip()
        if rule == "*":
            return True
        if rule.startswith(("*.", ".")):
            suffix = rule[rule.index(".") :]
            if host.endswith(suffix) and host != suffix[1:]:
                return True
        elif host == rule:
            return True
    return False


def _private(host: str) -> bool:
    try:
        address = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return host.lower() in ("localhost", "localhost.localdomain")
    return address.is_loopback or address.is_private or address.is_link_local


@dataclass(slots=True)
class EgressProxy:
    socket_path: Path
    allow: tuple[str, ...]
    denied: list[str] = field(default_factory=list)
    _server: asyncio.AbstractServer | None = None

    async def start(self) -> None:
        self.socket_path.parent.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(FileNotFoundError):
            self.socket_path.unlink()
        self._server = await asyncio.start_unix_server(self._serve, path=str(self.socket_path))
        os.chmod(self.socket_path, 0o600)
        log.info("sandbox egress proxy on %s (%d rule(s))", self.socket_path, len(self.allow))

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
            with contextlib.suppress(Exception):
                await self._server.wait_closed()
            self._server = None
        with contextlib.suppress(FileNotFoundError):
            self.socket_path.unlink()

    def permits(self, host: str) -> bool:
        if _private(host) and not any(rule.lower() == host.lower() for rule in self.allow):
            return False
        return allowed(host, self.allow)

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = await reader.readuntil(b"\r\n\r\n")
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, ConnectionError):
            writer.close()
            return
        if len(head) > HEADER_LIMIT:
            await _refuse(writer, 431, b"headers too large\n")
            return
        first, _, rest = head.partition(b"\r\n")
        try:
            method, target, version = first.decode("latin-1").split(" ", 2)
        except ValueError:
            await _refuse(writer, 400, b"bad request line\n")
            return
        if method.upper() == "CONNECT":
            host, _, port = target.rpartition(":")
            await self._tunnel(reader, writer, host, int(port or 443), head=None)
            return
        if not target.startswith("http://"):
            await _refuse(writer, 400, b"a proxy request needs an absolute http:// URL\n")
            return
        authority, _, path = target[len("http://") :].partition("/")
        host, _, port = authority.rpartition(":") if ":" in authority else (authority, "", "80")
        request = f"{method} /{path} {version}\r\n".encode("latin-1") + rest
        await self._tunnel(reader, writer, host, int(port or 80), head=request)

    async def _tunnel(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        host: str,
        port: int,
        *,
        head: bytes | None,
    ) -> None:
        if not self.permits(host):
            self.denied.append(host)
            log.info("sandbox egress refused: %s:%d", host, port)
            await _refuse(writer, 403, DENIED_BODY)
            return
        try:
            upstream_reader, upstream_writer = await asyncio.wait_for(
                asyncio.open_connection(host, port), timeout=UPSTREAM_TIMEOUT
            )
        except (OSError, TimeoutError) as exc:
            await _refuse(writer, 502, f"could not reach {host}:{port}: {exc}\n".encode())
            return
        if head is None:
            writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
            await writer.drain()
        else:
            upstream_writer.write(head)
            await upstream_writer.drain()
        await asyncio.gather(
            _pipe(reader, upstream_writer), _pipe(upstream_reader, writer), return_exceptions=True
        )


async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while chunk := await reader.read(65536):
            writer.write(chunk)
            await writer.drain()
    finally:
        with contextlib.suppress(Exception):
            writer.close()


async def _refuse(writer: asyncio.StreamWriter, status: int, body: bytes) -> None:
    reason = {400: "Bad Request", 403: "Forbidden", 431: "Request Header Fields Too Large", 502: "Bad Gateway"}[status]
    writer.write(
        f"HTTP/1.1 {status} {reason}\r\nContent-Type: text/plain\r\nContent-Length: {len(body)}\r\n"
        "Connection: close\r\n\r\n".encode()
        + body
    )
    with contextlib.suppress(Exception):
        await writer.drain()
        writer.close()


__all__ = ["DEFAULT_ALLOW", "EgressProxy", "allowed"]
