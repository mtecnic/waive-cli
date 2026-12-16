"""Fixtures for running an example the way its README says to.

`scripted_cli` is the seam most topic modules use: it materialises an example,
rewrites the home config so the only provider is the scripted `test` endpoint, and
patches `Runtime.create` so every CLI command -- driven through `CliRunner` -- lands
on `isolated_home` and talks to `httpx.MockTransport` serving recorded SSE bytes. The
fake sits below the SSE parser, as everywhere else in this suite.

Names here must not shadow `tests/conftest.py` (`isolated_home`, `workspace`,
`harness`); topic modules prefix their own fixtures with the topic slug.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from ramp.cli.runtime import Runtime
from ramp.mcp.client import MCPClient, MCPServerConfig
from ramp.provider.cache import DiscoveryResult
from ramp.provider.endpoint import ModelInfo
from tests.examples.corpus import front_matter, materialise, readme_of, with_test_provider
from tests.scripted import ScriptedProvider, text_turn

TEST_MODEL = ModelInfo(id="test", context_window=100000)


def _rewrite_config(home: Path) -> None:
    path = home / "config.yaml"
    text = path.read_text(encoding="utf-8") if path.is_file() else ""
    path.write_text(with_test_provider(text), encoding="utf-8")


def _patch_runtime_create(
    monkeypatch: pytest.MonkeyPatch,
    home: Path,
    handler: Callable[[httpx.Request], httpx.Response],
) -> None:
    """Every `Runtime.create` in the process lands on ``home`` and serves the `test`
    endpoint from ``handler``. The real registry, discovery cache and endpoint are
    built first; only the endpoint's HTTP client is swapped underneath."""
    original = Runtime.create

    async def create(*args: Any, **kwargs: Any) -> Runtime:
        kwargs.setdefault("home", home)
        runtime = await original(*args, **kwargs)
        endpoint = runtime.providers._endpoints.get("test")
        if endpoint is None:
            raise AssertionError(
                f"the config at {home / 'config.yaml'} has no `test` provider; "
                "was it rewritten through with_test_provider?"
            )
        previous = endpoint._client
        endpoint._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        await previous.aclose()
        runtime.providers._discovered["test"] = DiscoveryResult(
            address="http://test.lan", healthy=True, models=[TEST_MODEL]
        )
        return runtime

    monkeypatch.setattr(Runtime, "create", create)


