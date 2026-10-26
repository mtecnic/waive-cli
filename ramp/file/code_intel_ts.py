"""JavaScript and TypeScript code intelligence, through the TypeScript language service.

code_intel was Python only, and in the month before this the model called it on `.js`
files four times in ten -- every one refused -- because the real work had moved to a
plain-JS game and a TypeScript one. ripgrep cannot tell `computeScore` the export from
`computeScore` the unrelated local in another file; the checker can.

The service runs in a long-lived node child (`ts_service.mjs`), one per process, started
on the first question and closed in `Runtime.aclose` like the browser. Building a
project's program is the expensive part -- 1.7s cold on a 200-file TypeScript project --
and every later question reuses it; files are re-read when their mtime moves.

Which `typescript` it loads: the project's own when it still ships the classic
LanguageService API, otherwise a pinned copy installed once into ramp's tool cache.
TypeScript 7 is the Go port and its npm package has no LanguageService at all, so a
project on 7 is answered by 5.9 -- for definition, references and rename the two agree.

Positions follow the Python side: 1-based lines, 0-based columns, and the caller turns
name-on-a-line into a column with `code_intel.resolve_column`.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ramp.file.code_intel import CodeIntelError, Location
from ramp.util.env import child_env
from ramp.util.log import get_logger
from ramp.util.proc import release

log = get_logger(__name__)

#: The suffixes this answers for. `.d.ts` is TypeScript too and resolves the same way.
SCRIPT_SUFFIXES = frozenset({".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts"})

#: Installed into the tool cache when the project has no usable `typescript`. Pinned so
#: two machines answer the same question the same way.
PINNED_TYPESCRIPT = "5.9.3"

#: First question on a project builds its whole program; later ones are fast.
REQUEST_TIMEOUT = 90.0
INSTALL_TIMEOUT = 180.0

_SCRIPT = Path(__file__).with_name("ts_service.mjs")


def _classic_api(package: Path) -> bool:
    """Whether a `typescript` package directory still has the JS LanguageService."""
    try:
        version = json.loads((package / "package.json").read_text(encoding="utf-8"))["version"]
        return int(str(version).split(".", 1)[0]) < 7
    except (OSError, ValueError, KeyError):
        return False


def find_typescript(workdir: Path, tools_dir: Path) -> Path | None:
    """The `typescript` package to load: the project's, else the cached pin, else None."""
    for directory in (workdir, *workdir.parents):
        package = directory / "node_modules" / "typescript"
        if package.is_dir():
            if _classic_api(package):
                return package
            break  # the project's own is TypeScript 7; the pin answers for it
    cached = tools_dir / f"typescript-{PINNED_TYPESCRIPT}" / "node_modules" / "typescript"
    return cached if (cached / "package.json").is_file() else None


