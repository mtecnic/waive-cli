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

The route / protocol / auth split follows opencode's `packages/llm`
(github.com/anomalyco/opencode, MIT).
"""

from __future__ import annotations

import base64
import json
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

import httpx

from ramp.error.types import LLMError, LLMErrorKind
from ramp.provider.request import ChatRequest, ModelInfo
from ramp.provider.stream import Completion, CompletionDone, StreamEvent, iter_payloads


@dataclass(slots=True)
class Auth:
    """What an endpoint presents. `api_key` is the resolved plaintext, or None."""

    api_key: str | None = None
    #: Bedrock's signing region; Vertex's location. Ignored by wires that have none.
    region: str | None = None
    #: A live bearer token, when the credential is one that rotates. Written by
    #: `refresher`, read by the wire's `headers`.
    bearer: str | None = None
    #: Awaited by the transport before every request. Refreshes `bearer` when it is
    #: about to expire -- Google ADC tokens last an hour and a session lasts longer.
    refresher: Callable[[Auth], Awaitable[None]] | None = None
    #: Free-form, wire-specific: an AWS profile name, a credentials path. Never logged.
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

    def parse_window(self, payload: Any) -> int | None:
        """The window a token-count response states alongside the count, if it does."""
        ...


class WireBase:
    """Defaults shared by the wires that have nothing to sign and count tokens."""

    counts_tokens = True

    def parse_window(self, payload: Any) -> int | None:
        return None

    def sign(
        self, method: str, url: str, headers: dict[str, str], body: bytes, auth: Auth
    ) -> dict[str, str]:
        return {}


class SseAssembler(Protocol):
    """What `sse_events` drives: one attempt's payloads into one completion."""

    finished: bool

    def feed(self, payload: dict[str, Any]) -> list[StreamEvent]: ...

    def finish(self) -> Completion: ...


async def sse_events(
    response: httpx.Response, assembler: SseAssembler, *, cut: str
) -> AsyncIterator[StreamEvent]:
    """Decode an SSE body through `assembler`, ending with one `CompletionDone`.

    A stream that ends before the assembler saw its terminal marker is a dropped
    connection, and `cut` names the marker: handing the loop a silently truncated
    turn is the failure this guards against.
    """
    async for line in response.aiter_lines():
        for payload in iter_payloads([line]):
            for event in assembler.feed(payload):
                yield event
    if not assembler.finished:
        raise LLMError(
            LLMErrorKind.NETWORK, f"stream ended without {cut} (connection dropped mid-response)"
        )
    yield CompletionDone(assembler.finish())


def int_field(payload: Any, key: str) -> int | None:
    """An integer field of a JSON object, or None -- for the count endpoints."""
    if isinstance(payload, dict) and isinstance(payload.get(key), int):
        return payload[key]
    return None


def open_turn(turns: list[dict[str, Any]], role: str, key: str) -> list[dict[str, Any]]:
    """The block list of the last turn if it has `role`, else of a new one.

    Every native API wants consecutive same-side messages folded into one turn --
    a run of tool results above all -- and this is the one place that folds them.
    """
    if turns and turns[-1]["role"] == role:
        return turns[-1][key]
    turns.append({"role": role, key: []})
    return turns[-1][key]


#: What a native wire sends where the API refuses an empty block.
TEXT_PLACEHOLDER = "(no content)"


# --- shared by every wire -------------------------------------------------------------


def encode_body(payload: dict[str, Any]) -> bytes:
    """One serialisation for every wire, so a signature is computed over what is sent."""
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


# --- shared by the native wires ------------------------------------------------------


def split_system(messages: Sequence[dict[str, Any]]) -> tuple[str, list[dict[str, Any]]]:
    """Lift leading system messages out, joined, for wires with a system field.

    A system message mid-conversation is kept in place as a user message with a
    marker: the native APIs refuse the role there, and dropping it loses text.
    """
    system: list[str] = []
    rest: list[dict[str, Any]] = []
    for message in messages:
        if message.get("role") == "system" and not rest:
            system.append(text_of(message.get("content")))
        elif message.get("role") == "system":
            rest.append({"role": "user", "content": f"[system]\n{text_of(message.get('content'))}"})
        else:
            rest.append(message)
    return "\n\n".join(s for s in system if s), rest


