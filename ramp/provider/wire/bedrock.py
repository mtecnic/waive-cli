"""Amazon Bedrock's Converse API, signed by hand and decoded from its binary stream.

Request: `POST /model/{modelId}/converse-stream` on the runtime host of a region,
signed with SigV4 for the `bedrock` service -- or a plain bearer when
`AWS_BEARER_TOKEN_BEDROCK` holds a Bedrock API key. Messages are `user`/`assistant`
turns of content blocks (`text`, `image`, `toolUse`, `toolResult`,
`reasoningContent`), the system prompt is its own list, tools are `toolSpec`s with
`inputSchema.json`, and the response ceiling and temperature sit in
`inferenceConfig`. Model-specific fields -- Claude's thinking budget -- ride in
`additionalModelRequestFields`. Two cache points, after the system prompt and at the
end of the newest user turn, where opencode's
`packages/llm/src/protocols/utils/bedrock-cache.ts` puts them; only
Claude models honour them, so they are emitted only for those.

Response: `application/vnd.amazon.eventstream` frames (`ramp/provider/eventstream.py`),
each a JSON event -- `messageStart`, `contentBlockStart` (tool calls only),
`contentBlockDelta` (`text`, `toolUse.input` fragments, `reasoningContent`),
`contentBlockStop`, `messageStop` with the stop reason, `metadata` with usage -- or an
exception frame, which becomes a typed error. Tool arguments are fragments through
the shared finaliser (invariant 1). Text and reasoning blocks have no start event, so
a block is opened on its first delta. Nova models think inline between
`<thinking>` tags, which the shared tag stripper folds into reasoning.

Listing is on the control-plane host (`bedrock.` rather than `bedrock-runtime.`),
signed the same way; windows come from the catalog, since the listing has none.
There is no count endpoint. Region: the config's, else `AWS_REGION`, else the
profile's, else us-east-1.
"""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote

import httpx

from ramp.error.classifier import is_context_overflow
from ramp.error.types import LLMError, LLMErrorKind
from ramp.provider import aws
from ramp.provider.catalog import context_window_for, max_output_for
from ramp.provider.eventstream import decode_events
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
    _ThinkTagStripper,
)
from ramp.provider.wire.anthropic import thinking_config
from ramp.provider.wire.base import (
    TEXT_PLACEHOLDER,
    Auth,
    content_parts,
    decode_arguments,
    open_turn,
    passthrough_extra,
    reasoning_hint,
    split_system,
    state_of,
    tool_functions,
)
from ramp.util.log import get_logger

log = get_logger(__name__)

SERVICE = "bedrock"
#: Replay state: the turn's reasoning blocks with their signatures.
REASONING_STATE = "bedrock.reasoning"
DEFAULT_MAX_TOKENS = 4096

CONVERSE_STOP_REASONS = {
    "end_turn": "stop",
    "stop_sequence": "stop",
    "tool_use": "tool_calls",
    "max_tokens": "length",
    "model_context_window_exceeded": "length",
    "guardrail_intervened": "content_filter",
    "content_filtered": "content_filter",
}

EXCEPTION_KINDS = {
    "throttlingException": LLMErrorKind.RATE_LIMIT,
    "serviceUnavailableException": LLMErrorKind.PROVIDER_ERROR,
    "internalServerException": LLMErrorKind.PROVIDER_ERROR,
    "modelStreamErrorException": LLMErrorKind.PROVIDER_ERROR,
    "validationException": LLMErrorKind.PROVIDER_ERROR,
}

_CLAUDE = re.compile(r"claude")
_IMAGE_FORMATS = {
    "image/png": "png",
    "image/jpeg": "jpeg",
    "image/gif": "gif",
    "image/webp": "webp",
}


