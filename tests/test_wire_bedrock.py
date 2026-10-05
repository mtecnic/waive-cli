"""Bedrock: the SigV4 signer, the event-stream decoder, and the Converse wire.

The response fixtures under tests/fixtures/native/bedrock--*.bin are the real binary
event streams Bedrock sent (SOURCE.txt there), CRCs and all; they go through
httpx.MockTransport into the real `Endpoint`, the real frame decoder and the real
assembler. The signer is checked against AWS's own SigV4 test suite --
awslabs/aws-c-auth, tests/aws-signing-test-suite/v4 (get-vanilla-query and
post-x-www-form-urlencoded), Apache-2.0; its notice and licence text are in
`ramp/THIRD_PARTY_NOTICES.md`.
"""

from __future__ import annotations

import datetime as dt
import json
import struct
import zlib
from pathlib import Path
from typing import Any

import httpx
import pytest

from ramp.error.types import LLMError, LLMErrorKind
from ramp.provider import aws
from ramp.provider.endpoint import Endpoint
from ramp.provider.eventstream import decode_events
from ramp.provider.request import ChatRequest
from ramp.provider.stream import ReasoningDelta, TextDelta, ToolCallStarted
from ramp.provider.wire import wire_for
from ramp.provider.wire.base import Auth
from ramp.provider.wire.bedrock import (
    REASONING_STATE,
    BedrockWire,
    bedrock_auth,
    control_plane,
    convert_messages,
)

FIXTURES = Path(__file__).parent / "fixtures" / "native"
#: The credentials of AWS's own SigV4 test suite (awslabs/aws-c-auth, tests/aws-signing-test-suite/v4).
CREDS = aws.Credentials("AKIDEXAMPLE", "wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY")
SUITE_TIME = dt.datetime(2015, 8, 30, 12, 36, 0, tzinfo=dt.UTC)


def recorded(name: str) -> bytes:
    return (FIXTURES / f"bedrock--{name}.bin").read_bytes()


def recorded_request(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / f"bedrock--{name}.request.json").read_text())


def signed_auth() -> Auth:
    return Auth(
        region="us-east-1",
        options={"access_key": CREDS.access_key, "secret_key": CREDS.secret_key},
    )


def endpoint(handler, *, auth: Auth | None = None, **kwargs) -> Endpoint:  # type: ignore[no-untyped-def]
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return Endpoint(
        "bedrock",
        "https://bedrock-runtime.us-east-1.invalid",
        client=client,
        wire=wire_for("bedrock"),
        auth=auth or signed_auth(),
        **kwargs,
    )


def serve(body: bytes, *, status: int = 200, seen: dict[str, Any] | None = None):  # type: ignore[no-untyped-def]
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen["url"] = str(request.url)
            seen["headers"] = dict(request.headers)
            seen["body"] = json.loads(request.content)
        return httpx.Response(
            status, content=body, headers={"content-type": "application/vnd.amazon.eventstream"}
        )

    return handler


async def collect(ep: Endpoint, request: ChatRequest) -> list:
    return [event async for event in ep.stream_chat(request)]


def simple(prompt: str = "hi", model: str = "us.amazon.nova-micro-v1:0", **kwargs) -> ChatRequest:  # type: ignore[no-untyped-def]
    return ChatRequest(model=model, messages=[{"role": "user", "content": prompt}], max_tokens=80, **kwargs)


def frame(headers: dict[str, str], payload: bytes) -> bytes:
    """One event-stream frame, CRCs computed -- the encoder the decoder is checked against."""
    encoded = b""
    for name, value in headers.items():
        encoded += bytes([len(name)]) + name.encode() + b"\x07" + struct.pack(">H", len(value)) + value.encode()
    total = 12 + len(encoded) + len(payload) + 4
    prelude = struct.pack(">II", total, len(encoded))
    prelude += struct.pack(">I", zlib.crc32(prelude))
    body = prelude + encoded + payload
    return body + struct.pack(">I", zlib.crc32(body))


def event(kind: str, payload: dict[str, Any]) -> bytes:
    return frame(
        {":event-type": kind, ":content-type": "application/json", ":message-type": "event"},
        json.dumps(payload).encode(),
    )


