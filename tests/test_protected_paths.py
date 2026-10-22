"""Files no tool may touch, in any mode.

Before this, the file tools and the shell would read `.env`, `~/.ssh/id_rsa` or the
session database on request, and a single `bash` grant covered `cat .env`. The
registry here is consulted by every file tool and by the shell classifier, so the two
cannot disagree, and rules cannot lift it -- only `permission.unprotect` can.
"""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from ramp.config.schema import Config, PermissionConfig
from ramp.file.concurrency import FileStateCache
from ramp.permission import protected
from ramp.permission.manager import PermissionManager
from ramp.tool.base import ToolContext
from ramp.tool.registry import ToolRegistry


@pytest.fixture
def home(tmp_path: Path) -> Path:
    path = tmp_path / "home"
    (path / ".ssh").mkdir(parents=True)
    (path / ".ssh" / "id_rsa").write_text("-----BEGIN OPENSSH PRIVATE KEY-----\n")
    (path / ".ssh" / "config").write_text("Host *\n")
    return path


@pytest.fixture
def ramp_home(tmp_path: Path) -> Path:
    path = tmp_path / "ramp-home"
    (path / "profiles" / "default").mkdir(parents=True)
    (path / "config.yaml").write_text("model: {}\n")
    (path / "profiles" / "default" / "sessions.db-wal").write_bytes(b"")
    return path


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    path = tmp_path / "ws"
    path.mkdir()
    (path / ".env").write_text("TOKEN=abc123secret\n")
    (path / ".env.example").write_text("TOKEN=\n")
    (path / "sub").mkdir()
    (path / "sub" / ".env.local").write_text("X=1\n")
    (path / ".git").mkdir()
    (path / ".git" / "config").write_text("[core]\n")
    (path / "main.py").write_text("print('hi')\n")
    return path


@pytest.fixture
def registry(home: Path, ramp_home: Path) -> protected.ProtectedPaths:
    return protected.build(home=home, ramp_home=ramp_home)


class TestTheRegistry:
    def test_env_files_are_secrets_anywhere(self, registry, workspace: Path) -> None:
        for rel in (".env", "sub/.env.local"):
            assert registry.classify(workspace / rel, workdir=workspace) == "secret", rel

    def test_env_example_is_exempt(self, registry, workspace: Path) -> None:
        assert registry.classify(workspace / ".env.example", workdir=workspace) is None

    def test_home_anchored_entries_use_the_given_home(self, registry, home: Path, workspace: Path) -> None:
        assert registry.classify(home / ".ssh" / "id_rsa", workdir=workspace) == "secret"
        assert registry.classify(home / ".ssh" / "config", workdir=workspace) == "secret"

    def test_a_directory_pattern_covers_the_directory_itself(self, registry, home: Path, workspace: Path) -> None:
        assert registry.classify(home / ".ssh", workdir=workspace) == "secret"

    def test_git_internals_are_guarded_not_secret(self, registry, workspace: Path) -> None:
        assert registry.classify(workspace / ".git" / "config", workdir=workspace) == "guarded"
        assert registry.refusal(workspace / ".git" / "config", "read", workdir=workspace) is None
        assert registry.refusal(workspace / ".git" / "config", "write", workdir=workspace)

    def test_ramp_config_and_session_db_are_guarded(self, registry, ramp_home: Path, workspace: Path) -> None:
        assert registry.classify(ramp_home / "config.yaml", workdir=workspace) == "guarded"
        db = ramp_home / "profiles" / "default" / "sessions.db-wal"
        assert registry.classify(db, workdir=workspace) == "guarded"

    def test_symlinks_are_resolved_before_matching(self, registry, home: Path, workspace: Path) -> None:
        link = workspace / "innocent.txt"
        os.symlink(home / ".ssh" / "id_rsa", link)
        assert registry.classify(link, workdir=workspace) == "secret"

    def test_dotdot_is_normalised(self, registry, workspace: Path) -> None:
        assert registry.classify(workspace / "sub" / ".." / ".env", workdir=workspace) == "secret"

    def test_a_secret_at_the_end_of_a_long_path_is_found_in_one_pass(self, workspace: Path) -> None:
        """Past PATH_MAX a path is judged by its spelling, so the shell judge hands this
        paths of any length -- an inline script is a path operand. The workspace-relative
        candidate came from `Path.relative_to`, which built every parent: 6 s at this
        depth, on the event loop. One pattern keeps the matching out of the measurement."""
        registry = protected.ProtectedPaths(secret=("**/.env",), guarded=(), exempt=())
        deep = workspace / Path(*["a"] * 40_000) / ".env"
        started = time.monotonic()
        assert registry.classify(deep, workdir=workspace) == "secret"
        assert time.monotonic() - started < 2.0

    def test_ordinary_files_are_not_protected(self, registry, workspace: Path) -> None:
        assert registry.classify(workspace / "main.py", workdir=workspace) is None

    def test_protect_widens(self, home: Path, ramp_home: Path, workspace: Path) -> None:
        config = Config(permission=PermissionConfig(protect=["**/secrets.yaml"]))
        reg = protected.build(config, home=home, ramp_home=ramp_home)
        assert reg.classify(workspace / "secrets.yaml", workdir=workspace) == "secret"

    def test_unprotect_narrows(self, home: Path, ramp_home: Path, workspace: Path) -> None:
        config = Config(permission=PermissionConfig(unprotect=["**/.env"]))
        reg = protected.build(config, home=home, ramp_home=ramp_home)
        assert reg.classify(workspace / ".env", workdir=workspace) is None
        assert reg.classify(workspace / "sub" / ".env.local", workdir=workspace) == "secret"

    def test_refusals_are_static_and_name_the_way_out(self, registry, workspace: Path) -> None:
        text = registry.refusal(workspace / ".env", "read", workdir=workspace)
        assert text and ".env" not in text and "unprotect" in text and "example" in text

    def test_rg_excludes_cover_secrets_under_the_root(self, registry, workspace: Path) -> None:
        globs = registry.rg_excludes(workspace)
        assert "!.env" in globs and "!.env.*" in globs
        assert all(g.startswith("!") for g in globs), "a positive glob would whitelist"


