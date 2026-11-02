"""One long-lived docker or podman container per runtime; each command an `exec`.

Opt-in (`sandbox.backend: container`), never chosen by `auto`: the container's
toolchain is the image's, not the user's, and that is a choice to make on purpose.

Shape:

- Started on the first command, with the workspace, the scratch and terminal-state
  roots and `sandbox.writable` bind-mounted at their host paths -- so every path the
  model sees, the transcript shows and ramp's tools read is the same string inside
  and out. Writer worktrees live in the workspace's `.git`, so they come along.
- `--cap-drop ALL`, `no-new-privileges`, the host user's uid:gid, and nothing of the
  host's home but what is mounted. The network is the runtime's default (open).
- Each command is `exec`'d through `setsid`, which writes its process-group id to a
  pidfile in the mounted state root. Killing a `docker exec` client leaves the
  process inside running, so `kill` signals that group inside the container.
- A remote daemon (`DOCKER_HOST`, `CONTAINER_HOST`) works when it sees the same
  filesystem at the same paths; files are not copied anywhere.

What degrades, and is reported in the command's metadata rather than hidden: listener
and orphan detection read the host's `/proc`, and a PTY command gets a pipe, not a
terminal, inside the container.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from ramp.sandbox.base import Launch
from ramp.sandbox.policy import SandboxPolicy
from ramp.util.log import get_logger
from ramp.util.proc import KILL_GRACE, release

log = get_logger(__name__)

#: Host-specific variables that would mislead a process inside the image.
HOST_ONLY: frozenset[str] = frozenset({
    "PATH", "HOME", "TMPDIR", "TMP", "TEMP", "VIRTUAL_ENV", "PWD", "OLDPWD", "SHELL",
    "SSH_AUTH_SOCK", "XDG_RUNTIME_DIR", "DISPLAY", "DBUS_SESSION_BUS_ADDRESS",
    "CARGO_HOME", "RUSTUP_HOME", "GOPATH", "NVM_DIR", "PYENV_ROOT", "CONDA_PREFIX",
})
HOST_ONLY_PREFIXES: tuple[str, ...] = ("XDG_", "NVM_", "HOMEBREW_", "PYENV_", "CONDA_")
#: Runs as the exec'd command: becomes a session and process-group leader, records
#: its id where the host can read it, then becomes the real command.
WRAPPER = 'echo $$ > "$1"; shift; exec "$@"'
START_TIMEOUT = 120.0


class ContainerError(RuntimeError):
    pass


def runtime_binary(choice: str) -> str | None:
    if choice in ("docker", "podman"):
        return shutil.which(choice)
    return shutil.which("docker") or shutil.which("podman")


@dataclass(slots=True)
class ContainerSandbox:
    policy: SandboxPolicy
    image: str
    binary: str
    workspace: Path
    state_root: Path
    args: list[str] = field(default_factory=list)
    name: str = "container"
    container: str = field(default_factory=lambda: f"ramp-{uuid.uuid4().hex[:12]}")
    _started: bool = False
    _lock: asyncio.Lock | None = None
    _tokens: dict[int, str] = field(default_factory=dict)

    @property
    def pid_dir(self) -> Path:
        return self.state_root / "sandbox-pids"

    # -- lifecycle ---------------------------------------------------------------------

    def run_argv(self) -> list[str]:
        mounts = self.policy.mounts(self.workspace)
        home = self.state_root / "container-home"
        volumes: list[str] = []
        seen: set[str] = set()
        for path in (str(self.workspace.resolve()), *(str(Path(r).resolve()) for r in self.policy.roots), *self.policy.extra):
            path = os.path.realpath(os.path.expanduser(path))
            if path in seen or not os.path.exists(path):
                continue
            seen.add(path)
            volumes += ["-v", f"{path}:{path}"]
        for path in mounts.hidden_files:
            if path.startswith(tuple(seen)):
                volumes += ["-v", f"/dev/null:{path}:ro"]
        for path in mounts.readonly:
            if path.startswith(tuple(seen)):
                volumes += ["-v", f"{path}:{path}:ro"]
        user = f"{os.getuid()}:{os.getgid()}" if hasattr(os, "getuid") else None
        return [
            self.binary, "run", "-d", "--rm", "--name", self.container,
            "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            *(["--user", user] if user else []),
            "-e", f"HOME={home}", "-w", str(self.workspace.resolve()),
            *volumes, *self.args, self.image, "sleep", "infinity",
        ]

    async def start(self) -> None:
        if self._started:
            return
        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:
            if self._started:
                return
            self.pid_dir.mkdir(parents=True, exist_ok=True)
            (self.state_root / "container-home").mkdir(parents=True, exist_ok=True)
            code, output = await _run(self.run_argv(), timeout=START_TIMEOUT)
            if code != 0:
                raise ContainerError(
                    f"could not start the sandbox container from {self.image}: {output.strip()[:300]}"
                )
            self._started = True
            log.info("sandbox container %s started from %s", self.container, self.image)

    async def close(self) -> None:
        if not self._started:
            return
        self._started = False
        with contextlib.suppress(Exception):
            await _run([self.binary, "rm", "-f", self.container], timeout=30.0)

    # -- commands ----------------------------------------------------------------------

    def prepare(self, argv: list[str], *, workdir: Path, cwd: Path, env: dict[str, str]) -> Launch:
        token = uuid.uuid4().hex
        pidfile = self.pid_dir / f"{token}.pid"
        flags: list[str] = []
        for key, value in sorted(env.items()):
            if key in HOST_ONLY or key.startswith(HOST_ONLY_PREFIXES):
                continue
            flags += ["-e", f"{key}={value}"]
        where = os.path.realpath(cwd) if os.path.isdir(cwd) else os.path.realpath(workdir)
        return Launch(
            [
                self.binary, "exec", "-i", "-w", where, *flags, self.container,
                "setsid", "-w", "bash", "-c", WRAPPER, "ramp-sandbox", str(pidfile), *argv,
            ],
            token=token,
            # The client's environment is ramp's own: it reaches the daemon. What the
            # command inside sees is only the `-e` flags above.
            env=dict(os.environ),
        )

    def bind(self, launch: Launch, pid: int) -> None:
        if launch.token is not None:
            self._tokens[pid] = launch.token

    async def kill(self, pid: int, *, force: bool = False) -> None:
        token = self._tokens.pop(pid, None)
        if token is None or not self._started:
            return
        pidfile = self.pid_dir / f"{token}.pid"
        try:
            group = int(pidfile.read_text().strip())
        except (OSError, ValueError):
            return
        signals = ["KILL"] if force else ["TERM", "KILL"]
        for index, sig in enumerate(signals):
            await _run([self.binary, "exec", self.container, "kill", f"-{sig}", "--", f"-{group}"], timeout=15.0)
            if index + 1 < len(signals):
                await asyncio.sleep(KILL_GRACE)
                code, _ = await _run([self.binary, "exec", self.container, "kill", "-0", "--", f"-{group}"], timeout=15.0)
                if code != 0:
                    break
        with contextlib.suppress(OSError):
            pidfile.unlink()

    def describe(self) -> str:
        return f"container ({os.path.basename(self.binary)}, image {self.image}): the workspace and scratch mounted at their own paths; nothing else of the host; network open"


async def _run(argv: list[str], *, timeout: float) -> tuple[int, str]:
    try:
        process = await asyncio.create_subprocess_exec(
            *argv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
            stdin=asyncio.subprocess.DEVNULL,
        )
    except OSError as exc:
        return 127, str(exc)
    try:
        out, _ = await asyncio.wait_for(process.communicate(), timeout=timeout)
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            process.kill()
        await process.wait()
        return 124, f"timed out after {timeout:.0f}s"
    finally:
        release(process)
    return process.returncode or 0, out.decode("utf-8", "replace")


__all__ = ["ContainerError", "ContainerSandbox", "runtime_binary"]
