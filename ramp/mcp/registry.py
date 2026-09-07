"""Bridging MCP tools into the ramp tool registry (ARCH.md §13).

An MCP tool is wrapped so it is indistinguishable from a builtin from the loop's point
of view: same base class, same permission gating, same error type. Names are prefixed
with the server name so two servers offering ``search`` do not collide.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, create_model

from ramp.mcp.client import MCPClient, MCPServerConfig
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
        self.description = spec.description or f"{spec.name} (via {client.config.name})"  # type: ignore[misc]
        self.input_model = model_from_schema(  # type: ignore[misc]
            f"{client.config.name}_{spec.name}_Input", spec.input_schema
        )

    async def run(self, args: BaseModel, context: ToolContext) -> ToolResult:
        payload = args.model_dump(exclude_none=True)
        text = await self.client.call(self.spec.name, payload)
        return ToolResult(content=text, metadata={"mcp_server": self.client.config.name})


class MCPManager:
    """Connects to configured servers and registers their tools."""

    def __init__(self, registry: ToolRegistry, *, env_passthrough: Passthrough = ()) -> None:
        self.registry = registry
        self.clients: dict[str, MCPClient] = {}
        self.env_passthrough = env_passthrough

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
            client = MCPClient(config, env_passthrough=self.env_passthrough)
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
        if not isinstance(entry, dict) or not entry.get("name") or not entry.get("command"):
            log.warning("skipping MCP entry without a name and command: %r", entry)
            continue
        configs.append(
            MCPServerConfig(
                name=str(entry["name"]),
                command=str(entry["command"]),
                args=[str(a) for a in entry.get("args") or []],
                env={str(k): str(v) for k, v in (entry.get("env") or {}).items()},
                enabled=bool(entry.get("enabled", True)),
            )
        )
    return configs


def save_server_configs(path: Path, configs: list[MCPServerConfig]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "servers": [
            {
                "name": c.name,
                "command": c.command,
                "args": c.args,
                "env": c.env,
                "enabled": c.enabled,
            }
            for c in configs
        ]
    }
    # Atomic: a torn write makes the server list unparseable, and an unparseable
    # server list is loaded on every start.
    atomic_write_bytes(path, yaml.safe_dump(payload, sort_keys=False).encode("utf-8"))
