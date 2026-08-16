"""User escalation for persistent failures.

When the agent cannot make progress on its own -- retries exhausted, the same tool
call repeating, permission refused -- it stops and asks. This module defines *what*
gets asked; the TUI and CLI supply the handler that actually asks it.

Keeping the handler injected (rather than importing the TUI here) is what lets the
headless path escalate by writing to stderr while the TUI escalates via a modal.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import StrEnum


class EscalationKind(StrEnum):
    RETRY_EXHAUSTED = "retry_exhausted"
    DOOM_LOOP = "doom_loop"
    MAX_ITERATIONS = "max_iterations"
    CONTEXT_OVERFLOW = "context_overflow"
    PERMISSION_REFUSED = "permission_refused"
    PROVIDER_UNAVAILABLE = "provider_unavailable"


class EscalationChoice(StrEnum):
    RETRY = "retry"
    CONTINUE = "continue"
    ABORT = "abort"


@dataclass(slots=True)
class Escalation:
    """A question put to the user when the agent is stuck."""

    kind: EscalationKind
    summary: str
    detail: str = ""
    choices: tuple[EscalationChoice, ...] = (
        EscalationChoice.RETRY,
        EscalationChoice.CONTINUE,
        EscalationChoice.ABORT,
    )
    metadata: dict[str, str] = field(default_factory=dict)


# Supplied by the composition root. Returning ABORT is the safe default.
EscalationHandler = Callable[[Escalation], Awaitable[EscalationChoice]]


async def default_handler(escalation: Escalation) -> EscalationChoice:
    """Fallback when no interactive handler is wired.

    Aborts rather than continuing: an unattended agent that silently pushes past a
    doom loop burns tokens and can do damage, whereas stopping is always recoverable.
    """
    return EscalationChoice.ABORT


class Escalator:
    """Routes escalations to the active handler."""

    def __init__(self, handler: EscalationHandler | None = None) -> None:
        self._handler: EscalationHandler = handler or default_handler

    def set_handler(self, handler: EscalationHandler) -> None:
        self._handler = handler

    async def ask(self, escalation: Escalation) -> EscalationChoice:
        return await self._handler(escalation)
