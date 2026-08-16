"""memory -- durable facts carried between sessions."""

from __future__ import annotations

from pydantic import BaseModel, Field

from ramp.error.types import ToolError, ToolErrorKind
from ramp.tool.base import ToolBase, ToolContext, ToolResult
from ramp.tool.registry import register

SCOPES = ("user", "project")


class MemoryInput(BaseModel):
    action: str = Field(description="'add', 'remove' or 'show'")
    scope: str = Field(default="project", description="'user' for preferences, 'project' for this codebase")
    content: str | None = Field(default=None, description="The fact, for add/remove")


class MemoryTool(ToolBase[MemoryInput]):
    name = "memory"
    description = (
        "Remember a durable fact across sessions: a user preference, or a project "
        "constraint that is not obvious from the code. Keep entries short and "
        "high-signal. Do NOT record task progress or anything specific to the current "
        "conversation."
    )
    toolset = "memory"
    permission_action = "write"
    input_model = MemoryInput

    async def run(self, args: MemoryInput, context: ToolContext) -> ToolResult:
        store = context.memory
        if store is None:
            raise ToolError(ToolErrorKind.EXECUTION_ERROR, "memory is not available here")
        if args.scope not in SCOPES:
            raise ToolError(
                ToolErrorKind.INVALID_ARGS, f"scope must be one of {', '.join(SCOPES)}"
            )

        if args.action == "show":
            return ToolResult(content=store.read(args.scope) or "[nothing remembered]")

        if not args.content:
            raise ToolError(
                ToolErrorKind.INVALID_ARGS, f"content is required for action={args.action!r}"
            )

        if args.action == "add":
            store.append(args.scope, args.content)
            return ToolResult(content=f"remembered in {args.scope}: {args.content}")

        if args.action == "remove":
            if store.remove(args.scope, args.content):
                return ToolResult(content=f"removed from {args.scope}")
            return ToolResult(content="no matching entry found", is_error=True)

        raise ToolError(
            ToolErrorKind.INVALID_ARGS, f"action must be add, remove or show (got {args.action!r})"
        )


register(MemoryTool())
