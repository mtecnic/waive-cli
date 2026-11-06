"""Agent loop tests.

The `harness` fixture and the scripted providers come from `tests/scripted.py`, which
serves SSE **bytes** through httpx.MockTransport, so every turn here exercises the real
endpoint code, the real SSE parser and the real delta assembler.
"""

from __future__ import annotations

import asyncio
import re
from pathlib import Path

from ramp.agent.loop import CUT_OFF_CONTINUES
from ramp.session import events as ev
from ramp.session.actor import SessionActor
from ramp.session.message import Role
from tests.scripted import (
    ScriptedProvider,
    chunk,
    run_turn,
    text_turn,
    tool_turn,
    until,
)

#: `HH:MM:SS` anywhere in a line. Asserting on the shape rather than a frozen value:
#: what matters is that a reader can see when the boundary was crossed.
_CLOCK = re.compile(r"\b([01]\d|2[0-3]):[0-5]\d:[0-5]\d\b")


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
        loop = build(provider, doom_thresholds=(99,))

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

        # Wait for work to actually be under way, rather than sleeping a guessed
        # duration: tuned on an idle machine, that fails on a busy one, and a real
        # failure then looks exactly like a loaded box.
        await until(lambda: provider.turns >= 1)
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
        loop = build(provider, doom_thresholds=(99,))

        session = await store.create_session(session_id="s1")
        actor = SessionActor(session.id, loop.run_turn)
        actor.start()

        async def drain() -> None:
            async for event in actor.events():
                if isinstance(event, (ev.TurnCancelled, ev.TurnComplete)):
                    break

        task = asyncio.create_task(drain())
        await actor.prompt("go")
        await until(lambda: provider.turns >= 1)
        await actor.request_cancel()
        await asyncio.wait_for(task, timeout=15)
        await actor.stop()

        stats = await store.inbox_stats("s1")
        assert stats.get("pending", 0) == 0, "a cancelled prompt must not leak as pending"


