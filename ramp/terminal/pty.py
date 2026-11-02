"""PTY-backed execution (ARCH.md §7).

Some programs behave differently, or refuse to run, without a terminal: REPLs, pagers,
anything calling `isatty()`, and tools that ask for confirmation. A pipe is not enough
for those.

The shell-state persistence in ``env.py`` deliberately does NOT need this -- that was
the point of the dump/replay design. A PTY is only for programs that genuinely require
one, and it is more expensive and harder to bound, so it is opt-in.
"""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import os
import pty
import signal
import struct
import termios
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from ramp.terminal.foreground import CommandTracker
from ramp.util.env import TERMINAL_EXTRA, child_env
from ramp.util.log import get_logger
from ramp.util.proc import release

if TYPE_CHECKING:
    from ramp.sandbox.base import Sandbox

log = get_logger(__name__)

DEFAULT_ROWS = 40
DEFAULT_COLS = 120
READ_CHUNK = 65536


@dataclass(slots=True)
class PtyResult:
    output: str
    exit_code: int
    timed_out: bool = False
    truncated: bool = False
    pid: int = 0

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and not self.timed_out


async def run_in_pty(
    command: str,
    workdir: Path,
    *,
    timeout: float = 120.0,
    max_output: int = 1024 * 1024,
    rows: int = DEFAULT_ROWS,
    cols: int = DEFAULT_COLS,
    env: dict[str, str] | None = None,
    shell: str = "/bin/bash",
    tracker: CommandTracker | None = None,
    sandbox: Sandbox | None = None,
) -> PtyResult:
    """Run ``command`` attached to a pseudo-terminal.

    Output is the combined stream: a PTY has one, by definition -- stdout and stderr
    are interleaved exactly as a user would see them.
    """
    run_env = {
        **(env if env is not None else child_env(extra=TERMINAL_EXTRA)),
        "TERM": "xterm-256color",
    }
    argv = [shell, "-c", command]
    launch = None
    spawn_env = run_env
    if sandbox is not None:
        await sandbox.start()
        launch = sandbox.prepare(argv, workdir=workdir, cwd=workdir, env=run_env)
        argv = launch.argv
        if launch.env is not None:
            spawn_env = launch.env
    primary, secondary = pty.openpty()
    _set_window_size(primary, rows, cols)

    try:
        process = await asyncio.create_subprocess_exec(
            *argv,
            cwd=str(workdir),
            env=spawn_env,
            stdin=secondary,
            stdout=secondary,
            stderr=secondary,
            start_new_session=True,  # its own session, so a kill cannot reach the agent
        )
    except OSError as exc:
        os.close(primary)
        os.close(secondary)
        return PtyResult(output=f"could not start: {exc}", exit_code=-1)
    except BaseException:
        # Anything else -- a cancellation delivered during the spawn -- leaked both
        # descriptors, since only OSError was handled.
        os.close(primary)
        os.close(secondary)
        raise

    # The child owns its end now; holding it open would stop us seeing EOF.
    os.close(secondary)
    if sandbox is not None and launch is not None:
        sandbox.bind(launch, process.pid)
    if tracker is not None:
        tracker.started(process.pid, command)

    collected = bytearray()
    timed_out = False

    try:
        try:
            await asyncio.wait_for(
                _drain(primary, collected, max_output), timeout=timeout
            )
        except TimeoutError:
            timed_out = True
            await _terminate(process, sandbox)
        except asyncio.CancelledError:
            # Only TimeoutError was handled here, so a cancelled PTY call closed the
            # primary descriptor in the `finally` and re-raised without ever killing the
            # child -- leaving it alive with its terminal gone, and its transport
            # unreleased because `release` sat below the re-raise.
            await _terminate(process, sandbox)
            raise
        finally:
            with contextlib.suppress(OSError):
                os.close(primary)

        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(process.wait(), timeout=5.0)
    finally:
        release(process)
        if tracker is not None:
            tracker.finished(process.pid)

    return PtyResult(
        output=collected.decode("utf-8", "replace"),
        exit_code=process.returncode if process.returncode is not None else -1,
        timed_out=timed_out,
        pid=process.pid,
        truncated=len(collected) >= max_output,
    )


async def _drain(fd: int, into: bytearray, limit: int) -> None:
    """Read the PTY until EOF, without blocking the event loop."""
    loop = asyncio.get_running_loop()
    os.set_blocking(fd, False)

    finished = loop.create_future()

    def on_readable() -> None:
        try:
            chunk = os.read(fd, READ_CHUNK)
        except BlockingIOError:
            return
        except OSError:
            # The child closed its end: normal termination for a PTY.
            chunk = b""

        if not chunk:
            loop.remove_reader(fd)
            if not finished.done():
                finished.set_result(None)
            return

        into.extend(chunk)
        if len(into) >= limit:
            loop.remove_reader(fd)
            if not finished.done():
                finished.set_result(None)

    loop.add_reader(fd, on_readable)
    try:
        await finished
    finally:
        with contextlib.suppress(Exception):
            loop.remove_reader(fd)


def _set_window_size(fd: int, rows: int, cols: int) -> None:
    """Tell the child how wide the terminal is, so it wraps sensibly."""
    with contextlib.suppress(OSError):
        fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))


async def _terminate(process: asyncio.subprocess.Process, sandbox: Sandbox | None = None) -> None:
    if process.returncode is not None:
        return
    if sandbox is not None:
        with contextlib.suppress(Exception):
            await sandbox.kill(process.pid)
    try:
        group = os.getpgid(process.pid)
    except (ProcessLookupError, PermissionError):
        group = None

    with contextlib.suppress(ProcessLookupError, PermissionError):
        if group is not None:
            os.killpg(group, signal.SIGTERM)
        else:
            process.terminate()

    try:
        await asyncio.wait_for(process.wait(), timeout=3.0)
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            if group is not None:
                os.killpg(group, signal.SIGKILL)
            else:
                process.kill()
