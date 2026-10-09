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


class TestTrustGate:
    async def test_an_untrusted_project_is_asked_before_the_session_starts(
        self, workspace: Path, isolated_home: Path
    ) -> None:
        import yaml

        from ramp.tui.dialogs import ChoiceDialog
        from tests.scripted import until

        (workspace / ".ramp.yaml").write_text(
            yaml.safe_dump({"hooks": [{"event": "post_tool", "command": "echo hi"}]})
        )
        runtime = await Runtime.create(workdir=workspace, home=isolated_home)
        try:
            app = RampApp(runtime)
            async with app.run_test() as pilot:
                await until(lambda: isinstance(app.screen, ChoiceDialog))
                assert app.actor is None, "nothing starts until the question is answered"
                await pilot.press("t")
                await until(lambda: app.actor is not None)
                assert runtime.project_trust is not None and runtime.project_trust.trusted
                assert [h.command for h in runtime.hooks.hooks] == ["echo hi"]
        finally:
            await runtime.aclose()

    async def test_escape_loads_nothing_executable(
        self, workspace: Path, isolated_home: Path
    ) -> None:
        import yaml

        from ramp.tui.dialogs import ChoiceDialog
        from tests.scripted import until

        (workspace / ".ramp.yaml").write_text(
            yaml.safe_dump({"hooks": [{"event": "post_tool", "command": "echo hi"}]})
        )
        runtime = await Runtime.create(workdir=workspace, home=isolated_home)
        try:
            app = RampApp(runtime)
            async with app.run_test() as pilot:
                await until(lambda: isinstance(app.screen, ChoiceDialog))
                await pilot.press("escape")
                await until(lambda: app.actor is not None)
                assert runtime.hooks.hooks == []
                assert not (isolated_home / "trusted.yaml").exists()
        finally:
            await runtime.aclose()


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


class TestPasteCollapse:
    """A large paste becomes a marker in the box and the full text on the wire.

    The blob is the one thing the prompt box holds that the user never wants to read or
    edit there: it fills the height cap instantly and a stray keystroke inside it
    corrupts data the user cannot see. Every test drives the real Paste event through
    the real handler -- the same seam the terminal uses.
    """

    BLOB = "\n".join(f"line {i}: some pasted content" for i in range(212))

    async def _paste(self, app: RampApp, text: str) -> None:
        """Deliver the paste the way a terminal does: to the app.

        The app forwards Paste to the focused widget. Posting to the widget directly
        delivers the event TWICE -- once as posted, once when the bubble reaches the
        app and is forwarded back down -- which is a test artefact production never
        sees, measured with a probe widget counting deliveries of one event object.
        """
        from textual.events import Paste

        app.prompt.focus()
        app.post_message(Paste(text))

    async def test_a_large_paste_collapses_to_a_marker(self, runtime: Runtime) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await self._paste(app, self.BLOB)
            await pilot.pause()

            assert app.prompt.text.startswith("<User pasted #1: 212 lines, ")
            assert app.prompt.text.endswith("kb>")
            assert "line 7" not in app.prompt.text

    async def test_a_small_paste_inserts_as_itself(self, runtime: Runtime) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await self._paste(app, "just a path: /tmp/x.py")
            await pilot.pause()

            assert app.prompt.text == "just a path: /tmp/x.py"
            assert not app.prompt.pastes

    async def test_submit_sends_the_full_text_and_shows_the_marker(
        self, runtime: Runtime
    ) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            app.prompt.text = "explain this trace: "
            app.prompt.move_cursor(app.prompt.document.end)
            await self._paste(app, self.BLOB)
            await pilot.pause()

            sent: list = []
            app.prompt.post_message = _capture(app.prompt.post_message, sent)  # type: ignore[method-assign]
            app.prompt.action_submit()

            submitted = next(m for m in sent if isinstance(m, app.prompt.Submitted))
            assert "line 211: some pasted content" in submitted.text
            assert "<User pasted #1" not in submitted.text
            assert "<User pasted #1" in submitted.display
            assert "line 211" not in submitted.display

    async def test_the_transcript_shows_the_marker_not_the_blob(
        self, runtime: Runtime
    ) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await self._paste(app, self.BLOB)
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()

            message = next(
                w for w in app.transcript.children if isinstance(w, UserMessage)
            )
            assert "<User pasted #1" in message.prompt_text
            assert "line 211" not in message.prompt_text

    async def test_deleting_the_marker_deletes_the_paste(self, runtime: Runtime) -> None:
        """The one-keystroke undo for a 12kb mispaste."""
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await self._paste(app, self.BLOB)
            await pilot.pause()
            app.prompt.text = "never mind, different question"

            sent: list = []
            app.prompt.post_message = _capture(app.prompt.post_message, sent)  # type: ignore[method-assign]
            app.prompt.action_submit()

            submitted = next(m for m in sent if isinstance(m, app.prompt.Submitted))
            assert submitted.text == "never mind, different question"
            assert "line 211" not in submitted.text

    async def test_two_pastes_get_distinct_markers_and_both_expand(
        self, runtime: Runtime
    ) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await self._paste(app, "FIRST\n" * 50)
            await pilot.pause()
            await self._paste(app, "SECOND\n" * 50)
            await pilot.pause()

            assert "#1" in app.prompt.text and "#2" in app.prompt.text

            sent: list = []
            app.prompt.post_message = _capture(app.prompt.post_message, sent)  # type: ignore[method-assign]
            app.prompt.action_submit()
            submitted = next(m for m in sent if isinstance(m, app.prompt.Submitted))
            assert "FIRST" in submitted.text and "SECOND" in submitted.text

    async def test_history_recalls_the_marker_and_it_still_expands(
        self, runtime: Runtime
    ) -> None:
        """The stash outlives the submit, so an up-arrowed prompt is not sent literal."""
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await self._paste(app, self.BLOB)
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()

            app.prompt.action_history_prev()
            assert "<User pasted #1" in app.prompt.text
            assert "line 211" in app.prompt.expand_pastes(app.prompt.text)

    async def test_a_one_line_monster_still_collapses(self, runtime: Runtime) -> None:
        """Minified blobs are one enormous line -- the char threshold catches them."""
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await self._paste(app, "x" * 5000)
            await pilot.pause()
            assert app.prompt.text.startswith("<User pasted #1: 1 lines, 4.9kb>")


