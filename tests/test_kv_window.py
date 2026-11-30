"""The window ramp spends on a local box is measured, not assumed.

It was a flat 65,536 for every local box. On one whose KV cache holds 2,129,742
tokens -- eight full 262,144-token requests at once -- that spent a quarter of the
window and summarised a long turn every four minutes. On a small GPU the same flat
number could be too much. vLLM and llama.cpp both report the real pool; ramp reads it
and divides it among its own requests that can land on the box at once.
"""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from ramp.config.schema import AgentConfig, Config, ModelConfig, ProviderConfig
from ramp.provider.cache import DiscoveryResult
from ramp.provider.discovery import measure_kv_pool
from ramp.provider.registry import UNMEASURED_CAP, ProviderRegistry
from ramp.provider.request import ModelInfo

#: Recorded from a vLLM 0.28 box's /metrics (one line, trimmed of unrelated labels).
VLLM_METRICS = (
    "# HELP vllm:cache_config_info Information of the LLMEngine CacheConfig\n"
    'vllm:cache_config_info{block_size="1600",cache_dtype="auto",enable_prefix_caching="True",'
    'engine="0",gpu_memory_utilization="0.8",kv_cache_max_concurrency="8.124324324324323",'
    'kv_cache_size_tokens="2129742",num_gpu_blocks="1331"} 1.0\n'
    'vllm:num_requests_running{engine="0",model_name="m"} 1.0\n'
)


def client(routes: dict[str, httpx.Response]) -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        return routes.get(request.url.path, httpx.Response(404))

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


class TestReadingThePool:
    async def test_vllm_reports_its_cache_in_tokens(self) -> None:
        c = client({"/metrics": httpx.Response(200, text=VLLM_METRICS)})
        assert (await measure_kv_pool(c, "http://box", "vllm"))[:2] == (2129742, True)

    async def test_a_vllm_with_metrics_off_says_nothing(self) -> None:
        """vLLM 0.27 boxes on this network expose only tool-parser counters."""
        c = client({"/metrics": httpx.Response(200, text="vllm:tool_call_parser_invocations_total 3\n")})
        assert (await measure_kv_pool(c, "http://box", "vllm"))[:2] == (None, True)

    async def test_llama_cpp_slots_that_each_see_the_whole_context_share_it(self) -> None:
        props = {"total_slots": 4, "default_generation_settings": {"n_ctx": 261888}}
        slots = [{"id": i, "n_ctx": 261888} for i in range(4)]
        c = client({"/props": httpx.Response(200, json=props), "/slots": httpx.Response(200, json=slots)})
        assert (await measure_kv_pool(c, "http://box", "llama.cpp"))[:2] == (261888, True)

    async def test_llama_cpp_split_slots_each_have_their_own(self) -> None:
        props = {"total_slots": 4, "default_generation_settings": {"n_ctx": 131072}}
        slots = [{"id": i, "n_ctx": 32768} for i in range(4)]
        c = client({"/props": httpx.Response(200, json=props), "/slots": httpx.Response(200, json=slots)})
        assert (await measure_kv_pool(c, "http://box", "llama.cpp"))[:2] == (32768, False)

    async def test_without_slots_only_one_slot_is_unambiguous(self) -> None:
        one = {"total_slots": 1, "default_generation_settings": {"n_ctx": 65536}}
        four = {"total_slots": 4, "default_generation_settings": {"n_ctx": 65536}}
        assert (await measure_kv_pool(client({"/props": httpx.Response(200, json=one)}), "http://b", "llama.cpp"))[:2] == (65536, True)
        assert (await measure_kv_pool(client({"/props": httpx.Response(200, json=four)}), "http://b", "llama.cpp"))[:2] == (None, True)

    async def test_an_unknown_server_or_a_broken_one_never_raises(self) -> None:
        c = client({"/props": httpx.Response(200, text="<html>")})
        assert (await measure_kv_pool(c, "http://box", "llama.cpp"))[:2] == (None, True)
        assert (await measure_kv_pool(client({}), "http://box", None))[:2] == (None, True)


