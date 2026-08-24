"""Foreground command execution (ARCH.md §7).

The critical detail is ``start_new_session=True``. Without it the child shares the
agent's process group, and killing the group on timeout kills the agent itself. The
previous implementation of this project omitted it and called
``os.killpg(os.getpgid(proc.pid), SIGTERM)`` -- so every command that timed out took
ramp down with it.

Output is bounded while streaming rather than after the fact, so a runaway command
producing gigabytes cannot exhaust memory before the cap is noticed.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import signal
import tempfile
from dataclasses import dataclass
from pathlib import Path

from ramp.terminal.env import ShellState, build_script
from ramp.terminal.timing import command_kind
from ramp.util import install
from ramp.util.log import get_logger
from ramp.util.proc import release

log = get_logger(__name__)

DEFAULT_TIMEOUT = 120.0
MAX_OUTPUT_BYTES = 1024 * 1024

# How much we will read and throw away to let a chatty command finish. Draining is what
# stops the child deadlocking on a full pipe, but an endless producer (`yes` with no
# `head`) would drain forever -- so past this we take what we have and kill it.
# `cmd & wait` is the one backgrounding form that works: wait blocks until the child
# is reaped, so the pipe closes and EOF arrives.
_WAITS = re.compile(r"(?:^|[;&|]|\s)wait(?:\s|;|$)")
# Programs whose exit 1 means "nothing matched" rather than "something broke".
_SEARCHERS = frozenset({"grep", "rg", "ag", "ack"})
DRAIN_CEILING = 64 * 1024 * 1024
# Grace between SIGTERM and SIGKILL so a process can flush and clean up.
KILL_GRACE = 3.0


@dataclass(slots=True)
class CommandResult:
    command: str
    exit_code: int
    stdout: str
    stderr: str
    duration_ms: float
    timed_out: bool = False
    truncated: bool = False
    cwd: str | None = None
    # The timeout was raised above what the caller asked for, from past runs of this
    # kind of command. Said out loud when it fires, because "timed out after 240s"
    # against a requested 30s otherwise reads as ramp ignoring the request.
    derived_timeout: bool = False

    @property
    def found_nothing(self) -> bool:
        """A search that matched nothing -- a result, not a failure.

        grep and rg exit 1 for "no matches", and ramp reported that as a tool error
        because the code was non-zero. Under `hybrid` reasoning every error buys the next
        step a full round of thinking about what went wrong, so an empty grep cost real
        time twice in one session. Narrow on purpose: exit 2 from grep is a genuine
        error, and every other program keeps the shell's contract.
        """
        return (
            self.exit_code == 1
            and not self.timed_out
            and not self.stdout.strip()
            and not self.stderr.strip()
            and command_kind(self.command) in _SEARCHERS
        )

    @property
    def ok(self) -> bool:
        return (self.exit_code == 0 or self.found_nothing) and not self.timed_out

    def render(self, max_chars: int = 8000) -> str:
        """Format for the model: exit status first, then output."""
        parts: list[str] = []

        if self.found_nothing:
            return "no matches"

        if self.timed_out:
            note = (
                " (that limit came from how long this command has taken here before, "
                "not from the timeout you passed)"
                if self.derived_timeout
                else ""
            )
            parts.append(
                f"Command timed out after {self.duration_ms / 1000:.0f}s and was "
                f"killed{note}. Anything it printed before the kill follows."
            )
        elif self.exit_code != 0:
            parts.append(f"Exit code: {self.exit_code}")
            # A shell that could not find the program is the commonest way an agent
            # meets a missing tool, and "exit 127" on its own leaves it guessing.
            if (hint := install.shell_hint(self.exit_code, self.stderr)) is not None:
                parts.append(hint)

        # stderr is always labelled, even when it is the only output: a command can
        # succeed while warning, and the model should know which stream it read.
        body = self.stdout
        if self.stderr.strip():
            prefix = f"{body.rstrip()}\n" if body.strip() else ""
            body = f"{prefix}[stderr]\n{self.stderr}"

        body = body.rstrip()
        if len(body) > max_chars:
            head = body[: max_chars // 2]
            tail = body[-max_chars // 2 :]
            omitted = len(body) - max_chars
            body = f"{head}\n\n[... {omitted} characters omitted ...]\n\n{tail}"

        if self.truncated:
            parts.append("[output exceeded the capture limit and was cut short]")

        parts.append(body if body else "[no output]")
        return "\n".join(parts)


async def run_command(
    command: str,
    workdir: Path,
    *,
    timeout: float = DEFAULT_TIMEOUT,
    state: ShellState | None = None,
    env: dict[str, str] | None = None,
    max_output: int = MAX_OUTPUT_BYTES,
    shell: str = "/bin/bash",
    derived_timeout: bool = False,
) -> CommandResult:
    """Run ``command`` and return its result, never raising for a non-zero exit."""
    state = state if state is not None else ShellState()
    loop = asyncio.get_running_loop()
    started = loop.time()

    with tempfile.TemporaryDirectory(prefix="ramp-shell-") as tmp:
        dump_path = Path(tmp) / "env.dump"
        script = build_script(command, state, dump_path)

        process = await asyncio.create_subprocess_exec(
            shell,
            "-c",
            script,
            cwd=str(state.cwd or workdir),
            env={**os.environ, **(env or {})},
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            stdin=asyncio.subprocess.DEVNULL,
            # THE critical flag: put the child in its own process group so killing it
            # cannot reach the agent. Omitting this made the prior implementation
            # SIGTERM itself on every timeout.
            start_new_session=True,
        )

        # Owned here, not inside the reader, so a timeout keeps what was already
        # read. They used to live in a list local to the coroutine `wait_for` cancels,
        # so the bytes were unwound with the stack and a command that did its useful
        # work in three seconds and then hung reported `[no output]`.
        out_chunks: list[bytes] = []
        err_chunks: list[bytes] = []

        timed_out = False
        try:
            try:
                await asyncio.wait_for(
                    _read_bounded(process, max_output, out_chunks, err_chunks),
                    timeout=timeout,
                )
            except TimeoutError:
                timed_out = True
                await _terminate(process)
            except asyncio.CancelledError:
                await _terminate(process)
                raise

            stdout_raw = b"".join(out_chunks)[:max_output]
            stderr_raw = b"".join(err_chunks)[:max_output]

            duration = (loop.time() - started) * 1000

            if not timed_out and dump_path.is_file():
                with contextlib.suppress(OSError):
                    state.update_from_dump(
                        dump_path.read_text(encoding="utf-8", errors="replace"), workdir
                    )
        finally:
            # In a `finally`, per invariant 10 -- and this is the site the invariant was
            # written for. It was a bare statement below the `with`, so the `raise` in
            # the cancellation handler jumped straight past it: a ctrl-c during any
            # `terminal` call left the transport open, and the loop then printed
            # `RuntimeError: Event loop is closed` with a traceback after the program
            # had finished.
            release(process)

    stdout = stdout_raw.decode("utf-8", "replace")
    stderr = stderr_raw.decode("utf-8", "replace")

    return CommandResult(
        command=command,
        exit_code=process.returncode if process.returncode is not None else -1,
        stdout=stdout,
        stderr=stderr,
        duration_ms=duration,
        timed_out=timed_out,
        truncated=len(stdout_raw) >= max_output or len(stderr_raw) >= max_output,
        cwd=state.cwd,
        derived_timeout=derived_timeout,
    )


async def _read_bounded(
    process: asyncio.subprocess.Process,
    limit: int,
    out_chunks: list[bytes],
    err_chunks: list[bytes],
) -> None:
    """Read both pipes concurrently into the caller's buffers, each bounded by ``limit``.

    The buffers belong to the caller so that cancelling this coroutine -- which is what
    a timeout does -- leaves the bytes read so far intact.
    """

    async def drain(stream: asyncio.StreamReader | None, chunks: list[bytes]) -> None:
        if stream is None:
            return
        kept = 0
        seen = 0
        while True:
            chunk = await stream.read(65536)
            if not chunk:
                break
            seen += len(chunk)
            if kept < limit:
                chunks.append(chunk)
                kept += len(chunk)
            # Keep reading past the limit, discarding. Stopping here instead deadlocks:
            # the child blocks writing into a pipe nobody is draining, so it can never
            # exit, and `process.wait()` below waits for it until the timeout. It only
            # looked fine because ~128KB fits in the pipe buffer plus asyncio's
            # read-ahead -- past that, `max_output` hung on exactly the large output it
            # exists to bound.
            if seen >= DRAIN_CEILING:
                break

    await asyncio.gather(
        drain(process.stdout, out_chunks), drain(process.stderr, err_chunks)
    )
    if not process.stdout or process.stdout.at_eof():
        await process.wait()
    else:
        # We stopped at the ceiling rather than at EOF, so the child is still producing
        # and would block forever. We have what we were asked for.
        await _terminate(process)


async def _terminate(process: asyncio.subprocess.Process) -> None:
    """Kill the child's whole process group, escalating TERM -> KILL.

    Targeting the group rather than the pid matters because a shell command routinely
    spawns children (pipelines, background jobs) that would otherwise survive.
    """
    if process.returncode is not None:
        return

    try:
        group = os.getpgid(process.pid)
    except (ProcessLookupError, PermissionError):
        group = None

    try:
        if group is not None:
            os.killpg(group, signal.SIGTERM)
        else:
            process.terminate()
    except (ProcessLookupError, PermissionError):
        return

    try:
        await asyncio.wait_for(process.wait(), timeout=KILL_GRACE)
        return
    except TimeoutError:
        pass

    with contextlib.suppress(ProcessLookupError, PermissionError):
        if group is not None:
            os.killpg(group, signal.SIGKILL)
        else:
            process.kill()

    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(process.wait(), timeout=KILL_GRACE)


def backgrounds_a_job(command: str) -> bool:
    """Whether ``command`` sends something into the background with a shell ``&``.

    It cannot work here and the failure is silent and slow. `_read_bounded` waits for
    **EOF on the pipe**, not for the process to exit; a backgrounded grandchild inherits
    the write end, so EOF never arrives and the call burns its entire timeout before
    returning what little it has. Observed live: `nohup npx vite … & sleep 3; tail -5`
    finished its real work in three seconds and reported a 30-second timeout.

    `&&`, `2>&1` and `>&2` are not job control and must not trip this, and neither
    does `cmd & wait` -- `wait` blocks until the child is gone, so the pipe does close
    and the command behaves. Refusing that one would be a false alarm.
    """
    quote: str | None = None
    index = 0
    while index < len(command):
        char = command[index]
        if quote is not None:
            if char == "\\" and quote == '"':
                index += 2
                continue
            if char == quote:
                quote = None
            index += 1
            continue
        if char in "\"'":
            quote = char
            index += 1
            continue
        if char == "\\":
            index += 2
            continue
        if char == "&":
            if command[index + 1 : index + 2] == "&":
                index += 2  # logical AND
                continue
            previous = command[:index].rstrip()
            if previous.endswith(">"):
                index += 1  # a redirection such as 2>&1
                continue
            return not _WAITS.search(command[index:])
        index += 1
    return False
