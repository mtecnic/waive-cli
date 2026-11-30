"""tasks -- the session's background subagents: list, wait for, read or cancel them."""

from __future__ import annotations

from pydantic import BaseModel, Field

from ramp.agent.delegation import render
from ramp.error.types import ToolError, ToolErrorKind
from ramp.tool.base import ToolBase, ToolContext, ToolResult
from ramp.tool.registry import register

ACTIONS = ("list", "wait", "result", "cancel")


class TasksInput(BaseModel):
    action: str = Field(description=f"One of: {', '.join(ACTIONS)}")
    ids: list[str] = Field(
        default_factory=list,
        description=(
            "Task ids from `delegate` (t1, t2, ...) or watch ids from `process` (w1, ...). "
            "Empty or ['all'] means every one."
        ),
    )
    timeout: int = Field(
        default=120, ge=1, le=900, description="Seconds to wait, for action='wait'"
    )


class TasksTool(ToolBase[TasksInput]):
    name = "tasks"
    description = (
        "The subagents you started with delegate(background=true). `list` shows each "
        "one's state; `wait` blocks until the named ones finish (use it only when you "
        "have nothing else to do -- results are delivered to you anyway); `result` "
        "reads a finished one's report now; `cancel` stops them. `list` and `cancel` "
        "cover the processes you are watching too."
    )
    toolset = "planning"
    permission_action = None
    mutates = False
    requires_handler = "background"
    handler_missing = "there are no background subagents here (a subagent cannot delegate)"
    input_model = TasksInput

    async def run(self, args: TasksInput, context: ToolContext) -> ToolResult:
        background = context.background
        if background is None:
            raise ToolError(ToolErrorKind.SERVICE_UNAVAILABLE, self.handler_missing or "")
        if args.action not in ACTIONS:
            raise ToolError(
                ToolErrorKind.INVALID_ARGS,
                f"unknown action {args.action!r}; choose one of {', '.join(ACTIONS)}",
            )
        records = background.select(args.ids)
        watches = background.select_watches(args.ids) if args.action in ("list", "cancel") else []
        if not records and not watches:
            known = ", ".join(t.id for t in [*background.tasks, *background.watches]) or "none"
            return ToolResult(content=f"[no such background tasks; known: {known}]")

        if args.action == "list":
            return ToolResult(content="\n".join(r.describe() for r in [*records, *watches]))

        if args.action == "cancel":
            stopped = await background.cancel(records)
            unwatched = await background.unwatch(watches)
            return ToolResult(
                content=f"Cancelled {stopped} running subagent(s) and {unwatched} watch(es)."
            )
        if not records:
            known = ", ".join(t.id for t in background.tasks) or "none"
            return ToolResult(content=f"[no such background subagents; known: {known}]")

        if args.action == "wait":
            finished = await background.wait(records, timeout=float(args.timeout))
            lines = "\n".join(r.describe() for r in records)
            if not finished:
                return ToolResult(
                    content=f"Still running after {args.timeout}s:\n{lines}\n"
                    "Their results will be delivered when they finish."
                )
            return ToolResult(
                content=f"Finished:\n{lines}\nTheir results are delivered at your next step."
            )

        # result
        done = [r for r in records if r.result is not None]
        if not done:
            return ToolResult(content="[none of these has finished yet]")
        return ToolResult(
            content=render([r.result for r in done])
            + (
                "\n\n(A writer's changes are applied when its result is delivered, "
                "not by reading it here.)"
                if any(r.task.write for r in done)
                else ""
            )
        )


register(TasksTool())