class BedrockWire:
    name = "bedrock"
    counts_tokens = False

    # --- request -------------------------------------------------------------------

    def chat_url(self, base: str, model: str, *, stream: bool) -> str:
        action = "converse-stream" if stream else "converse"
        return f"{base}/model/{quote(model, safe='')}/{action}"

    def models_urls(self, base: str) -> Sequence[str]:
        return (f"{control_plane(base)}/foundation-models?byOutputModality=TEXT",)

    def headers(self, auth: Auth) -> dict[str, str]:
        headers = {"content-type": "application/json", "accept": "application/json"}
        if auth.bearer:
            headers["authorization"] = f"Bearer {auth.bearer}"
        return headers

    def sign(
        self, method: str, url: str, headers: dict[str, str], body: bytes, auth: Auth
    ) -> dict[str, str]:
        if auth.bearer:
            return {}
        if "access_key" not in auth.options:
            raise LLMError(
                LLMErrorKind.AUTH, auth.options.get("unavailable") or "no AWS credentials"
            )
        credentials = aws.Credentials(
            auth.options["access_key"],
            auth.options["secret_key"],
            auth.options.get("session_token") or None,
        )
        # `accept` and `content-type` are the request's own; SigV4 adds host and date.
        return aws.sign_request(
            method,
            url,
            headers,
            body,
            credentials=credentials,
            region=auth.region or aws.DEFAULT_REGION,
            service=SERVICE,
        )

    def payload(self, request: ChatRequest, *, stream: bool) -> dict[str, Any]:
        system, rest = split_system(request.messages)
        thinking, effort = reasoning_hint(request.extra)
        claude = bool(_CLAUDE.search(request.model))
        max_tokens = request.max_tokens or DEFAULT_MAX_TOKENS

        body: dict[str, Any] = {
            "modelId": request.model,
            "messages": convert_messages(rest, cache_points=claude),
            "inferenceConfig": {"maxTokens": max_tokens},
        }
        if system:
            blocks: list[dict[str, Any]] = [{"text": system}]
            if claude:
                blocks.append({"cachePoint": {"type": "default"}})
            body["system"] = blocks
        if request.temperature is not None and not (thinking and claude):
            body["inferenceConfig"]["temperature"] = request.temperature
        if request.stop:
            body["inferenceConfig"]["stopSequences"] = list(request.stop)

        tools = [
            {
                "toolSpec": {
                    "name": f["name"],
                    "description": f.get("description") or f["name"],
                    "inputSchema": {
                        "json": f.get("parameters") or {"type": "object", "properties": {}}
                    },
                }
            }
            for f in tool_functions(request.tools)
        ]
        if tools:
            body["toolConfig"] = {"tools": tools}

        if claude:
            # Claude is Claude: the same two thinking families, forwarded verbatim.
            fields = thinking_config(request.model, thinking, effort, max_tokens)
            if fields:
                body["additionalModelRequestFields"] = fields
        body.update(passthrough_extra(request.extra))
        return body

    # --- response ------------------------------------------------------------------

    async def events(self, response: httpx.Response) -> AsyncIterator[StreamEvent]:
        assembler = _Assembler()
        async for message in decode_events(response.aiter_bytes()):
            if message.message_type == "exception" or message.exception_type:
                raise _exception(message.exception_type, message.payload)
            if message.message_type == "error":
                raise LLMError(
                    LLMErrorKind.PROVIDER_ERROR, message.payload.decode("utf-8", "replace")
                )
            try:
                payload = json.loads(message.payload or b"{}")
            except ValueError as exc:
                raise LLMError(
                    LLMErrorKind.MALFORMED_RESPONSE, f"event {message.event_type} was not JSON"
                ) from exc
            if isinstance(payload, dict):
                for event in assembler.feed(message.event_type, payload):
                    yield event
        if not assembler.finished:
            raise LLMError(
                LLMErrorKind.NETWORK,
                "stream ended without messageStop (connection dropped mid-response)",
            )
        yield CompletionDone(assembler.finish())

    def completion(self, payload: dict[str, Any]) -> Completion:
        """`converse` answers with the whole message: replay it as events."""
        assembler = _Assembler()
        output = payload.get("output") or {}
        message = output.get("message") or {}
        for index, block in enumerate(message.get("content") or []):
            if not isinstance(block, dict):
                continue
            if "toolUse" in block:
                use = block["toolUse"] or {}
                assembler.feed(
                    "contentBlockStart",
                    {
                        "contentBlockIndex": index,
                        "start": {
                            "toolUse": {"toolUseId": use.get("toolUseId"), "name": use.get("name")}
                        },
                    },
                )
                assembler.feed(
                    "contentBlockDelta",
                    {
                        "contentBlockIndex": index,
                        "delta": {"toolUse": {"input": json.dumps(use.get("input") or {})}},
                    },
                )
            elif "text" in block:
                assembler.feed(
                    "contentBlockDelta",
                    {"contentBlockIndex": index, "delta": {"text": block["text"]}},
                )
            elif "reasoningContent" in block:
                reasoning = block["reasoningContent"] or {}
                text = reasoning.get("reasoningText") or {}
                assembler.feed(
                    "contentBlockDelta",
                    {
                        "contentBlockIndex": index,
                        "delta": {
                            "reasoningContent": {
                                "text": text.get("text", ""),
                                "signature": text.get("signature", ""),
                            }
                        },
                    },
                )
                if reasoning.get("redactedContent"):
                    assembler.feed(
                        "contentBlockDelta",
                        {
                            "contentBlockIndex": index,
                            "delta": {
                                "reasoningContent": {
                                    "redactedContent": reasoning["redactedContent"]
                                }
                            },
                        },
                    )
            assembler.feed("contentBlockStop", {"contentBlockIndex": index})
        assembler.feed("messageStop", {"stopReason": payload.get("stopReason")})
        assembler.feed("metadata", {"usage": payload.get("usage") or {}})
        return assembler.finish()

    def parse_models(self, payload: Any) -> list[ModelInfo]:
        if not isinstance(payload, dict) or not isinstance(payload.get("modelSummaries"), list):
            return []
        models: list[ModelInfo] = []
        for entry in payload["modelSummaries"]:
            if not isinstance(entry, dict) or not isinstance(entry.get("modelId"), str):
                continue
            modalities = entry.get("outputModalities")
            if isinstance(modalities, list) and "TEXT" not in modalities:
                continue
            if entry.get("responseStreamingSupported") is False:
                continue
            models.append(
                ModelInfo(
                    id=entry["modelId"],
                    context_window=context_window_for("bedrock", entry["modelId"]),
                    max_output=max_output_for("bedrock", entry["modelId"]),
                    owned_by=str(entry.get("providerName") or "") or None,
                )
            )
        return models

    def count_request(self, base: str, model: str, text: str) -> tuple[str, dict[str, Any]]:
        raise LLMError(LLMErrorKind.PROVIDER_ERROR, "Bedrock has no token-count endpoint")

    def parse_count(self, payload: Any) -> int | None:
        return None

    def parse_window(self, payload: Any) -> int | None:
        return None


