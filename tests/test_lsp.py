"""`code_intel` through a language server: a fake one speaking real LSP framing."""

from __future__ import annotations

import sys
import textwrap
from pathlib import Path

import pytest

from ramp.config.schema import PermissionConfig
from ramp.file.lsp import LspManager, ServerSpec, apply_workspace_edit
from ramp.permission.manager import PermissionManager
from ramp.tool.base import ToolContext
from ramp.tool.registry import ToolRegistry

SERVER = r'''
import json, sys

def read():
    length = 0
    while True:
        line = sys.stdin.buffer.readline()
        if not line:
            sys.exit(0)
        line = line.decode().strip()
        if not line:
            break
        k, _, v = line.partition(":")
        if k.lower() == "content-length":
            length = int(v)
    return json.loads(sys.stdin.buffer.read(length))

def send(msg):
    body = json.dumps({"jsonrpc": "2.0", **msg}).encode()
    sys.stdout.buffer.write(b"Content-Length: %d\r\n\r\n" % len(body) + body)
    sys.stdout.buffer.flush()

def loc(uri, line, ch):
    return {"uri": uri, "range": {"start": {"line": line, "character": ch}, "end": {"line": line, "character": ch + 5}}}

while True:
    msg = read()
    method, rid, params = msg.get("method"), msg.get("id"), msg.get("params") or {}
    if method is None:
        continue  # a reply to our own request
    if method == "initialize":
        send({"id": "cfg", "method": "workspace/configuration", "params": {"items": [{"section": "fake"}]}})
        send({"id": rid, "result": {"capabilities": {}}})
    elif method == "textDocument/didOpen":
        uri = params["textDocument"]["uri"]
        send({"method": "textDocument/publishDiagnostics", "params": {"uri": uri, "diagnostics": [
            {"range": {"start": {"line": 1, "character": 0}, "end": {"line": 1, "character": 3}},
             "severity": 1, "message": "undefined: nope"}]}})
    elif method == "textDocument/definition":
        send({"id": rid, "result": [loc(params["textDocument"]["uri"], 0, 5)]})
    elif method == "textDocument/references":
        uri = params["textDocument"]["uri"]
        send({"id": rid, "result": [loc(uri, 0, 5), loc(uri, 1, 0)]})
    elif method == "textDocument/rename":
        uri = params["textDocument"]["uri"]
        new = params["newName"]
        send({"id": rid, "result": {"changes": {uri: [
            {"range": {"start": {"line": 0, "character": 5}, "end": {"line": 0, "character": 10}}, "newText": new},
            {"range": {"start": {"line": 1, "character": 0}, "end": {"line": 1, "character": 5}}, "newText": new},
        ]}}})
    elif method == "textDocument/hover":
        send({"id": rid, "result": {"contents": {"kind": "markdown", "value": "func greet() string"}}})
    elif method == "textDocument/documentSymbol":
        send({"id": rid, "result": [{"name": "greet", "kind": 12,
            "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 9}},
            "selectionRange": {"start": {"line": 0, "character": 5}, "end": {"line": 0, "character": 10}},
            "children": [{"name": "inner", "kind": 13, "range": {"start": {"line": 1, "character": 0}, "end": {"line": 1, "character": 5}}}]}]})
    elif method == "shutdown":
        send({"id": rid, "result": None})
    elif method == "exit":
        sys.exit(0)
    elif rid is not None:
        send({"id": rid, "error": {"code": -32601, "message": method}})
'''


@pytest.fixture
async def context(workspace: Path, tmp_path: Path):  # type: ignore[no-untyped-def]
    script = tmp_path / "fake_lsp.py"
    script.write_text(textwrap.dedent(SERVER))
    (workspace / "main.foo").write_text("func greet() {\ngreet\n}\n")
    manager = LspManager(workspace, (ServerSpec("fake", (sys.executable, str(script)), (".foo",), "foo"),))
    tools = ToolRegistry()
    tools.discover()
    ctx = ToolContext(
        session_id="s1", workdir=workspace,
        permission=PermissionManager(PermissionConfig(mode="auto")), lsp=manager,
    )
    yield tools, ctx
    await manager.close()


