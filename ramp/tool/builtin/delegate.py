"""delegate -- hand a bounded investigation to a subagent."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field, field_validator

from ramp.agent.delegation import DelegationTask, render
from ramp.error.types import ToolError, ToolErrorKind
from ramp.tool.base import ToolBase, ToolContext, ToolResult
from ramp.tool.registry import register

# Goals accepted per call. Deliberately well above `agent.max_subagents`, which caps how
# many run *at once*: the semaphore queues the rest. Refusing instead costs a whole round
# and makes the model re-plan its fan-out -- it asked for nine investigations, one per
# subsystem, and lost an iteration to being told no.
MAX_TASKS = 12


#: The keys a goal written as an object carries its question under.
_GOAL_KEYS = ("goal", "question", "task", "prompt")


class DelegateInput(BaseModel):
    goals: list[str] = Field(
        description=(
            "One self-contained question per subagent, phrased as what you want to "
            "know rather than what to read. Each is answered independently with no "
            "knowledge of the others, so do not split one question across two."
        )
    )
    context: str = Field(
        default="",
        description="Background every subagent should have. Keep it short.",
    )
    write: bool = Field(
        default=False,
        description=(
            "Let the subagents change files. Each works in its own private copy of the "
            "repository and its changes are applied to yours when it finishes. Give "
            "each one a separate set of files: two subagents editing the same file "
            "will not merge, and the second one's work is rejected."
        ),
    )

    @field_validator("goals", mode="before")
    @classmethod
    def _goals_as_text(cls, goals: Any) -> Any:
        """Accept a goal written as an object, folded into the one string it means.

        The schema asks for strings, and a model reached for objects anyway --
        `{"goal": ..., "context": ..., "pattern": ..., "target": ...}` -- and got
        `invalid_arguments` on all three, then had to reissue the whole delegation.
        The question leads; every other field follows as a labelled line, so nothing it
        meant to pass on is dropped. Anything else still fails validation as before.
        """
        if not isinstance(goals, list):
            return goals
        folded: list[Any] = []
        for goal in goals:
            if isinstance(goal, dict):
                lead = next((goal[k] for k in _GOAL_KEYS if isinstance(goal.get(k), str)), None)
                if lead is None:
                    folded.append(goal)
                    continue
                rest = [f"{k}: {v}" for k, v in goal.items() if k not in _GOAL_KEYS and v not in (None, "")]
                folded.append("\n".join([lead, *rest]))
            else:
                folded.append(goal)
        return folded


class DelegateTool(ToolBase[DelegateInput]):
    name = "delegate"
    description = (
        "Answer a question by sending a subagent to find out, instead of reading the "
        "files yourself. You get back the answer; the files it read never enter your "
        "context. This is how you investigate anything you do not need to keep in "
        "front of you -- 'where is auth handled?', 'which callers pass None here?', "
        "'what does this module export?'. Reading it yourself costs you the whole file "
        "for the rest of the turn; delegating costs you a paragraph. Ask several "
        "independent questions at once and they run in parallel. With write=true they "
        "make changes instead, each in its own private copy of the repository, applied "
        "to yours when they finish -- which is also how documents, reports and "
        "repetitive multi-file edits get written: partition the work so no two "
        "subagents touch one file, and review what comes back."
    )
    toolset = "planning"
    permission_action = None
    mutates = False
    # Hidden wherever no Delegator is wired -- which is every subagent (depth stays
    # 1). Before this gate, 4 of the first 36 recorded delegate calls were subagents
    # burning a round on the refusal below; hiding the tool costs nothing.
    requires_handler = "delegator"
    handler_missing = "delegation is not available here (a subagent cannot delegate again)"
    input_model = DelegateInput

    async def run(self, args: DelegateInput, context: ToolContext) -> ToolResult:
        delegator = context.delegator
        if delegator is None:
            # The registry refuses before run() -- this is for bare contexts.
            raise ToolError(ToolErrorKind.SERVICE_UNAVAILABLE, self.handler_missing or "")

        goals = [g.strip() for g in args.goals if g.strip()]
        if not goals:
            raise ToolError(ToolErrorKind.INVALID_ARGS, "goals must not be empty")
        if len(goals) > MAX_TASKS:
            raise ToolError(
                ToolErrorKind.INVALID_ARGS,
                f"at most {MAX_TASKS} questions per call (got {len(goals)}). "
                "Ask the most important ones now and the rest afterwards.",
            )

        # `mutates` is False on this tool, because delegating an *investigation* changes
        # nothing and should stay available in plan mode. Only this argument makes the
        # call mutating, so the plan-mode check has to happen here rather than in the
        # registry's blanket one.
        if args.write and context.read_only:
            raise ToolError(
                ToolErrorKind.PERMISSION_DENIED,
                "plan mode is active, so subagents cannot change files. Delegate the "
                "investigation instead, and put the changes in your plan.",
            )

        results = await delegator.delegate_all(
            [DelegationTask(goal=g, context=args.context, write=args.write) for g in goals],
            cancel=context.cancel,
        )
        failed = [r for r in results if not r.ok]
        changed = sorted({path for r in results for path in r.files_changed})

        return ToolResult(
            content=render(results),
            is_error=len(failed) == len(results),
            paths=changed,
            metadata={
                "subagents": len(results),
                "failed": len(failed),
                "write": args.write,
                "files_changed": changed,
            },
        )


register(DelegateTool())