def control_plane(base: str) -> str:
    """The listing host for a runtime base: `bedrock-runtime.` becomes `bedrock.`.
    A custom base (a proxy) is left alone."""
    return base.replace("://bedrock-runtime.", "://bedrock.", 1)


def bedrock_auth(auth: Auth, *, profile: str | None = None) -> Auth:
    """Fill `auth` for Bedrock from the environment and the shared AWS files.

    A Bedrock API key wins and needs no signing. Otherwise static keys go in
    `options` for `sign` to use, and the region is settled here so every request
    signs for the same one.
    """
    if auth.region is None:
        auth.region = aws.region_from_environment(
            aws.region_from_profile(profile) or aws.DEFAULT_REGION
        )
    bearer = aws.bearer_from_environment()
    if bearer:
        auth.bearer = bearer
        return auth
    try:
        credentials = aws.credentials_from_chain(profile)
    except LLMError as exc:
        # Recorded, not raised: a misconfigured provider must not stop the runtime
        # from starting with the others. The first request to it fails with this.
        auth.options["unavailable"] = exc.detail
        log.warning("bedrock credentials unavailable: %s", exc.detail)
        return auth
    auth.options["access_key"] = credentials.access_key
    auth.options["secret_key"] = credentials.secret_key
    if credentials.session_token:
        auth.options["session_token"] = credentials.session_token
    return auth


# --- request building -----------------------------------------------------------------


