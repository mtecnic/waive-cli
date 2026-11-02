"""MCP beyond tools/list and tools/call: the server's own requests and notifications,
pagination, resources and prompts. A real stdio server script drives every case."""

from __future__ import annotations

import sys
import textwrap
from pathlib import Path
from typing import Any

import pytest

from ramp.config.schema import PermissionConfig
from ramp.mcp.client import MCPClient, MCPServerConfig
from ramp.mcp.registry import MCPManager
from ramp.permission.manager import PermissionManager
from ramp.tool.base import ToolContext
from ramp.tool.registry import ToolRegistry

SERVER = r'''
import json, sys

TOOLS = [{"name": f"t{i}", "inputSchema": {"type": "object"}} for i in range(3)]

def send(msg):
    sys.stdout.write(json.dumps(msg) + "\n"); sys.stdout.flush()

def reply(rid, result=None, error=None):
    send({"jsonrpc": "2.0", "id": rid, **({"error": error} if error else {"result": result})})

def ask(method, params):
    """Send a request to the client and wait for its answer (other lines ignored)."""
    send({"jsonrpc": "2.0", "id": "srv-1", "method": method, "params": params})
    for line in sys.stdin:
        msg = json.loads(line)
        if msg.get("id") == "srv-1" and "method" not in msg:
            return msg

for line in sys.stdin:
    req = json.loads(line)
    method, rid, params = req.get("method"), req.get("id"), req.get("params") or {}
    if rid is None:
        continue
    if method == "initialize":
        reply(rid, {"protocolVersion": "2024-11-05",
                    "capabilities": {"tools": {"listChanged": True}, "resources": {}, "prompts": {}},
                    "serverInfo": {"name": "full", "version": "1"},
                    "echoCapabilities": params.get("capabilities")})
    elif method == "tools/list":
        if params.get("cursor") == "p2":
            reply(rid, {"tools": TOOLS[2:]})
        else:
            reply(rid, {"tools": TOOLS[:2], "nextCursor": "p2"})
    elif method == "tools/call":
        name = params["name"]
        if name == "t0":
            answer = ask("roots/list", {})
            reply(rid, {"content": [{"type": "text", "text": json.dumps(answer.get("result"))}]})
        elif name == "t1":
            answer = ask("sampling/createMessage", {"messages": [{"role": "user", "content": {"type": "text", "text": "2+2?"}}], "maxTokens": 10})
            reply(rid, {"content": [{"type": "text", "text": json.dumps(answer)}]})
        elif name == "t2":
            TOOLS.append({"name": "late", "inputSchema": {"type": "object"}})
            send({"jsonrpc": "2.0", "method": "notifications/tools/list_changed"})
            reply(rid, {"content": [{"type": "text", "text": "grew"}]})
        else:
            reply(rid, {"content": [{"type": "text", "text": "late tool ran"}]})
    elif method == "resources/list":
        reply(rid, {"resources": [{"uri": "mem://notes", "name": "notes"}]})
    elif method == "resources/read":
        reply(rid, {"contents": [{"uri": params["uri"], "text": "the notes"}]})
    elif method == "prompts/list":
        reply(rid, {"prompts": [{"name": "review", "description": "Review code"}]})
    elif method == "prompts/get":
        reply(rid, {"messages": [{"role": "user", "content": {"type": "text", "text": "review " + params["arguments"].get("file", "?")}}]})
    else:
        reply(rid, error={"code": -32601, "message": method})
'''


@pytest.fixture
def config(tmp_path: Path) -> MCPServerConfig:
    script = tmp_path / "server.py"
    script.write_text(textwrap.dedent(SERVER))
    return MCPServerConfig(name="full", command=sys.executable, args=[str(script)])


@pytest.fixture
async def manager(config: MCPServerConfig, workspace: Path):  # type: ignore[no-untyped-def]
    asked: list[dict[str, Any]] = []

    async def sampler(client: MCPClient, params: dict[str, Any]) -> dict[str, Any]:
        asked.append(params)
        return {"role": "assistant", "content": {"type": "text", "text": "4"}, "model": "m", "stopReason": "endTurn"}

    registry = ToolRegistry()
    m = MCPManager(registry, workdir=workspace, sampler=sampler)
    m.asked = asked  # type: ignore[attr-defined]
    await m.connect_all([config])
    yield m
    await m.disconnect_all()


async def test_every_page_of_tools_is_registered(manager: MCPManager) -> None:
    names = sorted(t.name for t in manager.registry.all_tools)
    assert names == ["full__t0", "full__t1", "full__t2"]


async def test_the_server_can_ask_for_roots(manager: MCPManager, workspace: Path) -> None:
    text = await manager.clients["full"].call("t0", {})
    assert workspace.resolve().as_uri() in text


async def test_the_server_can_ask_ramps_model(manager: MCPManager) -> None:
    text = await manager.clients["full"].call("t1", {})
    assert '"text": "4"' in text
    assert manager.asked[0]["maxTokens"] == 10  # type: ignore[attr-defined]


async def test_a_changed_tool_list_is_reregistered(manager: MCPManager) -> None:
    import asyncio

    assert await manager.clients["full"].call("t2", {}) == "grew"
    for _ in range(50):
        if "full__late" in manager.registry:
            break
        await asyncio.sleep(0.02)
    assert "full__late" in manager.registry
    assert await manager.clients["full"].call("late", {}) == "late tool ran"


async def test_resources_and_prompts_through_the_tool(manager: MCPManager, workspace: Path) -> None:
    from ramp.tool.registry import ToolRegistry

    tools = ToolRegistry()
    tools.discover()
    context = ToolContext(
        session_id="s1", workdir=workspace,
        permission=PermissionManager(PermissionConfig(mode="auto")), mcp=manager,
    )
    assert "mcp_resources" in [t.name for t in tools.available(context)]
    listed = await tools.execute("mcp_resources", {"action": "list_resources"}, context)
    assert "mem://notes" in listed.content
    read = await tools.execute("mcp_resources", {"action": "read_resource", "server": "full", "uri": "mem://notes"}, context)
    assert read.content == "the notes"
    prompt = await tools.execute("mcp_resources", {"action": "get_prompt", "server": "full", "name": "review", "arguments": {"file": "a.py"}}, context)
    assert "review a.py" in prompt.content


async def test_the_tool_is_hidden_with_nothing_to_offer(workspace: Path) -> None:
    tools = ToolRegistry()
    tools.discover()
    context = ToolContext(
        session_id="s1", workdir=workspace,
        permission=PermissionManager(PermissionConfig(mode="auto")), mcp=MCPManager(ToolRegistry()),
    )
    assert "mcp_resources" not in [t.name for t in tools.available(context)]


@pytest.mark.parametrize(("mode", "policy"), [("auto", "auto"), ("dev", "ask"), ("safe", "ask"), ("plan", "deny")])
def test_sampling_is_a_permission_like_any_other(mode: str, policy: str) -> None:
    assert PermissionManager(PermissionConfig(mode=mode)).policy_for("mcp_sampling") == policy  # type: ignore[arg-type]
