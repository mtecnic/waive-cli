"""HTTP transport for one provider endpoint.

Everything local speaks the OpenAI protocol -- Ollama, llama.cpp, vLLM, LM Studio -- and
so do most hosted providers, so "adding a provider" is usually a URL plus an optional
key (ARCH.md §1). The three that speak their own dialect -- Anthropic, Gemini, Bedrock
-- differ only in what `ramp/provider/wire/` owns: the chat URL, the headers, the body,
and how the response bytes become events. This module owns the bytes; a `Wire` owns
their meaning, and `stream.py` holds the vocabulary both sides share. Keeping them
separate is what makes a decoder testable against recorded traffic.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

import httpx

from ramp.error.classifier import classify_exception, classify_status, stated_window
from ramp.error.types import LLMError, LLMErrorKind
from ramp.provider.hosts import is_local_address
from ramp.provider.request import ChatRequest, ModelInfo
from ramp.provider.stream import (
    Completion,
    CompletionDone,
    StreamEvent,
    TextDelta,
)
from ramp.provider.wire import wire_for
from ramp.provider.wire.base import Auth, Wire, encode_body, passthrough_extra
from ramp.provider.wire.openai import (
    CHAT_PATH,
    MODELS_PATH,
    OLLAMA_TAGS_PATH,
    TOKENIZE_PATH,
    _context_window,
    parse_models_payload,
)
from ramp.util.log import get_logger

log = get_logger(__name__)

#: The reply size `probe_window` asks for: past any real window, so a server that checks
#: limits refuses it and states its own.
PROBE_MAX_TOKENS = 10_000_000

__all__ = [
    "CHAT_PATH",
    "MODELS_PATH",
    "OLLAMA_TAGS_PATH",
    "TOKENIZE_PATH",
    "ChatRequest",
    "Endpoint",
    "ModelInfo",
    "_context_window",
    "parse_models_payload",
]


class Endpoint:
    """A single server, spoken to in its own dialect.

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
        wire: Wire | None = None,
        auth: Auth | None = None,
    ) -> None:
        self.name = name
        self.url = url.rstrip("/")
        self.wire: Wire = wire or wire_for("openai")
        self.auth = auth if auth is not None else Auth(api_key=api_key)
        self.api_key = self.auth.api_key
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
        #: Cleared the first time the count endpoint answers "no such endpoint".
        self._can_tokenize = self.wire.counts_tokens
        #: Windows this server has stated, per model: `/tokenize`'s `max_model_len`, a
        #: probe's refusal, an overflow refusal. Only ever what the server said -- the
        #: registry reads it in place of a guess, never over a listed window.
        self._windows: dict[str, int] = {}
        #: Models `discover_window` has already asked about, so a server that states
        #: nothing is asked once per process, not once per resolve.
        self._window_asked: set[str] = set()
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(
            timeout=httpx.Timeout(timeout, connect=connect_timeout),
            headers=self._headers(),
        )

    def _headers(self) -> dict[str, str]:
        return self.wire.headers(self.auth)

    async def _refresh_auth(self) -> None:
        """Let a rotating credential renew itself before the request that needs it."""
        if self.auth.refresher is not None:
            await self.auth.refresher(self.auth)

    def __repr__(self) -> str:
        return f"Endpoint(name={self.name!r}, url={self.url!r}, api={self.wire.name!r})"

    def _generation_timeout(self) -> httpx.Timeout:
        """Per-request timeout for a chat turn: quick to connect, patient once reading."""
        return httpx.Timeout(self.timeout, connect=self._connect_timeout, read=self.stall_timeout)

    def _request_headers(self, method: str, url: str, body: bytes = b"") -> dict[str, str]:
        """The wire's headers plus any per-request signature over `body`.

        Sent explicitly on every request rather than relying on the client's defaults:
        an injected client -- discovery's shared one, a test's mock transport -- has
        none, and a wire whose key travels in a header would then send nothing.
        """
        static = self._headers()
        return {**static, **self.wire.sign(method, url, static, body, self.auth)}

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    # --- capability probes ---------------------------------------------------------

    async def list_models(self) -> list[ModelInfo]:
        """List what the server serves, trying the wire's listing URLs in order.

        For the OpenAI wire that is /v1/models and then Ollama's /api/tags. The context
        window is read here rather than assumed: a hardcoded one makes every downstream
        compaction decision meaningless.
        """
        await self._refresh_auth()
        first: httpx.Response | None = None
        for url in self.wire.models_urls(self.url):
            try:
                response = await self._client.get(url, headers=self._request_headers("GET", url))
            except httpx.HTTPError as exc:
                if first is None:
                    raise classify_exception(exc, self.name) from exc
                continue
            if first is None:
                first = response
            if response.status_code == 200:
                models = self.wire.parse_models(_json_or_empty(response))
                if models:
                    return models

        if first is not None and first.status_code != 200:
            raise classify_status(first.status_code, first.text, self.name, first.headers)
        return []

    def known_window(self, model: str) -> int | None:
        """The window this server has stated for ``model``, if it has."""
        return self._windows.get(model)

    def _note_window(self, model: str, window: int | None) -> None:
        if window is not None and window > 0 and self._windows.get(model) != window:
            log.info("%s states a %s-token window for %s", self.url, f"{window:,}", model)
            self._windows[model] = window

    async def discover_window(self, model: str) -> int | None:
        """The window, for a model whose listing names none -- or that is not listed.

        `/tokenize` first: it states `max_model_len` on vLLM and tensorfold, and it is
        a request that never queues behind generation. Then `probe_window`. Asked once
        per model; what is learned later (`count_tokens`, an overflow refusal) still
        lands in `known_window`.
        """
        if model in self._windows or model in self._window_asked:
            return self._windows.get(model)
        self._window_asked.add(model)
        await self.count_tokens(".", model)
        if model not in self._windows:
            self._note_window(model, await self.probe_window(model))
        return self._windows.get(model)

    async def probe_window(self, model: str) -> int | None:
        """The context window, read from the server's refusal of an impossible reply.

        For a server whose listing names no window. vLLM, SGLang, TGI and most hosted
        OpenAI-compatible APIs check prompt plus `max_tokens` before generating and
        refuse with "This model's maximum context length is N tokens", which states the
        number. A server that does not check (llama.cpp caps the reply instead) starts
        streaming, and the stream is closed at once, so it costs a token or two. Only
        the OpenAI wire: the native ones list their windows. Never raises.
        """
        if self.wire.name != "openai":
            return None
        await self._refresh_auth()
        url = self.wire.chat_url(self.url, model, stream=True)
        encoded = encode_body({
            "model": model,
            "messages": [{"role": "user", "content": "."}],
            "max_tokens": PROBE_MAX_TOKENS,
            "stream": True,
        })
        try:
            async with self._client.stream(
                "POST",
                url,
                content=encoded,
                headers=self._request_headers("POST", url, encoded),
                timeout=httpx.Timeout(15.0, connect=3.0),
            ) as response:
                if response.status_code == 200:
                    return None
                text = (await response.aread()).decode("utf-8", errors="replace")
        except httpx.HTTPError as exc:
            log.debug("window probe on %s failed: %s", self.url, exc)
            return None
        return stated_window(text)

    async def count_tokens(self, text: str, model: str) -> int | None:
        """Exact token count from the server, or None when unsupported.

        Callers fall back to an estimate. Returning None rather than a guess keeps the
        distinction between "measured" and "approximated" visible upstream.

        A "no" is remembered. Not every server implements `/tokenize` -- Ollama does not
        -- and without this every measurement on such an endpoint paid a doomed POST,
        twice per iteration, for the life of the process. One failed probe is enough to
        know. A wire with no count endpoint at all (Bedrock) never asks.
        """
        if not self._can_tokenize:
            return None
        await self._refresh_auth()
        url, body = self.wire.count_request(self.url, model, text)
        encoded = encode_body(body)
        try:
            response = await self._client.post(
                url,
                content=encoded,
                headers=self._request_headers("POST", url, encoded),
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
        self._note_window(model, self.wire.parse_window(payload))
        return self.wire.parse_count(payload)

    async def health(self) -> bool:
        """Cheap liveness probe. Any HTTP answer at all counts as up."""
        urls = [*self.wire.models_urls(self.url)[:1], f"{self.url}/health", f"{self.url}/"]
        for url in urls:
            try:
                response = await self._client.get(
                    url,
                    headers=self._request_headers("GET", url),
                    timeout=httpx.Timeout(5.0, connect=2.0),
                )
            except httpx.HTTPError:
                continue
            if response.status_code < 500:
                return True
        return False

    # --- chat ----------------------------------------------------------------------

    def _explained(self, error: LLMError, model: str) -> LLMError:
        """The error, with the next step for the three a newcomer meets first.

        What reached the user was `[network] (lan) All connection attempts failed` --
        no URL, no hint that nothing was listening -- and a bare 401 or 404. The endpoint
        is the one place that knows both the address and the model asked for.
        """
        if error.kind is LLMErrorKind.CONTEXT_OVERFLOW:
            # The refusal states the window ("maximum context length is N tokens").
            # Kept so the next resolve replaces a guessed window with it.
            self._note_window(model, stated_window(str(error)))
        if error.kind is LLMErrorKind.NETWORK:
            error.detail += f" -- nothing answered at {self.url}; is the model server running?"
        elif error.kind is LLMErrorKind.AUTH:
            error.detail += (
                f" -- check the key for provider {self.name!r}: "
                f"`waive providers add {self.name} --url {self.url} --key-env <VAR>`"
            )
        elif error.status_code == 404:
            error.detail += (
                f" -- {self.url} may not serve {model!r}; `waive models --all` lists what it does"
            )
        return error

    def _payload(self, request: ChatRequest, *, stream: bool) -> dict[str, Any]:
        """The wire's body, minus what only a local template engine understands.

        `chat_template_kwargs` carries the reasoning dials, and it is a vLLM/llama.cpp
        extension: a Jinja variable, not an API field. The native wires already translate
        it and never forward it, but the OpenAI wire sent it as-is to every OpenAI-style
        host -- openai, groq, mistral, deepseek, together -- and a strict API refuses a
        body with a field it does not know. Local means a local address, the same test
        that keeps a hosted provider out of role assignment.
        """
        body = self.wire.payload(request, stream=stream)
        if self.wire.name == "openai" and not is_local_address(self.url):
            body = passthrough_extra(body)
        return body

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

        url = self.wire.chat_url(self.url, request.model, stream=True)
        body = encode_body(self._payload(request, stream=True))

        try:
            await self._refresh_auth()
            async with self._client.stream(
                "POST",
                url,
                content=body,
                headers=self._request_headers("POST", url, body),
                timeout=self._generation_timeout(),
            ) as response:
                if response.status_code != 200:
                    text = (await response.aread()).decode("utf-8", "replace")
                    raise self._explained(
                        classify_status(response.status_code, text, self.name, response.headers),
                        request.model,
                    )

                events = self.wire.events(response)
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
            raise self._explained(classify_exception(exc, self.name), request.model) from exc
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # Everything else, classified rather than allowed to escape. This class of
            # bug has shipped here once already, in discovery: `response.json()` raises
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
        raise LLMError(LLMErrorKind.MALFORMED_RESPONSE, "stream produced no completion", self.name)

    async def complete_nonstreaming(
        self, request: ChatRequest, *, timeout: float | None = None
    ) -> Completion:
        """Single-shot request for servers or situations where streaming is unwanted.

        Used by compaction summarisation, where nothing renders the tokens anyway.
        ``timeout`` overrides the client's own for this one request: the discovery
        bench shares the scan's short-timeout client, and a cold prefill on a slow
        box legitimately takes longer than a probe is allowed to.
        """
        url = self.wire.chat_url(self.url, request.model, stream=False)
        body = encode_body(self._payload(request, stream=False))
        try:
            await self._refresh_auth()
            response = await self._client.post(
                url,
                content=body,
                headers=self._request_headers("POST", url, body),
                # One silent read for the whole generation: the stall limit, not the
                # first-output one, is the honest bound.
                timeout=self._generation_timeout() if timeout is None else timeout,
            )
        except httpx.HTTPError as exc:
            raise self._explained(classify_exception(exc, self.name), request.model) from exc

        if response.status_code != 200:
            raise self._explained(
                classify_status(response.status_code, response.text, self.name, response.headers),
                request.model,
            )

        try:
            payload: Any = response.json()
        except ValueError as exc:
            raise LLMError(
                LLMErrorKind.MALFORMED_RESPONSE, "response was not JSON", self.name, source=exc
            ) from exc
        if not isinstance(payload, dict):
            raise LLMError(
                LLMErrorKind.MALFORMED_RESPONSE, "response was not a JSON object", self.name
            )

        try:
            return self.wire.completion(payload)
        except LLMError:
            raise
        except Exception as exc:
            raise LLMError(
                LLMErrorKind.MALFORMED_RESPONSE,
                f"{type(exc).__name__}: {exc}",
                self.name,
            ) from exc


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
