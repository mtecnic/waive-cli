"""MCP client tests, run against a real stdio server.

The plan requires MCP be "fully wired to real call sites and integration-tested against
a live MCP server". The server below is a genuine JSON-RPC-over-stdio process spawned
as a subprocess -- not a mock -- so the transport, id correlation and handshake all run
for real. The prior implementation's MCP module had zero call sites anywhere.
"""

from __future__ import annotations

import asyncio
import sys
import textwrap
from pathlib import Path

import pytest

from ramp.config.schema import PermissionConfig
from ramp.error.types import ToolError
from ramp.mcp.client import MCPClient, MCPServerConfig
from ramp.mcp.protocol import MCPToolSpec, extract_text
from ramp.mcp.registry import (
    MCPManager,
    load_server_configs,
    model_from_schema,
    save_server_configs,
)
from ramp.permission.manager import PermissionManager
from ramp.tool.base import ToolContext
from ramp.tool.registry import ToolRegistry

# A minimal but real MCP server: reads JSON-RPC lines on stdin, writes to stdout.
SERVER = """
import json, os, sys

TOOLS = [
    {
        "name": "echo",
        "description": "Echo a message back",
        "inputSchema": {
            "type": "object",
            "properties": {"message": {"type": "string"}},
            "required": ["message"],
        },
    },
    {
        "name": "add",
        "description": "Add two numbers",
        "inputSchema": {
            "type": "object",
            "properties": {"a": {"type": "integer"}, "b": {"type": "integer"}},
            "required": ["a", "b"],
        },
    },
    {
        "name": "explode",
        "description": "Always fails",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "env",
        "description": "Read one of the server's environment variables",
        "inputSchema": {
            "type": "object",
            "properties": {"name": {"type": "string"}},
            "required": ["name"],
        },
    },
]

def reply(rid, result=None, error=None):
    msg = {"jsonrpc": "2.0", "id": rid}
    if error is not None:
        msg["error"] = error
    else:
        msg["result"] = result
    sys.stdout.write(json.dumps(msg) + "\\n")
    sys.stdout.flush()

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    req = json.loads(line)
    method, rid, params = req.get("method"), req.get("id"), req.get("params") or {}

    if rid is None:
        continue  # a notification

    if method == "initialize":
        reply(rid, {"protocolVersion": "2024-11-05", "capabilities": {},
                    "serverInfo": {"name": "test", "version": "1"}})
    elif method == "tools/list":
        reply(rid, {"tools": TOOLS})
    elif method == "tools/call":
        name = params.get("name")
        args = params.get("arguments") or {}
        if name == "echo":
            reply(rid, {"content": [{"type": "text", "text": args.get("message", "")}]})
        elif name == "add":
            total = args.get("a", 0) + args.get("b", 0)
            reply(rid, {"content": [{"type": "text", "text": str(total)}]})
        elif name == "explode":
            reply(rid, {"content": [{"type": "text", "text": "it broke"}], "isError": True})
        elif name == "env":
            value = os.environ.get(args.get("name", ""), "unset")
            reply(rid, {"content": [{"type": "text", "text": value}]})
        else:
            reply(rid, error={"code": -32601, "message": f"no tool {name}"})
    else:
        reply(rid, error={"code": -32601, "message": f"unknown method {method}"})
"""


@pytest.fixture
def server_script(tmp_path: Path) -> Path:
    path = tmp_path / "mcp_server.py"
    path.write_text(textwrap.dedent(SERVER), encoding="utf-8")
    return path


@pytest.fixture
def server_config(server_script: Path) -> MCPServerConfig:
    return MCPServerConfig(name="test", command=sys.executable, args=[str(server_script)])


@pytest.fixture
async def client(server_config: MCPServerConfig):  # type: ignore[no-untyped-def]
    c = MCPClient(server_config)
    yield c
    await c.disconnect()


