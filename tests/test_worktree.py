"""Disposable worktrees for writing subagents.

The cancel path gets the most attention here, deliberately. A worktree that outlives the
agent that owned it is not a cosmetic problem: `git worktree add` refuses a path that
already exists, so one stranded directory makes every later delegation with the same
name fail, and the administrative entry keeps the name reserved even after someone
deletes the directory by hand.

These tests drive real git. There is no meaningful way to mock it -- the whole module is
an assertion about what git does with a detached worktree and a hand-written tree object.
"""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path

import pytest

from ramp.agent.checkpoint import GitCheckpointer
from ramp.agent.worktree import (
    Worktree,
    WorktreeError,
    changed_files,
    create,
    diff,
    git_dir,
    remove,
)


def git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True,
        text=True,
        check=True,
    ).stdout


@pytest.fixture
def repo(workspace: Path) -> Path:
    git(workspace, "init", "-q", "-b", "main")
    git(workspace, "config", "user.email", "test@example.invalid")
    git(workspace, "config", "user.name", "Test")
    (workspace / "committed.py").write_text("original\n")
    (workspace / ".gitignore").write_text(".venv/\n")
    git(workspace, "add", "-A")
    git(workspace, "commit", "-qm", "initial")
    return workspace


def worktree_paths(root: Path) -> list[str]:
    """What `git worktree list` actually reports, main checkout excluded."""
    lines = git(root, "worktree", "list", "--porcelain").splitlines()
    found = [line.split(" ", 1)[1] for line in lines if line.startswith("worktree ")]
    return [p for p in found if Path(p).resolve() != root.resolve()]


class TestSeeding:
    async def test_a_worktree_holds_the_parents_uncommitted_work(self, repo: Path) -> None:
        """Seeded from HEAD instead, a subagent would edit code that does not exist yet.
        ramp is on a dirty tree essentially all of the time."""
        (repo / "committed.py").write_text("edited but not committed\n")
        (repo / "brand_new.py").write_text("never added to git\n")

        wt = await create(repo, "s1")
        try:
            assert (wt.path / "committed.py").read_text() == "edited but not committed\n"
            assert (wt.path / "brand_new.py").read_text() == "never added to git\n"
        finally:
            await remove(wt)

    async def test_a_file_the_parent_deleted_is_absent(self, repo: Path) -> None:
        """`read-tree -u` alone would leave it behind; `--reset` is what deletes it."""
        (repo / "committed.py").unlink()

        wt = await create(repo, "s1")
        try:
            assert not (wt.path / "committed.py").exists()
        finally:
            await remove(wt)

    async def test_ignored_paths_do_not_come_along(self, repo: Path) -> None:
        """Copying ignored files per subagent would be gigabytes; they stay out."""
        (repo / ".gitignore").write_text(".venv/\nbuild/\n")
        (repo / "build").mkdir()
        (repo / "build" / "marker").write_text("x")

        wt = await create(repo, "s1")
        try:
            assert not (wt.path / "build").exists()
        finally:
            await remove(wt)

    async def test_dependency_dirs_are_linked_not_copied(self, repo: Path) -> None:
        """A writer with no `.venv` could not run the tests it was told to run."""
        (repo / ".venv").mkdir()
        (repo / ".venv" / "marker").write_text("x")

        wt = await create(repo, "s1")
        try:
            assert (wt.path / ".venv").is_symlink()
            assert (wt.path / ".venv" / "marker").read_text() == "x"
            assert wt.linked == (".venv",)
            (wt.path / ".venv" / "added").write_text("y")
            (wt.path / "new.py").write_text("z\n")
            assert await changed_files(wt) == ["new.py"], "the link is never in the diff"
        finally:
            await remove(wt)
        assert (repo / ".venv" / "marker").exists(), "removing the worktree keeps the parent's"

    async def test_the_parents_staged_changes_are_untouched(self, repo: Path) -> None:
        """Seeding uses a temporary index for exactly this reason."""
        (repo / "committed.py").write_text("staged\n")
        git(repo, "add", "committed.py")
        before = git(repo, "diff", "--cached", "--name-only")

        wt = await create(repo, "s1")
        try:
            assert git(repo, "diff", "--cached", "--name-only") == before
        finally:
            await remove(wt)

    async def test_the_parent_tree_is_not_disturbed(self, repo: Path) -> None:
        (repo / "committed.py").write_text("local edit\n")

        wt = await create(repo, "s1")
        try:
            assert (repo / "committed.py").read_text() == "local edit\n"
        finally:
            await remove(wt)


