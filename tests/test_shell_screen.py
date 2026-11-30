"""The shell work of a session, where the user can reach it.

Before: a command was a 48-character headline folded into "Ran N commands", a spilled
output a path printed as plain text, a background server visible only through
`/processes`, a command the turn waited on unstoppable short of stopping the turn, and
nothing the user could run themselves. Every test here drives the real app and, where a
process is involved, a real process -- the kill paths are the point, and a fake process
would prove only that the fake can be killed.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

from ramp.cli.runtime import Runtime
from ramp.session import events as ev
from ramp.tool.base import ToolResult
from ramp.tui.app import RampApp
from ramp.tui.shell import CommandLog, ShellScreen, snapshot
from ramp.tui.widgets import Notice, ToolOutput
from tests.scripted import until


@pytest.fixture
async def runtime(workspace: Path, isolated_home: Path):  # type: ignore[no-untyped-def]
    rt = await Runtime.create(workdir=workspace, home=isolated_home)
    yield rt
    await rt.aclose()


def notices(app: RampApp) -> str:
    return "\n".join(w.notice_text for w in app.transcript.children if isinstance(w, Notice))


async def _command(app: RampApp, call_id: str, command: str, result: ToolResult) -> None:
    await app._render(ev.ToolCallStartEvent(call_id, "terminal", {"command": command}))
    await app._render(ev.ToolResultEvent(call_id, "terminal", result, 1200.0))


class TestTheCommandsTab:
    async def test_every_command_is_listed_newest_first_with_its_whole_text(self, runtime: Runtime) -> None:
        long = "cd services && " + " && ".join(f"pytest tests/test_{i}.py -q" for i in range(6))
        app = RampApp(runtime)
        async with app.run_test(size=(160, 40)) as pilot:
            await pilot.pause()
            await _command(app, "c1", "ls", ToolResult(content="a\nb", metadata={"exit_code": 0}))
            await _command(app, "c2", long, ToolResult(content="E   assert 1 == 2", is_error=True,
                                                       metadata={"exit_code": 1}))
            await pilot.press("ctrl+o")
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, ShellScreen)
            assert screen.command_rows[0].endswith(long), "the newest first, and not cut to 48 characters"
            assert "exit 1" in screen.command_rows[0]
            assert screen.command_rows[1].endswith("ls")
            assert f"$ {long}" in screen.command_detail_text
            assert "assert 1 == 2" in screen.command_detail_text

            await pilot.press("escape")
            await pilot.pause()
            assert not isinstance(app.screen, ShellScreen)

    async def test_a_spilled_output_is_read_whole_from_its_file(self, runtime: Runtime, tmp_path: Path) -> None:
        full = tmp_path / "spill.txt"
        full.write_text("\n".join(f"line {i}" for i in range(5000)))
        cut = f"line 0\n[... omitted ...]\nFull output (5000 lines, 40000 chars) saved to {full}"
        app = RampApp(runtime)
        async with app.run_test(size=(160, 40)) as pilot:
            await pilot.pause()
            await _command(app, "c1", "seq 5000", ToolResult(content=cut, metadata={"exit_code": 0}))
            await pilot.press("ctrl+o")
            await pilot.pause()
            assert "line 4999" in app.screen.command_detail_text  # type: ignore[attr-defined]

    async def test_subagents_commands_are_listed_with_their_origin(self, runtime: Runtime) -> None:
        app = RampApp(runtime)
        async with app.run_test(size=(160, 40)) as pilot:
            await pilot.pause()
            app._relay_subagent("sub·1", ev.ToolCallStartEvent("s1", "terminal", {"command": "rg TODO"}))
            app._relay_subagent("sub·1", ev.ToolResultEvent("s1", "terminal", ToolResult(content="x"), 5.0))
            await pilot.press("ctrl+o")
            await pilot.pause()
            assert "sub·1" in app.screen.command_rows[0]  # type: ignore[attr-defined]

    async def test_hostile_command_text_renders_literally(self, runtime: Runtime) -> None:
        """Textual 8 reads more as a tag than Rich does (CLAUDE.md, TUI)."""
        app = RampApp(runtime)
        async with app.run_test(size=(160, 40)) as pilot:
            await pilot.pause()
            nasty = 'node -e "[bold]x[/]" --x=["--no-sandbox","--x=y"]'
            await _command(app, "c1", nasty, ToolResult(content='["--x=y"] [red]', metadata={"exit_code": 0}))
            await pilot.press("ctrl+o")
            await pilot.pause()
            assert nasty in app.screen.command_detail_text  # type: ignore[attr-defined]

    def test_the_log_keeps_only_the_newest(self) -> None:
        log = CommandLog(limit=3)
        for i in range(5):
            log.started(f"c{i}", f"echo {i}", "main")
        assert [r.command for r in log.newest_first()] == ["echo 4", "echo 3", "echo 2"]


class TestTheProcessesTab:
    async def test_a_background_process_shows_up_with_its_port_and_can_be_killed(
        self, runtime: Runtime, workspace: Path
    ) -> None:
        app = RampApp(runtime)
        async with app.run_test(size=(160, 40)) as pilot:
            await pilot.pause()
            terminal = runtime.terminal_for(app.session_id or "")
            server = await terminal.manager.spawn(
                f"{sys.executable} -u -m http.server 0 --bind 127.0.0.1", workspace
            )
            await until(lambda: any(row.ports for row in snapshot(runtime.terminals())), timeout=15)
            await pilot.press("ctrl+o", "2")
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, ShellScreen)
            [row] = [r for r in screen.process_rows if "http.server" in r]
            assert row.lstrip().startswith("background") and ":" in row

            await pilot.press("k")
            await until(lambda: server.poll().value != "running", timeout=10)

    async def test_a_stray_left_by_a_finished_command_is_found_and_killed(
        self, runtime: Runtime, workspace: Path
    ) -> None:
        """`nohup sleep &` returns at once; the sleep was reported only after ramp exited."""
        app = RampApp(runtime)
        async with app.run_test(size=(160, 40)) as pilot:
            await pilot.pause()
            terminal = runtime.terminal_for(app.session_id or "")
            from ramp.terminal.foreground import run_command

            result = await run_command("nohup sleep 300 > /dev/null 2>&1 &", workspace, tracker=terminal)
            terminal.note(result)
            await until(lambda: any(r.kind == "stray" for r in snapshot(runtime.terminals())))
            [stray] = [r for r in snapshot(runtime.terminals()) if r.kind == "stray"]
            assert "sleep 300" in stray.command

            await pilot.press("ctrl+o", "2")
            await pilot.pause()
            await pilot.press("k")
            await until(lambda: not any(r.kind == "stray" for r in snapshot(runtime.terminals())), timeout=10)

    async def test_the_status_bar_says_what_is_running(self, runtime: Runtime, workspace: Path) -> None:
        app = RampApp(runtime)
        async with app.run_test(size=(160, 40)) as pilot:
            await pilot.pause()
            terminal = runtime.terminal_for(app.session_id or "")
            process = await terminal.manager.spawn("sleep 30", workspace)
            await until(lambda: "1 running" in app.status.last_text, timeout=5)
            await process.kill()
            await until(lambda: "running" not in app.status.last_text.split("ready")[-1], timeout=5)

    async def test_an_exit_is_announced_once(self, runtime: Runtime, workspace: Path) -> None:
        app = RampApp(runtime)
        async with app.run_test(size=(160, 40)) as pilot:
            await pilot.pause()
            terminal = runtime.terminal_for(app.session_id or "")
            await terminal.manager.spawn("exit 4", workspace)
            await until(lambda: "exited 4" in notices(app), timeout=5)
            await asyncio.sleep(1.5)  # two more ticks of the status timer
            assert notices(app).count("exited 4") == 1


class TestStoppingOneCommand:
    async def test_ctrl_k_stops_the_running_command_and_not_the_turn(
        self, runtime: Runtime, workspace: Path
    ) -> None:
        app = RampApp(runtime)
        async with app.run_test(size=(160, 40)) as pilot:
            await pilot.pause()
            terminal = runtime.terminal_for(app.session_id or "")
            from ramp.terminal.foreground import run_command

            task = asyncio.create_task(run_command("sleep 30", workspace, tracker=terminal))
            await until(lambda: bool(terminal.running))
            await pilot.press("ctrl+k")
            result = await asyncio.wait_for(task, timeout=10)
            assert result.exit_code != 0
            assert "the turn carries on" in notices(app)

    async def test_ctrl_b_moves_the_running_command_to_the_background(
        self, runtime: Runtime, workspace: Path
    ) -> None:
        app = RampApp(runtime)
        async with app.run_test(size=(160, 40)) as pilot:
            await pilot.pause()
            terminal = runtime.terminal_for(app.session_id or "")
            from ramp.terminal.foreground import run_command

            task = asyncio.create_task(run_command("sleep 30", workspace, tracker=terminal))
            await until(lambda: bool(terminal.detachable()))
            await pilot.press("ctrl+b")
            result = await asyncio.wait_for(task, timeout=10)
            assert result.detached
            assert terminal.manager.get(result.detached) is not None
            assert "to the background — it keeps running" in notices(app)

    async def test_idle_ctrl_b_says_nothing_and_leaves_the_prompt_alone(self, runtime: Runtime) -> None:
        app = RampApp(runtime)
        async with app.run_test(size=(160, 40)) as pilot:
            await pilot.pause()
            app.prompt.text = "abc"
            app.prompt.move_cursor((0, 3))
            await pilot.press("ctrl+b")
            await pilot.pause()
            assert "background" not in notices(app)
            assert app.prompt.text == "abc"

    async def test_idle_ctrl_k_is_still_the_prompts_delete_to_end_of_line(self, runtime: Runtime) -> None:
        app = RampApp(runtime)
        async with app.run_test(size=(160, 40)) as pilot:
            await pilot.pause()
            app.prompt.text = "keep this delete that"
            app.prompt.move_cursor((0, len("keep this")))
            await pilot.press("ctrl+k")
            await pilot.pause()
            assert app.prompt.text == "keep this"


class TestTheUsersOwnCommand:
    class Actor:
        def __init__(self) -> None:
            self.prompts: list[str] = []

        async def prompt(self, text: str) -> None:
            self.prompts.append(text)

        async def stop(self) -> None:
            pass

    async def test_bang_runs_it_shows_it_and_the_model_reads_it_next(self, runtime: Runtime) -> None:
        app = RampApp(runtime)
        async with app.run_test(size=(160, 40)) as pilot:
            await pilot.pause()
            actor = self.Actor()
            app.actor = actor  # type: ignore[assignment]

            app.prompt.text = "!echo hello-from-the-user"
            await pilot.press("enter")
            await until(lambda: any(
                isinstance(w, ToolOutput) and "hello-from-the-user" in w.body_text
                for w in app.transcript.children
            ))
            assert app.shell_commands.newest_first()[0].origin == "you"

            app.prompt.text = "what did that print?"
            await pilot.press("enter")
            await until(lambda: bool(actor.prompts))
            assert "echo hello-from-the-user" in actor.prompts[0]
            assert actor.prompts[0].endswith("what did that print?")

    async def test_a_cd_sticks_for_the_agent(self, runtime: Runtime, workspace: Path) -> None:
        (workspace / "sub").mkdir()
        app = RampApp(runtime)
        async with app.run_test(size=(160, 40)) as pilot:
            await pilot.pause()
            app.prompt.text = "!cd sub"
            await pilot.press("enter")
            terminal = runtime.terminal_for(app.session_id or "")
            await until(lambda: terminal.shell.cwd is not None)
            assert Path(terminal.shell.cwd or "").name == "sub"

    async def test_refused_while_the_agent_has_the_shell(self, runtime: Runtime) -> None:
        app = RampApp(runtime)
        async with app.run_test(size=(160, 40)) as pilot:
            await pilot.pause()
            app._busy = True
            app.prompt.text = "!ls"
            await pilot.press("enter")
            await pilot.pause()
            assert "the agent is using the shell" in notices(app)
            app._busy = False


class TestTheLaneSaysHowToStopIt:
    async def test_a_long_command_offers_ctrl_k_and_a_short_one_does_not(self, runtime: Runtime) -> None:
        from ramp.tui import lane as lane_module
        from ramp.tui.presentation import kind_of

        app = RampApp(runtime)
        async with app.run_test(size=(160, 40)) as pilot:
            await pilot.pause()
            lane = app.lane
            lane.killable = lambda: True
            lane.start(kind_of("terminal"), "npm test")
            lane._repaint()
            assert "ctrl+k" not in lane.last_line, "a hint on every `ls` is noise"

            lane._started -= lane_module.SHOW_ELAPSED_AFTER + 1
            lane._repaint()
            assert "ctrl+k to stop it" in lane.last_line

            lane.killable = lambda: False  # a read, not a shell command
            lane._repaint()
            assert "ctrl+k" not in lane.last_line
            lane.clear()