def convert_messages(
    messages: Sequence[dict[str, Any]], *, cache_points: bool = False
) -> list[dict[str, Any]]:
    """OpenAI-shaped messages to Converse turns.

    Consecutive user-side messages fold into one turn with tool results first; a
    result whose call is not in the visible history is rendered as text. Every
    text block must be non-empty, and an assistant turn with nothing left is
    dropped -- Converse rejects both.
    """
    out: list[dict[str, Any]] = []
    seen_calls: set[str] = set()

    def user_turn() -> list[dict[str, Any]]:
        return open_turn(out, "user", "content")

    for message in messages:
        role = message.get("role")
        if role == "tool":
            call_id = str(message.get("tool_call_id") or "")
            text, images = content_parts(message.get("content"))
            blocks = user_turn()
            if call_id in seen_calls:
                content: list[dict[str, Any]] = [{"text": text or TEXT_PLACEHOLDER}]
                content.extend(_image_block(i) for i in images)
                result = {
                    "toolResult": {"toolUseId": call_id, "content": content, "status": "success"}
                }
                first_text = next(
                    (i for i, b in enumerate(blocks) if "toolResult" not in b), len(blocks)
                )
                blocks.insert(first_text, result)
            else:
                blocks.append({"text": f"[tool result for {call_id}]\n{text or TEXT_PLACEHOLDER}"})
                blocks.extend(_image_block(i) for i in images)
            continue

        if role == "assistant":
            blocks_a: list[dict[str, Any]] = list(_reasoning_blocks(state_of(message)))
            text = str(message.get("content") or "")
            if text:
                blocks_a.append({"text": text})
            for call in message.get("tool_calls") or ():
                if not isinstance(call, dict):
                    continue
                function = call.get("function") or {}
                call_id = str(call.get("id") or "")
                seen_calls.add(call_id)
                blocks_a.append(
                    {
                        "toolUse": {
                            "toolUseId": call_id,
                            "name": str(function.get("name") or ""),
                            "input": decode_arguments(function.get("arguments")),
                        }
                    }
                )
            if blocks_a:
                out.append({"role": "assistant", "content": blocks_a})
            continue

        text, images = content_parts(message.get("content"))
        blocks = user_turn()
        if text:
            blocks.append({"text": text})
        blocks.extend(_image_block(i) for i in images)
        if not blocks:
            blocks.append({"text": TEXT_PLACEHOLDER})

    if cache_points and out and out[-1]["role"] == "user":
        out[-1]["content"].append({"cachePoint": {"type": "default"}})
    return out


def _reasoning_blocks(state: dict[str, str]) -> list[dict[str, Any]]:
    raw = state.get(REASONING_STATE)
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
            out.append({"reasoningContent": {"redactedContent": block["redacted"]}})
        elif block.get("signature"):
            out.append(
                {
                    "reasoningContent": {
                        "reasoningText": {
                            "text": block.get("text", ""),
                            "signature": block["signature"],
                        }
                    }
                }
            )
    return out


def _image_block(image: Any) -> dict[str, Any]:
    fmt = _IMAGE_FORMATS.get(image.media_type)
    if fmt is None:
        return {
            "text": f"[image of type {image.media_type} omitted: Bedrock takes png, jpeg, gif, webp]"
        }
    return {"image": {"format": fmt, "source": {"bytes": image.data}}}


# --- response assembly ----------------------------------------------------------------


@dataclass
class _Block:
    kind: str = ""
    text: list[str] = field(default_factory=list)
    reasoning: list[str] = field(default_factory=list)
    signature: list[str] = field(default_factory=list)
    redacted: list[str] = field(default_factory=list)
    call: _PartialCall | None = None


