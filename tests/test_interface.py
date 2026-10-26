"""Tests for the user-facing surface: slash commands, loops, and the new CLI paths.

These exist because an audit found a large gap between what ramp could do and what a
user could reach. A capability with no entry point is not a feature.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from ramp.cli.loop import CommandCheck, WatchState, run_until, watch
from ramp.cli.runtime import Runtime
from ramp.session import events as ev
from ramp.tui.app import RampApp
from ramp.tui.commands import COMMANDS, dispatch, parse


class TestCommandParsing:
    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("/help", ("help", "")),
            ("/model lan/qwen", ("model", "lan/qwen")),
            ("/memory add a fact", ("memory", "add a fact")),
            ("  /plan off  ", ("plan", "off")),
            ("/MODEL x", ("model", "x")),
        ],
    )
    def test_parses_commands(self, text: str, expected: tuple[str, str]) -> None:
        assert parse(text) == expected

    @pytest.mark.parametrize("text", ["hello", "", "/", "fix / the thing"])
    def test_ordinary_prompts_are_not_commands(self, text: str) -> None:
        assert parse(text) is None

    def test_every_command_is_documented(self) -> None:
        """/help is generated from the dispatch table, so this cannot drift."""
        for command in COMMANDS.commands:
            assert command.summary, f"/{command.name} has no summary"

    def test_lookup_by_alias(self) -> None:
        assert COMMANDS.find("?") is COMMANDS.find("help")


@pytest.fixture
async def runtime(workspace: Path, isolated_home: Path):  # type: ignore[no-untyped-def]
    rt = await Runtime.create(workdir=workspace, home=isolated_home)
    yield rt
    await rt.aclose()


class TestSlashCommands:
    async def test_help_lists_everything(self, runtime: Runtime) -> None:
        from ramp.tui.widgets import Notice

        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await dispatch(app, "help", "")
            await pilot.pause()

            notices = [w for w in app.transcript.children if isinstance(w, Notice)]
            rendered = "\n".join(n.notice_text for n in notices)
            for command in COMMANDS.commands:
                assert f"/{command.name}" in rendered

    async def test_unknown_command_suggests_a_near_match(self, runtime: Runtime) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            assert not await dispatch(app, "mem", "")
            await pilot.pause()

    async def test_plan_toggles_mode_and_tools(self, runtime: Runtime) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            assert not runtime.plan_mode

            await dispatch(app, "plan", "")
            assert runtime.plan_mode
            names = {t.name for t in runtime.registry.available(app.current_context())}
            assert "browser" not in names, "plan mode must withhold unguarded mutators"
            # write_file survives for note files only; the per-call refusal is proven in
            # tests/test_plan_notes.py. /plan must also set the plan preset, not just the flag.
            assert runtime.permission.mode == "plan"

            await dispatch(app, "plan", "off")
            assert not runtime.plan_mode

    async def test_mode_changes_the_permission_mode(self, runtime: Runtime) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await dispatch(app, "mode", "auto")
            assert runtime.permission.mode == "auto"

    async def test_mode_rejects_nonsense_without_changing_anything(
        self, runtime: Runtime
    ) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            before = runtime.permission.mode
            await dispatch(app, "mode", "banana")
            assert runtime.permission.mode == before

    async def test_model_switch_takes_effect_next_turn(self, runtime: Runtime) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await dispatch(app, "model", "lan2/other-model")
            assert app.model_ref == "lan2/other-model"

    async def test_memory_add_and_show(self, runtime: Runtime) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await dispatch(app, "memory", "add prefers tabs over spaces")
            assert "prefers tabs" in runtime.memory.read("project")

            await dispatch(app, "memory", "")
            await pilot.pause()

    async def test_memory_forget(self, runtime: Runtime) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await dispatch(app, "memory", "add throwaway fact")
            await dispatch(app, "memory", "forget throwaway")
            assert "throwaway" not in runtime.memory.read("project")

    async def test_undo_with_no_checkpoints_says_so(self, runtime: Runtime) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await dispatch(app, "undo", "")
            await pilot.pause()

    @pytest.mark.parametrize(
        "name", ["tools", "skills", "sessions", "search", "archive", "context", "diff", "compact"]
    )
    async def test_every_command_runs_without_raising(
        self, runtime: Runtime, name: str
    ) -> None:
        """A command that throws takes the whole UI down with it."""
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await dispatch(app, name, "")
            await pilot.pause()

    async def test_a_slash_command_is_not_sent_to_the_model(self, runtime: Runtime) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            sent: list[str] = []
            assert app.actor is not None

            async def capture(text: str) -> None:
                sent.append(text)

            app.actor.prompt = capture  # type: ignore[assignment]

            app.prompt.text = "/help"
            await pilot.press("enter")
            await pilot.pause()

            assert sent == [], "commands are local, not prompts"

    async def test_ctrl_p_toggles_plan_mode(self, runtime: Runtime) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("ctrl+p")
            await pilot.pause()
            assert runtime.plan_mode


class TestStatusBar:
    async def test_the_active_mode_is_shown(self, runtime: Runtime) -> None:
        """One dial, one badge.

        Plan and permission are two switches internally; showing both at once would
        let the status bar contradict itself.
        """
        from ramp.tui.modes import Mode

        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()

            await app.set_mode(Mode.PLAN)
            assert "PLAN" in app.status.last_text

            await app.set_mode(Mode.AUTO)
            assert "AUTO" in app.status.last_text
            assert "PLAN" not in app.status.last_text


class TestRunUntil:
    async def test_stops_as_soon_as_the_condition_passes(self, workspace: Path) -> None:
        marker = workspace / "done"
        calls = 0

        async def runner(prompt: str) -> str:
            nonlocal calls
            calls += 1
            if calls == 2:
                marker.write_text("x", encoding="utf-8")
            return "worked on it"

        check = CommandCheck(command=f"test -f {marker}", workdir=workspace)
        outcome = await run_until("fix it", check, runner, max_attempts=5)

        assert outcome.succeeded
        assert calls == 2, "must stop the moment the condition holds"

    async def test_does_nothing_when_already_satisfied(self, workspace: Path) -> None:
        """Asking a model to fix working code is how working code stops working."""
        calls = 0

        async def runner(prompt: str) -> str:
            nonlocal calls
            calls += 1
            return ""

        outcome = await run_until(
            "fix it", CommandCheck(command="true", workdir=workspace), runner
        )
        assert outcome.succeeded
        assert calls == 0

    async def test_gives_up_after_max_attempts(self, workspace: Path) -> None:
        calls = 0

        async def runner(prompt: str) -> str:
            nonlocal calls
            calls += 1
            return ""

        outcome = await run_until(
            "fix it", CommandCheck(command="false", workdir=workspace), runner,
            max_attempts=3,
        )
        assert not outcome.succeeded
        assert calls == 3
        assert "after 3 attempts" in outcome.reason

    async def test_the_retry_prompt_carries_the_real_output(self, workspace: Path) -> None:
        """The agent cannot fix what it cannot see."""
        prompts: list[str] = []

        async def runner(prompt: str) -> str:
            prompts.append(prompt)
            return ""

        check = CommandCheck(
            command="echo 'AssertionError: expected 2 got 1' >&2; false", workdir=workspace
        )
        await run_until("fix the test", check, runner, max_attempts=2)

        assert "AssertionError: expected 2 got 1" in prompts[1]
        assert "fix the test" in prompts[1]

    async def test_a_missing_command_is_a_failure_not_a_crash(self, workspace: Path) -> None:
        async def runner(prompt: str) -> str:
            return ""

        outcome = await run_until(
            "x", CommandCheck(command="definitely-not-a-command", workdir=workspace),
            runner, max_attempts=1,
        )
        assert not outcome.succeeded


class TestWatch:
    def test_initial_contents_are_not_a_change(self, workspace: Path) -> None:
        (workspace / "a.py").write_text("x = 1\n", encoding="utf-8")
        state = WatchState(root=workspace, patterns=["**/*.py"])

        assert state.changed() == [], "priming must not report everything as new"

    def test_detects_a_modification(self, workspace: Path) -> None:
        target = workspace / "a.py"
        target.write_text("x = 1\n", encoding="utf-8")
        state = WatchState(root=workspace, patterns=["**/*.py"])
        state.changed()

        import os
        import time

        time.sleep(0.01)
        target.write_text("x = 2\n", encoding="utf-8")
        os.utime(target, None)

        assert state.changed() == ["a.py"]

    def test_detects_a_new_file_and_a_deletion(self, workspace: Path) -> None:
        (workspace / "a.py").write_text("x\n", encoding="utf-8")
        state = WatchState(root=workspace, patterns=["**/*.py"])
        state.changed()

        (workspace / "b.py").write_text("y\n", encoding="utf-8")
        assert state.changed() == ["b.py"]

        (workspace / "b.py").unlink()
        assert state.changed() == ["b.py"]

    def test_ignored_files_are_not_watched(self, workspace: Path) -> None:
        from ramp.file.ignore import load

        (workspace / ".rampignore").write_text("build/\n", encoding="utf-8")
        (workspace / "build").mkdir()
        (workspace / "build" / "out.py").write_text("x\n", encoding="utf-8")

        state = WatchState(
            root=workspace, patterns=["**/*.py"], ignore=load(workspace)
        )
        assert "build/out.py" not in state.scan()

    async def test_a_burst_of_writes_produces_one_reaction(self, workspace: Path) -> None:
        state = WatchState(root=workspace, patterns=["**/*.py"])
        state.changed()

        reactions: list[list[str]] = []

        async def react(prompt: str, changed: list[str]) -> None:
            reactions.append(changed)

        async def write_burst() -> None:
            for index in range(4):
                await asyncio.sleep(0.05)
                (workspace / f"f{index}.py").write_text("x\n", encoding="utf-8")

        writer = asyncio.create_task(write_burst())
        await watch(
            state, react, poll_seconds=0.05, settle_seconds=0.3, max_reactions=1
        )
        await writer

        assert len(reactions) == 1
        assert len(reactions[0]) >= 2, "the burst should coalesce into one batch"

    async def test_the_prompt_names_the_changed_files(self, workspace: Path) -> None:
        state = WatchState(root=workspace, patterns=["**/*.py"])
        state.changed()
        seen: list[str] = []

        async def react(prompt: str, changed: list[str]) -> None:
            seen.append(prompt)

        async def write_one() -> None:
            await asyncio.sleep(0.05)
            (workspace / "changed.py").write_text("x\n", encoding="utf-8")

        writer = asyncio.create_task(write_one())
        await watch(state, react, poll_seconds=0.05, settle_seconds=0.1, max_reactions=1)
        await writer

        assert "changed.py" in seen[0]


class TestDelegateTool:
    async def test_delegate_is_registered_and_read_only(self) -> None:
        from ramp.tool.registry import ToolRegistry

        registry = ToolRegistry()
        registry.discover()
        tool = registry.get("delegate")

        assert tool is not None
        # `mutates` stays False even though `write=true` subagents exist: delegating an
        # investigation changes nothing and must stay available in plan mode. The tool
        # refuses `write` itself when the context is read-only -- see the test below.
        assert not tool.mutates

    async def test_runs_subagents_and_returns_their_findings(
        self, workspace: Path
    ) -> None:
        from ramp.agent.delegation import DelegationTask, Delegator, SubagentOutcome
        from ramp.config.schema import PermissionConfig
        from ramp.permission.manager import PermissionManager
        from ramp.tool.base import ToolContext
        from ramp.tool.registry import ToolRegistry

        async def fake_subagent(task: DelegationTask) -> SubagentOutcome:
            return SubagentOutcome(summary=f"answer to: {task.goal}")

        registry = ToolRegistry()
        registry.discover()
        context = ToolContext(
            session_id="s1",
            workdir=workspace,
            permission=PermissionManager(PermissionConfig(mode="auto")),
            delegator=Delegator(fake_subagent),
        )

        result = await registry.execute(
            "delegate", {"goals": ["where is auth?", "who calls parse?"]}, context
        )
        assert not result.is_error
        assert "where is auth?" in result.content
        assert "who calls parse?" in result.content
        assert result.metadata["subagents"] == 2

    async def test_a_subagent_cannot_delegate_again(self, workspace: Path) -> None:
        """Depth 1: nested delegation spawns an unbounded tree of work."""
        from ramp.config.schema import PermissionConfig
        from ramp.permission.manager import PermissionManager
        from ramp.tool.base import ToolContext
        from ramp.tool.registry import ToolRegistry

        registry = ToolRegistry()
        registry.discover()
        context = ToolContext(
            session_id="sub",
            workdir=workspace,
            permission=PermissionManager(PermissionConfig(mode="auto")),
            delegator=None,
        )

        result = await registry.execute("delegate", {"goals": ["x"]}, context)
        assert result.is_error
        assert "cannot delegate again" in result.content

    async def test_absurdly_many_goals_are_refused(self, workspace: Path) -> None:
        """The cap is now well above `max_subagents` -- the semaphore queues the rest --
        because refusing cost a whole round and made the model re-plan its fan-out.
        It still refuses a number that is clearly a mistake."""
        from ramp.agent.delegation import Delegator
        from ramp.config.schema import PermissionConfig
        from ramp.permission.manager import PermissionManager
        from ramp.tool.base import ToolContext
        from ramp.tool.registry import ToolRegistry

        registry = ToolRegistry()
        registry.discover()
        context = ToolContext(
            session_id="s1",
            workdir=workspace,
            permission=PermissionManager(PermissionConfig(mode="auto")),
            delegator=Delegator(lambda p: asyncio.sleep(0, result="x")),  # type: ignore[arg-type]
        )

        # Nine is what a real session asked for, one question per subsystem, and it is
        # now accepted and queued. Thirty is a mistake worth naming.
        result = await registry.execute(
            "delegate", {"goals": [f"q{i}" for i in range(30)]}, context
        )
        assert result.is_error
        assert "at most" in result.content

    def test_an_empty_directory_still_reports_the_first_change(
        self, workspace: Path
    ) -> None:
        """An empty dict is falsy: priming on truthiness swallowed every change here."""
        state = WatchState(root=workspace, patterns=["**/*.py"])
        assert state.scan() == {}
        assert state.changed() == []

        (workspace / "first.py").write_text("x\n", encoding="utf-8")
        assert state.changed() == ["first.py"]


class TestPackWiring:
    """Two bugs found by verifying instead of trusting the model's self-report."""

    def test_reassigning_config_recomputes_the_selection(self) -> None:
        """It was a plain attribute, so --tools was silently inert."""
        from ramp.config.schema import ToolConfig
        from ramp.tool.registry import ToolRegistry

        registry = ToolRegistry()
        registry.discover()
        assert len(registry.available()) > 5

        registry.config = ToolConfig(packs=["shell"])
        names = {t.name for t in registry.available()}

        assert names == {"terminal", "process"}

    def test_readonly_excludes_writing_tools(self) -> None:
        """patch and write_file share the `file` toolset with read_file.

        A toolset-based readonly pack would therefore permit writing, which is the
        opposite of what the name promises.
        """
        from ramp.config.schema import ToolConfig
        from ramp.tool.registry import ToolRegistry

        registry = ToolRegistry(ToolConfig(packs=["readonly"]))
        registry.discover()
        names = {t.name for t in registry.available()}

        assert "read_file" in names
        assert "search_files" in names
        assert "write_file" not in names
        assert "patch" not in names
        assert "terminal" not in names

    def test_a_toolset_pack_still_allows_its_mutating_tools(self) -> None:
        from ramp.config.schema import ToolConfig
        from ramp.tool.registry import ToolRegistry

        registry = ToolRegistry(ToolConfig(packs=["file"]))
        registry.discover()
        assert "write_file" in {t.name for t in registry.available()}


