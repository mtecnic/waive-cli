"""Asking the user a question mid-run: the contract, shared by every front end.

The system prompt has told the model to "stop and ask one specific question" since the
beginning, with no mechanism to do it -- capability gap #7. This is the mechanism,
built exactly like the plan handoff next door (`agent/plan.py`): the model calls the
`ask_user` tool, an `AskHandler` wired at the composition root (invariant 6) puts the
question in front of whoever is there, and the answer travels back as the tool result.

The non-interactive story is the design's load-bearing half, per invariant 16: a run
with nobody in it must never block on a human answer. So there is no auto-deny path --
the registry simply never *offers* the tool when no handler is wired (the same
visibility gate `exit_plan` uses), and the prompt's ask-when-blocked instruction is
already swapped out for "assume and proceed" in non-interactive sessions.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass


@dataclass(slots=True)
class AskRequest:
    """One question for the user, and the shortcut answers the model offered.

    Deliberately just the question: how it is presented and what answering looks
    like are the handler's business -- the TUI knows about modals and the headless
    runner knows about stdin, and the tool should know neither.
    """

    question: str
    #: Optional quick answers, shown as one-keystroke choices. Free text is always
    #: also accepted; these exist so the common case is one keypress, not typing.
    options: tuple[str, ...] = ()


#: Wired at the composition root; the TUI supplies a modal, headless reads a line.
#: Returns the user's answer, or "" -- the refusing default everywhere it is read --
#: when the question was dismissed unanswered.
AskHandler = Callable[[AskRequest], Awaitable[str]]
