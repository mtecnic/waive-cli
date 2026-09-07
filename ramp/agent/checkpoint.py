"""Git checkpoints before mutating work (plan, Phase 12).

Taken before the first mutating tool call of a turn, so any turn can be undone
wholesale. This is what makes a fuzzy edit tool acceptable to run at all: even a
correctly-implemented fuzzy patcher applies a change the user did not review, and
without a checkpoint an unwanted edit to an uncommitted file is unrecoverable.

Implemented with a stash-like object write rather than a commit, so the user's branch,
index and reflog are untouched. The checkpoint is a real tree object reachable by hash;
restoring is a checkout of that tree.
"""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass
from pathlib import Path

from ramp.util.fs import PathEscapeError, resolve_in_workspace
from ramp.util.log import get_logger
from ramp.util.proc import release

log = get_logger(__name__)

# Deliberately shorter than `ramp.util.git.CHECKPOINT_GIT_TIMEOUT`. Checkpointing runs before a
# turn's first mutating call, so it is on the interactive path, and a checkpoint that
# cannot be taken quickly is one worth skipping -- these calls return None on failure by
# design. A distinct name because it is a distinct policy: two definitions of
# `CHECKPOINT_GIT_TIMEOUT` that disagree read as an accident, and one of them always is.
CHECKPOINT_GIT_TIMEOUT = 30.0


@dataclass(slots=True)
class Checkpoint:
    """A recoverable snapshot of the working tree."""

    tree: str
    files_tracked: int
    label: str = ""

    @property
    def short(self) -> str:
        return self.tree[:12]


class CheckpointError(Exception):
    """A checkpoint could not be taken or restored."""


