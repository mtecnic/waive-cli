"""Where each kind of work runs, on a machine with more than one box.

On a hosted API subagents are free parallelism. On a single local GPU they queue behind
the agent you are talking to. Measured on this hardware, same model, 260-token replies:

    conc  wall   per-req  chars/s
       1  2.6s      2.6s      259
       2  2.0s      1.9s      543
       3  2.6s      2.2s      729
       6  4.6s      4.4s      810
       8  6.1s      5.6s      832

Throughput roughly triples from one concurrent request to three and then flattens, while
per-request latency doubles by eight. So `max_subagents = 3` is right, and the remaining
lever is *placement* -- which box does the work.
"""

from __future__ import annotations

from ramp.config.schema import Config, ModelConfig, ProviderConfig
from ramp.provider.endpoint import Endpoint
from ramp.provider.fallback import FallbackChain


class TestRoleResolution:
    def test_unset_roles_fall_back_to_the_default(self) -> None:
        from ramp.cli.runtime import Runtime

        config = Config(model=ModelConfig(default="lan/big"))
        resolve = Runtime._role_model.__get__(_Fake(config))

        assert resolve("subagent") == "lan/big"
        assert resolve("mechanical") == "lan/big"

    def test_a_configured_role_wins(self) -> None:
        from ramp.cli.runtime import Runtime

        config = Config(model=ModelConfig(default="lan/big", subagent="lan2/small"))
        resolve = Runtime._role_model.__get__(_Fake(config))

        assert resolve("subagent") == "lan2/small"

    def test_compaction_model_is_still_honoured(self) -> None:
        """A config key that silently stops being read is worse than one renamed loudly."""
        from ramp.cli.runtime import Runtime

        config = Config(model=ModelConfig(default="lan/big", compaction_model="lan2/tiny"))
        resolve = Runtime._role_model.__get__(_Fake(config))

        assert resolve("mechanical") == "lan2/tiny"

    def test_mechanical_supersedes_it(self) -> None:
        from ramp.cli.runtime import Runtime

        config = Config(
            model=ModelConfig(
                default="lan/big", mechanical="lan2/new", compaction_model="lan2/old"
            )
        )
        resolve = Runtime._role_model.__get__(_Fake(config))

        assert resolve("mechanical") == "lan2/new"