def registry(tmp_path: Path, *, url: str = "http://gpubox:8000", pool: int | None = None,
             shared: bool = True, advertised: int = 262144, server: str | None = None,
             note: str = "", **model: object) -> ProviderRegistry:
    config = Config(
        providers=[ProviderConfig(name="lan", url=url)],
        model=ModelConfig(**model),  # type: ignore[arg-type]
        agent=AgentConfig(max_subagents=3),
    )
    reg = ProviderRegistry(config, tmp_path / "cache")
    reg._discovered["lan"] = DiscoveryResult(
        address=url, healthy=True, models=[ModelInfo(id="m", context_window=advertised)],
        kv_pool_tokens=pool, kv_pool_shared=shared, server=server, kv_pool_note=note,
    )
    return reg


class TestTheWindow:
    async def test_a_big_cache_gets_the_whole_advertised_window(self, tmp_path: Path) -> None:
        resolved = await registry(tmp_path, pool=2129742).resolve("lan/m")
        assert resolved.context_window == 262144 and resolved.window_basis == ""

    async def test_a_small_cache_is_shared_among_ramps_own_requests(self, tmp_path: Path) -> None:
        # One provider and no role tree: main, the summariser and 3 subagents all land here.
        resolved = await registry(tmp_path, pool=200_000).resolve("lan/m")
        assert resolved.context_window == 200_000 // 5
        assert "200,000" in resolved.window_basis and "5 of Waive's requests" in resolved.window_basis

    async def test_split_slots_are_not_divided(self, tmp_path: Path) -> None:
        resolved = await registry(tmp_path, pool=32768, shared=False, advertised=131072).resolve("lan/m")
        assert resolved.context_window == 32768

    async def test_an_unmeasured_box_keeps_the_old_cap_and_says_why(self, tmp_path: Path) -> None:
        resolved = await registry(tmp_path, pool=None).resolve("lan/m")
        assert resolved.context_window == UNMEASURED_CAP
        assert "does not report its KV cache" in resolved.window_basis

    async def test_an_explicit_cap_still_wins(self, tmp_path: Path) -> None:
        resolved = await registry(tmp_path, pool=2129742, context_window_cap=65536).resolve("lan/m")
        assert resolved.context_window == 65536 and "context_window_cap" in resolved.window_basis
        uncapped = await registry(tmp_path, pool=None, context_window_cap=0).resolve("lan/m")
        assert uncapped.context_window == 262144

    async def test_a_hosted_endpoint_is_never_capped(self, tmp_path: Path) -> None:
        resolved = await registry(tmp_path, url="https://api.example.com", pool=None).resolve("lan/m")
        assert resolved.context_window == 262144

    async def test_a_per_provider_window_overrides_everything(self, tmp_path: Path) -> None:
        reg = registry(tmp_path, pool=2129742)
        reg.config.providers[0].context_window = 98304
        assert (await reg.resolve("lan/m")).context_window == 98304


def test_the_cache_keeps_the_pool_and_reads_old_entries(tmp_path: Path) -> None:
    result = DiscoveryResult(address="http://b", healthy=True, kv_pool_tokens=2129742, kv_pool_shared=True)
    assert DiscoveryResult.from_dict(result.to_dict()).kv_pool_tokens == 2129742  # type: ignore[union-attr]
    old = result.to_dict()
    del old["kv_pool_tokens"], old["kv_pool_shared"]
    restored = DiscoveryResult.from_dict(old)
    assert restored is not None and restored.kv_pool_tokens is None and restored.kv_pool_shared


@pytest.mark.parametrize("pool, expected", [(2129742, False), (100_000, True)])
def test_doctor_says_why_a_window_was_reduced(tmp_path: Path, pool: int, expected: bool) -> None:
    import asyncio

    from ramp.cli import doctor

    resolved = asyncio.run(registry(tmp_path, pool=pool).resolve("lan/m"))
    assert ("KV cache holds" in doctor.check_window(resolved, "main").detail) is expected


class TestMeasuringWithoutTheTokenLabel:
    """Field: a vLLM box whose `max_model_len` is 262,144 was held to 65,536 because its
    `/metrics` did not carry `kv_cache_size_tokens`."""

    OLDER_VLLM = (
        'vllm:cache_config_info{block_size="1600",cache_dtype="auto",engine="0",'
        'gpu_memory_utilization="0.8",num_gpu_blocks="1331"} 1.0\n'
    )

    async def test_blocks_times_block_size_is_the_pool(self) -> None:
        c = client({"/metrics": httpx.Response(200, text=self.OLDER_VLLM)})
        assert (await measure_kv_pool(c, "http://box", "vllm")).tokens == 1331 * 1600

    async def test_an_unreadable_metrics_says_why(self) -> None:
        reading = await measure_kv_pool(client({}), "http://box", "vllm")
        assert reading.tokens is None and "/metrics` returned 404" in reading.note
        bare = await measure_kv_pool(
            client({"/metrics": httpx.Response(200, text="vllm:num_requests_running 0\n")}),
            "http://box", "vllm",
        )
        assert bare.tokens is None and "no vllm:cache_config_info" in bare.note

    async def test_sglang_states_its_pool_when_it_does(self) -> None:
        c = client({"/server_info": httpx.Response(200, json={"max_total_num_tokens": 500_000})})
        assert (await measure_kv_pool(c, "http://box", None)).tokens == 500_000