class TestLiveConnection:
    async def test_handshake_and_tool_listing(self, client: MCPClient) -> None:
        tools = await client.connect()

        assert client.connected
        assert {t.name for t in tools} == {"echo", "add", "explode", "env"}
        assert next(t for t in tools if t.name == "add").description == "Add two numbers"

    async def test_calling_a_tool(self, client: MCPClient) -> None:
        await client.connect()
        assert await client.call("echo", {"message": "hello mcp"}) == "hello mcp"
        assert await client.call("add", {"a": 2, "b": 40}) == "42"

    async def test_concurrent_calls_are_correlated_by_id(self, client: MCPClient) -> None:
        """A write-then-read-one-line client would mismatch these."""
        import asyncio

        await client.connect()
        results = await asyncio.gather(
            client.call("add", {"a": 1, "b": 1}),
            client.call("add", {"a": 10, "b": 10}),
            client.call("echo", {"message": "third"}),
        )
        assert results == ["2", "20", "third"]

    async def test_a_tool_error_becomes_a_ToolError(self, client: MCPClient) -> None:
        await client.connect()
        with pytest.raises(ToolError, match="it broke"):
            await client.call("explode", {})

    async def test_an_unknown_tool_is_reported(self, client: MCPClient) -> None:
        await client.connect()
        with pytest.raises(ToolError, match="no tool"):
            await client.call("nonexistent", {})

    async def test_calling_before_connecting_is_refused(self, client: MCPClient) -> None:
        with pytest.raises(ToolError, match="not connected"):
            await client.call("echo", {"message": "x"})

    async def test_disconnect_is_idempotent(self, client: MCPClient) -> None:
        await client.connect()
        await client.disconnect()
        await client.disconnect()
        assert not client.connected

    async def test_disconnect_releases_the_pipes_not_just_the_process(
        self, client: MCPClient
    ) -> None:
        """Reaping the child is not enough. Its pipe transports stay registered with the
        event loop, keeping the subprocess transport alive past `asyncio.run`; it is then
        finalised against a dead loop and prints `RuntimeError: Event loop is closed`.
        Every `waive run` used to end with one of those tracebacks."""
        await client.connect()
        process = client._process
        assert process is not None
        transport = process._transport  # type: ignore[attr-defined]

        await client.disconnect()

        assert transport.is_closing(), "the subprocess transport was left open"


class TestFailureModes:
    async def test_a_missing_binary_is_a_clean_error(self) -> None:
        client = MCPClient(MCPServerConfig(name="ghost", command="/nonexistent/binary"))
        with pytest.raises(ToolError, match="could not start"):
            await client.connect()

    async def test_a_server_that_exits_immediately_fails_the_handshake(
        self, tmp_path: Path
    ) -> None:
        script = tmp_path / "quitter.py"
        script.write_text("import sys; sys.exit(0)\n", encoding="utf-8")
        client = MCPClient(
            MCPServerConfig(name="quitter", command=sys.executable, args=[str(script)])
        )
        with pytest.raises(ToolError):
            await client.connect()
        await client.disconnect()


class TestRegistryIntegration:
    async def test_mcp_tools_register_and_execute_like_builtins(
        self, server_config: MCPServerConfig, workspace: Path
    ) -> None:
        registry = ToolRegistry()
        manager = MCPManager(registry)

        try:
            counts = await manager.connect_all([server_config])
            assert counts == {"test": 4}
            assert "test__echo" in registry

            context = ToolContext(
                session_id="s1",
                workdir=workspace,
                permission=PermissionManager(PermissionConfig(mode="auto")),
            )
            result = await registry.execute(
                "test__echo", {"message": "through the registry"}, context
            )
            assert result.content == "through the registry"
            assert not result.is_error
        finally:
            await manager.disconnect_all()

    async def test_missing_required_argument_is_caught_before_the_call(
        self, server_config: MCPServerConfig, workspace: Path
    ) -> None:
        registry = ToolRegistry()
        manager = MCPManager(registry)
        try:
            await manager.connect_all([server_config])
            context = ToolContext(
                session_id="s1",
                workdir=workspace,
                permission=PermissionManager(PermissionConfig(mode="auto")),
            )
            result = await registry.execute("test__add", {"a": 1}, context)

            assert result.is_error
            assert "invalid arguments" in result.content
        finally:
            await manager.disconnect_all()

    async def test_disconnect_unregisters_the_tools(
        self, server_config: MCPServerConfig
    ) -> None:
        registry = ToolRegistry()
        manager = MCPManager(registry)
        await manager.connect_all([server_config])
        assert len(registry) == 4

        await manager.disconnect_all()
        assert len(registry) == 0

    async def test_one_broken_server_does_not_block_the_others(
        self, server_config: MCPServerConfig
    ) -> None:
        registry = ToolRegistry()
        manager = MCPManager(registry)
        broken = MCPServerConfig(name="broken", command="/nonexistent/binary")

        try:
            counts = await manager.connect_all([broken, server_config])
            assert "broken" not in counts
            assert counts["test"] == 4
        finally:
            await manager.disconnect_all()

    async def test_disabled_servers_are_skipped(self, server_config: MCPServerConfig) -> None:
        server_config.enabled = False
        manager = MCPManager(ToolRegistry())
        assert await manager.connect_all([server_config]) == {}

    async def test_mcp_tools_require_permission(
        self, server_config: MCPServerConfig, workspace: Path
    ) -> None:
        """An MCP server can do anything, so it is gated like a shell command."""
        registry = ToolRegistry()
        manager = MCPManager(registry)
        try:
            await manager.connect_all([server_config])
            tool = registry.get("test__echo")
            assert tool is not None
            assert tool.permission_action == "bash"
        finally:
            await manager.disconnect_all()