class TestDoomLoop:
    """It advises; it never vetoes.

    This used to raise an escalation and, if declined, substitute an error result and end
    the round. That blocks an autonomous run on a human answer, and it fires on the
    commonest correct workflow -- edit, re-check, edit, re-check -- where the command
    repeats by necessity. The model is told and decides for itself.
    """

    async def test_repetition_is_reported_but_never_stopped(self, harness) -> None:  # type: ignore[no-untyped-def]
        store, build, workspace = harness
        (workspace / "a.txt").write_text("x\n", encoding="utf-8")

        provider = ScriptedProvider(
            *[tool_turn(("c", "read_file", {"path": "a.txt"})) for _ in range(10)]
        )
        events = await run_turn(store, build(provider, doom_thresholds=(3,)), "loop please")

        assert any(isinstance(e, ev.DoomLoopEvent) for e in events)
        assert provider.turns >= 10, "the model keeps the decision; nothing is cut short"

    async def test_the_reminder_reaches_the_model_and_the_store(self, harness) -> None:  # type: ignore[no-untyped-def]
        """Stored, not appended at send time: it comes from in-memory chain state that
        cannot be recomputed later, so an unwritten reminder leaves a transcript where
        the model changes course for no visible reason."""
        store, build, workspace = harness
        (workspace / "a.txt").write_text("x\n", encoding="utf-8")

        provider = ScriptedProvider(
            *[tool_turn(("c", "read_file", {"path": "a.txt"})) for _ in range(6)]
        )
        await run_turn(store, build(provider, doom_thresholds=(3,)), "loop please")

        stored = [m.content for m in await store.get_messages("s1")]
        assert any("read_file" in c and "identical arguments" in c for c in stored)

        sent = [
            m["content"]
            for request in provider.requests
            for m in request["messages"]
            if isinstance(m.get("content"), str)
        ]
        assert any("identical arguments" in c for c in sent)

    async def test_bookkeeping_does_not_launder_a_loop(self, harness) -> None:  # type: ignore[no-untyped-def]
        """`todo` between two identical searches must not reset the count."""
        from ramp.agent.doom_loop import DoomLoopDetector

        detector = DoomLoopDetector(thresholds=(3,), window=8)
        search = ("search_files", {"pattern": "X"})
        assert detector.record(*search) is None
        assert detector.record("todo", {"items": []}) is None
        assert detector.record(*search) is None
        assert detector.record("todo", {"items": []}) is None
        assert detector.record(*search) is not None, "todo laundered the run"

    async def test_a_refused_call_still_counts(self) -> None:
        """A model hammering a call that keeps being denied is exactly the run worth
        interrupting -- and the old version skipped it, recording only calls that
        succeeded."""
        from ramp.agent.doom_loop import DoomLoopDetector

        detector = DoomLoopDetector(thresholds=(3,), window=8)
        for _ in range(2):
            detector.record("terminal", {"command": "rm -rf /"})
        assert detector.record("terminal", {"command": "rm -rf /"}) is not None

    async def test_the_reminder_escalates(self) -> None:
        from ramp.agent.doom_loop import DoomLoopDetector

        detector = DoomLoopDetector(thresholds=(3, 5), window=12)
        call = ("terminal", {"command": "pytest -q"})
        seen = [r for _ in range(6) if (r := detector.record(*call)) is not None]

        assert len(seen) == 2, "one reminder per threshold, not one per call"
        assert "pytest -q" not in seen[0].text, "the first is a short nudge"
        assert "pytest -q" in seen[1].text, "the second names the arguments"

    async def test_long_arguments_are_capped_in_the_reminder_only(self) -> None:
        """The chain always compares the full canonical string; the cap bounds the
        reminder, so a looping write cannot ride its whole payload into the next
        request."""
        from ramp.agent.doom_loop import DoomLoopDetector

        detector = DoomLoopDetector(thresholds=(3, 4), window=8, preview_chars=100)
        call = ("write_file", {"path": "a.py", "content": "x" * 5000})
        reminders = [r for _ in range(4) if (r := detector.record(*call)) is not None]

        detailed = reminders[-1].text
        assert len(detailed) < 1000
        assert "more characters" in detailed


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
        assert _CLOCK.search(complete.text), (
            f"no local time in the stop message: {complete.text!r}"
        )

        # And it must REACH the user. A turn's text arrives as streamed deltas; this
        # sentence is composed by the loop and has none, headless never prints
        # `TurnComplete.text`, and the summary line says only "4 steps · 0.1s". Live on
        # 2026-09-14 a 50-iteration turn was cut off mid-repair and nothing said so --
        # the explanation was written and dropped. Status is the one channel every
        # renderer already reads.
        status = [e for e in events if isinstance(e, ev.StatusEvent)]
        assert any("Stopped after 4 iterations" in e.text for e in status), (
            f"the ceiling was never announced: {[e.text for e in status]}"
        )
        assert all(e.level == "warning" for e in status if "Stopped after" in e.text)

    async def test_the_ceiling_is_recorded_but_not_shown_to_the_model(self, harness) -> None:  # type: ignore[no-untyped-def]
        """Two requirements that pull opposite ways.

        It has to be recorded: "how often does the ceiling stop a turn that was still
        working?" could not be answered from 618 recorded turns, because a ceiling hit
        left no row anywhere -- the explanation went to an event and the telemetry span
        went to a sink this machine does not have. Nineteen candidates fingerprinted
        from message shape is not enough to tune a limit with.

        And it must not reach the model: warned that its budget was nearly up, a model
        stopped working and spent its last ten iterations tidying (see notes.py). That
        decision stands, so the row is `hidden` -- in the store, out of `to_openai`.
        """
        from ramp.session.message import to_openai_messages

        store, build, workspace = harness
        for index in range(6):
            (workspace / f"g{index}.txt").write_text("x\n", encoding="utf-8")
        provider = ScriptedProvider(
            *[tool_turn((f"c{i}", "read_file", {"path": f"g{i}.txt"})) for i in range(6)]
        )
        events = await run_turn(
            store, build(provider, max_iterations=3, max_extensions=0), "read them"
        )
        session_id = next(e for e in events if isinstance(e, ev.TurnComplete)).session_id

        stored = await store.get_messages(session_id)
        notice = [m for m in stored if "reached its ceiling" in m.content]
        assert notice, "the ceiling left no record at all"
        assert all(m.hidden for m in notice), "the model must not be told its budget"
        assert "reached its ceiling" not in str(to_openai_messages(stored))

    async def test_a_truncated_response_says_so(self, harness) -> None:  # type: ignore[no-untyped-def]
        """The same shape one branch over: the model's words arrive as deltas, and
        `[response was cut off by the token limit]` is appended afterwards -- so it was
        put somewhere no renderer looks."""
        store, build, _workspace = harness
        from tests.scripted import chunk

        cut_off = (
            chunk({"role": "assistant", "content": ""})
            + chunk({"content": "half an ans"})
            + chunk({}, finish="length")  # what the server says when it ran out of room
            + "data: [DONE]\n\n"
        ).encode()
        # One more than the turn goes on for, so the turn really ends cut off.
        provider = ScriptedProvider(*[cut_off] * (CUT_OFF_CONTINUES + 1))
        events = await run_turn(store, build(provider), "write something long")

        status = [e for e in events if isinstance(e, ev.StatusEvent)]
        assert any("raise model.max_response_tokens" in e.text for e in status), (
            f"truncation was never announced: {[e.text for e in status]}"
        )

    async def test_a_reply_cut_off_before_acting_goes_on(self, harness) -> None:  # type: ignore[no-untyped-def]
        """Seen live: a thinking model asked for a whole game spent its reply planning,
        was cut off before its first tool call, and the turn simply ended -- nothing
        written, and the model never told why. Now it is told, and goes on."""
        store, build, workspace = harness
        from tests.scripted import chunk

        planning = (
            chunk({"role": "assistant", "content": ""})
            + chunk({"content": "First I will design the whole game in detail"})
            + chunk({}, finish="length")
            + "data: [DONE]\n\n"
        ).encode()
        provider = ScriptedProvider(
            planning,
            tool_turn(("c1", "write_file", {"path": "index.html", "content": "<html></html>"})),
            text_turn("Started with index.html."),
        )
        events = await run_turn(store, build(provider), "build a card game")

        assert (workspace / "index.html").exists(), "the turn ended before the model acted"
        complete = next(e for e in events if isinstance(e, ev.TurnComplete))
        assert complete.text == "Started with index.html."
        status = [e.text for e in events if isinstance(e, ev.StatusEvent)]
        assert any("asking for smaller steps" in t for t in status), status
        assert not any("raise model.max_response_tokens" in t for t in status)

        stored = await store.get_messages("s1")
        notes_sent = [m for m in stored if "cut off at the" in m.content]
        assert len(notes_sent) == 1
        # Sent to the model, not hidden like the ceiling notice: it is for the model.
        second = provider.requests[1]["messages"]
        assert any("cut off at the" in str(m.get("content")) for m in second)

    async def test_cut_offs_stop_after_the_limit(self, harness) -> None:  # type: ignore[no-untyped-def]
        store, build, _workspace = harness
        from tests.scripted import chunk

        cut_off = (
            chunk({"role": "assistant", "content": ""})
            + chunk({"content": "still planning"})
            + chunk({}, finish="length")
            + "data: [DONE]\n\n"
        ).encode()
        provider = ScriptedProvider(*[cut_off] * (CUT_OFF_CONTINUES + 3))
        await run_turn(store, build(provider), "write something long")

        assert provider.turns == CUT_OFF_CONTINUES + 1
        stored = await store.get_messages("s1")
        assert len([m for m in stored if "cut off at the" in m.content]) == CUT_OFF_CONTINUES

    async def test_a_reply_may_use_the_room_that_is_free(self, harness) -> None:  # type: ignore[no-untyped-def]
        """The reserve is a floor, not the ceiling: on a 100,000-token window with a
        near-empty conversation the request asks for far more than a quarter of it."""
        store, build, _workspace = harness
        provider = ScriptedProvider(text_turn("ok"))
        await run_turn(store, build(provider), "hi")

        asked = provider.requests[0]["max_tokens"]
        assert asked > 100_000 // 4, f"still held to the reserve: {asked}"
        assert asked < 100_000

    async def test_the_extension_line_carries_the_local_time(self, harness) -> None:  # type: ignore[no-untyped-def]
        """A long turn extends itself repeatedly and leaves one of these each time.
        Without a clock there is no lining a boundary up against anything else that was
        happening on the machine when it happened."""
        store, build, workspace = harness
        for index in range(12):
            (workspace / f"f{index}.txt").write_text("x\n", encoding="utf-8")

        provider = ScriptedProvider(
            *[tool_turn((f"c{i}", "read_file", {"path": f"f{i}.txt"})) for i in range(12)]
        )
        events = await run_turn(
            store,
            build(provider, max_iterations=2, max_extensions=3),
            "read everything",
        )

        notices = [
            e.text for e in events
            if isinstance(e, ev.StatusEvent) and "iterations in" in e.text
        ]
        assert notices, "the turn should have extended at least once"
        for line in notices:
            assert _CLOCK.match(line), f"no local time on the extension line: {line!r}"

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

        spread = DoomLoopDetector(thresholds=(3,), window=3)
        for name in ("read_file", "list_dir", "read_file", "list_dir", "read_file"):
            reminder = spread.record(name, {"path": "a.txt"})

        assert reminder is None, "a window of 3 cannot hold 3 of these"

        wide = DoomLoopDetector(thresholds=(3,), window=8)
        for name in ("read_file", "list_dir", "read_file", "list_dir", "read_file"):
            reminder = wide.record(name, {"path": "a.txt"})

        assert reminder is not None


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

        events = await run_turn(store, build(provider, doom_thresholds=(3,)), "work")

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

        events = await run_turn(store, build(provider, doom_thresholds=(3,)), "loop please")

        assert any(isinstance(e, ev.DoomLoopEvent) for e in events)

    async def test_a_failed_edit_is_not_progress(self, harness) -> None:  # type: ignore[no-untyped-def]
        """An edit that did not land proves nothing, so it must not launder a loop."""
        from ramp.agent.doom_loop import DoomLoopDetector

        detector = DoomLoopDetector(thresholds=(3,), window=8)
        for _ in range(2):
            detector.record("terminal", {"command": "pytest"})

        # No `progressed()` call, because the write errored.
        assert detector.record("terminal", {"command": "pytest"}) is not None