class TestIsolation:
    async def test_two_subagents_edit_the_same_file_without_colliding(
        self, repo: Path
    ) -> None:
        """The single reason this module exists."""
        one, two = await asyncio.gather(create(repo, "s1"), create(repo, "s2"))
        try:
            (one.path / "committed.py").write_text("from subagent one\n")
            (two.path / "committed.py").write_text("from subagent two\n")

            assert (one.path / "committed.py").read_text() == "from subagent one\n"
            assert (two.path / "committed.py").read_text() == "from subagent two\n"
            assert (repo / "committed.py").read_text() == "original\n"
        finally:
            await asyncio.gather(remove(one), remove(two))

    async def test_a_subagents_writes_never_reach_the_parent(self, repo: Path) -> None:
        wt = await create(repo, "s1")
        try:
            (wt.path / "new_file.py").write_text("x\n")
            assert not (repo / "new_file.py").exists()
        finally:
            await remove(wt)


class TestReportingTheWork:
    async def test_only_what_the_subagent_changed_is_reported(self, repo: Path) -> None:
        """The parent's own dirt was already there when the worktree was seeded. Using
        `git status` here would call all of it the subagent's work, because seeding
        resets the index to the seed tree."""
        (repo / "committed.py").write_text("parent was already editing this\n")

        wt = await create(repo, "s1")
        try:
            assert await changed_files(wt) == []

            (wt.path / "written.py").write_text("by the subagent\n")
            assert await changed_files(wt) == ["written.py"]
        finally:
            await remove(wt)

    async def test_a_created_file_appears_in_the_diff(self, repo: Path) -> None:
        """A plain `git diff` would miss it -- it is untracked."""
        wt = await create(repo, "s1")
        try:
            (wt.path / "created.py").write_text("brand new\n")
            patch = await diff(wt)

            assert "created.py" in patch
            assert "brand new" in patch
        finally:
            await remove(wt)

    async def test_a_deletion_is_reported(self, repo: Path) -> None:
        wt = await create(repo, "s1")
        try:
            (wt.path / "committed.py").unlink()
            assert await changed_files(wt) == ["committed.py"]
        finally:
            await remove(wt)

    async def test_doing_nothing_reports_nothing(self, repo: Path) -> None:
        wt = await create(repo, "s1")
        try:
            assert await changed_files(wt) == []
            assert await diff(wt) == ""
        finally:
            await remove(wt)


class TestCleanup:
    async def test_removal_leaves_no_directory_and_no_registration(
        self, repo: Path
    ) -> None:
        wt = await create(repo, "s1")
        assert worktree_paths(repo)

        await remove(wt)

        assert not wt.path.exists()
        assert worktree_paths(repo) == []

    async def test_a_dirty_worktree_is_still_removed(self, repo: Path) -> None:
        """`git worktree remove` refuses a dirty tree without --force, and a subagent's
        worktree is dirty by definition -- that is the point of it."""
        wt = await create(repo, "s1")
        (wt.path / "committed.py").write_text("modified\n")
        (wt.path / "untracked.py").write_text("also here\n")

        await remove(wt)

        assert not wt.path.exists()
        assert worktree_paths(repo) == []

    async def test_removing_twice_does_not_raise(self, repo: Path) -> None:
        """remove() is called from a finally, including on cancellation, where raising
        would replace the real reason the subagent stopped with a git error."""
        wt = await create(repo, "s1")
        await remove(wt)
        await remove(wt)

    async def test_removing_something_that_never_existed_does_not_raise(
        self, repo: Path
    ) -> None:
        await remove(Worktree(path=repo / "nope", root=repo, name="nope"))

    async def test_the_name_is_reusable_after_removal(self, repo: Path) -> None:
        """The failure this guards: a stranded administrative entry keeps the name
        reserved, so every later delegation with the same name fails even though the
        directory is gone."""
        await remove(await create(repo, "s1"))
        wt = await create(repo, "s1")
        await remove(wt)

    async def test_a_cancelled_subagent_strands_nothing(self, repo: Path) -> None:
        """The real shape: work is cancelled mid-flight and the finally must still run."""
        started = asyncio.Event()

        async def subagent() -> None:
            wt = await create(repo, "cancelled")
            try:
                started.set()
                await asyncio.sleep(3600)
            finally:
                await remove(wt)

        task = asyncio.create_task(subagent())
        await started.wait()
        assert worktree_paths(repo), "the worktree should exist while it runs"

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert worktree_paths(repo) == [], "a cancelled subagent stranded its worktree"

    async def test_a_failed_seed_removes_the_worktree_it_made(self, repo: Path) -> None:
        """create() is not allowed to half-succeed: a worktree with no files in it is
        worse than no worktree, because the subagent would happily work in it."""
        import ramp.agent.worktree as module

        real = module._git
        calls = {"n": 0}

        async def flaky(cwd: Path, *args: str, **kwargs: object) -> str:
            if args[0] == "read-tree" and "-u" in args:
                calls["n"] += 1
                raise WorktreeError("seeding blew up")
            return await real(cwd, *args, **kwargs)  # type: ignore[arg-type]

        module._git = flaky  # type: ignore[assignment]
        try:
            with pytest.raises(WorktreeError, match="seeding blew up"):
                await create(repo, "s1")
        finally:
            module._git = real  # type: ignore[assignment]

        assert calls["n"] == 1
        assert worktree_paths(repo) == []


