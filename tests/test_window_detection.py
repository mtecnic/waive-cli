"""A window the server states replaces a guessed one -- at resolve, and mid-turn.

A box on this network changed what it serves while the config still named the old
model. The new server (tensorfold, serving deepseek-v4.1-flash) lists no window, the
configured model was not in the listing, and the window probe ran only for listed
models -- so the role fell to the 8,192-token fallback and compacted constantly against
a server whose window is 1,048,576. It states that number twice for free: `/tokenize`
returns `max_model_len`, and an oversized request is refused naming it.

The rule throughout: only a number the server states may replace a guess, and it still
goes through `_ceiling`. A listed window is never overridden.
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx

from ramp.config.schema import AgentConfig, Config, ProviderConfig
from ramp.error.classifier import is_context_overflow, stated_prompt, stated_window
from ramp.error.types import LLMError, LLMErrorKind
from ramp.provider.cache import DiscoveryResult
from ramp.provider.discovery import _guess_server, measure_kv_pool
from ramp.provider.endpoint import Endpoint
from ramp.provider.registry import FALLBACK_CONTEXT_WINDOW, UNMEASURED_CAP, ProviderRegistry
from ramp.provider.request import ChatRequest, ModelInfo
from ramp.provider.wire.openai import OpenAIWire
from ramp.session import events as ev
from tests.scripted import ScriptedProvider, run_turn

# --- recorded from 192.0.2.23:8000 (tensorfold), 2026-11-30 ---------------------------

#: `/v1/models`: a model and an owner, no window.
TENSORFOLD_MODELS = {
    "object": "list",
    "data": [{"id": "deepseek-v4.1-flash", "object": "model", "created": 1796004898,
              "owned_by": "tensorfold"}],
}
#: `POST /tokenize` with `{"prompt": "hi"}`.
TENSORFOLD_TOKENIZE = {"count": 1, "max_model_len": 1048576, "tokens": [6366]}
#: HTTP 400 for a 31-token prompt asking 10,000,000 reply tokens. Refused at validation,
#: so it never touched the shared pool.
TENSORFOLD_REFUSAL = (
    '{"error": {"message": "This server\'s maximum context length is 1048576 tokens, but '
    "the rendered prompt has 31 tokens and requests 10000000 reply tokens, which exceeds "
    "the context window. Reduce the prompt to at most 0 prompt tokens or request at most "
    '1048545 reply tokens, including chat template and thinking tokens.", "type": '
    '"invalid_request_error", "param": "messages", "code": "context_length_exceeded"}}'
)


class Box:
    """A scripted tensorfold server that records which paths were asked."""

    def __init__(self, *, tokenize: httpx.Response | None = None,
                 chat: httpx.Response | None = None) -> None:
        self.paths: list[str] = []
        self.tokenize = tokenize or httpx.Response(200, json=TENSORFOLD_TOKENIZE)
        self.chat = chat or httpx.Response(400, text=TENSORFOLD_REFUSAL)

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.paths.append(request.url.path)
        if request.url.path == "/v1/models":
            return httpx.Response(200, json=TENSORFOLD_MODELS)
        if request.url.path == "/tokenize":
            return self.tokenize
        return self.chat

    def endpoint(self) -> Endpoint:
        return Endpoint(name="lan23", url="http://192.0.2.23:8000",
                        client=httpx.AsyncClient(transport=httpx.MockTransport(self.handler)))


def registry(tmp_path: Path, box: Box, *, server: str | None = "tensorfold",
             window: int | None = None) -> ProviderRegistry:
    config = Config(
        providers=[ProviderConfig(name="lan23", url="http://192.0.2.23:8000")],
        agent=AgentConfig(max_subagents=3),
    )
    reg = ProviderRegistry(config, tmp_path / "cache")
    reg._endpoints["lan23"]._client = box.endpoint()._client
    reg._discovered["lan23"] = DiscoveryResult(
        address="http://192.0.2.23:8000", healthy=True, server=server,
        models=[ModelInfo(id="deepseek-v4.1-flash", context_window=window,
                          owned_by="tensorfold")],
    )
    return reg


class TestTheServerStatesItsWindow:
    def test_tokenize_carries_the_window(self) -> None:
        wire = OpenAIWire()
        assert wire.parse_window(TENSORFOLD_TOKENIZE) == 1048576
        assert wire.parse_count(TENSORFOLD_TOKENIZE) == 1
        # llama.cpp's `/tokenize` has only the token list: no window, no guess.
        assert wire.parse_window({"tokens": [1, 2, 3]}) is None

    def test_the_refusal_states_window_and_prompt(self) -> None:
        message = json.loads(TENSORFOLD_REFUSAL)["error"]["message"]
        assert is_context_overflow(message)
        assert stated_window(message) == 1048576
        assert stated_prompt(message) == 31

    async def test_counting_tokens_remembers_the_window(self) -> None:
        ep = Box().endpoint()
        assert ep.known_window("deepseek-v4.1-flash") is None
        assert await ep.count_tokens("hi", "deepseek-v4.1-flash") == 1
        assert ep.known_window("deepseek-v4.1-flash") == 1048576

    async def test_an_overflow_refusal_remembers_the_window(self) -> None:
        ep = Box().endpoint()
        request = ChatRequest(model="deepseek-v4.1-flash",
                              messages=[{"role": "user", "content": "hi"}])
        try:
            await ep.complete(request)
        except LLMError as exc:
            assert exc.kind is LLMErrorKind.CONTEXT_OVERFLOW
        else:
            raise AssertionError("the refusal did not raise")
        assert ep.known_window("deepseek-v4.1-flash") == 1048576

    async def test_discovery_asks_once_and_prefers_tokenize(self) -> None:
        box = Box()
        ep = box.endpoint()
        assert await ep.discover_window("deepseek-v4.1-flash") == 1048576
        assert await ep.discover_window("deepseek-v4.1-flash") == 1048576
        assert box.paths == ["/tokenize"], "the chat probe ran though /tokenize answered"

    async def test_without_tokenize_the_probe_states_it(self) -> None:
        box = Box(tokenize=httpx.Response(404))
        assert await box.endpoint().discover_window("deepseek-v4.1-flash") == 1048576
        assert box.paths == ["/tokenize", "/v1/chat/completions"]

    async def test_a_server_that_states_nothing_is_asked_once(self) -> None:
        box = Box(tokenize=httpx.Response(404),
                  chat=httpx.Response(200, text="data: [DONE]\n\n"))
        ep = box.endpoint()
        assert await ep.discover_window("m") is None
        assert await ep.discover_window("m") is None
        assert len(box.paths) == 2


class TestResolve:
    async def test_an_unlisted_model_gets_the_stated_window_not_the_fallback(
        self, tmp_path: Path
    ) -> None:
        """The field case: the config names the model the box used to serve."""
        reg = registry(tmp_path, Box(), server=None)
        resolved = await reg.resolve("lan23/Qwen3.8-Flash-Next-NVFP4")
        assert resolved.context_window_measured
        assert resolved.advertised_window == 1048576
        # An unknown server's pool is unknown: still capped, but no longer 8,192.
        assert resolved.context_window == UNMEASURED_CAP > FALLBACK_CONTEXT_WINDOW

    async def test_tensorfold_divides_its_window_among_waives_requests(
        self, tmp_path: Path
    ) -> None:
        # One provider, no role tree: main, the summariser and 3 subagents land here.
        resolved = await registry(tmp_path, Box()).resolve("lan23/deepseek-v4.1-flash")
        assert resolved.context_window == 1048576 // 5
        assert "tensorfold's KV pool is its 1,048,576-token window" in resolved.window_basis

    async def test_a_listed_window_is_never_overridden(self, tmp_path: Path) -> None:
        box = Box()
        reg = registry(tmp_path, box, server=None, window=32768)
        resolved = await reg.resolve("lan23/deepseek-v4.1-flash")
        assert resolved.advertised_window == 32768
        assert box.paths == [], "a listed window should need no request"


class TestTensorfoldIsRecognised:
    def test_by_its_owner(self) -> None:
        models = [ModelInfo(id="deepseek-v4.1-flash", owned_by="tensorfold")]
        assert _guess_server(models) == "tensorfold"

    async def test_its_pool_needs_no_request(self) -> None:
        box = Box()
        reading = await measure_kv_pool(box.endpoint()._client, "http://box", "tensorfold")
        assert reading.tokens is None and box.paths == []


class LateTokenize(ScriptedProvider):
    """A listing with no window and a `/tokenize` that fails once, then states it --
    so the turn begins on the guess and learns the real window while it runs."""

    def __init__(self) -> None:
        super().__init__()
        self.tokenize_calls = 0

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/tokenize":
            self.tokenize_calls += 1
            if self.tokenize_calls == 1:
                return httpx.Response(500)
            return httpx.Response(200, json={"count": 100, "max_model_len": 1048576})
        return super().handler(request)


async def test_a_turn_that_began_on_a_guess_switches_to_the_stated_window(harness) -> None:  # type: ignore[no-untyped-def]
    store, build, _ = harness
    provider = LateTokenize()
    loop = build(provider)
    loop.providers._discovered["test"].models[0].context_window = None
    # The probe has nothing to say here either, so resolve falls back to the guess.
    loop.providers._endpoints["test"]._window_asked.add("test")

    events = await run_turn(store, loop, "hello")

    done = next(e for e in events if isinstance(e, ev.TurnComplete))
    assert done.context_window == UNMEASURED_CAP, "the turn kept the 8,192 guess"
    statuses = [e.text for e in events if isinstance(e, ev.StatusEvent)]
    assert any("the server states its window" in s for s in statuses)
