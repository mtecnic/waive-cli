"""`timeout` bounds a turn's first output; `stall_timeout` bounds the silence after it.

The split exists because of one recorded failure: vLLM holds an array-typed tool
argument until it is complete and delivers the whole `patch` call as a single chunk,
so a large edit is silent for its entire generation -- minutes at long-context decode
speed. With the socket read timeout set to `timeout`, every one of those turns died
after output had started, which is exactly where the fallback chain may not fail over.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable

import httpx
import pytest

from ramp.error.types import LLMError, LLMErrorKind
from ramp.provider.endpoint import ChatRequest, Endpoint
from ramp.provider.stream import Completion
from tests.scripted import chunk, text_turn, tool_turn


class PacedStream(httpx.AsyncByteStream):
    """SSE bytes released in parts, each after a real pause."""

    def __init__(self, parts: list[tuple[float, bytes]]) -> None:
        self.parts = parts

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for delay, part in self.parts:
            await asyncio.sleep(delay)
            yield part


def endpoint(handler: Callable[[httpx.Request], httpx.Response], **kwargs: float) -> Endpoint:
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return Endpoint("test", "http://test.invalid", client=client, **kwargs)


async def complete(ep: Endpoint) -> Completion:
    request = ChatRequest(model="test", messages=[{"role": "user", "content": "hi"}])
    return await ep.complete(request)


class TestStreamingTimeouts:
    async def test_socket_read_limit_is_the_stall_timeout(self) -> None:
        seen: dict[str, object] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen.update(request.extensions["timeout"])
            return httpx.Response(200, content=text_turn("ok"))

        ep = endpoint(handler, timeout=7.0, connect_timeout=3.0, stall_timeout=900.0)
        completion = await complete(ep)

        assert completion.text == "ok"
        assert seen == {"connect": 3.0, "read": 900.0, "write": 7.0, "pool": 7.0}

    async def test_silence_before_first_output_is_a_timeout(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, stream=PacedStream([(0.5, text_turn("late"))]))

        ep = endpoint(handler, timeout=0.05)
        with pytest.raises(LLMError) as caught:
            await complete(ep)

        assert caught.value.kind is LLMErrorKind.TIMEOUT
        assert caught.value.provider == "test"
        assert "no output" in str(caught.value)

    async def test_buffered_tool_arguments_outlast_timeout_but_complete(self) -> None:
        """A `patch` whose arguments arrive in one late chunk, as vLLM sends them."""
        turn = tool_turn(("c1", "patch", {"path": "a.py", "edits": [{"old_string": "x", "new_string": "y"}]}))
        head, _, tail = turn.partition(b'"function": {"arguments"')
        tail = b'"function": {"arguments"' + tail

        def handler(request: httpx.Request) -> httpx.Response:
            # name lands at once; the arguments only after a pause far longer than
            # `timeout`, well inside `stall_timeout`.
            return httpx.Response(200, stream=PacedStream([(0.0, head), (0.3, tail)]))

        ep = endpoint(handler, timeout=0.05, stall_timeout=5.0)
        completion = await complete(ep)

        assert [call.name for call in completion.tool_calls] == ["patch"]
        assert completion.tool_calls[0].arguments["edits"][0]["new_string"] == "y"

    async def test_text_gap_longer_than_timeout_still_completes(self) -> None:
        parts = [
            (0.0, (chunk({"role": "assistant", "content": ""}) + chunk({"content": "first"})).encode()),
            (0.3, (chunk({"content": " second"}) + chunk({}, finish="stop") + "data: [DONE]\n\n").encode()),
        ]

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, stream=PacedStream(parts))

        ep = endpoint(handler, timeout=0.05, stall_timeout=5.0)
        completion = await complete(ep)

        assert completion.text == "first second"


class TestNonStreamingTimeouts:
    async def test_single_shot_read_limit_is_the_stall_timeout(self) -> None:
        seen: dict[str, object] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen.update(request.extensions["timeout"])
            body = {"choices": [{"message": {"role": "assistant", "content": "ok"},
                                 "finish_reason": "stop"}]}
            return httpx.Response(200, json=body)

        ep = endpoint(handler, timeout=7.0, connect_timeout=3.0, stall_timeout=900.0)
        ep.streaming = False
        completion = await complete(ep)

        assert completion.text == "ok"
        assert seen["read"] == 900.0
        assert seen["connect"] == 3.0
