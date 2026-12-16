"""`waive run --json`: the session's event stream as newline-delimited JSON.

Nothing machine-readable existed: CI, scripts and any future editor integration had
to scrape rich text. Every line is one object with a stable `type`; the final
`summary` carries an explicit exit code so a scripter never infers one.
"""

from __future__ import annotations

import io
import json
import typing
from pathlib import Path

from ramp.cli.jsonl import JsonRenderer, outcome_for
from ramp.session import events as ev
from ramp.session.actor import SessionActor
from ramp.session.events import EVENT_NAMES, to_wire
from ramp.tool.base import ToolResult
from tests.scripted import ScriptedProvider, in_stream_error, text_turn, tool_turn

FIXTURES = Path(__file__).parent / "fixtures" / "sse"


async def render(store, loop, prompt: str, session_id: str = "s1", **options) -> list[dict]:  # type: ignore[no-untyped-def]
    out = io.StringIO()
    renderer = JsonRenderer(out=out, **options)
    session = await store.create_session(session_id=session_id)
    actor = SessionActor(session.id, loop.run_turn)
    actor.start()
    try:
        await renderer.run(actor, prompt)
    finally:
        await actor.stop()
    lines = [line for line in out.getvalue().splitlines() if line]
    return [json.loads(line) for line in lines]


class TestTheStream:
    async def test_every_line_is_one_json_object_with_a_type(self, harness) -> None:  # type: ignore[no-untyped-def]
        store, build, workspace = harness
        (workspace / "a.py").write_text("x = 1\n")
        provider = ScriptedProvider(tool_turn(("c1", "read_file", {"path": "a.py"})), text_turn("done"))
        objects = await render(store, build(provider), "read it")
        assert objects and all(isinstance(o.get("type"), str) for o in objects)

    async def test_the_event_sequence_carries_the_expected_types(self, harness) -> None:  # type: ignore[no-untyped-def]
        store, build, workspace = harness
        (workspace / "a.py").write_text("x = 1\n")
        provider = ScriptedProvider(tool_turn(("c1", "read_file", {"path": "a.py"})), text_turn("done"))
        objects = await render(store, build(provider), "read it")
        types = [o["type"] for o in objects]
        for expected in ("turn_start", "tool_call", "tool_result", "text_delta", "turn_complete"):
            assert expected in types, types
        assert types.index("tool_call") < types.index("tool_result") < types.index("turn_complete")
        calls = [o for o in objects if o["type"] == "tool_call"]
        assert calls[-1]["arguments"]["path"] == "a.py"
        result = next(o for o in objects if o["type"] == "tool_result")
        assert result["is_error"] is False and "x = 1" in result["content"]

    async def test_turn_complete_carries_text_files_and_usage(self, harness) -> None:  # type: ignore[no-untyped-def]
        store, build, workspace = harness
        (workspace / "a.py").write_text("x = 1\n")
        provider = ScriptedProvider(tool_turn(("c1", "read_file", {"path": "a.py"})), text_turn("done"))
        objects = await render(store, build(provider), "read it")
        complete = next(o for o in objects if o["type"] == "turn_complete")
        assert complete["text"] == "done"
        assert complete["iterations"] == 2
        assert isinstance(complete["files_changed"], list)

    async def test_reasoning_is_omitted_unless_asked(self, harness) -> None:  # type: ignore[no-untyped-def]
        store, build, _ = harness
        body = (FIXTURES / "reasoning_then_text.sse").read_bytes()
        quiet = await render(store, build(ScriptedProvider(body)), "think")
        assert not any(o["type"] == "reasoning_delta" for o in quiet)
        shown = await render(store, build(ScriptedProvider(body)), "think", session_id="s2", show_reasoning=True)
        assert any(o["type"] == "reasoning_delta" for o in shown)

    async def test_quiet_drops_deltas_but_keeps_structure(self, harness) -> None:  # type: ignore[no-untyped-def]
        store, build, _ = harness
        objects = await render(store, build(ScriptedProvider(text_turn("hello"))), "hi", quiet=True)
        types = [o["type"] for o in objects]
        assert "text_delta" not in types and "turn_complete" in types

    async def test_a_provider_error_serialises_its_kind(self, harness) -> None:  # type: ignore[no-untyped-def]
        """An overflow the loop cannot recover from (one message: nothing to trim)
        ends the turn with a typed error; a retryable one would simply be retried."""
        store, build, _ = harness
        objects = await render(store, build(ScriptedProvider(in_stream_error("prompt is too long"))), "hi")
        failure = next(o for o in objects if o["type"] == "error")
        assert failure["kind"] == "context_overflow"
        assert isinstance(failure["message"], str) and "fatal" in failure

    async def test_a_tool_error_is_marked(self, harness) -> None:  # type: ignore[no-untyped-def]
        store, build, _ = harness
        provider = ScriptedProvider(tool_turn(("c1", "read_file", {"path": "missing.py"})), text_turn("oh"))
        objects = await render(store, build(provider), "read it")
        result = next(o for o in objects if o["type"] == "tool_result")
        assert result["is_error"] is True

    def test_nothing_but_json_reaches_the_output_stream(self) -> None:
        """Markup-looking text must not be rendered as markup."""
        out = io.StringIO()
        renderer = JsonRenderer(out=out)
        renderer.handle(ev.StatusEvent("[dim]looks like [bold]markup[/]", "warning"))
        renderer.handle(ev.TextDeltaEvent("a \"quoted\" line\nwith a newline"))
        for line in out.getvalue().splitlines():
            parsed = json.loads(line)
            assert parsed["type"] in ("status", "text_delta")
        assert "[dim]looks like [bold]markup[/]" in out.getvalue()


