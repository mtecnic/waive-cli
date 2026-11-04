"""Discovery, cache, fallback and registry tests.

The fallback tests carry the most weight: they pin the rule that a chain may only
fail over *before* the first event of a turn has been emitted. Failing over after
partial output splices two responses together, which is what the previous
implementation of this project did.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest

from ramp.config.schema import Config, DiscoveryConfig, ProviderConfig
from ramp.error.types import LLMError, LLMErrorKind
from ramp.provider.cache import DiscoveryCache, DiscoveryResult
from ramp.provider.discovery import AutoDiscovery, normalise_address
from ramp.provider.endpoint import ChatRequest, Endpoint, ModelInfo
from ramp.provider.fallback import FallbackChain
from ramp.provider.registry import FALLBACK_CONTEXT_WINDOW, ProviderRegistry
from ramp.provider.stream import CompletionDone, TextDelta, Usage

FIXTURES = Path(__file__).parent / "fixtures"


def sse(name: str) -> bytes:
    return (FIXTURES / "sse" / f"{name}.sse").read_bytes()


def models_payload(*, context: int = 262144) -> dict:
    return {
        "object": "list",
        "data": [{"id": "/app/models/qwen", "owned_by": "vllm", "max_model_len": context}],
    }


class FakeEndpoint(Endpoint):
    """An endpoint whose stream behaviour is scripted.

    Note this subclasses at the *event* level deliberately, and is used only for
    fallback-ordering tests. Parser behaviour is never tested through this class --
    that always goes through recorded bytes.
    """

    def __init__(self, name: str, *, fail: LLMError | None = None, fail_after: int | None = None):
        client = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200)))
        super().__init__(name, f"http://{name}.invalid", client=client)
        self.fail = fail
        self.fail_after = fail_after
        self.calls = 0

    async def stream_chat(self, request: ChatRequest) -> AsyncIterator:  # type: ignore[override]
        self.calls += 1
        if self.fail is not None and self.fail_after is None:
            raise self.fail
        for index in range(3):
            if self.fail_after is not None and index == self.fail_after:
                assert self.fail is not None
                raise self.fail
            yield TextDelta(f"{self.name}-{index} ")
        from ramp.provider.stream import Completion

        yield CompletionDone(Completion(text=f"{self.name} done", finish_reason="stop"))


class TestDiscoveryCache:
    def test_round_trip(self, tmp_path: Path) -> None:
        cache = DiscoveryCache(tmp_path)
        result = DiscoveryResult(
            address="http://192.0.2.24:8000",
            healthy=True,
            models=[ModelInfo(id="/app/models/qwen", context_window=262144)],
            server="vllm",
            discovered_at=1000.0,
        )
        cache.store(result)
        loaded = cache.load("http://192.0.2.24:8000")

        assert loaded is not None
        assert loaded.models[0].context_window == 262144
        assert loaded.server == "vllm"

    def test_freshness_window(self) -> None:
        result = DiscoveryResult(address="x", healthy=True, discovered_at=1000.0)
        assert result.is_fresh(300, now=1200.0)
        assert not result.is_fresh(300, now=1400.0)

    def test_corrupt_entry_is_discarded_not_fatal(self, tmp_path: Path) -> None:
        cache = DiscoveryCache(tmp_path)
        path = cache.path_for("http://x:1")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{not json", encoding="utf-8")

        assert cache.load("http://x:1") is None
        assert not path.exists(), "unreadable cache entries should be removed"

    def test_version_mismatch_is_ignored(self, tmp_path: Path) -> None:
        cache = DiscoveryCache(tmp_path)
        path = cache.path_for("http://x:1")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('{"version": 999, "address": "http://x:1"}', encoding="utf-8")
        assert cache.load("http://x:1") is None

    def test_addresses_map_to_distinct_readable_files(self, tmp_path: Path) -> None:
        cache = DiscoveryCache(tmp_path)
        a = cache.path_for("http://192.0.2.24:8000")
        b = cache.path_for("http://192.0.2.30:8000")
        assert a != b
        assert "192.0.2.24_8000" in a.name


class TestModelMatching:
    def test_finds_by_short_name(self) -> None:
        """Nobody types /app/models/unsloth--Qwen3.8-27B-NVFP4."""
        result = DiscoveryResult(
            address="x",
            healthy=True,
            models=[ModelInfo(id="/app/models/unsloth--Qwen3.8-27B-NVFP4")],
        )
        assert result.find_model("unsloth--Qwen3.8-27B-NVFP4") is not None
        assert result.find_model("/app/models/unsloth--Qwen3.8-27B-NVFP4") is not None
        assert result.find_model("nope") is None

    def test_exact_match_wins_over_short_name(self) -> None:
        result = DiscoveryResult(
            address="x",
            healthy=True,
            models=[ModelInfo(id="a/qwen"), ModelInfo(id="qwen")],
        )
        assert result.find_model("qwen").id == "qwen"  # type: ignore[union-attr]


class TestAutoDiscovery:
    def test_address_normalisation(self) -> None:
        assert normalise_address("192.0.2.24:8000") == "http://192.0.2.24:8000"
        assert normalise_address("https://api.x.com/") == "https://api.x.com"

    @pytest.mark.parametrize(
        "pasted, base",
        [
            ("http://localhost:11434/v1", "http://localhost:11434"),
            ("http://localhost:1234/v1/", "http://localhost:1234"),
            ("localhost:8000/v1", "http://localhost:8000"),
            ("https://openrouter.ai/api/v1", "https://openrouter.ai/api"),
            ("https://api.groq.com/openai/V1", "https://api.groq.com/openai"),
        ],
    )
    def test_a_pasted_v1_url_becomes_the_base(self, pasted: str, base: str) -> None:
        """Every other tool writes a server as `.../v1`, and the wires append `/v1/...`
        themselves, so that form requested `/v1/v1/models` and got a 404."""
        assert normalise_address(pasted) == base

    def test_the_config_and_discovery_agree(self) -> None:
        from ramp.config.schema import ProviderConfig

        url = "http://localhost:11434/v1"
        assert ProviderConfig(name="o", url=url).url == normalise_address(url)

    def test_a_v1_provider_asks_for_the_right_paths(self, tmp_path: Path) -> None:
        from ramp.config.schema import Config, ProviderConfig
        from ramp.provider.registry import ProviderRegistry
        from ramp.provider.wire.openai import OpenAIWire

        config = Config(providers=[ProviderConfig(name="o", url="http://localhost:11434/v1")])
        endpoint = ProviderRegistry(config, tmp_path / "cache")._endpoints["o"]
        wire = OpenAIWire()
        assert wire.models_urls(endpoint.url)[0] == "http://localhost:11434/v1/models"
        assert wire.chat_url(endpoint.url, "m", stream=True) == "http://localhost:11434/v1/chat/completions"

    async def test_probe_records_models_and_context_window(self, tmp_path: Path) -> None:
        client = httpx.AsyncClient(
            transport=httpx.MockTransport(lambda r: httpx.Response(200, json=models_payload()))
        )
        discovery = AutoDiscovery(tmp_path, DiscoveryConfig(), client=client)

        result = await discovery.discover("192.0.2.24:8000")

        assert result.healthy
        assert result.models[0].context_window == 262144
        assert result.server == "vllm"
        assert result.latency_ms is not None
        await discovery.aclose()

    async def test_unreachable_endpoint_is_recorded_as_down(self, tmp_path: Path) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("refused")

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        discovery = AutoDiscovery(tmp_path, DiscoveryConfig(), client=client)

        result = await discovery.discover("127.0.0.1:9999")

        assert not result.healthy
        assert result.error
        assert result.models == []
        await discovery.aclose()

    async def test_second_call_is_served_from_cache(self, tmp_path: Path) -> None:
        calls = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            if request.url.path == "/v1/models":  # not the KV-capacity read that follows
                calls += 1
            return httpx.Response(200, json=models_payload())

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        discovery = AutoDiscovery(tmp_path, DiscoveryConfig(), client=client)

        await discovery.discover("127.0.0.1:8000")
        await discovery.discover("127.0.0.1:8000")
        assert calls == 1, "cached result should be reused"

        await discovery.discover("127.0.0.1:8000", force=True)
        assert calls == 2, "force should bypass the cache"
        await discovery.aclose()

    async def test_scan_returns_only_live_ports(self, tmp_path: Path) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.port == 8000:
                return httpx.Response(200, json=models_payload())
            raise httpx.ConnectError("refused")

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        discovery = AutoDiscovery(tmp_path, DiscoveryConfig(), client=client)

        found = await discovery.scan(hosts=["127.0.0.1"], ports=[8000, 8080, 11434])

        assert len(found) == 1
        assert found.endpoints[0].address == "http://127.0.0.1:8000"
        await discovery.aclose()


class TestFallbackChain:
    async def test_uses_primary_when_healthy(self) -> None:
        primary, secondary = FakeEndpoint("primary"), FakeEndpoint("secondary")
        chain = FallbackChain([primary, secondary])

        events = [e async for e in chain.stream(ChatRequest(model="m", messages=[]))]

        assert primary.calls == 1
        assert secondary.calls == 0
        assert isinstance(events[-1], CompletionDone)

    async def test_fails_over_when_primary_dies_before_output(self) -> None:
        primary = FakeEndpoint("primary", fail=LLMError(LLMErrorKind.NETWORK, "refused"))
        secondary = FakeEndpoint("secondary")
        chain = FallbackChain([primary, secondary])

        events = [e async for e in chain.stream(ChatRequest(model="m", messages=[]))]

        assert secondary.calls == 1
        assert events[-1].completion.text == "secondary done"  # type: ignore[union-attr]

    async def test_the_completion_names_who_actually_served(self) -> None:
        """Provenance, not intent: the loop stores this ref on the assistant message.

        With a dead primary a whole session was transcribed under the primary's name
        while a fallback wrote every reply.
        """
        primary = FakeEndpoint("primary", fail=LLMError(LLMErrorKind.NETWORK, "refused"))
        secondary = FakeEndpoint("secondary")
        chain = FallbackChain(
            [primary, secondary], models={"secondary": "/app/models/other-model"}
        )

        events = [e async for e in chain.stream(ChatRequest(model="m", messages=[]))]

        assert events[-1].completion.served_by == "secondary/other-model"  # type: ignore[union-attr]

    async def test_the_primary_is_credited_when_it_serves(self) -> None:
        chain = FallbackChain([FakeEndpoint("primary")])

        events = [e async for e in chain.stream(ChatRequest(model="m", messages=[]))]

        assert events[-1].completion.served_by == "primary/m"  # type: ignore[union-attr]

    async def test_does_not_fail_over_after_emitting_output(self) -> None:
        """The rule that prevents splicing two responses into one turn."""
        primary = FakeEndpoint(
            "primary", fail=LLMError(LLMErrorKind.NETWORK, "dropped"), fail_after=2
        )
        secondary = FakeEndpoint("secondary")
        chain = FallbackChain([primary, secondary])

        seen: list[str] = []
        with pytest.raises(LLMError):
            async for event in chain.stream(ChatRequest(model="m", messages=[])):
                if isinstance(event, TextDelta):
                    seen.append(event.text)

        assert seen, "some output was already emitted"
        assert secondary.calls == 0, "must not splice a second endpoint onto a live turn"

    async def test_non_failover_error_stops_the_chain(self) -> None:
        primary = FakeEndpoint(
            "primary", fail=LLMError(LLMErrorKind.CONTEXT_OVERFLOW, "too long")
        )
        secondary = FakeEndpoint("secondary")
        chain = FallbackChain([primary, secondary])

        with pytest.raises(LLMError) as caught:
            async for _ in chain.stream(ChatRequest(model="m", messages=[])):
                pass

        assert caught.value.kind is LLMErrorKind.CONTEXT_OVERFLOW
        assert secondary.calls == 0, "another endpoint will not have more room either"

    async def test_all_failed_reports_every_endpoint(self) -> None:
        chain = FallbackChain(
            [
                FakeEndpoint("a", fail=LLMError(LLMErrorKind.NETWORK, "down-a")),
                FakeEndpoint("b", fail=LLMError(LLMErrorKind.NETWORK, "down-b")),
            ]
        )
        with pytest.raises(LLMError) as caught:
            async for _ in chain.stream(ChatRequest(model="m", messages=[])):
                pass

        assert "down-a" in caught.value.detail
        assert "down-b" in caught.value.detail

    async def test_cooldown_skips_a_failed_endpoint_next_time(self) -> None:
        primary = FakeEndpoint("primary", fail=LLMError(LLMErrorKind.NETWORK, "down"))
        secondary = FakeEndpoint("secondary")
        chain = FallbackChain([primary, secondary])

        async for _ in chain.stream(ChatRequest(model="m", messages=[])):
            pass
        async for _ in chain.stream(ChatRequest(model="m", messages=[])):
            pass

        assert primary.calls == 1, "endpoint in cooldown should be skipped"
        assert secondary.calls == 2

    async def test_success_clears_cooldown(self) -> None:
        endpoint = FakeEndpoint("only")
        chain = FallbackChain([endpoint])
        health = chain.health_for("only")
        health.record_failure(LLMError(LLMErrorKind.NETWORK, "blip"))
        assert health.in_cooldown()

        async for _ in chain.stream(ChatRequest(model="m", messages=[])):
            pass

        assert not health.in_cooldown()
        assert health.consecutive_failures == 0

    async def test_rate_limit_cools_down_longer_than_a_network_blip(self) -> None:
        chain = FallbackChain([FakeEndpoint("a")])
        rate = chain.health_for("a")
        rate.record_failure(LLMError(LLMErrorKind.RATE_LIMIT, "429"), now=0.0)
        rate_until = rate.cooldown_until

        net = chain.health_for("b")
        net.record_failure(LLMError(LLMErrorKind.NETWORK, "blip"), now=0.0)

        assert rate_until > net.cooldown_until

    async def test_all_in_cooldown_still_attempts_rather_than_hard_failing(self) -> None:
        endpoint = FakeEndpoint("only")
        chain = FallbackChain([endpoint])
        chain.health_for("only").record_failure(LLMError(LLMErrorKind.NETWORK, "down"))

        events = [e async for e in chain.stream(ChatRequest(model="m", messages=[]))]
        assert isinstance(events[-1], CompletionDone)

    def test_empty_chain_is_rejected(self) -> None:
        with pytest.raises(ValueError, match="at least one endpoint"):
            FallbackChain([])


class TestAnUnresolvableKey:
    """`$ENV:X` with X unset failed the registry's constructor, so `waive sessions`
    could not run while one provider's key was missing -- and the raise left the
    store's worker thread alive, so the process printed the traceback and hung."""

    async def test_disables_that_provider_and_names_the_reason(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("NOPE_KEY", raising=False)
        config = Config(
            providers=[
                ProviderConfig(name="lan", url="http://192.0.2.24:8000"),
                ProviderConfig(name="hosted", url="https://api.example.com", api_key="$ENV:NOPE_KEY"),
            ]
        )
        registry = ProviderRegistry(config, tmp_path)
        try:
            assert registry.names == ["lan"]
            assert "NOPE_KEY" in registry.unavailable["hosted"]
            with pytest.raises(LLMError, match=r"not usable.*NOPE_KEY"):
                await registry.resolve("hosted/gpt-x")
            registry._discovered["lan"] = DiscoveryResult(
                address="http://192.0.2.24:8000",
                healthy=True,
                models=[ModelInfo(id="/app/models/qwen", context_window=32768)],
            )
            assert (await registry.resolve("lan/qwen")).model_id == "/app/models/qwen"
        finally:
            await registry.aclose()

    async def test_the_runtime_still_starts(
        self, workspace: Path, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from ramp.cli.runtime import Runtime

        monkeypatch.delenv("NOPE_KEY", raising=False)
        (isolated_home / "config.yaml").write_text(
            "providers:\n  - name: test\n    url: http://test.lan\n"
            "  - name: hosted\n    url: https://api.example.com\n    api_key: $ENV:NOPE_KEY\n",
            encoding="utf-8",
        )
        runtime = await Runtime.create(workdir=workspace, home=isolated_home)
        try:
            assert runtime.providers.names == ["test"]
        finally:
            await runtime.aclose()


class TestProviderRegistry:
    def _config(self, **kwargs: object) -> Config:
        return Config(
            providers=[ProviderConfig(name="lan", url="http://192.0.2.24:8000")],
            **kwargs,  # type: ignore[arg-type]
        )

    async def test_resolves_context_window_from_the_server(self, tmp_path: Path) -> None:
        registry = ProviderRegistry(self._config(), tmp_path)
        registry._discovered["lan"] = DiscoveryResult(
            address="http://192.0.2.24:8000",
            healthy=True,
            models=[ModelInfo(id="/app/models/qwen", context_window=262144)],
        )

        resolved = await registry.resolve("lan/qwen")

        assert resolved.model_id == "/app/models/qwen", "short name resolves to the full id"
        # The cap limits the budget window so compaction fires earlier and
        # the derived max_tokens stays bounded. 65536 is the default.
        assert resolved.context_window == 65_536
        assert resolved.context_window_measured
        await registry.aclose()

    async def test_window_at_or_below_cap_is_untouched(self, tmp_path: Path) -> None:
        """A server that advertises less than the cap gets the full window."""
        registry = ProviderRegistry(self._config(), tmp_path)
        registry._discovered["lan"] = DiscoveryResult(
            address="http://192.0.2.24:8000",
            healthy=True,
            models=[ModelInfo(id="/app/models/qwen", context_window=32768)],
        )

        resolved = await registry.resolve("lan/qwen")
        assert resolved.context_window == 32_768
        await registry.aclose()

    async def test_a_hosted_window_is_not_capped(self, tmp_path: Path) -> None:
        """The cap's reason cannot hold for a hosted provider, so it does not apply.

        It exists because a client sharing a box cannot see the current KV-cache
        headroom, and a request filling the advertised window faulted a single-GPU vLLM
        engine in the field. Anthropic has no such engine to fault and does its own
        admission control -- capping its 200k to 65,536 threw away three quarters of a
        window somebody is paying for, for a vLLM reason.
        """
        config = Config(
            providers=[ProviderConfig(name="anthropic", url="https://api.anthropic.com")],
        )
        registry = ProviderRegistry(config, tmp_path)
        registry._discovered["anthropic"] = DiscoveryResult(
            address="https://api.anthropic.com",
            healthy=True,
            models=[ModelInfo(id="claude-sonnet-4.5", context_window=200_000)],
        )

        resolved = await registry.resolve("anthropic/claude-sonnet-4.5")

        assert resolved.context_window == 200_000
        await registry.aclose()

    async def test_a_local_window_is_still_capped(self, tmp_path: Path) -> None:
        """The other half: the fault the cap prevents was real, and local is where it was."""
        registry = ProviderRegistry(self._config(), tmp_path)
        registry._discovered["lan"] = DiscoveryResult(
            address="http://192.0.2.24:8000",
            healthy=True,
            models=[ModelInfo(id="/app/models/qwen", context_window=262_144)],
        )

        resolved = await registry.resolve("lan/qwen")

        assert resolved.context_window == 65_536
        await registry.aclose()

    async def test_window_cap_disabled(self, tmp_path: Path) -> None:
        """context_window_cap=0 means trust the server's advertised window in full."""
        from ramp.config.schema import ModelConfig

        config = Config(
            providers=[ProviderConfig(name="lan", url="http://192.0.2.24:8000")],
            model=ModelConfig(context_window_cap=0),
        )
        registry = ProviderRegistry(config, tmp_path)
        registry._discovered["lan"] = DiscoveryResult(
            address="http://192.0.2.24:8000",
            healthy=True,
            models=[ModelInfo(id="/app/models/qwen", context_window=262144)],
        )

        resolved = await registry.resolve("lan/qwen")
        assert resolved.context_window == 262_144
        await registry.aclose()

    async def test_unmeasured_window_falls_back_conservatively(self, tmp_path: Path) -> None:
        registry = ProviderRegistry(self._config(), tmp_path)
        registry._discovered["lan"] = DiscoveryResult(
            address="http://192.0.2.24:8000",
            healthy=True,
            models=[ModelInfo(id="qwen", context_window=None)],
        )

        resolved = await registry.resolve("lan/qwen")

        assert resolved.context_window == FALLBACK_CONTEXT_WINDOW
        assert not resolved.context_window_measured, "callers must know this was a guess"
        await registry.aclose()

    async def test_configured_window_overrides_discovery(self, tmp_path: Path) -> None:
        config = Config(
            providers=[
                ProviderConfig(
                    name="lan", url="http://192.0.2.24:8000", context_window=32768
                )
            ]
        )
        registry = ProviderRegistry(config, tmp_path)
        registry._discovered["lan"] = DiscoveryResult(
            address="http://192.0.2.24:8000",
            healthy=True,
            models=[ModelInfo(id="qwen", context_window=262144)],
        )

        resolved = await registry.resolve("lan/qwen")
        assert resolved.context_window == 32768
        await registry.aclose()

    async def test_unknown_provider_names_the_known_ones(self, tmp_path: Path) -> None:
        registry = ProviderRegistry(self._config(), tmp_path)
        with pytest.raises(LLMError, match="unknown provider"):
            await registry.resolve("nope/model")
        await registry.aclose()

    async def test_no_providers_gives_an_actionable_message(self, tmp_path: Path) -> None:
        """One answer, and not the inert key.

        This used to say "run 'waive discover <host:port>' or set model.default" -- which
        names a key `role_chain` ignores the moment `roles:` exists, so a new user could
        follow the advice and still have nothing routed. Three places answered this
        question three ways; they all now name `waive setup`.
        """
        registry = ProviderRegistry(Config(), tmp_path)
        with pytest.raises(LLMError, match="waive setup") as caught:
            await registry.resolve()
        assert "model.default" not in str(caught.value)
        await registry.aclose()

    async def test_unlisted_model_is_still_attempted(self, tmp_path: Path) -> None:
        """A server may serve a model it does not advertise."""
        registry = ProviderRegistry(self._config(), tmp_path)
        registry._discovered["lan"] = DiscoveryResult(
            address="http://192.0.2.24:8000", healthy=True, models=[ModelInfo(id="other")]
        )

        resolved = await registry.resolve("lan/unlisted")
        assert resolved.model_id == "unlisted"
        await registry.aclose()

    async def test_fallback_chain_puts_the_resolved_endpoint_first(self, tmp_path: Path) -> None:
        config = Config(
            providers=[
                ProviderConfig(name="a", url="http://a:8000"),
                ProviderConfig(name="b", url="http://b:8000"),
            ],
            model={"default": "a/m", "fallback_chain": ["b/m"]},  # type: ignore[arg-type]
        )
        registry = ProviderRegistry(config, tmp_path)
        registry._discovered["a"] = DiscoveryResult(
            address="http://a:8000", healthy=True, models=[ModelInfo(id="m", context_window=4096)]
        )

        resolved = await registry.resolve("a/m")
        chain = registry.chain_for(resolved)

        assert [e.name for e in chain.endpoints] == ["a", "b"]
        await registry.aclose()


class TestADeadPrimary:
    """A role whose first choice is down is budgeted for the box that answers.

    Measured in the 2026-10-22 eval: the subagent primary was off, its window fell to
    the 8,192-token fallback while failover sent every request to a 262,144-token box,
    and `trim_to_fit` dropped each subagent's task two tool rounds in.
    """

    def _registry(self, tmp_path: Path) -> ProviderRegistry:
        config = Config(
            providers=[
                ProviderConfig(name="dead", url="http://192.0.2.42:8080"),
                ProviderConfig(name="live", url="http://192.0.2.23:8000"),
            ],
            model={"roles": {"subagent": ["dead/flash", "live/big"]}},  # type: ignore[arg-type]
        )
        registry = ProviderRegistry(config, tmp_path)
        registry._discovered["dead"] = DiscoveryResult(
            address="http://192.0.2.42:8080", healthy=False, error="connection refused"
        )
        registry._discovered["live"] = DiscoveryResult(
            address="http://192.0.2.23:8000",
            healthy=True,
            models=[ModelInfo(id="/app/models/big", context_window=32_768)],
        )
        return registry

    async def test_it_resolves_to_the_first_chain_member_that_answers(
        self, tmp_path: Path
    ) -> None:
        registry = self._registry(tmp_path)

        resolved = await registry.resolve("dead/flash", role="subagent")

        assert resolved.provider == "live"
        assert resolved.model_id == "/app/models/big"
        assert resolved.context_window == 32_768, "the window of the box that answers"
        assert resolved.context_window != FALLBACK_CONTEXT_WINDOW
        assert registry.chain_for(resolved).endpoints[0].name == "live"
        await registry.aclose()

    async def test_the_role_default_takes_the_same_path(self, tmp_path: Path) -> None:
        registry = self._registry(tmp_path)

        resolved = await registry.resolve(role="subagent")

        assert resolved.provider == "live"
        await registry.aclose()

    async def test_nothing_answering_resolves_as_before(self, tmp_path: Path) -> None:
        registry = self._registry(tmp_path)
        registry._discovered["live"] = DiscoveryResult(
            address="http://192.0.2.23:8000", healthy=False, error="connection refused"
        )

        resolved = await registry.resolve("dead/flash", role="subagent")

        assert resolved.provider == "dead", "no survivor: the request fails loudly later"
        await registry.aclose()

    async def test_a_ref_outside_the_chain_is_taken_at_its_word(self, tmp_path: Path) -> None:
        """`/model` on a borrowed box is a deliberate choice, not a role's preference."""
        registry = self._registry(tmp_path)

        resolved = await registry.resolve("dead/flash", role="main")

        assert resolved.provider == "dead"
        await registry.aclose()


class TestUsageDetails:
    """Every completion this machine recorded came through the OpenAI wire, and the
    parser read only the three top-level counts, so `waive usage` reported
    `cache_read_tokens` as zero on all 356 of them. That reads as "prompt caching is
    doing nothing" when it means "ramp cannot see it"."""

    def test_the_openai_details_blocks_are_read(self) -> None:
        usage = Usage.from_payload(
            {
                "prompt_tokens": 115_979,
                "completion_tokens": 136,
                "total_tokens": 116_115,
                "prompt_tokens_details": {"cached_tokens": 98_304, "audio_tokens": 0},
                "completion_tokens_details": {"reasoning_tokens": 64},
            }
        )
        assert usage.prompt_tokens == 115_979
        assert usage.cache_read_tokens == 98_304
        assert usage.reasoning_tokens == 64

    def test_a_server_that_reports_no_details_is_not_an_error(self) -> None:
        usage = Usage.from_payload({"prompt_tokens": 10, "completion_tokens": 2})
        assert usage.prompt_tokens == 10
        assert usage.cache_read_tokens == 0 and usage.reasoning_tokens == 0

    @pytest.mark.parametrize(
        "details",
        [
            {"prompt_tokens_details": None},
            {"prompt_tokens_details": []},
            {"prompt_tokens_details": {"cached_tokens": None}},
            {"prompt_tokens_details": {"cached_tokens": "many"}},
            {"prompt_tokens_details": {}},
        ],
        ids=["null", "wrong-type", "null-value", "string-value", "empty"],
    )
    def test_a_malformed_details_block_reports_nothing_rather_than_raising(
        self, details: dict
    ) -> None:
        """Accounting must never fail a completion that already succeeded."""
        usage = Usage.from_payload({"prompt_tokens": 7, **details})
        assert usage.prompt_tokens == 7
        assert usage.cache_read_tokens == 0
