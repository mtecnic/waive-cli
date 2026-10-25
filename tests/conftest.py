"""Shared fixtures.

Hard rule: no test may read or write the real ``~/.ramp``. Every test that touches
state gets a tmp home via the autouse ``isolated_home`` fixture below.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest

from ramp.agent.loop import AgentLoop
from ramp.config.schema import Config, PermissionConfig, ProviderConfig
from ramp.context.builder import ContextBuilder
from ramp.file.concurrency import FileStateCache
from ramp.permission.manager import PermissionManager
from ramp.provider.cache import DiscoveryResult
from ramp.provider.endpoint import ModelInfo
from ramp.provider.registry import ProviderRegistry
from ramp.session.store import SessionStore
from ramp.terminal import TerminalSession
from ramp.tool.base import ToolContext
from ramp.tool.registry import ToolRegistry
from ramp.util.log import reset_logging_for_tests
from tests.scripted import ScriptedProvider


@pytest.fixture(autouse=True)
def isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Point RAMP_HOME at a tmp dir and strip inherited RAMP_* vars.

    Stripping matters: a developer with RAMP_AGENT__MAX_ITERATIONS exported would
    otherwise silently change what the config tests assert.
    """
    for key in [k for k in os.environ if k.startswith("RAMP_")]:
        monkeypatch.delenv(key, raising=False)

    home = tmp_path / "ramp-home"
    home.mkdir()
    monkeypatch.setenv("RAMP_HOME", str(home))
    reset_logging_for_tests()
    yield home
    reset_logging_for_tests()


@pytest.fixture(autouse=True)
def default_registry_config() -> Iterator[None]:
    """Put the process-wide tool registry's config back after every test.

    `Runtime.create` assigns `default_registry().config`, which is right for a process
    with one runtime and leaks between tests: a `packs: [shell]` runtime in
    test_packs left `available()` returning only `terminal` for whatever ran next, and
    test_web's plan-mode check failed on 3.11 in CI under one random order.
    """
    from ramp.tool.registry import default_registry

    registry = default_registry()
    saved = registry.config
    yield
    registry.config = saved


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    """An empty project directory, distinct from the ramp home."""
    ws = tmp_path / "workspace"
    ws.mkdir()
    return ws


@pytest.fixture
async def harness(tmp_path: Path, workspace: Path):  # type: ignore[no-untyped-def]
    store = SessionStore(tmp_path / "s.db")
    await store.open()

    registry = ToolRegistry()
    registry.discover()

    # `all`: scripted turns run commands like `rm -rf` and `git push` to test the
    # loop, not the permission layer; without this every finding would ask.
    permission = PermissionManager(PermissionConfig(mode="auto", accept_findings=["all"]))
    terminal = TerminalSession.create(tmp_path / "proc-logs")
    tool_context = ToolContext(
        session_id="s1",
        workdir=workspace,
        permission=permission,
        file_state=FileStateCache(),
        terminal=terminal,
    )

    def build(provider: ScriptedProvider, **kwargs: object) -> AgentLoop:
        client = httpx.AsyncClient(transport=httpx.MockTransport(provider.handler))
        config = Config(providers=[ProviderConfig(name="test", url="http://test.lan")])
        providers = ProviderRegistry(config, tmp_path / "cache")
        providers._endpoints["test"]._client = client  # serve scripted bytes
        providers._discovered["test"] = DiscoveryResult(
            address="http://test.lan",
            healthy=True,
            models=[ModelInfo(id="test", context_window=100000)],
        )
        return AgentLoop(
            store=store,
            registry=registry,
            providers=providers,
            context_builder=ContextBuilder(workdir=workspace),
            tool_context=tool_context,
            model_ref="test/test",
            **kwargs,  # type: ignore[arg-type]
        )

    yield store, build, workspace
    await terminal.shutdown()
    await store.close()
