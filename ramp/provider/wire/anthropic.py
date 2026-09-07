"""The Anthropic Messages API, spoken directly.

Request: `system` is a block array, messages carry content blocks (`text`, `image`,
`thinking`, `tool_use`, `tool_result`), tools carry `input_schema`. Three prompt-cache
breakpoints -- the system block, the last tool, the last block of the last message --
which is the placement pi and opencode converged on: the frozen system prompt and the
fixed tool set are the stable prefix, and a breakpoint on the newest message caches the
whole conversation so far for the next turn. The API allows four; three leaves room.

Response: SSE with `event:` and `data:` lines. `message_start` carries the prompt
usage, `content_block_start` opens a block by index, `content_block_delta` grows it
(`text_delta`, `thinking_delta`, `input_json_delta`, `signature_delta`), `message_delta`
carries the stop reason and output usage, `message_stop` ends it. Tool arguments arrive
as JSON fragments and go through the same finaliser as the OpenAI wire's, so a
malformed call is a `ToolCall` carrying an error and never `{}` (invariant 1).

Thinking is replayed signed. When thinking is on and the last assistant turn made a
tool call, the API requires that turn's thinking blocks back verbatim with their
signatures; the store keeps them in `message_provider_state` under this wire's key and
`Message.to_openai` hands them here. A block without a signature is sent as text, which
the API accepts, rather than as an unsigned thinking block, which it refuses.

Auth is an API key in `x-api-key`. The consumer OAuth flow pi and opencode carried --
Claude Code's client id, a mandatory "You are Claude Code" system block, a
`claude-cli` user agent -- is impersonation of another client, and opencode removed it
at Anthropic's request; it is not implemented here.
"""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field
from typing import Any

import httpx

from ramp.error.classifier import is_context_overflow
from ramp.error.types import LLMError, LLMErrorKind
from ramp.provider.catalog import context_window_for, max_output_for
from ramp.provider.request import ChatRequest, ModelInfo
from ramp.provider.stream import (
    Completion,
    CompletionDone,
    ReasoningDelta,
    StreamEvent,
    TextDelta,
    ToolCall,
    ToolCallStarted,
    Usage,
    _finalise_call,
    _PartialCall,
    iter_payloads,
)
from ramp.provider.wire.base import (
    Auth,
    WireBase,
    content_parts,
    decode_arguments,
    passthrough_extra,
    reasoning_hint,
    split_system,
    state_of,
    tool_functions,
)
from ramp.util.log import get_logger

log = get_logger(__name__)

ANTHROPIC_VERSION = "2023-06-01"
MESSAGES_PATH = "/v1/messages"
MODELS_LISTING = "/v1/models?limit=1000"
COUNT_PATH = "/v1/messages/count_tokens"

#: The key under which a turn's signed thinking blocks travel back.
STATE_KEY = "anthropic.thinking"

EPHEMERAL = {"type": "ephemeral"}

#: When the loop gives no ceiling. Every ramp builder sets one; this is for a bare
#: `ChatRequest` from a script.
DEFAULT_MAX_TOKENS = 4096

STOP_REASONS = {
    "end_turn": "stop",
    "stop_sequence": "stop",
    "pause_turn": "stop",
    "max_tokens": "length",
    "tool_use": "tool_calls",
    "refusal": "content_filter",
    "sensitive": "content_filter",
}

#: `budget_tokens` for the effort dial on models that take a budget. The API floor is
#: 1,024; the ceiling is the response ceiling itself, applied at build time.
EFFORT_BUDGETS = {"low": 2_048, "medium": 8_192, "high": 16_384}
DEFAULT_BUDGET = 8_192

#: Models that take `thinking: {type: adaptive}` plus `output_config.effort` rather
#: than a token budget. pi's list, 2026-09; a model not matched gets a budget, which
#: every thinking-capable model accepts.
_ADAPTIVE = re.compile(r"(opus-4-[678]|opus-5|sonnet-4-6|sonnet-5|fable-5|mythos)")

TEXT_PLACEHOLDER = "(no content)"