class TestTheFallbackChainAimsAtTheRightModel:
    """It sent every endpoint the *primary's* model id, because `chain_for` kept only the
    provider half of each configured ref. A box configured
    `fallback_chain: [lan2/qwen3.6-27b]` was asked for the 27B that only lan serves. The
    old test asserted endpoint order and nothing else."""

    def _chain(self) -> tuple[FallbackChain, list[Endpoint]]:
        first = Endpoint("lan", "http://one.invalid")
        second = Endpoint("lan2", "http://two.invalid")
        chain = FallbackChain([first, second], {"lan": "big-model", "lan2": "small-model"})
        return chain, [first, second]

    def test_each_endpoint_gets_its_own_model(self) -> None:
        from ramp.provider.endpoint import ChatRequest

        chain, (first, second) = self._chain()
        request = ChatRequest(model="big-model", messages=[])

        chain._aim(request, first)
        assert request.model == "big-model"

        chain._aim(request, second)
        assert request.model == "small-model", "lan2 was being asked for lan's model"

    def test_an_unmapped_endpoint_keeps_the_request_model(self) -> None:
        """Every caller that predates this passes no map and must be unaffected."""
        from ramp.provider.endpoint import ChatRequest

        first = Endpoint("lan", "http://one.invalid")
        chain = FallbackChain([first])
        request = ChatRequest(model="whatever", messages=[])

        chain._aim(request, first)

        assert request.model == "whatever"

    def test_the_chain_is_built_with_the_pairs(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        from ramp.provider.registry import ProviderRegistry

        config = Config(
            providers=[
                ProviderConfig(name="lan", url="http://one.invalid"),
                ProviderConfig(name="lan2", url="http://two.invalid"),
            ],
            model=ModelConfig(default="lan/big", fallback_chain=["lan2/small"]),
        )
        registry = ProviderRegistry(config, tmp_path)
        primary = _resolved(registry, "lan", "big")

        chain = registry.chain_for(primary)

        assert chain._models == {"lan": "big", "lan2": "small"}


class _Fake:
    """Just enough of Runtime for the bound helper to read config."""

    def __init__(self, config: Config) -> None:
        self.config = config


def _resolved(registry: object, provider: str, model: str, role: str = "main") -> object:
    from ramp.provider.registry import ResolvedModel

    return ResolvedModel(
        provider=provider,
        model_id=model,
        endpoint=registry._endpoints[provider],  # type: ignore[attr-defined]
        context_window=1000,
        context_window_measured=False,
        role=role,
    )


def _three_box_registry(tmp_path, roles):  # type: ignore[no-untyped-def]
    """Three endpoints and an explicit role tree, matching the live network's shape."""
    from ramp.provider.registry import ProviderRegistry

    config = Config(
        providers=[
            ProviderConfig(name="lan", url="http://one.invalid"),
            ProviderConfig(name="lan2", url="http://two.invalid"),
            ProviderConfig(name="lan39", url="http://three.invalid"),
        ],
        model=ModelConfig(default="lan/big", roles=roles),
    )
    return ProviderRegistry(config, tmp_path)


ROLE_TREE = {
    "main": ["lan/big", "lan39/mid", "lan2/small"],
    "subagent": ["lan39/mid", "lan2/small", "lan/big"],
    "mechanical": ["lan2/small", "lan39/mid"],
}


class TestEachRoleFailsOverItsOwnWay:
    """A single global `fallback_chain` could not say "subagents fail over somewhere
    other than the orchestrator's box", which is the only arrangement that keeps
    delegation parallel when an endpoint dies."""

    def test_the_chain_follows_the_role(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        registry = _three_box_registry(tmp_path, ROLE_TREE)

        main = registry.chain_for(_resolved(registry, "lan", "big", "main"))
        subagent = registry.chain_for(_resolved(registry, "lan39", "mid", "subagent"))

        assert [e.name for e in main.endpoints] == ["lan", "lan39", "lan2"]
        assert [e.name for e in subagent.endpoints] == ["lan39", "lan2", "lan"]

    def test_each_endpoint_still_gets_its_own_model(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        registry = _three_box_registry(tmp_path, ROLE_TREE)
        chain = registry.chain_for(_resolved(registry, "lan2", "small", "mechanical"))

        assert chain._models == {"lan2": "small", "lan39": "mid"}

    def test_a_config_with_no_role_tree_routes_exactly_as_before(
        self, tmp_path
    ) -> None:  # type: ignore[no-untyped-def]
        """The migration promise: an existing config keeps working untouched."""
        from ramp.provider.registry import ProviderRegistry

        config = Config(
            providers=[
                ProviderConfig(name="lan", url="http://one.invalid"),
                ProviderConfig(name="lan2", url="http://two.invalid"),
            ],
            model=ModelConfig(default="lan/big", fallback_chain=["lan2/small"]),
        )
        registry = ProviderRegistry(config, tmp_path)
        chain = registry.chain_for(_resolved(registry, "lan", "big"))

        assert [e.name for e in chain.endpoints] == ["lan", "lan2"]
        assert chain._models == {"lan": "big", "lan2": "small"}

    def test_an_explicitly_chosen_model_keeps_its_role_chain(
        self, tmp_path
    ) -> None:  # type: ignore[no-untyped-def]
        """`/model lan2/small` switches the model, not the failover policy."""
        registry = _three_box_registry(tmp_path, ROLE_TREE)
        chain = registry.chain_for(_resolved(registry, "lan2", "small", "subagent"))

        assert [e.name for e in chain.endpoints] == ["lan2", "lan39", "lan"]


class TestAFallbackIsAskedForAModelItServes:
    """The primary has always gone through `find_model`; the fallbacks had not.

    Config refs carry the short name because that is what a person types and what a scan
    writes, but vLLM serves `/app/models/<short>` and 404s on anything else. So a
    failover asked the second box for a model it was running, got a 404, and reported
    "all endpoints failed". Found by pointing a role at an unroutable address and
    watching the real failover land.
    """

    def _registry_with_discovery(self, tmp_path):  # type: ignore[no-untyped-def]
        from ramp.provider.cache import DiscoveryResult
        from ramp.provider.endpoint import ModelInfo

        registry = _three_box_registry(tmp_path, ROLE_TREE)
        registry._discovered["lan2"] = DiscoveryResult(
            address="http://two.invalid",
            healthy=True,
            models=[ModelInfo(id="/app/models/small", context_window=65536)],
        )
        return registry

    def test_the_short_name_is_expanded_to_the_served_id(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        registry = self._registry_with_discovery(tmp_path)
        chain = registry.chain_for(_resolved(registry, "lan", "big", "main"))

        assert chain._models["lan2"] == "/app/models/small"

    def test_an_undiscovered_endpoint_keeps_the_literal_ref(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        """Better to send what was configured than to invent an id."""
        registry = self._registry_with_discovery(tmp_path)
        chain = registry.chain_for(_resolved(registry, "lan", "big", "main"))

        assert chain._models["lan39"] == "mid"

    def test_the_primary_is_untouched(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        registry = self._registry_with_discovery(tmp_path)
        chain = registry.chain_for(_resolved(registry, "lan", "big", "main"))

        assert chain._models["lan"] == "big"


class TestHealthOutlivesTheChain:
    """`chain_for` builds a fresh FallbackChain for every request, so a per-chain health
    map was discarded before the endpoint it had just marked down could ever be skipped.
    The cooldown, the backoff multiplier and the failure counts all reset between one
    request and the next, which made the whole mechanism decoration."""

    def test_a_failure_recorded_on_one_chain_is_honoured_by_the_next(
        self, tmp_path
    ) -> None:  # type: ignore[no-untyped-def]
        from ramp.error.types import LLMError, LLMErrorKind

        registry = _three_box_registry(tmp_path, ROLE_TREE)
        first = registry.chain_for(_resolved(registry, "lan", "big", "main"))
        first.health_for("lan").record_failure(
            LLMError(LLMErrorKind.PROVIDER_ERROR, "boom")
        )

        second = registry.chain_for(_resolved(registry, "lan", "big", "main"))

        assert second.health_for("lan").in_cooldown()
        assert "lan" not in [e.name for e in second.available()]

    def test_health_is_shared_across_roles_because_the_box_is(
        self, tmp_path
    ) -> None:  # type: ignore[no-untyped-def]
        """An endpoint that is down is down for everyone; it is one machine."""
        from ramp.error.types import LLMError, LLMErrorKind

        registry = _three_box_registry(tmp_path, ROLE_TREE)
        main = registry.chain_for(_resolved(registry, "lan", "big", "main"))
        main.health_for("lan39").record_failure(
            LLMError(LLMErrorKind.PROVIDER_ERROR, "boom")
        )

        subagent = registry.chain_for(_resolved(registry, "lan39", "mid", "subagent"))

        assert subagent.health_for("lan39").in_cooldown()

    def test_the_backoff_actually_accumulates(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        """Two failures must back off further than one. Rebuilt per request, the
        consecutive count never got past one and the multiplier never applied."""
        from ramp.error.types import LLMError, LLMErrorKind

        registry = _three_box_registry(tmp_path, ROLE_TREE)
        error = LLMError(LLMErrorKind.PROVIDER_ERROR, "boom")

        registry.chain_for(_resolved(registry, "lan", "big")).health_for(
            "lan"
        ).record_failure(error)
        registry.chain_for(_resolved(registry, "lan", "big")).health_for(
            "lan"
        ).record_failure(error)

        assert registry._health["lan"].consecutive_failures == 2

    def test_a_success_clears_it_for_everyone(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        from ramp.error.types import LLMError, LLMErrorKind

        registry = _three_box_registry(tmp_path, ROLE_TREE)
        first = registry.chain_for(_resolved(registry, "lan", "big"))
        first.health_for("lan").record_failure(LLMError(LLMErrorKind.PROVIDER_ERROR, "x"))
        first.health_for("lan").record_success()

        second = registry.chain_for(_resolved(registry, "lan", "big", "subagent"))

        assert not second.health_for("lan").in_cooldown()

    def test_a_standalone_chain_still_gets_its_own(self) -> None:
        """Every caller that constructs a FallbackChain directly must be unaffected."""
        first = Endpoint("lan", "http://one.invalid")
        one = FallbackChain([first])
        two = FallbackChain([first])

        from ramp.error.types import LLMError, LLMErrorKind

        one.health_for("lan").record_failure(LLMError(LLMErrorKind.PROVIDER_ERROR, "x"))

        assert not two.health_for("lan").in_cooldown()
