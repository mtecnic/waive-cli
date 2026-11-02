"""bubblewrap: the filesystem read-only, the policy's writable paths bound back in,
secrets masked. The same mechanism Claude Code's Linux sandbox uses.

Deliberately absent flags, each of which broke something the terminal relies on:

- `--unshare-pid`: the model's `kill <pid>` and `echo $!` would name pids that do not
  exist outside, and a later command could not see an earlier background process.
- `--unshare-net`: a background server would be unreachable from the next command,
  and listener detection reads the host's `/proc/net`.
- `--new-session`: listener and orphan detection find a command's processes by session
  id -- the spawned pid's, which `start_new_session` makes bwrap's own.
"""

from __future__ import annotations

import functools
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from ramp.sandbox.base import HostProcesses, Launch
from ramp.sandbox.policy import SandboxPolicy

PROBE_TIMEOUT = 10.0


@dataclass(slots=True)
class Bubblewrap(HostProcesses):
    policy: SandboxPolicy
    binary: str = "bwrap"
    name: str = "bwrap"

    def prepare(self, argv: list[str], *, workdir: Path, cwd: Path, env: dict[str, str]) -> Launch:
        mounts = self.policy.mounts(workdir, env=env)
        args = [self.binary, "--die-with-parent", "--ro-bind", "/", "/", "--dev", "/dev"]
        for path in mounts.writable:
            args += ["--bind", path, path]
        for path in mounts.hidden_dirs:
            args += ["--tmpfs", path]
        for path in mounts.hidden_files:
            args += ["--ro-bind", "/dev/null", path]
        for path in mounts.readonly:
            args += ["--ro-bind", path, path]
        chdir = os.path.realpath(cwd) if os.path.isdir(cwd) else os.path.realpath(workdir)
        args += ["--chdir", chdir, "--", *argv]
        return Launch(args)

    def describe(self) -> str:
        return f"bwrap ({shutil.which(self.binary) or self.binary}): writes confined to the workspace, scratch, temp and tool caches; secrets hidden; network open"


@functools.lru_cache(maxsize=4)
def probe(binary: str = "bwrap") -> str | None:
    """None when bwrap can confine a command here, else why not. Run once: bwrap
    needs unprivileged user namespaces, which some kernels and containers disable."""
    path = shutil.which(binary)
    if path is None:
        return "bubblewrap is not installed"
    try:
        done = subprocess.run(
            [path, "--die-with-parent", "--ro-bind", "/", "/", "--dev", "/dev", "true"],
            capture_output=True, text=True, timeout=PROBE_TIMEOUT, check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return f"bubblewrap could not start: {exc}"
    if done.returncode != 0:
        reason = (done.stderr or done.stdout).strip().splitlines()
        return f"bubblewrap cannot create a sandbox here: {reason[0] if reason else f'exit {done.returncode}'}"
    return None


__all__ = ["Bubblewrap", "probe"]
