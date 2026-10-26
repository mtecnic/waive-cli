"""Terminal execution tests.

``test_timed_out_command_does_not_kill_the_agent`` is the important one. The prior
implementation spawned without ``start_new_session=True`` and then killed the process
group on timeout -- which was the agent's own group, so every timed-out command took
the whole process down.
"""

from __future__ import annotations

import asyncio
import os
import re
from pathlib import Path

import pytest

from ramp.config.schema import PermissionConfig
from ramp.file.output_store import OutputStore
from ramp.permission.manager import PermissionManager
from ramp.terminal import TerminalSession, run_command
from ramp.terminal.background import ProcessState
from ramp.terminal.env import ShellState, is_secret
from ramp.tool.base import ToolContext, ToolResult
from ramp.tool.registry import ToolRegistry


class TestForeground:
    async def test_runs_and_captures_stdout(self, workspace: Path) -> None:
        result = await run_command("echo hello", workspace)
        assert result.ok
        assert result.stdout.strip() == "hello"
        assert result.exit_code == 0

    async def test_non_zero_exit_is_reported_not_raised(self, workspace: Path) -> None:
        result = await run_command("exit 3", workspace)
        assert not result.ok
        assert result.exit_code == 3
        assert "Exit code: 3" in result.render()

    async def test_stderr_is_captured_and_labelled(self, workspace: Path) -> None:
        result = await run_command("echo oops >&2", workspace)
        assert "oops" in result.stderr
        assert "[stderr]" in result.render()

    async def test_runs_in_the_workspace(self, workspace: Path) -> None:
        (workspace / "marker.txt").write_text("x", encoding="utf-8")
        result = await run_command("ls", workspace)
        assert "marker.txt" in result.stdout

    async def test_timed_out_command_does_not_kill_the_agent(self, workspace: Path) -> None:
        """The regression guard for the prior implementation's self-SIGTERM."""
        our_pid = os.getpid()

        result = await run_command("sleep 30", workspace, timeout=1.0)

        assert result.timed_out
        assert not result.ok
        assert "timed out" in result.render()
        # If the agent's own group had been signalled, this process would be gone.
        assert os.getpid() == our_pid
        assert os.kill(our_pid, 0) is None, "the agent must still be alive"

    async def test_timeout_kills_the_whole_process_tree(self, workspace: Path) -> None:
        marker = workspace / "child_alive.txt"
        command = f"(while true; do echo x >> {marker}; sleep 0.1; done) & wait"

        await run_command(command, workspace, timeout=1.0)
        await asyncio.sleep(0.5)

        size_after_kill = marker.stat().st_size if marker.exists() else 0
        await asyncio.sleep(0.5)
        size_later = marker.stat().st_size if marker.exists() else 0

        assert size_later == size_after_kill, "the background child should be dead too"

    async def test_output_is_bounded(self, workspace: Path) -> None:
        result = await run_command("yes hello | head -c 200000", workspace, max_output=1000)
        assert len(result.stdout) <= 1000
        assert result.truncated

    async def test_a_command_that_outruns_the_pipe_still_finishes(
        self, workspace: Path
    ) -> None:
        """`max_output` used to deadlock on exactly the large output it exists to bound.

        The reader stopped at the limit and then waited for the process, so the child
        blocked writing into a pipe nobody was draining and could never exit -- it hung
        until the 120s timeout and returned nothing. It looked fine only while the whole
        output fitted in the pipe buffer plus asyncio's read-ahead, about 128KB, which
        is why `test_output_is_bounded` at 200,000 bytes passed alone and failed in a
        full suite. Measured before the fix: 500,000 bytes timed out with 0 read.
        """
        result = await run_command(
            "yes hello | head -c 2000000", workspace, max_output=1000, timeout=20.0
        )

        assert not result.timed_out, "draining stopped, so the child could never exit"
        assert result.truncated
        assert len(result.stdout) <= 1000

    async def test_an_endless_producer_is_still_stopped(self, workspace: Path) -> None:
        """Draining is what unblocks the child, but it must not become an excuse to read
        forever. A producer with no end is the timeout's job."""
        result = await run_command("yes hello", workspace, max_output=1000, timeout=3.0)

        assert result.timed_out

    async def test_large_output_is_summarised_for_the_model(self, workspace: Path) -> None:
        result = await run_command("seq 1 20000", workspace)
        rendered = result.render(max_chars=500)
        assert "omitted" in rendered
        assert len(rendered) < 2000

    async def test_a_cut_fits_inside_max_chars_notes_and_all(self, workspace: Path) -> None:
        """The marker and the exit-code line come out of the budget. The marker used to
        go on top, and the result's own cap then cut the tail -- the run's summary."""
        result = await run_command("seq 1 20000; exit 3", workspace)
        rendered = result.render(max_chars=2000)
        assert len(rendered) <= 2000
        assert rendered.startswith("Exit code: 3\n1\n")
        assert rendered.endswith("\n20000")

    async def test_render_zero_is_uncut(self, workspace: Path) -> None:
        result = await run_command("seq 1 20000", workspace)
        assert result.render(0) == result.stdout.rstrip()


