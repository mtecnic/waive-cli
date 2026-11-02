"""`sandbox.network: allowlist`: the command's own network namespace, with ramp's
proxy as the only way out, to listed hosts only."""

from __future__ import annotations

import asyncio
import http.server
import threading
from pathlib import Path

import pytest

from ramp.config.schema import _DEFAULT_ALLOW, PermissionConfig, SandboxConfig
from ramp.permission.manager import PermissionManager
from ramp.sandbox import SandboxPolicy, SandboxUnavailable, choose
from ramp.sandbox import bwrap as bwrap_module
from ramp.sandbox.bwrap import Bubblewrap
from ramp.sandbox.proxy import DEFAULT_ALLOW, EgressProxy, allowed
from ramp.terminal import TerminalSession
from ramp.tool.base import ToolContext
from ramp.tool.registry import ToolRegistry


@pytest.mark.parametrize(
    ("host", "rules", "ok"),
    [
        ("github.com", ("github.com",), True),
        ("api.github.com", ("*.github.com",), True),
        ("github.com", ("*.github.com",), False),
        ("evil-github.com", ("*.github.com",), False),
        ("GitHub.COM.", ("github.com",), True),
        ("anything", ("*",), True),
        ("example.org", ("github.com",), False),
    ],
)
def test_allow_rules(host: str, rules: tuple[str, ...], ok: bool) -> None:
    assert allowed(host, rules) is ok


def test_loopback_needs_to_be_named(tmp_path: Path) -> None:
    proxy = EgressProxy(tmp_path / "s", ("*",))
    assert not proxy.permits("127.0.0.1") and not proxy.permits("localhost")
    assert EgressProxy(tmp_path / "s", ("127.0.0.1",)).permits("127.0.0.1")


def test_the_config_default_is_the_proxy_default() -> None:
    assert tuple(_DEFAULT_ALLOW) == DEFAULT_ALLOW


@pytest.mark.parametrize("backend", ["container", "seatbelt"])
def test_other_backends_refuse_an_allowlist_rather_than_ignore_it(backend: str, tmp_path: Path) -> None:
    with pytest.raises(SandboxUnavailable, match="allowlist"):
        choose(SandboxConfig(backend=backend, network="allowlist"), SandboxPolicy(protected=None),  # type: ignore[arg-type]
               workspace=tmp_path, state_root=tmp_path, platform="darwin")


needs_bwrap = pytest.mark.skipif(bwrap_module.probe() is not None, reason="bubblewrap cannot run here")


class _Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture
def web(tmp_path: Path):  # type: ignore[no-untyped-def]
    root = tmp_path / "site"
    root.mkdir()
    (root / "index.html").write_text("hello from the host\n")
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), lambda *a: _Quiet(*a, directory=str(root)))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server.server_address[1]
    server.shutdown()


@needs_bwrap
class TestForReal:
    @pytest.fixture
    async def session(self, tmp_path: Path):  # type: ignore[no-untyped-def]
        state = tmp_path / "state"
        state.mkdir()
        proxy = EgressProxy(state / "egress.sock", ("127.0.0.1",))
        await proxy.start()
        policy = SandboxPolicy(protected=None, roots=(state,), home=tmp_path / "home")
        s = TerminalSession.create(state / "logs", sandbox=Bubblewrap(policy, proxy_socket=proxy.socket_path))
        yield s, proxy
        await s.shutdown()
        await proxy.close()

    @staticmethod
    async def run(session: TerminalSession, workspace: Path, command: str):  # type: ignore[no-untyped-def]
        tools = ToolRegistry()
        tools.discover()
        context = ToolContext(
            session_id="s1", workdir=workspace, terminal=session,
            permission=PermissionManager(PermissionConfig(mode="auto", accept_findings=["all"])),
        )
        return await tools.execute("terminal", {"command": command, "timeout": 30}, context)

    async def test_an_allowed_host_is_reached_through_the_proxy(self, session, workspace: Path, web: int) -> None:  # type: ignore[no-untyped-def]
        session, _ = session
        # The proxy explicitly: NO_PROXY sends 127.0.0.1 direct, which is the sandbox's
        # own loopback -- the point of the isolation.
        fetch = (
            "import os, urllib.request as u; "
            "o = u.build_opener(u.ProxyHandler({'http': os.environ['HTTP_PROXY']})); "
            f"print(o.open('http://127.0.0.1:{web}/').read().decode())"
        )
        result = await self.run(session, workspace, f'NO_PROXY= no_proxy= python3 -c "{fetch}"')
        assert "hello from the host" in result.content, result.content

    async def test_a_host_off_the_list_is_refused_and_the_model_told(self, session, workspace: Path) -> None:  # type: ignore[no-untyped-def]
        session, proxy = session
        result = await self.run(session, workspace, "python3 -c \"import urllib.request;urllib.request.urlopen('http://example.invalid/')\"")
        assert result.is_error
        assert "sandbox.network_allow" in result.content
        assert "example.invalid" in proxy.denied

    async def test_nothing_leaves_without_the_proxy(self, session, workspace: Path, web: int) -> None:  # type: ignore[no-untyped-def]
        """Direct to the host's port: the sandbox's own loopback has nothing there."""
        session, _ = session
        result = await self.run(session, workspace, f"python3 -c \"import socket;socket.create_connection(('127.0.0.1', {web}), timeout=3)\"")
        assert result.is_error and "refused" in result.content.lower()

    async def test_the_exit_code_comes_through_the_bridge(self, session, workspace: Path) -> None:  # type: ignore[no-untyped-def]
        session, _ = session
        result = await self.run(session, workspace, "exit 7")
        assert result.metadata["exit_code"] == 7
        await asyncio.sleep(0)