class AnthropicWire(WireBase):
    name = "anthropic"

    # --- request -------------------------------------------------------------------

    def chat_url(self, base: str, model: str, *, stream: bool) -> str:
        return f"{base}{MESSAGES_PATH}"

    def models_urls(self, base: str) -> Sequence[str]:
        return (f"{base}{MODELS_LISTING}",)

    def headers(self, auth: Auth) -> dict[str, str]:
        headers = {"content-type": "application/json", "anthropic-version": ANTHROPIC_VERSION}
        if auth.api_key:
            headers["x-api-key"] = auth.api_key
        return headers

    def payload(self, request: ChatRequest, *, stream: bool) -> dict[str, Any]:
        system, rest = split_system(request.messages)
        thinking, effort = reasoning_hint(request.extra)
        max_tokens = request.max_tokens or DEFAULT_MAX_TOKENS

        body: dict[str, Any] = {
            "model": request.model,
            "max_tokens": max_tokens,
            "messages": convert_messages(rest),
            "stream": stream,
        }
        if system:
            body["system"] = [{"type": "text", "text": system, "cache_control": EPHEMERAL}]

        tools = [
            {
                "name": f["name"],
                "description": f.get("description", ""),
                "input_schema": f.get("parameters") or {"type": "object", "properties": {}},
            }
            for f in tool_functions(request.tools)
        ]
        if tools:
            tools[-1]["cache_control"] = EPHEMERAL
            body["tools"] = tools

        if request.stop:
            body["stop_sequences"] = list(request.stop)
        # Thinking and temperature are mutually exclusive on this API.
        if request.temperature is not None and not thinking:
            body["temperature"] = request.temperature

        body.update(thinking_config(request.model, thinking, effort, max_tokens))
        _mark_last_block(body["messages"])
        body.update(passthrough_extra(request.extra))
        return body

    # --- response ------------------------------------------------------------------

    async def events(self, response: httpx.Response) -> AsyncIterator[StreamEvent]:
        assembler = _Assembler()
        async for line in response.aiter_lines():
            for payload in iter_payloads([line]):
                for event in assembler.feed(payload):
                    yield event
        if not assembler.stopped:
            raise LLMError(
                LLMErrorKind.NETWORK,
                "stream ended without message_stop (connection dropped mid-response)",
            )
        yield CompletionDone(assembler.finish())

    def completion(self, payload: dict[str, Any]) -> Completion:
        assembler = _Assembler()
        assembler.feed({"type": "message_start", "message": payload})
        for index, block in enumerate(payload.get("content") or []):
            if not isinstance(block, dict):
                continue
            assembler.feed({"type": "content_block_start", "index": index, "content_block": block})
            assembler.feed({"type": "content_block_stop", "index": index})
        assembler.feed(
            {
                "type": "message_delta",
                "delta": {"stop_reason": payload.get("stop_reason")},
                "usage": payload.get("usage") or {},
            }
        )
        assembler.feed({"type": "message_stop"})
        return assembler.finish()

    def parse_models(self, payload: Any) -> list[ModelInfo]:
        if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
            return []
        models: list[ModelInfo] = []
        for entry in payload["data"]:
            if isinstance(entry, dict) and isinstance(entry.get("id"), str):
                models.append(
                    ModelInfo(
                        id=entry["id"],
                        context_window=context_window_for("anthropic", entry["id"]),
                        max_output=max_output_for("anthropic", entry["id"]),
                        owned_by="anthropic",
                    )
                )
        return models

    def count_request(self, base: str, model: str, text: str) -> tuple[str, dict[str, Any]]:
        return f"{base}{COUNT_PATH}", {
            "model": model,
            "messages": [{"role": "user", "content": text or TEXT_PLACEHOLDER}],
        }

    def parse_count(self, payload: Any) -> int | None:
        if isinstance(payload, dict) and isinstance(payload.get("input_tokens"), int):
            return payload["input_tokens"]
        return None


# --- request building -----------------------------------------------------------------