def context(workspace: Path, registry: protected.ProtectedPaths, mode: str, *, read_only: bool = False) -> ToolContext:
    return ToolContext(
        session_id="s1",
        workdir=workspace,
        permission=PermissionManager(PermissionConfig(mode=mode), non_interactive=True),  # type: ignore[arg-type]
        config=Config(),
        file_state=FileStateCache(),
        protected=registry,
        read_only=read_only,
    )


@pytest.fixture
def tools() -> ToolRegistry:
    reg = ToolRegistry()
    reg.discover()
    return reg


@pytest.mark.parametrize("mode", ["safe", "dev", "auto"])
class TestFileTools:
    async def test_read_file_refuses_a_secret_and_its_content_never_appears(
        self, tools: ToolRegistry, registry, workspace: Path, mode: str
    ) -> None:
        result = await tools.execute("read_file", {"path": ".env"}, context(workspace, registry, mode))
        assert result.is_error
        assert "abc123secret" not in result.content
        assert "protected" in result.content

    async def test_read_file_allows_env_example(
        self, tools: ToolRegistry, registry, workspace: Path, mode: str
    ) -> None:
        result = await tools.execute("read_file", {"path": ".env.example"}, context(workspace, registry, mode))
        assert not result.is_error and "TOKEN=" in result.content

    async def test_write_file_leaves_a_secret_byte_identical(
        self, tools: ToolRegistry, registry, workspace: Path, mode: str
    ) -> None:
        before = (workspace / ".env").read_bytes()
        result = await tools.execute(
            "write_file", {"path": ".env", "content": "TOKEN=new\n"}, context(workspace, registry, mode)
        )
        assert result.is_error
        assert (workspace / ".env").read_bytes() == before

    async def test_write_file_does_not_create_a_secret(
        self, tools: ToolRegistry, registry, workspace: Path, mode: str
    ) -> None:
        result = await tools.execute(
            "write_file", {"path": "deploy/.env.prod", "content": "K=v\n"}, context(workspace, registry, mode)
        )
        assert result.is_error
        assert not (workspace / "deploy" / ".env.prod").exists()

    async def test_patch_refuses_identically(
        self, tools: ToolRegistry, registry, workspace: Path, mode: str
    ) -> None:
        before = (workspace / ".env").read_bytes()
        result = await tools.execute(
            "patch",
            {"path": ".env", "edits": [{"old_string": "abc123secret", "new_string": "x"}]},
            context(workspace, registry, mode),
        )
        assert result.is_error
        assert (workspace / ".env").read_bytes() == before

    async def test_guarded_files_can_be_read_but_not_written(
        self, tools: ToolRegistry, registry, workspace: Path, mode: str
    ) -> None:
        ctx = context(workspace, registry, mode)
        ctx.allow_outside_workspace = True
        read = await tools.execute("read_file", {"path": ".git/config"}, ctx)
        assert not read.is_error, read.content
        write = await tools.execute("write_file", {"path": ".git/config", "content": "x"}, ctx)
        assert write.is_error and (workspace / ".git" / "config").read_text() == "[core]\n"

    async def test_search_files_never_prints_secret_contents(
        self, tools: ToolRegistry, registry, workspace: Path, mode: str
    ) -> None:
        result = await tools.execute(
            "search_files", {"pattern": "abc123secret|TOKEN=", "path": "."}, context(workspace, registry, mode)
        )
        assert "abc123secret" not in result.content
        assert "TOKEN=" not in result.content or ".env.example" in result.content

    async def test_search_rooted_in_a_secret_dir_is_refused(
        self, tools: ToolRegistry, registry, workspace: Path, home: Path, mode: str
    ) -> None:
        ctx = context(workspace, registry, mode)
        ctx.allow_outside_workspace = True
        result = await tools.execute("search_files", {"pattern": "Host", "path": str(home / ".ssh")}, ctx)
        assert result.is_error and "Host *" not in result.content

    async def test_list_dir_refuses_a_secret_directory(
        self, tools: ToolRegistry, registry, workspace: Path, home: Path, mode: str
    ) -> None:
        ctx = context(workspace, registry, mode)
        ctx.allow_outside_workspace = True
        result = await tools.execute("list_dir", {"path": str(home / ".ssh"), "all": True}, ctx)
        assert result.is_error and "id_rsa" not in result.content


