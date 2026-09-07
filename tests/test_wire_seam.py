"""The wire seam: `Endpoint` is transport, a `Wire` is dialect.

Proven with a dialect that shares nothing with OpenAI -- its own URL, its own header,
a per-request signature over the body, and a line format that is not SSE -- fed
through `httpx.MockTransport` into the real `Endpoint`. If the transport still reached
for any OpenAI assumption, this wire could not complete a turn.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import AsyncIterator, Sequence
from typing import Any

import httpx
import pytest

from ramp.provider.endpoint import Endpoint
from ramp.provider.request import ChatRequest, ModelInfo
from ramp.provider.stream import Completion, CompletionDone, StreamEvent, TextDelta, Usage
from ramp.provider.wire import WIRES, wire_for
from ramp.provider.wire.base import Auth, encode_body


class TeletypeWire:
    """Newline-delimited words, `END <n>` closes with the token count."""

    name = "teletype"
    counts_tokens = False

    def chat_url(self, base: str, model: str, *, stream: bool) -> str:
        return f"{base}/tty/{model}/{'stream' if stream else 'once'}"

    def models_urls(self, base: str) -> Sequence[str]:
        return (f"{base}/tty/list",)

    def headers(self, auth: Auth) -> dict[str, str]:
        return {"X-Tty-Key": auth.api_key or "", "X-Region": auth.region or ""}

    def sign(
        self, method: str, url: str, headers: dict[str, str], body: bytes, auth: Auth
    ) -> dict[str, str]:
        return {"X-Body-Sha": hashlib.sha256(body).hexdigest()}

    def payload(self, request: ChatRequest, *, stream: bool) -> dict[str, Any]:
        return {"say": request.messages[-1]["content"], "cap": request.max_tokens}

    async def events(self, response: httpx.Response) -> AsyncIterator[StreamEvent]:
        words: list[str] = []
        async for line in response.aiter_lines():
            if line.startswith("END "):
                usage = Usage(completion_tokens=int(line[4:]))
                yield CompletionDone(
                    Completion(text=" ".join(words), finish_reason="stop", usage=usage)
                )
                return
            if line:
                words.append(line)
                yield TextDelta(line)

    def completion(self, payload: dict[str, Any]) -> Completion:
        return Completion(text=payload["text"], finish_reason="stop")

    def parse_models(self, payload: Any) -> list[ModelInfo]:
        return [ModelInfo(id=name, context_window=payload["window"]) for name in payload["names"]]

    def count_request(self, base: str, model: str, text: str) -> tuple[str, dict[str, Any]]:
        raise AssertionError("counts_tokens is False; never asked")

    def parse_count(self, payload: Any) -> int | None:
        return None


def _endpoint(handler, **kwargs) -> Endpoint:  # type: ignore[no-untyped-def]
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return Endpoint(
        "tty",
        "http://tty.invalid",
        client=client,
        wire=TeletypeWire(),
        auth=Auth(api_key="k-1", region="moon"),
        **kwargs,
    )


class TestSeam:
    async def test_a_foreign_dialect_completes_a_turn_through_the_real_transport(self) -> None:
        seen: dict[str, Any] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["url"] = str(request.url)
            seen["headers"] = dict(request.headers)
            seen["body"] = request.content
            return httpx.Response(200, content=b"hello\nworld\nEND 2\n")

        endpoint = _endpoint(handler)
        events = [e async for e in endpoint.stream_chat(_request())]

        assert seen["url"] == "http://tty.invalid/tty/m1/stream"
        assert json.loads(seen["body"]) == {"say": "hi", "cap": 7}
        # The wire's own headers reached the request, and the signature was computed
        # over exactly the bytes that were sent.
        assert seen["headers"]["x-tty-key"] == "k-1"
        assert seen["headers"]["x-region"] == "moon"
        assert seen["headers"]["x-body-sha"] == hashlib.sha256(seen["body"]).hexdigest()
        assert "authorization" not in seen["headers"]

        assert [e.text for e in events if isinstance(e, TextDelta)] == ["hello", "world"]
        done = events[-1]
        assert isinstance(done, CompletionDone)
        assert done.completion.text == "hello world"
        assert done.completion.usage is not None
        assert done.completion.usage.completion_tokens == 2

    async def test_non_streaming_goes_through_the_wire_too(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            assert request.url.path == "/tty/m1/once"
            return httpx.Response(200, json={"text": "all at once"})

        endpoint = _endpoint(handler, streaming=False)
        events = [e async for e in endpoint.stream_chat(_request())]
        assert [type(e).__name__ for e in events] == ["TextDelta", "CompletionDone"]
        assert events[0].text == "all at once"

    async def test_listing_uses_the_wire_url_and_parser(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            assert request.url.path == "/tty/list"
            assert request.headers["x-tty-key"] == "k-1"
            return httpx.Response(200, json={"names": ["m1", "m2"], "window": 4096})

        models = await _endpoint(handler).list_models()
        assert [(m.id, m.context_window) for m in models] == [("m1", 4096), ("m2", 4096)]

    async def test_a_wire_without_a_count_endpoint_is_never_asked(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise AssertionError(f"unexpected request to {request.url}")

        assert await _endpoint(handler).count_tokens("some text", "m1") is None

    async def test_a_decoder_exception_is_a_classified_error(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=b"END not-a-number\n")

        from ramp.error.types import LLMError, LLMErrorKind

        with pytest.raises(LLMError) as info:
            async for _ in _endpoint(handler).stream_chat(_request()):
                pass
        assert info.value.kind is LLMErrorKind.MALFORMED_RESPONSE

    async def test_a_non_200_is_classified_before_the_decoder_runs(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(401, content=b"who are you")

        from ramp.error.types import LLMError, LLMErrorKind

        with pytest.raises(LLMError) as info:
            async for _ in _endpoint(handler).stream_chat(_request()):
                pass
        assert info.value.kind is LLMErrorKind.AUTH


class TestRegistry:
    def test_the_default_wire_is_openai_and_unknown_names_are_refused(self) -> None:
        assert Endpoint("x", "http://x.invalid").wire is WIRES["openai"]
        assert wire_for("openai").name == "openai"
        with pytest.raises(ValueError, match="unknown provider api"):
            wire_for("telegraph")

    def test_the_body_is_serialised_once_and_compactly(self) -> None:
        # A signature is computed over these bytes; a second serialisation with
        # different separators would sign something that is not sent.
        assert encode_body({"a": [1, 2], "é": "ü"}) == '{"a":[1,2],"é":"ü"}'.encode()

    def test_the_config_api_field_selects_the_wire(self) -> None:
        from ramp.config.schema import ProviderConfig

        assert ProviderConfig(name="p", url="http://p.invalid").api == "openai"
        assert ProviderConfig(name="p", url="http://p.invalid", api="anthropic").api == "anthropic"
        with pytest.raises(ValueError):
            ProviderConfig(name="p", url="http://p.invalid", api="telegraph")


def _request() -> ChatRequest:
    return ChatRequest(model="m1", messages=[{"role": "user", "content": "hi"}], max_tokens=7)
