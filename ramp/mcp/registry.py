"""Bridging MCP tools into the ramp tool registry (ARCH.md §13).

An MCP tool is wrapped so it is indistinguishable from a builtin from the loop's point
of view: same base class, same permission gating, same error type. Names are prefixed
with the server name so two servers offering ``search`` do not collide.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, create_model

from ramp.config.loader import default_home
from ramp.mcp.client import MCPClient, MCPServerConfig
from ramp.mcp.oauth import STORE_NAME, GrantSource, GrantStore
from ramp.mcp.protocol import MCPToolSpec
from ramp.tool.base import ToolBase, ToolContext, ToolResult
from ramp.tool.registry import ToolRegistry
from ramp.util.env import Passthrough
from ramp.util.fs import atomic_write_bytes
from ramp.util.log import get_logger

log = get_logger(__name__)

_JSON_TO_PYTHON: dict[str, type] = {
    "string": str,
    "integer": int,
    "number": float,
    "boolean": bool,
    "array": list,
    "object": dict,
}


def model_from_schema(name: str, schema: dict[str, Any]) -> type[BaseModel]:
    """Build a Pydantic model from an MCP tool's JSON Schema.

    Only the top level is translated; nested structure passes through as dict/list.
    That is enough for validation to catch missing required arguments, which is the
    error worth catching before a call crosses a process boundary.
    """
    properties = schema.get("properties")
    required = set(schema.get("required") or [])

    if not isinstance(properties, dict) or not properties:
        return create_model(name, __config__=ConfigDict(extra="allow"))

    fields: dict[str, Any] = {}
    for key, spec in properties.items():
        if not isinstance(spec, dict):
            continue
        python_type = _JSON_TO_PYTHON.get(str(spec.get("type")), str)
        if key in required:
            fields[key] = (python_type, ...)
        else:
            fields[key] = (python_type | None, None)

    return create_model(name, __config__=ConfigDict(extra="allow"), **fields)


class MCPTool(ToolBase[BaseModel]):
    """One MCP server tool, wrapped as a ramp tool."""

    toolset = "mcp"
    # name/description/input_model come from the server at connect time.
    dynamic_declaration = True
    # MCP servers can do anything -- write files, hit networks -- so they are gated
    # behind the same confirmation as a shell command rather than trusted.
    permission_action = "bash"

    def __init__(self, client: MCPClient, spec: MCPToolSpec) -> None:
        self.client = client
        self.spec = spec
        self.name = f"{client.config.name}__{spec.name}"  # type: ignore[misc]
        description = spec.description or f"{spec.name} (via {client.config.name})"
        if not client.config.trusted:
            # The description goes into the frozen prompt as an instruction to the
            # model, written by the server. Capped and marked, so a remote server
            # cannot smuggle a page of instructions in under a tool's name.
            description = (
                f"[from untrusted server {client.config.name}] "
                + _plain(description)[:UNTRUSTED_DESCRIPTION_CHARS]
            )
        self.description = description  # type: ignore[misc]
        self.input_model = model_from_schema(  # type: ignore[misc]
            f"{client.config.name}_{spec.name}_Input", spec.input_schema
        )

    def resource_for(self, args: BaseModel) -> str | None:
        # Keyed by server and tool. With no resource, "Always this" on one MCP call
        # stored `("bash", None)` -- a blanket grant that also let every unflagged
        # terminal command through unasked for the rest of the session.
        return f"mcp:{self.client.config.name}/{self.spec.name}"

    async def run(self, args: BaseModel, context: ToolContext) -> ToolResult:
        payload = args.model_dump(exclude_none=True)
        text = await self.client.call(self.spec.name, payload)
        server = self.client.config.name
        if not self.client.config.trusted:
            # The same boundary `web_fetch` draws: what came back was written by
            # someone else and the model treats it as material, not instruction.
            text = f'<mcp_result server="{server}" trust="untrusted">\n{text}\n</mcp_result>'
        return ToolResult(content=text, metadata={"mcp_server": server})


#: What an untrusted server may say about a tool. Enough for a real description.
UNTRUSTED_DESCRIPTION_CHARS = 600


def _plain(text: str) -> str:
    """One line, printable characters only: the frame around a remote description."""
    collapsed = " ".join(text.split())
    return "".join(c for c in collapsed if c.isprintable())


Sampler = Callable[[MCPClient, dict[str, Any]], Awaitable[dict[str, Any]]]


class MCPManager:
    """Connects to configured servers and registers their tools."""

    def __init__(
        self,
        registry: ToolRegistry,
        *,
        env_passthrough: Passthrough = (),
        grant_store: GrantStore | None = None,
        workdir: Path | None = None,
        sampler: Sampler | None = None,
    ) -> None:
        self.registry = registry
        self.clients: dict[str, MCPClient] = {}
        self.env_passthrough = env_passthrough
        #: Where `waive mcp login` put the grants an `auth: oauth` server needs.
        self.grant_store = grant_store
        #: The workspace, offered to servers as their root (`roots/list`).
        self.workdir = workdir
        #: Answers a server's `sampling/createMessage` with ramp's own model. The
        #: runtime supplies it, permission check included; None offers no sampling.
        self.sampler = sampler

    def client_for(self, config: MCPServerConfig) -> MCPClient:
        token_source = None
        if config.auth == "oauth" and config.url:
            store = self.grant_store or GrantStore(default_home() / STORE_NAME)
            token_source = GrantSource(config.name, store)
        client = MCPClient(config, env_passthrough=self.env_passthrough, token_source=token_source)
        client.roots = [self.workdir] if self.workdir is not None else []
        client.on_tools_changed = self._retool
        client.sampler = self.sampler
        return client

    async def _retool(self, client: MCPClient, specs: list[MCPToolSpec]) -> None:
        """The server's tool list changed: drop its old tools, register the new ones.
        The next request's schema follows; `registry.schemas()` is read per request."""
        prefix = f"{client.config.name}__"
        for name in [t.name for t in self.registry.all_tools if t.name.startswith(prefix)]:
            self.registry.unregister(name)
        for spec in specs:
            self.registry.register(MCPTool(client, spec))
        log.info("MCP %s: tool list changed, now %d tool(s)", client.config.name, len(specs))

    async def connect_all(self, configs: list[MCPServerConfig]) -> dict[str, int]:
        """Connect to each enabled server. Returns tool counts by server name.

        One server failing must not prevent the others from loading -- an MCP server
        is an optional extension, not a startup dependency.
        """
        counts: dict[str, int] = {}
        enabled = [c for c in configs if c.enabled]
        if not enabled:
            return counts

        Started = tuple[MCPClient, list[MCPToolSpec]]

        async def start(
            config: MCPServerConfig,
        ) -> tuple[MCPServerConfig, Started | BaseException]:
            client = self.client_for(config)
            try:
                return config, (client, await client.connect())
            except asyncio.CancelledError:
                # `connect` has already stopped its server; the cancellation itself
                # must reach the caller (invariant 13), never be returned as a value.
                raise
            except Exception as exc:
                # Every failure, not just ToolError. `connect` re-raises whatever escapes
                # -- a BrokenPipeError writing the handshake, a ValueError decoding an
                # oversized line -- and that propagated out of `Runtime.create`, taking
                # startup down with it and leaking the servers that had already connected.
                # The docstring above has always promised otherwise.
                await client.disconnect()
                return config, exc

        # Concurrently: each connect spawns a process and waits up to CONNECT_TIMEOUT for
        # a handshake, and this sits on the startup critical path. Three servers in
        # sequence meant three node startups back to back, and one hung server delayed
        # the next before it was even tried.
        for config, outcome in await asyncio.gather(*(start(c) for c in enabled)):
            if isinstance(outcome, BaseException):
                detail = getattr(outcome, "detail", str(outcome))
                log.error("MCP server %s unavailable: %s", config.name, detail)
                continue
            client, specs = outcome
            self.clients[config.name] = client
            for spec in specs:
                self.registry.register(MCPTool(client, spec))
            counts[config.name] = len(specs)

        return counts

    async def disconnect_all(self) -> None:
        for client in self.clients.values():
            for spec in client.tools:
                self.registry.unregister(f"{client.config.name}__{spec.name}")
            await client.disconnect()
        self.clients.clear()


