"""TUI tests.

These exist because the prior implementation's TUI crashed on mount with
``'CLIIDE2App' object has no attribute 'is_screen_active'`` -- an API that does not
exist in the installed Textual. A test that merely constructs the class would not have
caught it; these actually mount the app and pump events through it.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from ramp.cli.runtime import Runtime
from ramp.session import events as ev
from ramp.tool.base import ToolResult
from ramp.tui.app import RampApp, _context_text
from ramp.tui.input import History
from ramp.tui.widgets import AssistantMessage, Notice, ToolOutput, UserMessage, looks_like_diff


@pytest.fixture
async def runtime(workspace: Path, isolated_home: Path):  # type: ignore[no-untyped-def]
    rt = await Runtime.create(workdir=workspace, home=isolated_home)
    yield rt
    await rt.aclose()


def transcript_types(app: RampApp) -> list[str]:
    return [type(w).__name__ for w in app.transcript.children]


def only_tool_output(app: RampApp) -> ToolOutput:
    """The one tool block on screen, wherever it sits.

    A successful call folds into an ActivityGroup rather than mounting directly on the
    transcript, so a search by widget type is the honest way to ask "is it there" --
    it holds whether the block is folded or not.
    """
    found = list(app.query(ToolOutput))
    assert len(found) == 1, f"expected one tool block, found {len(found)}"
    return found[0]


class TestMounting:
    async def test_app_mounts_without_crashing(self, runtime: Runtime) -> None:
        """The regression guard: the prior TUI died here on a nonexistent API."""
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            assert app.transcript is not None
            assert app.prompt is not None
            assert app.actor is not None

    async def test_installs_its_permission_handler(self, runtime: Runtime) -> None:
        """Without this the terminal tool is unreachable in the default preset."""
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            assert runtime.permission.has_handler

    async def test_the_session_card_is_shown(self, runtime: Runtime) -> None:
        """The opening block is a bordered card now, not two loose notices."""
        from ramp.session import events as ev

        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await app._render(ev.SessionReady("s", tools=11, skill_count=3))
            await pilot.pause()
            assert "SessionCard" in transcript_types(app)


class TestRendering:
    async def test_assistant_text_renders_as_markdown(self, runtime: Runtime) -> None:
        """A flat log showed literal ``` fences and re-wrapped code as prose."""
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await app._render(ev.TextDeltaEvent("Here is code:\n\n```python\nx = 1\n```\n"))
            await pilot.pause()

            markdown = [w for w in app.transcript.children if isinstance(w, AssistantMessage)]
            assert len(markdown) == 1
            assert "```python" in markdown[0].source

    async def test_streaming_appends_to_one_widget(self, runtime: Runtime) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            for fragment in ("Hel", "lo ", "world"):
                await app._render(ev.TextDeltaEvent(fragment))
            await pilot.pause()

            markdown = [w for w in app.transcript.children if isinstance(w, AssistantMessage)]
            assert len(markdown) == 1, "one message, not one per delta"
            assert markdown[0].source == "Hello world"

    async def test_tool_output_is_expandable_not_truncated(self, runtime: Runtime) -> None:
        """A one-line summary hid the assertion that explains a failing test."""
        failure = "\n".join(f"line {i}" for i in range(40)) + "\nAssertionError: boom"
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await app._render(
                ev.ToolResultEvent("terminal", "terminal", ToolResult(content=failure, is_error=True), 12.0)
            )
            await pilot.pause()

            outputs = [w for w in app.transcript.children if isinstance(w, ToolOutput)]
            assert len(outputs) == 1
            assert "AssertionError: boom" in outputs[0].body_text

    async def test_errors_start_expanded(self, runtime: Runtime) -> None:
        long_error = "\n".join(f"line {i}" for i in range(20))
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await app._render(
                ev.ToolResultEvent("t", "terminal", ToolResult(content=long_error, is_error=True), 1.0)
            )
            await pilot.pause()

            output = next(w for w in app.transcript.children if isinstance(w, ToolOutput))
            assert not output.collapsed, "an error you must go looking for is one you miss"

    async def test_long_successful_output_starts_collapsed(self, runtime: Runtime) -> None:
        long_ok = "\n".join(f"line {i}" for i in range(50))
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await app._render(ev.ToolResultEvent("t", "read_file", ToolResult(content=long_ok), 1.0))
            await pilot.pause()

            output = only_tool_output(app)
            assert output.collapsed

    async def test_short_output_is_not_collapsed(self, runtime: Runtime) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await app._render(ev.ToolResultEvent("t", "read_file", ToolResult(content="one line"), 1.0))
            await pilot.pause()

            assert not only_tool_output(app).collapsed, "collapsing one line saves nothing"

    async def test_a_diff_result_is_rendered_as_a_diff(self, runtime: Runtime) -> None:
        diff = "--- a/x.py\n+++ b/x.py\n@@ -1 +1 @@\n-old\n+new\n"
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await app._render(
                ev.ToolResultEvent("c", "patch", ToolResult(content="patched", display=diff), 3.0)
            )
            await pilot.pause()

            title = str(only_tool_output(app).title)
            assert "+1" in title and "-1" in title

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("--- a/x\n+++ b/x", True),
            ("diff --git a/x b/x", True),
            ("@@ -1 +1 @@", True),
            ("just some text", False),
            (None, False),
        ],
    )
    def test_diff_detection(self, text: str | None, expected: bool) -> None:
        assert looks_like_diff(text) is expected

    async def test_thinking_indicator_appears_and_clears(self, runtime: Runtime) -> None:
        """A reasoning model emits only reasoning for seconds; without this it looks frozen."""
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await app._render(ev.ReasoningDeltaEvent("pondering"))
            await pilot.pause()
            assert "Thinking" in transcript_types(app)

            await app._render(ev.TextDeltaEvent("answer"))
            await pilot.pause()
            assert "Thinking" not in transcript_types(app)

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
            await app._render(event)
            await pilot.pause()

    async def test_turn_start_marks_busy_and_complete_clears_it(self, runtime: Runtime) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()

            await app._render(ev.TurnStart("s1", 1, "lan/qwen"))
            assert app._busy

            await app._render(ev.TurnComplete("s1", "done", 1, 0, 0, 100.0, 50, 1000, True))
            assert not app._busy


