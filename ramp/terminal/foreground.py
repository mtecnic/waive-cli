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
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from ramp.terminal.env import ShellState, build_script
from ramp.terminal.timing import command_kind
from ramp.util import install
from ramp.util.env import TERMINAL_EXTRA, child_env
from ramp.util.listeners import Listener, left_listening, processes_in
from ramp.util.log import get_logger
from ramp.util.proc import KILL_GRACE, release
from ramp.util.text import cut_middle

if TYPE_CHECKING:
    from ramp.sandbox.base import Sandbox
    from ramp.terminal.background import BackgroundProcess

log = get_logger(__name__)

#: How long to keep looking for a socket after the shell exits with a child alive.
LISTENER_GRACE = 1.0
DEFAULT_TIMEOUT = 120.0
MAX_OUTPUT_BYTES = 1024 * 1024

# How much we will read and throw away to let a chatty command finish. Draining is what
# stops the child deadlocking on a full pipe, but an endless producer (`yes` with no
# `head`) would drain forever -- so past this we take what we have and kill it.
# `cmd & wait` is the one backgrounding form that works: wait blocks until the child
# Programs whose exit 1 means "nothing matched" rather than "something broke".
_SEARCHERS = frozenset({"grep", "rg", "ag", "ack"})
DRAIN_CEILING = 64 * 1024 * 1024

#: How long the pipes get to drain after the shell itself has exited. The case: a
#: command backgrounds a child (`nohup … &`), the shell exits in seconds, but the child
#: inherited stdout/stderr, so EOF never comes and the read used to sit out the full
#: timeout. Half a second is enough for bytes the shell already wrote to arrive; a
#: child that exited just after its parent closes the pipes inside it and is not
#: mistaken for a survivor.
EXIT_PIPE_GRACE = 0.5


