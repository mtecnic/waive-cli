"""OAuth for MCP servers: the grant the server itself publishes how to obtain.

The MCP authorization spec (2025-03-26, tightened 2025-06-18) is OAuth 2.1 with
discovery and dynamic client registration, so any client can log in to any server
without a pre-shared client id: the server's `/.well-known/oauth-protected-resource`
names its authorization server, the authorization server's
`/.well-known/oauth-authorization-server` names its endpoints, `POST /register` hands
out a client id, and then it is the ordinary authorization-code flow with PKCE, a
loopback redirect, and a refresh token. That is a grant the resource owner makes to
*ramp*, through the server's own registration -- the opposite of borrowing another
client's id -- and it is the only OAuth this module speaks.

`waive mcp login <name>` runs the flow once and stores the grant in
`~/.ramp/mcp_auth.json` (mode 0600). At runtime `GrantSource` hands the HTTP
transport a valid bearer, refreshing a few minutes before expiry; when the refresh
is refused, the error names the command that fixes it.

The dynamic-registration request body follows opencode's MCP client
(github.com/anomalyco/opencode, MIT).
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import secrets
import time
import webbrowser
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

import httpx

from ramp.error.types import ToolError, ToolErrorKind
from ramp.util.fs import atomic_write_bytes
from ramp.util.log import get_logger

log = get_logger(__name__)

PROTECTED_RESOURCE_PATH = "/.well-known/oauth-protected-resource"
AUTH_SERVER_PATH = "/.well-known/oauth-authorization-server"
CLIENT_NAME = "waive"
#: Loopback, ephemeral port: the redirect the authorization server is told about.
CALLBACK_HOST = "127.0.0.1"
CALLBACK_PATH = "/callback"
#: How long the browser step may take before the login is abandoned.
LOGIN_TIMEOUT = 300.0
#: Renew this far ahead of expiry.
REFRESH_AHEAD_SECONDS = 120.0
STORE_NAME = "mcp_auth.json"


@dataclass(slots=True)
class Grant:
    """One server's registration and tokens."""

    server: str
    resource: str
    token_endpoint: str
    client_id: str
    client_secret: str | None = None
    access_token: str = ""
    refresh_token: str | None = None
    #: Epoch seconds; 0 means unknown, treated as expired.
    expires_at: float = 0.0
    scope: str | None = None

    def expiring(self, now: float | None = None) -> bool:
        return (now if now is not None else time.time()) >= self.expires_at - REFRESH_AHEAD_SECONDS


@dataclass(slots=True)
class ServerMetadata:
    authorization_endpoint: str
    token_endpoint: str
    registration_endpoint: str | None = None
    scopes_supported: list[str] = field(default_factory=list)
    code_challenge_methods: list[str] = field(default_factory=lambda: ["S256"])


# --- the store -------------------------------------------------------------------------


