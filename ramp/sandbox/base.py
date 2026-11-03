"""What every sandbox backend provides."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

#: Lines a sandboxed command prints when it hit the walls, to which the terminal tool
#: appends one sentence saying where writes may go.
DENIED_MARKERS: tuple[str, ...] = ("Read-only file system", "Operation not permitted")
#: What a client prints when the egress proxy refused its host.
NETWORK_DENIED_MARKERS: tuple[str, ...] = (
    "sandbox.network_allow", "CONNECT tunnel failed, response 403", "403 Forbidden",
    "Tunnel connection failed: 403", "HTTP Error 403",
)


@dataclass(frozen=True, slots=True)
class Launch:
    """The argv to spawn instead of the bare shell, and a token the backend uses to
    find the process again (the container backend's pidfile name)."""

    argv: list[str]
    token: str | None = None
    #: The environment for the launcher process itself, when it differs from the
    #: command's: a `docker exec` client needs `DOCKER_HOST` and friends, which the
    #: model's allowlisted environment rightly lacks. None means the command's own.
    env: dict[str, str] | None = None


class Sandbox(Protocol):
    """A way to run one shell argv confined. Implementations are cheap to call per
    command; anything expensive (a probe, a container) happens once."""

    #: The backend's name, as config spells it and the tool metadata reports it.
    name: str

    def prepare(self, argv: list[str], *, workdir: Path, cwd: Path, env: dict[str, str]) -> Launch:
        """The confined argv for ``argv``, run in ``cwd``, under ``workdir``'s rules."""
        ...

    async def start(self) -> None:
        """Make the sandbox ready; called before every spawn, so it must be cheap
        once done (the container backend starts its container the first time)."""
        ...

    def bind(self, launch: Launch, pid: int) -> None:
        """Remember which host pid a launch became, for `kill`."""
        ...

    async def kill(self, pid: int, *, force: bool = False) -> None:
        """Stop what ``pid`` runs where a host `killpg` cannot reach it."""
        ...

    async def close(self) -> None:
        """Release whatever the backend started."""
        ...

    def describe(self) -> str:
        """One line for `waive doctor` and the session's status."""
        ...


class HostProcesses:
    """The default for backends whose processes are ordinary host processes: the
    spawning code's own `killpg` reaches them, so there is nothing to add."""

    async def start(self) -> None:
        return None

    def bind(self, launch: Launch, pid: int) -> None:
        return None

    async def kill(self, pid: int, *, force: bool = False) -> None:
        return None

    async def close(self) -> None:
        return None


__all__ = ["DENIED_MARKERS", "NETWORK_DENIED_MARKERS", "HostProcesses", "Launch", "Sandbox"]