class TestVllmGuaranteesOneFullRequest:
    """vLLM refuses to start unless its cache holds one `max_model_len` request, so an
    unread pool is still at least the advertised window."""

    async def test_alone_on_the_box_it_gets_the_whole_window(self, tmp_path: Path) -> None:
        reg = registry(tmp_path, pool=None, server="vllm")
        reg.config.providers.append(ProviderConfig(name="other", url="http://elsewhere:8000"))
        reg.config.model.roles = {"main": ["lan/m"], "mechanical": ["other/m"], "subagent": ["other/m"]}
        resolved = await reg.resolve("lan/m")
        assert resolved.context_window == 262144

    async def test_shared_it_is_divided_and_says_so(self, tmp_path: Path) -> None:
        # One provider, no role tree: main, the summariser and 3 subagents.
        resolved = await registry(tmp_path, pool=None, server="vllm").resolve("lan/m")
        assert resolved.context_window == 262144 // 5
        assert "guarantees one 262,144-token request" in resolved.window_basis

    async def test_another_server_names_the_cause(self, tmp_path: Path) -> None:
        resolved = await registry(tmp_path, pool=None, note="`/metrics` returned 404").resolve("lan/m")
        assert resolved.context_window == UNMEASURED_CAP
        assert resolved.window_basis.startswith("`/metrics` returned 404")


class TestOtherServers:
    async def test_tgi_states_its_window_on_info(self, tmp_path: Path) -> None:
        from ramp.provider.discovery import tgi_window

        c = client({"/info": httpx.Response(200, json={"model_id": "m", "max_input_tokens": 30_000,
                                                       "max_total_tokens": 32_768})})
        assert await tgi_window(c, "http://box") == 32_768
        assert await tgi_window(client({}), "http://box") is None


class TestTheWindowProbe:
    """A server whose listing names no window states it when refused an impossible
    reply size -- without generating anything."""

    VLLM_REFUSAL = (
        '{"object":"error","message":"This model\'s maximum context length is 131072 tokens. '
        'However, you requested 10000002 tokens (2 in the messages, 10000000 in the completion)."}'
    )

    @staticmethod
    def endpoint(response: httpx.Response):  # type: ignore[no-untyped-def]
        from ramp.provider.endpoint import Endpoint

        seen: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            import json

            seen.append(json.loads(request.content))
            return response

        ep = Endpoint(name="box", url="http://box", client=httpx.AsyncClient(
            transport=httpx.MockTransport(handler)))
        return ep, seen

    async def test_a_refusal_states_the_window(self) -> None:
        from ramp.provider.endpoint import PROBE_MAX_TOKENS

        ep, seen = self.endpoint(httpx.Response(400, text=self.VLLM_REFUSAL))
        assert await ep.probe_window("m") == 131072
        assert seen[0]["max_tokens"] == PROBE_MAX_TOKENS

    async def test_a_server_that_accepts_says_nothing(self) -> None:
        ep, _ = self.endpoint(httpx.Response(200, text="data: {}\n\n"))
        assert await ep.probe_window("m") is None

    async def test_resolve_probes_once_and_remembers(self, tmp_path: Path) -> None:
        reg = registry(tmp_path, pool=None, advertised=0)
        reg._discovered["lan"].models[0].context_window = None
        ep, seen = self.endpoint(httpx.Response(400, text=self.VLLM_REFUSAL))
        reg._endpoints["lan"]._client = ep._client
        first = await reg.resolve("lan/m")
        second = await reg.resolve("lan/m")
        assert first.advertised_window == second.advertised_window == 131072
        assert first.context_window_measured
        # `/tokenize` is asked first (it states `max_model_len` on vLLM); here it answers
        # with the same refusal, which carries no count, so the chat probe follows.
        probes = [body for body in seen if "max_tokens" in body]
        assert len(probes) == 1, "the probe ran more than once"