class TestShellStatePersistence:
    async def test_cd_persists_between_commands(self, workspace: Path) -> None:
        (workspace / "sub").mkdir()
        state = ShellState()

        await run_command("cd sub", workspace, state=state)
        result = await run_command("pwd", workspace, state=state)

        assert result.stdout.strip().endswith("sub")

    async def test_exported_variable_persists(self, workspace: Path) -> None:
        state = ShellState()
        await run_command("export RAMP_TEST_VALUE=persisted", workspace, state=state)
        result = await run_command("echo $RAMP_TEST_VALUE", workspace, state=state)
        assert result.stdout.strip() == "persisted"

    async def test_secrets_are_not_carried_forward(self, workspace: Path) -> None:
        """Captured state reaches the transcript, so credentials must be filtered."""
        state = ShellState()
        await run_command("export MY_API_KEY=supersecret", workspace, state=state)

        assert "MY_API_KEY" not in state.variables
        assert not any("supersecret" in v for v in state.variables.values())

    @pytest.mark.parametrize(
        "name",
        ["API_KEY", "GITHUB_TOKEN", "DB_PASSWORD", "AWS_SECRET_ACCESS_KEY", "auth_token"],
    )
    def test_secret_name_detection(self, name: str) -> None:
        assert is_secret(name)

    @pytest.mark.parametrize("name", ["PATH", "HOME", "EDITOR", "VIRTUAL_ENV"])
    def test_ordinary_names_are_not_secrets(self, name: str) -> None:
        assert not is_secret(name)

    async def test_process_specific_variables_are_not_replayed(self, workspace: Path) -> None:
        state = ShellState()
        await run_command("true", workspace, state=state)
        assert "SHLVL" not in state.variables
        assert "PWD" not in state.variables

    async def test_capturing_state_does_not_change_the_exit_code(self, workspace: Path) -> None:
        state = ShellState()
        result = await run_command("exit 7", workspace, state=state)
        assert result.exit_code == 7


@pytest.fixture
async def session(tmp_path: Path):  # type: ignore[no-untyped-def]
    """A terminal session that always tears its processes down."""
    s = TerminalSession.create(tmp_path / "logs")
    yield s
    await s.shutdown()


class TestSpillHoldsTheRealOutput:
    """`terminal` cut its output to the result budget before the registry spilled it,
    so the file offered as "the full output" held the cut, `characters omitted` and
    all. With somewhere to spill, it now hands over the whole capture."""

    @staticmethod
    async def run(command: str, workspace: Path, session: TerminalSession, store: OutputStore | None) -> ToolResult:
        tools = ToolRegistry()
        tools.discover()
        context = ToolContext(
            session_id="s1",
            workdir=workspace,
            permission=PermissionManager(PermissionConfig(mode="auto")),
            terminal=session,
            output_store=store,
            max_result_chars=2_000,
        )
        return await tools.execute("terminal", {"command": command}, context)

    async def test_the_spill_file_is_the_whole_output(self, workspace: Path, tmp_path: Path, session: TerminalSession) -> None:
        result = await self.run("seq 1 20000", workspace, session, OutputStore(tmp_path / "out"))

        assert result.metadata.get("spilled")
        pointer = re.search(r"\(([\d,]+) lines, ([\d,]+) chars\) saved to (\S+)", result.content)
        assert pointer is not None, result.content
        spilled = Path(pointer.group(3)).read_text(encoding="utf-8")
        assert "\n10000\n" in spilled
        assert "characters omitted" not in spilled
        assert len(spilled) == int(pointer.group(2).replace(",", ""))

    async def test_a_store_that_cannot_write_still_keeps_both_ends(self, workspace: Path, tmp_path: Path, session: TerminalSession) -> None:
        """With a store, `terminal` hands over its whole capture. When the store cannot
        write -- a full disk -- the fallback kept the first 32,000 characters, sixteen
        times this budget, and lost the end, where a failing run says what failed."""
        blocked = tmp_path / "blocked"
        blocked.write_text("a file where the directory should be", encoding="utf-8")

        result = await self.run("seq 1 20000; echo SUMMARY: 3 failed", workspace, session, OutputStore(blocked))

        assert len(result.content) <= 2_000
        assert result.content.startswith("1\n")
        assert result.content.endswith("SUMMARY: 3 failed\n[output truncated; could not save to disk]")

    async def test_without_a_store_the_cut_fits_the_budget(self, workspace: Path, session: TerminalSession) -> None:
        result = await self.run("seq 1 20000", workspace, session, None)

        assert len(result.content) <= 2_000
        assert result.content.startswith("1\n")
        assert result.content.endswith("\n20000")
        assert "characters omitted" in result.content
        assert "truncated_chars" not in result.metadata, "cut once, not twice"