def text_of(content: Any) -> str:
    """The text of an OpenAI-shaped content value: a string, or the text parts joined."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            str(part.get("text", ""))
            for part in content
            if isinstance(part, dict) and part.get("type") == "text"
        )
    return ""


@dataclass(slots=True)
class ImagePart:
    media_type: str
    data: str  # base64


def content_parts(content: Any) -> tuple[str, list[ImagePart]]:
    """Text plus decoded data-URL images of one message's content."""
    if not isinstance(content, list):
        return (content if isinstance(content, str) else ""), []
    text: list[str] = []
    images: list[ImagePart] = []
    for part in content:
        if not isinstance(part, dict):
            continue
        if part.get("type") == "text":
            text.append(str(part.get("text", "")))
        elif part.get("type") == "image_url":
            url = (part.get("image_url") or {}).get("url", "")
            image = _decode_data_url(url)
            if image is not None:
                images.append(image)
    return "".join(text), images


def _decode_data_url(url: str) -> ImagePart | None:
    if not url.startswith("data:"):
        return None
    header, _, data = url[5:].partition(",")
    media_type, _, encoding = header.partition(";")
    if encoding != "base64" or not media_type:
        return None
    try:
        base64.b64decode(data, validate=True)
    except ValueError:
        return None
    return ImagePart(media_type=media_type, data=data)


def reasoning_hint(extra: dict[str, Any]) -> tuple[bool, str | None]:
    """The two reasoning dials, read back from the OpenAI-wire form.

    The loop renders them as `chat_template_kwargs` because that is what vLLM wants; a
    native wire translates them and never forwards the block. Returns (enabled, effort)
    where effort is None for the model's default.
    """
    kwargs = extra.get("chat_template_kwargs")
    if not isinstance(kwargs, dict):
        return True, None
    enabled = kwargs.get("enable_thinking", True) is not False
    effort = kwargs.get("reasoning_effort")
    return enabled, (effort if isinstance(effort, str) else None)


def passthrough_extra(extra: dict[str, Any]) -> dict[str, Any]:
    """`extra` minus the OpenAI-only reasoning block, for wires that forward the rest."""
    return {k: v for k, v in extra.items() if k != "chat_template_kwargs"}


def tool_functions(tools: Iterable[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """The `function` objects of OpenAI tool schemas: name, description, parameters."""
    out: list[dict[str, Any]] = []
    for tool in tools or ():
        function = tool.get("function") if isinstance(tool, dict) else None
        if isinstance(function, dict) and isinstance(function.get("name"), str):
            out.append(function)
    return out


def call_names(messages: Sequence[dict[str, Any]]) -> dict[str, str]:
    """tool_call_id -> function name, from every assistant message. Gemini and Bedrock
    address a result by the call's name; the OpenAI tool message carries only the id."""
    names: dict[str, str] = {}
    for message in messages:
        for call in message.get("tool_calls") or ():
            if isinstance(call, dict):
                function = call.get("function") or {}
                if isinstance(call.get("id"), str) and isinstance(function.get("name"), str):
                    names[call["id"]] = function["name"]
    return names


def decode_arguments(raw: Any) -> dict[str, Any]:
    """Arguments for a replayed call. The wire form is already repaired by
    `ToolCallRecord.to_openai`, so a failure here means an empty object."""
    if isinstance(raw, dict):
        return raw
    try:
        parsed = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def state_of(message: dict[str, Any]) -> dict[str, str]:
    """The per-provider replay state a stored message carried (`Message.to_openai`)."""
    state = message.get(PROVIDER_STATE_KEY)
    return state if isinstance(state, dict) else {}


def strip_state(messages: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """The messages without the replay key: an unknown field is a 400 on a strict
    OpenAI server, and the OpenAI wire has no use for it."""
    return [
        {k: v for k, v in m.items() if k != PROVIDER_STATE_KEY} if PROVIDER_STATE_KEY in m else m
        for m in messages
    ]


#: The message-dict key `Message.to_openai` uses for state a wire must replay -- a
#: signed thinking block, a thought signature. Only ever present on stored assistant
#: messages that had some; every wire strips or translates it, none forwards it.
PROVIDER_STATE_KEY = "provider_state"