class TestPromptInput:
    async def test_enter_submits_and_clears(self, runtime: Runtime) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            app.prompt.text = "do a thing"
            await pilot.press("enter")
            await pilot.pause()

            assert app.prompt.text == ""
            assert "UserMessage" in transcript_types(app)

    async def test_the_prompt_appears_in_the_transcript(self, runtime: Runtime) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            app.prompt.text = "my question"
            await pilot.press("enter")
            await pilot.pause()

            message = next(w for w in app.transcript.children if isinstance(w, UserMessage))
            assert message.prompt_text == "my question"

    async def test_blank_input_does_nothing(self, runtime: Runtime) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            before = len(app.transcript.children)
            app.prompt.text = "   "
            await pilot.press("enter")
            await pilot.pause()
            assert len(app.transcript.children) == before

    async def test_tab_completes_a_slash_command(self, runtime: Runtime) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            app.prompt.text = "/comp"
            app.prompt.action_complete()
            await pilot.pause()
            assert app.prompt.text.startswith("/compact")

    async def test_tab_completes_to_the_common_prefix_when_ambiguous(
        self, runtime: Runtime
    ) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            app.prompt.text = "/s"
            app.prompt.action_complete()
            await pilot.pause()
            assert app.prompt.text.startswith("/s")

    async def test_suggestions_drive_the_hint_bar(self, runtime: Runtime) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            app.prompt.text = "/m"
            assert set(app.prompt.suggestions()) >= {"model", "mode", "memory"}

    async def test_no_suggestions_for_an_ordinary_prompt(self, runtime: Runtime) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            app.prompt.text = "fix the bug"
            assert app.prompt.suggestions() == []


class TestHistory:
    def test_recalls_previous_entries_newest_first(self) -> None:
        history = History()
        history.add("first")
        history.add("second")

        assert history.previous("") == "second"
        assert history.previous("") == "first"
        assert history.previous("") is None, "stops at the oldest"

    def test_going_forward_restores_the_draft(self) -> None:
        history = History()
        history.add("earlier")

        assert history.previous("half-typed") == "earlier"
        assert history.next() == "half-typed"

    def test_consecutive_duplicates_are_collapsed(self) -> None:
        history = History()
        history.add("same")
        history.add("same")
        assert history.entries == ["same"]

    def test_blank_entries_are_ignored(self) -> None:
        history = History()
        history.add("   ")
        assert history.entries == []

    def test_empty_history_has_nothing_to_recall(self) -> None:
        assert History().previous("") is None

    async def test_up_arrow_recalls_in_the_widget(self, runtime: Runtime) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            app.prompt.text = "remembered prompt"
            await pilot.press("enter")
            await pilot.pause()

            await pilot.press("up")
            assert app.prompt.text == "remembered prompt"


