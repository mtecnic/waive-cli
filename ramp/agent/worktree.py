"""Disposable git worktrees for writing subagents.

A subagent that only reads can share the parent's directory. One that *writes* cannot:
two of them editing the same tree is a race with no good failure mode, and even one of
them is a set of edits the user never asked for landing in the working copy while the
parent is mid-turn.

So each writing subagent gets its own worktree -- a real directory with its own index,
sharing the object database. Nothing about the tools has to change: every file tool
already resolves through ``ToolContext.workdir``, and ``terminal`` spawns with
``cwd=context.workdir``, so pointing that at a different path is the whole of the
isolation.

**The worktree is seeded from the parent's working tree, not from HEAD.** ramp spends
almost all of its time on a dirty tree; a subagent handed a pristine checkout of the last
commit would be editing code that does not exist yet. The seed is the same tree object
``GitCheckpointer`` writes -- ``add -A`` into a temporary index, so untracked files come
too -- materialised with ``read-tree -u --reset``.

Two things that seeding does *not* carry, both deliberate:

- Ignored paths. ``.venv``, ``node_modules`` and friends are not in the tree object, so
  the worktree does not get them. Copying them would mean gigabytes per subagent.
- Anything outside the repo. A subagent whose task needs the parent's absolute paths
  will not find them.

Failures here raise. ``GitCheckpointer._git`` returns ``None`` for every failure, which
is right for a checkpoint -- not being in a repo is normal -- but wrong for a worktree:
a create that quietly returned nothing would hand the subagent the *parent's* directory
and let it write there, which is the exact thing this module exists to prevent.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
from dataclasses import dataclass
from pathlib import Path

from ramp.file import ignore as ignore_rules
from ramp.util.log import get_logger

log = get_logger(__name__)

GIT_TIMEOUT = 60.0

# Kept beside the repo's own git dir rather than in /tmp: a worktree must live on the
# same filesystem as the object store, and `git worktree list` should show something a
# human can recognise.
WORKTREE_DIRNAME = "ramp-worktrees"


class WorktreeError(Exception):
    """A worktree could not be created, seeded or removed."""


@dataclass(slots=True)
class Worktree:
    """One disposable checkout."""

    path: Path
    root: Path
    name: str
    seed: str = ""
    """The tree the subagent was handed.

    Everything is measured against this rather than against HEAD. The seed deliberately
    is *not* HEAD -- it is the parent's dirty working tree -- so `git status` inside the
    worktree reports every pre-existing local change as though the subagent had made it.
    """

    def __str__(self) -> str:
        return str(self.path)


async def _git(cwd: Path, *args: str, env: dict[str, str] | None = None) -> str:
    """Run git, raising on any failure.

    Unlike the checkpointer's helper this never returns ``None``. See the module
    docstring: a silent failure here is a subagent writing to the parent's tree.
    """
    try:
        process = await asyncio.create_subprocess_exec(
            "git",
            "-C",
            str(cwd),
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env={**os.environ, **(env or {})},
        )
    except (OSError, FileNotFoundError) as exc:
        raise WorktreeError(f"git is not available: {exc}") from exc

    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=GIT_TIMEOUT)
    except TimeoutError as exc:
        with contextlib.suppress(ProcessLookupError):
            process.kill()
        await process.wait()
        raise WorktreeError(f"git {args[0]} timed out after {GIT_TIMEOUT:.0f}s") from exc
    finally:
        # Reaping the child is not the same as releasing its pipes; see the same note in
        # ramp/mcp/client.py.
        transport = getattr(process, "_transport", None)
        if transport is not None:
            with contextlib.suppress(Exception):
                transport.close()

    if process.returncode != 0:
        detail = stderr.decode("utf-8", "replace").strip()[:300]
        raise WorktreeError(f"git {' '.join(args)} failed: {detail}")
    return stdout.decode("utf-8", "replace")


async def is_repo(root: Path) -> bool:
    try:
        return (await _git(root, "rev-parse", "--is-inside-work-tree")).strip() == "true"
    except WorktreeError:
        return False


async def has_commit(root: Path) -> bool:
    """Whether HEAD resolves. A repo with no commits cannot host a worktree."""
    try:
        await _git(root, "rev-parse", "--verify", "HEAD")
    except WorktreeError:
        return False
    return True


async def git_dir(root: Path) -> Path:
    """The real git directory for ``root``.

    Inside a worktree ``.git`` is a *file* containing ``gitdir: …``, so anything that
    joins ``root / ".git"`` writes a path that does not exist. Asking git is the only
    correct way to get this.
    """
    return Path((await _git(root, "rev-parse", "--absolute-git-dir")).strip())


async def _working_tree_object(root: Path, index: Path) -> str:
    """Hash the current working tree -- tracked, modified and untracked alike.

    The same temporary-index technique as ``GitCheckpointer.take``: the user's staged
    changes must survive a delegation untouched.
    """
    env = {"GIT_INDEX_FILE": str(index)}
    try:
        with contextlib.suppress(WorktreeError):
            # No HEAD yet is not an error; it just means nothing to seed the index from.
            await _git(root, "read-tree", "HEAD", env=env)
        await _git(root, "add", "-A", "--", ".", env=env)
        return (await _git(root, "write-tree", env=env)).strip()
    finally:
        with contextlib.suppress(OSError):
            index.unlink(missing_ok=True)


async def create(root: Path, name: str) -> Worktree:
    """A new worktree holding a copy of ``root``'s current working tree.

    Detached, so it can never collide with a branch the user has checked out somewhere.
    """
    if not await is_repo(root):
        raise WorktreeError(f"{root} is not a git work tree")
    if not await has_commit(root):
        raise WorktreeError("this repository has no commits yet; nothing to branch from")

    gitdir = await git_dir(root)
    base = gitdir / WORKTREE_DIRNAME
    path = base / name
    if path.exists():
        raise WorktreeError(f"{path} already exists")

    tree = await _working_tree_object(root, gitdir / f"ramp-worktree-{name}.index")

    base.mkdir(parents=True, exist_ok=True)
    await _git(root, "worktree", "add", "--detach", "--no-checkout", str(path), "HEAD")

    worktree = Worktree(path=path, root=root, name=name, seed=tree)
    try:
        # -u writes the files, --reset also deletes the ones the parent has deleted, so
        # the copy is exact rather than merely a superset.
        await _git(path, "read-tree", "-u", "--reset", tree)
    except WorktreeError:
        await remove(worktree)
        raise

    log.info("worktree %s at %s (seeded from %s)", name, path, tree[:12])
    return worktree


async def remove(worktree: Worktree) -> None:
    """Delete a worktree. Never raises.

    Called from a ``finally``, including on cancellation, where a raise would replace
    the real reason the subagent stopped with a git error.
    """
    try:
        await _git(worktree.root, "worktree", "remove", "--force", str(worktree.path))
    except WorktreeError as exc:
        log.warning("could not remove worktree %s: %s", worktree.path, exc)
        # A half-removed worktree leaves an administrative entry behind that makes the
        # *next* run with the same name fail. Pruning is what makes the name reusable.
        with contextlib.suppress(WorktreeError):
            await _git(worktree.root, "worktree", "prune")
        return
    log.info("removed worktree %s", worktree.name)


async def _current_tree(worktree: Worktree) -> str:
    """Hash the worktree as it stands now, so it can be compared to the seed."""
    index = worktree.path.parent / f"ramp-compare-{worktree.name}.index"
    return await _working_tree_object(worktree.path, index)


async def changed_files(worktree: Worktree) -> list[str]:
    """Paths the subagent touched, relative to the worktree.

    Measured seed-tree to current-tree rather than with ``git status``, for two reasons:
    the index was reset to the seed so status would call every pre-existing local change
    a staged one, and a tree comparison picks up files the subagent *created* without
    needing a separate untracked pass.

    Build artefacts are excluded. A subagent that verifies its work by importing a
    module leaves ``__pycache__`` behind, and that is not what it was asked to change.
    Observed live: two subagents each generated a ``.pyc``, the first one's landed in
    the parent, and the second one's patch was then refused for trying to create a file
    that already existed -- taking its perfectly good docstring edit down with it. A
    repository with a normal ``.gitignore`` never sees this, which is exactly why it
    needs guarding rather than assuming.
    """
    if not worktree.seed:
        return []
    try:
        current = await _current_tree(worktree)
        if current == worktree.seed:
            return []
        output = await _git(
            worktree.path, "diff-tree", "-r", "--name-only", worktree.seed, current
        )
    except WorktreeError as exc:
        log.warning("could not list changes in %s: %s", worktree.name, exc)
        return []

    rules = ignore_rules.load(worktree.path)
    paths = sorted(line.strip() for line in output.splitlines() if line.strip())
    kept = [p for p in paths if not rules.matches(p)]
    if len(kept) != len(paths):
        log.info(
            "ignoring %d generated file(s) from %s",
            len(paths) - len(kept),
            worktree.name,
        )
    return kept


async def apply_to(worktree: Worktree, target: Path) -> list[str]:
    """Land a subagent's work in ``target``, or raise without touching anything.

    Plain ``git apply``: no ``--index``, so the user's staged changes are untouched, and
    no ``--3way``, so a patch whose context no longer matches fails outright instead of
    leaving half a merge and a conflict marker in a file nobody asked it to edit. git
    applies a patch atomically -- it validates every hunk before writing the first --
    so a failure here really does leave the tree byte-identical.

    The parent is expected to partition the work so two subagents never touch the same
    file. When it gets that wrong, this is where it finds out.
    """
    patch = await diff(worktree)
    if not patch.strip():
        return []

    process = await asyncio.create_subprocess_exec(
        "git", "-C", str(target), "apply", "--whitespace=nowarn", "-",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        _, stderr = await asyncio.wait_for(
            process.communicate(patch.encode()), timeout=GIT_TIMEOUT
        )
    except TimeoutError as exc:
        with contextlib.suppress(ProcessLookupError):
            process.kill()
        await process.wait()
        raise WorktreeError("applying the subagent's changes timed out") from exc
    finally:
        transport = getattr(process, "_transport", None)
        if transport is not None:
            with contextlib.suppress(Exception):
                transport.close()

    if process.returncode != 0:
        detail = stderr.decode("utf-8", "replace").strip()[:300]
        raise WorktreeError(
            f"the subagent's changes did not apply cleanly, so none of them were "
            f"applied: {detail}"
        )
    return await changed_files(worktree)


async def diff(worktree: Worktree) -> str:
    """The subagent's work as a patch against what it was given."""
    if not worktree.seed:
        return ""
    paths = await changed_files(worktree)
    if not paths:
        return ""
    try:
        current = await _current_tree(worktree)
        # Restricted to the paths changed_files kept, so build artefacts stay out of the
        # patch. --binary because a binary file otherwise becomes the useless line
        # "Binary files a and b differ", and `git apply` then refuses the *entire* patch
        # with "cannot apply binary patch without full index line" -- one stray .pyc
        # taking a good one-line edit down with it. (--binary implies --full-index.)
        return await _git(
            worktree.path,
            "diff-tree",
            "-p",
            "--binary",
            worktree.seed,
            current,
            "--",
            *paths,
        )
    except WorktreeError as exc:
        log.warning("could not diff %s: %s", worktree.name, exc)
        return ""
