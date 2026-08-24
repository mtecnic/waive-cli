"""Structured errors, retry and classification (ARCH.md §10)."""

from ramp.error.classifier import classify_exception, classify_status, classify_tool_exception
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
