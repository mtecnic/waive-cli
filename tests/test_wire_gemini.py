"""The Gemini wire on recorded traffic, plus Vertex's ADC bearer refresh.

Fixtures under tests/fixtures/native/gemini--*.sse are byte-for-byte recordings of
the real API (SOURCE.txt there), fed through httpx.MockTransport into the real
`Endpoint` and decoder. The *.request.json beside each is what the API accepted.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from ramp.error.types import LLMError, LLMErrorKind
from ramp.provider.endpoint import Endpoint
from ramp.provider.gcloud import ADCRefresher
from ramp.provider.request import ChatRequest
from ramp.provider.stream import ReasoningDelta, TextDelta, ToolCallStarted
from ramp.provider.wire import wire_for
from ramp.provider.wire.base import Auth
from ramp.provider.wire.gemini import (
    THOUGHTS_STATE,
    GeminiWire,
    clean_schema,
    convert_messages,
    thinking_config,
)

FIXTURES = Path(__file__).parent / "fixtures" / "native"


def recorded(name: str) -> bytes:
    return (FIXTURES / f"gemini--{name}.sse").read_bytes()


def recorded_request(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / f"gemini--{name}.request.json").read_text())


def endpoint(handler, *, auth: Auth | None = None, **kwargs) -> Endpoint:  # type: ignore[no-untyped-def]
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return Endpoint(
        "gemini",
        "https://generativelanguage.invalid",
        client=client,
        wire=wire_for("gemini"),
        auth=auth or Auth(api_key="AIza-test"),
        **kwargs,
    )


def serve(body: bytes, *, status: int = 200, seen: dict[str, Any] | None = None):  # type: ignore[no-untyped-def]
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen["url"] = str(request.url)
            seen["headers"] = dict(request.headers)
            seen["body"] = json.loads(request.content)
        return httpx.Response(status, content=body, headers={"content-type": "text/event-stream"})

    return handler


async def collect(ep: Endpoint, request: ChatRequest) -> list:
    return [event async for event in ep.stream_chat(request)]


def simple(prompt: str = "hi", **kwargs) -> ChatRequest:  # type: ignore[no-untyped-def]
    return ChatRequest(
        model="gemini-2.5-flash", messages=[{"role": "user", "content": prompt}], max_tokens=80, **kwargs
    )


def chunk(**fields: Any) -> str:
    return f"data: {json.dumps(fields)}\n\n"


def candidate(parts: list[dict[str, Any]], finish: str | None = None, **extra: Any) -> str:
    body: dict[str, Any] = {"candidates": [{"content": {"parts": parts, "role": "model"}, "index": 0}]}
    if finish:
        body["candidates"][0]["finishReason"] = finish
    body.update(extra)
    return chunk(**body)


class TestRecordedStreams:
    async def test_text_streams_with_the_version_appended_to_the_base(self) -> None:
        seen: dict[str, Any] = {}
        events = await collect(endpoint(serve(recorded("streams-text"), seen=seen)), simple())

        assert seen["url"] == (
            "https://generativelanguage.invalid/v1beta/models/gemini-2.5-flash"
            ":streamGenerateContent?alt=sse"
        )
        assert seen["headers"]["x-goog-api-key"] == "AIza-test"
        assert "authorization" not in seen["headers"]

        assert [e.text for e in events if isinstance(e, TextDelta)] == ["Hello!"]
        c = events[-1].completion
        assert c.text == "Hello!"
        assert c.finish_reason == "stop"
        assert c.model == "gemini-2.5-flash"
        assert c.usage is not None
        # candidates 2 + thoughts 16: the ceiling covers both.
        assert (c.usage.prompt_tokens, c.usage.completion_tokens, c.usage.reasoning_tokens) == (11, 18, 16)

    async def test_a_function_call_arrives_whole_with_a_minted_id_and_its_signature(self) -> None:
        events = await collect(endpoint(serve(recorded("streams-tool-call"))), simple())
        started = [e for e in events if isinstance(e, ToolCallStarted)]
        assert [s.name for s in started] == ["get_weather"]
        c = events[-1].completion
        assert c.finish_reason == "tool_calls"
        call = c.tool_calls[0]
        assert call.ok
        assert call.arguments == {"city": "Paris"}
        assert call.id == "call_get_weather_1"
        state = json.loads(c.provider_state[THOUGHTS_STATE])
        assert state["issued"] == []
        assert state["parts"][0]["call"] == "call_get_weather_1"
        assert state["parts"][0]["signature"].startswith("CiQBDDnW")

    async def test_the_signature_is_replayed_on_the_call_and_the_minted_id_is_not(self) -> None:
        events = await collect(endpoint(serve(recorded("streams-tool-call"))), simple())
        c = events[-1].completion
        messages = [
            {"role": "user", "content": "Call get_weather with city exactly Paris."},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {"id": call.id, "type": "function", "function": {"name": call.name, "arguments": call.raw_arguments}}
                    for call in c.tool_calls
                ],
                "provider_state": c.provider_state,
            },
            {"role": "tool", "tool_call_id": c.tool_calls[0].id, "content": '{"temperature": 22}'},
        ]
        contents = convert_messages(messages)
        assert [t["role"] for t in contents] == ["user", "model", "user"]
        call_part = contents[1]["parts"][0]
        assert call_part["functionCall"] == {"name": "get_weather", "args": {"city": "Paris"}}
        assert call_part["thoughtSignature"].startswith("CiQBDDnW")
        assert contents[2]["parts"] == [
            {"functionResponse": {"name": "get_weather", "response": {"output": '{"temperature": 22}'}}}
        ]

    async def test_an_image_turn_reads_the_recording_back(self) -> None:
        events = await collect(endpoint(serve(recorded("gemini-2-5-flash-image"))), simple())
        c = events[-1].completion
        assert c.text == "jiggling restroom prison"
        assert c.usage is not None and c.usage.prompt_tokens == 291

    def test_the_request_matches_what_the_api_accepted(self) -> None:
        expected = recorded_request("streams-tool-call")
        request = ChatRequest(
            model="gemini-2.5-flash",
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
                        "parameters": expected["tools"][0]["functionDeclarations"][0]["parameters"],
                    },
                }
            ],
            max_tokens=80,
            temperature=0,
            extra={"chat_template_kwargs": {"enable_thinking": False}},
        )
        body = GeminiWire().payload(request, stream=True)
        assert body["contents"] == expected["contents"]
        assert body["systemInstruction"] == expected["systemInstruction"]
        assert body["tools"][0]["functionDeclarations"][0]["parameters"] == (
            expected["tools"][0]["functionDeclarations"][0]["parameters"]
        )
        assert body["generationConfig"]["maxOutputTokens"] == 80
        assert body["generationConfig"]["temperature"] == 0
        assert body["generationConfig"]["thinkingConfig"] == {"thinkingBudget": 0}
        assert "chat_template_kwargs" not in body

    def test_an_image_request_becomes_inline_data(self) -> None:
        expected = recorded_request("gemini-2-5-flash-image")
        png = expected["contents"][0]["parts"][1]["inlineData"]["data"]
        request = ChatRequest(
            model="gemini-2.5-flash",
            messages=[
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": expected["contents"][0]["parts"][0]["text"]},
                        {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{png}"}},
                    ],
                }
            ],
            max_tokens=80,
        )
        body = GeminiWire().payload(request, stream=True)
        assert body["contents"] == expected["contents"]


class TestAdversarialStreams:
    async def test_thoughts_are_reasoning_and_text_accumulates(self) -> None:
        body = (
            candidate([{"text": "Considering.", "thought": True}])
            + candidate([{"text": "Hel"}])
            + candidate([{"text": "lo"}], "STOP", usageMetadata={"promptTokenCount": 3, "candidatesTokenCount": 2, "totalTokenCount": 5})
        ).encode()
        events = await collect(endpoint(serve(body)), simple())
        assert [e.text for e in events if isinstance(e, ReasoningDelta)] == ["Considering."]
        c = events[-1].completion
        assert (c.text, c.reasoning, c.finish_reason) == ("Hello", "Considering.", "stop")
        assert c.provider_state == {}

    async def test_an_api_issued_id_is_kept_and_echoed_back(self) -> None:
        body = candidate(
            [{"functionCall": {"name": "read_file", "args": {"path": "a"}, "id": "fc-77"}}], "STOP"
        ).encode()
        c = (await collect(endpoint(serve(body)), simple()))[-1].completion
        assert c.tool_calls[0].id == "fc-77"
        assert json.loads(c.provider_state[THOUGHTS_STATE])["issued"] == ["fc-77"]
        contents = convert_messages(
            [
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [{"id": "fc-77", "type": "function", "function": {"name": "read_file", "arguments": '{"path": "a"}'}}],
                    "provider_state": c.provider_state,
                },
                {"role": "tool", "tool_call_id": "fc-77", "content": "x"},
            ]
        )
        assert contents[0]["parts"][0]["functionCall"]["id"] == "fc-77"
        assert contents[1]["parts"][0]["functionResponse"]["id"] == "fc-77"

    async def test_non_object_arguments_are_an_error_never_empty(self) -> None:
        body = candidate([{"functionCall": {"name": "read_file", "args": ["a"]}}], "STOP").encode()
        call = (await collect(endpoint(serve(body)), simple()))[-1].completion.tool_calls[0]
        assert not call.ok
        assert call.arguments == {}
        assert call.error is not None and "JSON object" in call.error.detail

    async def test_two_calls_get_distinct_minted_ids(self) -> None:
        body = candidate(
            [
                {"functionCall": {"name": "read_file", "args": {"path": "a"}}},
                {"functionCall": {"name": "read_file", "args": {"path": "b"}}},
            ],
            "STOP",
        ).encode()
        c = (await collect(endpoint(serve(body)), simple()))[-1].completion
        assert [t.id for t in c.tool_calls] == ["call_read_file_1", "call_read_file_2"]

    async def test_max_tokens_is_length_and_safety_is_a_filter(self) -> None:
        cut = candidate([{"text": "partial"}], "MAX_TOKENS").encode()
        assert (await collect(endpoint(serve(cut)), simple()))[-1].completion.finish_reason == "length"
        blocked = candidate([], "SAFETY").encode()
        assert (await collect(endpoint(serve(blocked)), simple()))[-1].completion.finish_reason == "content_filter"

    async def test_a_blocked_prompt_has_no_candidates_and_still_completes(self) -> None:
        body = chunk(promptFeedback={"blockReason": "SAFETY"}).encode()
        c = (await collect(endpoint(serve(body)), simple()))[-1].completion
        assert c.finish_reason == "content_filter"
        assert c.text == ""

    async def test_a_stream_without_a_finish_reason_is_a_network_error(self) -> None:
        body = candidate([{"text": "par"}]).encode()
        with pytest.raises(LLMError) as info:
            await collect(endpoint(serve(body)), simple())
        assert info.value.kind is LLMErrorKind.NETWORK

    async def test_a_rejected_request_is_classified_from_the_json_error(self) -> None:
        body = json.dumps({"error": {"code": 400, "message": "API key not valid", "status": "INVALID_ARGUMENT"}}).encode()
        with pytest.raises(LLMError) as info:
            await collect(endpoint(serve(body, status=400)), simple())
        assert info.value.kind is LLMErrorKind.PROVIDER_ERROR
        assert "API key not valid" in info.value.detail

    async def test_non_streaming_uses_generate_content(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            assert request.url.path.endswith(":generateContent")
            return httpx.Response(
                200,
                json={"candidates": [{"content": {"parts": [{"text": "once"}]}, "finishReason": "STOP"}]},
            )

        c = await endpoint(handler, streaming=False).complete_nonstreaming(simple())
        assert c.text == "once"


class TestRequestShape:
    def test_consecutive_tool_results_fold_into_one_user_turn(self) -> None:
        messages = [
            {"role": "user", "content": "go"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {"id": "c1", "type": "function", "function": {"name": "read_file", "arguments": '{"path": "a"}'}},
                    {"id": "c2", "type": "function", "function": {"name": "search_files", "arguments": '{"pattern": "x"}'}},
                ],
            },
            {"role": "tool", "tool_call_id": "c1", "content": "A"},
            {"role": "tool", "tool_call_id": "c2", "content": "B"},
            {"role": "user", "content": "and now"},
        ]
        contents = convert_messages(messages)
        assert [t["role"] for t in contents] == ["user", "model", "user"]
        assert contents[2]["parts"] == [
            {"functionResponse": {"name": "read_file", "response": {"output": "A"}}},
            {"functionResponse": {"name": "search_files", "response": {"output": "B"}}},
            {"text": "and now"},
        ]

    def test_an_orphaned_result_is_text(self) -> None:
        contents = convert_messages([{"role": "tool", "tool_call_id": "gone", "content": "old"}])
        assert contents == [{"role": "user", "parts": [{"text": "[tool result for gone]\nold"}]}]

    def test_pydantic_schema_noise_is_cleaned_for_the_openapi_subset(self) -> None:
        schema = {
            "$schema": "x",
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "mode": {"const": "fast", "title": "Mode"},
                "items": {"type": "array", "items": {"$ref": "#/$defs/Item"}},
            },
            "$defs": {"Item": {}},
            "required": ["mode"],
        }
        assert clean_schema(schema) == {
            "type": "object",
            "properties": {
                "mode": {"enum": ["fast"], "title": "Mode"},
                "items": {"type": "array", "items": {}},
            },
            "required": ["mode"],
        }

    def test_a_vertex_base_is_left_alone_and_a_bare_host_gets_v1beta(self) -> None:
        wire = GeminiWire()
        vertex = "https://us-central1-aiplatform.googleapis.com/v1/projects/p/locations/us-central1/publishers/google"
        assert wire.chat_url(vertex, "gemini-2.5-pro", stream=False) == f"{vertex}/models/gemini-2.5-pro:generateContent"
        assert wire.chat_url("https://generativelanguage.googleapis.com", "m", stream=False).startswith(
            "https://generativelanguage.googleapis.com/v1beta/models/m:"
        )
        assert wire.chat_url("https://generativelanguage.googleapis.com/v1beta", "m", stream=False).count("v1beta") == 1

    def test_thinking_dials_per_family(self) -> None:
        assert thinking_config("gemini-2.5-flash", True, None) == {"thinkingConfig": {"includeThoughts": True}}
        assert thinking_config("gemini-2.5-flash", True, "high")["thinkingConfig"]["thinkingBudget"] == 24_576
        assert thinking_config("gemini-2.5-flash", False, None) == {"thinkingConfig": {"thinkingBudget": 0}}
        assert thinking_config("gemini-3-pro-preview", True, "low") == {
            "thinkingConfig": {"includeThoughts": True, "thinkingLevel": "LOW"}
        }
        assert thinking_config("gemini-3-pro-preview", False, None) == {"thinkingConfig": {"thinkingLevel": "LOW"}}
        assert thinking_config("gemini-3-flash", False, None) == {"thinkingConfig": {"thinkingLevel": "MINIMAL"}}


class TestListingAndCounting:
    async def test_models_carry_their_own_limits(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            assert request.url.path == "/v1beta/models"
            return httpx.Response(
                200,
                json={
                    "models": [
                        {"name": "models/gemini-2.5-flash", "inputTokenLimit": 1048576, "outputTokenLimit": 65536, "supportedGenerationMethods": ["generateContent", "countTokens"]},
                        {"name": "models/embedding-001", "inputTokenLimit": 2048, "supportedGenerationMethods": ["embedContent"]},
                    ]
                },
            )

        models = await endpoint(handler).list_models()
        assert [(m.id, m.context_window, m.max_output) for m in models] == [("gemini-2.5-flash", 1048576, 65536)]

    async def test_count_tokens_uses_count_tokens(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            assert request.url.path == "/v1beta/models/gemini-2.5-flash:countTokens"
            assert json.loads(request.content) == {"contents": [{"role": "user", "parts": [{"text": "some prompt"}]}]}
            return httpx.Response(200, json={"totalTokens": 9})

        assert await endpoint(handler).count_tokens("some prompt", "gemini-2.5-flash") == 9


class TestVertexADC:
    def _creds(self, tmp_path: Path, **override: Any) -> Path:
        path = tmp_path / "adc.json"
        payload = {
            "type": "authorized_user",
            "client_id": "cid",
            "client_secret": "csec",
            "refresh_token": "rt",
            **override,
        }
        path.write_text(json.dumps(payload))
        return path

    async def test_the_bearer_is_fetched_once_and_reused_until_it_nears_expiry(self, tmp_path: Path) -> None:
        calls: list[dict[str, str]] = []

        def token_handler(request: httpx.Request) -> httpx.Response:
            calls.append(dict(httpx.QueryParams(request.content.decode())))
            return httpx.Response(200, json={"access_token": f"ya29.{len(calls)}", "expires_in": 3600})

        refresher = ADCRefresher(self._creds(tmp_path), token_url="https://oauth2.invalid/token")
        # The refresher talks to Google through its own client; route it to the mock.
        import ramp.provider.gcloud as gcloud

        original = gcloud.httpx.AsyncClient
        gcloud.httpx.AsyncClient = lambda **kw: original(transport=httpx.MockTransport(token_handler), **kw)  # type: ignore[misc]
        try:
            auth = Auth(refresher=refresher.refresh)
            await refresher.refresh(auth)
            await refresher.refresh(auth)
            assert auth.bearer == "ya29.1"
            assert calls == [
                {"grant_type": "refresh_token", "client_id": "cid", "client_secret": "csec", "refresh_token": "rt"}
            ]
            # Move the clock past the skew: the next refresh fetches anew.
            refresher._expires_at = 0.0
            await refresher.refresh(auth)
            assert auth.bearer == "ya29.2"
        finally:
            gcloud.httpx.AsyncClient = original  # type: ignore[misc]

    async def test_the_endpoint_sends_the_bearer_and_never_a_key_header(self, tmp_path: Path) -> None:
        seen: dict[str, Any] = {}
        refreshed: list[str] = []

        async def refresh(auth: Auth) -> None:
            refreshed.append("x")
            auth.bearer = "ya29.live"

        ep = endpoint(serve(recorded("streams-text"), seen=seen), auth=Auth(refresher=refresh))
        await collect(ep, simple())
        assert refreshed == ["x"]
        assert seen["headers"]["authorization"] == "Bearer ya29.live"
        assert "x-goog-api-key" not in seen["headers"]

    async def test_a_missing_or_wrong_credential_file_is_an_auth_error_naming_the_fix(self, tmp_path: Path) -> None:
        with pytest.raises(LLMError, match="gcloud auth application-default login") as info:
            await ADCRefresher(tmp_path / "nope.json").refresh(Auth())
        assert info.value.kind is LLMErrorKind.AUTH
        service_account = self._creds(tmp_path, type="service_account")
        with pytest.raises(LLMError, match="only authorized_user"):
            await ADCRefresher(service_account).refresh(Auth())

    def test_the_config_selects_the_refresher(self) -> None:
        from ramp.config.schema import Config, ProviderConfig
        from ramp.provider.registry import ProviderRegistry

        config = Config(
            providers=[ProviderConfig(name="vertex", url="https://x.invalid", api="gemini", auth="gcloud")]
        )
        registry = ProviderRegistry(config, Path("/nonexistent-cache"))
        ep = registry.get("vertex")
        assert ep is not None
        assert ep.auth.refresher is not None
        assert ep.wire.name == "gemini"
