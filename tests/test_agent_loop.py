"""Agent loop tests.

Scripted providers here serve SSE **bytes** through httpx.MockTransport, so every turn
exercises the real endpoint code, the real SSE parser and the real delta assembler.
That is the seam the plan requires: the previous implementation's fake sat *above* the
parser and yielded ready-made chunk objects, which is why three parser bugs shipped.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest

from ramp.agent.loop import AgentLoop
from ramp.config.schema import Config, PermissionConfig, ProviderConfig
from ramp.context.builder import ContextBuilder
from ramp.file.concurrency import FileStateCache
from ramp.permission.manager import PermissionManager
from ramp.provider.cache import DiscoveryResult
from ramp.provider.endpoint import ModelInfo
from ramp.provider.registry import ProviderRegistry
from ramp.session import events as ev
from ramp.session.actor import SessionActor
from ramp.session.message import Role
from ramp.session.store import SessionStore
from ramp.terminal import TerminalSession
from ramp.tool.base import ToolContext
from ramp.tool.registry import ToolRegistry

# --- scripted SSE provider ---------------------------------------------------------


def chunk(delta: dict, finish: str | None = None) -> str:
    payload = {
        "model": "test",
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
    }
    return f"data: {json.dumps(payload)}\n\n"


def text_turn(text: str) -> bytes:
    return (
        chunk({"role": "assistant", "content": ""})
        + chunk({"content": text})
        + chunk({}, finish="stop")
        + "data: [DONE]\n\n"
    ).encode()


def tool_turn(*calls: tuple[str, str, dict]) -> bytes:
    """Build a turn whose arguments arrive fragmented, as a real server sends them."""
    body = chunk({"role": "assistant", "content": ""})
    for index, (call_id, name, arguments) in enumerate(calls):
        body += chunk(
            {"tool_calls": [{"index": index, "id": call_id, "type": "function",
                             "function": {"name": name}}]}
        )
        encoded = json.dumps(arguments)
        midpoint = max(1, len(encoded) // 2)
        for fragment in (encoded[:midpoint], encoded[midpoint:]):
            body += chunk(
                {"tool_calls": [{"index": index, "function": {"arguments": fragment}}]}
            )
    body += chunk({}, finish="tool_calls") + "data: [DONE]\n\n"
    return body.encode()


class ScriptedProvider:
    """Serves a queue of prepared SSE bodies, recording each request."""

    def __init__(self, *bodies: bytes) -> None:
        self.bodies = list(bodies)
        self.requests: list[dict] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/models":
            return httpx.Response(
                200, json={"data": [{"id": "test", "max_model_len": 100000}]}
            )
        if request.url.path == "/tokenize":
            return httpx.Response(200, json={"count": 100})

        self.requests.append(json.loads(request.content))
        body = self.bodies.pop(0) if self.bodies else text_turn("done")
        return httpx.Response(200, content=body)

    @property
    def turns(self) -> int:
        return len(self.requests)

    def tools_offered(self, index: int = 0) -> list[str]:
        tools = self.requests[index].get("tools") or []
        return [t["function"]["name"] for t in tools]


# --- harness -----------------------------------------------------------------------


@pytest.fixture
async def harness(tmp_path: Path, workspace: Path):  # type: ignore[no-untyped-def]
    store = SessionStore(tmp_path / "s.db")
    await store.open()

    registry = ToolRegistry()
    registry.discover()

    permission = PermissionManager(PermissionConfig(mode="auto"))
    terminal = TerminalSession.create(tmp_path / "proc-logs")
    tool_context = ToolContext(
        session_id="s1",
        workdir=workspace,
        permission=permission,
        file_state=FileStateCache(),
        terminal=terminal,
    )

    def build(provider: ScriptedProvider, **kwargs: object) -> AgentLoop:
        client = httpx.AsyncClient(transport=httpx.MockTransport(provider.handler))
        config = Config(providers=[ProviderConfig(name="test", url="http://test.invalid")])
        providers = ProviderRegistry(config, tmp_path / "cache")
        providers._endpoints["test"]._client = client  # serve scripted bytes
        providers._discovered["test"] = DiscoveryResult(
            address="http://test.invalid",
            healthy=True,
            models=[ModelInfo(id="test", context_window=100000)],
        )
        return AgentLoop(
            store=store,
            registry=registry,
            providers=providers,
            context_builder=ContextBuilder(workdir=workspace),
            tool_context=tool_context,
            model_ref="test/test",
            **kwargs,  # type: ignore[arg-type]
        )

    yield store, build, workspace
    await terminal.shutdown()
    await store.close()


async def run_turn(store: SessionStore, loop: AgentLoop, prompt: str) -> list:
    """Run one turn through a real actor and collect its events."""
    session = await store.create_session(session_id="s1")
    collected: list = []

    actor = SessionActor(session.id, loop.run_turn)
    actor.start()

    async def drain() -> None:
        async for event in actor.events():
            collected.append(event)
            if isinstance(event, (ev.TurnComplete, ev.TurnCancelled, ev.ErrorEvent)):
                break

    task = asyncio.create_task(drain())
    await actor.prompt(prompt)
    await asyncio.wait_for(task, timeout=30)
    await actor.stop()
    return collected


class TestBasicTurn:
    async def test_plain_text_response(self, harness) -> None:  # type: ignore[no-untyped-def]
        store, build, _ = harness
        provider = ScriptedProvider(text_turn("Hello there"))

        events = await run_turn(store, build(provider), "hi")

        complete = next(e for e in events if isinstance(e, ev.TurnComplete))
        assert complete.text == "Hello there"
        assert complete.iterations == 1
        assert provider.turns == 1

    async def test_text_streams_as_deltas(self, harness) -> None:  # type: ignore[no-untyped-def]
        store, build, _ = harness
        events = await run_turn(store, build(ScriptedProvider(text_turn("streamed"))), "hi")

        deltas = [e for e in events if isinstance(e, ev.TextDeltaEvent)]
        assert "".join(d.text for d in deltas) == "streamed"

    async def test_messages_are_persisted(self, harness) -> None:  # type: ignore[no-untyped-def]
        store, build, _ = harness
        await run_turn(store, build(ScriptedProvider(text_turn("reply"))), "question")

        messages = await store.get_messages("s1")
        assert [m.role for m in messages] == [Role.USER, Role.ASSISTANT]
        assert messages[0].content == "question"
        assert messages[1].content == "reply"

    async def test_tools_are_offered_to_the_model(self, harness) -> None:  # type: ignore[no-untyped-def]
        store, build, _ = harness
        provider = ScriptedProvider(text_turn("ok"))
        await run_turn(store, build(provider), "hi")

        offered = provider.tools_offered()
        assert "read_file" in offered
        assert "patch" in offered


class TestToolExecution:
    async def test_executes_a_tool_and_continues(self, harness) -> None:  # type: ignore[no-untyped-def]
        store, build, workspace = harness
        (workspace / "a.txt").write_text("file contents here\n", encoding="utf-8")

        provider = ScriptedProvider(
            tool_turn(("c1", "read_file", {"path": "a.txt"})),
            text_turn("The file says: file contents here"),
        )
        events = await run_turn(store, build(provider), "read a.txt")

        results = [e for e in events if isinstance(e, ev.ToolResultEvent)]
        assert len(results) == 1
        assert "file contents here" in results[0].result.content

        complete = next(e for e in events if isinstance(e, ev.TurnComplete))
        assert complete.iterations == 2, "the loop must continue after a tool call"

    async def test_tool_result_is_sent_back_to_the_model(self, harness) -> None:  # type: ignore[no-untyped-def]
        store, build, workspace = harness
        (workspace / "a.txt").write_text("payload\n", encoding="utf-8")

        provider = ScriptedProvider(
            tool_turn(("c1", "read_file", {"path": "a.txt"})), text_turn("done")
        )
        await run_turn(store, build(provider), "read it")

        second = provider.requests[1]["messages"]
        tool_messages = [m for m in second if m["role"] == "tool"]
        assert len(tool_messages) == 1
        assert tool_messages[0]["tool_call_id"] == "c1"
        assert "payload" in tool_messages[0]["content"]

    async def test_parallel_calls_execute_and_stay_in_order(self, harness) -> None:  # type: ignore[no-untyped-def]
        """Providers require each tool result to line up with its call."""
        store, build, workspace = harness
        (workspace / "a.txt").write_text("AAA\n", encoding="utf-8")
        (workspace / "b.txt").write_text("BBB\n", encoding="utf-8")

        provider = ScriptedProvider(
            tool_turn(
                ("c1", "read_file", {"path": "a.txt"}),
                ("c2", "read_file", {"path": "b.txt"}),
            ),
            text_turn("read both"),
        )
        await run_turn(store, build(provider), "read both files")

        tool_messages = [m for m in provider.requests[1]["messages"] if m["role"] == "tool"]
        assert [m["tool_call_id"] for m in tool_messages] == ["c1", "c2"]
        assert "AAA" in tool_messages[0]["content"]
        assert "BBB" in tool_messages[1]["content"]

    async def test_tool_error_is_returned_to_the_model_not_fatal(self, harness) -> None:  # type: ignore[no-untyped-def]
        store, build, _ = harness
        provider = ScriptedProvider(
            tool_turn(("c1", "read_file", {"path": "missing.txt"})),
            text_turn("I could not find that file"),
        )
        events = await run_turn(store, build(provider), "read missing.txt")

        result = next(e for e in events if isinstance(e, ev.ToolResultEvent))
        assert result.result.is_error
        assert "no such file" in result.result.content
        assert any(isinstance(e, ev.TurnComplete) for e in events), "the turn continues"

    async def test_unparseable_arguments_are_reported_never_executed(
        self, harness
    ) -> None:  # type: ignore[no-untyped-def]
        """A truncated argument string must not run the tool with empty arguments."""
        store, build, _ = harness

        body = (
            chunk({"role": "assistant", "content": ""})
            + chunk({"tool_calls": [{"index": 0, "id": "c1", "type": "function",
                                     "function": {"name": "read_file"}}]})
            + chunk({"tool_calls": [{"index": 0, "function": {"arguments": '{"path": "trunc'}}]})
            + chunk({}, finish="length")
            + "data: [DONE]\n\n"
        ).encode()

        provider = ScriptedProvider(body, text_turn("let me retry"))
        events = await run_turn(store, build(provider), "read something")

        result = next(e for e in events if isinstance(e, ev.ToolResultEvent))
        assert result.result.is_error
        assert "cut off" in result.result.content


class TestDurability:
    async def test_calls_are_recorded_and_settled(self, harness) -> None:  # type: ignore[no-untyped-def]
        store, build, workspace = harness
        (workspace / "a.txt").write_text("x\n", encoding="utf-8")

        provider = ScriptedProvider(
            tool_turn(("c1", "read_file", {"path": "a.txt"})), text_turn("done")
        )
        await run_turn(store, build(provider), "read it")

        stats = await store.inbox_stats("s1")
        assert stats.get("completed", 0) >= 2, "prompt and tool call both settle"
        assert await store.pending_entries("s1") == []


class TestCancellation:
    async def test_cancel_stops_the_turn(self, harness) -> None:  # type: ignore[no-untyped-def]
        """Cancellation must interrupt work in progress, not merely be recorded.

        Uses a genuinely slow tool: a mocked provider returns instantly, so a turn
        driven purely by scripted responses would finish before any cancel arrives
        and the test would prove nothing.
        """
        store, build, _ = harness

        provider = ScriptedProvider(
            *[tool_turn((f"c{i}", "terminal", {"command": "sleep 1"})) for i in range(20)]
        )
        loop = build(provider, doom_threshold=99)

        session = await store.create_session(session_id="s1")
        actor = SessionActor(session.id, loop.run_turn)
        actor.start()

        collected: list = []

        async def drain() -> None:
            async for event in actor.events():
                collected.append(event)
                if isinstance(event, (ev.TurnCancelled, ev.TurnComplete)):
                    break

        task = asyncio.create_task(drain())
        await actor.prompt("go")

        # Let a couple of iterations begin, then cancel mid-flight.
        await asyncio.sleep(1.5)
        await actor.request_cancel()

        await asyncio.wait_for(task, timeout=15)
        await actor.stop()

        assert any(isinstance(e, ev.TurnCancelled) for e in collected)
        assert provider.turns < 20, "cancellation must stop further sampling"

    async def test_a_cancelled_turn_settles_its_inbox_entry(self, harness) -> None:  # type: ignore[no-untyped-def]
        store, build, _ = harness

        provider = ScriptedProvider(
            *[tool_turn((f"c{i}", "terminal", {"command": "sleep 1"})) for i in range(20)]
        )
        loop = build(provider, doom_threshold=99)

        session = await store.create_session(session_id="s1")
        actor = SessionActor(session.id, loop.run_turn)
        actor.start()

        async def drain() -> None:
            async for event in actor.events():
                if isinstance(event, (ev.TurnCancelled, ev.TurnComplete)):
                    break

        task = asyncio.create_task(drain())
        await actor.prompt("go")
        await asyncio.sleep(1.5)
        await actor.request_cancel()
        await asyncio.wait_for(task, timeout=15)
        await actor.stop()

        stats = await store.inbox_stats("s1")
        assert stats.get("pending", 0) == 0, "a cancelled prompt must not leak as pending"


class TestDoomLoop:
    async def test_repeated_identical_calls_escalate_and_stop(self, harness) -> None:  # type: ignore[no-untyped-def]
        store, build, workspace = harness
        (workspace / "a.txt").write_text("x\n", encoding="utf-8")

        provider = ScriptedProvider(
            *[tool_turn(("c", "read_file", {"path": "a.txt"})) for _ in range(10)]
        )
        events = await run_turn(store, build(provider, doom_threshold=3), "loop please")

        assert any(isinstance(e, ev.DoomLoopEvent) for e in events)
        assert provider.turns < 10, "the loop must be cut short"


class TestIterationLimit:
    async def test_stops_at_the_limit_with_an_explanation(self, harness) -> None:  # type: ignore[no-untyped-def]
        store, build, workspace = harness
        for index in range(12):
            (workspace / f"f{index}.txt").write_text("x\n", encoding="utf-8")

        # Each call is different, so the doom detector will not fire first.
        provider = ScriptedProvider(
            *[tool_turn((f"c{i}", "read_file", {"path": f"f{i}.txt"})) for i in range(12)]
        )
        events = await run_turn(
            store, build(provider, max_iterations=4), "read everything"
        )

        complete = next(e for e in events if isinstance(e, ev.TurnComplete))
        assert complete.iterations == 4
        assert "Stopped after 4 iterations" in complete.text


class TestCheckpointing:
    async def test_checkpoint_is_taken_before_a_mutating_call(
        self, harness, workspace: Path
    ) -> None:  # type: ignore[no-untyped-def]
        import subprocess

        from ramp.agent.checkpoint import GitCheckpointer

        store, build, _ = harness
        subprocess.run(["git", "init", "-q"], cwd=workspace, check=True)
        subprocess.run(["git", "config", "user.email", "t@t"], cwd=workspace, check=True)
        subprocess.run(["git", "config", "user.name", "t"], cwd=workspace, check=True)

        provider = ScriptedProvider(
            tool_turn(("c1", "write_file", {"path": "new.py", "content": "x = 1\n"})),
            text_turn("written"),
        )
        loop = build(provider, checkpointer=GitCheckpointer(workspace))
        events = await run_turn(store, loop, "create new.py")

        assert any(isinstance(e, ev.CheckpointEvent) for e in events)
        assert (workspace / "new.py").exists()

    async def test_no_checkpoint_for_read_only_work(
        self, harness, workspace: Path
    ) -> None:  # type: ignore[no-untyped-def]
        import subprocess

        from ramp.agent.checkpoint import GitCheckpointer

        store, build, _ = harness
        subprocess.run(["git", "init", "-q"], cwd=workspace, check=True)
        (workspace / "a.txt").write_text("x\n", encoding="utf-8")

        provider = ScriptedProvider(
            tool_turn(("c1", "read_file", {"path": "a.txt"})), text_turn("read it")
        )
        loop = build(provider, checkpointer=GitCheckpointer(workspace))
        events = await run_turn(store, loop, "read a.txt")

        assert not any(isinstance(e, ev.CheckpointEvent) for e in events)
