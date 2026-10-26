"""code_intel -- definition, references, rename for Python, JavaScript and TypeScript.

The questions ripgrep cannot answer: `search_files` finds the *string* `run`
everywhere, including comments, other classes' methods and half of `rerun`; this tool
resolves the *symbol* -- where is it defined, who actually calls it, rename it and
every real use of it. Python goes through jedi (a library, so it works without any
language server installed); JavaScript and TypeScript through the TypeScript language
service in a node child (`file/code_intel_ts.py`). Other languages are refused, and
`search_files` remains the honest tool for them.

A symbol is addressed by name-on-a-line, never by column: models are bad at counting
characters and very good at quoting `path`, `line`, `symbol` from a read they just
did. `resolve_column` does the counting, word-boundary matched so `run` can never
silently resolve inside `rerun`.

Rename writes through `write_text` -- the same TextForm-preserving, atomic,
syntax-checking path every other writer uses -- and refuses any change that would
land outside the workspace, because jedi will happily offer to rename a symbol whose
definition lives in site-packages.
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol

from pydantic import BaseModel, Field

from ramp.error.types import ToolError, ToolErrorKind
from ramp.file import code_intel, code_intel_ts
from ramp.file.code_intel import MAX_REFERENCES, CodeIntelError, Location, RenameProposal
from ramp.file.patch import unified_diff
from ramp.file.write import write_text
from ramp.tool.access import protection_for, resolve_readable
from ramp.tool.base import ToolBase, ToolContext, ToolResult
from ramp.tool.registry import register
from ramp.util.fs import TextForm, relative_to_root


class CodeIntelInput(BaseModel):
    action: Literal["definition", "references", "rename"] = Field(
        description=(
            "definition: where the symbol is defined. references: every real use of "
            "it. rename: change the symbol and every reference, across files."
        )
    )
    path: str = Field(description="File containing an occurrence of the symbol")
    line: int = Field(ge=1, description="Line number (1-based) the symbol appears on")
    symbol: str = Field(min_length=1, description="The symbol's name as written on that line")
    new_name: str | None = Field(
        default=None, description="rename only: the new identifier"
    )


class CodeIntelTool(ToolBase[CodeIntelInput]):
    name = "code_intel"
    description = (
        "Resolve a Python, JavaScript or TypeScript symbol: `definition` jumps to "
        "where it is defined, `references` lists every real use (unlike a text search, "
        "which also matches comments, strings and unrelated names), `rename` changes it "
        "and all its references across files. Address the symbol by path + line + name "
        "from a read. Other languages: use search_files."
    )
    toolset = "file"
    # The most privileged action a call can need, so schema-level deny rules see the
    # honest worst case; per-call, definition and references are reads.
    permission_action = "edit"
    mutates = True
    # definition/references uphold plan mode's guarantee themselves; run() refuses
    # rename outright while read_only, mirroring terminal's shape.
    gates_itself_in_plan_mode = True
    input_model = CodeIntelInput

    def permission_action_for(self, args: CodeIntelInput, context: ToolContext) -> str | None:
        return "edit" if args.action == "rename" else "read"

    def resource_for(self, args: CodeIntelInput) -> str | None:
        return args.path

    async def run(self, args: CodeIntelInput, context: ToolContext) -> ToolResult:
        path = await resolve_readable(args.path, context)
        if not path.exists():
            raise ToolError(ToolErrorKind.NOT_FOUND, f"no such file: {args.path}")
        suffix = path.suffix.lower()
        script = suffix in code_intel_ts.SCRIPT_SUFFIXES
        if suffix != ".py" and not script:
            raise ToolError(
                ToolErrorKind.INVALID_ARGS,
                f"{args.path} is {suffix or 'not a source file'}; code_intel answers for "
                "Python, JavaScript and TypeScript -- use search_files for other languages",
            )
        if script and context.ts_service is None:
            raise ToolError(
                ToolErrorKind.EXECUTION_ERROR,
                "the TypeScript service is not wired in this session; use search_files",
            )

        raw = path.read_bytes()
        text = TextForm.detect(raw).decode(raw)
        try:
            column = code_intel.resolve_column(text, args.line, args.symbol)
        except CodeIntelError as exc:
            raise ToolError(ToolErrorKind.INVALID_ARGS, str(exc)) from exc

        workdir = Path(context.workdir)
        backend = _Script(context.ts_service, args.symbol) if script else _Python()
        try:
            if args.action == "definition":
                return await self._definition(workdir, path, args, column, backend)
            if args.action == "references":
                return await self._references(workdir, path, args, column, backend)
            return await self._rename(workdir, path, args, column, context, backend)
        except CodeIntelError as exc:
            raise ToolError(ToolErrorKind.EXECUTION_ERROR, str(exc)) from exc

    async def _definition(
        self, workdir: Path, path: Path, args: CodeIntelInput, column: int, backend: _Backend
    ) -> ToolResult:
        found = await backend.definitions(workdir, path, args.line, column)
        if not found:
            return ToolResult(
                content=f"no definition found for {args.symbol!r}",
                metadata={"action": "definition", "symbol": args.symbol, "count": 0},
            )
        lines = [_render(loc, workdir) for loc in found]
        return ToolResult(
            content="\n".join(lines),
            paths=[str(loc.path) for loc in found],
            metadata={"action": "definition", "symbol": args.symbol, "count": len(found)},
        )

    async def _references(
        self, workdir: Path, path: Path, args: CodeIntelInput, column: int, backend: _Backend
    ) -> ToolResult:
        found = await backend.references(workdir, path, args.line, column)
        if not found:
            return ToolResult(
                content=f"no references found for {args.symbol!r}",
                metadata={"action": "references", "symbol": args.symbol, "count": 0},
            )
        shown = found[:MAX_REFERENCES]
        lines = [_render(loc, workdir) for loc in shown]
        if len(found) > len(shown):
            lines.append(f"[… {len(found) - len(shown)} more not shown]")
        return ToolResult(
            content="\n".join(lines),
            paths=sorted({str(loc.path) for loc in shown}),
            metadata={"action": "references", "symbol": args.symbol, "count": len(found)},
        )

    async def _rename(
        self,
        workdir: Path,
        path: Path,
        args: CodeIntelInput,
        column: int,
        context: ToolContext,
        backend: _Backend,
    ) -> ToolResult:
        if context.read_only:
            raise ToolError(
                ToolErrorKind.PERMISSION_DENIED,
                "rename changes files and plan mode is active. Note it in the plan; "
                "definition and references remain available.",
            )
        if not args.new_name:
            raise ToolError(
                ToolErrorKind.INVALID_ARGS, "rename needs new_name"
            )

        proposal = await backend.rename(workdir, path, args.line, column, args.new_name)

        outside = [
            target
            for target in proposal.new_contents
            if not target.resolve().is_relative_to(workdir.resolve())
        ]
        if outside:
            names = ", ".join(str(target) for target in outside)
            raise ToolError(
                ToolErrorKind.PERMISSION_DENIED,
                f"rename would change files outside the workspace ({names}) -- the "
                "symbol is probably defined in a dependency, not this project",
            )

        summaries: list[str] = []
        warnings: list[str] = []
        protection = protection_for(context)
        for target, new_text in sorted(proposal.new_contents.items()):
            refusal = protection.refusal(target, "write", workdir=workdir)
            if refusal is not None:
                warnings.append(f"SKIPPED {relative_to_root(target, workdir)}: {refusal}")
                continue
            form = TextForm.detect(target.read_bytes()) if target.exists() else None
            outcome = write_text(target, new_text, form=form)
            if context.file_state is not None:
                context.file_state.record(target, target.read_bytes())
            relative = relative_to_root(target, workdir)
            summaries.append(f"  {relative}")
            if outcome.issue is not None:
                warnings.append(f"WARNING {relative}: {outcome.issue.describe()}")

        count = len(proposal.new_contents)
        message = (
            f"renamed {args.symbol} -> {args.new_name} in {count} "
            f"file{'' if count == 1 else 's'}:\n" + "\n".join(summaries)
        )
        if warnings:
            message += "\n" + "\n".join(warnings)
        return ToolResult(
            content=message,
            display=proposal.diff,
            paths=[str(target) for target in proposal.new_contents],
            metadata={
                "action": "rename",
                "symbol": args.symbol,
                "new_name": args.new_name,
                "files_changed": count,
            },
        )


class _Backend(Protocol):
    async def definitions(self, root: Path, path: Path, line: int, column: int) -> list[Location]: ...
    async def references(self, root: Path, path: Path, line: int, column: int) -> list[Location]: ...
    async def rename(
        self, root: Path, path: Path, line: int, column: int, new_name: str
    ) -> RenameProposal: ...


class _Python:
    """jedi: synchronous and CPU-bound, so every call goes to a thread."""

    async def definitions(self, root: Path, path: Path, line: int, column: int) -> list[Location]:
        return await asyncio.to_thread(code_intel.definitions, root, path, line, column)

    async def references(self, root: Path, path: Path, line: int, column: int) -> list[Location]:
        return await asyncio.to_thread(code_intel.references, root, path, line, column)

    async def rename(
        self, root: Path, path: Path, line: int, column: int, new_name: str
    ) -> RenameProposal:
        return await asyncio.to_thread(code_intel.rename, root, path, line, column, new_name)


@dataclass(slots=True)
class _Script:
    """The TypeScript language service, for JavaScript and TypeScript alike."""

    service: code_intel_ts.TsService
    symbol: str

    async def definitions(self, root: Path, path: Path, line: int, column: int) -> list[Location]:
        return await self.service.definition(root, path, line, column, self.symbol)

    async def references(self, root: Path, path: Path, line: int, column: int) -> list[Location]:
        return await self.service.references(root, path, line, column, self.symbol)

    async def rename(
        self, root: Path, path: Path, line: int, column: int, new_name: str
    ) -> RenameProposal:
        if not re.fullmatch(r"[A-Za-z_$][\w$]*", new_name):
            raise CodeIntelError(f"{new_name!r} is not a valid JavaScript identifier")
        changed = await self.service.rename(root, path, line, column, self.symbol, new_name)
        diff = "".join(
            unified_diff(
                TextForm.detect(target.read_bytes()).decode(target.read_bytes()),
                text,
                relative_to_root(target, root),
            )
            for target, text in sorted(changed.items())
        )
        return RenameProposal(new_contents=changed, diff=diff)


def _render(loc: Location, workdir: Path) -> str:
    snippet = loc.code.strip()
    where = f"{relative_to_root(loc.path, workdir)}:{loc.line}"
    return f"{where}: {snippet}" if snippet else where


register(CodeIntelTool())
