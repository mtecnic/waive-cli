"""Shell integration: foreground, background, environment persistence (ARCH.md §7)."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from ramp.terminal.background import BackgroundProcess, ProcessManager, ProcessState
from ramp.terminal.env import ShellState, build_script, is_secret
from ramp.terminal.foreground import CommandResult, run_command
from ramp.terminal.timing import TimingCache, command_kind, derive_timeout
from ramp.util.env import TERMINAL_EXTRA, Passthrough, child_env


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

    @classmethod
    def create(
        cls, log_dir: Path, *, persist_env: bool = True, env_passthrough: Passthrough = ()
    ) -> TerminalSession:
        return cls(
            manager=ProcessManager(log_dir),
            persist_env=persist_env,
            env_passthrough=env_passthrough,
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