async def chunks(data: bytes, size: int):  # type: ignore[no-untyped-def]
    for i in range(0, len(data), size):
        yield data[i : i + size]


class TestSigV4:
    def test_get_vanilla_query_from_the_official_suite(self) -> None:
        # aws-signing-test-suite/v4/get-vanilla-query: header-signature.txt.
        headers = aws.sign_request(
            "GET",
            "https://example.amazonaws.com/",
            {},
            b"",
            credentials=CREDS,
            region="us-east-1",
            service="service",
            now=SUITE_TIME,
        )
        assert headers == {
            "x-amz-date": "20150830T123600Z",
            "authorization": (
                "AWS4-HMAC-SHA256 Credential=AKIDEXAMPLE/20150830/us-east-1/service/aws4_request, "
                "SignedHeaders=host;x-amz-date, "
                "Signature=5fa00fa31553b73ebf1942676e86291e8372ff2a2260956d9b8aae1d763fbf31"
            ),
        }

    def test_post_form_body_from_the_official_suite(self) -> None:
        # aws-signing-test-suite/v4/post-x-www-form-urlencoded, sign_body: true --
        # the request carries the body digest as a header, and it is signed like any.
        body = b"Param1=value1"
        headers = aws.sign_request(
            "POST",
            "https://example.amazonaws.com/",
            {
                "Content-Type": "application/x-www-form-urlencoded",
                "Content-Length": "13",
                "x-amz-content-sha256": "9095672bbd1f56dfc5b65f3e153adc8731a4a654192329106275f4c7b24d0b6e",
            },
            body,
            credentials=CREDS,
            region="us-east-1",
            service="service",
            now=SUITE_TIME,
        )
        assert headers["authorization"].endswith(
            "SignedHeaders=content-length;content-type;host;x-amz-content-sha256;x-amz-date, "
            "Signature=d3875051da38690788ef43de4db0d8f280229d82040bfac253562e56c3f20e0b"
        )

    def test_the_session_token_is_signed_and_sent(self) -> None:
        headers = aws.sign_request(
            "POST",
            "https://bedrock-runtime.us-east-1.amazonaws.com/model/a%3Ab/converse-stream",
            {"content-type": "application/json"},
            b'{"x":1}',
            credentials=aws.Credentials("AK", "SK", "TOKEN"),
            region="us-east-1",
            service="bedrock",
        )
        assert headers["x-amz-security-token"] == "TOKEN"
        assert "x-amz-security-token" in headers["authorization"]

    def test_the_model_id_path_is_encoded_once_more_for_the_canonical_form(self) -> None:
        assert aws._canonical_path("/model/a%3Ab/converse") == "/model/a%253Ab/converse"
        assert aws._canonical_query("b=2&a=1") == "a=1&b=2"


class TestEventStream:
    async def test_frames_decode_whatever_the_chunk_boundaries(self) -> None:
        data = recorded("streams-a-tool-call")
        for size in (1, 7, 64, len(data)):
            events = [e async for e in decode_events(chunks(data, size))]
            assert [e.event_type for e in events] == [
                "messageStart", "contentBlockStart", "contentBlockDelta", "contentBlockStop", "messageStop", "metadata",
            ]
            assert all(e.message_type == "event" for e in events)
            assert json.loads(events[-1].payload)["usage"]["inputTokens"] == 419

    async def test_a_corrupted_frame_is_refused_not_guessed(self) -> None:
        data = bytearray(recorded("streams-text"))
        data[40] ^= 0xFF  # inside the first payload
        with pytest.raises(LLMError) as info:
            [e async for e in decode_events(chunks(bytes(data), 1024))]
        assert info.value.kind is LLMErrorKind.MALFORMED_RESPONSE
        assert "CRC" in info.value.detail

    async def test_a_stream_cut_inside_a_frame_is_a_network_error(self) -> None:
        data = recorded("streams-text")[:-30]
        with pytest.raises(LLMError) as info:
            [e async for e in decode_events(chunks(data, 1024))]
        assert info.value.kind is LLMErrorKind.NETWORK

    async def test_the_encoder_here_round_trips_through_the_decoder(self) -> None:
        body = event("messageStop", {"stopReason": "end_turn"})
        [message] = [e async for e in decode_events(chunks(body, 5))]
        assert message.event_type == "messageStop"
        assert json.loads(message.payload) == {"stopReason": "end_turn"}