class CommandTracker(Protocol):
    """Told when a foreground command starts and stops, so it can be listed and killed
    -- or moved to the background -- while it runs. `TerminalSession` is the one
    implementation."""

    def started(self, pid: int, command: str) -> None: ...

    def finished(self, pid: int) -> None: ...

    def detach_signal(self, pid: int) -> asyncio.Future[None]: ...

    def adopt(
        self,
        process: asyncio.subprocess.Process,
        command: str,
        *,
        workdir: Path,
        output: bytes,
        sandbox: Sandbox | None,
    ) -> BackgroundProcess: ...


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
    # The shell exited but something it backgrounded still holds the output pipe. Not a
    # timeout: the exit code is real and the output is complete up to the shell's exit.
    background_child: bool = False
    # Processes this command left listening on the network, by session id. The note
    # for a background child is about the output pipe; this is about the socket.
    listeners: list[Listener] = field(default_factory=list)
    # The shell's pid, which is the session id of everything the command spawned.
    session_id: int = 0
    # Moved to the background by the user while it ran: the id `process` knows it by.
    # Not a result yet -- the command is still running, and its output goes to a log.
    detached: str = ""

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
        if self.detached:
            return True
        return (self.exit_code == 0 or self.found_nothing) and not self.timed_out

    def render(self, max_chars: int = 8000) -> str:
        """Format for the model: exit status first, then output.

        ``max_chars <= 0`` renders the output uncut, for a caller that spills what is
        too big rather than cutting it. Otherwise the whole render fits in
        ``max_chars``, the omission marker included.
        """
        parts: list[str] = []

        if self.found_nothing:
            return "no matches"

        if self.detached:
            seen = (self.stdout + self.stderr).rstrip()
            if max_chars > 0:
                seen = cut_middle(seen, max_chars // 2)
            return (
                f"The user moved this command to the background after "
                f"{self.duration_ms / 1000:.0f}s; it is still running as background process "
                f"{self.detached}. Its output goes to a log from here: read it with `process` "
                f"action='log', or use action='watch' (optionally with `until`) to be told "
                "when it prints a line you are waiting for or exits -- then carry on with "
                "something else, or end your turn. Do not run it again.\n"
                + (f"Output so far:\n{seen}" if seen else "[no output yet]")
            )

        if self.listeners:
            wide = [item for item in self.listeners if item.wide]
            parts.append(
                "This command left a process listening on the network: "
                + "; ".join(item.describe() for item in self.listeners)
                + ". "
                + (
                    "Bound to every interface, it is reachable from other machines and "
                    "serves whatever directory it was started in. "
                    if wide
                    else ""
                )
                + "Stop it with `kill <pid>` when it is no longer needed, or run servers "
                "with background=true so Waive tracks and stops them."
            )
        if self.background_child:
            parts.append(
                f"The shell exited (exit code {self.exit_code}) but a process it "
                "started in the background is still running and still holds the "
                "output pipe. The output below is complete up to the shell's exit; "
                "nothing after it was or will be captured, and if that process keeps "
                "writing to this terminal it will die when these pipes close. Redirect "
                "its output to a file, or better, run it with background=true and poll "
                "it with the `process` tool."
            )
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

        if self.truncated:
            parts.append("[output exceeded the capture limit and was cut short]")

        body = body.rstrip()
        if max_chars > 0:
            # The notes above come out of the same budget, so the result needs no
            # second cut on its way to the model.
            body = cut_middle(body, max_chars - sum(len(part) + 1 for part in parts))

        parts.append(body if body else "[no output]")
        return "\n".join(parts)


async def run_command(
    command: str,
    workdir: Path,
    *,
    timeout: float = DEFAULT_TIMEOUT,
    state: ShellState | None = None,
    #: The child's whole environment. None means the allowlist (`ramp.util.env.child_env`)
    #: plus the agent-shell extras; it is never merged over `os.environ`.
    env: dict[str, str] | None = None,
    max_output: int = MAX_OUTPUT_BYTES,
    shell: str = "/bin/bash",
    derived_timeout: bool = False,
    tracker: CommandTracker | None = None,
    sandbox: Sandbox | None = None,
    #: Where the shell-state dump is written. It must be somewhere the sandboxed
    #: shell can write -- inside a container, a host temp directory does not exist.
    state_dir: Path | None = None,
) -> CommandResult:
    """Run ``command`` and return its result, never raising for a non-zero exit.

    With ``sandbox``, the shell runs confined by it (`ramp/sandbox/`); ``workdir`` is
    then also the root whose rules apply, wherever the persisted ``cd`` has gone."""
    state = state if state is not None else ShellState()
    loop = asyncio.get_running_loop()
    started = loop.time()
    if state_dir is not None:
        state_dir.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="ramp-shell-", dir=state_dir) as tmp:
        dump_path = Path(tmp) / "env.dump"
        script = build_script(command, state, dump_path)
        run_env = env if env is not None else child_env(extra=TERMINAL_EXTRA)
        cwd = Path(state.cwd or workdir)
        argv = [shell, "-c", script]
        launch = None
        spawn_env = run_env
        if sandbox is not None:
            await sandbox.start()
            launch = sandbox.prepare(argv, workdir=workdir, cwd=cwd, env=run_env)
            argv = launch.argv
            if launch.env is not None:
                spawn_env = launch.env

        process = await asyncio.create_subprocess_exec(
            *argv,
            cwd=str(cwd),
            env=spawn_env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            stdin=asyncio.subprocess.DEVNULL,
            # THE critical flag: put the child in its own process group so killing it
            # cannot reach the agent. Omitting this made the prior implementation
            # SIGTERM itself on every timeout.
            start_new_session=True,
        )
        if sandbox is not None and launch is not None:
            sandbox.bind(launch, process.pid)
        if tracker is not None:
            tracker.started(process.pid, command)

        # Owned here, not inside the reader, so a timeout keeps what was already
        # read. They used to live in a list local to the coroutine `wait_for` cancels,
        # so the bytes were unwound with the stack and a command that did its useful
        # work in three seconds and then hung reported `[no output]`.
        out_chunks: list[bytes] = []
        err_chunks: list[bytes] = []

        timed_out = False
        background_child = False
        detached = ""
        try:
            reading = asyncio.ensure_future(
                _read_until_exit(process, max_output, out_chunks, err_chunks, sandbox)
            )
            detach = tracker.detach_signal(process.pid) if tracker is not None else None
            watched: set[asyncio.Future[Any]] = {reading}
            if detach is not None:
                watched.add(detach)
            try:
                done, _ = await asyncio.wait(
                    watched,
                    timeout=timeout,
                    return_when=asyncio.FIRST_COMPLETED,
                )
            except asyncio.CancelledError:
                # `asyncio.wait` does not cancel what it waits on (invariant 13).
                await _stop(reading)
                await _terminate(process, sandbox)
                raise
            if reading in done:
                background_child = reading.result()
            elif detach is not None and detach in done and process.returncode is not None:
                # It finished as the key was pressed: a result, not a hand-over. The
                # reader stops on its own within `EXIT_PIPE_GRACE` of the shell's exit.
                background_child = await reading
            elif tracker is not None and detach is not None and detach in done:
                # The reader is stopped first so the pipes have one owner. A read it was
                # parked in consumes nothing, so the pump picks up the next byte.
                await _stop(reading)
                detached = tracker.adopt(
                    process, command, workdir=cwd,
                    output=b"".join(out_chunks) + b"".join(err_chunks), sandbox=sandbox,
                ).id
            else:
                await _stop(reading)
                timed_out = process.returncode is None
                if timed_out:
                    await _terminate(process, sandbox)

            stdout_raw = b"".join(out_chunks)[:max_output]
            stderr_raw = b"".join(err_chunks)[:max_output]

            duration = (loop.time() - started) * 1000

            if not timed_out and not detached and dump_path.is_file():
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
            if not detached:
                # Detached, the transport is the background process's now; closing it
                # here would close the pipes the pump is reading.
                release(process)
            if tracker is not None:
                tracker.finished(process.pid)

    stdout = stdout_raw.decode("utf-8", "replace")
    stderr = stderr_raw.decode("utf-8", "replace")
    # The shell's pid is the session id of everything it spawned (start_new_session).
    # A server started with `&` may not have bound yet when the shell exits, so while
    # anything the command spawned is still alive the check is repeated briefly. A
    # command that left nothing behind costs one pass; the session's shutdown sweeps
    # every command's session id again for the ones that bound later still.
    listeners: list[Listener] = []
    if not timed_out and not detached:
        deadline = loop.time() + LISTENER_GRACE
        while True:
            listeners = left_listening({process.pid})
            if listeners or loop.time() >= deadline or not processes_in({process.pid}):
                break
            await asyncio.sleep(0.05)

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
        background_child=background_child,
        listeners=listeners,
        session_id=process.pid,
        detached=detached,
    )


