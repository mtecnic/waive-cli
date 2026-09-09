"""The request and model-listing types every wire shares.

`ChatRequest` is the internal canonical form: OpenAI-shaped messages and tool schemas,
because that is what the store holds and what every local server speaks. `to_payload`
is the OpenAI rendering; the native wires translate from the same fields.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any


@dataclass(slots=True)
class ModelInfo:
    """One model offered by an endpoint."""

    id: str
    context_window: int | None = None
    size: int | None = None
    digest: str | None = None
    owned_by: str | None = None
    #: The largest response the model will produce, when the listing says. Hosted
    #: providers cap this independently of the window; local servers do not.
    max_output: int | None = None

    @property
    def short_name(self) -> str:
        """Last path segment -- real vLLM ids are filesystem paths."""
        return self.id.rsplit("/", 1)[-1]


@dataclass(slots=True)
class ChatRequest:
    model: str
    messages: list[dict[str, Any]]
    tools: Sequence[dict[str, Any]] | None = None
    temperature: float | None = None
    max_tokens: int | None = None
    stop: Sequence[str] | None = None
    extra: dict[str, Any] = field(default_factory=dict)
    #: Whose turn this is, for telemetry only. `to_payload` builds the body field
    #: by field, so this never reaches a server. Without it the `provider.request`
    #: span -- the one record carrying the endpoint, the model and the duration --
    #: was the one record a consumer could not attribute to a session.
    session_id: str | None = None

    def to_payload(self, *, stream: bool) -> dict[str, Any]:
        """The OpenAI chat-completions body."""
        from ramp.provider.wire.base import strip_state

        payload: dict[str, Any] = {
            "model": self.model,
            "messages": strip_state(self.messages),
            "stream": stream,
        }
        if self.tools:
            payload["tools"] = list(self.tools)
            payload["tool_choice"] = "auto"
        if self.temperature is not None:
            payload["temperature"] = self.temperature
        if self.max_tokens is not None:
            payload["max_tokens"] = self.max_tokens
        if self.stop:
            payload["stop"] = list(self.stop)
        if stream:
            # Ask for a usage block in the final chunk. Servers that do not support
            # stream_options ignore it; those that do give us exact token accounting.
            payload["stream_options"] = {"include_usage": True}
        payload.update(self.extra)
        return payload