class TestRecordedStreams:
    async def test_text_streams_signed_to_the_converse_stream_path(self) -> None:
        seen: dict[str, Any] = {}
        events = await collect(endpoint(serve(recorded("streams-text"), seen=seen)), simple())
        assert seen["url"] == "https://bedrock-runtime.us-east-1.invalid/model/us.amazon.nova-micro-v1%3A0/converse-stream"
        auth = seen["headers"]["authorization"]
        assert auth.startswith("AWS4-HMAC-SHA256 Credential=AKIDEXAMPLE/")
        assert "/us-east-1/bedrock/aws4_request" in auth
        assert "x-amz-date" in seen["headers"]
        assert [e.text for e in events if isinstance(e, TextDelta)] == ["Hello"]
        c = events[-1].completion
        assert (c.text, c.finish_reason) == ("Hello", "stop")
        assert c.usage is not None and (c.usage.prompt_tokens, c.usage.completion_tokens) == (12, 2)

    async def test_a_tool_call_is_assembled_from_its_fragment(self) -> None:
        events = await collect(endpoint(serve(recorded("streams-a-tool-call"))), simple())
        assert [e.name for e in events if isinstance(e, ToolCallStarted)] == ["get_weather"]
        c = events[-1].completion
        assert c.finish_reason == "tool_calls"
        call = c.tool_calls[0]
        assert call.ok and call.arguments == {"city": "Paris"}
        assert call.id.startswith("tooluse_")

    async def test_nova_thinks_inline_and_the_tags_become_reasoning(self) -> None:
        events = await collect(endpoint(serve(recorded("drives-a-tool-loop--0"))), simple())
        reasoning = "".join(e.text for e in events if isinstance(e, ReasoningDelta))
        assert reasoning.strip().startswith("To determine the weather in Paris")
        c = events[-1].completion
        assert "<thinking>" not in c.text
        assert c.text.strip() == ""
        assert c.tool_calls[0].arguments == {"city": "Paris"}
        expected = recorded_request("drives-a-tool-loop--1")
        assert expected["messages"][1]["content"][1]["toolUse"]["toolUseId"] == c.tool_calls[0].id

    async def test_the_second_leg_of_the_loop_answers(self) -> None:
        c = (await collect(endpoint(serve(recorded("drives-a-tool-loop--1"))), simple()))[-1].completion
        assert c.finish_reason == "stop" and c.tool_calls == []
        assert "22" in c.text or "sunny" in c.text.lower()

    async def test_a_bearer_token_replaces_the_signature(self) -> None:
        seen: dict[str, Any] = {}
        auth = Auth(region="us-east-1", bearer="bedrock-api-key")
        await collect(endpoint(serve(recorded("streams-text"), seen=seen), auth=auth), simple())
        assert seen["headers"]["authorization"] == "Bearer bedrock-api-key"
        assert "x-amz-date" not in seen["headers"]

    async def test_missing_credentials_fail_the_request_typed_not_the_startup(self) -> None:
        auth = Auth(region="us-east-1", options={"unavailable": "no AWS credentials for profile 'default': ..."})
        with pytest.raises(LLMError) as info:
            await collect(endpoint(serve(recorded("streams-text")), auth=auth), simple())
        assert info.value.kind is LLMErrorKind.AUTH
        assert "profile 'default'" in info.value.detail


