"""The activity lane, and the promise that folding does not lose anything.

Hiding tool output is only defensible while the detail stays reachable, so most of
this file is about what remains visible rather than what disappears.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from ramp.cli.runtime import Runtime
from ramp.session import events as ev
from ramp.tool.base import ToolResult
from ramp.tui.app import RampApp
from ramp.tui.lane import ActivityGroup, ActivityLane
from ramp.tui.presentation import Kind
from ramp.tui.widgets import ToolOutput


@pytest.fixture
async def runtime(workspace: Path, isolated_home: Path):  # type: ignore[no-untyped-def]
    rt = await Runtime.create(workdir=workspace, home=isolated_home)
    yield rt
    await rt.aclose()


def ok(name: str = "read_file", content: str = "x") -> ToolResult:
    return ToolResult(content=content, metadata={"total_lines": 3, "shown": 3})


def groups(app: RampApp) -> list[ActivityGroup]:
    return [w for w in app.transcript.children if isinstance(w, ActivityGroup)]


class TestTheLaneWhileWorking:
    async def test_a_running_call_shows_in_the_lane_not_the_transcript(
        self, runtime: Runtime
    ) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await app._render(ev.ToolCallStartEvent("c1", "read_file", {"path": "/tmp/cli.py"}))
            await pilot.pause()

            assert app.lane.active
            assert "Reading" in str(app.lane.render())
            assert "cli.py" in str(app.lane.render())
            assert groups(app) == [], "nothing enters the transcript until it finishes"

    async def test_the_lane_counts_calls_in_flight_together(self, runtime: Runtime) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            for i in range(3):
                await app._render(ev.ToolCallStartEvent(f"c{i}", "read_file", {}))
            await pilot.pause()
            assert "Reading 3 files" in str(app.lane.render())

    async def test_the_lane_clears_when_the_work_finishes(self, runtime: Runtime) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await app._render(ev.ToolCallStartEvent("c1", "read_file", {}))
            await app._render(ev.ToolResultEvent("c1", "read_file", ok(), 1.0))
            await pilot.pause()

            assert not app.lane.active
            assert app.lane.display is False, "a cleared lane must not hold a row open"

    async def test_the_lane_is_hidden_before_anything_runs(self, runtime: Runtime) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            assert app.query_one(ActivityLane).display is False


class TestFolding:
    async def test_consecutive_same_kind_calls_fold_into_one_line(
        self, runtime: Runtime
    ) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            for i in range(3):
                await app._render(ev.ToolResultEvent(f"c{i}", "read_file", ok(), 1.0))
            await pilot.pause()

            assert len(groups(app)) == 1
            assert "Read 3 files" in str(groups(app)[0].title)

    async def test_a_different_kind_starts_a_new_line(self, runtime: Runtime) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await app._render(ev.ToolResultEvent("c1", "read_file", ok(), 1.0))
            await app._render(
                ev.ToolResultEvent(
                    "c2", "terminal", ToolResult(content="ok", metadata={"command": "ls"}), 1.0
                )
            )
            await pilot.pause()
            assert len(groups(app)) == 2

    async def test_a_single_call_keeps_its_detail(self, runtime: Runtime) -> None:
        """Folding to "Read 1 file" would throw away the one thing worth saying."""
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await app._render(ev.ToolResultEvent("c1", "read_file", ok(), 1.0))
            await pilot.pause()
            assert "3 lines" in str(groups(app)[0].title)

    async def test_text_between_two_runs_keeps_them_apart(self, runtime: Runtime) -> None:
        """A summary line must never swallow work that happened after the text below it."""
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await app._render(ev.ToolResultEvent("c1", "read_file", ok(), 1.0))
            await app._render(ev.TextDeltaEvent("here is what I found"))
            await app._render(ev.ToolResultEvent("c2", "read_file", ok(), 1.0))
            await pilot.pause()
            assert len(groups(app)) == 2


class TestNothingIsLost:
    async def test_a_failure_never_folds(self, runtime: Runtime) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await app._render(
                ev.ToolResultEvent(
                    "c1",
                    "terminal",
                    ToolResult(content="boom", is_error=True, metadata={"command": "pytest"}),
                    1.0,
                )
            )
            await pilot.pause()

            assert groups(app) == []
            direct = [w for w in app.transcript.children if isinstance(w, ToolOutput)]
            assert len(direct) == 1

    async def test_a_failing_assertion_is_readable_without_touching_anything(
        self, runtime: Runtime
    ) -> None:
        """The specific proof from the plan: a failed test run shows its assertion."""
        output = "\n".join(
            ["FAILED tests/test_cli.py::test_status", "E   AssertionError: assert 'ok' in ''"]
            + [f"noise {i}" for i in range(40)]
        )
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await app._render(
                ev.ToolResultEvent(
                    "c1", "terminal", ToolResult(content=output, is_error=True), 1.0
                )
            )
            await pilot.pause()

            block = next(w for w in app.transcript.children if isinstance(w, ToolOutput))
            assert not block.collapsed
            assert "AssertionError" in block.body_text

    async def test_folded_output_is_still_present(self, runtime: Runtime) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await app._render(
                ev.ToolResultEvent("c1", "read_file", ok(content="the actual content"), 1.0)
            )
            await pilot.pause()

            inner = list(app.query(ToolOutput))
            assert len(inner) == 1
            assert "the actual content" in inner[0].body_text

    async def test_a_group_starts_collapsed_and_can_be_opened(self, runtime: Runtime) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await app._render(ev.ToolResultEvent("c1", "read_file", ok(), 1.0))
            await pilot.pause()

            group = groups(app)[0]
            assert group.collapsed
            group.collapsed = False
            await pilot.pause()
            assert not group.collapsed

    async def test_last_reprints_the_most_recent_run(self, runtime: Runtime) -> None:
        from ramp.tui.commands import dispatch

        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await app._render(
                ev.ToolResultEvent("c1", "read_file", ok(content="findings here"), 1.0)
            )
            await dispatch(app, "last", "")
            await pilot.pause()

            reprinted = [w for w in app.transcript.children if isinstance(w, ToolOutput)]
            assert reprinted and "findings here" in reprinted[-1].body_text

    async def test_last_says_so_when_there_is_nothing(self, runtime: Runtime) -> None:
        from ramp.tui.commands import dispatch
        from ramp.tui.widgets import Notice

        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await dispatch(app, "last", "")
            await pilot.pause()

            text = "\n".join(
                w.notice_text for w in app.transcript.children if isinstance(w, Notice)
            )
            assert "no tool output" in text


class TestGroupTitles:
    def test_a_group_title_escapes_model_derived_text(self, tmp_path: Path) -> None:
        """Route directories are literally named "[id]"; raw, that opens a markup tag."""
        group = ActivityGroup(Kind.READ, tmp_path)
        group.members = [
            ("read_file", ToolResult(content="x", paths=[str(tmp_path / "[id]" / "p.tsx")]), 1.0)
        ]
        group._retitle()
        assert "\\[id]" in str(group.title)


class TestTodoPanel:
    """Every todo update used to mount a new block, so a five-step plan left five
    stale copies of itself and the live one was whichever sorted furthest down."""

    async def test_five_updates_produce_one_panel(self, runtime: Runtime) -> None:
        from ramp.tool.builtin.todo import TodoState
        from ramp.tui.widgets import TodoPanel

        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            app.loop = _loop_with_todos(runtime, [])
            for done in range(5):
                app.loop.tool_context.todos.items = [
                    (f"step {i}", TodoState.COMPLETED if i <= done else TodoState.PENDING)
                    for i in range(5)
                ]
                await app._render(
                    ev.ToolResultEvent("t", "todo", ToolResult(content="…"), 1.0)
                )
            await pilot.pause()

            assert len(list(app.query(TodoPanel))) == 1
            assert groups(app) == [], "the list is state, not a transcript event"
            assert "Tasks 5/5" in app.todos.panel_text

    async def test_the_current_task_is_the_only_coloured_row(self, runtime: Runtime) -> None:
        from ramp.tui.widgets import TodoPanel

        panel = TodoPanel()
        panel.show([("done", "completed"), ("doing", "in_progress"), ("later", "pending")])
        text = panel.panel_text
        assert "$ramp-warning" in text
        assert text.count("$ramp-warning") == 1

    async def test_a_long_list_still_shows_what_is_in_progress(self) -> None:
        from ramp.tui.widgets import TodoPanel

        panel = TodoPanel()
        items = [(f"step {i}", "completed") for i in range(10)]
        items[9] = ("the current one", "in_progress")
        panel.show(items)
        assert "the current one" in panel.panel_text
        assert "+" in panel.panel_text, "the rest must be accounted for, not dropped"

    async def test_an_empty_list_takes_no_room(self) -> None:
        from ramp.tui.widgets import TodoPanel

        panel = TodoPanel()
        panel.show([])
        assert panel.display is False


def _loop_with_todos(runtime: Runtime, items: list[tuple[str, str]]):  # type: ignore[no-untyped-def]
    """A stand-in loop carrying a live ToolContext, which is where todos really live."""
    from types import SimpleNamespace

    context = runtime.tool_context("test")
    context.todos.items = list(items)  # type: ignore[arg-type]
    return SimpleNamespace(tool_context=context)


class TestSpacingAndDensity:
    """Uniform per-widget margins spent a blank line between every pair of tool
    summaries. Spacing now marks boundaries between *kinds* of content instead."""

    async def test_a_run_of_the_same_kind_stays_flush(self, runtime: Runtime) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await app.write("one")
            await app.write("two")
            await pilot.pause()

            from ramp.tui.widgets import Notice

            notices = [w for w in app.transcript.children if isinstance(w, Notice)]
            assert not notices[-1].has_class("boundary")

    async def test_a_change_of_kind_earns_a_blank_line(self, runtime: Runtime) -> None:
        from ramp.tui.widgets import UserMessage

        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await app.write("a notice")
            await app.mount_widget(UserMessage("and now a question"))
            await pilot.pause()

            user = next(w for w in app.transcript.children if isinstance(w, UserMessage))
            assert user.has_class("boundary")

    async def test_density_switches_the_root_class(self, runtime: Runtime) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            assert app.apply_density("airy") == "airy"
            assert app.has_class("airy") and not app.has_class("compact")

            assert app.apply_density("compact") == "compact"
            assert app.has_class("compact") and not app.has_class("airy")

    async def test_auto_follows_the_terminal_and_does_not_overwrite_the_setting(
        self, runtime: Runtime
    ) -> None:
        """Derived, not written back -- otherwise growing the window leaves the layout
        stuck in whatever shape the terminal was first opened at."""
        app = RampApp(runtime)
        async with app.run_test(size=(80, 20)) as pilot:
            await pilot.pause()
            assert app.apply_density("auto") == "compact"
            assert runtime.config.tui.density == "auto"

    async def test_an_unknown_density_is_refused(self, runtime: Runtime) -> None:
        from ramp.tui.commands import dispatch
        from ramp.tui.widgets import Notice

        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await dispatch(app, "density", "enormous")
            await pilot.pause()

            text = "\n".join(
                w.notice_text for w in app.transcript.children if isinstance(w, Notice)
            )
            assert "must be one of" in text
            assert runtime.config.tui.density == "auto"


class TestTokensAreOptional:
    async def test_show_tokens_false_hides_them(self, runtime: Runtime) -> None:
        """The setting was documented and read by nothing."""
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            app._tokens = "1.2k↑ 300↓"

            runtime.config.tui.show_tokens = True
            app.refresh_status()
            assert "1.2k" in app.status.last_text

            runtime.config.tui.show_tokens = False
            app.refresh_status()
            assert "1.2k" not in app.status.last_text


class TestQuietWarmth:
    """A number ticking upward reads as a warning; a sentence reads as company. The
    failure mode of a friendly interface is one that keeps talking, so the rationing
    is the part worth testing."""

    def test_nothing_is_said_before_the_wait_is_real(self) -> None:
        from ramp.tui.lane import CHARM_AFTER, ActivityLane

        lane = ActivityLane()
        assert lane._charm(CHARM_AFTER - 0.1) == ""

    def test_at_most_two_per_activity(self) -> None:
        from ramp.tui.lane import CHARM_INTERVAL, MAX_CHARMS, ActivityLane

        lane = ActivityLane()
        lane._kind = Kind.READ
        said = []
        elapsed = 8.0
        for _ in range(20):
            charm = lane._charm(elapsed)
            if charm and charm not in said:
                said.append(charm)
            elapsed += CHARM_INTERVAL
        assert len(said) == MAX_CHARMS

    def test_a_charm_holds_rather_than_flickering_back_to_the_clock(self) -> None:
        from ramp.tui.lane import ActivityLane

        lane = ActivityLane()
        lane._kind = Kind.READ
        first = lane._charm(9.0)
        assert first
        assert lane._charm(11.0) == first, "it must not snap back mid-interval"

    def test_compact_density_turns_them_off(self) -> None:
        from ramp.tui.lane import ActivityLane

        lane = ActivityLane()
        lane._kind = Kind.READ
        lane.set_charms(False)
        assert lane._charm(60.0) == ""

    def test_every_kind_has_something_to_say(self) -> None:
        from ramp.tui.lane import CHARMS, MAX_CHARMS

        for kind in Kind:
            assert len(CHARMS[kind]) >= MAX_CHARMS, f"{kind} would index out of range"


class TestHonestNumbers:
    def test_a_fast_call_shows_no_duration(self) -> None:
        from ramp.tui.widgets import ToolOutput

        block = ToolOutput("read_file", "x", duration_ms=3.0, headline="Read cli.py")
        assert "ms" not in str(block.title) and "s" not in str(block.title).split("cli.py")[-1]

    def test_a_slow_call_shows_seconds(self) -> None:
        from ramp.tui.widgets import ToolOutput

        block = ToolOutput("terminal", "x", duration_ms=8200.0, headline="Ran pytest")
        assert "8.2s" in str(block.title)

    async def test_thinking_no_longer_claims_to_count_tokens(self, runtime: Runtime) -> None:
        """It counted stream deltas, which is a different number and one nobody could
        act on."""
        from ramp.tui.widgets import Thinking

        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            thinking = Thinking()
            await app.mount_widget(thinking)
            for _ in range(5):
                thinking.tick("")
            await pilot.pause()
            assert "tokens" not in str(thinking.render())

    async def test_the_spinner_advances_without_any_input(self, runtime: Runtime) -> None:
        """It used to advance once per arriving delta, so it froze during exactly the
        pauses it exists to cover."""
        from ramp.tui.widgets import Thinking

        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            thinking = Thinking()
            await app.mount_widget(thinking)
            before = thinking._frame
            thinking._advance()
            assert thinking._frame != before


class TestTheClockKeepsRunning:
    async def test_elapsed_advances_without_any_event(self, runtime: Runtime) -> None:
        """A live run showed "working · 11s" in the status bar beside a lane counting
        68s: the bar was only recomputed when an event happened to refresh it."""
        import time

        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            app._busy = True
            app._turn_started = time.monotonic() - 30
            app._tick_status()
            first = app.status.last_text
            assert "30s" in first

            app._turn_started = time.monotonic() - 45
            app._tick_status()
            assert "45s" in app.status.last_text

    async def test_an_idle_app_does_not_repaint(self, runtime: Runtime) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            app._busy = False
            app.status.last_text = "sentinel"
            app._tick_status()
            assert app.status.last_text == "sentinel"


class TestClearingTheTaskList:
    """A finished list stayed pinned with no way out: 'set' rejected both an empty
    list and null. A user ended up parking a single "-" item there to make it inert."""

    async def test_clear_empties_the_panel(self, runtime: Runtime) -> None:
        from ramp.tool.builtin.todo import TodoInput, TodoTool

        context = runtime.tool_context("test")
        tool = TodoTool()
        await tool.run(TodoInput(action="set", tasks=["a", "b"], in_progress=1), context)
        assert context.todos.items

        result = await tool.run(TodoInput(action="clear"), context)
        assert context.todos.items == []
        assert not result.is_error

    async def test_an_empty_list_clears_it_too(self, runtime: Runtime) -> None:
        """The model reaches for tasks=[] before it reads about a 'clear' action."""
        from ramp.tool.builtin.todo import TodoInput, TodoTool

        context = runtime.tool_context("test")
        tool = TodoTool()
        await tool.run(TodoInput(action="set", tasks=["a"]), context)
        await tool.run(TodoInput(action="set", tasks=[]), context)
        assert context.todos.items == []

    async def test_a_cleared_list_takes_the_panel_off_screen(self, runtime: Runtime) -> None:
        from types import SimpleNamespace

        from ramp.tool.builtin.todo import TodoInput, TodoTool

        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            context = runtime.tool_context("test")
            app.loop = SimpleNamespace(tool_context=context)  # type: ignore[assignment]
            tool = TodoTool()

            await tool.run(TodoInput(action="set", tasks=["a", "b"]), context)
            app.refresh_todos()
            assert app.todos.display is True

            await tool.run(TodoInput(action="clear"), context)
            app.refresh_todos()
            await pilot.pause()
            assert app.todos.display is False

    async def test_null_tasks_still_explains_the_way_out(self, runtime: Runtime) -> None:
        from ramp.error.types import ToolError
        from ramp.tool.builtin.todo import TodoInput, TodoTool

        context = runtime.tool_context("test")
        with pytest.raises(ToolError) as caught:
            await TodoTool().run(TodoInput(action="set"), context)
        assert "clear" in str(caught.value)


class TestModelTextCannotCrashTheScreen:
    """A model's shell command crashed the TUI mid-session: `args: ["--no-sandbox",
    "--autoplay-policy=no-user-gesture-required"]` reached Textual's markup parser and
    raised `MarkupError: Expected markup value`. It had been escaped -- with Rich's
    rule, which Textual's parser does not share."""

    CRASH = (
        'const b = await chromium.launch({ executablePath: CHROME, args: '
        '["--no-sandbox","--autoplay-policy=no-user-gesture-required"] });'
    )

    async def test_the_command_that_crashed_it_renders(self, runtime: Runtime, tmp_path: Path) -> None:
        app = RampApp(runtime)
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            await app._render(ev.ToolCallStartEvent("c1", "terminal", {"command": self.CRASH}))
            await pilot.pause()
            result = ToolResult(
                content='[pageerror] x[b=c] ["--y=z"] \\[esc] [$accent]v[/] [link=x]', is_error=True
            )
            await app._render(ev.ToolResultEvent("c1", "terminal", result))
            await pilot.pause()
            shot = tmp_path / "screen.svg"
            app.save_screenshot(str(shot))
            assert app.is_running
        import html

        screen = html.unescape(shot.read_text()).replace("\xa0", " ")
        assert "[pageerror]" in screen, "the bracketed output is shown literally"


def test_safe_round_trips_through_textuals_own_parser() -> None:
    """The property, against the parser that renders it: whatever a model produces, safe()
    makes it render as exactly itself. Seeded, so a failure replays."""
    import random

    from textual.content import Content

    from ramp.tui.markup import safe

    alphabet = [*'[]\\=$/"-,ab ', "[bold]", "[/]", "[$accent]", "[link=x]", "\\[", "[on red]", "[@click=x]"]
    rng = random.Random(7)
    for _ in range(5000):
        text = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 16)))
        assert Content.from_markup(safe(text)).plain == text, repr(text)
    crash = TestModelTextCannotCrashTheScreen.CRASH
    assert Content.from_markup(f"[bold]{safe(crash)}[/bold]").plain == crash


HOSTILE = [
    TestModelTextCannotCrashTheScreen.CRASH,
    "[$ramp-error]looks like ours[/]",
    "[@click=app.quit]quit[/]",
    "[link=https://x]y[/link]",
    'x[b=c] ["--y=z"] [/] trailing\\',
    "src/[id]/page.tsx",
]


async def test_no_model_text_anywhere_on_screen_is_read_as_markup(runtime: Runtime, tmp_path: Path) -> None:
    """Every kind of event the TUI renders, every tool, success and failure, carrying
    text a model could produce. Two sites rendered it unescaped -- the lane through the
    wrong escape and a failure's title through none -- and either took the screen down.
    `[@click=app.quit]` is in the list because Textual makes it a live action: model
    text read as markup is not only a crash but a link the user did not put there."""
    from dataclasses import fields

    from ramp.error.types import LLMError, LLMErrorKind
    from ramp.tui.presentation import PRESENTATIONS

    def built(cls, text: str):  # type: ignore[no-untyped-def]
        kw = {}
        for f in fields(cls):
            kind = str(f.type)
            kw[f.name] = 3 if "int" in kind else False if "bool" in kind else text
        return cls(**kw)

    app = RampApp(runtime)
    async with app.run_test(size=(140, 50)) as pilot:
        await pilot.pause()
        for n, text in enumerate(HOSTILE):
            meta = {key: text for key in ("path", "command", "query", "pattern", "url", "name", "error")}
            args = dict(meta)
            for tool in sorted(PRESENTATIONS):
                call = f"c{n}-{tool}"
                await app._render(ev.ToolCallStartEvent(call, tool, args))
                await app._render(ev.ToolResultEvent(call, tool, ToolResult(content=text, metadata=meta)))
                await app._render(ev.ToolCallStartEvent(call + "e", tool, args))
                await app._render(ev.ToolResultEvent(call + "e", tool, ToolResult(content=text, is_error=True, metadata=meta)))
            await app._render(ev.StatusEvent(text, "warning"))
            await app._render(ev.ErrorEvent(LLMError(LLMErrorKind.PROVIDER_ERROR, text, "lan")))
            await app._render(built(ev.HookFiredEvent, text))
            await app._render(built(ev.PermissionDecisionEvent, text))
            await app._render(built(ev.DoomLoopEvent, text))
            await app._render(ev.TurnComplete("s1", text, 1, files_changed=[text]))
            await app._render(ev.TurnCancelled("s1", text))
            await pilot.pause()
        app.save_screenshot(str(tmp_path / "screen.svg"))
        assert app.is_running


def test_headless_prints_model_text_literally() -> None:
    """The headless renderer had the same hole through Rich: status lines, errors, hook
    output, a denied command and the `changed:` list went into markup raw. Rich raises
    on a stray `[/]`, and a path like `src/[id]/page.tsx` lost its `[id]`."""
    from dataclasses import fields

    from rich.console import Console

    from ramp.cli.headless import HeadlessRenderer
    from ramp.error.types import LLMError, LLMErrorKind

    def built(cls, text: str):  # type: ignore[no-untyped-def]
        return cls(**{f.name: (3 if "int" in str(f.type) else False if "bool" in str(f.type) else text) for f in fields(cls)})

    for text in HOSTILE:
        console = Console(record=True, width=400, color_system=None)
        renderer = HeadlessRenderer(console=console)
        renderer.handle(ev.StatusEvent(text, "warning"))
        renderer.handle(built(ev.HookFiredEvent, text))
        renderer.handle(built(ev.PermissionDecisionEvent, text))
        renderer.handle(built(ev.DoomLoopEvent, text))
        renderer.handle(ev.TurnComplete("s1", "", 1, files_changed=[text]))
        renderer.handle(ev.TurnCancelled("s1", text))
        renderer.handle(ev.ErrorEvent(LLMError(LLMErrorKind.PROVIDER_ERROR, text, "lan")))
        printed = console.export_text()
        assert text.splitlines()[0][:40] in printed, f"{text!r} was not printed literally"
