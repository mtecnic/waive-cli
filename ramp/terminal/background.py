"""Background process lifecycle (ARCH.md §7).

Long-running commands -- dev servers, watchers, test runners -- must not block the
turn. They are spawned detached, their output tails to a file, and the agent polls,
reads the log, writes to stdin, or kills them.

Like the foreground path, every process gets its own session so a kill reaches the
whole tree and never the agent.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import signal
import time
import uuid
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING

from ramp.error.types import ToolError, ToolErrorKind
from ramp.util.env import TERMINAL_EXTRA, child_env
from ramp.util.log import get_logger
from ramp.util.proc import release

if TYPE_CHECKING:
    from ramp.sandbox.base import Sandbox

log = get_logger(__name__)


#: How often `wait_for_output` re-reads the log. Short enough that a server's ready
#: line is noticed as it lands; the cost is one stat and a read of what is new.
WAIT_POLL = 0.1


class ProcessState(StrEnum):
    RUNNING = "running"
    EXITED = "exited"
    KILLED = "killed"


@dataclass(slots=True)
class BackgroundProcess:
    id: str
    command: str
    pid: int
    log_path: Path
    started_at: float
    process: asyncio.subprocess.Process
    state: ProcessState = ProcessState.RUNNING
    exit_code: int | None = None
    #: Where and with what it was started, so it can be started again as it was.
    workdir: Path | None = None
    env: dict[str, str] | None = None
    #: The sandbox it runs in, so a kill reaches it there and a restart stays inside.
    sandbox: Sandbox | None = None
    #: For a command moved here from the foreground (`ProcessManager.adopt`): the task
    #: still reading its pipes into the log. A spawned process writes to the log itself.
    pump: asyncio.Task[None] | None = None

    @property
    def uptime_seconds(self) -> float:
        return time.monotonic() - self.started_at

    def poll(self) -> ProcessState:
        if self.state is not ProcessState.RUNNING:
            return self.state
        if self.process.returncode is not None:
            self.exit_code = self.process.returncode
            self.state = ProcessState.EXITED
        return self.state

    def read_since(self, offset: int) -> tuple[str, int]:
        """The log written since byte ``offset``, and the offset to ask from next.

        For following a log live: reading the whole file every second to show its tail
        costs as much as the file has grown, forever.
        """
        try:
            with self.log_path.open("rb") as handle:
                handle.seek(offset)
                chunk = handle.read()
        except OSError:
            return "", offset
        return chunk.decode("utf-8", "replace"), offset + len(chunk)

    def read_log(self, lines: int = 200, from_start: bool = False) -> str:
        if not self.log_path.is_file():
            return "[no output yet]"
        try:
            content = self.log_path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            return f"[could not read log: {exc}]"

        if not content:
            return "[no output yet]"

        split = content.splitlines()
        if len(split) <= lines:
            return content
        chosen = split[:lines] if from_start else split[-lines:]
        marker = (
            f"[showing first {lines} of {len(split)} lines]"
            if from_start
            else f"[showing last {lines} of {len(split)} lines]"
        )
        return f"{marker}\n" + "\n".join(chosen)

    async def write(self, data: str, newline: bool = True) -> None:
        if self.process.stdin is None or self.poll() is not ProcessState.RUNNING:
            raise ToolError(
                ToolErrorKind.EXECUTION_ERROR,
                f"process {self.id} is not accepting input (state: {self.state.value})",
            )
        payload = data + ("\n" if newline else "")
        self.process.stdin.write(payload.encode())
        with contextlib.suppress(ConnectionResetError, BrokenPipeError):
            await self.process.stdin.drain()

    async def close_stdin(self) -> None:
        if self.process.stdin is not None:
            with contextlib.suppress(Exception):
                self.process.stdin.close()

    async def wait(self, timeout: float | None = 30.0) -> ProcessState:
        try:
            await asyncio.wait_for(self.process.wait(), timeout=timeout)
        except TimeoutError:
            return ProcessState.RUNNING
        return self.poll()

    async def wait_for_output(
        self, pattern: re.Pattern[str], timeout: float = 30.0
    ) -> tuple[str | None, ProcessState]:
        """Wait until a log line written from now on matches ``pattern``, the process
        exits, or ``timeout`` passes. Returns the matching line, or None.

        Exists because "start the server, then use it" was being done by guessing: 21
        terminal calls in the store slept a fixed number of seconds and then curled,
        which is too long on an idle box and too short on a busy one. Output already in
        the log does not count -- a "ready" from an earlier run of the same command is
        exactly the false positive to avoid.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        offset = self.log_path.stat().st_size if self.log_path.is_file() else 0
        pending = ""
        while True:
            if self.log_path.is_file():
                with self.log_path.open("rb") as handle:
                    handle.seek(offset)
                    chunk = handle.read()
                offset += len(chunk)
                pending += chunk.decode("utf-8", "replace")
                *complete, pending = pending.split("\n")
                for line in [*complete, pending]:
                    if pattern.search(line):
                        return line.strip(), self.poll()
            if self.poll() is not ProcessState.RUNNING or loop.time() >= deadline:
                return None, self.state
            await asyncio.sleep(WAIT_POLL)

    async def kill(self) -> None:
        if self.poll() is not ProcessState.RUNNING:
            return
        if self.sandbox is not None:
            with contextlib.suppress(Exception):
                await self.sandbox.kill(self.pid)

        try:
            group = os.getpgid(self.pid)
        except (ProcessLookupError, PermissionError):
            group = None

        with contextlib.suppress(ProcessLookupError, PermissionError):
            if group is not None:
                os.killpg(group, signal.SIGTERM)
            else:
                self.process.terminate()

        try:
            await asyncio.wait_for(self.process.wait(), timeout=3.0)
        except TimeoutError:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                if group is not None:
                    os.killpg(group, signal.SIGKILL)
                else:
                    self.process.kill()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self.process.wait(), timeout=3.0)

        self.state = ProcessState.KILLED
        self.exit_code = self.process.returncode

    async def release(self) -> None:
        """Close the underlying transport once the process has exited."""
        if self.pump is not None and not self.pump.done():
            self.pump.cancel()
        if self.pump is not None:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self.pump
        release(self.process)

    def describe(self) -> str:
        status = self.poll().value
        if self.exit_code is not None:
            status += f" (exit {self.exit_code})"
        return f"{self.id}  {status}  {self.uptime_seconds:.0f}s  {self.command[:60]}"


