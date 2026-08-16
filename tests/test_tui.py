"""TUI tests.

These exist because the prior implementation's TUI crashed on mount with
``'CLIIDE2App' object has no attribute 'is_screen_active'`` -- an API that does not
exist in the installed Textual. A test that merely constructs the class would not have
caught it; these actually mount the app and pump events through it.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from textual.widgets import Input, RichLog

from ramp.cli.runtime import Runtime
from ramp.session import events as ev
from ramp.tool.base import ToolResult
from ramp.tui.app import RampApp, _context_text, _first_line


@pytest.fixture
async def runtime(workspace: Path, isolated_home: Path):  # type: ignore[no-untyped-def]
    rt = await Runtime.create(workdir=workspace, home=isolated_home)
    yield rt
    await rt.aclose()


class TestMounting:
    async def test_app_mounts_without_crashing(self, runtime: Runtime) -> None:
        """The regression guard: the prior TUI died here on a nonexistent API."""
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            assert app.query_one("#transcript", RichLog) is not None
            assert app.query_one("#prompt", Input) is not None
            assert app.actor is not None

    async def test_installs_its_permission_handler(self, runtime: Runtime) -> None:
        """Without this the terminal tool is unreachable in the default preset."""
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            assert runtime.permission.has_handler

    async def test_ready_message_is_shown(self, runtime: Runtime) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            assert app.transcript.lines, "the transcript should not be empty on start"


class TestEventRendering:
    @pytest.mark.parametrize(
        "event",
        [
            ev.TurnStart("s1", 1, "lan/qwen"),
            ev.TextDeltaEvent("hello\n"),
            ev.ReasoningDeltaEvent("thinking\n"),
            ev.ToolCallStartEvent("c1", "read_file"),
            ev.ToolResultEvent("c1", "read_file", ToolResult(content="ok"), 12.0),
            ev.ToolResultEvent("c1", "patch", ToolResult(content="bad", is_error=True), 3.0),
            ev.CheckpointEvent("abc123", 4),
            ev.CompactionEvent(40, 9, 1000, 200, "two-pass"),
            ev.DoomLoopEvent("read_file", 3),
            ev.StatusEvent("working", "info"),
            ev.StatusEvent("careful", "warning"),
            ev.TurnComplete("s1", "done", 2, 10, 20, 500.0, 100, 1000, True),
            ev.TurnCancelled("s1"),
            ev.ErrorEvent(RuntimeError("boom")),
        ],
    )
    async def test_every_event_type_renders(self, runtime: Runtime, event) -> None:  # type: ignore[no-untyped-def]
        """A renderer that crashes on one event type takes the whole UI down."""
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            app._render(event)  # must not raise
            await pilot.pause()

    async def test_turn_start_marks_busy_and_complete_clears_it(
        self, runtime: Runtime
    ) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()

            app._render(ev.TurnStart("s1", 1, "lan/qwen"))
            assert app._busy

            app._render(ev.TurnComplete("s1", "done", 1, 0, 0, 100.0, 50, 1000, True))
            assert not app._busy

    async def test_text_deltas_buffer_into_whole_lines(self, runtime: Runtime) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            before = len(app.transcript.lines)

            for fragment in ("par", "tial ", "line"):
                app._render(ev.TextDeltaEvent(fragment))
            await pilot.pause()
            assert len(app.transcript.lines) == before, "no newline yet, nothing written"

            app._render(ev.TextDeltaEvent("\n"))
            await pilot.pause()
            assert len(app.transcript.lines) > before


class TestPromptRouting:
    async def test_a_pending_question_consumes_the_next_line(
        self, runtime: Runtime
    ) -> None:
        """Answering a permission prompt must not be sent to the model as a new task."""
        import asyncio

        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()

            answer_task = asyncio.create_task(app._ask("allow this?"))
            await pilot.pause()

            app.query_one("#prompt", Input).value = "yes"
            await pilot.press("enter")
            await pilot.pause()

            assert await asyncio.wait_for(answer_task, timeout=2) == "yes"
            assert app._pending_ask is None


class TestHelpers:
    def test_first_line_truncates(self) -> None:
        assert _first_line("a\nb\nc") == "a"
        assert _first_line("x" * 200).endswith("…")

    def test_context_text_marks_estimates(self) -> None:
        measured = ev.TurnComplete("s", "", 1, 0, 0, 0.0, 500, 1000, True)
        estimated = ev.TurnComplete("s", "", 1, 0, 0, 0.0, 500, 1000, False)
        assert _context_text(measured) == "50%"
        assert _context_text(estimated) == "~50%"

    def test_context_text_empty_without_a_window(self) -> None:
        assert _context_text(ev.TurnComplete("s", "", 1, 0, 0, 0.0, 0, 0, True)) == ""
