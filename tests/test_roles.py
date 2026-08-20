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

        assert resolve(config.model.subagent) == "lan/big"
        assert resolve(config.model.mechanical, config.model.compaction_model) == "lan/big"

    def test_a_configured_role_wins(self) -> None:
        from ramp.cli.runtime import Runtime

        config = Config(model=ModelConfig(default="lan/big", subagent="lan2/small"))
        resolve = Runtime._role_model.__get__(_Fake(config))

        assert resolve(config.model.subagent) == "lan2/small"

    def test_compaction_model_is_still_honoured(self) -> None:
        """A config key that silently stops being read is worse than one renamed loudly."""
        from ramp.cli.runtime import Runtime

        config = Config(model=ModelConfig(default="lan/big", compaction_model="lan2/tiny"))
        resolve = Runtime._role_model.__get__(_Fake(config))

        assert resolve(config.model.mechanical, config.model.compaction_model) == "lan2/tiny"

    def test_mechanical_supersedes_it(self) -> None:
        from ramp.cli.runtime import Runtime

        config = Config(
            model=ModelConfig(
                default="lan/big", mechanical="lan2/new", compaction_model="lan2/old"
            )
        )
        resolve = Runtime._role_model.__get__(_Fake(config))

        assert resolve(config.model.mechanical, config.model.compaction_model) == "lan2/new"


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


def _resolved(registry: object, provider: str, model: str) -> object:
    from ramp.provider.registry import ResolvedModel

    return ResolvedModel(
        provider=provider,
        model_id=model,
        endpoint=registry._endpoints[provider],  # type: ignore[attr-defined]
        context_window=1000,
        context_window_measured=False,
    )