class TestOutcomeFingerprint:
    """Same call, same bytes back, across the whole turn -- the miss the action window
    shipped with: 8 identical failing `browser goto` calls interleaved with edits, every
    landed edit clearing the window before a run of 3 could form."""

    def _detector(self):
        from ramp.agent.doom_loop import DoomLoopDetector

        return DoomLoopDetector(thresholds=(3, 5, 8))

    def test_same_error_three_times_fires(self) -> None:
        d = self._detector()
        args = {"url": "http://x"}
        assert d.record_outcome("browser", args, "ERR: refused", is_error=True) is None
        assert d.record_outcome("browser", args, "ERR: refused", is_error=True) is None
        reminder = d.record_outcome("browser", args, "ERR: refused", is_error=True)
        assert reminder is not None
        assert reminder.kind == "outcome"
        assert reminder.repeat_count == 3

    def test_the_motivating_pattern_survives_progressed(self) -> None:
        """Fires at 3 despite an edit landing between every occurrence, while the
        action detector alone never fires -- the regression pin for the original miss."""
        d = self._detector()
        args = {"url": "http://x"}
        fired_action = fired_outcome = False
        for _ in range(3):
            fired_action = fired_action or d.record("browser", args) is not None
            fired_outcome = (
                fired_outcome
                or d.record_outcome("browser", args, "ERR: refused", is_error=True)
                is not None
            )
            d.progressed()  # an edit landed
        assert fired_outcome
        assert not fired_action

    def test_a_changed_outcome_resets_the_run(self) -> None:
        """X, Y, X -- the probe saw something change, which is progress for a probe."""
        d = self._detector()
        args = {"cmd": "pytest"}
        assert d.record_outcome("terminal", args, "X", is_error=True) is None
        assert d.record_outcome("terminal", args, "Y", is_error=True) is None
        assert d.record_outcome("terminal", args, "X", is_error=True) is None

    def test_identical_success_fires_later_than_identical_error(self) -> None:
        """`git status` clean twice is fine; the success ladder starts at the second
        threshold."""
        d = self._detector()
        args = {"cmd": "git status"}
        for i in range(4):
            assert d.record_outcome("terminal", args, "clean", is_error=False) is None, i
        reminder = d.record_outcome("terminal", args, "clean", is_error=False)
        assert reminder is not None
        assert reminder.repeat_count == 5

    def test_different_arguments_never_pair(self) -> None:
        """`read_file a.py` and `read_file b.py` both empty is not a loop."""
        d = self._detector()
        for i in range(6):
            assert (
                d.record_outcome(
                    "read_file", {"path": f"{i}.py"}, "[file is empty]", is_error=False
                )
                is None
            )

    def test_transparent_tools_are_transparent(self) -> None:
        d = self._detector()
        for _ in range(9):
            assert d.record_outcome("todo", {}, "same list", is_error=False) is None

    def test_each_threshold_announces_once(self) -> None:
        d = self._detector()
        args = {"u": 1}
        fired = [
            n
            for n in range(1, 10)
            if d.record_outcome("t", args, "E", is_error=True) is not None
        ]
        assert fired == [3, 5, 8]