@pytest.fixture
def scripted_cli(isolated_home: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[..., ScriptedProvider]:
    """`install(example, *bodies, workspace=...)` -> the ScriptedProvider that will
    answer the CLI's requests. Tests using it are plain `def`: `CliRunner` runs its
    own event loop, so an async test would nest one inside another."""

    def install(example: str, *bodies: bytes | httpx.Response, workspace: Path) -> ScriptedProvider:
        materialise(example, workspace, isolated_home)
        _rewrite_config(isolated_home)
        provider = ScriptedProvider(*bodies)
        _patch_runtime_create(monkeypatch, isolated_home, provider.handler)
        return provider

    return install


@pytest.fixture
def scripted_completer(isolated_home: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[..., list[dict[str, Any]]]:
    """`install(example, *answers, workspace=...)` -> the requests seen.

    For the mechanical completions (`waive memory distill`, `waive init`, suggestions)
    that are asked for without streaming: each answer is served whole as
    `choices[0].message.content`. A streaming request gets the same answer as a text
    turn, so one fixture can carry a whole command that mixes both.
    """

    def install(example: str, *answers: str, workspace: Path) -> list[dict[str, Any]]:
        materialise(example, workspace, isolated_home)
        _rewrite_config(isolated_home)
        queue = list(answers)
        seen: list[dict[str, Any]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/v1/models":
                return httpx.Response(200, json={"data": [{"id": "test", "max_model_len": 100000}]})
            if request.url.path == "/tokenize":
                return httpx.Response(200, json={"count": 100})
            payload = json.loads(request.content)
            if payload.get("max_tokens") == 1:
                # A session's prefix warm-up when it opens, not the command's completion.
                return httpx.Response(200, content=text_turn("."))
            seen.append(payload)
            text = queue.pop(0) if queue else "NOTHING"
            if payload.get("stream"):
                return httpx.Response(200, content=text_turn(text))
            return httpx.Response(
                200, json={"choices": [{"message": {"content": text}}], "usage": {}}
            )

        _patch_runtime_create(monkeypatch, isolated_home, handler)
        return seen

    return install


@pytest.fixture
def example_workspace(tmp_path: Path, isolated_home: Path) -> Callable[[str], Path]:
    """`make(name)` -> a directory holding the example's `workspace/`, its `home/`
    copied into the isolated home, and -- when the README's `needs` lists git -- a
    repository with one commit under the identity `t@example.invalid`."""

    def make(name: str) -> Path:
        ws = tmp_path / f"{name}-workspace"
        ws.mkdir(exist_ok=True)
        materialise(name, ws, isolated_home)
        if "git" in (front_matter(readme_of(name)).get("needs") or []):
            for command in (
                ["git", "init", "-q"],
                ["git", "config", "user.email", "t@example.invalid"],
                ["git", "config", "user.name", "t"],
                ["git", "config", "commit.gpgsign", "false"],
                ["git", "add", "-A"],
                ["git", "commit", "-qm", "initial", "--allow-empty"],
            ):
                subprocess.run(command, cwd=ws, check=True, capture_output=True)
        return ws

    return make


MCP_ECHO_TOOLS: list[dict[str, Any]] = [
    {
        "name": "echo",
        "description": "Echo a message back",
        "inputSchema": {
            "type": "object",
            "properties": {"message": {"type": "string"}},
            "required": ["message"],
        },
    }
]


class FakeMCPHttpServer:
    """One streamable-HTTP MCP endpoint behind `httpx.MockTransport`, speaking the
    real wire: JSON-RPC in, JSON or an SSE stream out, a session id on initialize,
    401 until a bearer arrives, DELETE to end. The shape of tests/test_mcp_http.py."""

    def __init__(
        self, *, sse: bool = False, token: str | None = None, session: str | None = "sess-1"
    ) -> None:
        self.sse = sse
        self.token = token
        self.session = session
        self.requests: list[tuple[dict[str, str], dict[str, Any]]] = []
        self.deleted: list[str] = []
        self.calls = 0

    def handler(self, request: httpx.Request) -> httpx.Response:
        headers = {k.lower(): v for k, v in request.headers.items()}
        if request.method == "DELETE":
            self.deleted.append(headers.get("mcp-session-id", ""))
            return httpx.Response(204)
        if self.token and headers.get("authorization") != f"Bearer {self.token}":
            return httpx.Response(401, headers={"www-authenticate": 'Bearer realm="mcp"'})
        message = json.loads(request.content)
        self.requests.append((headers, message))
        if "id" not in message:
            return httpx.Response(202)
        method, rid, params = message["method"], message["id"], message.get("params") or {}
        if method == "initialize":
            result: Any = {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "serverInfo": {"name": "fake", "version": "1"},
            }
        elif method == "tools/list":
            result = {"tools": MCP_ECHO_TOOLS}
        elif method == "tools/call":
            self.calls += 1
            if self.session and headers.get("mcp-session-id") != self.session:
                return httpx.Response(404)
            result = {"content": [{"type": "text", "text": params["arguments"]["message"]}]}
        else:
            return self._reply(
                rid, {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "no"}}, method
            )
        return self._reply(rid, {"jsonrpc": "2.0", "id": rid, "result": result}, method)

    def _reply(self, rid: int, payload: dict[str, Any], method: str) -> httpx.Response:
        extra = {"mcp-session-id": self.session} if method == "initialize" and self.session else {}
        if self.sse:
            progress = {"jsonrpc": "2.0", "method": "notifications/progress", "params": {}}
            body = f"event: message\ndata: {json.dumps(progress)}\n\n"
            body += f"event: message\ndata: {json.dumps(payload)}\n\n"
            return httpx.Response(
                200, content=body.encode(), headers={"content-type": "text/event-stream", **extra}
            )
        return httpx.Response(200, json=payload, headers=extra)

    def client(self, config: MCPServerConfig | None = None, **kwargs: Any) -> MCPClient:
        """An MCPClient whose HTTP goes to this fake."""
        config = config or MCPServerConfig(name="remote", url="https://mcp.invalid/mcp")
        http = httpx.AsyncClient(transport=httpx.MockTransport(self.handler))
        return MCPClient(config, http_client=http, **kwargs)


@pytest.fixture
def fake_mcp_http_server() -> Callable[..., FakeMCPHttpServer]:
    """`make(sse=False, token=None, session="sess-1")` -> a FakeMCPHttpServer."""

    def make(**kwargs: Any) -> FakeMCPHttpServer:
        return FakeMCPHttpServer(**kwargs)

    return make