class _Assembler:
    def __init__(self) -> None:
        self._blocks: dict[int, _Block] = {}
        self._order: list[int] = []
        self._stripper = _ThinkTagStripper("<thinking>", "</thinking>")
        self._stop_reason: str | None = None
        self._usage: dict[str, Any] = {}
        self.finished = False

    def _block(self, payload: dict[str, Any]) -> _Block:
        index = payload.get("contentBlockIndex")
        if not isinstance(index, int):
            index = self._order[-1] if self._order else 0
        block = self._blocks.get(index)
        if block is None:
            block = _Block()
            self._blocks[index] = block
            self._order.append(index)
        return block

    def feed(self, kind: str, payload: dict[str, Any]) -> list[StreamEvent]:
        if kind == "contentBlockStart":
            start = payload.get("start") or {}
            use = start.get("toolUse")
            if isinstance(use, dict):
                block = self._block(payload)
                block.kind = "tool"
                index = self._order[-1]
                block.call = _PartialCall(
                    index=index, id=str(use.get("toolUseId") or ""), name=str(use.get("name") or "")
                )
                if block.call.name:
                    block.call.announced = True
                    return [ToolCallStarted(index=index, id=block.call.id, name=block.call.name)]
            return []
        if kind == "contentBlockDelta":
            return self._delta(payload)
        if kind == "messageStop":
            reason = payload.get("stopReason")
            self._stop_reason = reason if isinstance(reason, str) else None
            self.finished = True
            return []
        if kind == "metadata":
            usage = payload.get("usage")
            if isinstance(usage, dict):
                self._usage = usage
            return []
        return []

    def _delta(self, payload: dict[str, Any]) -> list[StreamEvent]:
        delta = payload.get("delta")
        if not isinstance(delta, dict):
            return []
        block = self._block(payload)
        events: list[StreamEvent] = []
        text = delta.get("text")
        if isinstance(text, str) and text:
            block.kind = block.kind or "text"
            visible, thought = self._stripper.feed(text)
            if thought:
                block.reasoning.append(thought)
                events.append(ReasoningDelta(thought))
            if visible:
                block.text.append(visible)
                events.append(TextDelta(visible))
        use = delta.get("toolUse")
        if isinstance(use, dict) and block.call is not None:
            fragment = use.get("input")
            if isinstance(fragment, str) and fragment:
                block.call.args.append(fragment)
        reasoning = delta.get("reasoningContent")
        if isinstance(reasoning, dict):
            block.kind = block.kind or "reasoning"
            reasoned = reasoning.get("text")
            if isinstance(reasoned, str) and reasoned:
                block.reasoning.append(reasoned)
                events.append(ReasoningDelta(reasoned))
            signature = reasoning.get("signature")
            if isinstance(signature, str) and signature:
                block.signature.append(signature)
            redacted = reasoning.get("redactedContent")
            if isinstance(redacted, str) and redacted:
                block.redacted.append(redacted)
        return events

    def finish(self) -> Completion:
        visible, thought = self._stripper.flush()
        if self._order and (visible or thought):
            last = self._blocks[self._order[-1]]
            if visible:
                last.text.append(visible)
            if thought:
                last.reasoning.append(thought)
        text: list[str] = []
        reasoning: list[str] = []
        calls: list[ToolCall] = []
        state: list[dict[str, str]] = []
        truncated = self._stop_reason in ("max_tokens", "model_context_window_exceeded")
        for index in self._order:
            block = self._blocks[index]
            text.append("".join(block.text))
            reasoning.append("".join(block.reasoning))
            if block.kind == "reasoning":
                if block.redacted:
                    state.append({"redacted": "".join(block.redacted)})
                elif block.signature:
                    state.append(
                        {"text": "".join(block.reasoning), "signature": "".join(block.signature)}
                    )
            if block.call is not None:
                calls.append(_finalise_call(block.call, truncated=truncated))
        return Completion(
            text="".join(text),
            reasoning="".join(r for r in reasoning if r),
            tool_calls=calls,
            finish_reason=CONVERSE_STOP_REASONS.get(self._stop_reason or "", self._stop_reason),
            usage=_usage(self._usage) if self._usage else None,
            provider_state={REASONING_STATE: json.dumps(state)} if state else {},
        )


def _usage(raw: dict[str, Any]) -> Usage:
    prompt = int(raw.get("inputTokens") or 0)
    completion = int(raw.get("outputTokens") or 0)
    cache_read = int(raw.get("cacheReadInputTokens") or 0)
    cache_write = int(raw.get("cacheWriteInputTokens") or 0)
    total_prompt = prompt + cache_read + cache_write
    return Usage(
        prompt_tokens=total_prompt,
        completion_tokens=completion,
        total_tokens=int(raw.get("totalTokens") or 0) or total_prompt + completion,
        cache_read_tokens=cache_read,
        cache_write_tokens=cache_write,
    )


def _exception(kind: str, payload: bytes) -> LLMError:
    try:
        body = json.loads(payload or b"{}")
    except ValueError:
        body = {}
    message = str(
        body.get("message") or body.get("Message") or payload.decode("utf-8", "replace") or kind
    )
    if is_context_overflow(message):
        return LLMError(LLMErrorKind.CONTEXT_OVERFLOW, message)
    return LLMError(EXCEPTION_KINDS.get(kind, LLMErrorKind.PROVIDER_ERROR), f"{kind}: {message}")