class GrantStore:
    """`~/.ramp/mcp_auth.json`: grants by server name, never world-readable."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def load(self, server: str) -> Grant | None:
        entry = self._all().get(server)
        if not isinstance(entry, dict):
            return None
        try:
            return Grant(**entry)
        except TypeError:
            return None

    def save(self, grant: Grant) -> None:
        entries = self._all()
        entries[grant.server] = asdict(grant)
        self._write(entries)

    def forget(self, server: str) -> bool:
        entries = self._all()
        if server not in entries:
            return False
        del entries[server]
        self._write(entries)
        return True

    def _all(self) -> dict[str, Any]:
        try:
            payload = json.loads(self.path.read_text())
        except (OSError, ValueError):
            return {}
        return payload if isinstance(payload, dict) else {}

    def _write(self, entries: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_bytes(self.path, json.dumps(entries, indent=2).encode())
        os.chmod(self.path, 0o600)


# --- discovery -------------------------------------------------------------------------


def _origin(url: str) -> str:
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc, "", "", ""))


async def discover(client: httpx.AsyncClient, server_url: str) -> tuple[str, ServerMetadata]:
    """The authorization server for `server_url` and its endpoints.

    RFC 9728 first (the resource says who authorizes it), then RFC 8414 on that
    server; a server that publishes neither is assumed to authorize itself at the
    conventional paths, which is what the MCP spec's fallback says.
    """
    origin = _origin(server_url)
    resource = server_url
    authorization_server = origin
    doc = await _json(client, f"{origin}{PROTECTED_RESOURCE_PATH}")
    if doc is not None:
        servers = doc.get("authorization_servers")
        if isinstance(servers, list) and servers and isinstance(servers[0], str):
            authorization_server = servers[0].rstrip("/")
        if isinstance(doc.get("resource"), str):
            resource = doc["resource"]

    meta = await _json(client, f"{authorization_server}{AUTH_SERVER_PATH}")
    if meta is None:
        # RFC 8414 also allows the path to be inserted after the well-known segment
        # for an issuer with a path component; try that before assuming defaults.
        parts = urlsplit(authorization_server)
        if parts.path and parts.path != "/":
            meta = await _json(client, f"{_origin(authorization_server)}{AUTH_SERVER_PATH}{parts.path}")
    if meta is None:
        return resource, ServerMetadata(
            authorization_endpoint=f"{authorization_server}/authorize",
            token_endpoint=f"{authorization_server}/token",
            registration_endpoint=f"{authorization_server}/register",
        )
    return resource, ServerMetadata(
        authorization_endpoint=str(meta.get("authorization_endpoint") or f"{authorization_server}/authorize"),
        token_endpoint=str(meta.get("token_endpoint") or f"{authorization_server}/token"),
        registration_endpoint=(
            str(meta["registration_endpoint"]) if meta.get("registration_endpoint") else None
        ),
        scopes_supported=[str(s) for s in meta.get("scopes_supported") or []],
        code_challenge_methods=[str(m) for m in meta.get("code_challenge_methods_supported") or ["S256"]],
    )


async def _json(client: httpx.AsyncClient, url: str) -> dict[str, Any] | None:
    try:
        response = await client.get(url, headers={"accept": "application/json"})
    except httpx.HTTPError:
        return None
    if response.status_code != 200:
        return None
    try:
        payload = response.json()
    except ValueError:
        return None
    return payload if isinstance(payload, dict) else None


# --- registration and the code flow ----------------------------------------------------


async def register(
    client: httpx.AsyncClient, meta: ServerMetadata, redirect_uri: str
) -> tuple[str, str | None]:
    """Dynamic client registration (RFC 7591): a client id for this ramp.

    A public client -- no secret to keep on a laptop -- with PKCE doing the work a
    secret would. A server that returns one anyway gets it back on the token calls.
    """
    if meta.registration_endpoint is None:
        raise ToolError(
            ToolErrorKind.PERMISSION_DENIED,
            "the authorization server does not register clients; it needs a pre-issued "
            "client id, which Waive does not support yet",
        )
    body = {
        "client_name": CLIENT_NAME,
        "redirect_uris": [redirect_uri],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "none",
    }
    try:
        response = await client.post(meta.registration_endpoint, json=body)
    except httpx.HTTPError as exc:
        raise ToolError(ToolErrorKind.SERVICE_UNAVAILABLE, f"registration failed: {exc}") from exc
    if response.status_code not in (200, 201):
        raise ToolError(
            ToolErrorKind.PERMISSION_DENIED,
            f"registration refused (HTTP {response.status_code}): {response.text[:200]}",
        )
    payload = response.json()
    client_id = payload.get("client_id") if isinstance(payload, dict) else None
    if not isinstance(client_id, str) or not client_id:
        raise ToolError(ToolErrorKind.SERVICE_UNAVAILABLE, "registration returned no client_id")
    secret = payload.get("client_secret")
    return client_id, (secret if isinstance(secret, str) and secret else None)


def pkce_pair() -> tuple[str, str]:
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode()
    digest = hashlib.sha256(verifier.encode()).digest()
    return verifier, base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


def authorize_url(
    meta: ServerMetadata,
    *,
    client_id: str,
    redirect_uri: str,
    challenge: str,
    state: str,
    resource: str,
    scope: str | None,
) -> str:
    params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": state,
        # RFC 8707: the token is for this server and no other.
        "resource": resource,
    }
    if scope:
        params["scope"] = scope
    joiner = "&" if "?" in meta.authorization_endpoint else "?"
    return f"{meta.authorization_endpoint}{joiner}{urlencode(params)}"


class _Callback:
    """A loopback HTTP listener that waits for one redirect and reads its query."""

    def __init__(self, expected_state: str) -> None:
        self._state = expected_state
        self.result: asyncio.Future[dict[str, str]] = asyncio.get_running_loop().create_future()
        self._server: asyncio.AbstractServer | None = None
        self.port = 0

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle, CALLBACK_HOST, 0)
        self.port = self._server.sockets[0].getsockname()[1]

    @property
    def redirect_uri(self) -> str:
        return f"http://{CALLBACK_HOST}:{self.port}{CALLBACK_PATH}"

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            line = await asyncio.wait_for(reader.readline(), timeout=10.0)
            while (await asyncio.wait_for(reader.readline(), timeout=10.0)).strip():
                pass
        except (TimeoutError, OSError):
            writer.close()
            return
        parts = line.decode("utf-8", "replace").split()
        target = parts[1] if len(parts) >= 2 else "/"
        query = {k: v[0] for k, v in parse_qs(urlsplit(target).query).items()}
        if urlsplit(target).path != CALLBACK_PATH or query.get("state") != self._state:
            body = b"Not the login Waive is waiting for."
            status = b"404 Not Found"
        else:
            body = b"Waive is logged in; you can close this tab."
            status = b"200 OK"
            if not self.result.done():
                self.result.set_result(query)
        writer.write(
            b"HTTP/1.1 " + status + b"\r\ncontent-type: text/plain\r\ncontent-length: "
            + str(len(body)).encode() + b"\r\nconnection: close\r\n\r\n" + body
        )
        with_close = writer
        try:
            await with_close.drain()
        finally:
            with_close.close()

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()


async def login(
    server: str,
    server_url: str,
    store: GrantStore,
    *,
    client: httpx.AsyncClient | None = None,
    open_browser: bool = True,
    say: Any = print,
    timeout: float = LOGIN_TIMEOUT,
) -> Grant:
    """The whole flow: discover, register, send the user to the browser, exchange."""
    owns = client is None
    client = client or httpx.AsyncClient(timeout=httpx.Timeout(30.0, connect=10.0))
    callback = _Callback(expected_state=secrets.token_urlsafe(16))
    try:
        resource, meta = await discover(client, server_url)
        await callback.start()
        client_id, client_secret = await register(client, meta, callback.redirect_uri)
        verifier, challenge = pkce_pair()
        scope = " ".join(meta.scopes_supported) or None
        url = authorize_url(
            meta,
            client_id=client_id,
            redirect_uri=callback.redirect_uri,
            challenge=challenge,
            state=callback._state,
            resource=resource,
            scope=scope,
        )
        say(f"Open this URL to log in to {server}:\n  {url}")
        if open_browser:
            with_browser = webbrowser.open(url)
            if not with_browser:
                say("(no browser could be opened; paste the URL into one)")
        try:
            query = await asyncio.wait_for(callback.result, timeout=timeout)
        except TimeoutError:
            raise ToolError(
                ToolErrorKind.TIMEOUT, f"no login within {timeout:.0f}s; run the command again"
            ) from None
        if "error" in query:
            raise ToolError(
                ToolErrorKind.PERMISSION_DENIED,
                f"login refused: {query.get('error_description') or query['error']}",
            )
        grant = Grant(
            server=server,
            resource=resource,
            token_endpoint=meta.token_endpoint,
            client_id=client_id,
            client_secret=client_secret,
            scope=scope,
        )
        await _exchange(
            client,
            grant,
            {
                "grant_type": "authorization_code",
                "code": query.get("code", ""),
                "redirect_uri": callback.redirect_uri,
                "code_verifier": verifier,
            },
        )
        store.save(grant)
        return grant
    finally:
        await callback.close()
        if owns:
            await client.aclose()


async def _exchange(client: httpx.AsyncClient, grant: Grant, form: dict[str, str]) -> None:
    """Token endpoint call (form-encoded, as OAuth requires); writes the grant."""
    body = {**form, "client_id": grant.client_id, "resource": grant.resource}
    if grant.client_secret:
        body["client_secret"] = grant.client_secret
    try:
        response = await client.post(
            grant.token_endpoint, data=body, headers={"accept": "application/json"}
        )
    except httpx.HTTPError as exc:
        raise ToolError(
            ToolErrorKind.SERVICE_UNAVAILABLE, f"token endpoint unreachable: {exc}"
        ) from exc
    if response.status_code != 200:
        raise ToolError(
            ToolErrorKind.PERMISSION_DENIED,
            f"the authorization server refused (HTTP {response.status_code}): "
            f"{response.text[:200]}; run `waive mcp login {grant.server}`",
        )
    payload = response.json()
    token = payload.get("access_token") if isinstance(payload, dict) else None
    if not isinstance(token, str) or not token:
        raise ToolError(ToolErrorKind.SERVICE_UNAVAILABLE, "token response carried no access_token")
    grant.access_token = token
    if isinstance(payload.get("refresh_token"), str):
        grant.refresh_token = payload["refresh_token"]
    lifetime = payload.get("expires_in")
    grant.expires_at = time.time() + (
        float(lifetime) if isinstance(lifetime, (int, float)) else 3600.0
    )


class GrantSource:
    """The `TokenSource` for an OAuth server: a valid bearer, refreshed as needed."""

    def __init__(
        self, server: str, store: GrantStore, *, client: httpx.AsyncClient | None = None
    ) -> None:
        self.server = server
        self.store = store
        self._client = client
        self._lock = asyncio.Lock()

    async def __call__(self) -> str | None:
        async with self._lock:
            grant = self.store.load(self.server)
            if grant is None:
                raise ToolError(
                    ToolErrorKind.PERMISSION_DENIED,
                    f"MCP server {self.server!r} needs a login: run `waive mcp login {self.server}`",
                )
            if not grant.expiring():
                return grant.access_token
            if not grant.refresh_token:
                raise ToolError(
                    ToolErrorKind.PERMISSION_DENIED,
                    f"the login for MCP server {self.server!r} has expired: "
                    f"run `waive mcp login {self.server}`",
                )
            owns = self._client is None
            client = self._client or httpx.AsyncClient(timeout=httpx.Timeout(30.0, connect=10.0))
            try:
                await _exchange(
                    client,
                    grant,
                    {"grant_type": "refresh_token", "refresh_token": grant.refresh_token},
                )
            finally:
                if owns:
                    await client.aclose()
            self.store.save(grant)
            return grant.access_token
