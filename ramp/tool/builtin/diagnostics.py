"""diagnostics -- type and lint errors beyond what a syntax check can see."""

from __future__ import annotations

from pydantic import BaseModel, Field

from ramp.file.diagnostics import run_diagnostics
from ramp.tool.base import ToolBase, ToolContext, ToolResult
from ramp.tool.external import resolve_readable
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


register(DiagnosticsTool())
