"""Live tests against a real LLM endpoint.

Run with:  uv run pytest -m live

These are the tests the previous implementation of this project never had. It was
driven exclusively by a mock that returned one canned tool call, so every code path
the mock did not touch was either dead or wrong and nothing could reveal which.

Skipped automatically when no endpoint is reachable, so the default suite stays
hermetic and fast.
"""

from __future__ import annotations

import os

import httpx
import pytest

from ramp.provider.endpoint import ChatRequest, Endpoint

pytestmark = pytest.mark.live

LIVE_URL = os.environ.get("RAMP_TEST_ENDPOINT", "http://192.168.86.24:8000")

READ_TOOL = {
    "type": "function",
    "function": {
        "name": "read_file",
        "description": "Read a text file from disk",
        "parameters": {
            "type": "object",
            "properties": {"path": {"type": "string", "description": "File path"}},
            "required": ["path"],
        },
    },
}
LIST_TOOL = {
    "type": "function",
    "function": {
        "name": "list_dir",
        "description": "List the contents of a directory",
        "parameters": {
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
        },
    },
}


def _reachable() -> bool:
    try:
        return httpx.get(f"{LIVE_URL}/v1/models", timeout=3.0).status_code == 200
    except httpx.HTTPError:
        return False


pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(not _reachable(), reason=f"no live endpoint at {LIVE_URL}"),
]


@pytest.fixture
async def endpoint():  # type: ignore[no-untyped-def]
    ep = Endpoint("live", LIVE_URL, timeout=180.0)
    yield ep
    await ep.aclose()


@pytest.fixture
async def model(endpoint: Endpoint) -> str:
    models = await endpoint.list_models()
    assert models, "endpoint reported no models"
    return models[0].id


class TestLiveDiscovery:
    async def test_lists_models_with_a_real_context_window(self, endpoint: Endpoint) -> None:
        models = await endpoint.list_models()
        assert models
        assert models[0].context_window and models[0].context_window > 4096

    async def test_health(self, endpoint: Endpoint) -> None:
        assert await endpoint.health() is True

    async def test_exact_token_count(self, endpoint: Endpoint, model: str) -> None:
        count = await endpoint.count_tokens("def hello():\n    return 42", model)
        assert count is not None and count > 0
        # A rough sanity bound; the len//4 heuristic would give ~6.
        assert 5 <= count <= 20


class TestLiveChat:
    async def test_plain_text_turn(self, endpoint: Endpoint, model: str) -> None:
        completion = await endpoint.complete(
            ChatRequest(
                model=model,
                messages=[{"role": "user", "content": "Reply with exactly: pong"}],
                temperature=0,
                max_tokens=200,
            )
        )
        assert "pong" in completion.text.lower()
        assert completion.finish_reason == "stop"
        assert not completion.tool_calls

    async def test_single_tool_call_against_a_real_model(
        self, endpoint: Endpoint, model: str
    ) -> None:
        completion = await endpoint.complete(
            ChatRequest(
                model=model,
                messages=[
                    {"role": "user", "content": "Read the file /etc/hostname. Use your tools."}
                ],
                tools=[READ_TOOL],
                temperature=0,
                max_tokens=500,
            )
        )
        assert completion.finish_reason == "tool_calls"
        assert len(completion.tool_calls) == 1

        call = completion.tool_calls[0]
        assert call.ok, f"live model produced undecodable arguments: {call.error}"
        assert call.name == "read_file"
        assert call.arguments["path"] == "/etc/hostname"

    async def test_parallel_tool_calls_against_a_real_model(
        self, endpoint: Endpoint, model: str
    ) -> None:
        """Proves the index-keyed assembler works on live fragmented deltas."""
        completion = await endpoint.complete(
            ChatRequest(
                model=model,
                messages=[
                    {
                        "role": "user",
                        "content": "Read /etc/hostname and list /tmp. Use both tools.",
                    }
                ],
                tools=[READ_TOOL, LIST_TOOL],
                temperature=0,
                max_tokens=600,
            )
        )
        assert len(completion.tool_calls) == 2, "both parallel calls must survive assembly"
        assert all(c.ok for c in completion.tool_calls)
        assert {c.name for c in completion.tool_calls} == {"read_file", "list_dir"}
        assert len({c.id for c in completion.tool_calls}) == 2

    async def test_tool_result_round_trip(self, endpoint: Endpoint, model: str) -> None:
        """A full two-turn exchange: call -> result -> final answer."""
        first = await endpoint.complete(
            ChatRequest(
                model=model,
                messages=[
                    {"role": "user", "content": "Read /etc/hostname and tell me what it says."}
                ],
                tools=[READ_TOOL],
                temperature=0,
                max_tokens=500,
            )
        )
        call = first.tool_calls[0]

        second = await endpoint.complete(
            ChatRequest(
                model=model,
                messages=[
                    {"role": "user", "content": "Read /etc/hostname and tell me what it says."},
                    {
                        "role": "assistant",
                        "content": first.text or None,
                        "tool_calls": [
                            {
                                "id": call.id,
                                "type": "function",
                                "function": {"name": call.name, "arguments": call.raw_arguments},
                            }
                        ],
                    },
                    {"role": "tool", "tool_call_id": call.id, "content": "ramp-test-box"},
                ],
                tools=[READ_TOOL],
                temperature=0,
                max_tokens=400,
            )
        )
        assert "ramp-test-box" in second.text
        assert second.finish_reason == "stop"

    async def test_usage_is_reported(self, endpoint: Endpoint, model: str) -> None:
        completion = await endpoint.complete(
            ChatRequest(
                model=model,
                messages=[{"role": "user", "content": "hi"}],
                temperature=0,
                max_tokens=50,
            )
        )
        assert completion.usage is not None, "stream_options include_usage should be honoured"
        assert completion.usage.prompt_tokens > 0

    async def test_streaming_deltas_arrive_incrementally(
        self, endpoint: Endpoint, model: str
    ) -> None:
        from ramp.provider.stream import CompletionDone, ReasoningDelta, TextDelta

        deltas = 0
        final = None
        async for event in endpoint.stream_chat(
            ChatRequest(
                model=model,
                messages=[{"role": "user", "content": "Count from 1 to 10, one per line."}],
                temperature=0,
                max_tokens=300,
            )
        ):
            if isinstance(event, (TextDelta, ReasoningDelta)):
                deltas += 1
            elif isinstance(event, CompletionDone):
                final = event.completion

        assert deltas > 3, "output should stream in pieces, not arrive as one blob"
        assert final is not None
