"""Agent loop tests.

The `harness` fixture and the scripted providers come from `tests/scripted.py`, which
serves SSE **bytes** through httpx.MockTransport, so every turn here exercises the real
endpoint code, the real SSE parser and the real delta assembler.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from ramp.session import events as ev
from ramp.session.actor import SessionActor
from ramp.session.message import Role
from tests.scripted import ScriptedProvider, chunk, run_turn, text_turn, tool_turn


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
    """A turn extends itself silently now, so the ceiling that stops it is
    `max_iterations x (max_extensions + 1)`. With extensions off, this is that wall."""

    async def test_stops_at_the_hard_ceiling_with_an_explanation(self, harness) -> None:  # type: ignore[no-untyped-def]
        store, build, workspace = harness
        for index in range(12):
            (workspace / f"f{index}.txt").write_text("x\n", encoding="utf-8")

        # Each call is different, so the doom detector will not fire first.
        provider = ScriptedProvider(
            *[tool_turn((f"c{i}", "read_file", {"path": f"f{i}.txt"})) for i in range(12)]
        )
        events = await run_turn(
            store,
            build(provider, max_iterations=4, max_extensions=0),
            "read everything",
        )

        complete = next(e for e in events if isinstance(e, ev.TurnComplete))
        assert complete.iterations == 4
        assert complete.hit_iteration_limit
        assert "Stopped after 4 iterations" in complete.text

    async def test_by_default_it_extends_rather_than_stopping(self, harness) -> None:  # type: ignore[no-untyped-def]
        """The ceiling is not the default experience any more -- that was the change."""
        store, build, workspace = harness
        for index in range(12):
            (workspace / f"f{index}.txt").write_text("x\n", encoding="utf-8")

        provider = ScriptedProvider(
            *[tool_turn((f"c{i}", "read_file", {"path": f"f{i}.txt"})) for i in range(12)]
        )
        events = await run_turn(
            store, build(provider, max_iterations=4), "read everything"
        )

        complete = next(e for e in events if isinstance(e, ev.TurnComplete))
        assert complete.iterations == 12, "4, then two silent extensions"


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


class TestTheDoomWindowIsReal:
    """`agent.doom_window` was declared in the config schema, documented in `ramp
    config`, and passed to nothing -- so the detector always used its own default and
    the knob did nothing. This is the test whose absence let that sit."""

    async def test_the_configured_window_reaches_the_detector(self, harness) -> None:  # type: ignore[no-untyped-def]
        _store, build, _workspace = harness

        loop = build(ScriptedProvider(text_turn("hi")), doom_window=3)

        assert loop.doom_window == 3

    async def test_a_narrow_window_forgets_sooner(self, harness) -> None:  # type: ignore[no-untyped-def]
        """Three identical calls spread across a wider span than the window must not
        register as a repeat -- that is what the window is for."""
        from ramp.agent.doom_loop import DoomLoopDetector

        spread = DoomLoopDetector(threshold=3, window=3)
        for name in ("read_file", "list_dir", "read_file", "list_dir", "read_file"):
            verdict = spread.record(name, {"path": "a.txt"})

        assert not verdict.is_stuck, "a window of 3 cannot hold 3 of these"

        wide = DoomLoopDetector(threshold=3, window=8)
        for name in ("read_file", "list_dir", "read_file", "list_dir", "read_file"):
            verdict = wide.record(name, {"path": "a.txt"})

        assert verdict.is_stuck


class TestEditingIsProgress:
    """Re-running a check after an edit is not a loop, and interrupting to ask is worse
    than useless during a long run.

    Two real false positives from one session, both the agent working correctly:

        patch -> tsc --noEmit -> ... -> write_file -> tsc --noEmit -> patch -> tsc
        patch -> vitest run   -> ... -> write_file -> vitest run   -> ...

    The command is identical by necessity -- that is what "run the tests again" means --
    but a file moved between every call.
    """

    async def test_an_edit_between_repeats_is_not_a_loop(self, harness) -> None:  # type: ignore[no-untyped-def]
        store, build, workspace = harness
        (workspace / "a.txt").write_text("one\n", encoding="utf-8")

        check = ("c", "read_file", {"path": "a.txt"})
        edit = lambda n: (f"e{n}", "write_file", {"path": f"out{n}.txt", "content": "x"})  # noqa: E731
        provider = ScriptedProvider(
            tool_turn(check), tool_turn(edit(1)),
            tool_turn(check), tool_turn(edit(2)),
            tool_turn(check), tool_turn(edit(3)),
            tool_turn(check), text_turn("done"),
        )

        events = await run_turn(store, build(provider, doom_threshold=3), "work")

        assert not any(isinstance(e, ev.DoomLoopEvent) for e in events), (
            "editing between the checks means it was making progress"
        )

    async def test_repeating_with_nothing_landing_still_trips(self, harness) -> None:  # type: ignore[no-untyped-def]
        """The detector must still catch a genuine loop -- reading the same file over
        and over changes nothing, so the window is never cleared."""
        store, build, workspace = harness
        (workspace / "a.txt").write_text("one\n", encoding="utf-8")

        provider = ScriptedProvider(
            *[tool_turn(("c", "read_file", {"path": "a.txt"})) for _ in range(10)]
        )

        events = await run_turn(store, build(provider, doom_threshold=3), "loop please")

        assert any(isinstance(e, ev.DoomLoopEvent) for e in events)

    async def test_a_failed_edit_is_not_progress(self, harness) -> None:  # type: ignore[no-untyped-def]
        """An edit that did not land proves nothing, so it must not launder a loop."""
        from ramp.agent.doom_loop import DoomLoopDetector

        detector = DoomLoopDetector(threshold=3, window=8)
        for _ in range(2):
            detector.record("terminal", {"command": "pytest"})

        # No `progressed()` call, because the write errored.
        assert detector.record("terminal", {"command": "pytest"}).is_stuck
