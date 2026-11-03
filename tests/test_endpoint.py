"""Endpoint transport tests.

Transport-level behaviour is exercised through httpx's MockTransport, so the real
request building, status handling and streaming code paths run -- rather than being
stubbed out above the layer under test.
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from ramp.error.types import LLMError, LLMErrorKind
from ramp.provider.endpoint import ChatRequest, Endpoint, parse_models_payload
from ramp.provider.stream import CompletionDone

FIXTURES = Path(__file__).parent / "fixtures"


def sse_body(name: str) -> bytes:
    return (FIXTURES / "sse" / f"{name}.sse").read_bytes()


def make_endpoint(handler: object, **kwargs: object) -> Endpoint:
    transport = httpx.MockTransport(handler)  # type: ignore[arg-type]
    client = httpx.AsyncClient(transport=transport, timeout=5.0)
    return Endpoint("test", "http://endpoint.invalid", client=client, **kwargs)  # type: ignore[arg-type]


class TestRequestBuilding:
    def test_tools_imply_tool_choice_auto(self) -> None:
        payload = ChatRequest(
            model="m",
            messages=[{"role": "user", "content": "hi"}],
            tools=[{"type": "function", "function": {"name": "f"}}],
        ).to_payload(stream=True)

        assert payload["tool_choice"] == "auto"
        assert payload["stream"] is True
        assert payload["stream_options"] == {"include_usage": True}

    def test_no_tools_key_when_none_supplied(self) -> None:
        payload = ChatRequest(model="m", messages=[]).to_payload(stream=False)
        assert "tools" not in payload
        assert "tool_choice" not in payload
        assert "stream_options" not in payload

    def test_extra_overrides_are_applied_last(self) -> None:
        payload = ChatRequest(
            model="m", messages=[], temperature=0.7, extra={"temperature": 0.1, "top_p": 0.9}
        ).to_payload(stream=False)
        assert payload["temperature"] == 0.1
        assert payload["top_p"] == 0.9


class TestStreaming:
    async def test_streams_recorded_traffic_end_to_end(self) -> None:
        seen: dict[str, object] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["url"] = str(request.url)
            seen["body"] = json.loads(request.content)
            return httpx.Response(200, content=sse_body("parallel_tool_calls"))

        endpoint = make_endpoint(handler)
        completion = await endpoint.complete(
            ChatRequest(model="qwen", messages=[{"role": "user", "content": "go"}])
        )
        await endpoint.aclose()

        assert seen["url"] == "http://endpoint.invalid/v1/chat/completions"
        assert len(completion.tool_calls) == 2
        assert completion.finish_reason == "tool_calls"

    async def test_api_key_becomes_authorization_header(self) -> None:
        seen: dict[str, str | None] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["auth"] = request.headers.get("authorization")
            return httpx.Response(200, content=sse_body("text_only"))

        # The header lives on the client, so build one the way Endpoint would.
        client = httpx.AsyncClient(
            transport=httpx.MockTransport(handler),
            headers={"Authorization": "Bearer secret-key"},
        )
        endpoint = Endpoint("test", "http://endpoint.invalid", client=client)
        await endpoint.complete(ChatRequest(model="m", messages=[]))
        await endpoint.aclose()

        assert seen["auth"] == "Bearer secret-key"

    async def test_yields_incremental_events_before_the_terminal(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=sse_body("text_only"))

        endpoint = make_endpoint(handler)
        events = [e async for e in endpoint.stream_chat(ChatRequest(model="m", messages=[]))]
        await endpoint.aclose()

        assert len(events) > 1, "text should arrive as deltas, not one blob"
        assert isinstance(events[-1], CompletionDone)


class TestErrorHandling:
    @pytest.mark.parametrize(
        ("status", "body", "kind"),
        [
            (429, '{"error":{"message":"rate limited"}}', LLMErrorKind.RATE_LIMIT),
            (401, '{"error":{"message":"bad key"}}', LLMErrorKind.AUTH),
            (500, "internal error", LLMErrorKind.PROVIDER_ERROR),
            (
                400,
                '{"error":{"message":"maximum context length is 4096"}}',
                LLMErrorKind.CONTEXT_OVERFLOW,
            ),
        ],
    )
    async def test_http_errors_are_classified(
        self, status: int, body: str, kind: LLMErrorKind
    ) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(status, content=body.encode())

        endpoint = make_endpoint(handler)
        with pytest.raises(LLMError) as caught:
            await endpoint.complete(ChatRequest(model="m", messages=[]))
        await endpoint.aclose()

        assert caught.value.kind is kind
        assert caught.value.provider == "test"

    async def test_transport_failure_becomes_network_error(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("connection refused")

        endpoint = make_endpoint(handler)
        with pytest.raises(LLMError) as caught:
            await endpoint.complete(ChatRequest(model="m", messages=[]))
        await endpoint.aclose()

        assert caught.value.kind is LLMErrorKind.NETWORK
        assert caught.value.is_retryable

    async def test_stream_cut_short_surfaces_as_retryable(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=sse_body("mid_stream_disconnect"))

        endpoint = make_endpoint(handler)
        with pytest.raises(LLMError) as caught:
            await endpoint.complete(ChatRequest(model="m", messages=[]))
        await endpoint.aclose()

        assert caught.value.kind is LLMErrorKind.NETWORK


class TestModelListing:
    async def test_reads_max_model_len_from_real_response(self) -> None:
        """The recorded /v1/models body from the live vLLM box."""
        payload = (FIXTURES / "models_response.json").read_text()

        def handler(request: httpx.Request) -> httpx.Response:
            assert request.url.path == "/v1/models"
            return httpx.Response(200, content=payload.encode())

        endpoint = make_endpoint(handler)
        models = await endpoint.list_models()
        await endpoint.aclose()

        assert models
        assert models[0].context_window == 262144, "context window must be discovered, not assumed"
        assert models[0].short_name == "unsloth--Qwen3.8-27B-NVFP4"

    async def test_falls_back_to_ollama_tags(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/v1/models":
                return httpx.Response(404)
            return httpx.Response(
                200,
                json={"models": [{"name": "llama3.1:8b", "size": 4108916658, "digest": "sha256:a"}]},
            )

        endpoint = make_endpoint(handler)
        models = await endpoint.list_models()
        await endpoint.aclose()

        assert [m.id for m in models] == ["llama3.1:8b"]
        assert models[0].size == 4108916658

    def test_llama_cpp_reports_its_window_inside_meta(self) -> None:
        """Recorded from a real llama.cpp serving a 284B model at 163,840.

        vLLM puts `max_model_len` on the entry; llama.cpp puts `n_ctx` in `meta`. Reading
        only the top level reported "context unknown" for a server that was answering
        with the number in the same response -- and an unknown window fails the
        usable-context floor, so the box was found and then passed over for every role.
        """
        payload = json.loads((FIXTURES / "llamacpp_models.json").read_text())
        [model] = parse_models_payload(payload)

        assert model.id == "dsv4-flash-0731"
        assert model.context_window == 163840
        assert model.owned_by == "llamacpp"

    def test_the_loaded_window_beats_the_trained_one(self) -> None:
        """`n_ctx_train` is what the weights allow; `n_ctx` is what was loaded.

        The recorded server reports 163,840 loaded against 1,048,576 trained. Sending it
        a million tokens fails, so the smaller number is the real constraint.
        """
        payload = {
            "data": [{"id": "m", "meta": {"n_ctx": 163840, "n_ctx_train": 1048576}}]
        }
        [model] = parse_models_payload(payload)

        assert model.context_window == 163840

    def test_groq_names_it_context_window(self) -> None:
        """Groq's listing uses `context_window`; unread, every Groq model fell back to the
        8,192 guess on windows of 131,072."""
        payload = {"data": [{"id": "llama-3.3-70b-versatile", "context_window": 131072}]}
        assert parse_models_payload(payload)[0].context_window == 131072

    def test_a_top_level_window_still_wins(self) -> None:
        payload = {"data": [{"id": "m", "max_model_len": 262144, "meta": {"n_ctx": 4096}}]}
        assert parse_models_payload(payload)[0].context_window == 262144

    def test_parse_handles_both_shapes(self) -> None:
        openai = parse_models_payload({"data": [{"id": "m", "max_model_len": 8192}]})
        ollama = parse_models_payload({"models": [{"name": "n"}]})
        assert openai[0].context_window == 8192
        assert ollama[0].id == "n"


class TestTokenCounting:
    async def test_exact_count_from_tokenize(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            assert request.url.path == "/tokenize"
            return httpx.Response(200, json={"count": 9, "max_model_len": 262144})

        endpoint = make_endpoint(handler)
        assert await endpoint.count_tokens("def hello():", "m") == 9
        await endpoint.aclose()

    async def test_returns_none_when_unsupported_rather_than_guessing(self) -> None:
        """None is meaningfully different from an estimate; callers must be able to tell."""

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(404)

        endpoint = make_endpoint(handler)
        assert await endpoint.count_tokens("x", "m") is None
        await endpoint.aclose()

    async def test_derives_count_from_token_list_when_count_absent(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"tokens": [1, 2, 3]})

        endpoint = make_endpoint(handler)
        assert await endpoint.count_tokens("x", "m") == 3
        await endpoint.aclose()


class TestNonStreaming:
    async def test_tool_calls_decode_the_same_as_streaming(self) -> None:
        """Both paths must share one tool-call decoder, or they will drift."""

        def handler(request: httpx.Request) -> httpx.Response:
            assert json.loads(request.content)["stream"] is False
            return httpx.Response(
                200,
                json={
                    "model": "qwen",
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
                    "choices": [
                        {
                            "index": 0,
                            "finish_reason": "tool_calls",
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "call-a",
                                        "type": "function",
                                        "function": {
                                            "name": "read_file",
                                            "arguments": '{"path": "/etc/hostname"}',
                                        },
                                    }
                                ],
                            },
                        }
                    ],
                },
            )

        endpoint = make_endpoint(handler)
        completion = await endpoint.complete_nonstreaming(ChatRequest(model="m", messages=[]))
        await endpoint.aclose()

        assert completion.tool_calls[0].arguments == {"path": "/etc/hostname"}
        assert completion.usage is not None
        assert completion.usage.total_tokens == 15


class TestTheTemplateBlockStaysLocal:
    """`chat_template_kwargs` is a vLLM/llama.cpp Jinja variable, not an API field. It went
    as-is to every OpenAI-style host, where a strict API refuses an unknown field."""

    @staticmethod
    async def sent_body(url: str) -> dict:  # type: ignore[type-arg]
        seen: list[dict] = []  # type: ignore[type-arg]

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(json.loads(request.content))
            return httpx.Response(
                200, json={"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]}
            )

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=5.0)
        endpoint = Endpoint("e", url, client=client)
        request = ChatRequest(
            model="m", messages=[], extra={"chat_template_kwargs": {"enable_thinking": False}, "seed": 7}
        )
        await endpoint.complete_nonstreaming(request)
        await endpoint.aclose()
        return seen[0]

    @pytest.mark.parametrize("url", ["https://api.groq.com/openai", "https://api.openai.com"])
    async def test_a_hosted_endpoint_does_not_get_it(self, url: str) -> None:
        body = await self.sent_body(url)
        assert "chat_template_kwargs" not in body
        assert body["seed"] == 7, "everything else in extra still goes"

    @pytest.mark.parametrize("url", ["http://127.0.0.1:8000", "http://192.0.2.24:8000", "http://gpubox:8000"])
    async def test_a_local_server_still_does(self, url: str) -> None:
        body = await self.sent_body(url)
        assert body["chat_template_kwargs"] == {"enable_thinking": False}


class TestHealth:
    async def test_any_answer_below_500_counts_as_up(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(404)

        endpoint = make_endpoint(handler)
        assert await endpoint.health() is True
        await endpoint.aclose()

    async def test_unreachable_is_down(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("refused")

        endpoint = make_endpoint(handler)
        assert await endpoint.health() is False
        await endpoint.aclose()


class TestServerDetection:
    """`owned_by` is the server naming itself, and it is already in the payload we parse.

    Collapsing everything that is not Ollama into "openai-compatible" loses the one
    distinction that changes how the payload should be read -- llama.cpp reports its
    context window somewhere else entirely.
    """

    def test_llama_cpp_names_itself(self) -> None:
        from ramp.provider.discovery import _guess_server

        payload = json.loads((FIXTURES / "llamacpp_models.json").read_text())
        assert _guess_server(parse_models_payload(payload)) == "llama.cpp"

    def test_vllm_still_names_itself(self) -> None:
        from ramp.provider.discovery import _guess_server

        payload = json.loads((FIXTURES / "models_response.json").read_text())
        assert _guess_server(parse_models_payload(payload)) == "vllm"

    def test_an_unnamed_server_with_a_window_is_openai_compatible(self) -> None:
        from ramp.provider.discovery import _guess_server

        payload = {"data": [{"id": "m", "max_model_len": 8192}]}
        assert _guess_server(parse_models_payload(payload)) == "openai-compatible"


class TestAnErrorSaysWhatToDoNext:
    """The first three errors a newcomer meets reached them bare: `[network] (lan) All
    connection attempts failed`, with no address and no hint that nothing was listening."""

    @staticmethod
    async def error_from(handler: object, url: str = "http://gpubox:8000") -> LLMError:
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))  # type: ignore[arg-type]
        endpoint = Endpoint("lan", url, client=client)
        try:
            with pytest.raises(LLMError) as raised:
                await endpoint.complete_nonstreaming(ChatRequest(model="qwen", messages=[]))
        finally:
            await endpoint.aclose()
        return raised.value

    async def test_nothing_listening_names_the_address(self) -> None:
        def refuse(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("All connection attempts failed", request=request)

        message = str(await self.error_from(refuse))
        assert "http://gpubox:8000" in message and "is the model server running" in message

    async def test_a_401_names_the_key_setting(self) -> None:
        message = str(await self.error_from(lambda r: httpx.Response(401, json={"error": "bad key"})))
        assert "--key-env" in message and "'lan'" in message

    async def test_a_404_says_the_model_may_not_be_served(self) -> None:
        message = str(await self.error_from(lambda r: httpx.Response(404, json={"error": {"message": "The model `qwen` does not exist."}})))
        assert "may not serve 'qwen'" in message and "waive models --all" in message

    async def test_the_stream_path_explains_too(self) -> None:
        def refuse(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("All connection attempts failed", request=request)

        client = httpx.AsyncClient(transport=httpx.MockTransport(refuse))
        endpoint = Endpoint("lan", "http://gpubox:8000", client=client)
        with pytest.raises(LLMError) as raised:
            async for _ in endpoint.stream_chat(ChatRequest(model="qwen", messages=[])):
                pass
        await endpoint.aclose()
        assert "is the model server running" in str(raised.value)
