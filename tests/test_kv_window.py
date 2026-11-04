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
        assert await measure_kv_pool(c, "http://box", "vllm") == (2129742, True)

    async def test_a_vllm_with_metrics_off_says_nothing(self) -> None:
        """vLLM 0.27 boxes on this network expose only tool-parser counters."""
        c = client({"/metrics": httpx.Response(200, text="vllm:tool_call_parser_invocations_total 3\n")})
        assert await measure_kv_pool(c, "http://box", "vllm") == (None, True)

    async def test_llama_cpp_slots_that_each_see_the_whole_context_share_it(self) -> None:
        props = {"total_slots": 4, "default_generation_settings": {"n_ctx": 261888}}
        slots = [{"id": i, "n_ctx": 261888} for i in range(4)]
        c = client({"/props": httpx.Response(200, json=props), "/slots": httpx.Response(200, json=slots)})
        assert await measure_kv_pool(c, "http://box", "llama.cpp") == (261888, True)

    async def test_llama_cpp_split_slots_each_have_their_own(self) -> None:
        props = {"total_slots": 4, "default_generation_settings": {"n_ctx": 131072}}
        slots = [{"id": i, "n_ctx": 32768} for i in range(4)]
        c = client({"/props": httpx.Response(200, json=props), "/slots": httpx.Response(200, json=slots)})
        assert await measure_kv_pool(c, "http://box", "llama.cpp") == (32768, False)

    async def test_without_slots_only_one_slot_is_unambiguous(self) -> None:
        one = {"total_slots": 1, "default_generation_settings": {"n_ctx": 65536}}
        four = {"total_slots": 4, "default_generation_settings": {"n_ctx": 65536}}
        assert await measure_kv_pool(client({"/props": httpx.Response(200, json=one)}), "http://b", "llama.cpp") == (65536, True)
        assert await measure_kv_pool(client({"/props": httpx.Response(200, json=four)}), "http://b", "llama.cpp") == (None, True)

    async def test_an_unknown_server_or_a_broken_one_never_raises(self) -> None:
        c = client({"/props": httpx.Response(200, text="<html>")})
        assert await measure_kv_pool(c, "http://box", "llama.cpp") == (None, True)
        assert await measure_kv_pool(client({}), "http://box", None) == (None, True)


def registry(tmp_path: Path, *, url: str = "http://gpubox:8000", pool: int | None = None,
             shared: bool = True, advertised: int = 262144, **model: object) -> ProviderRegistry:
    config = Config(
        providers=[ProviderConfig(name="lan", url=url)],
        model=ModelConfig(**model),  # type: ignore[arg-type]
        agent=AgentConfig(max_subagents=3),
    )
    reg = ProviderRegistry(config, tmp_path / "cache")
    reg._discovered["lan"] = DiscoveryResult(
        address=url, healthy=True, models=[ModelInfo(id="m", context_window=advertised)],
        kv_pool_tokens=pool, kv_pool_shared=shared,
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
