"""Scripted model servers: recorded SSE bytes served through the real endpoint code.

Moved out of `tests/` so the SDK, the scripted evals (`evals/run.py --scripted`) and
anyone embedding ramp can drive a whole turn with no model: everything goes through
`httpx.MockTransport`, so the real endpoint, SSE parser and delta assembler run.
"""

from __future__ import annotations

import json
from typing import Any

import httpx


def chunk(delta: dict, finish: str | None = None) -> str:
    payload = {
        "model": "test",
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
    }
    return f"data: {json.dumps(payload)}\n\n"


def text_turn(text: str) -> bytes:
    return (
        chunk({"role": "assistant", "content": ""})
        + chunk({"content": text})
        + chunk({}, finish="stop")
        + "data: [DONE]\n\n"
    ).encode()


def tool_turn(*calls: tuple[str, str, dict]) -> bytes:
    """Build a turn whose arguments arrive fragmented, as a real server sends them."""
    body = chunk({"role": "assistant", "content": ""})
    for index, (call_id, name, arguments) in enumerate(calls):
        body += chunk(
            {"tool_calls": [{"index": index, "id": call_id, "type": "function",
                             "function": {"name": name}}]}
        )
        encoded = json.dumps(arguments)
        midpoint = max(1, len(encoded) // 2)
        for fragment in (encoded[:midpoint], encoded[midpoint:]):
            body += chunk(
                {"tool_calls": [{"index": index, "function": {"arguments": fragment}}]}
            )
    body += chunk({}, finish="tool_calls") + "data: [DONE]\n\n"
    return body.encode()


def refusal(status: int, body: str = "", **headers: str) -> httpx.Response:
    """A non-200 answer a scripted provider can serve, headers included."""
    return httpx.Response(status, content=body.encode(), headers=headers)


#: vLLM's real phrasing for a prompt that does not fit.
OVERFLOW_400 = refusal(
    400,
    '{"object":"error","message":"This model\'s maximum context length is 100000 tokens. '
    "However, you requested 100120 tokens (96120 in the messages, 4000 in the completion). "
    'Please reduce the length of the messages or completion.","type":"BadRequestError"}',
)


def in_stream_error(message: str, *, after_text: str = "") -> bytes:
    """An SSE body that opens normally and then carries an error envelope, the way
    a server that has already answered 200 reports a failure."""
    body = chunk({"role": "assistant", "content": ""})
    if after_text:
        body += chunk({"content": after_text})
    body += "data: " + json.dumps({"error": {"message": message}}) + "\n\n"
    return body.encode()


class ScriptedProvider:
    """Serves a queue of prepared SSE bodies -- or whole responses -- recording each
    request."""

    def __init__(self, *bodies: bytes | httpx.Response) -> None:
        self.bodies = list(bodies)
        self.requests: list[dict] = []
        #: Prefix-cache warm-ups (`AgentLoop._prewarm`): a one-token request a session
        #: sends when it opens. Answered without spending the script or counting as a
        #: turn, so a test scripts the conversation, not the session's housekeeping.
        self.prewarms: list[dict] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/models":
            return httpx.Response(
                200, json={"data": [{"id": "test", "max_model_len": 100000}]}
            )
        if request.url.path == "/tokenize":
            return httpx.Response(200, json={"count": 100})

        payload = json.loads(request.content)
        if payload.get("max_tokens") == 1:
            self.prewarms.append(payload)
            return httpx.Response(200, content=text_turn("."))
        self.requests.append(payload)
        body = self.bodies.pop(0) if self.bodies else text_turn("done")
        if isinstance(body, httpx.Response):
            return body
        return httpx.Response(200, content=body)

    @property
    def turns(self) -> int:
        return len(self.requests)

    def tools_offered(self, index: int = 0) -> list[str]:
        tools = self.requests[index].get("tools") or []
        return [t["function"]["name"] for t in tools]


def install(runtime: Any, provider: ScriptedProvider, *, name: str = "test") -> None:
    """Point ``runtime``'s provider ``name`` at ``provider``. The config must already
    declare a provider of that name (`scripted_config`)."""
    from ramp.provider.cache import DiscoveryResult
    from ramp.provider.request import ModelInfo

    endpoint = runtime.providers._endpoints[name]
    endpoint._client = httpx.AsyncClient(transport=httpx.MockTransport(provider.handler))
    runtime.providers._discovered[name] = DiscoveryResult(
        address="http://test.lan", healthy=True,
        models=[ModelInfo(id="test", context_window=100000)],
    )


def scripted_config(name: str = "test") -> str:
    """The config.yaml a scripted runtime needs: one provider, main role on it."""
    return f"providers:\n  - name: {name}\n    url: http://test.lan\nmodel:\n  default: {name}/test\n"


__all__ = [
    "OVERFLOW_400", "ScriptedProvider", "chunk", "in_stream_error", "install", "refusal",
    "scripted_config", "text_turn", "tool_turn",
]
