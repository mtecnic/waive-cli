"""The OpenAI chat-completions dialect: vLLM, llama.cpp, Ollama, LM Studio, and the
hosted APIs that copy it. This is the wire `Endpoint` was built around; the code moved
here unchanged when the seam was cut, so its recorded fixtures still prove it.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Sequence
from typing import Any

import httpx

from ramp.provider.request import ChatRequest, ModelInfo
from ramp.provider.stream import Completion, CompletionAssembler, StreamEvent, parse_sse
from ramp.provider.wire.base import Auth, WireBase

# vLLM and llama.cpp both expose these; Ollama exposes only the OpenAI subset.
TOKENIZE_PATH = "/tokenize"
MODELS_PATH = "/v1/models"
OLLAMA_TAGS_PATH = "/api/tags"
CHAT_PATH = "/v1/chat/completions"


class OpenAIWire(WireBase):
    name = "openai"

    def chat_url(self, base: str, model: str, *, stream: bool) -> str:
        return f"{base}{CHAT_PATH}"

    def models_urls(self, base: str) -> Sequence[str]:
        return (f"{base}{MODELS_PATH}", f"{base}{OLLAMA_TAGS_PATH}")

    def headers(self, auth: Auth) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if auth.api_key:
            headers["Authorization"] = f"Bearer {auth.api_key}"
        return headers

    def payload(self, request: ChatRequest, *, stream: bool) -> dict[str, Any]:
        return request.to_payload(stream=stream)

    def events(self, response: httpx.Response) -> AsyncIterator[StreamEvent]:
        return parse_sse(response.aiter_lines())

    def completion(self, payload: dict[str, Any]) -> Completion:
        return _completion_from_response(payload)

    def parse_models(self, payload: Any) -> list[ModelInfo]:
        return _parse_openai_models(payload) or _parse_ollama_tags(payload)

    def count_request(self, base: str, model: str, text: str) -> tuple[str, dict[str, Any]]:
        return f"{base}{TOKENIZE_PATH}", {"model": model, "prompt": text}

    def parse_count(self, payload: Any) -> int | None:
        if not isinstance(payload, dict):
            return None
        count = payload.get("count")
        if isinstance(count, int):
            return count
        tokens = payload.get("tokens")
        return len(tokens) if isinstance(tokens, list) else None

    def parse_window(self, payload: Any) -> int | None:
        """vLLM and tensorfold answer `/tokenize` with `max_model_len` beside the count --
        the window, stated by the server, on a request Waive makes every iteration
        anyway. llama.cpp's carries only `tokens`."""
        window = payload.get("max_model_len") if isinstance(payload, dict) else None
        return window if isinstance(window, int) and window > 0 else None


def _completion_from_response(payload: dict[str, Any]) -> Completion:
    """Convert a non-streamed response body into the same Completion shape.

    Reuses the streaming assembler by replaying the message as a single delta, so both
    paths share one implementation of tool-call decoding.
    """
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
    # `context_window` is Groq's name for it.
    direct = _first_int(
        entry, "max_model_len", "context_length", "max_context_length", "context_window"
    )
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


def parse_models_payload(raw: str | dict[str, Any]) -> list[ModelInfo]:
    """Public helper so fixtures can be parsed without a live server."""
    payload = json.loads(raw) if isinstance(raw, str) else raw
    return _parse_openai_models(payload) or _parse_ollama_tags(payload)
