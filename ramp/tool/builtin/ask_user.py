"""ask_user -- one specific question, answered by whoever is watching.

The system prompt has always said "if you are genuinely blocked, stop and ask one
specific question"; this tool is the mechanism that instruction was missing (capability
gap #7). The registry offers it only when an `AskHandler` is wired (`requires_handler`),
so an unattended run -- cron, a piped `waive run`, a subagent -- never sees a tool that
would block on a human, and those runs already carry the "assume and proceed" prompt
instead.

The empty answer is the refusing default, exactly as everywhere else in the ask
machinery: a dismissed modal, a ctrl-c, an EOF on stdin all come back as "" and become
"proceed on your best judgment" -- never a fabricated answer.
"""

from __future__ import annotations

from pydantic import BaseModel, Field

from ramp.agent.ask import AskRequest
from ramp.error.types import ToolError, ToolErrorKind
from ramp.tool.base import ToolBase, ToolContext, ToolResult
from ramp.tool.registry import register


class AskUserInput(BaseModel):
    question: str = Field(
        min_length=1,
        description="One specific question. Say what you will do if there is no answer.",
    )
    options: list[str] | None = Field(
        default=None,
        max_length=6,
        description=(
            "Up to 6 short answers to offer as one-keystroke choices. The user can "
            "always type a free-text answer instead; omit for open questions."
        ),
    )


class AskUserTool(ToolBase[AskUserInput]):
    name = "ask_user"
    description = (
        "Ask the user one specific question and wait for the answer. Use it only when "
        "genuinely blocked: information only the user has, or an ambiguous requirement "
        "where the wrong guess wastes real work. Never for permission to proceed -- "
        "the permission system handles that -- and never to narrate progress."
    )
    toolset = "general"
    permission_action = None
    mutates = False
    requires_handler = "ask_handler"
    handler_missing = (
        "ask_user is unavailable: nobody is present to answer. Proceed on "
        "your best judgment and state the assumption you made."
    )
    input_model = AskUserInput

    async def run(self, args: AskUserInput, context: ToolContext) -> ToolResult:
        if context.ask_handler is None:
            # The registry hides and refuses this before run() -- this branch is for
            # bare contexts constructed in tests or scripts.
            raise ToolError(
                ToolErrorKind.PERMISSION_DENIED,
                "nobody is present to answer. Proceed on your best judgment and "
                "state the assumption you made.",
            )

        options = tuple(option.strip() for option in (args.options or []) if option.strip())
        answer = await context.ask_handler(AskRequest(question=args.question, options=options))
        answer = (answer or "").strip()

        if not answer:
            return ToolResult(
                content=(
                    "[The user dismissed the question without answering. Proceed on "
                    "your best judgment and state the assumption you made.]"
                ),
                metadata={"question": args.question, "answered": False},
            )
        return ToolResult(
            content=f"The user answered: {answer}",
            metadata={"question": args.question, "answered": True},
        )


register(AskUserTool())
