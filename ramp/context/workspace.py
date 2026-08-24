"""Workspace snapshot: git status and a shallow directory tree (ARCH.md §5).

Included in the system prompt so the agent starts oriented rather than spending its
first two turns running `ls` and `git status`.

Kept deliberately small and *stable*: the prompt is frozen for a conversation, so a
snapshot that churned would either be wrong later or would break prompt caching.
"""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass, field
from pathlib import Path

from ramp.util.proc import release

MAX_TREE_ENTRIES = 60
MAX_CHANGED_FILES = 20

IGNORED = frozenset(
    {
        ".git", "__pycache__", "node_modules", ".venv", "venv", ".mypy_cache",
        ".pytest_cache", ".ruff_cache", "dist", "build", ".tox", ".next",
        "target", ".gradle", ".idea", ".vscode",
    }
)


@dataclass(slots=True)
class WorkspaceSnapshot:
    root: Path
    is_git_repo: bool = False
    branch: str | None = None
    changed_files: list[str] = field(default_factory=list)
    tree: list[str] = field(default_factory=list)
    truncated_tree: bool = False

    def render(self) -> str:
        lines = [f"Working directory: {self.root}"]

        if self.is_git_repo:
            lines.append(f"Git branch: {self.branch or '(detached)'}")
            if self.changed_files:
                shown = self.changed_files[:MAX_CHANGED_FILES]
                lines.append(f"Uncommitted changes ({len(self.changed_files)}):")
                lines.extend(f"  {entry}" for entry in shown)
                if len(self.changed_files) > len(shown):
                    lines.append(f"  ... and {len(self.changed_files) - len(shown)} more")
            else:
                lines.append("Working tree is clean.")
        else:
            lines.append("Not a git repository.")

        if self.tree:
            lines.append("")
            lines.append("Top-level layout:")
            lines.extend(f"  {entry}" for entry in self.tree)
            if self.truncated_tree:
                lines.append("  ...")

        return "\n".join(lines)


async def snapshot(root: Path, *, depth: int = 2) -> WorkspaceSnapshot:
    root = root.resolve()
    result = WorkspaceSnapshot(root=root)

    branch, changed, is_repo = await _git_state(root)
    result.is_git_repo = is_repo
    result.branch = branch
    result.changed_files = changed

    entries, truncated = _walk(root, depth)
    result.tree = entries
    result.truncated_tree = truncated
    return result


async def _git_state(root: Path) -> tuple[str | None, list[str], bool]:
    output = await _run_git(root, "status", "--porcelain=v1", "--branch")
    if output is None:
        return None, [], False

    branch: str | None = None
    changed: list[str] = []
    for line in output.splitlines():
        if line.startswith("## "):
            head = line[3:].split("...", 1)[0].strip()
            branch = None if head.startswith("HEAD (no branch)") else head
        elif line.strip():
            changed.append(line.rstrip())
    return branch, changed, True


async def _run_git(root: Path, *args: str) -> str | None:
    try:
        process = await asyncio.create_subprocess_exec(
            "git", "-C", str(root), *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            start_new_session=True,
        )
    except (OSError, FileNotFoundError):
        return None

    try:
        try:
            stdout, _ = await asyncio.wait_for(process.communicate(), timeout=5.0)
        except TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            await process.wait()
            return None

        if process.returncode != 0:
            return None
        return stdout.decode("utf-8", "replace")
    finally:
        release(process)


def _walk(root: Path, depth: int) -> tuple[list[str], bool]:
    entries: list[str] = []

    def visit(directory: Path, level: int, prefix: str) -> bool:
        if level > depth or len(entries) >= MAX_TREE_ENTRIES:
            return len(entries) >= MAX_TREE_ENTRIES
        try:
            children = sorted(
                directory.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower())
            )
        except OSError:
            return False

        for child in children:
            if child.name.startswith(".") or child.name in IGNORED:
                continue
            if len(entries) >= MAX_TREE_ENTRIES:
                return True
            if child.is_dir():
                entries.append(f"{prefix}{child.name}/")
                if visit(child, level + 1, prefix + "  "):
                    return True
            else:
                entries.append(f"{prefix}{child.name}")
        return False

    truncated = visit(root, 1, "")
    return entries, truncated