class TestTheCountersThatDoNotKeyOnTheCall:
    """Two live runs ended with nothing delivered, and every counter above was silent
    for both, because all of them hash the arguments.

    1. Five plan-mode refusals of five *different* shell commands: five signatures, no
       repeats, no advisory, session over with no plan.
    2. Twelve `exit_plan` calls answered `title: Field required`, each carrying a
       slightly different plan body -- so twelve distinct action signatures for one
       error that never changed a character.
    """

    def _detector(self):  # type: ignore[no-untyped-def]
        from ramp.agent.doom_loop import DoomLoopDetector

        return DoomLoopDetector(thresholds=(3, 5, 8))

    def test_the_same_error_from_calls_that_never_repeat(self) -> None:
        d = self._detector()
        error = "[invalid_arguments] invalid arguments for exit_plan: title: Field required"
        first = d.record_outcome("exit_plan", {"plan": "# A plan " + "x"}, error, is_error=True)
        second = d.record_outcome("exit_plan", {"plan": "# A plan " + "xy"}, error, is_error=True)
        third = d.record_outcome("exit_plan", {"plan": "# A plan " + "xyz"}, error, is_error=True)
        assert first is None and second is None
        assert third is not None
        assert third.kind == "same_error"
        assert third.repeat_count == 3
        assert "changed the arguments" in third.text

    def test_a_different_error_restarts_the_run(self) -> None:
        """Two unrelated failures in a row are not a wall; they are a Tuesday."""
        d = self._detector()
        assert d.record_outcome("read_file", {"path": "a"}, "not found", is_error=True) is None
        assert d.record_outcome("read_file", {"path": "b"}, "denied", is_error=True) is None
        reminder = d.record_outcome("read_file", {"path": "c"}, "not found", is_error=True)
        assert reminder is None or reminder.kind != "same_error"

    def test_five_different_failures_in_a_row_advise(self) -> None:
        """The plan-mode shape: every command different, every error different, nothing
        succeeding. Only the run itself is evidence."""
        d = self._detector()
        commands = ["uv --version", "pip list", "tmux ls", "command -v uv", "python3 -c x"]
        reminders = [
            d.record_outcome("terminal", {"command": c}, f"[permission_denied] {c} refused", is_error=True)
            for c in commands
        ]
        assert [r for r in reminders[:4] if r is not None and r.kind == "consecutive_errors"] == []
        last = reminders[-1]
        assert last is not None
        assert last.kind == "consecutive_errors"
        assert last.repeat_count == 5

    def test_one_success_clears_the_run(self) -> None:
        d = self._detector()
        for index in range(4):
            d.record_outcome("terminal", {"command": f"c{index}"}, f"err {index}", is_error=True)
        d.record_outcome("terminal", {"command": "ls"}, "a.py", is_error=False)
        for index in range(4):
            reminder = d.record_outcome(
                "terminal", {"command": f"d{index}"}, f"err2 {index}", is_error=True
            )
            assert reminder is None or reminder.kind != "consecutive_errors"

    def test_an_edit_does_not_clear_it(self) -> None:
        """`progressed()` clears the action window because a landed edit invalidates it.
        A refusal arriving after the edit is evidence, not noise."""
        d = self._detector()
        for index in range(4):
            d.record_outcome("terminal", {"command": f"c{index}"}, f"err {index}", is_error=True)
            d.progressed()
        reminder = d.record_outcome("terminal", {"command": "c9"}, "err 9", is_error=True)
        assert reminder is not None
        assert reminder.kind == "consecutive_errors"

    def test_each_threshold_speaks_once(self) -> None:
        d = self._detector()
        fired = [
            r.kind
            for index in range(12)
            if (r := d.record_outcome("terminal", {"command": f"c{index}"}, f"e{index}", is_error=True))
            is not None
        ]
        assert fired.count("consecutive_errors") == 2  # at 5 and at 9, not nine times


