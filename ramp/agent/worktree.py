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
import time
from dataclasses import dataclass
from pathlib import Path

from ramp.file import ignore as ignore_rules
from ramp.util.git import GIT_TIMEOUT, GitError, is_repo, run_git
from ramp.util.log import get_logger

log = get_logger(__name__)

# The same policy as `ramp.util.git.GIT_TIMEOUT`, imported rather than restated.

# Kept beside the repo's own git dir rather than in /tmp: a worktree must live on the
# same filesystem as the object store, and `git worktree list` should show something a
# human can recognise.
WORKTREE_DIRNAME = "ramp-worktrees"

#: Gitignored dependency directories a writer needs to build and test. The seed is
#: `git add -A`, which skips ignored files, so a writer got no `node_modules` or
#: `.venv` and every "run the tests to check" failed on imports. They are symlinked
#: from the parent, not copied: installs are large, and a writer that adds a package
#: is changing the same environment the parent will run anyway.
DEPENDENCY_DIRS: tuple[str, ...] = ("node_modules", ".venv", "venv")

#: Worktrees older than this are leftovers of a killed process and are swept when the
#: next one is created. Long enough that no live subagent is ever that old.
STALE_AFTER_SECONDS = 24 * 3600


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
    linked: tuple[str, ...] = ()
    """Top-level dependency directories linked in from the parent (`DEPENDENCY_DIRS`),
    never part of the subagent's diff."""

    def __str__(self) -> str:
        return str(self.path)


async def _git(
    cwd: Path, *args: str, env: dict[str, str] | None = None, stdin: bytes | None = None
) -> str:
    """Run git, raising on any failure.

    A thin rename over ``ramp.util.git.run_git``: the subprocess half is shared, but a
    worktree failure stays a ``WorktreeError`` so callers here keep one exception type.
    Unlike the checkpointer's helper this never returns ``None`` -- see the module
    docstring: a silent failure here is a subagent writing to the parent's tree.
    """
    try:
        return await run_git(cwd, *args, env=env, timeout=GIT_TIMEOUT, stdin=stdin)
    except GitError as exc:
        raise WorktreeError(str(exc)) from exc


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
    await _sweep_stale(root, base)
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
    worktree.linked = await _link_dependencies(root, path)

    log.info("worktree %s at %s (seeded from %s)", name, path, tree[:12])
    return worktree


async def _link_dependencies(root: Path, path: Path) -> tuple[str, ...]:
    linked: list[str] = []
    for name in DEPENDENCY_DIRS:
        source, target = root / name, path / name
        if not source.is_dir() or target.exists() or target.is_symlink():
            continue
        try:
            await _git(root, "check-ignore", "-q", name)
        except WorktreeError:
            continue  # tracked, or not ignored: the seed already carries it
        try:
            target.symlink_to(source, target_is_directory=True)
        except OSError as exc:
            log.info("could not link %s into %s: %s", name, path, exc)
            continue
        linked.append(name)
    return tuple(linked)


#: Roots already swept by this process.
_SWEPT: set[str] = set()


async def _sweep_stale(root: Path, base: Path) -> None:
    """Remove worktrees a killed process left behind. Once per root per process;
    never raises."""
    key = os.path.realpath(root)
    if key in _SWEPT or not base.is_dir():
        return
    _SWEPT.add(key)
    now = time.time()
    swept = 0
    for entry in base.iterdir():
        try:
            if not entry.is_dir() or now - entry.stat().st_mtime < STALE_AFTER_SECONDS:
                continue
        except OSError:
            continue
        with contextlib.suppress(WorktreeError):
            await _git(root, "worktree", "remove", "--force", str(entry))
            swept += 1
    if swept:
        with contextlib.suppress(WorktreeError):
            await _git(root, "worktree", "prune")
        log.info("swept %d stale worktree(s) under %s", swept, base)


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
    kept = [
        p for p in paths
        if not rules.matches(p)
        and not any(p == d or p.startswith(d + "/") for d in worktree.linked)
    ]
    if len(kept) != len(paths):
        log.info(
            "ignoring %d generated file(s) from %s",
            len(paths) - len(kept),
            worktree.name,
        )
    return kept