class TestTheWireTable:
    def test_every_session_event_has_a_wire_name(self) -> None:
        for cls in typing.get_args(ev.SessionEvent):
            assert cls in EVENT_NAMES, cls.__name__

    def test_every_event_round_trips_through_json(self) -> None:
        samples: list[ev.SessionEvent] = [
            ev.SessionReady("s"), ev.HookFiredEvent("post_tool", "patch"), ev.TurnStart("s", 1, "m"),
            ev.TextDeltaEvent("t"), ev.ReasoningDeltaEvent("r"), ev.ToolCallStartEvent("c", "read_file", {"path": "a"}),
            ev.ToolResultEvent("c", "read_file", ToolResult("x", display="d", paths=["a"])),
            ev.PermissionDecisionEvent("bash", "ls", "terminal", True, False, "preset_allow"),
            ev.CompactionEvent(1, 2, 3, 4, "m"), ev.DoomLoopEvent("t", 3), ev.CheckpointEvent("r", 2),
            ev.TurnComplete("s", "t", 1), ev.TurnCancelled("s"), ev.ErrorEvent(RuntimeError("x")),
            ev.StatusEvent("s"),
            ev.SessionPreparing("s1", "checking models"),
        ]
        assert {type(s) for s in samples} == set(typing.get_args(ev.SessionEvent))
        for sample in samples:
            wire = to_wire(sample)
            assert wire["type"] == EVENT_NAMES[type(sample)]
            json.dumps(wire)

    def test_a_tool_result_is_flattened_without_the_display_form(self) -> None:
        wire = to_wire(ev.ToolResultEvent("c", "read_file", ToolResult("x", display="rich", paths=["a"]), 3.5))
        assert wire["content"] == "x" and wire["paths"] == ["a"] and wire["duration_ms"] == 3.5
        assert "display" not in wire and "result" not in wire


class TestExitCodes:
    def test_outcomes_map_to_exit_codes(self) -> None:
        assert outcome_for(complete=ev.TurnComplete("s", "t", 1), errored=False) == ("ok", 0)
        assert outcome_for(complete=ev.TurnComplete("s", "t", 9, hit_iteration_limit=True), errored=False) == ("iteration_limit", 3)
        assert outcome_for(complete=None, errored=True) == ("error", 1)
        assert outcome_for(complete=None, errored=False, cancelled=True) == ("cancelled", 130)
        assert outcome_for(complete=ev.TurnComplete("s", "t", 1), errored=False, until_ok=False) == ("error", 1)