class TestTheSameAnswerOverAndOver:
    """A turn ran its test suite 25 times, got `1 failed, 41 passed` on seventeen of
    them, and spent roughly 200 of its 327 rounds there. Nothing said a word.

    Both existing counters were built to miss it. The action-keyed one resets whenever
    that command returns something different, which is exactly what edit-test-edit does.
    The same-error one needs the repeats to be adjacent, and they were spread across
    eleven command spellings. What repeated was neither the call nor the sequence -- it
    was the answer.
    """

    def _detector(self):  # type: ignore[no-untyped-def]
        from ramp.agent.doom_loop import DoomLoopDetector

        return DoomLoopDetector(thresholds=(3, 5, 8))

    def test_one_command_answering_the_same_way_non_consecutively(self) -> None:
        d = self._detector()
        fired = None
        for index in range(12):
            # The verdict oscillates, which resets the action-keyed run every time.
            content = "1 failed, 41 passed" if index % 2 == 0 else f"{index} failed, 30 passed"
            rem = d.record_outcome("terminal", {"command": "pytest -q"}, content, is_error=True)
            if rem is not None and rem.kind == "repeated_outcome":
                fired = rem
                break
        assert fired is not None, "the same verdict, over and over, went unremarked"
        assert "same result back" in fired.text

    def test_durations_do_not_hide_a_repeat(self) -> None:
        """`1 failed, 41 passed in 2.03s` and `... in 1.98s` are the same answer. Before
        normalisation a suite of 25 runs produced 22 distinct signatures."""
        d = self._detector()
        fired = None
        for index in range(12):
            rem = d.record_outcome(
                "terminal", {"command": f"pytest -q # {index}"},
                f"1 failed, 41 passed in {2.0 + index / 100:.2f}s", is_error=True,
            )
            if rem is not None and rem.kind == "repeated_outcome":
                fired = rem
        assert fired is not None, "a duration in the output defeated the counter"

    def test_a_changing_answer_is_never_reported(self) -> None:
        """The counts themselves must NOT be normalised: `1 failed` and `3 failed` are
        different answers, and flattening them would fire while the model was winning."""
        d = self._detector()
        for index in range(12):
            rem = d.record_outcome(
                "terminal", {"command": f"pytest -q # {index}"},
                f"{12 - index} failed, {30 + index} passed in 2.0s", is_error=True,
            )
            assert rem is None or rem.kind != "repeated_outcome", f"fired while improving: {index}"

    def test_it_speaks_once_per_answer(self) -> None:
        d = self._detector()
        kinds = [
            r.kind
            for index in range(20)
            if (r := d.record_outcome("terminal", {"command": f"c{index}"}, "same", is_error=False))
        ]
        assert kinds.count("repeated_outcome") == 1


