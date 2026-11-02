"""mcp_resources -- what connected MCP servers offer besides tools.

Resources are things a server lets you read (files, records, pages); prompts are
templates it wants run. Both were invisible: ramp only ever called `tools/list`. Read
results from a server not marked trusted are framed as untrusted content, the same
boundary `web_fetch` and MCP tool results draw.
"""

from __future__ import annotations

import json
from typing import Any, Literal

from pydantic import BaseModel, Field

from ramp.error.types import ToolError, ToolErrorKind
from ramp.tool.base import ToolBase, ToolContext, ToolResult
from ramp.tool.registry import register

LIST_LIMIT = 200


class McpResourcesInput(BaseModel):
    action: Literal["list_resources", "read_resource", "list_prompts", "get_prompt"] = Field(
        description="What to do. list_* take only `server` (optional: every server)."
    )
    server: str | None = Field(default=None, description="The MCP server's name")
    uri: str | None = Field(default=None, description="For read_resource: the resource URI")
    name: str | None = Field(default=None, description="For get_prompt: the prompt's name")
    arguments: dict[str, str] = Field(
        default_factory=dict, description="For get_prompt: its arguments"
    )


class McpResourcesTool(ToolBase[McpResourcesInput]):
    name = "mcp_resources"
    description = (
        "List and read the resources connected MCP servers expose, and list and fetch "
        "their prompts. Use list_resources first to find URIs."
    )
    toolset = "mcp"
    permission_action = "bash"
    input_model = McpResourcesInput

    def offered(self, context: Any) -> bool:
        clients = getattr(getattr(context, "mcp", None), "clients", None) or {}
        return any(
            "resources" in c.server_capabilities or "prompts" in c.server_capabilities
            for c in clients.values()
        )

    def resource_for(self, args: McpResourcesInput) -> str | None:
        return f"mcp:{args.server or '*'}/{args.action}"

    async def run(self, args: McpResourcesInput, context: ToolContext) -> ToolResult:
        manager = context.mcp
        clients = dict(getattr(manager, "clients", {}) or {})
        if not clients:
            raise ToolError(ToolErrorKind.NOT_FOUND, "no MCP server is connected")
        if args.server is not None and args.server not in clients:
            raise ToolError(
                ToolErrorKind.NOT_FOUND,
                f"no connected MCP server named {args.server!r}; connected: {', '.join(sorted(clients))}",
            )
        chosen = {args.server: clients[args.server]} if args.server else clients

        if args.action in ("list_resources", "list_prompts"):
            rows: list[dict[str, object]] = []
            for server, client in sorted(chosen.items()):
                items = await (client.list_resources() if args.action == "list_resources" else client.list_prompts())
                for item in items[:LIST_LIMIT]:
                    keep = ("uri", "name", "description", "mimeType") if args.action == "list_resources" else ("name", "description", "arguments")
                    rows.append({"server": server, **{k: item[k] for k in keep if k in item}})
            if not rows:
                kind = "resources" if args.action == "list_resources" else "prompts"
                return ToolResult(content=f"no {kind} offered by {', '.join(sorted(chosen))}")
            return ToolResult(content=json.dumps(rows, indent=1), metadata={"count": len(rows)})

        if args.server is None:
            raise ToolError(ToolErrorKind.INVALID_ARGS, f"{args.action} needs `server`")
        client = clients[args.server]
        if args.action == "read_resource":
            if not args.uri:
                raise ToolError(ToolErrorKind.INVALID_ARGS, "read_resource needs `uri`")
            text = await client.read_resource(args.uri)
        else:
            if not args.name:
                raise ToolError(ToolErrorKind.INVALID_ARGS, "get_prompt needs `name`")
            text = await client.get_prompt(args.name, args.arguments)
        if not client.config.trusted:
            text = f'<mcp_result server="{args.server}" trust="untrusted">\n{text}\n</mcp_result>'
        return ToolResult(content=text, metadata={"mcp_server": args.server})


register(McpResourcesTool())