@dataclass(slots=True)
class TsService:
    """The node child and the questions in flight to it."""

    #: Where a pinned `typescript` is installed: shared by every profile.
    tools_dir: Path
    _process: asyncio.subprocess.Process | None = field(default=None, init=False)
    _reader: asyncio.Task[None] | None = field(default=None, init=False)
    _pending: dict[int, asyncio.Future[dict[str, Any]]] = field(default_factory=dict, init=False)
    _next_id: int = field(default=0, init=False)
    _package: Path | None = field(default=None, init=False)
    _starting: asyncio.Task[asyncio.subprocess.Process] | None = field(default=None, init=False)

    async def definition(self, root: Path, path: Path, line: int, column: int, symbol: str) -> list[Location]:
        reply = await self._ask(root, {"op": "definition", "file": str(path), "line": line,
                                       "column": column, "symbol": symbol})
        return _locations(reply)

    async def references(self, root: Path, path: Path, line: int, column: int, symbol: str) -> list[Location]:
        reply = await self._ask(root, {"op": "references", "file": str(path), "line": line,
                                       "column": column, "symbol": symbol})
        return _locations(reply)

    async def rename(
        self, root: Path, path: Path, line: int, column: int, symbol: str, new_name: str
    ) -> dict[Path, str]:
        reply = await self._ask(root, {"op": "rename", "file": str(path), "line": line,
                                       "column": column, "symbol": symbol, "newName": new_name})
        files = reply.get("files") or {}
        if not files:
            raise CodeIntelError("rename found nothing to change")
        # The service splices into the text as read, CRLF and all; the writer re-applies
        # the file's own line endings, so they are normalised here rather than doubled.
        return {Path(name): str(text).replace("\r\n", "\n") for name, text in files.items()}

    async def aclose(self) -> None:
        if self._starting is not None and not self._starting.done():
            self._starting.cancel()
            await asyncio.gather(self._starting, return_exceptions=True)
        process, reader = self._process, self._reader
        self._process, self._reader = None, None
        for future in self._pending.values():
            if not future.done():
                future.set_exception(CodeIntelError("the TypeScript service was shut down"))
        self._pending.clear()
        if reader is not None:
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)
        if process is None:
            return
        try:
            if process.stdin is not None:
                process.stdin.close()
            try:
                await asyncio.wait_for(process.wait(), timeout=3.0)
            except TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    process.kill()
                await process.wait()
        finally:
            release(process)

    async def _ask(self, root: Path, request: dict[str, Any]) -> dict[str, Any]:
        process = await self._ensure(root)
        self._next_id += 1
        ident = self._next_id
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[ident] = future
        assert process.stdin is not None
        try:
            process.stdin.write((json.dumps({"id": ident, "root": str(root), **request}) + "\n").encode())
            await process.stdin.drain()
            reply = await asyncio.wait_for(future, timeout=REQUEST_TIMEOUT)
        except (ConnectionResetError, BrokenPipeError) as exc:
            # The child died between being started and being asked -- or while this
            # question was being written. On 3.11 that surfaces from `drain()` before the
            # reader has failed the future; it is the same event, so it gets the same
            # answer. The dead child is torn down here, transport released, so the next
            # question starts a fresh one rather than writing to this one again.
            self._pending.pop(ident, None)  # this question is answered by the raise
            await self.aclose()
            raise CodeIntelError("the TypeScript service exited") from exc
        except TimeoutError as exc:
            raise CodeIntelError(
                f"the TypeScript service took more than {REQUEST_TIMEOUT:.0f}s -- the project "
                "may be too large to build; use search_files instead"
            ) from exc
        finally:
            self._pending.pop(ident, None)
        if not reply.get("ok"):
            raise CodeIntelError(str(reply.get("error") or "the TypeScript service failed"))
        return reply

    async def _ensure(self, root: Path) -> asyncio.subprocess.Process:
        # Alive means its output is still being read. `returncode` alone lags: a child
        # that has closed its stdout can be unreaped for a moment, and a question sent
        # in that moment went to a dead process -- intermittently, on 3.11 only.
        if (
            self._process is not None
            and self._process.returncode is None
            and self._reader is not None
            and not self._reader.done()
        ):
            return self._process
        # Started once however many questions arrive together: two concurrent first
        # questions each spawned a child, and one reply went to a process nobody read.
        # Shielded, so a waiter cancelled mid-start does not cancel it for the others.
        if self._starting is None or self._starting.done():
            self._starting = asyncio.create_task(self._start(root), name="ts-service-start")
        return await asyncio.shield(self._starting)

    async def _start(self, root: Path) -> asyncio.subprocess.Process:
        node = shutil.which("node")
        if node is None:
            from ramp.util import install

            raise CodeIntelError(install.missing_program("node", "code_intel on JavaScript and TypeScript"))
        package = find_typescript(root, self.tools_dir) or await self._install(root)
        self._package = package
        self._process = await asyncio.create_subprocess_exec(
            node, str(_SCRIPT), str(package),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env=child_env(),
            start_new_session=True,
        )
        self._reader = asyncio.create_task(self._read(self._process), name="ts-service-reader")
        return self._process

    async def _read(self, process: asyncio.subprocess.Process) -> None:
        assert process.stdout is not None
        while True:
            line = await process.stdout.readline()
            if not line:
                break
            try:
                reply = json.loads(line)
            except ValueError:
                continue
            future = self._pending.get(int(reply.get("id", -1)))
            if future is not None and not future.done():
                future.set_result(reply)
        # The child is gone. Whatever was waiting on it will not be answered; the next
        # question starts a fresh one.
        for future in self._pending.values():
            if not future.done():
                future.set_exception(CodeIntelError("the TypeScript service exited"))

    async def _install(self, root: Path) -> Path:
        """Install the pinned `typescript` into the tool cache, once per machine."""
        npm = shutil.which("npm")
        prefix = self.tools_dir / f"typescript-{PINNED_TYPESCRIPT}"
        command = f"npm install --prefix {prefix} typescript@{PINNED_TYPESCRIPT}"
        if npm is None:
            raise CodeIntelError(f"no `typescript` package was found for {root}, and npm is "
                                 f"not on PATH to install one. Run: {command}")
        prefix.mkdir(parents=True, exist_ok=True)
        log.info("installing typescript %s into %s", PINNED_TYPESCRIPT, prefix)
        process = await asyncio.create_subprocess_exec(
            npm, "install", "--prefix", str(prefix), f"typescript@{PINNED_TYPESCRIPT}",
            "--no-save", "--no-audit", "--no-fund", "--loglevel=error",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env=child_env(),
            start_new_session=True,
        )
        try:
            output, _ = await asyncio.wait_for(process.communicate(), timeout=INSTALL_TIMEOUT)
        except TimeoutError as exc:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            raise CodeIntelError(f"installing typescript timed out. Run: {command}") from exc
        finally:
            release(process)
        package = find_typescript(root, self.tools_dir)
        if process.returncode != 0 or package is None:
            tail = output.decode("utf-8", "replace").strip()[-300:]
            raise CodeIntelError(f"installing typescript failed ({tail}). Run: {command}")
        return package


def _locations(reply: dict[str, Any]) -> list[Location]:
    return [
        Location(path=Path(item["file"]), line=int(item["line"]), column=int(item["column"]),
                 code=str(item.get("code", "")))
        for item in reply.get("locations") or []
    ]
