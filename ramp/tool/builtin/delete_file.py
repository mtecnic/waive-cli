"""delete_file -- remove one file in the workspace.

``delete`` sat in every permission preset and no tool emitted it. Half-wired
mechanisms are the failure ``scripts/uncalled.py`` exists for. Directories are
refused: recursive delete is a shell finding, not a structured tool.
"""

from __future__ import annotations

from pydantic import BaseModel, Field

from ramp.error.types import ToolError, ToolErrorKind
from ramp.tool.access import resolve_writable
from ramp.tool.base import ToolBase, ToolContext, ToolResult
from ramp.tool.registry import register


class DeleteFileInput(BaseModel):
    path: str = Field(description="File to delete, relative to the workspace")


class DeleteFileTool(ToolBase[DeleteFileInput]):
    name = "delete_file"
    description = (
        "Delete one file in the workspace. Directories are refused. Prefer this over "
        "`rm` for a single file."
    )
    toolset = "file"
    permission_action = "delete"
    mutates = True
    input_model = DeleteFileInput

    def resource_for(self, args: DeleteFileInput) -> str | None:
        return args.path

    async def run(self, args: DeleteFileInput, context: ToolContext) -> ToolResult:
        path = resolve_writable(args.path, context)

        if path.is_dir():
            raise ToolError(ToolErrorKind.INVALID_ARGS, f"{args.path} is a directory")
        if not path.is_file():
            raise ToolError(ToolErrorKind.NOT_FOUND, f"{args.path} does not exist")

        path.unlink()
        if context.file_state is not None:
            context.file_state.forget(path)

        return ToolResult(
            content=f"deleted {args.path}",
            paths=[str(path)],
            metadata={"path": args.path},
        )


register(DeleteFileTool())
