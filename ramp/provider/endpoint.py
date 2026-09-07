"""HTTP transport for an OpenAI-compatible endpoint.

Everything local speaks this protocol -- Ollama, llama.cpp, vLLM, LM Studio -- and so
do the hosted providers worth targeting. Protocol and framing are therefore fixed, and
"adding a provider" collapses to a URL plus an optional key (ARCH.md §1).

This module owns the bytes; ``stream.py`` owns their meaning. Keeping them separate is
what makes the parser testable against recorded traffic.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field
from typing import Any

import httpx

from ramp.error.classifier import classify_exception, classify_status
from ramp.error.types import LLMError, LLMErrorKind
from ramp.provider.stream import (
    Completion,
    CompletionDone,
    StreamEvent,
    TextDelta,
    parse_sse,
)
from ramp.util.log import get_logger

log = get_logger(__name__)

# vLLM and llama.cpp both expose these; Ollama exposes only the OpenAI subset.
TOKENIZE_PATH = "/tokenize"
MODELS_PATH = "/v1/models"
OLLAMA_TAGS_PATH = "/api/tags"
CHAT_PATH = "/v1/chat/completions"


@dataclass(slots=True)
class ModelInfo:
    """One model offered by an endpoint."""

    id: str
    context_window: int | None = None
    size: int | None = None
    digest: str | None = None
    owned_by: str | None = None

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

    def to_payload(self, *, stream: bool) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": self.messages,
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


class Endpoint:
    """A single OpenAI-compatible server.

    One ``httpx.AsyncClient`` is held for the endpoint's lifetime so connections are
    pooled across turns. ``aclose`` must be called; ``ProviderRegistry`` owns that.
    """

    def __init__(
        self,
        name: str,
        url: str,
        *,
        api_key: str | None = None,
        timeout: float = 120.0,
        connect_timeout: float = 5.0,
        stall_timeout: float = 600.0,
        streaming: bool = True,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.name = name
        self.url = url.rstrip("/")
        self.api_key = api_key
        #: Bounds the connect and the wait for a turn's first output. Prefill of a long
        #: context is the slow part, and a server that hangs shows up here.
        self.timeout = timeout
        self._connect_timeout = connect_timeout
        #: Longest silence tolerated after output has started. Once tokens are flowing
        #: a gap is almost never a hang: vLLM buffers an array- or object-typed tool
        #: argument until it is complete and sends it as one chunk, so a large `patch`
        #: call is silent for its whole generation -- minutes at long-context decode
        #: speeds. The per-read timeout used to be `timeout`, which killed every one of
        #: those turns after emitting output, where the chain cannot fail over.
        self.stall_timeout = stall_timeout
        #: Whether to ask for a token stream. `provider.streaming` was declared in the
        #: config schema and passed to nothing, so a server that streams badly could not
        #: be told to stop. Off, the turn arrives in one response and is replayed through
        #: the same assembler, so callers see the same events either way -- just all at
        #: once, which costs the live rendering and nothing else.
        self.streaming = streaming
        #: Cleared the first time `/tokenize` answers "no such endpoint".
        self._can_tokenize = True
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(
            timeout=httpx.Timeout(timeout, connect=connect_timeout),
            headers=self._headers(),
        )

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    def __repr__(self) -> str:
        return f"Endpoint(name={self.name!r}, url={self.url!r})"

    def _generation_timeout(self) -> httpx.Timeout:
        """Per-request timeout for a chat turn: quick to connect, patient once reading."""
        return httpx.Timeout(
            self.timeout, connect=self._connect_timeout, read=self.stall_timeout
        )

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    # --- capability probes ---------------------------------------------------------

    async def list_models(self) -> list[ModelInfo]:
        """List models via /v1/models, falling back to Ollama's /api/tags.

        ``max_model_len`` is read here rather than assumed. A hardcoded context window
        makes every downstream compaction decision meaningless.
        """
        try:
            response = await self._client.get(f"{self.url}{MODELS_PATH}")
        except httpx.HTTPError as exc:
            raise classify_exception(exc, self.name) from exc

        if response.status_code == 200:
            models = _parse_openai_models(_json_or_empty(response))
            if models:
                return models

        try:
            legacy = await self._client.get(f"{self.url}{OLLAMA_TAGS_PATH}")
        except httpx.HTTPError:
            legacy = None

        if legacy is not None and legacy.status_code == 200:
            models = _parse_ollama_tags(_json_or_empty(legacy))
            if models:
                return models

        if response.status_code != 200:
            raise classify_status(
                response.status_code, response.text, self.name, response.headers
            )
        return []

    async def count_tokens(self, text: str, model: str) -> int | None:
        """Exact token count via /tokenize, or None when unsupported.

        Callers fall back to an estimate. Returning None rather than a guess keeps the
        distinction between "measured" and "approximated" visible upstream.

        A "no" is remembered. Not every server implements `/tokenize` -- Ollama does not
        -- and without this every measurement on such an endpoint paid a doomed POST,
        twice per iteration, for the life of the process. One failed probe is enough to
        know.
        """
        if not self._can_tokenize:
            return None
        try:
            response = await self._client.post(
                f"{self.url}{TOKENIZE_PATH}",
                json={"model": model, "prompt": text},
                timeout=httpx.Timeout(10.0, connect=3.0),
            )
        except httpx.HTTPError:
            return None

        if response.status_code in (404, 405, 501):
            # A routing answer, not a transient one: this server does not have the
            # endpoint and will not grow one. Anything else -- 500, a timeout -- might be
            # temporary and is worth asking again.
            self._can_tokenize = False
            return None
        if response.status_code != 200:
            return None
        try:
            payload = response.json()
        except ValueError:
            return None

        count = payload.get("count")
        if isinstance(count, int):
            return count
        tokens = payload.get("tokens")
        return len(tokens) if isinstance(tokens, list) else None

    async def health(self) -> bool:
        """Cheap liveness probe. Any HTTP answer at all counts as up."""
        for path in (MODELS_PATH, "/health", "/"):
            try:
                response = await self._client.get(
                    f"{self.url}{path}", timeout=httpx.Timeout(5.0, connect=2.0)
                )
            except httpx.HTTPError:
                continue
            if response.status_code < 500:
                return True
        return False

    # --- chat ----------------------------------------------------------------------

    async def stream_chat(self, request: ChatRequest) -> AsyncIterator[StreamEvent]:
        """Stream one turn, yielding parser events and ending with ``CompletionDone``.

        Cancellation propagates: ``client.stream`` is an async context manager, so a
        cancelled task closes the underlying connection on the way out rather than
        leaving the server generating into a socket nobody reads.
        """
        if not self.streaming:
            completion = await self.complete_nonstreaming(request)
            if completion.text:
                yield TextDelta(completion.text)
            yield CompletionDone(completion)
            return

        payload = request.to_payload(stream=True)

        try:
            async with self._client.stream(
                "POST",
                f"{self.url}{CHAT_PATH}",
                json=payload,
                timeout=self._generation_timeout(),
            ) as response:
                if response.status_code != 200:
                    body = (await response.aread()).decode("utf-8", "replace")
                    raise classify_status(
                        response.status_code, body, self.name, response.headers
                    )

                events = parse_sse(response.aiter_lines())
                # The server answers with headers at once and the first chunk after
                # prefill, so this wait -- not the socket read timeout, which is the
                # stall limit -- is what bounds a hung or overloaded server.
                try:
                    first = await asyncio.wait_for(events.__anext__(), self.timeout)
                except TimeoutError as exc:
                    raise LLMError(
                        LLMErrorKind.TIMEOUT,
                        f"no output within {self.timeout:.0f}s",
                        self.name,
                        source=exc,
                    ) from exc
                yield first
                async for event in events:
                    yield event

        except LLMError:
            raise
        except httpx.HTTPError as exc:
            raise classify_exception(exc, self.name) from exc
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # Everything else, classified rather than allowed to escape. This is the
            # class of bug CLAUDE.md already records once: `response.json()` raises
            # `JSONDecodeError`, which is a `ValueError`, and a `ValueError` passed
            # straight through every `httpx.HTTPError` and `LLMError` handler between
            # here and the top of the caller. `FallbackChain.stream` catches only
            # `LLMError`, so an unclassified failure meant no health recording, no
            # failover, and a raw traceback where a typed error belonged.
            raise LLMError(
                LLMErrorKind.MALFORMED_RESPONSE,
                f"{type(exc).__name__}: {exc}",
                self.name,
            ) from exc

    async def complete(self, request: ChatRequest) -> Completion:
        """Stream a turn and return only the assembled completion."""
        async for event in self.stream_chat(request):
            if isinstance(event, CompletionDone):
                return event.completion
        raise LLMError(
            LLMErrorKind.MALFORMED_RESPONSE, "stream produced no completion", self.name
        )

    async def complete_nonstreaming(
        self, request: ChatRequest, *, timeout: float | None = None
    ) -> Completion:
        """Single-shot request for servers or situations where streaming is unwanted.

        Used by compaction summarisation, where nothing renders the tokens anyway.
        ``timeout`` overrides the client's own for this one request: the discovery
        bench shares the scan's short-timeout client, and a cold prefill on a slow
        box legitimately takes longer than a probe is allowed to.
        """
        try:
            if timeout is None:
                # One silent read for the whole generation: the stall limit, not the
                # first-output one, is the honest bound.
                response = await self._client.post(
                    f"{self.url}{CHAT_PATH}",
                    json=request.to_payload(stream=False),
                    timeout=self._generation_timeout(),
                )
            else:
                response = await self._client.post(
                    f"{self.url}{CHAT_PATH}",
                    json=request.to_payload(stream=False),
                    timeout=timeout,
                )
        except httpx.HTTPError as exc:
            raise classify_exception(exc, self.name) from exc

        if response.status_code != 200:
            raise classify_status(
                response.status_code, response.text, self.name, response.headers
            )

        try:
            payload = response.json()
        except ValueError as exc:
            raise LLMError(
                LLMErrorKind.MALFORMED_RESPONSE, "response was not JSON", self.name, source=exc
            ) from exc

        return _completion_from_response(payload)


def _completion_from_response(payload: dict[str, Any]) -> Completion:
    """Convert a non-streamed response body into the same Completion shape.

    Reuses the streaming assembler by replaying the message as a single delta, so both
    paths share one implementation of tool-call decoding.
    """
    from ramp.provider.stream import CompletionAssembler

    raw_choices = payload.get("choices")
    choices: list[Any] = raw_choices if isinstance(raw_choices, list) and raw_choices else [{}]
    choice: dict[str, Any] = choices[0] if isinstance(choices[0], dict) else {}
    raw_message = choice.get("message")
    message: dict[str, Any] = raw_message if isinstance(raw_message, dict) else {}

    delta: dict[str, Any] = {}
    for key in ("content", "reasoning", "reasoning_content", "tool_calls"):
        if message.get(key):
            delta[key] = message[key]

    assembler = CompletionAssembler()
    assembler.feed_payload(
        {
            "model": payload.get("model"),
            "usage": payload.get("usage"),
            "choices": [{"index": 0, "delta": delta, "finish_reason": choice.get("finish_reason")}],
        }
    )
    return assembler.finish()


def _parse_openai_models(payload: Any) -> list[ModelInfo]:
    if not isinstance(payload, dict):
        return []
    data = payload.get("data")
    if not isinstance(data, list):
        return []

    models: list[ModelInfo] = []
    for entry in data:
        if not isinstance(entry, dict):
            continue
        model_id = entry.get("id")
        if not isinstance(model_id, str):
            continue
        models.append(
            ModelInfo(
                id=model_id,
                context_window=_context_window(entry),
                owned_by=entry.get("owned_by") if isinstance(entry.get("owned_by"), str) else None,
            )
        )
    return models


def _context_window(entry: dict[str, Any]) -> int | None:
    """The window this model is actually serving, wherever the server chose to put it.

    vLLM puts `max_model_len` on the entry. **llama.cpp puts `n_ctx` inside `meta`**, and
    looking only at the top level reported "context unknown" for a box that was answering
    with the number in the same response -- which then failed the usable-context floor and
    was passed over for every role. Found on a real endpoint serving a 284B model at
    163,840.

    `n_ctx` is preferred over `n_ctx_train` deliberately: the first is what was loaded and
    is the real constraint, the second is what the weights could support. That box reports
    163,840 loaded against 1,048,576 trained, and sending it a million tokens would fail.
    """
    direct = _first_int(entry, "max_model_len", "context_length", "max_context_length")
    if direct is not None:
        return direct
    meta = entry.get("meta")
    if isinstance(meta, dict):
        return _first_int(meta, "n_ctx", "n_ctx_train")
    return None


def _parse_ollama_tags(payload: Any) -> list[ModelInfo]:
    if not isinstance(payload, dict):
        return []
    entries = payload.get("models")
    if not isinstance(entries, list):
        return []

    models: list[ModelInfo] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        name = entry.get("name") or entry.get("model")
        if not isinstance(name, str):
            continue
        models.append(
            ModelInfo(
                id=name,
                size=entry.get("size") if isinstance(entry.get("size"), int) else None,
                digest=entry.get("digest") if isinstance(entry.get("digest"), str) else None,
            )
        )
    return models


def _first_int(payload: dict[str, Any], *keys: str) -> int | None:
    for key in keys:
        value = payload.get(key)
        if isinstance(value, int) and value > 0:
            return value
    return None


def _json_or_empty(response: httpx.Response) -> dict[str, Any]:
    """Parse a model-list body, treating an unparseable one as an empty list.

    A 200 is not a promise of JSON. Scanning a real network turned up a host answering
    200 with HTML at `/v1/models`, and `response.json()` raises `JSONDecodeError` --
    which is a `ValueError`, so it passed straight through every `httpx.HTTPError` and
    `LLMError` handler between here and the top of the scan, and took the whole thing
    down. An unreadable body means the same thing as no models: this is not a server we
    can use.
    """
    try:
        payload = response.json()
    except ValueError:
        return {}
    return payload if isinstance(payload, dict) else {}


def parse_models_payload(raw: str | dict[str, Any]) -> list[ModelInfo]:
    """Public helper so fixtures can be parsed without a live server."""
    payload = json.loads(raw) if isinstance(raw, str) else raw
    return _parse_openai_models(payload) or _parse_ollama_tags(payload)
