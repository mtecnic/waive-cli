"""Structured errors, retry, classification and escalation (ARCH.md §10)."""

from ramp.error.classifier import classify_exception, classify_status, classify_tool_exception
from ramp.error.escalation import (
    Escalation,
    EscalationChoice,
    EscalationKind,
    Escalator,
)
from ramp.error.retry import RetryPolicy
from ramp.error.types import (
    ConfigError,
    LLMError,
    LLMErrorKind,
    StaleContentError,
    ToolError,
    ToolErrorKind,
)

__all__ = [
    "ConfigError",
    "Escalation",
    "EscalationChoice",
    "EscalationKind",
    "Escalator",
    "LLMError",
    "LLMErrorKind",
    "RetryPolicy",
    "StaleContentError",
    "ToolError",
    "ToolErrorKind",
    "classify_exception",
    "classify_status",
    "classify_tool_exception",
]
