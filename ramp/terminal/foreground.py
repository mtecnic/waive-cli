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
import signal
import tempfile
from dataclasses import dataclass
from pathlib import Path

from ramp.terminal.env import ShellState, build_script
from ramp.util.log import get_logger
from ramp.util.proc import release

log = get_logger(__name__)

DEFAULT_TIMEOUT = 120.0
MAX_OUTPUT_BYTES = 1024 * 1024

# How much we will read and throw away to let a chatty command finish. Draining is what
# stops the child deadlocking on a full pipe, but an endless producer (`yes` with no
# `head`) would drain forever -- so past this we take what we have and kill it.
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

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and not self.timed_out

    def render(self, max_chars: int = 8000) -> str:
        """Format for the model: exit status first, then output."""
        parts: list[str] = []

        if self.timed_out:
            parts.append(f"Command timed out after {self.duration_ms / 1000:.0f}s and was killed.")
        elif self.exit_code != 0:
            parts.append(f"Exit code: {self.exit_code}")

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

        timed_out = False
        try:
            stdout_raw, stderr_raw = await asyncio.wait_for(
                _read_bounded(process, max_output), timeout=timeout
            )
        except TimeoutError:
            timed_out = True
            await _terminate(process)
            stdout_raw, stderr_raw = b"", b""
        except asyncio.CancelledError:
            await _terminate(process)
            raise

        duration = (loop.time() - started) * 1000

        if not timed_out and dump_path.is_file():
            with contextlib.suppress(OSError):
                state.update_from_dump(
                    dump_path.read_text(encoding="utf-8", errors="replace"), workdir
                )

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
    )


async def _read_bounded(
    process: asyncio.subprocess.Process, limit: int
) -> tuple[bytes, bytes]:
    """Read both pipes concurrently, stopping each at ``limit`` bytes."""

    async def drain(stream: asyncio.StreamReader | None) -> bytes:
        if stream is None:
            return b""
        chunks: list[bytes] = []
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
        return b"".join(chunks)[:limit]

    stdout, stderr = await asyncio.gather(drain(process.stdout), drain(process.stderr))
    if not process.stdout or process.stdout.at_eof():
        await process.wait()
    else:
        # We stopped at the ceiling rather than at EOF, so the child is still producing
        # and would block forever. We have what we were asked for.
        await _terminate(process)
    return stdout, stderr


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


