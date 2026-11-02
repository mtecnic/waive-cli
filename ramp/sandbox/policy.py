"""Which paths a sandboxed command may write, and which it may not even read.

One policy, every backend: bwrap turns it into mounts, seatbelt into profile rules,
the container into volumes. Computed per call, because the workdir is per call -- a
writing subagent runs inside `<repo>/.git/ramp-worktrees/<name>`, and its commits
write the repository's object store, not its own.
"""

from __future__ import annotations

import glob
import os
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from ramp.permission.protected import ProtectedPaths

#: Tool caches a build or an install writes. Bound only when they already exist, so a
#: sandbox never creates a directory the user did not have.
CACHE_DIRS: tuple[str, ...] = (
    ".cache", ".npm", ".cargo", ".rustup", "go", ".local/share/uv", ".local/bin",
    ".m2", ".gradle", ".bun", ".local/share/pnpm", ".yarn", ".pnpm-store", ".deno",
    ".nuget", ".dotnet",
)
#: Top-level dependency directories a worktree links in from its parent
#: (`agent/worktree.DEPENDENCY_DIRS`); their targets must be writable too.
LINKED_DIRS: tuple[str, ...] = ("node_modules", ".venv", "venv")
#: Directories the secret scan never descends into: large, and never where a
#: `.env` the model should not read lives.
SCAN_PRUNE: frozenset[str] = frozenset({
    ".git", "node_modules", ".venv", "venv", "__pycache__", ".tox", ".mypy_cache",
    ".ruff_cache", ".pytest_cache", "target", "dist", "build", ".next", ".cache",
})
#: The scan stops after this many entries -- a huge monorepo still gets the home
#: secrets hidden and the classifier for the rest -- and is reused for this long.
SCAN_LIMIT = 20_000
SCAN_TTL = 30.0


@dataclass(frozen=True, slots=True)
class Mounts:
    """The policy for one command, in the order a backend applies it: everything is
    readable, then `writable` is opened up, then `hidden_*` are masked, then
    `readonly` closes what sits inside a writable tree but must not be written."""

    writable: tuple[str, ...]
    hidden_dirs: tuple[str, ...]
    hidden_files: tuple[str, ...]
    readonly: tuple[str, ...]


@dataclass(slots=True)
class SandboxPolicy:
    protected: ProtectedPaths | None
    #: Always writable: the session scratch root, the terminal state root.
    roots: Sequence[Path] = ()
    #: `sandbox.writable`, from the user's own config only.
    extra: Sequence[str] = ()
    home: Path = field(default_factory=Path.home)
    _scans: dict[str, tuple[float, tuple[str, ...]]] = field(default_factory=dict)

    def mounts(self, workdir: Path, *, env: dict[str, str] | None = None) -> Mounts:
        workdir = Path(os.path.realpath(workdir))
        writable: list[str] = [str(workdir)]
        readonly: list[str] = []

        git_dir = _git_dir(workdir)
        common = _common_dir(git_dir) if git_dir is not None else None
        for directory in {git_dir, common} - {None}:
            assert directory is not None
            if not _inside(directory, workdir):
                writable.append(str(directory))
            # The guarded tier: a hook or a config change is code that runs later,
            # outside any sandbox, as the user.
            for name in ("config", "hooks"):
                readonly.append(str(directory / name))
        for name in LINKED_DIRS:
            link = workdir / name
            if link.is_symlink():
                writable.append(os.path.realpath(link))

        writable.extend(str(Path(os.path.realpath(r))) for r in self.roots)
        temp = {"/tmp", "/var/tmp"}
        if env and env.get("TMPDIR"):
            temp.add(env["TMPDIR"])
        writable.extend(os.path.realpath(t) for t in sorted(temp))
        writable.extend(str(self.home / c) for c in CACHE_DIRS)
        writable.extend(os.path.realpath(os.path.expanduser(p)) for p in self.extra)

        hidden_dirs, hidden_files, guarded = self._protected(workdir)
        readonly.extend(guarded)
        return Mounts(
            writable=_existing(writable),
            hidden_dirs=_existing(hidden_dirs, kind="dir"),
            hidden_files=_existing(hidden_files, kind="file"),
            readonly=_existing(readonly),
        )

    # -- protected paths ---------------------------------------------------------------

    def _protected(self, workdir: Path) -> tuple[list[str], list[str], list[str]]:
        if self.protected is None:
            return [], [], []
        dirs: list[str] = []
        files: list[str] = []
        for pattern in self.protected.secret:
            for path in _concrete(pattern):
                if self.protected.classify(Path(path), workdir=workdir) != "secret":
                    continue  # exempted
                (dirs if os.path.isdir(path) else files).append(path)
        files.extend(self._scan(workdir))
        guarded = [p for pattern in self.protected.guarded for p in _concrete(pattern)]
        return dirs, files, guarded

    def _scan(self, workdir: Path) -> tuple[str, ...]:
        """Secret-tier files inside the workspace (`**/.env`, keys), found by a walk
        bounded in size and reused for `SCAN_TTL`. A file created after the scan is
        not masked until the next one; the classifier still refuses a pinned read."""
        assert self.protected is not None
        key = str(workdir)
        cached = self._scans.get(key)
        now = time.monotonic()
        if cached is not None and now - cached[0] < SCAN_TTL:
            return cached[1]
        found: list[str] = []
        seen = 0
        for root, dirs, names in os.walk(workdir):
            dirs[:] = [d for d in dirs if d not in SCAN_PRUNE]
            for name in names:
                seen += 1
                path = Path(root) / name
                if self.protected.classify(path, workdir=workdir) == "secret":
                    found.append(str(path))
            if seen > SCAN_LIMIT:
                break
        result = tuple(found)
        self._scans[key] = (now, result)
        return result


def _concrete(pattern: str) -> list[str]:
    """The existing paths an absolute pattern names. `dir/**` names the directory;
    a `*` inside one component is globbed; `**/x` (anywhere) is the scan's job."""
    if not pattern.startswith("/"):
        return []
    if pattern.endswith("/**"):
        pattern = pattern[:-3]
    if "**" in pattern:
        return []
    if any(c in pattern for c in "*?["):
        return sorted(glob.glob(pattern))
    return [pattern]


def _git_dir(workdir: Path) -> Path | None:
    dot = workdir / ".git"
    try:
        if dot.is_dir():
            return dot
        if dot.is_file():
            text = dot.read_text(errors="replace").strip()
            if text.startswith("gitdir:"):
                target = Path(text.split(":", 1)[1].strip())
                return Path(os.path.realpath(target if target.is_absolute() else workdir / target))
    except OSError:
        return None
    return None


def _common_dir(git_dir: Path) -> Path | None:
    """A worktree's shared git directory (objects, refs), from its `commondir` file."""
    try:
        text = (git_dir / "commondir").read_text(errors="replace").strip()
    except OSError:
        return None
    target = Path(text)
    return Path(os.path.realpath(target if target.is_absolute() else git_dir / target))


def _inside(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def _existing(paths: Iterable[str], *, kind: str = "any") -> tuple[str, ...]:
    out: list[str] = []
    seen: set[str] = set()
    for p in paths:
        if p in seen:
            continue
        seen.add(p)
        if kind == "dir" and not os.path.isdir(p):
            continue
        if kind == "file" and not os.path.isfile(p):
            continue
        if kind == "any" and not os.path.lexists(p):
            continue
        out.append(p)
    return tuple(out)


__all__ = ["CACHE_DIRS", "Mounts", "SandboxPolicy"]