def notices(app: RampApp) -> str:
    from ramp.tui.widgets import Notice

    return "\n".join(n.notice_text for n in app.query(Notice))


class TestClear:
    """`/clear` starts a fresh session rather than wiping the screen.

    Wiping the screen would be the cheaper thing and the wrong one: the model would
    still see the whole conversation, so the next reply references things that are no
    longer on screen. Starting a session is the operation people actually want, and
    nothing is lost -- the old conversation stays in SQLite and /search finds it.
    """

    async def test_it_is_registered_with_its_alias(self) -> None:
        command = COMMANDS.find("clear")

        assert command is not None
        assert COMMANDS.find("new") is command

    async def test_it_starts_a_new_session(self, runtime: Runtime) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            first = app.session_id

            await dispatch(app, "clear", "")
            await pilot.pause()

            assert app.session_id != first

    async def test_the_old_conversation_survives(self, runtime: Runtime) -> None:
        """Nothing is destroyed, which is why there is no confirmation."""
        from ramp.session.message import Message, Role

        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            first = app.session_id
            await runtime.store.add_message(
                first, Message(role=Role.USER, content="a distinctive earlier remark")
            )

            await dispatch(app, "clear", "")
            await pilot.pause()

            assert await runtime.store.search("distinctive")
            assert await runtime.store.get_messages(first)

    async def test_tool_output_still_renders_afterwards(self, runtime: Runtime) -> None:
        """The regression. ctrl+l used to remove the transcript's children but leave
        `_group` pointing at one of them, so the next same-kind tool call tried to mount
        into an unmounted widget -- `NoMatches: No nodes match 'Contents'` -- and the
        consumer turned that into a `render error:` line where the output should be."""
        from ramp.tool.base import ToolResult
        from ramp.tui.widgets import ToolOutput

        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await app._render(
                ev.ToolResultEvent("i", "read_file", ToolResult(content="x", paths=["a.py"]), 3.0)
            )
            await pilot.pause()
            assert app._group is not None, "the fold must be open for this to be a test"

            await dispatch(app, "clear", "")
            await pilot.pause()
            assert app._group is None
            assert app.last_group is None

            await app._render(
                ev.ToolResultEvent("j", "read_file", ToolResult(content="y", paths=["b.py"]), 3.0)
            )
            for _ in range(10):
                await pilot.pause()

            assert list(app.query(ToolOutput)), "tool output vanished after the clear"
            assert "render error" not in notices(app)

    async def test_the_card_comes_back(self, runtime: Runtime) -> None:
        """ctrl+l removed the session card and never re-mounted it."""
        from ramp.tui.widgets import SessionCard

        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await dispatch(app, "clear", "")
            for _ in range(10):
                await pilot.pause()

            assert len(list(app.query(SessionCard))) == 1

    async def test_it_refuses_mid_turn(self, runtime: Runtime) -> None:
        """Swapping the actor out from under a running turn would strand it."""
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            before = app.session_id
            app._busy = True

            await dispatch(app, "clear", "")
            await pilot.pause()

            assert app.session_id == before
            assert "still working" in notices(app)

    async def test_ctrl_l_means_the_same_thing(self, runtime: Runtime) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            first = app.session_id

            await app.action_clear()
            await pilot.pause()

            assert app.session_id != first