class TestAdversarialStreams:
    async def test_an_exception_frame_is_a_typed_error(self) -> None:
        body = event("messageStart", {"role": "assistant"}) + frame(
            {":exception-type": "throttlingException", ":content-type": "application/json", ":message-type": "exception"},
            b'{"message": "Too many requests"}',
        )
        with pytest.raises(LLMError) as info:
            await collect(endpoint(serve(body)), simple())
        assert info.value.kind is LLMErrorKind.RATE_LIMIT
        assert "Too many requests" in info.value.detail

    async def test_an_overflow_exception_is_classified_as_such(self) -> None:
        body = frame(
            {":exception-type": "validationException", ":message-type": "exception"},
            b'{"message": "Input is too long for requested model."}',
        )
        with pytest.raises(LLMError) as info:
            await collect(endpoint(serve(body)), simple())
        assert info.value.kind is LLMErrorKind.CONTEXT_OVERFLOW

    async def test_a_cut_off_call_under_max_tokens_is_an_error_never_empty(self) -> None:
        body = (
            event("messageStart", {"role": "assistant"})
            + event("contentBlockStart", {"contentBlockIndex": 0, "start": {"toolUse": {"toolUseId": "t1", "name": "write_file"}}})
            + event("contentBlockDelta", {"contentBlockIndex": 0, "delta": {"toolUse": {"input": '{"path": "a", "content": "x'}}})
            + event("messageStop", {"stopReason": "max_tokens"})
            + event("metadata", {"usage": {"inputTokens": 1, "outputTokens": 2}})
        )
        c = (await collect(endpoint(serve(body)), simple()))[-1].completion
        assert c.finish_reason == "length"
        call = c.tool_calls[0]
        assert not call.ok and call.arguments == {} and "cut off" in (call.error.detail if call.error else "")

    async def test_claude_reasoning_carries_its_signature_for_replay(self) -> None:
        body = (
            event("messageStart", {"role": "assistant"})
            + event("contentBlockDelta", {"contentBlockIndex": 0, "delta": {"reasoningContent": {"text": "Think "}}})
            + event("contentBlockDelta", {"contentBlockIndex": 0, "delta": {"reasoningContent": {"text": "hard."}}})
            + event("contentBlockDelta", {"contentBlockIndex": 0, "delta": {"reasoningContent": {"signature": "sig1"}}})
            + event("contentBlockStop", {"contentBlockIndex": 0})
            + event("contentBlockDelta", {"contentBlockIndex": 1, "delta": {"text": "Done."}})
            + event("contentBlockStop", {"contentBlockIndex": 1})
            + event("messageStop", {"stopReason": "end_turn"})
        )
        events = await collect(endpoint(serve(body)), simple(model="us.anthropic.claude-sonnet-4-5"))
        assert [e.text for e in events if isinstance(e, ReasoningDelta)] == ["Think ", "hard."]
        c = events[-1].completion
        assert (c.text, c.reasoning) == ("Done.", "Think hard.")
        assert json.loads(c.provider_state[REASONING_STATE]) == [{"text": "Think hard.", "signature": "sig1"}]
        replay = convert_messages(
            [{"role": "assistant", "content": "Done.", "tool_calls": [{"id": "t", "type": "function", "function": {"name": "x", "arguments": "{}"}}], "provider_state": c.provider_state}]
        )
        assert replay[0]["content"][0] == {"reasoningContent": {"reasoningText": {"text": "Think hard.", "signature": "sig1"}}}

    async def test_a_stream_without_message_stop_is_a_network_error(self) -> None:
        body = event("messageStart", {"role": "assistant"}) + event("contentBlockDelta", {"contentBlockIndex": 0, "delta": {"text": "par"}})
        with pytest.raises(LLMError) as info:
            await collect(endpoint(serve(body)), simple())
        assert info.value.kind is LLMErrorKind.NETWORK

    async def test_non_streaming_converse_goes_through_the_same_assembler(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            assert request.url.path.endswith("/converse")
            return httpx.Response(
                200,
                json={
                    "output": {"message": {"role": "assistant", "content": [{"text": "once"}, {"toolUse": {"toolUseId": "t1", "name": "read_file", "input": {"path": "a"}}}]}},
                    "stopReason": "tool_use",
                    "usage": {"inputTokens": 3, "outputTokens": 4},
                },
            )

        c = await endpoint(handler, streaming=False).complete_nonstreaming(simple())
        assert c.text == "once" and c.tool_calls[0].arguments == {"path": "a"} and c.finish_reason == "tool_calls"


class TestRequestShape:
    def test_matches_what_bedrock_accepted_in_the_recording(self) -> None:
        expected = recorded_request("streams-a-tool-call")
        request = ChatRequest(
            model="us.amazon.nova-micro-v1:0",
            messages=[
                {"role": "system", "content": "Call tools exactly as requested."},
                {"role": "user", "content": "Call get_weather with city exactly Paris."},
            ],
            tools=[{"type": "function", "function": {"name": "get_weather", "description": "Get current weather for a city.", "parameters": expected["toolConfig"]["tools"][0]["toolSpec"]["inputSchema"]["json"]}}],
            max_tokens=80,
            temperature=0,
        )
        body = BedrockWire().payload(request, stream=True)
        assert body["modelId"] == expected["modelId"]
        assert body["messages"] == expected["messages"]
        assert body["system"] == expected["system"]
        assert body["inferenceConfig"] == expected["inferenceConfig"]
        assert body["toolConfig"]["tools"] == expected["toolConfig"]["tools"]
        assert "additionalModelRequestFields" not in body

    def test_the_tool_loop_continuation_matches_too(self) -> None:
        expected = recorded_request("drives-a-tool-loop--1")
        turns = convert_messages(
            [
                {"role": "user", "content": "What is the weather in Paris?"},
                {"role": "assistant", "content": expected["messages"][1]["content"][0]["text"], "tool_calls": [{"id": "tooluse_a8nlf2bqGLcZvaSoBpQ1sH", "type": "function", "function": {"name": "get_weather", "arguments": '{"city": "Paris"}'}}]},
                {"role": "tool", "tool_call_id": "tooluse_a8nlf2bqGLcZvaSoBpQ1sH", "content": '{"temperature":22,"condition":"sunny"}'},
            ]
        )
        assert turns[0] == expected["messages"][0]
        assert turns[1] == expected["messages"][1]
        # The recording sent the result as a json block; ramp sends its text form.
        assert turns[2]["content"][0]["toolResult"]["toolUseId"] == "tooluse_a8nlf2bqGLcZvaSoBpQ1sH"
        assert turns[2]["content"][0]["toolResult"]["status"] == "success"

    def test_claude_gets_thinking_and_cache_points_and_nova_does_not(self) -> None:
        request = ChatRequest(
            model="us.anthropic.claude-sonnet-4-5",
            messages=[{"role": "system", "content": "sys"}, {"role": "user", "content": "q"}],
            max_tokens=65_536,
            temperature=0.3,
        )
        body = BedrockWire().payload(request, stream=True)
        assert body["system"] == [{"text": "sys"}, {"cachePoint": {"type": "default"}}]
        assert body["messages"][-1]["content"][-1] == {"cachePoint": {"type": "default"}}
        assert body["additionalModelRequestFields"] == {"thinking": {"type": "enabled", "budget_tokens": 8_192}}
        assert "temperature" not in body["inferenceConfig"]  # thinking excludes it
        nova = BedrockWire().payload(simple(model="us.amazon.nova-pro-v1:0", temperature=0.3), stream=True)
        assert "system" not in nova and "additionalModelRequestFields" not in nova
        assert nova["messages"][-1]["content"] == [{"text": "hi"}]
        assert nova["inferenceConfig"]["temperature"] == 0.3

    def test_images_and_orphaned_results(self) -> None:
        png = "iVBORw0KGgo="
        turns = convert_messages(
            [
                {"role": "tool", "tool_call_id": "gone", "content": "old"},
                {"role": "user", "content": [{"type": "text", "text": "see"}, {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{png}"}}]},
            ]
        )
        assert turns == [
            {
                "role": "user",
                "content": [
                    {"text": "[tool result for gone]\nold"},
                    {"text": "see"},
                    {"image": {"format": "png", "source": {"bytes": png}}},
                ],
            }
        ]


class TestListingAndCredentials:
    async def test_listing_goes_to_the_control_plane_host_signed(self) -> None:
        seen: dict[str, Any] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["url"] = str(request.url)
            seen["auth"] = request.headers.get("authorization", "")
            return httpx.Response(
                200,
                json={
                    "modelSummaries": [
                        {"modelId": "anthropic.claude-sonnet-4-5-20250929-v1:0", "providerName": "Anthropic", "outputModalities": ["TEXT"], "responseStreamingSupported": True},
                        {"modelId": "amazon.titan-embed-text-v2:0", "outputModalities": ["EMBEDDING"]},
                        {"modelId": "amazon.nova-micro-v1:0", "outputModalities": ["TEXT"], "responseStreamingSupported": True},
                    ]
                },
            )

        models = await endpoint(handler).list_models()
        assert seen["url"] == "https://bedrock.us-east-1.invalid/foundation-models?byOutputModality=TEXT"
        assert seen["auth"].startswith("AWS4-HMAC-SHA256")
        assert [(m.id, m.context_window) for m in models] == [
            ("anthropic.claude-sonnet-4-5-20250929-v1:0", 200_000),
            ("amazon.nova-micro-v1:0", 128_000),
        ]
        assert control_plane("https://proxy.example/bedrock") == "https://proxy.example/bedrock"

    async def test_there_is_no_count_endpoint_so_none_is_asked(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise AssertionError(f"unexpected {request.url}")

        assert await endpoint(handler).count_tokens("x", "m") is None

    def test_the_credential_chain_reads_env_then_profile_files(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "AWS_PROFILE", "AWS_BEARER_TOKEN_BEDROCK", "AWS_REGION", "AWS_DEFAULT_REGION"):
            monkeypatch.delenv(name, raising=False)
        (tmp_path / ".aws").mkdir()
        (tmp_path / ".aws" / "credentials").write_text(
            "[default]\naws_access_key_id = FILEKEY\naws_secret_access_key = FILESECRET\n"
            "[work]\naws_access_key_id = WORKKEY\naws_secret_access_key = WORKSECRET\naws_session_token = WORKTOKEN\n"
        )
        (tmp_path / ".aws" / "config").write_text("[default]\nregion = eu-west-1\n[profile work]\nregion = ap-southeast-2\n")

        assert aws.credentials_from_chain(home=tmp_path) == aws.Credentials("FILEKEY", "FILESECRET")
        assert aws.credentials_from_chain("work", home=tmp_path) == aws.Credentials("WORKKEY", "WORKSECRET", "WORKTOKEN")
        assert aws.region_from_profile(home=tmp_path) == "eu-west-1"
        assert aws.region_from_profile("work", home=tmp_path) == "ap-southeast-2"

        monkeypatch.setenv("AWS_ACCESS_KEY_ID", "ENVKEY")
        monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "ENVSECRET")
        assert aws.credentials_from_chain(home=tmp_path) == aws.Credentials("ENVKEY", "ENVSECRET")
        # An explicit profile beats ambient keys, as the SDK does.
        assert aws.credentials_from_chain("work", home=tmp_path).access_key == "WORKKEY"

        with pytest.raises(LLMError, match="no AWS credentials for profile 'nope'"):
            aws.credentials_from_chain("nope", home=tmp_path)

    def test_bedrock_auth_prefers_the_api_key_and_never_raises_at_startup(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_PROFILE", "AWS_REGION", "AWS_DEFAULT_REGION"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", "abk")
        auth = bedrock_auth(Auth())
        assert auth.bearer == "abk" and auth.region == "us-east-1"

        monkeypatch.delenv("AWS_BEARER_TOKEN_BEDROCK")
        monkeypatch.setenv("AWS_REGION", "eu-central-1")
        auth = bedrock_auth(Auth())
        assert auth.bearer is None and auth.region == "eu-central-1"
        assert "no AWS credentials" in auth.options["unavailable"]

    def test_the_config_selects_the_wire_and_region(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from ramp.config.schema import Config, ProviderConfig
        from ramp.provider.registry import ProviderRegistry

        monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", "abk")
        config = Config(
            providers=[ProviderConfig(name="aws", url="https://bedrock-runtime.us-west-2.amazonaws.com", api="bedrock", region="us-west-2")]
        )
        ep = ProviderRegistry(config, Path("/nonexistent-cache")).get("aws")
        assert ep is not None and ep.wire.name == "bedrock" and ep.auth.region == "us-west-2" and ep.auth.bearer == "abk"
