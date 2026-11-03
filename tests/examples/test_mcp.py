"""examples/mcp: the README's four `mcp` commands, and the tools reaching a turn.

The stdio server is the example's own `calc_server.py`, spawned as a real subprocess
by ramp's own client -- the same seam `tests/test_mcp.py` uses. The turn that calls
`calc__add` is scripted SSE bytes below the parser, so the only fake in the chain is
the model.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from ramp.cli.main import app
from ramp.mcp.client import MCPServerConfig
from ramp.mcp.registry import MCPManager, load_server_configs
from ramp.session import events as ev
from tests.examples.corpus import EXAMPLES, argv, assert_output, block, output
from tests.scripted import ScriptedProvider, run_turn, text_turn, tool_turn

SHIPPED_REGISTRY = EXAMPLES / "mcp" / "home" / "profiles" / "default" / "mcp_servers.yaml"


def mcp_registry_path(home: Path) -> Path:
    return home / "profiles" / "default" / "mcp_servers.yaml"


def test_mcp_add_writes_the_shipped_registry(
    example_workspace, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:  # type: ignore[no-untyped-def]
    """The shipped `mcp_servers.yaml` is what the README's own command produces."""
    ws = example_workspace("mcp")
    monkeypatch.chdir(ws)
    written = mcp_registry_path(isolated_home)
    written.unlink()  # the materialised copy; the command has to write it again

    result = CliRunner().invoke(app, argv(block("mcp", "add")))

    assert result.exit_code == 0, result.output
    assert_output(output("mcp", "add"), result.output)
    assert written.read_text(encoding="utf-8") == SHIPPED_REGISTRY.read_text(encoding="utf-8")


def test_mcp_list_starts_the_server_and_names_its_tools(
    example_workspace, monkeypatch: pytest.MonkeyPatch
) -> None:  # type: ignore[no-untyped-def]
    """`waive mcp list` is the one `waive mcp` subcommand that spawns each server (a
    session start does too): the tool names it prints came back over stdio from
    `calc_server.py`, not from the config file."""
    ws = example_workspace("mcp")
    monkeypatch.chdir(ws)

    result = CliRunner().invoke(app, argv(block("mcp", "list")))

    assert result.exit_code == 0, result.output
    assert_output(output("mcp", "list"), result.output)


def test_an_http_server_is_saved_with_its_oauth_flag(
    example_workspace, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:  # type: ignore[no-untyped-def]
    ws = example_workspace("mcp")
    monkeypatch.chdir(ws)

    result = CliRunner().invoke(app, argv(block("mcp", "http")))

    assert result.exit_code == 0, result.output
    assert_output(output("mcp", "http"), result.output)
    saved = {c.name: c for c in load_server_configs(mcp_registry_path(isolated_home))}
    assert set(saved) == {"calc", "docs"}, "adding one server leaves the others alone"
    assert saved["docs"].url == "https://mcp.invalid/mcp"
    assert saved["docs"].auth == "oauth"
    assert saved["docs"].trusted is False, "an endpoint on the network is untrusted by default"
    assert saved["calc"].trusted is True, "a process you started is trusted"


def test_a_published_server_is_registered_by_its_launcher(
    example_workspace, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:  # type: ignore[no-untyped-def]
    """`waive mcp add` writes the entry and contacts nothing.

    `uvx` fetches `mcp-server-fetch` from PyPI when a session first spawns it. That the
    command succeeds here is the evidence: this suite is hermetic and `uvx` need not be
    installed, so an `add` that ran the launcher could not pass.
    """
    ws = example_workspace("mcp")
    monkeypatch.chdir(ws)

    result = CliRunner().invoke(app, argv(block("mcp", "published")))

    assert result.exit_code == 0, result.output
    assert_output(output("mcp", "published"), result.output)
    saved = {c.name: c for c in load_server_configs(mcp_registry_path(isolated_home))}
    assert saved["fetch"].command == "uvx"
    assert saved["fetch"].args == ["mcp-server-fetch"]
    assert saved["fetch"].url is None, "a launcher is a command, not an endpoint"
    assert "calc" in saved, "a third entry leaves the first alone"


async def test_a_scripted_turn_calls_a_tool_the_server_provides(harness) -> None:  # type: ignore[no-untyped-def]
    """connect_all puts `calc__add` in the same registry as the built-ins, and the
    loop runs it like any other tool: 2 + 3 comes back over stdio as 5."""
    store, build, _workspace = harness
    server = EXAMPLES / "mcp" / "workspace" / "calc_server.py"
    provider = ScriptedProvider(
        tool_turn(("c1", "calc__add", {"a": 2, "b": 3})),
        text_turn("5"),
    )
    loop = build(provider)
    manager = MCPManager(loop.registry)
    counts = await manager.connect_all(
        [MCPServerConfig(name="calc", command=sys.executable, args=[str(server)])]
    )
    try:
        assert counts == {"calc": 2}
        assert loop.registry.get("calc__add") is not None
        assert loop.registry.get("calc__multiply") is not None
        events = await run_turn(store, loop, "add 2 and 3")
    finally:
        await manager.disconnect_all()

    results = [e for e in events if isinstance(e, ev.ToolResultEvent)]
    assert [e.name for e in results] == ["calc__add"]
    assert results[0].result.content.strip() == "5"
    assert loop.registry.get("calc__add") is None, "disconnect_all unregisters them again"