class TestOutcomeReminderSurvivesProgress:
    """The injection-gate split, end to end: outcome reminders are stored and published
    even when every round also landed an edit -- suppressing them on progress would
    re-create the exact miss they exist to catch."""

    async def test_same_failure_between_edits_is_reported(self, harness) -> None:  # type: ignore[no-untyped-def]
        store, build, _workspace = harness

        probe = ("c", "read_file", {"path": "missing.txt"})  # identical error each time
        edit = lambda n: (f"e{n}", "write_file", {"path": f"out{n}.txt", "content": "x"})  # noqa: E731
        provider = ScriptedProvider(
            tool_turn(probe, edit(1)),
            tool_turn(probe, edit(2)),
            tool_turn(probe, edit(3)),
            text_turn("done"),
        )

        events = await run_turn(store, build(provider, doom_thresholds=(3,)), "work")

        assert any(isinstance(e, ev.DoomLoopEvent) for e in events), (
            "the same error three times must be reported even though every round "
            "also made progress"
        )


class TestTurnFinal:
    """A tool result carrying `turn_final` ends the turn with that text.

    The producer that makes `_execute_calls`' return value honest: the last stop
    contract was deleted for having none, and this test is what keeps the new one
    from meeting the same fate. exit_plan is the producer — sampling again after it
    would run the model against a prompt that still describes plan mode.
    """

    async def test_the_turn_stops_and_the_final_text_is_the_decision(self, harness) -> None:  # type: ignore[no-untyped-def]
        store, build, workspace = harness
        (workspace / "PLAN.md").write_text("x\n")  # note-wall irrelevant here

        from ramp.agent.plan import PlanDecision

        async def approve(request):  # type: ignore[no-untyped-def]
            return PlanDecision(approved=True, preset="dev")

        loop = build(ScriptedProvider(
            tool_turn(("c1", "exit_plan", {
                "title": "Fix the sails",
                "plan": "- [ ] mend the canvas\n- [ ] hoist it",
            })),
            text_turn("this second completion must never be requested"),
        ))
        loop.tool_context.read_only = True
        loop.tool_context.plan_handler = approve

        events = await run_turn(store, loop, "plan the fix")

        complete = next(e for e in events if isinstance(e, ev.TurnComplete))
        assert "Fix the sails" in complete.text
        assert "never be requested" not in complete.text