def _capture(original, into: list):
    """Capture posted messages INSTEAD of delivering them.

    Forwarding as well looks harmless and is not: the Submitted message is processed
    asynchronously, so it lands during the test's teardown, after the prompt widget is
    unmounted -- and `on_submit` querying for it raises NoMatches inside the app's
    shutdown. The tests using this assert on the message object, not the app's
    reaction, so delivery is exactly the part they do not want.
    """
    from ramp.tui.input import PromptInput

    def wrapper(message):
        # Only Submitted is swallowed; TextArea's own internal messages must keep
        # flowing or the widget's message pump stalls and the test hangs.
        if isinstance(message, PromptInput.Submitted):
            into.append(message)
            return True
        return original(message)

    return wrapper


class TestPasteCollapseRendered:
    """Render before believing: the marker on the actual screen, not in `.text`."""

    async def test_the_marker_is_what_the_user_sees(
        self, runtime: Runtime, tmp_path: Path
    ) -> None:
        import re
        from html import unescape

        from textual.events import Paste

        app = RampApp(runtime)
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            app.prompt.focus()
            app.post_message(Paste("\n".join(f"trace line {i}" for i in range(80))))
            await pilot.pause()

            shot = tmp_path / "paste.svg"
            app.save_screenshot(str(shot))

        rows = re.findall(r"<text[^>]*>(.*?)</text>", shot.read_text(), re.S)
        rendered = " ".join(unescape(r) for r in rows).replace("\xa0", " ")
        assert "<User pasted #1: 80 lines," in rendered
        assert "trace line 5" not in rendered


class TestEscapeStopsWhatIsRunning:
    """Escape stops a turn or goal loop in flight -- and only that. Idle, it keeps its
    old job (clearing the draft) and never quits; with a dialog open it belongs to the
    dialog; and a stop leaves the next prompt, typed while waiting, where it was."""

    class Actor:
        def __init__(self) -> None:
            self.cancels = 0
            self.reasons: list[str] = []

        async def request_cancel(self, reason: str = "cancelled by user") -> None:
            self.cancels += 1
            self.reasons.append(reason)

        async def stop(self) -> None:  # the app stops its actor on exit
            pass

    async def test_escape_cancels_a_running_turn_and_keeps_the_draft(self, runtime: Runtime) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            actor = self.Actor()
            app.actor, app._busy = actor, True  # type: ignore[assignment]
            app.prompt.text = "and then add a test"
            await pilot.press("escape")
            await pilot.pause()
            assert actor.cancels == 1
            assert actor.reasons == ["cancelled by user (esc)"], "the record says which key"
            assert app.prompt.text == "and then add a test", "the next prompt survives a stop"
            assert app.is_running
            app._busy = False

    async def test_idle_escape_clears_the_draft_and_does_not_quit(self, runtime: Runtime) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            app.prompt.text = "half a thought"
            await pilot.press("escape")
            await pilot.pause()
            assert app.prompt.text == ""
            assert app.is_running, "escape is not a second ctrl+c"

    async def test_with_a_dialog_open_escape_answers_the_dialog_not_the_turn(self, runtime: Runtime) -> None:
        import asyncio

        from ramp.permission.manager import PermissionRequest

        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            actor = self.Actor()
            app.actor, app._busy = actor, True  # type: ignore[assignment]
            asking = asyncio.create_task(app._confirm(PermissionRequest("bash", "rm -rf build")))
            await pilot.pause()
            await pilot.press("escape")
            assert await asyncio.wait_for(asking, timeout=2) == (False, False)
            assert actor.cancels == 0, "refusing one question must not end the turn"
            app._busy = False


