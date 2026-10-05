"""Google's Gemini API, spoken directly -- and Vertex AI, which is the same dialect
behind a different base URL and a bearer token.

Request: `contents` of `user`/`model` turns made of parts -- `text`, `inlineData`,
`functionCall`, `functionResponse` -- with the system prompt in `systemInstruction`,
tools as `functionDeclarations`, and the response ceiling, temperature, stop sequences
and thinking under `generationConfig`. A function call has no id on this API (Gemini 3
issues one; 2.5 does not), so ramp mints one per call and remembers which ids the API
issued, because a minted id must not be echoed back as if the API had made it.

Response: SSE `data:` lines, each a whole `GenerateContentResponse`: the candidate's
parts so far, a `finishReason` when done, `usageMetadata` on every chunk. Text arrives
as deltas; a function call arrives whole, arguments already an object, so the JSON
question does not arise -- a call whose `args` is not an object is still a `ToolCall`
carrying an error (invariant 1). Thought parts (`thought: true`) are reasoning.

Thought signatures are replayed. Gemini 2.5+ signs the parts of a turn that leads to
a function call and requires them back on the next request; they travel in
`Completion.provider_state` under this wire's key, the same channel Anthropic's signed
thinking uses, and are re-attached part by part.

Auth is `x-goog-api-key` for the Gemini API, or `Authorization: Bearer` from the user's
own Application Default Credentials for Vertex (`auth: gcloud`, `ramp/provider/gcloud.py`).

The JSON-schema subset Gemini accepts follows opencode (github.com/anomalyco/opencode,
MIT); thought-signature handling follows pi (github.com/earendil-works/pi, MIT).
"""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field
from typing import Any

import httpx

from ramp.error.types import LLMError, LLMErrorKind, ToolError, ToolErrorKind
from ramp.provider.request import ChatRequest, ModelInfo
from ramp.provider.stream import (
    Completion,
    ReasoningDelta,
    StreamEvent,
    TextDelta,
    ToolCall,
    ToolCallStarted,
    Usage,
)
from ramp.provider.wire.base import (
    TEXT_PLACEHOLDER,
    Auth,
    WireBase,
    call_names,
    content_parts,
    decode_arguments,
    int_field,
    open_turn,
    passthrough_extra,
    reasoning_hint,
    split_system,
    sse_events,
    state_of,
    tool_functions,
)
from ramp.util.log import get_logger

log = get_logger(__name__)

#: Replay state: `{"parts": [{"call": id, "signature": s} | {"text": true, "signature": s}],
#: "issued": [ids the API minted]}`.
THOUGHTS_STATE = "gemini.thoughts"

DEFAULT_MAX_TOKENS = 4096

FINISH_REASONS = {
    "STOP": "stop",
    "MAX_TOKENS": "length",
    "SAFETY": "content_filter",
    "RECITATION": "content_filter",
    "BLOCKLIST": "content_filter",
    "PROHIBITED_CONTENT": "content_filter",
    "SPII": "content_filter",
    "IMAGE_SAFETY": "content_filter",
    "MALFORMED_FUNCTION_CALL": "error",
    "UNEXPECTED_TOOL_CALL": "error",
}

#: `thinkingBudget` by effort for the 2.5 family, which takes a budget. The API's own
#: ceiling is 24,576 on Flash and 32,768 on Pro; high sits under both.
THOUGHT_BUDGETS = {"low": 2_048, "medium": 8_192, "high": 24_576}
#: The 3 family takes a level instead and cannot switch thinking off; Pro's floor is LOW.
EFFORT_LEVELS = {"low": "LOW", "medium": "MEDIUM", "high": "HIGH"}
_LEVEL_FAMILY = re.compile(r"gemini-3|gemma-?4")
_PRO = re.compile(r"-pro")

#: JSON Schema keys the `parameters` field (an OpenAPI subset) refuses.
_SCHEMA_DROP = frozenset(
    {
        "$schema",
        "$id",
        "$defs",
        "definitions",
        "$ref",
        "additionalProperties",
        "examples",
        "allOf",
        "oneOf",
    }
)