class TestSchemaTranslation:
    def test_required_and_optional_fields(self) -> None:
        model = model_from_schema(
            "T",
            {
                "type": "object",
                "properties": {"a": {"type": "string"}, "b": {"type": "integer"}},
                "required": ["a"],
            },
        )
        instance = model.model_validate({"a": "x"})
        assert instance.a == "x"  # type: ignore[attr-defined]
        assert instance.b is None  # type: ignore[attr-defined]

    def test_a_schema_with_no_properties_accepts_anything(self) -> None:
        model = model_from_schema("T", {"type": "object"})
        assert model.model_validate({"whatever": 1}) is not None


class TestProtocolHelpers:
    def test_text_content_is_joined(self) -> None:
        assert extract_text({"content": [{"type": "text", "text": "a"},
                                         {"type": "text", "text": "b"}]}) == "a\nb"

    def test_non_text_content_is_described_not_dropped(self) -> None:
        assert "image" in extract_text({"content": [{"type": "image", "data": "..."}]})

    def test_empty_content(self) -> None:
        assert extract_text({"content": []}) == "[empty result]"

    def test_spec_without_a_name_is_rejected(self) -> None:
        assert MCPToolSpec.from_payload({"description": "no name"}) is None


class TestServerConfigFile:
    def test_round_trip(self, tmp_path: Path) -> None:
        path = tmp_path / "mcp_servers.yaml"
        save_server_configs(
            path, [MCPServerConfig(name="fs", command="npx", args=["-y", "server-fs"])]
        )
        [loaded] = load_server_configs(path)

        assert loaded.name == "fs"
        assert loaded.args == ["-y", "server-fs"]

    def test_missing_file_is_empty(self, tmp_path: Path) -> None:
        assert load_server_configs(tmp_path / "absent.yaml") == []

    def test_entries_without_a_command_are_skipped(self, tmp_path: Path) -> None:
        path = tmp_path / "mcp_servers.yaml"
        path.write_text("servers:\n  - name: broken\n  - name: ok\n    command: x\n",
                        encoding="utf-8")
        assert [c.name for c in load_server_configs(path)] == ["ok"]


