"""The wire seam: what differs between providers, and nothing else.

`Endpoint` owns the transport -- the pooled client, the two timeouts, the first-output
wait, error classification -- and a `Wire` owns the dialect: where a chat request goes,
what headers and body it carries, and how the response bytes become `StreamEvent`s.
Everything above the seam (`FallbackChain`, `ProviderRegistry`, the agent loop, the
budget) speaks one vocabulary: OpenAI-shaped message dicts in, `Completion` out.

That vocabulary is the internal canonical form because it is what the store already
holds (`Message.to_openai`) and what every local server speaks. A native wire
translates *from* it at the last moment, the way images become `image_url` parts only at
the send site. The alternative -- a provider-neutral message model threaded through the
loop, the store and the archive -- would touch every module to serve three dialects.

Rule carried over from `stream.py`: a test feeds recorded *bytes* through the real
transport and the real decoder. A wire is exercised through `httpx.MockTransport`,
never by handing it ready-made events.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

import httpx

from ramp.provider.request import ChatRequest, ModelInfo
from ramp.provider.stream import Completion, StreamEvent


@dataclass(slots=True)
class Auth:
    """What an endpoint presents. `api_key` is the resolved plaintext, or None."""

    api_key: str | None = None
    #: Bedrock's signing region; Vertex's location. Ignored by wires that have none.
    region: str | None = None
    #: Free-form, wire-specific: an AWS profile name, a Vertex project, an OAuth
    #: credentials path. Never logged.
    options: dict[str, str] = field(default_factory=dict)


class Wire(Protocol):
    """One provider dialect. Stateless; one instance serves every endpoint using it."""

    #: The `api:` value in config.
    name: str
    #: Whether `Endpoint.count_tokens` should bother asking.
    counts_tokens: bool

    def chat_url(self, base: str, model: str, *, stream: bool) -> str: ...

    def models_urls(self, base: str) -> Sequence[str]:
        """Candidate listing URLs, tried in order until one yields models."""
        ...

    def headers(self, auth: Auth) -> dict[str, str]:
        """Static per-endpoint headers. Per-request signing goes in `sign`."""
        ...

    def sign(
        self, method: str, url: str, headers: dict[str, str], body: bytes, auth: Auth
    ) -> dict[str, str]:
        """Per-request headers derived from the body (SigV4). Default: none."""
        ...

    def payload(self, request: ChatRequest, *, stream: bool) -> dict[str, Any]: ...

    def events(self, response: httpx.Response) -> AsyncIterator[StreamEvent]:
        """Decode a streaming response, ending with exactly one `CompletionDone`."""
        ...

    def completion(self, payload: dict[str, Any]) -> Completion:
        """Decode a non-streaming response body."""
        ...

    def parse_models(self, payload: Any) -> list[ModelInfo]: ...

    def count_request(self, base: str, model: str, text: str) -> tuple[str, dict[str, Any]]:
        """URL and JSON body of a token-count request. Only if `counts_tokens`."""
        ...

    def parse_count(self, payload: Any) -> int | None: ...


# --- shared by every wire -------------------------------------------------------------


def encode_body(payload: dict[str, Any]) -> bytes:
    """One serialisation for every wire, so a signature is computed over what is sent."""
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