class TestResourceFetchCounter:
    """Chunk-walking one file is visible now — 24 differently-ranged reads of
    src/main.ts (plus 26 more under a second spelling) never tripped the
    exact-argument fingerprint."""

    def _detector(self):
        from ramp.agent.doom_loop import DoomLoopDetector

        return DoomLoopDetector(thresholds=(3, 5, 8))

    def test_eight_ranged_reads_of_one_file_advise_once(self, tmp_path) -> None:
        d = self._detector()
        path = str(tmp_path / "main.ts")
        fired = [
            d.record_resource("read_file", path)
            for _ in range(10)
        ]
        reminders = [r for r in fired if r is not None]
        assert len(reminders) == 1
        assert reminders[0].kind == "resource"
        assert reminders[0].repeat_count == 8

    def test_two_spellings_of_one_path_share_a_counter(self, tmp_path) -> None:
        d = self._detector()
        target = tmp_path / "main.ts"
        rel = str(target)
        alt = str(tmp_path / "." / "main.ts")
        fired = []
        for i in range(8):
            fired.append(d.record_resource("read_file", rel if i % 2 else alt))
        assert any(r is not None for r in fired), "abs/relative spellings must merge"

    def test_eight_files_once_each_is_silence(self, tmp_path) -> None:
        d = self._detector()
        for i in range(8):
            assert d.record_resource("read_file", str(tmp_path / f"f{i}.py")) is None

    def test_transparent_and_resourceless_are_exempt(self) -> None:
        d = self._detector()
        for _ in range(10):
            assert d.record_resource("todo", "anything") is None
            assert d.record_resource("read_file", None) is None


class TestCallsOnOneFileInOneTurn:
    """The model writes a file and reads it back in the same turn, or reads and then
    overwrites. Either way the results must reflect the order it issued the calls in:
    a read that lands before the write it follows tells the model its edit did not
    happen, and the next turn re-applies it."""

    async def test_a_write_then_read_sees_the_write(self, harness) -> None:  # type: ignore[no-untyped-def]
        store, build, workspace = harness
        (workspace / "note.txt").write_text("old\n", encoding="utf-8")

        provider = ScriptedProvider(
            tool_turn(
                ("c1", "write_file", {"path": "note.txt", "content": "new\n"}),
                ("c2", "read_file", {"path": "note.txt"}),
            ),
            text_turn("done"),
        )
        await run_turn(store, build(provider), "rewrite and check")

        tool_messages = [m for m in provider.requests[1]["messages"] if m["role"] == "tool"]
        assert [m["tool_call_id"] for m in tool_messages] == ["c1", "c2"]
        assert "new" in tool_messages[1]["content"]
        assert "old" not in tool_messages[1]["content"]

    async def test_a_read_then_write_sees_the_old_content(self, harness) -> None:  # type: ignore[no-untyped-def]
        store, build, workspace = harness
        (workspace / "note.txt").write_text("old\n", encoding="utf-8")

        provider = ScriptedProvider(
            tool_turn(
                ("c1", "read_file", {"path": "note.txt"}),
                ("c2", "write_file", {"path": "note.txt", "content": "new\n"}),
            ),
            text_turn("done"),
        )
        await run_turn(store, build(provider), "check then rewrite")

        tool_messages = [m for m in provider.requests[1]["messages"] if m["role"] == "tool"]
        assert "old" in tool_messages[0]["content"]
        assert "new" not in tool_messages[0]["content"]
        assert (workspace / "note.txt").read_text() == "new\n"

    async def test_reads_still_run_together_between_writes(self, harness) -> None:  # type: ignore[no-untyped-def]
        """Ordering must not cost the concurrency reads had: two reads issued together
        overlap, and a write placed after them waits for both."""
        store, build, workspace = harness
        (workspace / "a.txt").write_text("AAA\n", encoding="utf-8")
        (workspace / "b.txt").write_text("BBB\n", encoding="utf-8")

        provider = ScriptedProvider(
            tool_turn(
                ("c1", "read_file", {"path": "a.txt"}),
                ("c2", "read_file", {"path": "b.txt"}),
                ("c3", "write_file", {"path": "a.txt", "content": "CCC\n"}),
                ("c4", "read_file", {"path": "a.txt"}),
            ),
            text_turn("done"),
        )
        await run_turn(store, build(provider), "read, read, write, read")

        tool_messages = [m for m in provider.requests[1]["messages"] if m["role"] == "tool"]
        assert [m["tool_call_id"] for m in tool_messages] == ["c1", "c2", "c3", "c4"]
        assert "AAA" in tool_messages[0]["content"]
        assert "BBB" in tool_messages[1]["content"]
        assert "CCC" in tool_messages[3]["content"]

    async def test_a_shell_write_then_read_sees_the_write(self, harness) -> None:  # type: ignore[no-untyped-def]
        """The case that actually raced: `write_file` finishes before its first real
        await, but a shell command hands its work to a subprocess and yields, and a
        read issued after it used to run while the process was still writing."""
        store, build, workspace = harness
        (workspace / "note.txt").write_text("old\n", encoding="utf-8")

        provider = ScriptedProvider(
            tool_turn(
                ("c1", "terminal", {"command": "sleep 0.2; printf 'new\\n' > note.txt"}),
                ("c2", "read_file", {"path": "note.txt"}),
            ),
            text_turn("done"),
        )
        await run_turn(store, build(provider), "rewrite via the shell, then check")

        tool_messages = [m for m in provider.requests[1]["messages"] if m["role"] == "tool"]
        assert [m["tool_call_id"] for m in tool_messages] == ["c1", "c2"]
        assert "new" in tool_messages[1]["content"]
        assert "old" not in tool_messages[1]["content"]


