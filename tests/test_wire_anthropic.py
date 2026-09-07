"""The Anthropic Messages wire, proven on recorded traffic.

The response fixtures under tests/fixtures/native/anthropic--*.sse are byte-for-byte
recordings of the real API (see SOURCE.txt there); they go through httpx.MockTransport
into the real `Endpoint` and the real decoder. The matching *.request.json beside each
is the body the API accepted, and the request tests assert ramp builds that shape.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from ramp.error.types import LLMError, LLMErrorKind
from ramp.provider.endpoint import Endpoint
from ramp.provider.request import ChatRequest
from ramp.provider.stream import (
    CompletionDone,
    ReasoningDelta,
    TextDelta,
    ToolCallStarted,
)
from ramp.provider.wire import wire_for
from ramp.provider.wire.anthropic import (
    THINKING_STATE,
    AnthropicWire,
    convert_messages,
    thinking_config,
)
from ramp.provider.wire.base import Auth
from ramp.session.message import Message, Role, ToolCallRecord

FIXTURES = Path(__file__).parent / "fixtures" / "native"


def recorded(name: str) -> bytes:
    return (FIXTURES / f"anthropic--{name}.sse").read_bytes()


def recorded_request(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / f"anthropic--{name}.request.json").read_text())


def endpoint(handler, **kwargs) -> Endpoint:  # type: ignore[no-untyped-def]
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return Endpoint(
        "anthropic",
        "https://api.anthropic.invalid",
        client=client,
        wire=wire_for("anthropic"),
        auth=Auth(api_key="sk-ant-test"),
        **kwargs,
    )


def serve(body: bytes, *, status: int = 200, seen: dict[str, Any] | None = None):  # type: ignore[no-untyped-def]
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen["url"] = str(request.url)
            seen["headers"] = dict(request.headers)
            seen["body"] = json.loads(request.content)
        return httpx.Response(
            status, content=body, headers={"content-type": "text/event-stream"}
        )

    return handler


async def collect(ep: Endpoint, request: ChatRequest) -> list:
    return [event async for event in ep.stream_chat(request)]


def simple(prompt: str = "hi", **kwargs) -> ChatRequest:  # type: ignore[no-untyped-def]
    return ChatRequest(
        model="claude-haiku-4-5-20251001",
        messages=[{"role": "user", "content": prompt}],
        max_tokens=80,
        **kwargs,
    )


class TestRecordedStreams:
    async def test_text_streams_and_completes_with_usage(self) -> None:
        seen: dict[str, Any] = {}
        events = await collect(endpoint(serve(recorded("streams-text"), seen=seen)), simple())

        assert seen["url"] == "https://api.anthropic.invalid/v1/messages"
        assert seen["headers"]["x-api-key"] == "sk-ant-test"
        assert seen["headers"]["anthropic-version"] == "2023-06-01"
        assert "authorization" not in seen["headers"]

        assert [e.text for e in events if isinstance(e, TextDelta)] == ["Hello!"]
        done = events[-1]
        assert isinstance(done, CompletionDone)
        c = done.completion
        assert c.text == "Hello!"
        assert c.finish_reason == "stop"
        assert c.model == "claude-haiku-4-5-20251001"
        assert c.usage is not None
        assert (c.usage.prompt_tokens, c.usage.completion_tokens) == (18, 5)
        assert c.tool_calls == []
        assert c.provider_state == {}

    async def test_a_tool_call_arrives_fragmented_and_is_assembled(self) -> None:
        events = await collect(endpoint(serve(recorded("streams-tool-call"))), simple())
        started = [e for e in events if isinstance(e, ToolCallStarted)]
        assert [s.name for s in started] == ["get_weather"]
        c = events[-1].completion
        assert c.finish_reason == "tool_calls"
        assert len(c.tool_calls) == 1
        call = c.tool_calls[0]
        assert call.ok
        assert call.name == "get_weather"
        assert call.arguments == {"city": "Paris"}
        assert call.id.startswith("toolu_")

    async def test_the_tool_loop_recording_round_trips_the_call_id(self) -> None:
        first = await collect(
            endpoint(serve(recorded("claude-opus-4-7-drives-a-tool-loop--0"))), simple()
        )
        call = first[-1].completion.tool_calls[0]
        expected = recorded_request("claude-opus-4-7-drives-a-tool-loop--1")
        # The id the API issued is the id the next request must answer.
        assert expected["messages"][1]["content"][0]["id"] == call.id

        second = await collect(
            endpoint(serve(recorded("claude-opus-4-7-drives-a-tool-loop--1"))), simple()
        )
        c = second[-1].completion
        assert c.finish_reason == "stop"
        assert c.tool_calls == []
        assert "22" in c.text or "sunny" in c.text.lower()

    async def test_a_400_body_is_a_classified_error_not_a_stream(self) -> None:
        body = recorded("rejects-malformed-assistant-tool-order-without-patch")
        with pytest.raises(LLMError) as info:
            await collect(endpoint(serve(body, status=400)), simple())
        assert info.value.kind is LLMErrorKind.PROVIDER_ERROR
        assert "tool_use" in info.value.detail

    async def test_non_streaming_goes_through_the_same_assembler(self) -> None:
        response = {
            "id": "msg_1",
            "model": "claude-haiku-4-5-20251001",
            "content": [
                {"type": "text", "text": "Sure."},
                {"type": "tool_use", "id": "toolu_9", "name": "read_file", "input": {"path": "a"}},
            ],
            "stop_reason": "tool_use",
            "usage": {"input_tokens": 10, "output_tokens": 7},
        }

        def handler(request: httpx.Request) -> httpx.Response:
            assert json.loads(request.content)["stream"] is False
            return httpx.Response(200, json=response)

        c = await endpoint(handler, streaming=False).complete_nonstreaming(simple())
        assert c.text == "Sure."
        assert c.tool_calls[0].arguments == {"path": "a"}
        assert c.finish_reason == "tool_calls"


def sse(*events: dict[str, Any]) -> bytes:
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()


def framed(*middle: dict[str, Any], stop: str = "end_turn", output: int = 3) -> bytes:
    return sse(
        {
            "type": "message_start",
            "message": {
                "model": "m",
                "usage": {"input_tokens": 5, "cache_read_input_tokens": 100, "cache_creation_input_tokens": 20},
            },
        },
        *middle,
        {"type": "message_delta", "delta": {"stop_reason": stop}, "usage": {"output_tokens": output}},
        {"type": "message_stop"},
    )


class TestAdversarialStreams:
    async def test_malformed_arguments_become_an_error_never_empty(self) -> None:
        body = framed(
            {"type": "content_block_start", "index": 0, "content_block": {"type": "tool_use", "id": "t1", "name": "patch", "input": {}}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "input_json_delta", "partial_json": '{"path": "a", "old'}},
            {"type": "content_block_stop", "index": 0},
            stop="tool_use",
        )
        c = (await collect(endpoint(serve(body)), simple()))[-1].completion
        call = c.tool_calls[0]
        assert not call.ok
        assert call.arguments == {}
        assert call.error is not None
        assert "cut off" in call.error.detail
        assert call.raw_arguments == '{"path": "a", "old'

    async def test_max_tokens_marks_a_cut_off_call_as_truncated(self) -> None:
        body = framed(
            {"type": "content_block_start", "index": 0, "content_block": {"type": "tool_use", "id": "t1", "name": "write_file", "input": {}}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "input_json_delta", "partial_json": '{"path": "a", "content": "x'}},
            stop="max_tokens",
        )
        c = (await collect(endpoint(serve(body)), simple()))[-1].completion
        assert c.finish_reason == "length"
        assert c.truncated
        assert c.tool_calls[0].error is not None

    async def test_two_calls_interleaved_by_index(self) -> None:
        body = framed(
            {"type": "content_block_start", "index": 0, "content_block": {"type": "tool_use", "id": "a", "name": "read_file", "input": {}}},
            {"type": "content_block_start", "index": 1, "content_block": {"type": "tool_use", "id": "b", "name": "search_files", "input": {}}},
            {"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": '{"pattern"'}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "input_json_delta", "partial_json": '{"path": "x"}'}},
            {"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": ': "y"}'}},
            stop="tool_use",
        )
        c = (await collect(endpoint(serve(body)), simple()))[-1].completion
        assert [(t.id, t.arguments) for t in c.tool_calls] == [
            ("a", {"path": "x"}),
            ("b", {"pattern": "y"}),
        ]

    async def test_thinking_is_reasoning_and_its_signature_is_kept_for_replay(self) -> None:
        body = framed(
            {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": ""}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "Let me "}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "look."}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "signature_delta", "signature": "sig-"}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "signature_delta", "signature": "abc"}},
            {"type": "content_block_stop", "index": 0},
            {"type": "content_block_start", "index": 1, "content_block": {"type": "redacted_thinking", "data": "opaque"}},
            {"type": "content_block_start", "index": 2, "content_block": {"type": "text", "text": ""}},
            {"type": "content_block_delta", "index": 2, "delta": {"type": "text_delta", "text": "Done."}},
        )
        events = await collect(endpoint(serve(body)), simple())
        assert [e.text for e in events if isinstance(e, ReasoningDelta)] == ["Let me ", "look."]
        c = events[-1].completion
        assert c.reasoning == "Let me look."
        assert c.text == "Done."
        assert json.loads(c.provider_state[THINKING_STATE]) == [
            {"thinking": "Let me look.", "signature": "sig-abc"},
            {"redacted": "opaque"},
        ]

    async def test_usage_counts_the_cache_as_prompt(self) -> None:
        c = (await collect(endpoint(serve(framed())), simple()))[-1].completion
        assert c.usage is not None
        assert c.usage.prompt_tokens == 125
        assert c.usage.cache_read_tokens == 100
        assert c.usage.cache_write_tokens == 20
        assert c.usage.completion_tokens == 3

    async def test_an_error_event_is_raised_typed(self) -> None:
        body = sse(
            {"type": "message_start", "message": {"model": "m", "usage": {}}},
            {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}},
        )
        with pytest.raises(LLMError) as info:
            await collect(endpoint(serve(body)), simple())
        assert info.value.kind is LLMErrorKind.RATE_LIMIT

    async def test_a_stream_cut_before_message_stop_is_a_network_error(self) -> None:
        body = sse(
            {"type": "message_start", "message": {"model": "m", "usage": {}}},
            {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": "par"}},
        )
        with pytest.raises(LLMError) as info:
            await collect(endpoint(serve(body)), simple())
        assert info.value.kind is LLMErrorKind.NETWORK

    async def test_refusal_is_a_content_filter_stop(self) -> None:
        c = (await collect(endpoint(serve(framed(stop="refusal"))), simple()))[-1].completion
        assert c.finish_reason == "content_filter"


class TestRequestShape:
    def test_matches_what_the_api_accepted_in_the_recording(self) -> None:
        expected = recorded_request("streams-tool-call")
        request = ChatRequest(
            model="claude-haiku-4-5-20251001",
            messages=[
                {"role": "system", "content": "Call tools exactly as requested."},
                {"role": "user", "content": "Call get_weather with city exactly Paris."},
            ],
            tools=[
                {
                    "type": "function",
                    "function": {
                        "name": "get_weather",
                        "description": "Get current weather for a city.",
                        "parameters": expected["tools"][0]["input_schema"],
                    },
                }
            ],
            max_tokens=80,
            temperature=0,
            extra={"chat_template_kwargs": {"enable_thinking": False}},
        )
        body = AnthropicWire().payload(request, stream=True)

        assert body["model"] == expected["model"]
        assert body["max_tokens"] == 80
        assert body["stream"] is True
        assert body["temperature"] == 0
        assert body["system"][0]["text"] == expected["system"][0]["text"]
        assert body["tools"][0]["input_schema"] == expected["tools"][0]["input_schema"]
        assert body["messages"][0]["role"] == "user"
        assert body["messages"][0]["content"][0]["text"] == expected["messages"][0]["content"][0]["text"]
        assert "chat_template_kwargs" not in body
        assert "thinking" not in body

    def test_three_cache_breakpoints_system_last_tool_last_block(self) -> None:
        request = ChatRequest(
            model="claude-sonnet-4-5",
            messages=[
                {"role": "system", "content": "sys"},
                {"role": "user", "content": "one"},
                {"role": "assistant", "content": "two"},
                {"role": "user", "content": "three"},
            ],
            tools=[
                {"type": "function", "function": {"name": "a", "parameters": {"type": "object"}}},
                {"type": "function", "function": {"name": "b", "parameters": {"type": "object"}}},
            ],
            max_tokens=100,
        )
        body = AnthropicWire().payload(request, stream=True)
        assert body["system"][0]["cache_control"] == {"type": "ephemeral"}
        assert "cache_control" not in body["tools"][0]
        assert body["tools"][1]["cache_control"] == {"type": "ephemeral"}
        marked = [
            (i, j)
            for i, m in enumerate(body["messages"])
            for j, block in enumerate(m["content"])
            if "cache_control" in block
        ]
        assert marked == [(2, 0)]

    def test_tool_results_fold_into_one_user_turn_results_first(self) -> None:
        messages = [
            {"role": "user", "content": "go"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {"id": "c1", "type": "function", "function": {"name": "read_file", "arguments": '{"path": "a"}'}},
                    {"id": "c2", "type": "function", "function": {"name": "read_file", "arguments": '{"path": "b"}'}},
                ],
            },
            {"role": "tool", "tool_call_id": "c1", "content": "A"},
            {"role": "tool", "tool_call_id": "c2", "content": ""},
            {"role": "user", "content": "now continue"},
        ]
        turns = convert_messages(messages)
        assert [t["role"] for t in turns] == ["user", "assistant", "user"]
        assert turns[1]["content"] == [
            {"type": "tool_use", "id": "c1", "name": "read_file", "input": {"path": "a"}},
            {"type": "tool_use", "id": "c2", "name": "read_file", "input": {"path": "b"}},
        ]
        assert turns[2]["content"] == [
            {"type": "tool_result", "tool_use_id": "c1", "content": "A"},
            {"type": "tool_result", "tool_use_id": "c2", "content": "(no content)"},
            {"type": "text", "text": "now continue"},
        ]

    def test_an_orphaned_tool_result_becomes_text(self) -> None:
        # The call was trimmed or compacted away; a tool_result with no tool_use is a 400.
        turns = convert_messages([{"role": "tool", "tool_call_id": "gone", "content": "old"}])
        assert turns == [{"role": "user", "content": [{"type": "text", "text": "[tool result for gone]\nold"}]}]

    def test_signed_thinking_is_replayed_ahead_of_the_call_and_unsigned_is_not(self) -> None:
        state = json.dumps(
            [{"thinking": "plan", "signature": "s1"}, {"thinking": "unsigned"}, {"redacted": "r"}]
        )
        messages = [
            {
                "role": "assistant",
                "content": "ok",
                "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "x", "arguments": "{}"}}],
                "provider_state": {THINKING_STATE: state},
            }
        ]
        content = convert_messages(messages)[0]["content"]
        assert content[0] == {"type": "thinking", "thinking": "plan", "signature": "s1"}
        assert content[1] == {"type": "redacted_thinking", "data": "r"}
        assert content[2] == {"type": "text", "text": "ok"}
        assert content[3]["type"] == "tool_use"

    def test_images_become_base64_blocks_in_user_and_tool_turns(self) -> None:
        png = "iVBORw0KGgo="
        messages = [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "look"},
                    {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{png}"}},
                ],
            }
        ]
        content = convert_messages(messages)[0]["content"]
        assert content == [
            {"type": "text", "text": "look"},
            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": png}},
        ]

    def test_a_mid_conversation_system_message_is_kept_as_marked_user_text(self) -> None:
        request = ChatRequest(
            model="m",
            messages=[
                {"role": "user", "content": "a"},
                {"role": "system", "content": "note"},
            ],
            max_tokens=10,
        )
        body = AnthropicWire().payload(request, stream=False)
        assert "system" not in body
        texts = [b["text"] for b in body["messages"][0]["content"]]
        assert texts == ["a", "[system]\nnote"]


class TestThinkingDials:
    def test_budget_models_take_a_budget_below_the_ceiling(self) -> None:
        assert thinking_config("claude-sonnet-4-5", True, None, 65_536) == {
            "thinking": {"type": "enabled", "budget_tokens": 8_192}
        }
        assert thinking_config("claude-sonnet-4-5", True, "high", 65_536)["thinking"]["budget_tokens"] == 16_384
        assert thinking_config("claude-sonnet-4-5", True, "low", 65_536)["thinking"]["budget_tokens"] == 2_048
        # The budget must stay below max_tokens.
        assert thinking_config("claude-sonnet-4-5", True, "high", 4_096)["thinking"]["budget_tokens"] == 4_095
        assert thinking_config("claude-sonnet-4-5", False, "high", 65_536) == {}

    def test_adaptive_models_take_effort_and_an_explicit_off(self) -> None:
        assert thinking_config("claude-opus-4-7", True, None, 65_536) == {
            "thinking": {"type": "adaptive", "display": "summarized"}
        }
        assert thinking_config("claude-opus-4-7", True, "low", 65_536)["output_config"] == {"effort": "low"}
        assert thinking_config("claude-opus-4-7", False, None, 65_536) == {"thinking": {"type": "disabled"}}

    def test_temperature_is_dropped_while_thinking(self) -> None:
        on = AnthropicWire().payload(simple(temperature=0.2), stream=True)
        off = AnthropicWire().payload(
            simple(temperature=0.2, extra={"chat_template_kwargs": {"enable_thinking": False}}), stream=True
        )
        assert "temperature" not in on
        assert off["temperature"] == 0.2


class TestListingAndCounting:
    async def test_models_come_with_catalog_windows(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            assert request.url.path == "/v1/models"
            assert request.headers["x-api-key"] == "sk-ant-test"
            return httpx.Response(
                200,
                json={"data": [{"id": "claude-opus-4-1-20250805", "type": "model"}, {"id": "claude-x", "type": "model"}]},
            )

        models = await endpoint(handler).list_models()
        assert [(m.id, m.context_window, m.max_output) for m in models] == [
            ("claude-opus-4-1-20250805", 200_000, 32_000),
            ("claude-x", 200_000, 8_192),
        ]

    async def test_count_tokens_uses_the_count_endpoint(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            assert request.url.path == "/v1/messages/count_tokens"
            body = json.loads(request.content)
            assert body["messages"] == [{"role": "user", "content": "some prompt"}]
            return httpx.Response(200, json={"input_tokens": 42})

        assert await endpoint(handler).count_tokens("some prompt", "claude-x") == 42


class TestStoredState:
    async def test_provider_state_survives_the_store_and_the_archive(self, tmp_path: Path) -> None:
        from ramp.session.store import SessionStore

        store = SessionStore(tmp_path / "s.db")
        await store.open()
        try:
            session = await store.create_session(session_id="s1")
            message = Message(
                role=Role.ASSISTANT,
                content="",
                tool_calls=[ToolCallRecord(id="c1", name="x", arguments="{}")],
                provider_state={THINKING_STATE: '[{"thinking": "t", "signature": "s"}]'},
            )
            await store.add_message(session.id, message)
            await store.add_message(session.id, Message(role=Role.TOOL, content="r", tool_call_id="c1"))

            loaded = await store.get_messages(session.id)
            assert loaded[0].provider_state == {THINKING_STATE: '[{"thinking": "t", "signature": "s"}]'}
            assert loaded[1].provider_state == {}
            after = await store.messages_after(session.id, 0)
            assert after[0].provider_state == loaded[0].provider_state

            wire = loaded[0].to_openai()
            assert wire["provider_state"] == loaded[0].provider_state
            assert "provider_state" not in loaded[1].to_openai()
            assert Message.from_archive(loaded[0].to_archive()) == loaded[0]
        finally:
            await store.close()

    def test_the_openai_wire_never_sends_the_state(self) -> None:
        request = ChatRequest(
            model="m",
            messages=[{"role": "assistant", "content": "x", "tool_calls": [], "provider_state": {"k": "v"}}],
        )
        payload = request.to_payload(stream=True)
        assert "provider_state" not in payload["messages"][0]
        # The request's own list is untouched: the native wires still need it.
        assert "provider_state" in request.messages[0]