async def apply_to(
    worktree: Worktree, target: Path, patch: str | None = None
) -> tuple[list[str], list[tuple[str, str]]]:
    """Land a subagent's work in ``target``. Returns ``(applied, skipped)``.

    Plain ``git apply``: no ``--index``, so the user's staged changes are untouched, and
    no ``--3way``, so a patch whose context no longer matches fails outright instead of
    leaving half a merge and a conflict marker in a file nobody asked it to edit.

    **Whole patch first, then file by file.** git applies a patch atomically, and when
    everything is clean that is the right shape. But atomicity across *files* turned a
    guard into a veto: one stray artefact colliding with the parent's tree rejected the
    ENTIRE diff, valid source edits included (observed live -- a ``.pyc`` took a good
    one-line edit down with it). So a failed whole-patch apply retries per file: each
    file's hunks still apply atomically (per-file byte-identical on failure), the clean
    files land, and the collisions come back as ``(path, reason)`` -- a named fact the
    parent can react to instead of a silent loss of everyone else's work.

    The parent is still expected to partition the work; a skip is how it finds out
    precisely where it got that wrong.
    """
    # A caller that has already read the patch passes it back, so the same six git
    # subprocesses are not run twice -- and, more importantly, so applying can be the
    # last fallible step it performs. See `Runtime.subagent_runner`.
    patch = await diff(worktree) if patch is None else patch
    if not patch.strip():
        return [], []
    # Writers run in parallel and finish when they finish: two landing at once ran
    # their `git apply` passes interleaved on one tree, so a per-file retry could see
    # the other writer's half-applied state. One landing per target at a time.
    async with _landing_lock(target):
        return await _apply(worktree, target, patch)


#: One lock per target directory, created in the running loop on first use.
_LANDING: dict[str, asyncio.Lock] = {}


def _landing_lock(target: Path) -> asyncio.Lock:
    key = os.path.realpath(target)
    lock = _LANDING.get(key)
    if lock is None:
        lock = _LANDING[key] = asyncio.Lock()
    return lock


async def apply_patch(target: Path, patch: str) -> tuple[list[str], list[tuple[str, str]]]:
    """Land a patch whose worktree is gone -- the winner of a best-of-N delegation,
    applied after every attempt has been compared. Same rules as `apply_to`."""
    if not patch.strip():
        return [], []
    async with _landing_lock(target):
        try:
            await _git(target, "apply", "--whitespace=nowarn", "-", stdin=patch.encode())
            return [path for path, _ in _split_patch(patch)], []
        except WorktreeError:
            pass
        applied: list[str] = []
        skipped: list[tuple[str, str]] = []
        for path, piece in _split_patch(patch):
            try:
                await _git(target, "apply", "--whitespace=nowarn", "-", stdin=piece.encode())
                applied.append(path)
            except WorktreeError as exc:
                skipped.append((path, str(exc).splitlines()[0][:200] if str(exc) else "did not apply"))
        return applied, skipped


async def _apply(
    worktree: Worktree, target: Path, patch: str
) -> tuple[list[str], list[tuple[str, str]]]:

    try:
        await _git(target, "apply", "--whitespace=nowarn", "-", stdin=patch.encode())
        return await changed_files(worktree), []
    except WorktreeError:
        pass  # fall through to the per-file pass, which reports precisely

    applied: list[str] = []
    skipped: list[tuple[str, str]] = []
    for path, piece in _split_patch(patch):
        try:
            await _git(target, "apply", "--whitespace=nowarn", "-", stdin=piece.encode())
            applied.append(path)
        except WorktreeError as exc:
            # First line of git's complaint -- the reason, not the essay.
            reason = str(exc).splitlines()[0][:200] if str(exc) else "did not apply"
            skipped.append((path, reason))
    if not applied and skipped:
        raise WorktreeError(
            "none of the subagent's changes applied cleanly: "
            + "; ".join(f"{p} ({r})" for p, r in skipped[:5])
        )
    return applied, skipped


def _split_patch(patch: str) -> list[tuple[str, str]]:
    """One (path, patch-text) per file in a unified diff.

    Split on ``diff --git`` boundaries -- the one marker every entry starts with,
    binary entries included. The path is taken from the ``b/`` side, which is the name
    the change lands under (renames and creations both report the destination).
    """
    pieces: list[tuple[str, str]] = []
    current: list[str] = []
    path = ""
    for line in patch.splitlines(keepends=True):
        if line.startswith("diff --git "):
            if current and path:
                pieces.append((path, "".join(current)))
            current = [line]
            # `diff --git a/x b/x` -- the b-side, unquoted form. Quoted paths (spaces,
            # unicode) keep their quotes; git apply accepts the piece either way and
            # the path is only used for reporting.
            parts = line.split(" b/", 1)
            path = parts[1].strip().strip('"') if len(parts) == 2 else line.strip()
        elif current:
            current.append(line)
    if current and path:
        pieces.append((path, "".join(current)))
    return pieces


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
