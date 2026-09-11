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
    # Survives plan mode with no per-call check, unlike the other tools that set this:
    # memory writes land in the profile directory, never the workspace, and plan mode's
    # guarantee is about the project. A planning agent that cannot remember what it
    # learned re-derives it next session.
    gates_itself_in_plan_mode = True

    async def run(self, args: MemoryInput, context: ToolContext) -> ToolResult:
        store = context.memory
        if store is None:
            raise ToolError(ToolErrorKind.EXECUTION_ERROR, "memory is not available here and will not become available -- say what you "
                "would have remembered and carry on.")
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
            # Removal is exact-match; a near-miss got a bare "not found" and the
            # model's next call was always `show` to see what IS stored. Save the
            # round trip by including the stored entries that share a word.
            words = set(args.content.lower().split())
            stored = store.read(args.scope).splitlines()
            close = [
                line for line in stored
                if words & set(line.lower().split())
            ][:3]
            hint = ("\nStored entries that look close:\n" + "\n".join(close)) if close else ""
            return ToolResult(
                content=f"no matching entry found (removal is exact-match).{hint}",
                is_error=True,
            )

        raise ToolError(
            ToolErrorKind.INVALID_ARGS, f"action must be add, remove or show (got {args.action!r})"
        )


register(MemoryTool())