class ProcessManager:
    """Owns the background processes belonging to one session."""

    def __init__(self, log_dir: Path) -> None:
        self.log_dir = log_dir
        self._processes: dict[str, BackgroundProcess] = {}

    @property
    def processes(self) -> list[BackgroundProcess]:
        return list(self._processes.values())

    def get(self, process_id: str) -> BackgroundProcess | None:
        return self._processes.get(process_id)

    async def spawn(
        self,
        command: str,
        workdir: Path,
        *,
        env: dict[str, str] | None = None,
        shell: str = "/bin/bash",
        sandbox: Sandbox | None = None,
    ) -> BackgroundProcess:
        self.log_dir.mkdir(parents=True, exist_ok=True)
        process_id = uuid.uuid4().hex[:8]
        log_path = self.log_dir / f"{process_id}.log"
        run_env = env if env is not None else child_env(extra=TERMINAL_EXTRA)
        argv = [shell, "-c", command]
        launch = None
        spawn_env = run_env
        if sandbox is not None:
            await sandbox.start()
            launch = sandbox.prepare(argv, workdir=workdir, cwd=workdir, env=run_env)
            argv = launch.argv
            if launch.env is not None:
                spawn_env = launch.env

        handle = log_path.open("wb")
        try:
            process = await asyncio.create_subprocess_exec(
                *argv,
                cwd=str(workdir),
                env=spawn_env,
                stdout=handle,
                stderr=asyncio.subprocess.STDOUT,
                stdin=asyncio.subprocess.PIPE,
                start_new_session=True,  # never share the agent's process group
            )
        finally:
            handle.close()

        background = BackgroundProcess(
            id=process_id,
            command=command,
            pid=process.pid,
            log_path=log_path,
            started_at=time.monotonic(),
            process=process,
            workdir=workdir,
            env=env,
            sandbox=sandbox,
        )
        if sandbox is not None and launch is not None:
            sandbox.bind(launch, process.pid)
        self._processes[process_id] = background
        log.info("spawned background process %s (pid %d): %s", process_id, process.pid, command)
        return background

    def adopt(
        self,
        process: asyncio.subprocess.Process,
        command: str,
        *,
        workdir: Path,
        output: bytes = b"",
        sandbox: Sandbox | None = None,
        started_at: float | None = None,
    ) -> BackgroundProcess:
        """Take over a foreground command that is still running, instead of killing it.

        The user asked for it (`TerminalSession.detach_running`): the command turned
        out to be long -- a training run, a build over ssh -- and the turn was parked on
        it. Its pipes are still open, so a pump keeps reading them into the log; without
        one the child blocks on its next write to a full pipe. ``output`` is what the
        foreground reader had already captured, so the log starts where it left off.
        """
        self.log_dir.mkdir(parents=True, exist_ok=True)
        process_id = uuid.uuid4().hex[:8]
        log_path = self.log_dir / f"{process_id}.log"
        log_path.write_bytes(output)
        background = BackgroundProcess(
            id=process_id,
            command=command,
            pid=process.pid,
            log_path=log_path,
            started_at=started_at if started_at is not None else time.monotonic(),
            process=process,
            workdir=workdir,
            sandbox=sandbox,
            pump=asyncio.create_task(_pump(process, log_path), name=f"pump-{process_id}"),
        )
        self._processes[process_id] = background
        log.info("moved foreground command to background %s (pid %d): %s",
                 process_id, process.pid, command)
        return background

    async def restart(self, process_id: str) -> BackgroundProcess | None:
        """Stop a background process and start its command again, where it started.

        The replacement gets a new id and a new log: the old log is what the user is
        restarting to get away from, and it stays on disk under the old id.
        """
        old = self._processes.pop(process_id, None)
        if old is None:
            return None
        with contextlib.suppress(Exception):
            await old.close_stdin()
            await old.kill()
            await old.release()
        return await self.spawn(
            old.command, old.workdir or Path.cwd(), env=old.env, sandbox=old.sandbox
        )

    async def kill_all(self) -> None:
        """Kill everything this session started, and release its transports.

        Closing stdin and the transport matters: a subprocess transport garbage
        collected after the event loop shuts down raises "Event loop is closed" from
        a destructor, which is noisy and can mask real errors.
        """
        for process in list(self._processes.values()):
            with contextlib.suppress(Exception):
                await process.close_stdin()
                await process.kill()
                await process.release()
        self._processes.clear()


async def _pump(process: asyncio.subprocess.Process, log_path: Path) -> None:
    """Copy an adopted process's stdout and stderr into its log until both close."""
    with log_path.open("ab") as handle:

        async def copy(stream: asyncio.StreamReader | None) -> None:
            if stream is None:
                return
            while chunk := await stream.read(65536):
                handle.write(chunk)
                handle.flush()

        await asyncio.gather(copy(process.stdout), copy(process.stderr))
    await process.wait()