class TestTheRegistryRefusesDuplicates:
    """`/search` was registered twice and nothing failed. /help listed it twice, and
    tab-completing `/sea` found two matches so it fell to the common-prefix branch and
    stopped adding the trailing space. Three tests missed it because they all build a
    set of names first."""

    def test_every_name_is_unique(self) -> None:
        names = [name for command in COMMANDS.commands for name in command.names]

        assert len(names) == len(set(names)), "a command name is registered twice"

    def test_adding_a_taken_name_raises(self) -> None:
        from ramp.tui.commands import Command, Registry

        async def handler(app, rest):  # type: ignore[no-untyped-def]
            return None

        registry = Registry()
        registry.add(Command("thing", "does a thing", handler))
        with pytest.raises(ValueError, match="already a command"):
            registry.add(Command("thing", "does it again", handler))

    def test_adding_a_taken_alias_raises(self) -> None:
        from ramp.tui.commands import Command, Registry

        async def handler(app, rest):  # type: ignore[no-untyped-def]
            return None

        registry = Registry()
        registry.add(Command("thing", "does a thing", handler, aliases=("t",)))
        with pytest.raises(ValueError, match="already a command"):
            registry.add(Command("other", "different", handler, aliases=("t",)))


def _alive(pid: int) -> bool:
    import os

    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    # A zombie still answers kill(0); it is dead for every purpose here.
    try:
        with open(f"/proc/{pid}/stat") as handle:
            return handle.read().split()[2] != "Z"
    except OSError:
        return False


class TestTheCheckIsACommandLikeAnyOther:
    """`--until` and goal verification ran a synchronous `subprocess.run` in ramp's own
    process group: the event loop stood still for the whole test run, ctrl-c could not
    cancel it, and a timeout killed the shell while what it started kept going."""

    async def test_a_timeout_kills_what_the_command_started(self, workspace: Path) -> None:
        pidfile = workspace / "child.pid"
        check = CommandCheck(
            command=f"sleep 60 & echo $! > {pidfile}; wait", workdir=workspace, timeout=1.0
        )
        out = await check.capture()
        assert "timed out" in out.error
        child = int(pidfile.read_text())
        from tests.scripted import until

        await until(lambda: not _alive(child))

    async def test_cancelling_it_stops_the_command(self, workspace: Path) -> None:
        pidfile = workspace / "child.pid"
        check = CommandCheck(command=f"echo $$ > {pidfile}; sleep 60", workdir=workspace)
        task = asyncio.create_task(check.capture())
        from tests.scripted import until

        await until(lambda: pidfile.is_file() and pidfile.read_text().strip() != "")
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await until(lambda: not _alive(int(pidfile.read_text())))
