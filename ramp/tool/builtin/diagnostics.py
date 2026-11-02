"""diagnostics -- type and lint errors beyond what a syntax check can see."""

from __future__ import annotations

from pathlib import Path

from pydantic import BaseModel, Field

from ramp.file.code_intel import CodeIntelError
from ramp.file.diagnostics import Diagnostic, DiagnosticsReport, Severity, run_diagnostics
from ramp.tool.access import resolve_readable
from ramp.tool.base import ToolBase, ToolContext, ToolResult
from ramp.tool.registry import register


class DiagnosticsInput(BaseModel):
    paths: list[str] | None = Field(
        default=None,
        description="Files or directories to check. Omit to check the whole project.",
    )
    checkers: list[str] | None = Field(
        default=None,
        description="Limit to specific checkers: ruff, mypy, pyright, tsc",
    )


class DiagnosticsTool(ToolBase[DiagnosticsInput]):
    name = "diagnostics"
    description = (
        "Check for type errors, unresolved imports, and lint problems using whichever "
        "of ruff/mypy/pyright/tsc the project has. Run this after editing to catch "
        "breakage that a syntax check and the tests both miss -- especially after "
        "renaming or changing a signature."
    )
    toolset = "file"
    permission_action = "read"
    mutates = False
    input_model = DiagnosticsInput

    async def run(self, args: DiagnosticsInput, context: ToolContext) -> ToolResult:
        targets: list[str] = []
        for raw in args.paths or []:
            await resolve_readable(raw, context)
            targets.append(raw)

        report = await run_diagnostics(
            context.workdir, targets or None, checkers=args.checkers
        )
        await _language_servers(report, targets, context)
        return ToolResult(
            content=report.render(),
            # Errors make this a failed result so the model treats it as work to do,
            # while lint warnings alone do not.
            is_error=bool(report.errors),
            metadata={
                "errors": len(report.errors),
                "total": len(report.diagnostics),
                "checkers": ",".join(report.ran),
            },
        )


async def _language_servers(report: DiagnosticsReport, targets: list[str], context: ToolContext) -> None:
    """A language server's own diagnostics for the files named, when one answers for
    them (`file/lsp.py`). Files only: a server reports on what it has open, and
    opening a whole tree to ask would be a project-wide index build."""
    lsp = getattr(context, "lsp", None)
    if lsp is None:
        return
    root = Path(context.workdir)
    for raw in targets:
        path = (root / raw) if not Path(raw).is_absolute() else Path(raw)
        if not path.is_file():
            continue
        try:
            client = await lsp.client_for(path)
            if client is None:
                continue
            found = await client.diagnose(path)
        except CodeIntelError as exc:
            report.failed[path.suffix or "lsp"] = str(exc)
            continue
        name = client.spec.name
        if name not in report.ran:
            report.ran.append(name)
        for item in found:
            start = (item.get("range") or {}).get("start") or {}
            report.diagnostics.append(
                Diagnostic(
                    file=raw,
                    line=int(start.get("line", 0)) + 1,
                    column=int(start.get("character", 0)) + 1,
                    message=str(item.get("message", "")),
                    severity=LSP_SEVERITY.get(int(item.get("severity") or 1), Severity.ERROR),
                    code=str(item["code"]) if item.get("code") is not None else None,
                    checker=name,
                )
            )


#: LSP's DiagnosticSeverity, onto ramp's.
LSP_SEVERITY = {1: Severity.ERROR, 2: Severity.WARNING, 3: Severity.INFO, 4: Severity.INFO}


register(DiagnosticsTool())
