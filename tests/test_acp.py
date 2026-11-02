"""The Agent Client Protocol, driven by a scripted client over a socket pair."""

from __future__ import annotations

import asyncio
import socket
from pathlib import Path
from typing import Any

import pytest

from ramp.cli.runtime import Runtime
from ramp.server.acp import AcpAgent
from ramp.server.jsonrpc import Connection
from ramp.testing.scripted import ScriptedProvider, install, scripted_config, text_turn, tool_turn


class Client:
    """The editor side: records every update, answers permission questions."""

    def __init__(self, conn: Connection, *, allow: bool) -> None:
        self.conn = conn
        self.updates: list[dict[str, Any]] = []
        self.asked: list[dict[str, Any]] = []
        self.allow = allow
        conn.notifications["session/update"] = self._update
        conn.requests["session/request_permission"] = self._permission

    async def _update(self, params: dict[str, Any]) -> None:
        self.updates.append(params["update"])

    async def _permission(self, params: dict[str, Any]) -> dict[str, Any]:
        self.asked.append(params)
        choice = "allow_once" if self.allow else "reject_once"
        return {"outcome": {"outcome": "selected", "optionId": choice}}


@pytest.fixture
async def pair(isolated_home: Path, workspace: Path):  # type: ignore[no-untyped-def]
    (isolated_home / "config.yaml").write_text(scripted_config())
    provider = ScriptedProvider()

    async def factory(cwd: Path) -> Runtime:
        runtime = await Runtime.create(workdir=cwd, home=isolated_home)
        install(runtime, provider)
        return runtime

    left, right = socket.socketpair()
    server_reader, server_writer = await asyncio.open_connection(sock=left)
    client_reader, client_writer = await asyncio.open_connection(sock=right)
    server_conn = Connection(server_reader, server_writer)
    agent = AcpAgent(server_conn, runtime_factory=factory)
    client_conn = Connection(client_reader, client_writer)
    tasks = [asyncio.create_task(server_conn.serve()), asyncio.create_task(client_conn.serve())]
    yield client_conn, provider, workspace
    await agent.close()
    for writer in (server_writer, client_writer):
        writer.close()
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


async def test_initialize_says_what_ramp_can_do(pair) -> None:  # type: ignore[no-untyped-def]
    conn, _, _ = pair
    result = await conn.request("initialize", {"protocolVersion": 1, "clientCapabilities": {}})
    assert result["protocolVersion"] == 1
    assert result["agentCapabilities"]["loadSession"] is True


async def test_a_prompt_streams_text_and_tool_calls_and_ends_the_turn(pair) -> None:  # type: ignore[no-untyped-def]
    conn, provider, workspace = pair
    client = Client(conn, allow=True)
    provider.bodies.extend([
        tool_turn(("c1", "write_file", {"path": "notes.md", "content": "hi\n"})),
        text_turn("wrote notes.md"),
    ])
    await conn.request("initialize", {"protocolVersion": 1})
    session = await conn.request("session/new", {"cwd": str(workspace), "mcpServers": []})
    answer = await conn.request("session/prompt", {
        "sessionId": session["sessionId"],
        "prompt": [{"type": "text", "text": "write notes"}],
    })
    assert answer == {"stopReason": "end_turn"}
    kinds = [u["sessionUpdate"] for u in client.updates]
    assert "tool_call" in kinds and "tool_call_update" in kinds and "agent_message_chunk" in kinds
    call = next(u for u in client.updates if u["sessionUpdate"] == "tool_call")
    assert call["kind"] == "edit" and call["locations"][0]["path"].endswith("notes.md")
    text = "".join(u["content"]["text"] for u in client.updates if u["sessionUpdate"] == "agent_message_chunk")
    assert "wrote notes.md" in text
    assert (workspace / "notes.md").read_text() == "hi\n"


async def test_a_permission_question_goes_to_the_client(pair) -> None:  # type: ignore[no-untyped-def]
    conn, provider, workspace = pair
    client = Client(conn, allow=False)
    provider.bodies.extend([
        tool_turn(("c1", "terminal", {"command": "echo hi"})),
        text_turn("it was refused"),
    ])
    session = await conn.request("session/new", {"cwd": str(workspace)})
    await conn.request("session/prompt", {"sessionId": session["sessionId"], "prompt": [{"type": "text", "text": "run it"}]})
    assert len(client.asked) == 1
    assert client.asked[0]["sessionId"] == session["sessionId"]
    assert "echo hi" in client.asked[0]["toolCall"]["title"]
    update = next(u for u in client.updates if u["sessionUpdate"] == "tool_call_update")
    assert update["status"] == "failed", "rejected in the editor, refused in ramp"


async def test_load_replays_the_history(pair) -> None:  # type: ignore[no-untyped-def]
    conn, provider, workspace = pair
    client = Client(conn, allow=True)
    provider.bodies.append(text_turn("first answer"))
    session = await conn.request("session/new", {"cwd": str(workspace)})
    await conn.request("session/prompt", {"sessionId": session["sessionId"], "prompt": [{"type": "text", "text": "first question"}]})
    client.updates.clear()
    await conn.request("session/load", {"sessionId": session["sessionId"], "cwd": str(workspace), "mcpServers": []})
    replay = [(u["sessionUpdate"], u["content"]["text"]) for u in client.updates]
    assert ("user_message_chunk", "first question") in replay
    assert ("agent_message_chunk", "first answer") in replay


async def test_a_relative_cwd_is_refused(pair) -> None:  # type: ignore[no-untyped-def]
    from ramp.server.jsonrpc import RpcError

    conn, _, _ = pair
    with pytest.raises(RpcError, match="absolute"):
        await conn.request("session/new", {"cwd": "relative/dir"})
