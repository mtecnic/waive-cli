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

    @classmethod
    def create(cls, log_dir: Path) -> TerminalSession:
        return cls(manager=ProcessManager(log_dir))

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
