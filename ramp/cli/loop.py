"""Repeat modes: retry-until-green, and watch-and-react.

Neither exists in ARCH.md, and both are the difference between an agent you invoke and
one you leave running.

``--until`` gives the agent a success condition it can be measured against rather than
one it self-reports. It is the honest version of "make the tests pass": waive runs the
command itself between attempts, so a claim of success that does not survive the
command is simply another iteration.

``watch`` reacts to file changes. Polled rather than inotify-based, because a poll is
portable, has no dependency, and a second of latency is irrelevant when the reaction
takes the model several seconds anyway.
"""

from __future__ import annotations

import asyncio
import hashlib
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path

from ramp.file.ignore import IgnoreRules
from ramp.terminal.foreground import _terminate
from ramp.util.env import TERMINAL_EXTRA, child_env
from ramp.util.log import get_logger
from ramp.util.proc import release

log = get_logger(__name__)

DEFAULT_MAX_ATTEMPTS = 5
DEFAULT_POLL_SECONDS = 2.0
COMMAND_TIMEOUT = 300.0


@dataclass(slots=True)
class CommandOutput:
    """What a check or metric command produced."""

    returncode: int | None
    stdout: str = ""
    stderr: str = ""
    error: str = ""

    @property
    def ok(self) -> bool:
        return self.returncode == 0 and not self.error

    @property
    def combined(self) -> str:
        return (self.error or (self.stdout + self.stderr)).strip()


@dataclass(slots=True)
class CommandCheck:
    """The success condition for ``--until``, and the spawn a metric shares."""

    command: str
    workdir: Path
    timeout: float = COMMAND_TIMEOUT

    async def capture(self) -> CommandOutput:
        """Run the command once. It gets the full environment on purpose: the argv is
        the user's, typed at their own shell, and a benchmark or coverage script
        routinely needs exactly the variables the allowlist strips. The allowlist
        exists for argv the *model* chose (invariant 19), which this is not.

        Spawned like every other command (invariants 5, 10, 13). It was a synchronous
        `subprocess.run` in the child's own process group: it blocked the event loop
        for the whole test run -- a ctrl-c could not cancel it -- and a timeout killed
        the shell while the test runner it started kept going.
        """
        try:
            process = await asyncio.create_subprocess_shell(
                self.command,
                cwd=str(self.workdir),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                stdin=asyncio.subprocess.DEVNULL,
                env=child_env("all", extra=TERMINAL_EXTRA),
                start_new_session=True,
            )
        except OSError as exc:
            return CommandOutput(None, error=f"could not run `{self.command}`: {exc}")
        try:
            try:
                stdout, stderr = await asyncio.wait_for(process.communicate(), self.timeout)
            except TimeoutError:
                await _terminate(process)
                return CommandOutput(
                    None, error=f"`{self.command}` timed out after {self.timeout:.0f}s"
                )
            except asyncio.CancelledError:
                await _terminate(process)
                raise
        finally:
            release(process)
        return CommandOutput(
            process.returncode,
            stdout.decode("utf-8", "replace"),
            stderr.decode("utf-8", "replace"),
        )

    async def run(self) -> tuple[bool, str]:
        out = await self.capture()
        return out.ok, out.combined


@dataclass(slots=True)
class Attempt:
    number: int
    passed: bool
    output: str = ""


@dataclass(slots=True)
class LoopOutcome:
    succeeded: bool
    attempts: list[Attempt] = field(default_factory=list)
    reason: str = ""

    @property
    def count(self) -> int:
        return len(self.attempts)


async def run_until(
    prompt: str,
    check: CommandCheck,
    runner: Callable[[str], Awaitable[str]],
    *,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    on_attempt: Callable[[Attempt], None] | None = None,
) -> LoopOutcome:
    """Run the agent until ``check`` passes or attempts run out.

    Checked *before* the first attempt: if the condition already holds there is
    nothing to do, and asking a model to fix working code is how working code stops
    working.
    """
    outcome = LoopOutcome(succeeded=False)

    passed, output = await check.run()
    if passed:
        return LoopOutcome(
            succeeded=True,
            attempts=[Attempt(number=0, passed=True, output=output)],
            reason="the condition already held; nothing to do",
        )

    for number in range(1, max_attempts + 1):
        task = prompt if number == 1 else _retry_prompt(prompt, check.command, output)
        await runner(task)

        passed, output = await check.run()
        attempt = Attempt(number=number, passed=passed, output=output)
        outcome.attempts.append(attempt)
        if on_attempt is not None:
            on_attempt(attempt)

        if passed:
            outcome.succeeded = True
            return outcome

    outcome.reason = f"`{check.command}` still failing after {max_attempts} attempts"
    return outcome


