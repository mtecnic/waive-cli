"""Shell integration: foreground, background, environment persistence (ARCH.md §7)."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from ramp.terminal.background import BackgroundProcess, ProcessManager, ProcessState
from ramp.terminal.env import ShellState, build_script, is_secret
from ramp.terminal.foreground import CommandResult, run_command
from ramp.terminal.timing import TimingCache, command_kind, derive_timeout
from ramp.util.env import TERMINAL_EXTRA, Passthrough, child_env
from ramp.util.listeners import Listener, left_listening
from ramp.util.proc import kill_group

if TYPE_CHECKING:
    from ramp.sandbox.base import Sandbox


@dataclass(frozen=True, slots=True)
class RunningCommand:
    """A foreground command the agent (or the user, with `!`) is waiting on."""

    pid: int
    command: str
    started_at: float

    @property
    def seconds(self) -> float:
        return time.monotonic() - self.started_at


@dataclass(slots=True)
class TerminalSession:
    """One session's terminal state: persistent shell env plus its background processes."""

    manager: ProcessManager
    shell: ShellState = field(default_factory=ShellState)
    timings: TimingCache = field(default_factory=TimingCache)
    #: Whether `cd`, `export` and friends survive to the next command. On, a session
    #: behaves like a terminal someone is sitting at. Off, every command starts from the
    #: workspace root with a clean environment, which is what a reproducible run wants.
    #: `terminal.persist_env` was declared in the config schema and read by nothing, so
    #: the answer was always yes.
    persist_env: bool = True
    #: What the agent's shell may see of ramp's environment beyond the base allowlist
    #: (`terminal.env_passthrough`). `"all"` is the old inherit-everything behaviour.
    env_passthrough: Passthrough = ()
    #: What confines the model's commands (`ramp/sandbox/`), or None to run them as
    #: the user. Never applied to the user's own `!` commands, which call
    #: `run_command` without it.
    sandbox: Sandbox | None = None
    #: Where the shell-state dump goes; a sandboxed shell must be able to write it.
    state_dir: Path | None = None

    @classmethod
    def create(
        cls,
        log_dir: Path,
        *,
        persist_env: bool = True,
        env_passthrough: Passthrough = (),
        sandbox: Sandbox | None = None,
    ) -> TerminalSession:
        return cls(
            manager=ProcessManager(log_dir),
            persist_env=persist_env,
            env_passthrough=env_passthrough,
            sandbox=sandbox,
            state_dir=log_dir / "state",
        )

    def child_env(self) -> dict[str, str]:
        """The environment every command in this session is spawned with."""
        return child_env(self.env_passthrough, extra=TERMINAL_EXTRA)

    def state_for_next_command(self) -> ShellState:
        """The shell state the next command should start from."""
        if self.persist_env:
            return self.shell
        self.shell = ShellState()
        return self.shell

    #: Listeners foreground commands left behind, by pid, so the end of the session
    #: can say which are still up. Background processes are the manager's and are
    #: killed; these were never handed to ramp, so they are reported, not killed.
    left_listening: dict[int, Listener] = field(default_factory=dict)
    #: Every foreground command's session id, for the sweep at shutdown.
    command_sessions: set[int] = field(default_factory=set)

    #: Foreground commands in flight, by the pid of the shell that runs them. The TUI
    #: lists these and can kill one without stopping the turn that is waiting on it.
    running: dict[int, RunningCommand] = field(default_factory=dict)
    #: Pids the user killed, so the result can say so rather than look like a crash.
    killed_by_user: set[int] = field(default_factory=set)
    #: One per foreground command that can be moved to the background, by pid. Resolved
    #: by `detach_running`; the runner waits on it beside the command itself. Only
    #: `run_command` asks for one -- a pty command cannot be handed over, so it is not
    #: offered.
    _detach: dict[int, asyncio.Future[None]] = field(default_factory=dict)

    def started(self, pid: int, command: str) -> None:
        self.running[pid] = RunningCommand(pid=pid, command=command, started_at=time.monotonic())

    def finished(self, pid: int) -> None:
        self.running.pop(pid, None)
        signal = self._detach.pop(pid, None)
        if signal is not None and not signal.done():
            signal.cancel()

    def detach_signal(self, pid: int) -> asyncio.Future[None]:
        """What resolves when the user moves command ``pid`` to the background."""
        signal = self._detach.get(pid)
        if signal is None:
            signal = asyncio.get_running_loop().create_future()
            self._detach[pid] = signal
        return signal

    def detachable(self) -> list[RunningCommand]:
        """The running commands `detach_running` can move."""
        return [c for pid, c in self.running.items() if pid in self._detach]

    def detach_running(self, pid: int | None = None) -> list[RunningCommand]:
        """Move one running foreground command, or all of them, to the background.

        The turn waiting on it gets a result at once -- "moved to background as process
        N" -- and the command carries on under `manager`, where `process` can read its
        log, watch it, or kill it. Nothing is signalled: the process never notices.
        """
        moved = []
        for command in self.detachable():
            if pid is not None and command.pid != pid:
                continue
            signal = self._detach[command.pid]
            if not signal.done():
                signal.set_result(None)
                moved.append(command)
        return moved

    def adopt(
        self,
        process: asyncio.subprocess.Process,
        command: str,
        *,
        workdir: Path,
        output: bytes,
        sandbox: Sandbox | None,
    ) -> BackgroundProcess:
        """Hand a detached foreground command to the background manager."""
        running = self.running.get(process.pid)
        return self.manager.adopt(
            process, command, workdir=workdir, output=output, sandbox=sandbox,
            started_at=running.started_at if running is not None else None,
        )

    async def kill_running(self, pid: int | None = None, *, force: bool = False) -> list[RunningCommand]:
        """Kill one running foreground command, or all of them; return what was killed."""
        targets = [c for c in list(self.running.values()) if pid is None or c.pid == pid]
        for command in targets:
            self.killed_by_user.add(command.pid)
        if self.sandbox is not None:
            await asyncio.gather(*(self.sandbox.kill(c.pid, force=force) for c in targets))
        await asyncio.gather(*(kill_group(c.pid, force=force) for c in targets))
        return targets

    def note(self, result: CommandResult) -> None:
        if result.session_id:
            self.command_sessions.add(result.session_id)
        for listener in result.listeners:
            self.left_listening[listener.pid] = listener

    async def shutdown(self) -> list[Listener]:
        """Stop what ramp owns; return the listeners it does not, if still up."""
        await self.manager.kill_all()
        return left_listening(self.command_sessions)


__all__ = [
    "BackgroundProcess",
    "CommandResult",
    "ProcessManager",
    "ProcessState",
    "RunningCommand",
    "ShellState",
    "TerminalSession",
    "TimingCache",
    "build_script",
    "command_kind",
    "derive_timeout",
    "is_secret",
    "run_command",
]