async def test_definition_and_references(context) -> None:  # type: ignore[no-untyped-def]
    tools, ctx = context
    found = await tools.execute("code_intel", {"action": "definition", "path": "main.foo", "line": 2, "symbol": "greet"}, ctx)
    assert "main.foo:1" in found.content, found.content
    refs = await tools.execute("code_intel", {"action": "references", "path": "main.foo", "line": 1, "symbol": "greet"}, ctx)
    assert refs.metadata["count"] == 2


async def test_rename_applies_the_workspace_edit(context, workspace: Path) -> None:  # type: ignore[no-untyped-def]
    tools, ctx = context
    result = await tools.execute("code_intel", {"action": "rename", "path": "main.foo", "line": 1, "symbol": "greet", "new_name": "hello"}, ctx)
    assert not result.is_error, result.content
    assert (workspace / "main.foo").read_text() == "func hello() {\nhello\n}\n"


async def test_hover_and_symbols(context) -> None:  # type: ignore[no-untyped-def]
    tools, ctx = context
    hover = await tools.execute("code_intel", {"action": "hover", "path": "main.foo", "line": 1, "symbol": "greet"}, ctx)
    assert "func greet() string" in hover.content
    outline = await tools.execute("code_intel", {"action": "symbols", "path": "main.foo"}, ctx)
    assert "function     greet" in outline.content and "greet.inner" in outline.content


async def test_the_servers_diagnostics_are_collected(context, workspace: Path) -> None:  # type: ignore[no-untyped-def]
    _, ctx = context
    client = await ctx.lsp.client_for(workspace / "main.foo")
    diagnostics = await client.diagnose(workspace / "main.foo")
    assert diagnostics[0]["message"] == "undefined: nope"


async def test_no_server_says_what_to_install(workspace: Path) -> None:
    (workspace / "main.go").write_text("package main\n")
    tools = ToolRegistry()
    tools.discover()
    ctx = ToolContext(
        session_id="s1", workdir=workspace,
        permission=PermissionManager(PermissionConfig(mode="auto")),
        lsp=LspManager(workspace, (ServerSpec("gopls", ("definitely-not-installed-gopls",), (".go",)),)),
    )
    result = await tools.execute("code_intel", {"action": "definition", "path": "main.go", "line": 1, "symbol": "main"}, ctx)
    assert result.is_error and "definitely-not-installed-gopls" in result.content


async def test_python_hover_and_symbols_use_jedi(workspace: Path) -> None:
    (workspace / "m.py").write_text('class A:\n    def go(self):\n        """Go somewhere."""\n\nx = A()\n')
    tools = ToolRegistry()
    tools.discover()
    ctx = ToolContext(session_id="s1", workdir=workspace, permission=PermissionManager(PermissionConfig(mode="auto")))
    outline = await tools.execute("code_intel", {"action": "symbols", "path": "m.py"}, ctx)
    assert "A.go" in outline.content
    hover = await tools.execute("code_intel", {"action": "hover", "path": "m.py", "line": 2, "symbol": "go"}, ctx)
    assert "Go somewhere" in hover.content


def test_document_changes_and_changes_both_apply(tmp_path: Path) -> None:
    f = tmp_path / "a.txt"
    f.write_text("one two\nthree\n")
    edit = {"documentChanges": [{"textDocument": {"uri": f.as_uri(), "version": 1}, "edits": [
        {"range": {"start": {"line": 0, "character": 4}, "end": {"line": 0, "character": 7}}, "newText": "2"},
    ]}]}
    assert apply_workspace_edit(edit) == {f: "one 2\nthree\n"}


async def test_the_diagnostics_tool_reports_the_servers(context) -> None:  # type: ignore[no-untyped-def]
    tools, ctx = context
    result = await tools.execute("diagnostics", {"paths": ["main.foo"]}, ctx)
    assert "main.foo:2:1: error: undefined: nope" in result.content
    assert result.is_error and "fake" in result.metadata["checkers"]