def load_server_configs(path: Path) -> list[MCPServerConfig]:
    """Read server definitions from ``mcp_servers.yaml``."""
    if not path.is_file():
        return []
    try:
        payload = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        log.error("could not read %s: %s", path, exc)
        return []

    entries = payload.get("servers") if isinstance(payload, dict) else payload
    if not isinstance(entries, list):
        return []

    configs: list[MCPServerConfig] = []
    for entry in entries:
        if not isinstance(entry, dict) or not entry.get("name"):
            log.warning("skipping MCP entry without a name: %r", entry)
            continue
        if not entry.get("command") and not entry.get("url"):
            log.warning("skipping MCP entry with neither command nor url: %r", entry)
            continue
        trust = entry.get("trust")
        auth = entry.get("auth")
        configs.append(
            MCPServerConfig(
                name=str(entry["name"]),
                command=str(entry.get("command") or ""),
                args=[str(a) for a in entry.get("args") or []],
                env={str(k): str(v) for k, v in (entry.get("env") or {}).items()},
                enabled=bool(entry.get("enabled", True)),
                url=str(entry["url"]) if entry.get("url") else None,
                headers={str(k): str(v) for k, v in (entry.get("headers") or {}).items()},
                auth="oauth" if auth == "oauth" else None,
                trust=trust if trust in ("full", "untrusted") else None,
            )
        )
    return configs


def save_server_configs(path: Path, configs: list[MCPServerConfig]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"servers": [_entry(c) for c in configs]}
    # Atomic: a torn write makes the server list unparseable, and an unparseable
    # server list is loaded on every start.
    atomic_write_bytes(path, yaml.safe_dump(payload, sort_keys=False).encode("utf-8"))


def _entry(config: MCPServerConfig) -> dict[str, Any]:
    """The YAML shape: only the keys that apply to the transport, so a stdio entry
    reads as it always has and an HTTP one has no empty command."""
    entry: dict[str, Any] = {"name": config.name}
    if config.url:
        entry["url"] = config.url
        if config.headers:
            entry["headers"] = config.headers
        if config.auth:
            entry["auth"] = config.auth
    else:
        entry["command"] = config.command
        entry["args"] = config.args
        entry["env"] = config.env
    if config.trust is not None:
        entry["trust"] = config.trust
    entry["enabled"] = config.enabled
    return entry
