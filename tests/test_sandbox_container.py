"""The container backend, against a fake `docker` that logs its argv and runs `exec`
locally -- the shape of every call is what is under test; a daemon is not needed."""

from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path

import pytest

from ramp.config.schema import PermissionConfig, SandboxConfig
from ramp.permission.manager import PermissionManager
from ramp.sandbox import SandboxPolicy, choose
from ramp.sandbox.container import ContainerSandbox
from ramp.terminal import TerminalSession
from ramp.tool.base import ToolContext
from ramp.tool.registry import ToolRegistry

FAKE = r'''#!{python}
import json, os, sys
log = os.environ["FAKE_DOCKER_LOG"]
with open(log, "a") as f:
    f.write(json.dumps(sys.argv[1:]) + "\n")
args = sys.argv[1:]
if args[0] == "run":
    print("fake-container-id")
    sys.exit(0)
if args[0] in ("rm",):
    sys.exit(0)
if args[0] == "exec":
    rest = args[1:]
    cwd, env = None, {{"PATH": os.environ["PATH"]}}
    while rest and rest[0].startswith("-"):
        flag = rest.pop(0)
        if flag == "-w":
            cwd = rest.pop(0)
        elif flag == "-e":
            key, _, value = rest.pop(0).partition("=")
            env[key] = value
    rest.pop(0)  # the container name
    if cwd:
        os.chdir(cwd)
    os.execvpe(rest[0], rest, env)
sys.exit(2)
'''


@pytest.fixture
def docker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "docker"
    fake.write_text(FAKE.format(python=sys.executable))
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    log = tmp_path / "docker.log"
    monkeypatch.setenv("FAKE_DOCKER_LOG", str(log))
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    return log


def calls(log: Path) -> list[list[str]]:
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


@pytest.fixture
def sandbox(docker: Path, workspace: Path, tmp_path: Path) -> ContainerSandbox:
    state = tmp_path / "state"
    policy = SandboxPolicy(protected=None, roots=(state,), home=tmp_path / "home")
    state.mkdir()
    box, _ = choose(
        SandboxConfig(backend="container", container={"image": "ramp-test:1", "runtime": "docker"}),  # type: ignore[arg-type]
        policy, workspace=workspace, state_root=state, platform="linux",
    )
    assert isinstance(box, ContainerSandbox)
    return box


async def run(session: TerminalSession, workdir: Path, command: str, **extra: object):  # type: ignore[no-untyped-def]
    tools = ToolRegistry()
    tools.discover()
    context = ToolContext(
        session_id="s1", workdir=workdir,
        permission=PermissionManager(PermissionConfig(mode="auto")), terminal=session,
    )
    return await tools.execute("terminal", {"command": command, **extra}, context)


async def test_one_container_per_runtime_with_the_workspace_at_its_own_path(sandbox: ContainerSandbox, docker: Path, workspace: Path, tmp_path: Path) -> None:
    session = TerminalSession.create(tmp_path / "state" / "s1", sandbox=sandbox)
    first = await run(session, workspace, "echo one")
    second = await run(session, workspace, "echo two")
    assert "one" in first.content and "two" in second.content
    assert first.metadata["sandbox"] == "container"

    runs = [c for c in calls(docker) if c[0] == "run"]
    assert len(runs) == 1, "started once, not per command"
    [run_argv] = runs
    for flag in ("--cap-drop", "ALL", "--security-opt", "no-new-privileges", "ramp-test:1"):
        assert flag in run_argv
    ws = str(workspace.resolve())
    assert f"{ws}:{ws}" in run_argv
    await session.shutdown()
    await sandbox.close()
    assert ["rm", "-f", sandbox.container] in calls(docker)


async def test_exec_carries_cwd_portable_env_and_a_pidfile(sandbox: ContainerSandbox, docker: Path, workspace: Path, tmp_path: Path) -> None:
    session = TerminalSession.create(tmp_path / "state" / "s1", sandbox=sandbox)
    (workspace / "sub").mkdir()
    await run(session, workspace, "cd sub && export KEEP=1")
    result = await run(session, workspace, "pwd; echo $KEEP")
    assert "/sub" in result.content and "1" in result.content, "shell state persists through the mounted state dir"

    execs = [c for c in calls(docker) if c[0] == "exec"]
    last = execs[-1]
    assert last[last.index("-w") + 1].endswith("/sub")
    env_flags = [last[i + 1] for i, a in enumerate(last) if a == "-e"]
    assert not any(e.startswith(("PATH=", "HOME=")) for e in env_flags), "host PATH and HOME never cross"
    assert "setsid" in last and any(a.endswith(".pid") for a in last)
    await session.shutdown()


async def test_a_timeout_kills_the_group_inside_the_container(sandbox: ContainerSandbox, docker: Path, workspace: Path, tmp_path: Path) -> None:
    session = TerminalSession.create(tmp_path / "state" / "s1", sandbox=sandbox)
    result = await run(session, workspace, "sleep 30", timeout=1)
    assert result.metadata["timed_out"]
    kills = [c for c in calls(docker) if c[:2] == ["exec", sandbox.container] and "kill" in c]
    assert kills and kills[0][2:4] == ["kill", "-TERM"], "a killed docker exec client would leave the command running"
    await session.shutdown()