class GeminiWire(WireBase):
    name = "gemini"

    # --- request -------------------------------------------------------------------

    def chat_url(self, base: str, model: str, *, stream: bool) -> str:
        method = "streamGenerateContent?alt=sse" if stream else "generateContent"
        return f"{_versioned(base)}/models/{model}:{method}"

    def models_urls(self, base: str) -> Sequence[str]:
        return (f"{_versioned(base)}/models?pageSize=1000",)

    def headers(self, auth: Auth) -> dict[str, str]:
        headers = {"content-type": "application/json"}
        if auth.bearer:
            headers["authorization"] = f"Bearer {auth.bearer}"
        elif auth.api_key:
            headers["x-goog-api-key"] = auth.api_key
        return headers

    def payload(self, request: ChatRequest, *, stream: bool) -> dict[str, Any]:
        system, rest = split_system(request.messages)
        thinking, effort = reasoning_hint(request.extra)

        body: dict[str, Any] = {"contents": convert_messages(rest)}
        if system:
            body["systemInstruction"] = {"parts": [{"text": system}]}
        declarations = [
            {
                "name": f["name"],
                "description": f.get("description", ""),
                "parameters": clean_schema(
                    f.get("parameters") or {"type": "object", "properties": {}}
                ),
            }
            for f in tool_functions(request.tools)
        ]
        if declarations:
            body["tools"] = [{"functionDeclarations": declarations}]

        generation: dict[str, Any] = {"maxOutputTokens": request.max_tokens or DEFAULT_MAX_TOKENS}
        if request.temperature is not None:
            generation["temperature"] = request.temperature
        if request.stop:
            generation["stopSequences"] = list(request.stop)
        generation.update(thinking_config(request.model, thinking, effort))
        body["generationConfig"] = generation
        body.update(passthrough_extra(request.extra))
        return body

    # --- response ------------------------------------------------------------------

    def events(self, response: httpx.Response) -> AsyncIterator[StreamEvent]:
        return sse_events(response, _Assembler(), cut="a finishReason")

    def completion(self, payload: dict[str, Any]) -> Completion:
        assembler = _Assembler()
        assembler.feed(payload)
        return assembler.finish()

    def parse_models(self, payload: Any) -> list[ModelInfo]:
        if not isinstance(payload, dict) or not isinstance(payload.get("models"), list):
            return []
        models: list[ModelInfo] = []
        for entry in payload["models"]:
            if not isinstance(entry, dict) or not isinstance(entry.get("name"), str):
                continue
            methods = entry.get("supportedGenerationMethods")
            if isinstance(methods, list) and "generateContent" not in methods:
                continue
            models.append(
                ModelInfo(
                    id=entry["name"].removeprefix("models/"),
                    context_window=_positive(entry.get("inputTokenLimit")),
                    max_output=_positive(entry.get("outputTokenLimit")),
                    owned_by="google",
                )
            )
        return models

    def count_request(self, base: str, model: str, text: str) -> tuple[str, dict[str, Any]]:
        return f"{_versioned(base)}/models/{model}:countTokens", {
            "contents": [{"role": "user", "parts": [{"text": text or TEXT_PLACEHOLDER}]}]
        }

    def parse_count(self, payload: Any) -> int | None:
        return int_field(payload, "totalTokens")


def _versioned(base: str) -> str:
    """The base with its API version. `https://generativelanguage.googleapis.com` is
    what a person types; the API lives under `/v1beta`. A Vertex base already ends in
    `/publishers/google` and is left alone."""
    if re.search(r"/v1(beta|alpha)?$", base) or "/publishers/" in base:
        return base
    return f"{base}/v1beta"


def _positive(value: Any) -> int | None:
    return value if isinstance(value, int) and value > 0 else None


# --- request building -----------------------------------------------------------------


def thinking_config(model: str, enabled: bool, effort: str | None) -> dict[str, Any]:
    """`thinkingConfig` for the two dials, in the family's own vocabulary."""
    if _LEVEL_FAMILY.search(model):
        if not enabled:
            return {"thinkingConfig": {"thinkingLevel": "LOW" if _PRO.search(model) else "MINIMAL"}}
        config: dict[str, Any] = {"includeThoughts": True}
        if effort in EFFORT_LEVELS:
            config["thinkingLevel"] = EFFORT_LEVELS[effort]
        return {"thinkingConfig": config}
    if not enabled:
        return {"thinkingConfig": {"thinkingBudget": 0}}
    config = {"includeThoughts": True}
    if effort in THOUGHT_BUDGETS:
        config["thinkingBudget"] = THOUGHT_BUDGETS[effort]
    return {"thinkingConfig": config}


