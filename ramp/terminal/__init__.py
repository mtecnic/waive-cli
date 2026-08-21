"""Shell integration: foreground, background, environment persistence (ARCH.md §7)."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from ramp.terminal.background import BackgroundProcess, ProcessManager, ProcessState
from ramp.terminal.env import ShellState, build_script, is_secret
from ramp.terminal.foreground import CommandResult, run_command
from ramp.terminal.timing import TimingCache, command_kind, derive_timeout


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

    @classmethod
    def create(cls, log_dir: Path, *, persist_env: bool = True) -> TerminalSession:
        return cls(manager=ProcessManager(log_dir), persist_env=persist_env)

    def state_for_next_command(self) -> ShellState:
        """The shell state the next command should start from."""
        if self.persist_env:
            return self.shell
        self.shell = ShellState()
        return self.shell

    async def shutdown(self) -> None:
        await self.manager.kill_all()


__all__ = [
    "BackgroundProcess",
    "CommandResult",
    "ProcessManager",
    "ProcessState",
    "ShellState",
    "TerminalSession",
    "TimingCache",
    "build_script",
    "command_kind",
    "derive_timeout",
    "is_secret",
    "run_command",
]