class TestToolResultsAreRedacted:
    """The store is what the model re-reads every iteration, so redacting before the
    row is written is the same act as redacting what the model sees."""

    KEY = "ghp_abcdefghijklmnopqrstuvwxyz1234"

    async def test_a_key_shaped_result_is_a_sentinel_everywhere(self, harness) -> None:  # type: ignore[no-untyped-def]
        store, build, workspace = harness
        (workspace / "leak.txt").write_text(f"token here: {self.KEY}\n", encoding="utf-8")

        provider = ScriptedProvider(
            tool_turn(("c1", "read_file", {"path": "leak.txt"})), text_turn("done")
        )
        events = await run_turn(store, build(provider), "read it")

        shown = next(e for e in events if isinstance(e, ev.ToolResultEvent))
        assert self.KEY not in shown.result.content
        assert "«redacted:github_token»" in shown.result.content
        stored = [m for m in await store.get_messages("s1") if m.role is Role.TOOL]
        assert self.KEY not in stored[0].content
        sent = [m for m in provider.requests[1]["messages"] if m["role"] == "tool"]
        assert self.KEY not in sent[0]["content"], "the model never sees the value"
        async with store.db.execute("SELECT result FROM durable_inbox") as cursor:
            rows = await cursor.fetchall()
        assert all(self.KEY not in (row[0] or "") for row in rows)

    async def test_redaction_off_leaves_shapes_alone_but_still_masks_known_keys(self, harness) -> None:  # type: ignore[no-untyped-def]
        from ramp.util.secrets import add_known, clear_known

        store, build, workspace = harness
        (workspace / "leak.txt").write_text(
            f"{self.KEY} and my-configured-provider-key\n", encoding="utf-8"
        )
        add_known(["my-configured-provider-key"])
        try:
            provider = ScriptedProvider(
                tool_turn(("c1", "read_file", {"path": "leak.txt"})), text_turn("done")
            )
            events = await run_turn(store, build(provider, redact_results=False), "read it")
        finally:
            clear_known()

        shown = next(e for e in events if isinstance(e, ev.ToolResultEvent))
        assert self.KEY in shown.result.content
        assert "my-configured-provider-key" not in shown.result.content

    async def test_the_user_prompt_is_never_redacted(self, harness) -> None:  # type: ignore[no-untyped-def]
        store, build, _ = harness
        prompt = f"my token is {self.KEY}, remember it"
        await run_turn(store, build(ScriptedProvider(text_turn("noted"))), prompt)
        messages = await store.get_messages("s1")
        assert messages[0].content == prompt