class GitCheckpointer:
    """Takes and restores working-tree snapshots via git plumbing."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self._is_repo: bool | None = None
        self._git_dir: Path | None = None

    async def git_dir(self) -> Path:
        """Where git keeps its administrative files for ``root``.

        Not ``root / ".git"``. Inside a worktree that is a *file* containing
        ``gitdir: …``, so joining a filename onto it produces a path under a
        non-directory and every checkpoint fails -- which is how a writing subagent ends
        up with no undo at all. Cached; it cannot change for a given root.
        """
        if self._git_dir is None:
            result = await self._git("rev-parse", "--absolute-git-dir")
            if result is None:
                raise CheckpointError(f"{self.root} has no git directory")
            self._git_dir = Path(result.strip())
        return self._git_dir

    async def available(self) -> bool:
        """Whether checkpointing can work here. Cached after the first check."""
        if self._is_repo is None:
            result = await self._git("rev-parse", "--is-inside-work-tree")
            self._is_repo = result is not None and result.strip() == "true"
            if not self._is_repo:
                log.info("checkpointing disabled: %s is not a git work tree", self.root)
        return self._is_repo

    async def take(self, label: str = "") -> Checkpoint | None:
        """Snapshot the current working tree, including untracked files.

        Uses a temporary index so the user's staged changes are not disturbed -- a
        checkpoint must be invisible to the workflow it protects.
        """
        if not await self.available():
            return None

        index = (await self.git_dir()) / "ramp-checkpoint.index"
        env = {"GIT_INDEX_FILE": str(index)}

        # Seed the temp index from HEAD when there is one, so unchanged tracked files
        # are recorded without re-hashing the whole tree. A repo with no commits yet
        # simply has no HEAD, which _git reports as None.
        await self._git("read-tree", "HEAD", env=env)

        try:
            added = await self._git("add", "-A", "--", ".", env=env)
            if added is None:
                return None
            tree = await self._git("write-tree", env=env)
            if tree is None:
                return None

            listing = await self._git("ls-tree", "-r", "--name-only", tree.strip())
            count = len(listing.splitlines()) if listing else 0
        finally:
            with contextlib.suppress(OSError):
                index.unlink(missing_ok=True)

        checkpoint = Checkpoint(tree=tree.strip(), files_tracked=count, label=label)
        log.info("checkpoint %s (%d files) %s", checkpoint.short, count, label)
        return checkpoint

    async def diff_since(self, checkpoint: Checkpoint) -> str:
        """Diff of the working tree against a checkpoint."""
        if not await self.available():
            return ""
        result = await self._git("diff", checkpoint.tree)
        return result or ""

    async def changed_files(self, checkpoint: Checkpoint) -> list[str]:
        """Tracked files whose content differs from the checkpoint."""
        if not await self.available():
            return []
        result = await self._git("diff", "--name-only", checkpoint.tree)
        return [line for line in (result or "").splitlines() if line]

    async def untracked_files(self) -> list[str]:
        """Files present but not in git's index.

        Needed because ``git diff <tree>`` cannot see them: a file the agent created
        is untracked, so it would silently be absent from any change listing built
        purely from a diff.
        """
        if not await self.available():
            return []
        result = await self._git("ls-files", "--others", "--exclude-standard")
        return [line for line in (result or "").splitlines() if line]

    async def list_tree(self, checkpoint: Checkpoint) -> list[str]:
        """Paths recorded in a checkpoint, so new files can be told from edited ones."""
        if not await self.available():
            return []
        listing = await self._git("ls-tree", "-r", "--name-only", checkpoint.tree)
        return [line for line in (listing or "").splitlines() if line]

    async def restore(self, checkpoint: Checkpoint) -> list[str]:
        """Restore the working tree to a checkpoint.

        Returns the files that changed. Only files differing from the checkpoint are
        touched, so unrelated edits made since are preserved where possible.
        """
        if not await self.available():
            raise CheckpointError("not a git repository; nothing to restore")

        changed = await self.changed_files(checkpoint)
        if not changed:
            return []

        result = await self._git("checkout", checkpoint.tree, "--", *changed)
        if result is None:
            raise CheckpointError(f"could not restore checkpoint {checkpoint.short}")

        log.info("restored %d file(s) from checkpoint %s", len(changed), checkpoint.short)
        return changed

    async def changed_between(
        self, base: Checkpoint, other: Checkpoint
    ) -> tuple[list[str], list[str]]:
        """Paths that differ between two checkpoints: (modified or deleted in `other`,
        added in `other`). Tree to tree, so the user's index state is irrelevant and
        untracked files are seen -- both trees came from `add -A`."""
        if not await self.available():
            return [], []
        result = await self._git("diff", "--name-status", "--no-renames", base.tree, other.tree)
        changed: list[str] = []
        added: list[str] = []
        for line in (result or "").splitlines():
            status, _, path = line.partition("\t")
            if not path:
                continue
            (added if status.startswith("A") else changed).append(path)
        return changed, added

    async def revert_to(
        self, best: Checkpoint, *, current: Checkpoint
    ) -> tuple[list[str], list[str]]:
        """Put the working tree back at `best`, given that it is now at `current`.

        `git restore --source=<tree> --worktree` for what changed -- unlike the
        `checkout <tree> --` in `restore`, it leaves the user's index alone -- and an
        unlink for what `current` added, each path resolved inside the workspace
        first. Files git ignores are in neither tree and are never touched, which is
        what a loop that runs a build wants.
        """
        if not await self.available():
            raise CheckpointError("not a git repository; nothing to revert")
        changed, added = await self.changed_between(best, current)
        if changed:
            result = await self._git(
                "restore", f"--source={best.tree}", "--worktree", "--", *changed
            )
            if result is None:
                raise CheckpointError(f"could not revert to checkpoint {best.short}")
        removed: list[str] = []
        for path in added:
            try:
                target = resolve_in_workspace(path, self.root, allow_outside=False)
            except PathEscapeError:
                log.warning("not removing %s: outside the workspace", path)
                continue
            if target.is_file() or target.is_symlink():
                target.unlink()
                removed.append(path)
        if changed or removed:
            log.info(
                "reverted to checkpoint %s: %d restored, %d removed",
                best.short,
                len(changed),
                len(removed),
            )
        return changed, removed

    async def _git(self, *args: str, env: dict[str, str] | None = None) -> str | None:
        import os

        try:
            process = await asyncio.create_subprocess_exec(
                "git",
                "-C",
                str(self.root),
                *args,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env={**os.environ, **(env or {})},
                start_new_session=True,
            )
        except (OSError, FileNotFoundError) as exc:
            log.debug("git unavailable: %s", exc)
            return None

        try:
            try:
                stdout, stderr = await asyncio.wait_for(
                    process.communicate(), timeout=CHECKPOINT_GIT_TIMEOUT
                )
            except TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    process.kill()
                await process.wait()
                log.warning("git %s timed out", args[0])
                return None

            if process.returncode != 0:
                log.debug("git %s failed: %s", args[0], stderr.decode("utf-8", "replace")[:200])
                return None
            return stdout.decode("utf-8", "replace")
        finally:
            release(process)