async def _stop(task: asyncio.Future[bool]) -> None:
    """Cancel ``task`` and wait for it to unwind; the buffers it filled are the caller's."""
    if not task.done():
        task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


async def _read_until_exit(
    process: asyncio.subprocess.Process,
    limit: int,
    out_chunks: list[bytes],
    err_chunks: list[bytes],
    sandbox: Sandbox | None = None,
) -> bool:
    """Read both pipes, but stop shortly after the *shell* exits.

    `_read_bounded` finishes at pipe EOF, and EOF never comes when the shell handed its
    pipes to a backgrounded child -- `nohup npx vite … &` exits in three seconds and
    used to cost the whole timeout anyway, reported as a fake kill. So the read races
    the shell's own exit; when exit wins, the pipes get `EXIT_PIPE_GRACE` to drain what
    the shell already wrote, and then the read stops.

    Returns True when a background child was left holding the pipes. The orphan is
    deliberately NOT killed: backgrounding it was the command's stated intent, and
    `start_new_session` means it is in its own group, nowhere near ramp's. Closing our
    end of the pipes (`release`, in the caller's `finally`) means the child takes
    SIGPIPE on its next write to them -- `nohup` and redirected daemons, the cases that
    occur in practice, write elsewhere and are unaffected.

    A genuine foreground command never reaches the exit branch: the shell cannot exit
    while its foreground child runs, so the reader always wins and this is exactly
    `_read_bounded` -- including its `DRAIN_CEILING` self-terminate.
    """
    reader = asyncio.ensure_future(_read_bounded(process, limit, out_chunks, err_chunks, sandbox))
    # NOT `process.wait()`. asyncio resolves a subprocess's exit waiters in
    # `_call_connection_lost` -- only after every pipe has disconnected -- so `wait()`
    # blocks on exactly the EOF this race exists to stop waiting for. The transport
    # does set `returncode` the moment the child is reaped, so polling it sees the
    # exit that `wait()` cannot report. 50ms of poll latency against a race whose
    # alternative cost is the whole timeout.
    waiter = asyncio.ensure_future(_shell_exited(process))
    try:
        await asyncio.wait({reader, waiter}, return_when=asyncio.FIRST_COMPLETED)
        if reader.done():
            await reader  # propagate a reader error rather than swallowing it
            return False
        # Shell exited, pipes still open. Shield the reader: cancelling it on a grace
        # timeout is our decision, not `wait_for`'s, and the chunks live in the
        # caller's lists either way.
        try:
            await asyncio.wait_for(asyncio.shield(reader), EXIT_PIPE_GRACE)
        except TimeoutError:
            return True
        return False
    finally:
        # Both tasks cancelled AND awaited: the suite turns unraisable exceptions into
        # failures, and a pending task at loop close is exactly that.
        for task in (reader, waiter):
            if not task.done():
                task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task


async def _shell_exited(process: asyncio.subprocess.Process) -> None:
    """Return once the shell has been reaped, pipes open or not (see the caller).

    A poll, and deliberately so -- ASYNC110's advice to await an event does not apply
    because the only event asyncio offers (`process.wait()`) resolves after pipe EOF,
    which is the exact condition this function exists to not wait for.
    """
    while process.returncode is None:  # noqa: ASYNC110
        await asyncio.sleep(0.05)


async def _read_bounded(
    process: asyncio.subprocess.Process,
    limit: int,
    out_chunks: list[bytes],
    err_chunks: list[bytes],
    sandbox: Sandbox | None = None,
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
        await _terminate(process, sandbox)


async def _terminate(process: asyncio.subprocess.Process, sandbox: Sandbox | None = None) -> None:
    """Kill the child's whole process group, escalating TERM -> KILL.

    Targeting the group rather than the pid matters because a shell command routinely
    spawns children (pipelines, background jobs) that would otherwise survive. A
    sandbox whose processes a host `killpg` cannot reach (a container) is told first.
    """
    if process.returncode is not None:
        return
    if sandbox is not None:
        with contextlib.suppress(Exception):
            await sandbox.kill(process.pid)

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