class TestNothingLiftsIt:
    async def test_an_explicit_auto_rule_does_not_lift_protection(
        self, tools: ToolRegistry, registry, workspace: Path
    ) -> None:
        from ramp.config.schema import PermissionRuleConfig

        config = PermissionConfig(
            mode="auto",
            rules=[PermissionRuleConfig(action="read", path_pattern="**/.env", policy="auto")],
        )
        ctx = ToolContext(
            session_id="s1", workdir=workspace, config=Config(),
            permission=PermissionManager(config, non_interactive=True),  # type: ignore[arg-type]
            file_state=FileStateCache(), protected=registry,
        )
        result = await tools.execute("read_file", {"path": ".env"}, ctx)
        assert result.is_error and "abc123secret" not in result.content

    async def test_plan_mode_is_no_exception(self, tools: ToolRegistry, registry, workspace: Path) -> None:
        result = await tools.execute(
            "read_file", {"path": ".env"}, context(workspace, registry, "plan", read_only=True)
        )
        assert result.is_error and "abc123secret" not in result.content

    async def test_a_bare_context_is_still_protected(self, tools: ToolRegistry, workspace: Path) -> None:
        """No registry configured means the defaults, not nothing."""
        ctx = ToolContext(
            session_id="s1", workdir=workspace, config=Config(),
            permission=PermissionManager(PermissionConfig(mode="auto"), non_interactive=True),  # type: ignore[arg-type]
            file_state=FileStateCache(),
        )
        result = await tools.execute("read_file", {"path": ".env"}, ctx)
        assert result.is_error and "abc123secret" not in result.content


class TestRenames:
    async def test_code_intel_rename_skips_protected_targets(
        self, tools: ToolRegistry, registry, workspace: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """jedi will never propose `.env`, but a rename proposal is a dict of paths and
        the write loop must refuse a protected one however it got there."""
        from types import SimpleNamespace

        from ramp.tool.builtin import code_intel as tool_module

        (workspace / "main.py").write_text("old = 1\nprint(old)\n")
        before = (workspace / ".env").read_bytes()

        def fake_rename(workdir, path, line, column, new_name):  # type: ignore[no-untyped-def]
            return SimpleNamespace(
                new_contents={
                    workspace / "main.py": "new = 1\nprint(new)\n",
                    workspace / ".env": "TOKEN=renamed\n",
                },
                diff="",
                occurrences=2,
                files=2,
            )

        monkeypatch.setattr(tool_module.code_intel, "rename", fake_rename)
        result = await tools.execute(
            "code_intel",
            {"action": "rename", "path": "main.py", "line": 1, "symbol": "old", "new_name": "new"},
            context(workspace, registry, "auto"),
        )
        assert not result.is_error, result.content
        assert (workspace / "main.py").read_text() == "new = 1\nprint(new)\n"
        assert (workspace / ".env").read_bytes() == before
        assert "SKIPPED" in result.content
