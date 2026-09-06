"""The session scratch directory: the one place to write that is outside the workspace.

Before it existed, working notes, probe scripts and generated data had nowhere to go but
the user's tree -- PLAN.md and DEVLOG.md had to be gitignored, a subagent's throwaway
script joined its diff unless the ignore rules caught it, and the prompt papered over the
gap with "no scratch notes". The directory sits under the cache dir, so a delegation diff
cannot contain it by construction rather than by filter.
"""

from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

import pytest

from ramp.agent.worktree import changed_files, create, remove
from ramp.config.schema import Config, PermissionConfig
from ramp.context.builder import ContextBuilder
from ramp.error.types import ToolError
from ramp.file.concurrency import FileStateCache
from ramp.file.output_store import prune_scratch
from ramp.permission.manager import PermissionManager
from ramp.tool.base import ToolContext
from ramp.tool.builtin.list_dir import ListDirInput, ListDirTool
from ramp.tool.builtin.read_file import ReadFileInput, ReadFileTool
from ramp.tool.builtin.write_file import WriteFileInput, WriteFileTool


def git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), *args], capture_output=True, text=True, check=True
    ).stdout


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    git(root, "config", "user.email", "test@example.invalid")
    git(root, "config", "user.name", "Test")
    (root / "committed.py").write_text("original\n")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "initial")
    return root


@pytest.fixture
def scratch(tmp_path: Path) -> Path:
    path = tmp_path / "cache" / "scratch" / "s1"
    path.mkdir(parents=True)
    return path


def context(workdir: Path, scratch: Path, *, read_only: bool = False) -> ToolContext:
    return ToolContext(
        session_id="s1",
        workdir=workdir,
        permission=PermissionManager(PermissionConfig(mode="auto")),
        config=Config(),
        file_state=FileStateCache(),
        read_roots=(scratch,),
        scratch_dir=scratch,
        read_only=read_only,
    )


class TestWritingOutsideTheWorkspace:
    async def test_a_scratch_write_never_reaches_the_delegation_diff(
        self, repo: Path, scratch: Path
    ) -> None:
        """A writing subagent's workdir is a worktree; what it writes to scratch lands,
        and only the workspace edit is what the parent is handed."""
        wt = await create(repo, "s1")
        try:
            ctx = context(wt.path, scratch)
            note = await WriteFileTool().run(
                WriteFileInput(path=str(scratch / "notes.md"), content="probe result\n"), ctx
            )
            assert not note.is_error
            await WriteFileTool().run(WriteFileInput(path="real.py", content="x = 1\n"), ctx)

            assert (scratch / "notes.md").read_text() == "probe result\n"
            assert await changed_files(wt) == ["real.py"]
        finally:
            await remove(wt)
        assert git(repo, "status", "--porcelain") == "", "the parent's tree is untouched"

    async def test_anywhere_else_outside_is_still_refused(
        self, tmp_path: Path, scratch: Path
    ) -> None:
        workspace = tmp_path / "ws"
        workspace.mkdir()
        elsewhere = tmp_path / "elsewhere.txt"

        with pytest.raises(ToolError):
            await WriteFileTool().run(
                WriteFileInput(path=str(elsewhere), content="no\n"), context(workspace, scratch)
            )
        assert not elsewhere.exists()

    async def test_plan_mode_allows_scratch_and_still_protects_the_workspace(
        self, tmp_path: Path, scratch: Path
    ) -> None:
        workspace = tmp_path / "ws"
        workspace.mkdir()
        ctx = context(workspace, scratch, read_only=True)

        allowed = await WriteFileTool().run(
            WriteFileInput(path=str(scratch / "findings.md"), content="- a\n"), ctx
        )
        assert not allowed.is_error
        with pytest.raises(ToolError):
            await WriteFileTool().run(WriteFileInput(path="src.py", content="x\n"), ctx)
        assert not (workspace / "src.py").exists()

    async def test_scratch_can_be_read_back_and_listed(
        self, tmp_path: Path, scratch: Path
    ) -> None:
        workspace = tmp_path / "ws"
        workspace.mkdir()
        (scratch / "data.txt").write_text("42\n")
        ctx = context(workspace, scratch)

        read = await ReadFileTool().run(ReadFileInput(path=str(scratch / "data.txt")), ctx)
        assert "42" in read.content
        listed = await ListDirTool().run(ListDirInput(path=str(scratch)), ctx)
        assert "data.txt" in listed.content


class TestTheModelIsTold:
    async def test_the_prompt_names_the_directory(self, tmp_path: Path, scratch: Path) -> None:
        prompt = await ContextBuilder(workdir=tmp_path, scratch_dir=scratch).build("task")
        assert f"Scratch directory: {scratch}" in prompt

    async def test_no_directory_means_no_promise(self, tmp_path: Path) -> None:
        prompt = await ContextBuilder(workdir=tmp_path).build("task")
        assert "Scratch directory" not in prompt


class TestPruning:
    def test_stale_sessions_go_and_fresh_ones_stay(self, tmp_path: Path) -> None:
        root = tmp_path / "scratch"
        old, new = root / "old", root / "new"
        old.mkdir(parents=True)
        new.mkdir()
        (old / "a.txt").write_text("x")
        (new / "b.txt").write_text("y")
        stale = time.time() - 30 * 86400
        os.utime(old / "a.txt", (stale, stale))
        os.utime(old, (stale, stale))

        assert prune_scratch(root, max_age=7 * 86400) == 1
        assert not old.exists()
        assert (new / "b.txt").exists()

    def test_one_recent_file_keeps_the_whole_session(self, tmp_path: Path) -> None:
        root = tmp_path / "scratch"
        session = root / "s"
        session.mkdir(parents=True)
        (session / "old.txt").write_text("x")
        (session / "fresh.txt").write_text("y")
        stale = time.time() - 30 * 86400
        os.utime(session / "old.txt", (stale, stale))
        os.utime(session, (stale, stale))

        assert prune_scratch(root, max_age=7 * 86400) == 0
        assert (session / "old.txt").exists()

    def test_a_missing_root_is_nothing_to_do(self, tmp_path: Path) -> None:
        assert prune_scratch(tmp_path / "absent") == 0