class TestBackgroundProcesses:
    async def test_spawn_poll_and_kill(self, workspace: Path, session: TerminalSession) -> None:

        process = await session.manager.spawn("sleep 30", workspace)
        assert process.poll() is ProcessState.RUNNING

        await process.kill()
        assert process.poll() in (ProcessState.KILLED, ProcessState.EXITED)

    async def test_output_goes_to_the_log(self, workspace: Path, session: TerminalSession) -> None:
        process = await session.manager.spawn("echo background-output", workspace)

        await process.wait(timeout=5.0)
        assert "background-output" in process.read_log()

    async def test_log_tail_is_bounded(self, workspace: Path, session: TerminalSession) -> None:
        process = await session.manager.spawn("seq 1 500", workspace)
        await process.wait(timeout=5.0)

        tail = process.read_log(lines=10)
        assert "showing last 10 of 500" in tail

    async def test_stdin_can_be_written(self, workspace: Path, session: TerminalSession) -> None:
        process = await session.manager.spawn("cat", workspace)

        await process.write("echoed line")
        await process.close_stdin()
        await process.wait(timeout=5.0)

        assert "echoed line" in process.read_log()

    async def test_exit_is_detected(self, workspace: Path, session: TerminalSession) -> None:
        process = await session.manager.spawn("exit 4", workspace)

        await process.wait(timeout=5.0)
        assert process.poll() is ProcessState.EXITED
        assert process.exit_code == 4

    async def test_shutdown_kills_everything(self, workspace: Path, session: TerminalSession) -> None:
        a = await session.manager.spawn("sleep 30", workspace)
        b = await session.manager.spawn("sleep 30", workspace)

        await session.shutdown()

        assert a.poll() is not ProcessState.RUNNING
        assert b.poll() is not ProcessState.RUNNING

    async def test_writing_to_a_dead_process_is_a_clean_error(
        self, workspace: Path, session: TerminalSession
    ) -> None:
        from ramp.error.types import ToolError

        process = await session.manager.spawn("true", workspace)
        await process.wait(timeout=5.0)

        with pytest.raises(ToolError, match="not accepting input"):
            await process.write("hello")


class TestBackgroundChildHoldsThePipe:
    """The shell exits, an orphan keeps the pipes: the read must stop, not sit out the
    timeout. `run_command` is driven directly -- the tool's `backgrounds_a_job` refusal
    catches the parseable form first, and this path is the backstop for what no parser
    can see. Every test kills the orphan it made via the pid the command echoes."""

    def _kill(self, stdout: str) -> None:
        import contextlib as _ctx
        import os as _os
        import signal as _signal

        pid = int(stdout.split()[0])
        with _ctx.suppress(ProcessLookupError, PermissionError):
            _os.kill(pid, _signal.SIGKILL)

    async def test_shell_exit_with_orphan_returns_promptly(self, tmp_path: Path) -> None:
        result = await run_command(
            "sleep 30 & echo $!; echo started", tmp_path, timeout=30
        )
        try:
            assert "started" in result.stdout
            assert result.background_child is True
            assert result.timed_out is False
            assert result.exit_code == 0
            # Well under the 30s timeout; generous so a loaded box cannot flake it.
            assert result.duration_ms < 10_000
        finally:
            self._kill(result.stdout)

    async def test_exit_code_survives_an_orphan(self, tmp_path: Path) -> None:
        result = await run_command("sleep 30 & echo $!; exit 7", tmp_path, timeout=30)
        try:
            assert result.exit_code == 7
            assert result.ok is False
            assert result.timed_out is False
            assert result.background_child is True
        finally:
            self._kill(result.stdout)

    async def test_the_note_names_the_way_out(self, tmp_path: Path) -> None:
        result = await run_command("sleep 30 & echo $!", tmp_path, timeout=30)
        try:
            rendered = result.render()
            assert "background=true" in rendered
            assert "process" in rendered
        finally:
            self._kill(result.stdout)

    async def test_env_persists_past_an_orphan(self, tmp_path: Path) -> None:
        """The shell exited normally, so its env dump must still be honoured."""
        state = ShellState()
        first = await run_command(
            "export ORPHAN_TEST=1; sleep 30 & echo $!", tmp_path, state=state, timeout=30
        )
        try:
            second = await run_command("echo $ORPHAN_TEST", tmp_path, state=state)
            assert second.stdout.strip() == "1"
        finally:
            self._kill(first.stdout)

    async def test_a_child_that_exits_with_the_shell_is_not_flagged(
        self, tmp_path: Path
    ) -> None:
        """EOF lands inside the grace window -- no orphan, no note."""
        result = await run_command("true & wait; echo clean", tmp_path, timeout=30)
        assert "clean" in result.stdout
        assert result.background_child is False