class TestRefusals:
    async def test_a_plain_directory_is_refused(self, workspace: Path) -> None:
        with pytest.raises(WorktreeError, match="not a git work tree"):
            await create(workspace, "s1")

    async def test_a_repository_with_no_commits_is_refused(self, workspace: Path) -> None:
        """`git worktree add` needs a commit to detach from. Refusing with a sentence
        beats a git error about an unknown revision."""
        git(workspace, "init", "-q", "-b", "main")
        with pytest.raises(WorktreeError, match="no commits"):
            await create(workspace, "s1")

    async def test_an_occupied_name_is_refused(self, repo: Path) -> None:
        wt = await create(repo, "s1")
        try:
            with pytest.raises(WorktreeError, match="already exists"):
                await create(repo, "s1")
        finally:
            await remove(wt)

    async def test_failure_raises_rather_than_returning_nothing(self, repo: Path) -> None:
        """The checkpointer's helper returns None for every failure, which is right
        there and wrong here: a create() that quietly returned nothing would hand the
        subagent the parent's directory to write in."""
        with pytest.raises(WorktreeError):
            await create(repo / "does-not-exist", "s1")


class TestCheckpointingInsideAWorktree:
    async def test_the_git_dir_is_resolved_not_guessed(self, repo: Path) -> None:
        """In a worktree `.git` is a file containing `gitdir: …`, so `root / ".git"` is
        a path under a non-directory."""
        wt = await create(repo, "s1")
        try:
            assert (wt.path / ".git").is_file(), "the premise of this test"
            resolved = await git_dir(wt.path)

            assert resolved.is_dir()
            assert await GitCheckpointer(wt.path).git_dir() == resolved
        finally:
            await remove(wt)

    async def test_a_checkpoint_can_be_taken_and_restored_in_a_worktree(
        self, repo: Path
    ) -> None:
        """Without the gitdir fix every checkpoint here fails, which means a writing
        subagent has no undo at all."""
        wt = await create(repo, "s1")
        try:
            checkpointer = GitCheckpointer(wt.path)
            (wt.path / "work.py").write_text("first\n")
            checkpoint = await checkpointer.take("before")
            assert checkpoint is not None

            (wt.path / "work.py").write_text("second\n")
            restored = await checkpointer.restore(checkpoint)

            assert restored == ["work.py"]
            assert (wt.path / "work.py").read_text() == "first\n"
        finally:
            await remove(wt)

    async def test_the_checkpoint_index_lands_in_the_real_git_dir(
        self, repo: Path
    ) -> None:
        wt = await create(repo, "s1")
        try:
            checkpointer = GitCheckpointer(wt.path)
            await checkpointer.take("x")

            assert not (wt.path / ".git").is_dir()
            assert (await checkpointer.git_dir()).parent.name == "worktrees"
        finally:
            await remove(wt)
