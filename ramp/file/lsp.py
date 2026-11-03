"""A Language Server Protocol client, for every language with a server installed.

`code_intel` answers Python through jedi and JavaScript/TypeScript through the
TypeScript service; everything else used to be refused. This speaks LSP over stdio to
whatever server is on PATH -- gopls, rust-analyzer, clangd, jdtls, ruby-lsp, lua -- so
definition, references, rename, hover and document symbols work there too, and the
server's own diagnostics are available after an edit.

One client per (server, workspace), started on first use and kept for the session.
Documents are synced by full text, re-sent when the file's mtime moves.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from ramp.file.code_intel import CodeIntelError, Location, RenameProposal
from ramp.file.patch import unified_diff
from ramp.util.env import child_env
from ramp.util.log import get_logger
from ramp.util.proc import release
from ramp.util.rpc import METHOD_NOT_FOUND, spawn_tracked

log = get_logger(__name__)

LSP_START_TIMEOUT = 30.0
LSP_REQUEST_TIMEOUT = 30.0
DIAGNOSTIC_WAIT = 2.0


@dataclass(frozen=True, slots=True)
class ServerSpec:
    name: str
    command: tuple[str, ...]
    suffixes: tuple[str, ...]
    language: str = ""

    @property
    def available(self) -> bool:
        return shutil.which(self.command[0]) is not None


#: Servers ramp knows how to start. Used only when the command is on PATH; Python and
#: JS/TS are deliberately absent -- jedi and the TypeScript service answer those
#: without anything installed.
DEFAULT_SERVERS: tuple[ServerSpec, ...] = (
    ServerSpec("gopls", ("gopls",), (".go",), "go"),
    ServerSpec("rust-analyzer", ("rust-analyzer",), (".rs",), "rust"),
    ServerSpec("clangd", ("clangd",), (".c", ".h", ".cc", ".cpp", ".cxx", ".hpp", ".hh"), "cpp"),
    ServerSpec("jdtls", ("jdtls",), (".java",), "java"),
    ServerSpec("ruby-lsp", ("ruby-lsp",), (".rb",), "ruby"),
    ServerSpec("lua-language-server", ("lua-language-server",), (".lua",), "lua"),
    ServerSpec("zls", ("zls",), (".zig",), "zig"),
    ServerSpec("kotlin-lsp", ("kotlin-lsp", "--stdio"), (".kt", ".kts"), "kotlin"),
)

SYMBOL_KINDS = {
    1: "file", 2: "module", 3: "namespace", 4: "package", 5: "class", 6: "method",
    7: "property", 8: "field", 9: "constructor", 10: "enum", 11: "interface",
    12: "function", 13: "variable", 14: "constant", 22: "enum member", 23: "struct",
    26: "type parameter",
}


def _uri(path: Path) -> str:
    return path.resolve().as_uri()


def _path(uri: str) -> Path:
    return Path(unquote(urlparse(uri).path))


@dataclass
class LspClient:
    spec: ServerSpec
    root: Path
    _process: asyncio.subprocess.Process | None = None
    _reader: asyncio.Task[None] | None = None
    _pending: dict[int, asyncio.Future[Any]] = field(default_factory=dict)
    _next: int = 0
    _opened: dict[str, tuple[int, float]] = field(default_factory=dict)
    diagnostics: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    _diagnosed: dict[str, asyncio.Event] = field(default_factory=dict)
    _tasks: set[asyncio.Task[Any]] = field(default_factory=set)

    # -- lifecycle ---------------------------------------------------------------------

    async def start(self) -> None:
        try:
            self._process = await asyncio.create_subprocess_exec(
                *self.spec.command,
                cwd=str(self.root),
                env=child_env(),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError as exc:
            raise CodeIntelError(f"could not start {self.spec.name}: {exc}") from exc
        self._reader = asyncio.create_task(self._read(), name=f"lsp-{self.spec.name}")
        root_uri = _uri(self.root)
        await self.request(
            "initialize",
            {
                "processId": os.getpid(),
                "rootUri": root_uri,
                "workspaceFolders": [{"uri": root_uri, "name": self.root.name}],
                "capabilities": {
                    "workspace": {"configuration": True, "workspaceFolders": True},
                    "textDocument": {
                        "synchronization": {"didSave": False},
                        "definition": {"linkSupport": True},
                        "references": {},
                        "rename": {"prepareSupport": False},
                        "hover": {"contentFormat": ["plaintext", "markdown"]},
                        "documentSymbol": {"hierarchicalDocumentSymbolSupport": True},
                        "publishDiagnostics": {"relatedInformation": False},
                    },
                    "window": {"workDoneProgress": True},
                },
            },
            timeout=LSP_START_TIMEOUT,
        )
        await self.notify("initialized", {})

    async def close(self) -> None:
        process = self._process
        if process is None:
            return
        with contextlib.suppress(Exception):
            await asyncio.wait_for(self.request("shutdown", None), timeout=3.0)
            await self.notify("exit", None)
        with contextlib.suppress(ProcessLookupError):
            if process.returncode is None:
                process.terminate()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(process.wait(), timeout=3.0)
        with contextlib.suppress(ProcessLookupError):
            if process.returncode is None:
                process.kill()
        if self._reader is not None:
            self._reader.cancel()
            await asyncio.gather(self._reader, return_exceptions=True)
        release(process)
        self._process = None

    # -- framing -----------------------------------------------------------------------

    async def _write(self, message: dict[str, Any]) -> None:
        process = self._process
        if process is None or process.stdin is None:
            raise CodeIntelError(f"{self.spec.name} is not running")
        body = json.dumps({"jsonrpc": "2.0", **message}).encode()
        process.stdin.write(f"Content-Length: {len(body)}\r\n\r\n".encode() + body)
        with contextlib.suppress(ConnectionError):
            await process.stdin.drain()

    async def request(self, method: str, params: Any, *, timeout: float = LSP_REQUEST_TIMEOUT) -> Any:
        self._next += 1
        rid = self._next
        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._pending[rid] = future
        await self._write({"id": rid, "method": method, "params": params})
        try:
            return await asyncio.wait_for(future, timeout=timeout)
        except TimeoutError:
            raise CodeIntelError(f"{self.spec.name} did not answer {method} within {timeout:.0f}s") from None
        finally:
            self._pending.pop(rid, None)

    async def notify(self, method: str, params: Any) -> None:
        await self._write({"method": method, "params": params})

    async def _read(self) -> None:
        process = self._process
        assert process is not None and process.stdout is not None
        stream = process.stdout
        try:
            while True:
                length = 0
                while True:
                    header = await stream.readline()
                    if not header:
                        return
                    text = header.decode("ascii", "replace").strip()
                    if not text:
                        break
                    name, _, value = text.partition(":")
                    if name.lower() == "content-length":
                        length = int(value.strip())
                body = await stream.readexactly(length)
                try:
                    message = json.loads(body)
                except ValueError:
                    continue
                self._dispatch(message)
        except (asyncio.IncompleteReadError, ConnectionError):
            return
        finally:
            for future in self._pending.values():
                if not future.done():
                    future.set_exception(CodeIntelError(f"{self.spec.name} exited"))

    def _dispatch(self, message: dict[str, Any]) -> None:
        method = message.get("method")
        if isinstance(method, str):
            if "id" in message:
                spawn_tracked(self._tasks, self._answer(message["id"], method, message.get("params")))
            elif method == "textDocument/publishDiagnostics":
                params = message.get("params") or {}
                uri = str(params.get("uri", ""))
                self.diagnostics[uri] = list(params.get("diagnostics") or [])
                self._diagnosed.setdefault(uri, asyncio.Event()).set()
            return
        future = self._pending.get(message.get("id"))  # type: ignore[arg-type]
        if future is None or future.done():
            return
        if "error" in message:
            error = message["error"] or {}
            future.set_exception(CodeIntelError(f"{self.spec.name}: {error.get('message', error)}"))
        else:
            future.set_result(message.get("result"))

    async def _answer(self, rid: Any, method: str, params: Any) -> None:
        """The server's own requests: configuration, capability registration and
        progress tokens are answered with nothing in particular; anything else is
        politely refused."""
        if method == "workspace/configuration":
            items = (params or {}).get("items") or []
            reply: dict[str, Any] = {"id": rid, "result": [None] * len(items)}
        elif method in ("client/registerCapability", "client/unregisterCapability", "window/workDoneProgress/create"):
            reply = {"id": rid, "result": None}
        elif method == "workspace/workspaceFolders":
            reply = {"id": rid, "result": [{"uri": _uri(self.root), "name": self.root.name}]}
        else:
            reply = {"id": rid, "error": {"code": METHOD_NOT_FOUND, "message": f"Waive does not handle {method}"}}
        with contextlib.suppress(CodeIntelError):
            await self._write(reply)

    # -- documents ---------------------------------------------------------------------

    async def sync(self, path: Path) -> str:
        """Open or refresh ``path`` on the server; returns its URI."""
        uri = _uri(path)
        mtime = path.stat().st_mtime
        known = self._opened.get(uri)
        if known is not None and known[1] == mtime:
            return uri
        text = path.read_text(encoding="utf-8", errors="replace")
        self._diagnosed.setdefault(uri, asyncio.Event()).clear()
        if known is None:
            self._opened[uri] = (1, mtime)
            await self.notify("textDocument/didOpen", {
                "textDocument": {"uri": uri, "languageId": self.spec.language, "version": 1, "text": text},
            })
        else:
            version = known[0] + 1
            self._opened[uri] = (version, mtime)
            await self.notify("textDocument/didChange", {
                "textDocument": {"uri": uri, "version": version}, "contentChanges": [{"text": text}],
            })
        return uri

    # -- questions ---------------------------------------------------------------------

    def _position(self, uri: str, line: int, column: int) -> dict[str, Any]:
        return {"textDocument": {"uri": uri}, "position": {"line": line - 1, "character": column}}

    async def definitions(self, root: Path, path: Path, line: int, column: int) -> list[Location]:
        uri = await self.sync(path)
        return _locations(await self.request("textDocument/definition", self._position(uri, line, column)))

    async def references(self, root: Path, path: Path, line: int, column: int) -> list[Location]:
        uri = await self.sync(path)
        params = {**self._position(uri, line, column), "context": {"includeDeclaration": True}}
        return _locations(await self.request("textDocument/references", params))

    async def rename(self, root: Path, path: Path, line: int, column: int, new_name: str) -> RenameProposal:
        uri = await self.sync(path)
        edit = await self.request("textDocument/rename", {**self._position(uri, line, column), "newName": new_name})
        changed = apply_workspace_edit(edit or {})
        if not changed:
            raise CodeIntelError("rename found nothing to change")
        diff = "".join(
            unified_diff(target.read_text(encoding="utf-8", errors="replace"), text, str(target))
            for target, text in changed.items()
        )
        return RenameProposal(new_contents=changed, diff=diff)

    async def hover(self, path: Path, line: int, column: int) -> str:
        uri = await self.sync(path)
        result = await self.request("textDocument/hover", self._position(uri, line, column))
        return _hover_text(result)

    async def symbols(self, path: Path) -> list[tuple[str, str, int]]:
        uri = await self.sync(path)
        result = await self.request("textDocument/documentSymbol", {"textDocument": {"uri": uri}})
        out: list[tuple[str, str, int]] = []

        def walk(items: Any, prefix: str = "") -> None:
            for item in items or []:
                if not isinstance(item, dict):
                    continue
                where = item.get("selectionRange") or item.get("range") or (item.get("location") or {}).get("range") or {}
                start = (where.get("start") or {}).get("line", 0)
                name = f"{prefix}{item.get('name', '?')}"
                out.append((name, SYMBOL_KINDS.get(int(item.get("kind", 0)), "symbol"), int(start) + 1))
                walk(item.get("children"), prefix=f"{name}.")

        walk(result)
        return out

    async def diagnose(self, path: Path, *, wait: float = DIAGNOSTIC_WAIT) -> list[dict[str, Any]]:
        uri = await self.sync(path)
        event = self._diagnosed.setdefault(uri, asyncio.Event())
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(event.wait(), timeout=wait)
        return list(self.diagnostics.get(uri, []))


def _locations(result: Any) -> list[Location]:
    items = result if isinstance(result, list) else [result] if isinstance(result, dict) else []
    out: list[Location] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        uri = item.get("uri") or item.get("targetUri")
        where = item.get("range") or item.get("targetSelectionRange") or item.get("targetRange")
        if not isinstance(uri, str) or not isinstance(where, dict):
            continue
        start = where.get("start") or {}
        path = _path(uri)
        line = int(start.get("line", 0)) + 1
        try:
            code = path.read_text(encoding="utf-8", errors="replace").split("\n")[line - 1].rstrip()
        except (OSError, IndexError):
            code = ""
        out.append(Location(path=path, line=line, column=int(start.get("character", 0)), code=code))
    return out


def _hover_text(result: Any) -> str:
    if not isinstance(result, dict):
        return ""
    contents = result.get("contents")
    if isinstance(contents, str):
        return contents
    if isinstance(contents, dict):
        return str(contents.get("value", ""))
    if isinstance(contents, list):
        return "\n\n".join(c if isinstance(c, str) else str(c.get("value", "")) for c in contents)
    return ""


def apply_workspace_edit(edit: dict[str, Any]) -> dict[Path, str]:
    """A WorkspaceEdit as new file contents. Both shapes: `changes` and
    `documentChanges` (text edits only -- a server asking to create or delete files
    for a rename is refused by leaving those out)."""
    per_file: dict[str, list[dict[str, Any]]] = {}
    for uri, edits in (edit.get("changes") or {}).items():
        per_file.setdefault(uri, []).extend(edits or [])
    for change in edit.get("documentChanges") or []:
        if isinstance(change, dict) and "textDocument" in change:
            per_file.setdefault(change["textDocument"]["uri"], []).extend(change.get("edits") or [])
    out: dict[Path, str] = {}
    for uri, edits in per_file.items():
        path = _path(uri)
        text = path.read_text(encoding="utf-8", errors="replace")
        out[path] = _apply(text, edits)
    return out


def _apply(text: str, edits: list[dict[str, Any]]) -> str:
    lines = text.split("\n")
    starts = [0]
    for line in lines:
        starts.append(starts[-1] + len(line) + 1)

    def offset(position: dict[str, Any]) -> int:
        row = min(int(position.get("line", 0)), len(lines) - 1)
        return starts[row] + min(int(position.get("character", 0)), len(lines[row]))

    spans = sorted(
        ((offset(e["range"]["start"]), offset(e["range"]["end"]), str(e.get("newText", ""))) for e in edits),
        reverse=True,
    )
    for start, end, new in spans:
        text = text[:start] + new + text[end:]
    return text


@dataclass
class LspManager:
    """Which server answers for a file, started on first use."""

    root: Path
    servers: tuple[ServerSpec, ...] = DEFAULT_SERVERS
    _clients: dict[str, LspClient] = field(default_factory=dict)
    _lock: asyncio.Lock | None = None

    def spec_for(self, path: Path) -> ServerSpec | None:
        suffix = path.suffix.lower()
        for spec in self.servers:
            if suffix in spec.suffixes and spec.available:
                return spec
        return None

    def missing_for(self, path: Path) -> list[str]:
        """Servers that would answer for this file if installed."""
        suffix = path.suffix.lower()
        return [spec.command[0] for spec in self.servers if suffix in spec.suffixes]

    async def client_for(self, path: Path) -> LspClient | None:
        spec = self.spec_for(path)
        if spec is None:
            return None
        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:
            client = self._clients.get(spec.name)
            if client is None:
                client = LspClient(spec, self.root)
                await client.start()
                self._clients[spec.name] = client
            return client

    async def close(self) -> None:
        for client in self._clients.values():
            await client.close()
        self._clients.clear()


__all__ = ["DEFAULT_SERVERS", "LspClient", "LspManager", "ServerSpec", "apply_workspace_edit"]
