"""exit_plan -- the model says its plan is ready, and the handoff begins.

Only offered in plan mode with a wired `PlanHandler` (the registry's `plan_only`
gate), which is what makes it the *graceful* exit: the plan becomes an artifact, the
approval becomes one explicit act, and the mode flip is something that happens TO the
turn rather than a keystroke the user has to remember alongside it. The turn ends
with the decision -- `metadata["turn_final"]` -- so the model never keeps sampling
against a system prompt that still describes plan mode.
"""

from __future__ import annotations

import contextlib

from pydantic import BaseModel, Field

from ramp.agent.plan import PlanRequest, parse_steps, title_from_body, write_plan_file
from ramp.permission.notes import is_plan_note, note_patterns
from ramp.tool.base import ToolBase, ToolContext, ToolResult
from ramp.tool.registry import register


class ExitPlanInput(BaseModel):
    # Optional on purpose. A required field the body already carries is a wall the
    # model cannot see: live, one wrote a finished plan headed `# MuxTer ...`, left
    # `title` out, and re-sent the identical call twelve times against
    # `title: Field required`. The heading is the title.
    title: str = Field(
        default="",
        max_length=100,
        description=(
            "A short name for the plan, the way a commit subject names a change. "
            "Optional -- the plan's own first heading is used when it is omitted."
        ),
    )
    plan: str = Field(
        min_length=20,
        description=(
            "The full plan in markdown. Write the concrete steps as `- [ ]` checkbox "
            "lines -- on approval they become your task list."
        ),
    )


class ExitPlanTool(ToolBase[ExitPlanInput]):
    name = "exit_plan"
    description = (
        "Present your finished plan for approval. Call this once your investigation "
        "is done and the plan is concrete; the user will approve it (which ends plan "
        "mode and starts execution) or ask for changes. Do not call it with a draft."
    )
    toolset = "planning"
    permission_action = None
    input_model = ExitPlanInput
    # Mutating in the honest sense -- approval changes the session's whole state --
    # and self-gating so the registry offers it in plan mode at all. `plan_only` is
    # the inverse gate: nowhere BUT plan mode.
    mutates = True
    gates_itself_in_plan_mode = True
    plan_only = True

    async def run(self, args: ExitPlanInput, context: ToolContext) -> ToolResult:
        body = args.plan.strip()
        title = args.title.strip() or title_from_body(body)

        if context.plan_handler is None:
            # Defensive: the registry should never offer the tool without a handler.
            # If it happens anyway, record the plan and end the turn -- a proposal
            # with nobody to hear it is still worth keeping.
            path = write_plan_file(context.workdir, title, body)
            return ToolResult(
                content=f"nobody can approve a plan in this session; recorded at {path}",
                paths=[str(path)],
                metadata={"plan_decision": "recorded", "title": title,
                          "turn_final": f"Plan recorded at {path}."},
            )

        # Best-effort pre-write, through the same wall write_file uses: if the user
        # narrowed `plan_notes` to exclude PLAN.md, planning may not write it -- the
        # approval click is the consent that writes it then.
        patterns = note_patterns(context.config)
        wrote_early = is_plan_note(context.workdir / "PLAN.md", context.workdir, patterns)
        if wrote_early:
            write_plan_file(context.workdir, title, body)

        decision = await context.plan_handler(PlanRequest(title=title, body=body))

        # Record the proposal whatever the answer. `land()` writes the approved row;
        # without this one a declined plan left no trace at all, so the only available
        # measure of plan mode counted approvals and called everything else silence.
        store = context.session_store
        if store is not None and not decision.approved:
            with contextlib.suppress(Exception):
                await store.add_plan(context.session_id, title=title, body=body)

        steps = len(parse_steps(body)) or 1
        if decision.approved:
            landed = (decision.preset or "dev").upper()
            final = (
                f"Plan approved — {title}. Executing under {landed}; "
                f"{steps} task(s) seeded from the plan."
            )
            content = (
                f"The user approved the plan. Plan mode is over: the next turn runs "
                f"under the {landed} preset with your task list seeded from the "
                "plan's steps. PLAN.md holds the full text."
            )
        else:
            final = f"Plan proposed — {title}. Awaiting your feedback."
            why = decision.reason or "changes requested"
            content = (
                f"The plan was not approved yet ({why}). You are still in plan mode; "
                "if feedback arrives, revise and call exit_plan again."
            )

        return ToolResult(
            content=content,
            metadata={
                "plan_decision": "approved" if decision.approved else "tweak",
                "title": title,
                "preset": decision.preset or "",
                "turn_final": final,
            },
        )


register(ExitPlanTool())