def clean_schema(schema: Any) -> Any:
    """A JSON Schema reduced to what `parameters` accepts.

    Pydantic emits `additionalProperties`, `$defs` and `const`; the OpenAPI subset
    refuses the first two and spells the third `enum`. Recursive, and a copy.
    """
    if isinstance(schema, list):
        return [clean_schema(item) for item in schema]
    if not isinstance(schema, dict):
        return schema
    out: dict[str, Any] = {}
    for key, value in schema.items():
        if key in _SCHEMA_DROP:
            continue
        if key == "const":
            out.setdefault("enum", [value])
            continue
        out[key] = clean_schema(value)
    return out


def convert_messages(messages: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """OpenAI-shaped messages to Gemini `contents`.

    Consecutive same-role turns fold into one: the API wants alternation, and a run
    of tool results is one user turn of `functionResponse` parts. A result is
    addressed by the call's *name*, looked up from the assistant turn that made it;
    one whose call is not in the visible history is rendered as text.
    """
    names = call_names(messages)
    contents: list[dict[str, Any]] = []

    def turn(role: str) -> list[dict[str, Any]]:
        return open_turn(contents, role, "parts")

    for message in messages:
        role = message.get("role")
        if role == "tool":
            call_id = str(message.get("tool_call_id") or "")
            text, images = content_parts(message.get("content"))
            parts = turn("user")
            name = names.get(call_id)
            if name is None:
                parts.append({"text": f"[tool result for {call_id}]\n{text}"})
            else:
                response: dict[str, Any] = {"name": name, "response": {"output": text}}
                if call_id in _issued_ids(messages):
                    response["id"] = call_id
                parts.append({"functionResponse": response})
            parts.extend(_image_part(i) for i in images)
            continue

        if role == "assistant":
            state = _state(message)
            signatures = {
                p.get("call"): p.get("signature")
                for p in state.get("parts", [])
                if isinstance(p, dict) and p.get("call")
            }
            text_signature = next(
                (
                    p.get("signature")
                    for p in state.get("parts", [])
                    if isinstance(p, dict) and p.get("text")
                ),
                None,
            )
            parts_a: list[dict[str, Any]] = []
            text = str(message.get("content") or "")
            if text:
                part: dict[str, Any] = {"text": text}
                if text_signature:
                    part["thoughtSignature"] = text_signature
                parts_a.append(part)
            for call in message.get("tool_calls") or ():
                if not isinstance(call, dict):
                    continue
                function = call.get("function") or {}
                call_id = str(call.get("id") or "")
                function_call: dict[str, Any] = {
                    "name": str(function.get("name") or ""),
                    "args": decode_arguments(function.get("arguments")),
                }
                if call_id in state.get("issued", []):
                    function_call["id"] = call_id
                part = {"functionCall": function_call}
                if signatures.get(call_id):
                    part["thoughtSignature"] = signatures[call_id]
                parts_a.append(part)
            if parts_a:
                turn("model").extend(parts_a)
            continue

        text, images = content_parts(message.get("content"))
        parts = turn("user")
        if text:
            parts.append({"text": text})
        parts.extend(_image_part(i) for i in images)
        if not parts:
            parts.append({"text": TEXT_PLACEHOLDER})

    return contents


def _state(message: dict[str, Any]) -> dict[str, Any]:
    raw = state_of(message).get(THOUGHTS_STATE)
    if not raw:
        return {}
    try:
        state = json.loads(raw)
    except ValueError:
        return {}
    return state if isinstance(state, dict) else {}


def _issued_ids(messages: Sequence[dict[str, Any]]) -> set[str]:
    issued: set[str] = set()
    for message in messages:
        if message.get("role") == "assistant":
            issued.update(str(i) for i in _state(message).get("issued", []))
    return issued


def _image_part(image: Any) -> dict[str, Any]:
    return {"inlineData": {"mimeType": image.media_type, "data": image.data}}


# --- response assembly ----------------------------------------------------------------


@dataclass
class _Call:
    id: str
    name: str
    args: Any
    signature: str = ""
    issued: bool = False


@dataclass
class _Assembler:
    text: list[str] = field(default_factory=list)
    reasoning: list[str] = field(default_factory=list)
    calls: list[_Call] = field(default_factory=list)
    text_signature: str = ""
    finish_reason: str | None = None
    usage: dict[str, Any] = field(default_factory=dict)
    model: str | None = None
    blocked: str | None = None
    finished: bool = False

    def feed(self, payload: dict[str, Any]) -> list[StreamEvent]:
        events: list[StreamEvent] = []
        if isinstance(payload.get("error"), dict):
            error = payload["error"]
            raise LLMError(LLMErrorKind.PROVIDER_ERROR, str(error.get("message") or error))
        if isinstance(payload.get("modelVersion"), str):
            self.model = payload["modelVersion"]
        if isinstance(payload.get("usageMetadata"), dict):
            self.usage = payload["usageMetadata"]
        feedback = payload.get("promptFeedback")
        if isinstance(feedback, dict) and feedback.get("blockReason"):
            self.blocked = str(feedback["blockReason"])
            self.finished = True

        candidates = payload.get("candidates")
        candidate = candidates[0] if isinstance(candidates, list) and candidates else None
        if not isinstance(candidate, dict):
            return events
        content = candidate.get("content")
        parts = content.get("parts") if isinstance(content, dict) else None
        for part in parts if isinstance(parts, list) else []:
            if isinstance(part, dict):
                events.extend(self._part(part))
        reason = candidate.get("finishReason")
        if isinstance(reason, str) and reason:
            self.finish_reason = reason
            self.finished = True
        return events

    def _part(self, part: dict[str, Any]) -> list[StreamEvent]:
        signature = part.get("thoughtSignature")
        call = part.get("functionCall")
        if isinstance(call, dict):
            name = str(call.get("name") or "")
            issued = isinstance(call.get("id"), str) and bool(call["id"])
            call_id = call["id"] if issued else f"call_{name}_{len(self.calls) + 1}"
            self.calls.append(
                _Call(
                    id=call_id,
                    name=name,
                    args=call.get("args"),
                    signature=signature if isinstance(signature, str) else "",
                    issued=issued,
                )
            )
            return [ToolCallStarted(index=len(self.calls) - 1, id=call_id, name=name)]
        text = part.get("text")
        if not isinstance(text, str) or not text:
            if isinstance(signature, str) and signature and not part.get("thought"):
                self.text_signature = signature
            return []
        if part.get("thought") is True:
            self.reasoning.append(text)
            return [ReasoningDelta(text)]
        self.text.append(text)
        if isinstance(signature, str) and signature:
            self.text_signature = signature
        return [TextDelta(text)]

    def finish(self) -> Completion:
        calls = [_tool_call(c) for c in self.calls]
        finish = FINISH_REASONS.get(self.finish_reason or "", self.finish_reason)
        if self.blocked:
            finish = "content_filter"
        elif finish == "stop" and calls:
            # The API says STOP for a turn that ended in a call.
            finish = "tool_calls"
        state: dict[str, str] = {}
        parts: list[dict[str, Any]] = [
            {"call": c.id, "signature": c.signature} for c in self.calls if c.signature
        ]
        if self.text_signature:
            parts.append({"text": True, "signature": self.text_signature})
        issued = [c.id for c in self.calls if c.issued]
        if parts or issued:
            state[THOUGHTS_STATE] = json.dumps({"parts": parts, "issued": issued})
        return Completion(
            text="".join(self.text),
            reasoning="".join(self.reasoning),
            tool_calls=calls,
            finish_reason=finish,
            usage=_usage(self.usage) if self.usage else None,
            model=self.model,
            provider_state=state,
        )


def _tool_call(call: _Call) -> ToolCall:
    if not call.name:
        return ToolCall(
            id=call.id,
            name="",
            error=ToolError(
                ToolErrorKind.INVALID_ARGS, "the model emitted a function call with no name"
            ),
        )
    if call.args is None:
        return ToolCall(id=call.id, name=call.name, arguments={}, raw_arguments="")
    if not isinstance(call.args, dict):
        raw = json.dumps(call.args)
        return ToolCall(
            id=call.id,
            name=call.name,
            raw_arguments=raw,
            error=ToolError(
                ToolErrorKind.INVALID_ARGS,
                f"tool arguments must be a JSON object, got {type(call.args).__name__}",
            ),
        )
    return ToolCall(
        id=call.id, name=call.name, arguments=call.args, raw_arguments=json.dumps(call.args)
    )


def _usage(raw: dict[str, Any]) -> Usage:
    prompt = int(raw.get("promptTokenCount") or 0)
    answer = int(raw.get("candidatesTokenCount") or 0)
    thoughts = int(raw.get("thoughtsTokenCount") or 0)
    cached = int(raw.get("cachedContentTokenCount") or 0)
    total = int(raw.get("totalTokenCount") or 0) or prompt + answer + thoughts
    # `promptTokenCount` already includes the cached part; `candidatesTokenCount`
    # excludes thoughts, and the response ceiling covers both.
    return Usage(
        prompt_tokens=prompt,
        completion_tokens=answer + thoughts,
        total_tokens=total,
        cache_read_tokens=cached,
        reasoning_tokens=thoughts,
    )
