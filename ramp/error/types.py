"""Structured error types.

Two families, deliberately separate:

- ``ToolError``  -- something a *tool* did wrong. Always recoverable from the loop's
  point of view: it is serialized back to the model as a tool result so the model can
  correct itself. A tool raising an unstructured exception is a bug.
- ``LLMError``   -- something the *provider* did wrong. May or may not be retryable;
  the loop decides via ``classifier``.

Retryability lives on the *kind*, not on the instance. An earlier design carried an
``is_retryable`` field on the error object as well, which then disagreed with the kind
and was silently ignored by the classifier. One source of truth only.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any


class ToolErrorKind(StrEnum):
    """The 17 tool error kinds (ARCH.md §10)."""

    NOT_IMPLEMENTED = "not_implemented"
    INVALID_ARGS = "invalid_arguments"
    NOT_FOUND = "not_found"
    PERMISSION_DENIED = "permission_denied"
    UNAUTHORIZED = "unauthorized"
    TIMEOUT = "timeout"
    CANCELLED = "cancelled"
    RATE_LIMITED = "rate_limited"
    SERVICE_UNAVAILABLE = "service_unavailable"
    NETWORK_ERROR = "network_error"
    EXECUTION_ERROR = "execution_error"
    TERMINAL_ERROR = "terminal_error"
    CONTEXT_OVERFLOW = "context_overflow"
    AUTH_ERROR = "authentication_error"
    PROVIDER_ERROR = "provider_error"
    CUSTOM = "custom"

    @property
    def is_retryable(self) -> bool:
        return self in _RETRYABLE_TOOL_KINDS


_RETRYABLE_TOOL_KINDS: frozenset[ToolErrorKind] = frozenset(
    {
        ToolErrorKind.TIMEOUT,
        ToolErrorKind.RATE_LIMITED,
        ToolErrorKind.SERVICE_UNAVAILABLE,
        ToolErrorKind.NETWORK_ERROR,
    }
)

#: Kinds that exist so the ARCH table is 16 of 17, with no raise site in `ramp/`.
#: Tools do not go through ``RetryPolicy`` (that is the LLM chain). Do not invent
#: a producer so this set is empty; add a raise where the failure actually happens,
#: then take the kind out of this set. ``BEHAVIOR_UNSUPPORTED`` was never added.
UNUSED_TOOL_ERROR_KINDS: frozenset[ToolErrorKind] = frozenset(
    {
        ToolErrorKind.UNAUTHORIZED,
        ToolErrorKind.RATE_LIMITED,
        ToolErrorKind.NETWORK_ERROR,
        ToolErrorKind.TERMINAL_ERROR,
        ToolErrorKind.CONTEXT_OVERFLOW,
        ToolErrorKind.AUTH_ERROR,
        ToolErrorKind.PROVIDER_ERROR,
        ToolErrorKind.CUSTOM,
    }
)


class LLMErrorKind(StrEnum):
    RATE_LIMIT = "rate_limit"
    AUTH = "authentication"
    CONTEXT_OVERFLOW = "context_overflow"
    PROVIDER_ERROR = "provider_error"
    NETWORK = "network"
    TIMEOUT = "timeout"
    CANCELLED = "cancelled"
    MALFORMED_RESPONSE = "malformed_response"

    @property
    def is_retryable(self) -> bool:
        return self in _RETRYABLE_LLM_KINDS

    @property
    def should_failover(self) -> bool:
        """Whether the fallback chain should try the next endpoint.

        Distinct from retryability: a context overflow is not worth retrying against
        the same endpoint *or* a different one, but a rate limit is worth trying
        elsewhere immediately rather than sleeping.
        """
        return self in _FAILOVER_LLM_KINDS


_RETRYABLE_LLM_KINDS: frozenset[LLMErrorKind] = frozenset(
    {
        LLMErrorKind.RATE_LIMIT,
        LLMErrorKind.NETWORK,
        LLMErrorKind.TIMEOUT,
        LLMErrorKind.PROVIDER_ERROR,
    }
)

_FAILOVER_LLM_KINDS: frozenset[LLMErrorKind] = frozenset(
    {
        LLMErrorKind.RATE_LIMIT,
        LLMErrorKind.NETWORK,
        LLMErrorKind.TIMEOUT,
        LLMErrorKind.PROVIDER_ERROR,
        LLMErrorKind.AUTH,
    }
)


@dataclass(slots=True)
class ToolError(Exception):
    """A structured tool failure.

    ``detail`` is model-facing: it is what the LLM will read, so it should say what
    went wrong and, where possible, what to do instead. ``source`` and ``metadata``
    are for logs and are never shown to the model.
    """

    kind: ToolErrorKind
    detail: str
    source: BaseException | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        Exception.__init__(self, self.detail)

    @property
    def is_retryable(self) -> bool:
        return self.kind.is_retryable

    def to_model_text(self) -> str:
        """Render for the tool-result message the model sees."""
        return f"[{self.kind.value}] {self.detail}"

    def __str__(self) -> str:
        return self.to_model_text()


@dataclass(slots=True)
class LLMError(Exception):
    """A structured provider failure."""

    kind: LLMErrorKind
    detail: str
    provider: str | None = None
    status_code: int | None = None
    source: BaseException | None = None
    #: Seconds the server asked us to wait (`Retry-After`), honoured by the chain and
    #: the endpoint's cooldown, capped by `RetryPolicy.max_server_delay`.
    retry_after: float | None = None
    #: Overrides the kind's retryability when the response itself settles it: a 400 or
    #: 404 that is not an overflow is the same request refused the same way on every
    #: attempt, and retrying it three times with backoff only delayed the message.
    retryable: bool | None = None

    def __post_init__(self) -> None:
        Exception.__init__(self, self.detail)

    @property
    def is_retryable(self) -> bool:
        return self.kind.is_retryable if self.retryable is None else self.retryable

    @property
    def should_failover(self) -> bool:
        return self.kind.should_failover

    def __str__(self) -> str:
        where = f" ({self.provider})" if self.provider else ""
        return f"[{self.kind.value}]{where} {self.detail}"


class ConfigError(Exception):
    """Configuration could not be loaded or is invalid."""


class StaleContentError(Exception):
    """A file changed between the read that informed an edit and the edit itself."""

    def __init__(self, path: str, detail: str = "") -> None:
        self.path = path
        msg = f"{path} changed on disk since it was last read"
        super().__init__(f"{msg}: {detail}" if detail else msg)
