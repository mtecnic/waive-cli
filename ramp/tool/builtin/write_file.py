"""write_file -- create or fully overwrite a file."""

from __future__ import annotations

from pydantic import BaseModel, Field

from ramp.error.types import ToolError, ToolErrorKind
from ramp.file.write import write_text
from ramp.tool.base import ToolBase, ToolContext, ToolResult
from ramp.tool.plan_gate import refuse_unless_plan_note
from ramp.tool.registry import register
from ramp.util.fs import PathEscapeError, TextForm, resolve_in_workspace


class WriteFileInput(BaseModel):
    path: str = Field(description="Path to write, absolute or relative to the workspace")
    content: str = Field(description="Full file content. This REPLACES the whole file.")


class WriteFileTool(ToolBase[WriteFileInput]):
    name = "write_file"
    description = (
        "Create a new file or completely replace an existing one. To change part of an "
        "existing file use `patch` instead -- this overwrites everything."
    )
    toolset = "file"
    permission_action = "write"
    input_model = WriteFileInput
    # Offered while planning, but only for the note files in `permission.plan_notes` --
    # the plan being written, a devlog, a log. run() refuses everything else itself.
    gates_itself_in_plan_mode = True

    def resource_for(self, args: WriteFileInput) -> str | None:
        return args.path

    async def run(self, args: WriteFileInput, context: ToolContext) -> ToolResult:
        try:
            path = resolve_in_workspace(
                args.path,
                context.workdir,
                allow_outside=context.allow_outside_workspace,
                extra_roots=context.write_roots,
            )
        except PathEscapeError as exc:
            raise ToolError(ToolErrorKind.PERMISSION_DENIED, str(exc)) from exc

        if context.read_only:
            refuse_unless_plan_note(path, args.path, context)

        if path.is_dir():
            raise ToolError(ToolErrorKind.INVALID_ARGS, f"{args.path} is a directory")

        form = TextForm.detect(path.read_bytes()) if path.exists() else None
        outcome = write_text(path, args.content, form=form)

        if context.file_state is not None:
            context.file_state.record(path, path.read_bytes())

        verb = "created" if outcome.created else "overwrote"
        lines = args.content.count("\n") + (0 if args.content.endswith("\n") else 1)
        message = f"{verb} {args.path} ({lines} lines, {outcome.bytes_written} bytes)"

        if outcome.issue is not None:
            message += f"\n\nWARNING: {outcome.issue.describe()}"

        return ToolResult(
            content=message,
            paths=[str(path)],
            metadata={
                "created": outcome.created,
                "lines": lines,
                "bytes": outcome.bytes_written,
            },
        )


register(WriteFileTool())