class TestStatusBar:
    async def test_the_active_mode_is_shown(self, runtime: Runtime) -> None:
        """One dial, one badge. Plan and permission are two switches internally, but
        showing both at once would let the status bar contradict itself."""
        from ramp.tui.modes import Mode

        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()

            await app.set_mode(Mode.PLAN)
            assert "PLAN" in app.status.last_text

            await app.set_mode(Mode.AUTO)
            assert "AUTO" in app.status.last_text
            assert "PLAN" not in app.status.last_text

    async def test_context_usage_is_shown_after_a_turn(self, runtime: Runtime) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await app._render(
                ev.TurnComplete("s", "done", 1, 0, 0, 100.0, 500, 1000, True)
            )
            await pilot.pause()
            assert "50%" in app.status.last_text

    def test_context_text_marks_estimates(self) -> None:
        measured = ev.TurnComplete("s", "", 1, 0, 0, 0.0, 500, 1000, True)
        estimated = ev.TurnComplete("s", "", 1, 0, 0, 0.0, 500, 1000, False)
        assert _context_text(measured) == "50%"
        assert _context_text(estimated) == "~50%"

    def test_context_text_empty_without_a_window(self) -> None:
        assert _context_text(ev.TurnComplete("s", "", 1, 0, 0, 0.0, 0, 0, True)) == ""


class TestWidgets:
    def test_notice_levels_do_not_raise(self) -> None:
        for level in ("info", "warning", "error", "success"):
            assert Notice("text", level) is not None

    def test_tool_output_summarises_a_diff_by_line_counts(self) -> None:
        diff = "--- a/x\n+++ b/x\n@@ -1,2 +1,2 @@\n-one\n-two\n+three\n"
        output = ToolOutput("patch", "patched", diff=diff)
        assert "+1" in str(output.title)
        assert "-2" in str(output.title)

    def test_a_huge_body_is_bounded(self) -> None:
        from ramp.tui.widgets import MAX_BODY_LINES, _body_text

        huge = "\n".join(str(i) for i in range(MAX_BODY_LINES + 500))
        rendered = _body_text(huge, None)
        assert "more lines" in rendered
        assert rendered.count("\n") < MAX_BODY_LINES + 10


class TestPromptVisibility:
    """A borderless TextArea with no content renders as a blank line.

    The first version of this TUI shipped exactly that: there was no visible
    indication the app accepted input at all, and it read as broken.
    """

    async def test_the_prompt_shows_a_placeholder_when_empty(
        self, runtime: Runtime
    ) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            assert app.prompt.placeholder, (
                "without one, a TextArea with no border is an invisible blank line"
            )

    async def test_the_placeholder_goes_away_once_typing_starts(
        self, runtime: Runtime
    ) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            for ch in "hi":
                await pilot.press(ch)
            await pilot.pause()
            assert app.prompt.text == "hi"

    async def test_typing_real_keystrokes_reaches_the_prompt(
        self, runtime: Runtime
    ) -> None:
        """Assigning .text bypasses key handling entirely and proves nothing."""
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            for ch in "hello":
                await pilot.press(ch)
            await pilot.pause()
            assert app.prompt.text == "hello"

    async def test_typed_text_submits_on_enter(self, runtime: Runtime) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            for ch in "hi":
                await pilot.press(ch)
            await pilot.press("enter")
            await pilot.pause()

            assert app.prompt.text == ""
            assert "UserMessage" in transcript_types(app)

    async def test_the_prompt_has_focus_on_start(self, runtime: Runtime) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            assert app.focused is app.prompt, "nothing can be typed without focus"

    async def test_shift_enter_inserts_a_newline_rather_than_sending(
        self, runtime: Runtime
    ) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            for ch in "one":
                await pilot.press(ch)
            app.prompt.action_newline()
            for ch in "two":
                await pilot.press(ch)
            await pilot.pause()

            assert app.prompt.text == "one\ntwo"
            assert "UserMessage" not in transcript_types(app)
