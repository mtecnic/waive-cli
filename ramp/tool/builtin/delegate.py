"""delegate -- hand a bounded investigation to a subagent."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field, field_validator

from ramp.agent.delegation import DelegationTask, render
from ramp.error.types import ToolError, ToolErrorKind
from ramp.tool.base import ToolBase, ToolContext, ToolResult
from ramp.tool.lenient import fold_object
from ramp.tool.registry import register

# Goals accepted per call. Deliberately well above `agent.max_subagents`, which caps how
# many run *at once*: the semaphore queues the rest. Refusing instead costs a whole round
# and makes the model re-plan its fan-out -- it asked for nine investigations, one per
# subsystem, and lost an iteration to being told no.
MAX_TASKS = 12


#: Attempts one best-of-N delegation may run.
MAX_ATTEMPTS = 5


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

    attempts: int = Field(
        default=1,
        ge=1,
        le=MAX_ATTEMPTS,
        description=(
            "With write=true and one goal: run this many subagents on it independently "
            "and keep only the best -- the first whose `check` passes, else the smallest "
            "change. Worth it for a fix that may take several tries."
        ),
    )
    check: str | None = Field(
        default=None,
        description=(
            "A shell command each attempt must pass in its own copy of the repository, "
            "e.g. 'python -m pytest -q tests/test_x.py'. Decides which attempt lands."
        ),
    )
    background: bool = Field(
        default=False,
        description=(
            "Start the subagents and return at once instead of waiting for them. Use it "
            "when you have other work to do meanwhile: carry on, and each result is "
            "delivered to you as a message when it finishes (or check with `tasks`). A "
            "writer's changes are applied when its result is delivered. Leave it off "
            "when your very next step needs the answer."
        ),
    )

    @field_validator("goals", mode="before")
    @classmethod
    def _goals_as_text(cls, goals: Any) -> Any:
        """Accept a goal written as an object, folded into the one string it means.

        The schema asks for strings, and a model reached for objects anyway --
        `{"goal": ..., "context": ..., "pattern": ..., "target": ...}` -- and got
        `invalid_arguments` on all three, then had to reissue the whole delegation.
        An object with no text under any lead key still fails validation as before.
        """
        if not isinstance(goals, list):
            return goals
        return [
            (fold_object(goal) or goal) if isinstance(goal, dict) else goal for goal in goals
        ]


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

        if args.attempts > 1:
            if args.background:
                raise ToolError(
                    ToolErrorKind.INVALID_ARGS,
                    "attempts > 1 runs in the foreground: the attempts are compared "
                    "before any lands. Drop `background`, or use one attempt.",
                )
            return await _best_of(args, goals, delegator, context)

        tasks = [
            DelegationTask(goal=g, context=args.context, write=args.write, check=args.check)
            for g in goals
        ]
        background = getattr(context, "background", None)
        if args.background and background is not None:
            started = background.start(delegator, tasks)
            ids = [t.id for t in started]
            listed = "\n".join(f"- {t.id}: {t.task.goal[:120]}" for t in started)
            return ToolResult(
                content=(
                    f"Started {len(started)} subagent(s) in the background:\n{listed}\n\n"
                    "Carry on with other work. Each result is delivered to you as a "
                    "message when it finishes"
                    + (", and a writer's changes are applied then" if args.write else "")
                    + ". `tasks` lists, waits for or cancels them. Tell the user what you "
                    "handed off."
                ),
                metadata={"subagents": len(started), "background": True, "ids": ids,
                          "write": args.write},
            )

        # `background` without a session to own the tasks (a bare context) runs in the
        # foreground: the work still happens, just not concurrently with the turn.
        results = await delegator.delegate_all(tasks, cancel=context.cancel)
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


async def _best_of(args: DelegateInput, goals: list[str], delegator: Any, context: ToolContext) -> ToolResult:
    """N writers on one goal; only the winner's patch reaches the workspace.

    Each attempt works and is checked in its own worktree, so a failing attempt never
    touches the tree. Rotating across the subagent model pool, the attempts are also
    a comparison of models -- reported per attempt."""
    from ramp.agent.worktree import apply_patch

    if not args.write or len(goals) != 1:
        raise ToolError(
            ToolErrorKind.INVALID_ARGS,
            "attempts > 1 needs write=true and exactly one goal",
        )
    tasks = [
        DelegationTask(goal=goals[0], context=args.context, write=True, land=False, check=args.check)
        for _ in range(args.attempts)
    ]
    results = await delegator.delegate_all(tasks, cancel=context.cancel)
    candidates = [r for r in results if r.ok and r.diff.strip()]
    passing = [r for r in candidates if r.check_passed]
    pool = passing if args.check else candidates
    winner = min(pool, key=lambda r: len(r.diff)) if pool else None

    lines = [f"{args.attempts} attempts at: {goals[0]}"]
    for index, result in enumerate(results, 1):
        verdict = (
            "failed to run" if not result.ok
            else "no change" if not result.diff.strip()
            else "check passed" if result.check_passed
            else "check failed" if result.check_passed is False
            else "changed files"
        )
        mark = "  <- applied" if result is winner else ""
        lines.append(f"  {index}. {verdict} · {len(result.files_changed)} file(s) · {result.seconds:.0f}s{mark}")
    if winner is None:
        tail = next((r.check_output for r in results if r.check_output), "")
        lines.append(
            "\nNo attempt " + ("passed the check" if args.check else "changed anything")
            + "; nothing was applied." + (f"\nLast check output:\n{tail[-800:]}" if tail else "")
        )
        return ToolResult(content="\n".join(lines), is_error=True, metadata={"attempts": args.attempts, "applied": False})

    applied, skipped = await apply_patch(Path(context.workdir), winner.diff)
    lines.append(f"\nApplied attempt {results.index(winner) + 1}: {', '.join(applied) or 'nothing'}")
    if skipped:
        lines.append("Did not apply: " + "; ".join(f"{p} ({why})" for p, why in skipped))
    lines.append(f"\nIts report:\n{winner.summary}")
    return ToolResult(
        content="\n".join(lines),
        paths=applied,
        metadata={
            "attempts": args.attempts,
            "applied": True,
            "passed": len(passing),
            "files_changed": applied,
        },
    )
