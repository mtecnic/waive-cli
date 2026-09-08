"""Which processes a command left listening on the network.

A model asked to make a page load started `python3 -m http.server` in the user's home
directory, bound to every interface, and the session ended with it still serving that
directory to the LAN. Nothing said so: the shell had exited 0 and the note about a
background child holding the pipe does not mention sockets.

Attribution is exact, not guessed. Every command runs with `start_new_session=True`,
so the shell's pid is the session id of every process it spawned, however deep; a
listener whose session id matches was left by that command. Read from /proc, Linux
only; anywhere else this reports nothing rather than failing the command.
"""

from __future__ import annotations

import os
import socket
from dataclasses import dataclass
from pathlib import Path

PROC = Path("/proc")
LISTEN = "0A"


@dataclass(frozen=True, slots=True)
class Listener:
    pid: int
    name: str
    address: str
    port: int

    @property
    def wide(self) -> bool:
        """Bound to every interface: reachable from other machines."""
        return self.address in ("0.0.0.0", "::")

    def describe(self) -> str:
        reach = "every interface" if self.wide else "this machine only"
        return f"{self.name} (pid {self.pid}) on {self.address}:{self.port}, {reach}"


def processes_in(session_ids: set[int]) -> list[Path]:
    """/proc entries of every live process in any of ``session_ids``."""
    if not session_ids or not PROC.is_dir():
        return []
    return [
        entry
        for entry in PROC.iterdir()
        if entry.name.isdigit() and _session_of(entry) in session_ids
    ]


def left_listening(session_ids: set[int]) -> list[Listener]:
    """Listening TCP sockets held by processes in any of ``session_ids``."""
    procs = processes_in(session_ids)
    if not procs:
        return []
    sockets = _listening_inodes()
    if not sockets:
        return []
    found: list[Listener] = []
    for entry in procs:
        pid = int(entry.name)
        try:
            fds = list((entry / "fd").iterdir())
        except OSError:
            continue
        name = _comm(entry)
        for fd in fds:
            try:
                target = os.readlink(fd)
            except OSError:
                continue
            if target.startswith("socket:[") and (inode := target[8:-1]) in sockets:
                address, port = sockets[inode]
                found.append(Listener(pid, name, address, port))
    return sorted(set(found), key=lambda item: (item.port, item.pid))


def _listening_inodes() -> dict[str, tuple[str, int]]:
    out: dict[str, tuple[str, int]] = {}
    for table, family in (("tcp", socket.AF_INET), ("tcp6", socket.AF_INET6)):
        try:
            lines = (PROC / "net" / table).read_text().splitlines()[1:]
        except OSError:
            continue
        for line in lines:
            fields = line.split()
            if len(fields) < 10 or fields[3] != LISTEN:
                continue
            host, _, port = fields[1].partition(":")
            out[fields[9]] = (_address(host, family), int(port, 16))
    return out


def _address(hex_host: str, family: socket.AddressFamily) -> str:
    """/proc writes each 32-bit word of the address in host byte order."""
    raw = bytes.fromhex(hex_host)
    words = [raw[i : i + 4][::-1] for i in range(0, len(raw), 4)]
    try:
        return socket.inet_ntop(family, b"".join(words))
    except (OSError, ValueError):
        return hex_host


def _session_of(proc: Path) -> int | None:
    try:
        stat = (proc / "stat").read_text()
    except OSError:
        return None
    # The command name is in parentheses and may contain spaces; fields follow it.
    after = stat[stat.rfind(")") + 2 :].split()
    try:
        return int(after[3])
    except (IndexError, ValueError):
        return None


def _comm(proc: Path) -> str:
    try:
        return (proc / "comm").read_text().strip()
    except OSError:
        return "?"