def thinking_config(
    model: str, enabled: bool, effort: str | None, max_tokens: int
) -> dict[str, Any]:
    """The `thinking` (and `output_config`) fields for the two dials.

    Two families: models that take a token budget, and newer ones that take
    `adaptive` plus an effort level. Off is `disabled` on the second and simply absent
    on the first -- an explicit `disabled` is refused by older models.
    """
    if _ADAPTIVE.search(model):
        if not enabled:
            return {"thinking": {"type": "disabled"}}
        config: dict[str, Any] = {"thinking": {"type": "adaptive", "display": "summarized"}}
        if effort in EFFORT_BUDGETS:
            config["output_config"] = {"effort": effort}
        return config
    if not enabled:
        return {}
    budget = EFFORT_BUDGETS.get(effort or "", DEFAULT_BUDGET)
    # The budget must be below the response ceiling, and the API floor is 1,024.
    budget = max(1_024, min(budget, max_tokens - 1))
    if budget < 1_024:
        return {}
    return {"thinking": {"type": "enabled", "budget_tokens": budget}}


def convert_messages(messages: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """OpenAI-shaped messages to Anthropic turns.

    Tool results become `tool_result` blocks in a user turn; consecutive user-side
    messages fold into one turn, results first, because the API wants every result
    for an assistant's calls in the very next message. A result whose call is not in
    the visible history -- trimmed or compacted away -- is rendered as text: a
    `tool_result` with no matching `tool_use` is a 400.
    """
    out: list[dict[str, Any]] = []
    seen_calls: set[str] = set()

    def user_turn() -> list[dict[str, Any]]:
        if out and out[-1]["role"] == "user":
            return out[-1]["content"]
        out.append({"role": "user", "content": []})
        return out[-1]["content"]

    for message in messages:
        role = message.get("role")
        if role == "tool":
            call_id = str(message.get("tool_call_id") or "")
            text, images = content_parts(message.get("content"))
            blocks = user_turn()
            if call_id in seen_calls:
                content: Any = text or TEXT_PLACEHOLDER
                if images:
                    content = [{"type": "text", "text": text or TEXT_PLACEHOLDER}] + [
                        _image_block(i) for i in images
                    ]
                block: dict[str, Any] = {
                    "type": "tool_result",
                    "tool_use_id": call_id,
                    "content": content,
                }
                # Results must precede any text in the same turn.
                first_text = next(
                    (i for i, b in enumerate(blocks) if b["type"] != "tool_result"), len(blocks)
                )
                blocks.insert(first_text, block)
            else:
                blocks.append({"type": "text", "text": f"[tool result for {call_id}]\n{text}"})
                blocks.extend(_image_block(i) for i in images)
            continue

        if role == "assistant":
            blocks_a: list[dict[str, Any]] = list(_thinking_blocks(state_of(message)))
            text = str(message.get("content") or "")
            if text:
                blocks_a.append({"type": "text", "text": text})
            for call in message.get("tool_calls") or ():
                if not isinstance(call, dict):
                    continue
                function = call.get("function") or {}
                call_id = str(call.get("id") or "")
                seen_calls.add(call_id)
                blocks_a.append(
                    {
                        "type": "tool_use",
                        "id": call_id,
                        "name": str(function.get("name") or ""),
                        "input": decode_arguments(function.get("arguments")),
                    }
                )
            if blocks_a:
                out.append({"role": "assistant", "content": blocks_a})
            continue

        # user (and any mid-conversation system, already rewritten by split_system)
        text, images = content_parts(message.get("content"))
        blocks = user_turn()
        if text:
            blocks.append({"type": "text", "text": text})
        blocks.extend(_image_block(i) for i in images)
        if not blocks:
            blocks.append({"type": "text", "text": TEXT_PLACEHOLDER})

    # Every assistant tool_use must be answered before the conversation continues; an
    # unanswered one at the very end is the model's own pending call and is fine.
    return out


def _thinking_blocks(state: dict[str, str]) -> list[dict[str, Any]]:
    """Signed thinking blocks to replay, from the stored state. Unsigned ones are
    dropped: their text is already in `reasoning`, which is not sent, and the API
    refuses a thinking block without a signature."""
    raw = state.get(STATE_KEY)
    if not raw:
        return []
    try:
        blocks = json.loads(raw)
    except ValueError:
        return []
    out: list[dict[str, Any]] = []
    for block in blocks if isinstance(blocks, list) else []:
        if not isinstance(block, dict):
            continue
        if block.get("redacted"):
            out.append({"type": "redacted_thinking", "data": block["redacted"]})
        elif block.get("signature"):
            out.append(
                {
                    "type": "thinking",
                    "thinking": block.get("thinking", ""),
                    "signature": block["signature"],
                }
            )
    return out


def _image_block(image: Any) -> dict[str, Any]:
    return {
        "type": "image",
        "source": {"type": "base64", "media_type": image.media_type, "data": image.data},
    }


def _mark_last_block(messages: list[dict[str, Any]]) -> None:
    """The third breakpoint: the last block of the last message."""
    if not messages:
        return
    blocks = messages[-1]["content"]
    if blocks:
        blocks[-1] = {**blocks[-1], "cache_control": EPHEMERAL}


# --- response assembly ----------------------------------------------------------------


@dataclass
class _Block:
    kind: str
    text: list[str] = field(default_factory=list)
    signature: list[str] = field(default_factory=list)
    redacted: str = ""
    call: _PartialCall | None = None


class _Assembler:
    """One attempt's blocks, by index, into one `Completion`."""

    def __init__(self) -> None:
        self._blocks: dict[int, _Block] = {}
        self._order: list[int] = []
        self._model: str | None = None
        self._usage: dict[str, Any] = {}
        self._stop_reason: str | None = None
        self.stopped = False

    def feed(self, payload: dict[str, Any]) -> list[StreamEvent]:
        kind = payload.get("type")
        if kind == "error":
            raise _error(payload.get("error"))
        if kind == "message_start":
            message = payload.get("message") or {}
            if isinstance(message.get("model"), str):
                self._model = message["model"]
            self._merge_usage(message.get("usage"))
            return []
        if kind == "content_block_start":
            return self._start(payload)
        if kind == "content_block_delta":
            return self._delta(payload)
        if kind == "message_delta":
            delta = payload.get("delta") or {}
            if isinstance(delta.get("stop_reason"), str):
                self._stop_reason = delta["stop_reason"]
            self._merge_usage(payload.get("usage"))
            return []
        if kind == "message_stop":
            self.stopped = True
        # ping, content_block_stop, and anything new: nothing to assemble.
        return []

    def _merge_usage(self, usage: Any) -> None:
        """Field by field, only what is present: a proxy that omits `input_tokens` on
        `message_delta` must not zero what `message_start` reported."""
        if isinstance(usage, dict):
            for key, value in usage.items():
                if isinstance(value, int):
                    self._usage[key] = value

    def _start(self, payload: dict[str, Any]) -> list[StreamEvent]:
        index = payload.get("index")
        block = payload.get("content_block")
        if not isinstance(index, int) or not isinstance(block, dict):
            return []
        kind = str(block.get("type") or "")
        entry = _Block(kind=kind)
        self._blocks[index] = entry
        self._order.append(index)
        events: list[StreamEvent] = []
        if kind == "text" and block.get("text"):
            entry.text.append(str(block["text"]))
            events.append(TextDelta(str(block["text"])))
        elif kind == "thinking":
            if block.get("thinking"):
                entry.text.append(str(block["thinking"]))
                events.append(ReasoningDelta(str(block["thinking"])))
            if block.get("signature"):
                entry.signature.append(str(block["signature"]))
        elif kind == "redacted_thinking":
            entry.redacted = str(block.get("data") or "")
        elif kind == "tool_use":
            call = _PartialCall(
                index=index, id=str(block.get("id") or ""), name=str(block.get("name") or "")
            )
            # A non-streamed response carries the whole input here; a streamed one
            # sends `{}` and then fragments. Only a non-empty object is arguments.
            if isinstance(block.get("input"), dict) and block["input"]:
                call.args.append(json.dumps(block["input"]))
            entry.call = call
            if call.name:
                call.announced = True
                events.append(ToolCallStarted(index=index, id=call.id, name=call.name))
        return events

    def _delta(self, payload: dict[str, Any]) -> list[StreamEvent]:
        index = payload.get("index")
        delta = payload.get("delta")
        entry = self._blocks.get(index) if isinstance(index, int) else None
        if entry is None or not isinstance(delta, dict):
            return []
        kind = delta.get("type")
        if kind == "text_delta" and isinstance(delta.get("text"), str) and delta["text"]:
            entry.text.append(delta["text"])
            return [TextDelta(delta["text"])]
        if (
            kind == "thinking_delta"
            and isinstance(delta.get("thinking"), str)
            and delta["thinking"]
        ):
            entry.text.append(delta["thinking"])
            return [ReasoningDelta(delta["thinking"])]
        if kind == "signature_delta" and isinstance(delta.get("signature"), str):
            entry.signature.append(delta["signature"])
        elif kind == "input_json_delta" and entry.call is not None:
            fragment = delta.get("partial_json")
            if isinstance(fragment, str) and fragment:
                entry.call.args.append(fragment)
        return []

    def finish(self) -> Completion:
        text: list[str] = []
        reasoning: list[str] = []
        calls: list[ToolCall] = []
        thinking: list[dict[str, str]] = []
        truncated = self._stop_reason == "max_tokens"
        for index in self._order:
            block = self._blocks[index]
            if block.kind == "text":
                text.append("".join(block.text))
            elif block.kind == "thinking":
                thought = "".join(block.text)
                reasoning.append(thought)
                signature = "".join(block.signature)
                if signature:
                    thinking.append({"thinking": thought, "signature": signature})
            elif block.kind == "redacted_thinking" and block.redacted:
                thinking.append({"redacted": block.redacted})
            elif block.kind == "tool_use" and block.call is not None:
                calls.append(_finalise_call(block.call, truncated=truncated))

        state = {STATE_KEY: json.dumps(thinking)} if thinking else {}
        return Completion(
            text="".join(text),
            reasoning="\n\n".join(r for r in reasoning if r),
            tool_calls=calls,
            finish_reason=STOP_REASONS.get(self._stop_reason or "", self._stop_reason),
            usage=_usage(self._usage) if self._usage else None,
            model=self._model,
            provider_state=state,
        )


def _usage(raw: dict[str, Any]) -> Usage:
    prompt = int(raw.get("input_tokens") or 0)
    cache_read = int(raw.get("cache_read_input_tokens") or 0)
    cache_write = int(raw.get("cache_creation_input_tokens") or 0)
    completion = int(raw.get("output_tokens") or 0)
    # `input_tokens` is the uncached part alone; the window holds all three.
    total_prompt = prompt + cache_read + cache_write
    return Usage(
        prompt_tokens=total_prompt,
        completion_tokens=completion,
        total_tokens=total_prompt + completion,
        cache_read_tokens=cache_read,
        cache_write_tokens=cache_write,
    )


def _error(error: Any) -> LLMError:
    """An in-stream `error` event. `overloaded_error` is the one worth retrying."""
    if not isinstance(error, dict):
        return LLMError(LLMErrorKind.PROVIDER_ERROR, str(error))
    message = str(error.get("message") or error.get("type") or "provider error")
    kind_name = str(error.get("type") or "")
    if kind_name == "overloaded_error" or kind_name == "rate_limit_error":
        return LLMError(LLMErrorKind.RATE_LIMIT, message)
    if kind_name == "authentication_error" or kind_name == "permission_error":
        return LLMError(LLMErrorKind.AUTH, message)
    if is_context_overflow(message):
        return LLMError(LLMErrorKind.CONTEXT_OVERFLOW, message)
    return LLMError(LLMErrorKind.PROVIDER_ERROR, message)
