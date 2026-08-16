"""delegate -- hand a bounded investigation to a subagent."""

from __future__ import annotations

from pydantic import BaseModel, Field

from ramp.agent.delegation import DelegationTask, render
from ramp.error.types import ToolError, ToolErrorKind
from ramp.tool.base import ToolBase, ToolContext, ToolResult
from ramp.tool.registry import register

MAX_TASKS = 4


class DelegateInput(BaseModel):
    goals: list[str] = Field(
        description=(
            "One self-contained question per subagent. Each is answered independently "
            "with no knowledge of the others, so do not split one question across two."
        )
    )
    context: str = Field(
        default="",
        description="Background every subagent should have. Keep it short.",
    )


class DelegateTool(ToolBase[DelegateInput]):
    name = "delegate"
    description = (
        "Send investigation work to subagents and get back their findings. Use this "
        "when answering a question would mean reading many files you do not otherwise "
        "need in context -- 'where is auth handled?', 'which callers pass a None here?'. "
        "Subagents can only read and search; they cannot change anything. Ask several "
        "independent questions at once and they run in parallel."
    )
    toolset = "planning"
    permission_action = None
    mutates = False
    input_model = DelegateInput

    async def run(self, args: DelegateInput, context: ToolContext) -> ToolResult:
        delegator = context.delegator
        if delegator is None:
            raise ToolError(
                ToolErrorKind.SERVICE_UNAVAILABLE,
                "delegation is not available here (a subagent cannot delegate again)",
            )

        goals = [g.strip() for g in args.goals if g.strip()]
        if not goals:
            raise ToolError(ToolErrorKind.INVALID_ARGS, "goals must not be empty")
        if len(goals) > MAX_TASKS:
            raise ToolError(
                ToolErrorKind.INVALID_ARGS,
                f"at most {MAX_TASKS} subagents at once (got {len(goals)})",
            )

        results = await delegator.delegate_all(
            [DelegationTask(goal=g, context=args.context) for g in goals]
        )
        failed = [r for r in results if not r.ok]

        return ToolResult(
            content=render(results),
            is_error=len(failed) == len(results),
            metadata={"subagents": len(results), "failed": len(failed)},
        )


register(DelegateTool())