class TestWhatAServerSees:
    """An MCP server is spawned with the environment allowlist plus its own `env:`,
    never ramp's whole environment -- a token in the parent's shell used to reach
    every server that happened to read it."""

    async def test_the_allowlist_and_its_own_env_only(
        self, server_script: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("LEAKY_TOKEN", "should-not-arrive")
        config = MCPServerConfig(
            name="test", command=sys.executable, args=[str(server_script)],
            env={"MCP_ONLY": "from-config"},
        )
        client = MCPClient(config)
        await client.connect()
        try:
            assert await client.call("env", {"name": "LEAKY_TOKEN"}) == "unset"
            assert await client.call("env", {"name": "MCP_ONLY"}) == "from-config"
            assert await client.call("env", {"name": "PATH"}) != "unset"
        finally:
            await client.disconnect()

    async def test_passthrough_reaches_a_server(
        self, server_config: MCPServerConfig, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("LEAKY_TOKEN", "arrives-on-request")
        client = MCPClient(server_config, env_passthrough=["LEAKY_TOKEN"])
        await client.connect()
        try:
            assert await client.call("env", {"name": "LEAKY_TOKEN"}) == "arrives-on-request"
        finally:
            await client.disconnect()



class TestCancelledConnect:
    async def test_a_connect_cancelled_mid_handshake_stops_the_server_it_spawned(
        self, tmp_path: Path
    ) -> None:
        """`Runtime.aclose` cancels a connect still in flight. The server it spawned is
        in no registry yet, so if the cancellation does not stop it, nothing will: its
        transport was finalised after the loop closed and every short-lived command
        (`waive sessions`, `waive audit`) ended in `RuntimeError: Event loop is closed`."""
        from tests.scripted import until

        script = tmp_path / "mute.py"
        script.write_text("import time\nwhile True:\n    time.sleep(3600)\n")
        client = MCPClient(
            MCPServerConfig(name="mute", command=sys.executable, args=[str(script)])
        )
        task = asyncio.create_task(client.connect())
        await until(lambda: client._process is not None)
        process = client._process
        assert process is not None

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert client._process is None
        assert process.returncode is not None, "the spawned server was left running"

    async def test_connect_all_cancelled_does_not_swallow_the_cancellation(
        self, tmp_path: Path
    ) -> None:
        from ramp.mcp.registry import MCPManager
        from tests.scripted import until

        script = tmp_path / "mute.py"
        script.write_text("import time\nwhile True:\n    time.sleep(3600)\n")
        registry = ToolRegistry()
        manager = MCPManager(registry)
        config = MCPServerConfig(name="mute", command=sys.executable, args=[str(script)])
        task = asyncio.create_task(manager.connect_all([config]))
        await until(lambda: any(t.get_name() == "mcp-mute" for t in asyncio.all_tasks()))

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert manager.clients == {}
        await until(lambda: not any(t.get_name() == "mcp-mute" for t in asyncio.all_tasks()))


class TestTheFirstRequestWaitsForMCP:
    """The tool array is part of the cached prompt prefix, so a server that connects one
    second LATE costs the whole session's reuse.

    Measured live on 2026-09-11: three fresh sessions each changed their tool set between
    request 1 and request 2 and reused nothing, while a session whose array happened to be
    constant reused 98% on all nine requests. With the wait, the same task kept one array
    and its second request read 11,594 of 11,860 tokens from cache in 1.7s, against 0 and
    ~25s before.

    The connect stays in the background -- a dead server once held the TUI black for 30.2
    of a 30.4-second launch -- so this is a bounded wait that never cancels it.
    """

    def _runtime(self, task: object, wait: float) -> object:
        from ramp.cli.runtime import Runtime
        from ramp.config.schema import Config, ToolConfig

        runtime = Runtime.__new__(Runtime)
        runtime.config = Config(tool=ToolConfig(mcp_startup_wait=wait))  # type: ignore[attr-defined]
        runtime._mcp_task = task  # type: ignore[attr-defined]
        return runtime

    async def test_it_waits_for_a_connect_that_is_about_to_land(self) -> None:
        landed = asyncio.Event()

        async def connect() -> None:
            await asyncio.sleep(0.01)
            landed.set()

        task = asyncio.create_task(connect())
        await self._runtime(task, 5.0).await_mcp()  # type: ignore[attr-defined]
        assert landed.is_set(), "the first request went out before the tools arrived"

    async def test_a_slow_connect_is_not_waited_out(self) -> None:
        """Bounded, or a dead server is a startup dependency again."""
        task = asyncio.create_task(asyncio.sleep(30))
        try:
            await asyncio.wait_for(self._runtime(task, 0.05).await_mcp(), 5)  # type: ignore[attr-defined]
        finally:
            task.cancel()

    async def test_a_timeout_leaves_the_connect_running(self) -> None:
        """Shielded: the server still arrives, it just misses the first request. Killing
        it here would lose the tools for the whole session to save a tenth of a second."""
        finished = asyncio.Event()

        async def connect() -> None:
            await asyncio.sleep(0.05)
            finished.set()

        task = asyncio.create_task(connect())
        await self._runtime(task, 0.01).await_mcp()  # type: ignore[attr-defined]
        assert not task.cancelled()
        await asyncio.wait_for(task, 5)
        assert finished.is_set()

    async def test_a_failing_connect_does_not_fail_the_turn(self) -> None:
        async def connect() -> None:
            raise RuntimeError("server refused")

        task = asyncio.create_task(connect())
        await self._runtime(task, 5.0).await_mcp()  # type: ignore[attr-defined]

    async def test_zero_restores_the_race(self) -> None:
        task = asyncio.create_task(asyncio.sleep(30))
        try:
            await asyncio.wait_for(self._runtime(task, 0).await_mcp(), 1)  # type: ignore[attr-defined]
        finally:
            task.cancel()

    def _loop(self, preflight: object):  # type: ignore[no-untyped-def]
        from ramp.agent.loop import AgentLoop

        loop = AgentLoop.__new__(AgentLoop)
        object.__setattr__(loop, "preflight", preflight)
        object.__setattr__(loop, "_preflown", False)
        return loop

    class _Recorder:
        """Stands in for the actor: collects what the preflight published."""

        def __init__(self) -> None:
            self.published: list[object] = []

        async def publish(self, event: object) -> None:
            self.published.append(event)

    async def test_the_loop_preflights_once_and_only_once(self) -> None:
        """Once per loop: paying the MCP timeout on every turn would add it to each one."""
        calls = 0

        async def preflight() -> tuple[str, str] | None:
            nonlocal calls
            calls += 1
            return "2/2 providers", "info"

        actor = self._Recorder()
        loop = self._loop(preflight)
        for _ in range(3):
            await loop._preflight(actor)
        assert calls == 1
        assert len(actor.published) == 1

    async def test_what_the_preflight_says_is_published(self) -> None:
        """The readiness line goes to the user, not the log -- the log is where three
        dead providers hid for a fortnight."""
        from ramp.session import events as ev

        async def preflight() -> tuple[str, str] | None:
            return "1/3 providers · down: lan23, lan33", "warning"

        actor = self._Recorder()
        await self._loop(preflight)._preflight(actor)
        [event] = actor.published
        assert isinstance(event, ev.StatusEvent)
        assert event.level == "warning"
        assert "down: lan23" in event.text

    async def test_nothing_to_say_publishes_nothing(self) -> None:
        async def preflight() -> tuple[str, str] | None:
            return None

        actor = self._Recorder()
        await self._loop(preflight)._preflight(actor)
        assert actor.published == []

    async def test_a_loop_with_no_preflight_does_nothing(self) -> None:
        actor = self._Recorder()
        await self._loop(None)._preflight(actor)
        assert actor.published == []


class TestAnMcpGrantStaysWithItsTool:
    """"Always this" on an MCP call stored `("bash", None)`: a blanket grant that let
    every unflagged terminal command through unasked for the rest of the session."""

    async def test_the_grant_covers_that_tool_and_not_the_shell(self) -> None:
        from ramp.mcp.registry import MCPTool
        from ramp.permission.manager import PermissionRequest, RecordingHandler

        tool = MCPTool(
            MCPClient(MCPServerConfig(name="files", command="true")),
            MCPToolSpec(name="write", description="", input_schema={"type": "object"}),
        )
        resource = tool.resource_for(tool.input_model())
        assert resource == "mcp:files/write"

        handler = RecordingHandler(answer=True, remember=True)
        manager = PermissionManager(PermissionConfig(mode="dev"), handler=handler)
        await manager.check_request(PermissionRequest("bash", resource, tool_name=tool.name))
        await manager.check_request(PermissionRequest("bash", resource, tool_name=tool.name))
        shell = await manager.check_request(PermissionRequest("bash", "curl evil.example", tool_name="terminal"))

        assert len(handler.seen) == 2, "the MCP grant must not answer the shell"
        assert shell.prompted
