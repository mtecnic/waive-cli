"""Typed session events (ARCH.md §4).

The agent loop publishes; the UI subscribes. Nothing in the loop imports the TUI, and
nothing in the TUI drives the loop -- that decoupling is what lets ramp run headless,
under cron, or behind a TUI without changing the loop.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ramp.error.types import LLMError, ToolError
from ramp.tool.base import ToolResult


@dataclass(slots=True)
class TurnStart:
    session_id: str
    iteration: int
    model: str


@dataclass(slots=True)
class TextDeltaEvent:
    text: str


@dataclass(slots=True)
class ReasoningDeltaEvent:
    text: str


@dataclass(slots=True)
class ToolCallStartEvent:
    call_id: str
    name: str
    arguments: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class ToolResultEvent:
    call_id: str
    name: str
    result: ToolResult
    duration_ms: float = 0.0


@dataclass(slots=True)
class SessionReady:
    """What the agent starts a session carrying.

    Skills and memory are injected into the system prompt silently; without this the
    user has no way to know which ones are shaping the answers.
    """

    session_id: str
    model: str = ""
    skill_count: int = 0
    memory_entries: int = 0
    tools: int = 0
    ignore_active: bool = False
    hooks: int = 0
    # Messages waiting to be archived; -1 means archiving is off, and the session card
    # hides the entry entirely rather than showing a zero nobody asked about.
    archive_pending: int = -1
    recovered: list[str] = field(default_factory=list)
    # "trusted", or "untrusted -- skipped: …", or "" when the project declares
    # nothing executable. Untrusted hooks and skills are otherwise silently absent.
    project_trust: str = ""


@dataclass(slots=True)
class HookFiredEvent:
    """A user hook ran. Otherwise a hook rewriting files is completely invisible."""

    event: str
    tool_name: str
    blocked: bool = False
    output: str = ""


@dataclass(slots=True)
class PermissionDecisionEvent:
    """A permission decision reached for a tool call.

    Published by the loop from the result's metadata after every call that went
    through the permission layer. Renderers show unprompted denials -- the ones the
    user never saw a dialog for -- and stay quiet about the rest.
    """

    action: str
    resource: str | None
    tool_name: str | None
    allowed: bool
    prompted: bool
    reason: str
    findings: tuple[str, ...] = ()


@dataclass(slots=True)
class CompactionEvent:
    messages_before: int
    messages_after: int
    tokens_before: int
    tokens_after: int
    method: str


@dataclass(slots=True)
class DoomLoopEvent:
    tool_name: str
    repeat_count: int


@dataclass(slots=True)
class CheckpointEvent:
    """A git checkpoint was taken before the turn's first mutating tool call."""

    ref: str
    files_tracked: int


@dataclass(slots=True)
class TurnComplete:
    session_id: str
    text: str
    iterations: int
    prompt_tokens: int = 0
    completion_tokens: int = 0
    duration_ms: float = 0.0
    context_used: int = 0
    context_window: int = 0
    context_measured: bool = True
    # Files a mutating tool touched this turn. Collected because after a ten-step
    # turn "what did it actually change?" is the first thing anyone asks.
    files_changed: list[str] = field(default_factory=list)
    # True when the turn ran out of tool-call rounds rather than finishing. A goal
    # loop must know: otherwise it re-prompts and the agent starts exploring again
    # from scratch, and three of those look identical to being stuck.
    hit_iteration_limit: bool = False


@dataclass(slots=True)
class TurnCancelled:
    session_id: str
    reason: str = "cancelled by user"


@dataclass(slots=True)
class ErrorEvent:
    error: LLMError | ToolError | Exception
    fatal: bool = False

    @property
    def message(self) -> str:
        return str(self.error)


@dataclass(slots=True)
class StatusEvent:
    """Free-form progress line for the status bar (discovery, retries, waiting)."""

    text: str
    level: str = "info"


SessionEvent = (
    SessionReady
    | HookFiredEvent
    | TurnStart
    | TextDeltaEvent
    | ReasoningDeltaEvent
    | ToolCallStartEvent
    | ToolResultEvent
    | PermissionDecisionEvent
    | CompactionEvent
    | DoomLoopEvent
    | CheckpointEvent
    | TurnComplete
    | TurnCancelled
    | ErrorEvent
    | StatusEvent
)