class TestWaitingForAReadyLine:
    """21 terminal calls in the store slept a guessed number of seconds and then curled
    the server they had just started. `process wait until=` returns as the line lands."""

    @staticmethod
    async def wait(session: TerminalSession, workspace: Path, process_id: str, until: str, timeout: int = 10) -> ToolResult:
        tools = ToolRegistry()
        tools.discover()
        context = ToolContext(
            session_id="s1",
            workdir=workspace,
            permission=PermissionManager(PermissionConfig(mode="auto")),
            terminal=session,
        )
        return await tools.execute(
            "process",
            {"action": "wait", "process_id": process_id, "until": until, "timeout": timeout},
            context,
        )

    async def test_it_returns_when_the_line_lands(self, workspace: Path, session: TerminalSession) -> None:
        process = await session.manager.spawn(
            "echo booting; sleep 0.5; echo 'listening on :8080'; sleep 30", workspace
        )
        result = await self.wait(session, workspace, process.id, r"listening on :\d+")
        assert not result.is_error, result.content
        assert "matched" in result.content and "listening on :8080" in result.content
        assert process.poll() is ProcessState.RUNNING

    async def test_output_already_in_the_log_does_not_count(self, workspace: Path, session: TerminalSession) -> None:
        """A ready line from before the wait is the false positive to avoid."""
        process = await session.manager.spawn("echo ready; sleep 30", workspace)
        from tests.scripted import until

        await until(lambda: "ready" in process.read_log())
        result = await self.wait(session, workspace, process.id, "ready", timeout=1)
        assert result.is_error
        assert "still running" in result.content

    async def test_an_exit_before_the_line_says_so(self, workspace: Path, session: TerminalSession) -> None:
        process = await session.manager.spawn("echo 'port in use'; exit 1", workspace)
        result = await self.wait(session, workspace, process.id, "listening")
        assert result.is_error
        assert "exited before any output matched" in result.content

    async def test_a_bad_pattern_is_refused(self, workspace: Path, session: TerminalSession) -> None:
        process = await session.manager.spawn("sleep 30", workspace)
        result = await self.wait(session, workspace, process.id, "([")
        assert result.is_error and "not a valid regex" in result.content


class TestTheUserCanStopOneCommand:
    """`esc` stops the whole turn. Stopping only the command it is waiting on lets the
    turn carry on -- and the model must be told who stopped it, or `Exit code: -15`
    reads as a crash and it runs the same command again."""

    @staticmethod
    def context(workspace: Path, session: TerminalSession) -> ToolContext:
        return ToolContext(
            session_id="s1",
            workdir=workspace,
            permission=PermissionManager(PermissionConfig(mode="auto")),
            terminal=session,
        )

    async def test_a_killed_command_says_who_killed_it(self, workspace: Path, session: TerminalSession) -> None:
        from tests.scripted import until

        tools = ToolRegistry()
        tools.discover()
        call = asyncio.create_task(
            tools.execute("terminal", {"command": "echo started; sleep 30"}, self.context(workspace, session))
        )
        await until(lambda: bool(session.running))
        [running] = session.running.values()
        assert running.command.endswith("sleep 30")

        killed = await session.kill_running()
        result = await asyncio.wait_for(call, timeout=10)

        assert [c.pid for c in killed] == [running.pid]
        assert result.metadata["killed_by_user"] is True
        assert result.content.startswith("The user stopped this command")
        assert "started" in result.content
        assert not session.running
        assert not session.killed_by_user  # consumed, so a reused pid is not mistaken

    async def test_an_ordinary_failure_is_not_called_a_kill(self, workspace: Path, session: TerminalSession) -> None:
        tools = ToolRegistry()
        tools.discover()
        result = await tools.execute("terminal", {"command": "exit 3"}, self.context(workspace, session))
        assert result.metadata["killed_by_user"] is False
        assert not result.content.startswith("The user stopped")
