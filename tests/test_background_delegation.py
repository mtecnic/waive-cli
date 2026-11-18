"""Background delegation, and talking to an agent that is busy.

`delegate` used to be awaited inside the turn: the orchestrator sat parked until its
slowest subagent finished, and the TUI refused anything typed meanwhile. These pin the
new shape: the turn goes on while subagents work, results and mid-turn messages reach
the model at the next iteration boundary -- never between a tool call and its result --
and an idle session is woken when a result lands.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path

import httpx
import pytest

from ramp.agent.delegation import DelegationTask, Delegator, SubagentOutcome
from ramp.agent.tasks import WAKE_PROMPT, BackgroundTasks, Inbox, InboxItem, steer_message
from ramp.session import events as ev
from ramp.session.actor import SessionActor
from tests.scripted import ScriptedProvider, run_turn, text_turn, tool_turn, until


def git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), *args], capture_output=True, text=True, check=True
    ).stdout


class Gate:
    """A subagent runner that finishes only when told to."""

    def __init__(self, summary: str = "found it in auth.py:12", diff: str = "") -> None:
        self.release = asyncio.Event()
        self.started = 0
        self.finished = 0
        self.summary = summary
        self.diff = diff

    async def __call__(self, task: DelegationTask) -> SubagentOutcome:
        self.started += 1
        await self.release.wait()
        self.finished += 1
        return SubagentOutcome(summary=self.summary, diff=self.diff)


class ReleasingProvider(ScriptedProvider):
    """Serves its script, and opens the gate when request number ``at`` arrives --
    proof that the main loop sampled again while the subagent was still working."""

    def __init__(self, gate: Gate, at: int, *bodies: bytes) -> None:
        super().__init__(*bodies)
        self.gate = gate
        self.at = at
        self.finished_before: list[int] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/chat/completions"):
            self.finished_before.append(self.gate.finished)
            if len(self.requests) + 1 == self.at:
                self.gate.release.set()
        return super().handler(request)


def wire(loop, gate: Gate, workdir: Path, *, headless: bool) -> BackgroundTasks:  # type: ignore[no-untyped-def]
    inbox = Inbox()
    background = BackgroundTasks(inbox, workdir=workdir, scratch_dir=workdir / ".scratch")
    loop.tool_context.delegator = Delegator(gate)
    loop.tool_context.background = background
    loop.inbox = inbox
    loop.await_background = headless
    return background


def _permission():  # type: ignore[no-untyped-def]
    from ramp.config.schema import PermissionConfig
    from ramp.permission.manager import PermissionManager

    return PermissionManager(PermissionConfig())


def messages_sent(provider: ScriptedProvider, index: int) -> list[dict]:
    return provider.requests[index]["messages"]


class TestTheTurnGoesOn:
    async def test_the_main_loop_samples_again_while_the_subagent_works(
        self, harness
    ) -> None:  # type: ignore[no-untyped-def]
        store, build, workspace = harness
        gate = Gate()
        provider = ReleasingProvider(
            gate, 2,
            tool_turn(("c1", "delegate", {"goals": ["where is auth?"], "background": True})),
            text_turn("Handed that off; meanwhile nothing else to do."),
            text_turn("The subagent says auth is in auth.py:12."),
        )
        loop = build(provider)
        wire(loop, gate, workspace, headless=True)

        events = await run_turn(store, loop, "find auth")

        # Request 2 went out before the subagent had finished: the turn did not block.
        assert provider.finished_before[1] == 0
        complete = next(e for e in events if isinstance(e, ev.TurnComplete))
        assert complete.text == "The subagent says auth is in auth.py:12."

    async def test_the_result_arrives_after_the_wave_not_inside_it(self, harness) -> None:  # type: ignore[no-untyped-def]
        store, build, workspace = harness
        gate = Gate()
        provider = ReleasingProvider(
            gate, 2,
            tool_turn(("c1", "delegate", {"goals": ["where is auth?"], "background": True})),
            text_turn("waiting"),
            text_turn("done"),
        )
        loop = build(provider)
        wire(loop, gate, workspace, headless=True)
        await run_turn(store, loop, "find auth")

        sent = messages_sent(provider, 2)
        roles = [m["role"] for m in sent]
        delivered = next(
            i for i, m in enumerate(sent)
            if "Background subagent t1 finished" in str(m.get("content"))
        )
        # Every tool call is answered before anything else is said.
        call = next(i for i, m in enumerate(sent) if m.get("tool_calls"))
        assert roles[call + 1] == "tool"
        assert delivered > call + 1
        assert "auth.py:12" in str(sent[delivered]["content"])

    async def test_the_tool_says_what_it_handed_off(self, harness) -> None:  # type: ignore[no-untyped-def]
        store, build, workspace = harness
        gate = Gate()
        provider = ReleasingProvider(
            gate, 2,
            tool_turn(("c1", "delegate", {"goals": ["a?", "b?"], "background": True})),
            text_turn("ok"),
            text_turn("ok"),
        )
        loop = build(provider)
        wire(loop, gate, workspace, headless=True)
        await run_turn(store, loop, "go")

        result = next(m for m in messages_sent(provider, 1) if m["role"] == "tool")
        assert "Started 2 subagent(s) in the background" in result["content"]
        assert "t1" in result["content"] and "t2" in result["content"]


class TestAnIdleSessionIsWoken:
    async def test_a_result_after_the_turn_ended_starts_a_new_one(self, harness) -> None:  # type: ignore[no-untyped-def]
        store, build, workspace = harness
        gate = Gate()
        provider = ScriptedProvider(
            tool_turn(("c1", "delegate", {"goals": ["where is auth?"], "background": True})),
            text_turn("Handed off; I'll report when it's back."),
            text_turn("It's in auth.py:12."),
        )
        loop = build(provider)
        background = wire(loop, gate, workspace, headless=False)

        session = await store.create_session(session_id="s1")
        actor = SessionActor(session.id, loop.run_turn)
        actor.start()

        async def wake() -> None:
            if not actor.busy and len(loop.inbox):
                await actor.prompt(WAKE_PROMPT)

        background.wake = wake
        completes: list[ev.TurnComplete] = []

        async def drain() -> None:
            async for event in actor.events():
                if isinstance(event, ev.TurnComplete):
                    completes.append(event)

        consumer = asyncio.create_task(drain())
        await actor.prompt("find auth")
        await until(lambda: len(completes) == 1)
        assert completes[0].text == "Handed off; I'll report when it's back."

        gate.release.set()
        await until(lambda: len(completes) == 2)
        assert completes[1].text == "It's in auth.py:12."
        woken = provider.requests[2]["messages"]
        assert any("Background subagent t1 finished" in str(m.get("content")) for m in woken)

        await actor.stop()
        consumer.cancel()


class TestTheTasksTool:
    async def test_list_wait_result_cancel(self, workspace: Path) -> None:
        from ramp.tool.base import ToolContext
        from ramp.tool.builtin.tasks import TasksInput, TasksTool

        gate = Gate()
        inbox = Inbox()
        background = BackgroundTasks(inbox, workdir=workspace)
        started = background.start(Delegator(gate), [DelegationTask(goal="q1"), DelegationTask(goal="q2")])
        context = ToolContext(session_id="s", workdir=workspace, permission=_permission(), background=background)
        tool = TasksTool()

        listed = await tool.run(TasksInput(action="list"), context)
        assert "t1" in listed.content and "running" in listed.content

        waited = await tool.run(TasksInput(action="wait", ids=["t1"], timeout=1), context)
        assert "Still running" in waited.content

        gate.release.set()
        await background.wait(started, timeout=5)
        result = await tool.run(TasksInput(action="result", ids=["t2"]), context)
        assert "auth.py:12" in result.content

        late = background.start(Delegator(Gate()), [DelegationTask(goal="never")])
        cancelled = await tool.run(TasksInput(action="cancel", ids=[late[0].id]), context)
        assert "Cancelled 1" in cancelled.content

    async def test_cancel_all_stops_and_forgets(self, workspace: Path) -> None:
        inbox = Inbox()
        background = BackgroundTasks(inbox, workdir=workspace)
        background.start(Delegator(Gate()), [DelegationTask(goal="q")])
        assert await background.cancel_all() == 1
        await asyncio.sleep(0)
        assert not background.running and not len(inbox)

    async def test_hidden_without_a_session_to_own_them(self, workspace: Path) -> None:
        from ramp.tool.base import ToolContext
        from ramp.tool.registry import ToolRegistry

        registry = ToolRegistry()
        registry.discover()
        names = {t.name for t in registry.available(ToolContext(session_id="s", workdir=workspace, permission=_permission()))}
        assert "tasks" not in names


class TestABackgroundWriter:
    @pytest.fixture
    def repo(self, workspace: Path) -> Path:
        git(workspace, "init", "-q", "-b", "main")
        git(workspace, "config", "user.email", "test@example.invalid")
        git(workspace, "config", "user.name", "Test")
        (workspace / "a.py").write_text("one\n")
        (workspace / "b.py").write_text("two\n")
        git(workspace, "add", "-A")
        git(workspace, "commit", "-qm", "initial")
        return workspace

    PATCH = (
        "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-one\n+ONE\n"
        "diff --git a/b.py b/b.py\n--- a/b.py\n+++ b/b.py\n@@ -1 +1 @@\n-two\n+TWO\n"
    )

    async def test_its_patch_lands_when_delivered(self, repo: Path) -> None:
        gate = Gate(summary="uppercased both", diff=self.PATCH)
        inbox = Inbox()
        background = BackgroundTasks(inbox, workdir=repo, scratch_dir=repo / ".scratch")
        [record] = background.start(Delegator(gate), [DelegationTask(goal="upper", write=True)])
        assert record.task.land is False, "a background writer must not land on finishing"
        gate.release.set()
        await background.wait([record], timeout=5)
        await asyncio.sleep(0)

        assert (repo / "a.py").read_text() == "one\n", "landed before delivery"
        [item] = inbox.take()
        message = await item.resolve()  # type: ignore[misc]
        assert (repo / "a.py").read_text() == "ONE\n"
        assert "a.py" in message.content and "b.py" in message.content

    async def test_a_file_changed_meanwhile_is_saved_not_forced(self, repo: Path) -> None:
        gate = Gate(summary="uppercased both", diff=self.PATCH)
        inbox = Inbox()
        background = BackgroundTasks(inbox, workdir=repo, scratch_dir=repo / ".scratch")
        [record] = background.start(Delegator(gate), [DelegationTask(goal="upper", write=True)])
        gate.release.set()
        await background.wait([record], timeout=5)
        await asyncio.sleep(0)

        (repo / "b.py").write_text("the main agent edited this\n")
        [item] = inbox.take()
        message = await item.resolve()  # type: ignore[misc]
        assert (repo / "a.py").read_text() == "ONE\n"
        assert (repo / "b.py").read_text() == "the main agent edited this\n"
        assert "did NOT apply" in message.content
        saved = repo / ".scratch" / f"background-{record.id}.patch"
        assert saved.exists() and str(saved) in message.content


class TestSteering:
    async def test_a_message_sent_mid_turn_reaches_the_next_request(self, harness) -> None:  # type: ignore[no-untyped-def]
        store, build, _workspace = harness
        inbox = Inbox()

        class Steering(ScriptedProvider):
            def handler(self, request: httpx.Request) -> httpx.Response:
                if request.url.path.endswith("/chat/completions") and not self.requests:
                    # The user types while the first request is in flight.
                    inbox.put(InboxItem(message=steer_message("use b.py, not a.py")))
                return super().handler(request)

        provider = Steering(
            tool_turn(("c1", "list_dir", {"path": "."})),
            text_turn("Switching to b.py."),
        )
        loop = build(provider)
        loop.inbox = inbox
        await run_turn(store, loop, "edit a.py")

        sent = provider.requests[1]["messages"]
        steer = next(i for i, m in enumerate(sent) if "use b.py" in str(m.get("content")))
        assert sent[steer]["role"] == "user"
        assert "(sent while you were working)" in sent[steer]["content"]
        call = next(i for i, m in enumerate(sent) if m.get("tool_calls"))
        assert sent[call + 1]["role"] == "tool", "the steer split a call from its result"
        assert steer > call + 1

    async def test_a_message_sent_during_the_final_answer_is_not_dropped(self, harness) -> None:  # type: ignore[no-untyped-def]
        store, build, _workspace = harness
        inbox = Inbox()

        class Late(ScriptedProvider):
            def handler(self, request: httpx.Request) -> httpx.Response:
                if request.url.path.endswith("/chat/completions") and not self.requests:
                    inbox.put(InboxItem(message=steer_message("also add a test")))
                return super().handler(request)

        provider = Late(text_turn("Done."), text_turn("Added the test too."))
        loop = build(provider)
        loop.inbox = inbox
        events = await run_turn(store, loop, "fix it")

        complete = next(e for e in events if isinstance(e, ev.TurnComplete))
        assert complete.text == "Added the test too."
        assert any("also add a test" in json.dumps(m) for m in provider.requests[1]["messages"])
