"""macOS `sandbox-exec`: the same policy as an SBPL profile.

SBPL applies the last matching rule, so the profile is written in the policy's order:
allow everything, deny writes, allow the writable paths, deny the hidden ones, deny
writes to the read-only ones. Paths are realpaths because Seatbelt matches on them:
`/tmp` is `/private/tmp` and `$TMPDIR` is under `/private/var/folders`.
"""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass
from pathlib import Path

from ramp.sandbox.base import HostProcesses, Launch
from ramp.sandbox.policy import Mounts, SandboxPolicy


def _quote(path: str) -> str:
    return '"' + path.replace("\\", "\\\\").replace('"', '\\"') + '"'


def profile(mounts: Mounts) -> str:
    def real(p: str) -> str:
        return _quote(os.path.realpath(p))

    lines = ["(version 1)", "(allow default)", "(deny file-write*)"]
    writable = [*mounts.writable, "/dev"]
    lines.append("(allow file-write* " + " ".join(f"(subpath {real(p)})" for p in writable) + ")")
    if mounts.hidden_dirs or mounts.hidden_files:
        hidden = [f"(subpath {real(p)})" for p in mounts.hidden_dirs]
        hidden += [f"(literal {real(p)})" for p in mounts.hidden_files]
        lines.append("(deny file-read* file-write* " + " ".join(hidden) + ")")
    if mounts.readonly:
        lines.append("(deny file-write* " + " ".join(f"(subpath {real(p)})" for p in mounts.readonly) + ")")
    return "\n".join(lines) + "\n"


@dataclass(slots=True)
class Seatbelt(HostProcesses):
    policy: SandboxPolicy
    binary: str = "/usr/bin/sandbox-exec"
    name: str = "seatbelt"

    def prepare(self, argv: list[str], *, workdir: Path, cwd: Path, env: dict[str, str]) -> Launch:
        text = profile(self.policy.mounts(workdir, env=env))
        return Launch([self.binary, "-p", text, *argv])

    def describe(self) -> str:
        return "seatbelt (sandbox-exec): writes confined to the workspace, scratch, temp and tool caches; secrets hidden; network open"


def available(binary: str = "/usr/bin/sandbox-exec") -> str | None:
    return None if (os.path.exists(binary) or shutil.which("sandbox-exec")) else "sandbox-exec is not available"


__all__ = ["Seatbelt", "available", "profile"]