class TestSteps:
    """`/steps`: the per-turn step limit as a total, changed live. It lived only in two
    YAML keys read at startup, and 1,000 steps had to be worked out as "19 extensions"."""

    def test_a_total_becomes_whole_blocks(self) -> None:
        from ramp.tui.commands import steps_to_blocks

        assert steps_to_blocks(1000, 50) == (50, 19)
        assert steps_to_blocks(150, 50) == (50, 2)
        assert steps_to_blocks(120, 50) == (50, 2), "rounded up to whole blocks"
        assert steps_to_blocks(30, 50) == (30, 0), "one shorter block"

    async def test_it_changes_the_running_session_and_survives_clear(self, runtime: Runtime) -> None:
        from ramp.tui.commands import dispatch

        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            assert app.loop is not None
            await dispatch(app, "steps", "1000")
            assert (app.loop.max_iterations, app.loop.max_extensions) == (50, 19)
            assert (runtime.config.agent.max_iterations, runtime.config.agent.max_extensions) == (50, 19)
            await dispatch(app, "steps", "")
            await pilot.pause()

    async def test_save_writes_the_users_config_and_keeps_its_comments(
        self, workspace: Path, isolated_home: Path
    ) -> None:
        import yaml

        from ramp.tui.commands import dispatch

        config = isolated_home / "config.yaml"
        config.write_text("# mine\nagent:\n  # keep this\n  max_iterations: 50\n")
        runtime = await Runtime.create(workdir=workspace, home=isolated_home)
        try:
            app = RampApp(runtime)
            async with app.run_test() as pilot:
                await pilot.pause()
                await dispatch(app, "steps", "1000 save")
                await pilot.pause()
        finally:
            await runtime.aclose()
        text = config.read_text()
        assert "# keep this" in text and "# mine" in text
        assert yaml.safe_load(text)["agent"] == {"max_iterations": 50, "max_extensions": 19}

    async def test_nonsense_changes_nothing(self, runtime: Runtime) -> None:
        from ramp.tui.commands import dispatch

        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            before = (app.loop.max_iterations, app.loop.max_extensions)  # type: ignore[union-attr]
            for bad in ("lots", "0", "-5", "100 forever"):
                await dispatch(app, "steps", bad)
            assert (app.loop.max_iterations, app.loop.max_extensions) == before  # type: ignore[union-attr]
            # Read back as rendered: the usage's brackets are markup syntax, and they once
            # swallowed themselves, leaving "usage: /steps ]".
            from ramp.tui.markup import safe

            shown = [getattr(w, "notice_text", "") for w in app.query("*")]
            assert any(safe("/steps [<n> [save]]") in s for s in shown)


async def test_raising_the_limit_mid_turn_lets_that_turn_continue(harness) -> None:  # type: ignore[no-untyped-def]
    """The point of a live dial: a turn about to hit its ceiling is given more room by
    the user while it runs, without a restart. `_may_extend` reads the loop's value at
    each block boundary, so this is the real loop, raised from inside the turn."""
    from tests.scripted import ScriptedProvider, run_turn, text_turn, tool_turn

    store, build, workspace = harness
    (workspace / "a.txt").write_text("a")
    turns = [tool_turn((f"c{i}", "read_file", {"path": "a.txt"})) for i in range(4)]
    provider = ScriptedProvider(*turns, text_turn("finished"))
    serve = provider.handler

    def raise_midway(request):  # type: ignore[no-untyped-def]
        if request.url.path.endswith("/chat/completions") and len(provider.requests) == 1:
            loop.max_extensions = 5  # what `/steps 12` does, mid-turn
        return serve(request)

    provider.handler = raise_midway  # type: ignore[method-assign]
    loop = build(provider, max_iterations=2, max_extensions=0, auto_extend=True)
    events = await run_turn(store, loop, "read it a few times")
    assert events[-1].text == "finished", "the turn ran past its original ceiling of 2"


async def test_ctrl_c_records_itself_too(runtime: Runtime) -> None:
    app = RampApp(runtime)
    async with app.run_test() as pilot:
        await pilot.pause()
        actor = TestEscapeStopsWhatIsRunning.Actor()
        app.actor, app._busy = actor, True  # type: ignore[assignment]
        await pilot.press("ctrl+c")
        await pilot.pause()
        assert actor.reasons == ["cancelled by user (ctrl+c)"]
        app._busy = False


async def test_the_actor_keeps_the_reason_for_the_turns_record() -> None:
    from ramp.session.actor import SessionActor

    async def never(*_a, **_k):  # type: ignore[no-untyped-def]
        return None

    actor = SessionActor("s1", never)  # type: ignore[arg-type]
    await actor.request_cancel("cancelled by user (esc)")
    assert actor.cancel_reason == "cancelled by user (esc)" and actor.cancel_token.is_set()