def _retry_prompt(original: str, command: str, output: str) -> str:
    """The follow-up when the condition still fails.

    Includes the real output rather than "it failed", because the agent cannot fix
    what it cannot see, and it must not be left to guess what went wrong.
    """
    tail = output[-3000:] if len(output) > 3000 else output
    return (
        f"`{command}` is still failing. This is its current output:\n\n"
        f"{tail}\n\n"
        f"Diagnose and fix the cause, then move on. The original task was: {original}"
    )


# --- watch -------------------------------------------------------------------------


@dataclass(slots=True)
class WatchState:
    """Fingerprints of the watched files, so changes can be detected between polls."""

    root: Path
    patterns: list[str]
    ignore: IgnoreRules | None = None
    _seen: dict[str, str] = field(default_factory=dict, init=False)
    # Explicit, because an empty dict is falsy: a directory that starts with no
    # matching files would otherwise look "unprimed" forever, and every real change
    # would be swallowed by the priming branch.
    _primed: bool = field(default=False, init=False)

    def scan(self) -> dict[str, str]:
        found: dict[str, str] = {}
        for pattern in self.patterns:
            for path in self.root.glob(pattern):
                if not path.is_file():
                    continue
                relative = str(path.relative_to(self.root))
                if self.ignore is not None and self.ignore.matches(relative):
                    continue
                found[relative] = _fingerprint(path)
        return found

    def changed(self) -> list[str]:
        """Paths added, removed or modified since the last call."""
        current = self.scan()
        if not self._primed:
            self._seen = current
            self._primed = True
            return []

        changed = [
            name
            for name in set(current) | set(self._seen)
            if current.get(name) != self._seen.get(name)
        ]
        self._seen = current
        return sorted(changed)


def _fingerprint(path: Path) -> str:
    try:
        stat = path.stat()
    except OSError:
        return ""
    # mtime plus size is enough to notice an edit and far cheaper than hashing
    # every file on every poll.
    return hashlib.sha1(f"{stat.st_mtime_ns}:{stat.st_size}".encode()).hexdigest()[:16]


async def watch(
    state: WatchState,
    runner: Callable[[str, list[str]], Awaitable[None]],
    *,
    poll_seconds: float = DEFAULT_POLL_SECONDS,
    settle_seconds: float = 1.0,
    prompt_template: str = "",
    max_reactions: int | None = None,
) -> int:
    """Poll for changes and invoke ``runner`` for each batch. Returns how many ran.

    A settle delay lets a burst of writes -- a formatter, a git checkout, an editor
    saving several files -- land before reacting, so one logical change produces one
    reaction rather than six.
    """
    state.changed()  # prime; the initial contents are not a change
    reactions = 0

    while max_reactions is None or reactions < max_reactions:
        await asyncio.sleep(poll_seconds)

        changed = state.changed()
        if not changed:
            continue

        # Wait for the burst to finish, then take everything that landed.
        deadline = time.monotonic() + settle_seconds
        while time.monotonic() < deadline:
            await asyncio.sleep(min(0.25, settle_seconds))
            more = state.changed()
            if more:
                changed = sorted(set(changed) | set(more))
                deadline = time.monotonic() + settle_seconds

        prompt = (prompt_template or _default_watch_prompt()).replace("{files}", ", ".join(changed))
        await runner(prompt, changed)
        reactions += 1

        # Absorb anything the agent itself just wrote, so it cannot trigger itself.
        state.changed()

    return reactions


def _default_watch_prompt() -> str:
    return (
        "These files just changed: {files}\n\n"
        "Review the change. If something is wrong -- a bug, a broken import, a test "
        "that will now fail -- say so specifically. If it looks fine, say so in one "
        "line. Do not change anything unless asked."
    )
