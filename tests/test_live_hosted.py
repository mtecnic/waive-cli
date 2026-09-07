"""Opt-in live checks of the native wires against the real hosted APIs.

Each needs a credential in the environment and is skipped without one, so the default
suite never touches the network and a missing key is a skip, not a failure:

    RAMP_TEST_ANTHROPIC_KEY=sk-ant-...   uv run pytest -m live tests/test_live_hosted.py
    RAMP_TEST_GEMINI_KEY=AIza...
    RAMP_TEST_BEDROCK_MODEL=us.amazon.nova-micro-v1:0  (plus the AWS credential chain)

Each turn asks for a tool call and checks the id round-trips, since that is the part
a recording cannot prove: the API has to accept what ramp sends back.
"""

from __future__ import annotations

import os

import pytest

from ramp.config.schema import Config, ProviderConfig
from ramp.provider.endpoint import Endpoint
from ramp.provider.registry import ProviderRegistry
from ramp.provider.request import ChatRequest

pytestmark = pytest.mark.live

TOOL = {
    "type": "function",
    "function": {
        "name": "get_weather",
        "description": "Get current weather for a city.",
        "parameters": {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]},
    },
}


def _endpoint(name: str, url: str, api: str, **kwargs: object) -> Endpoint:
    config = Config(providers=[ProviderConfig(name=name, url=url, api=api, **kwargs)])  # type: ignore[arg-type]
    endpoint = ProviderRegistry(config, os.path.join(os.environ.get("TMPDIR", "/tmp"), "ramp-live-cache")).get(name)  # type: ignore[arg-type]
    assert endpoint is not None
    return endpoint


async def _tool_loop(endpoint: Endpoint, model: str) -> None:
    first = await endpoint.complete(
        ChatRequest(
            model=model,
            messages=[
                {"role": "system", "content": "Call tools exactly as requested."},
                {"role": "user", "content": "Call get_weather with city exactly Paris."},
            ],
            tools=[TOOL],
            max_tokens=200,
            extra={"chat_template_kwargs": {"enable_thinking": False}},
        )
    )
    assert first.tool_calls, first
    call = first.tool_calls[0]
    assert call.ok and call.arguments.get("city") == "Paris"

    second = await endpoint.complete(
        ChatRequest(
            model=model,
            messages=[
                {"role": "system", "content": "Use the tool result to answer in one short sentence."},
                {"role": "user", "content": "What is the weather in Paris?"},
                {
                    "role": "assistant",
                    "content": first.text or None,
                    "tool_calls": [{"id": call.id, "type": "function", "function": {"name": call.name, "arguments": call.raw_arguments}}],
                    "provider_state": first.provider_state,
                },
                {"role": "tool", "tool_call_id": call.id, "content": '{"temperature": 22, "condition": "sunny"}'},
            ],
            tools=[TOOL],
            max_tokens=200,
            extra={"chat_template_kwargs": {"enable_thinking": False}},
        )
    )
    assert second.finish_reason == "stop"
    assert "22" in second.text or "sunny" in second.text.lower()
    await endpoint.aclose()


@pytest.mark.skipif(not os.environ.get("RAMP_TEST_ANTHROPIC_KEY"), reason="RAMP_TEST_ANTHROPIC_KEY unset")
async def test_anthropic_drives_a_tool_loop() -> None:
    endpoint = _endpoint("anthropic", "https://api.anthropic.com", "anthropic", api_key=os.environ["RAMP_TEST_ANTHROPIC_KEY"])
    models = await endpoint.list_models()
    assert any(m.id.startswith("claude") for m in models)
    await _tool_loop(endpoint, os.environ.get("RAMP_TEST_ANTHROPIC_MODEL", "claude-haiku-4-5-20251001"))


@pytest.mark.skipif(not os.environ.get("RAMP_TEST_GEMINI_KEY"), reason="RAMP_TEST_GEMINI_KEY unset")
async def test_gemini_drives_a_tool_loop() -> None:
    endpoint = _endpoint("gemini", "https://generativelanguage.googleapis.com", "gemini", api_key=os.environ["RAMP_TEST_GEMINI_KEY"])
    models = await endpoint.list_models()
    assert any(m.id.startswith("gemini") and m.context_window for m in models)
    await _tool_loop(endpoint, os.environ.get("RAMP_TEST_GEMINI_MODEL", "gemini-2.5-flash"))


@pytest.mark.skipif(not os.environ.get("RAMP_TEST_BEDROCK_MODEL"), reason="RAMP_TEST_BEDROCK_MODEL unset")
async def test_bedrock_drives_a_tool_loop() -> None:
    region = os.environ.get("AWS_REGION", "us-east-1")
    endpoint = _endpoint("bedrock", f"https://bedrock-runtime.{region}.amazonaws.com", "bedrock", region=region)
    models = await endpoint.list_models()
    assert models
    await _tool_loop(endpoint, os.environ["RAMP_TEST_BEDROCK_MODEL"])
