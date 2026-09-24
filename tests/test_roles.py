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


class TestRoleEffort:
    """Per-role thinking depth: explicit entry wins, else the flat key."""

    def test_shipped_default_is_low_for_subagents(self) -> None:
        model = ModelConfig()
        assert model.effort_for("subagent") == "low"
        assert model.effort_for("main") == "default"

    def test_the_flat_key_covers_unset_roles(self) -> None:
        model = ModelConfig(reasoning_effort="medium", role_effort={})
        assert model.effort_for("main") == "medium"
        assert model.effort_for("subagent") == "medium"

    def test_an_explicit_entry_wins_over_the_flat_key(self) -> None:
        model = ModelConfig(reasoning_effort="high", role_effort={"subagent": "low"})
        assert model.effort_for("subagent") == "low"
        assert model.effort_for("main") == "high"

    def test_a_typoed_role_fails_loudly(self) -> None:
        import pytest

        with pytest.raises(ValueError, match="unknown role"):
            ModelConfig(role_effort={"subagnt": "low"})

    def test_it_loads_from_yaml_under_extra_forbid(self) -> None:
        config = Config.model_validate(
            {"model": {"role_effort": {"subagent": "medium", "mechanical": "low"}}}
        )
        assert config.model.effort_for("subagent") == "medium"
        assert config.model.effort_for("mechanical") == "low"


class TestSubagentLoopsReadTheConfig:
    """Regression: until 2026-09-01 `_run_subagent` passed neither `reasoning=` nor
    `effort=`, so subagents ran the dataclass defaults (hybrid/default) whatever
    the config said."""

    async def test_the_subagent_loop_carries_configured_dials(
        self, workspace, isolated_home  # type: ignore[no-untyped-def]
    ) -> None:
        from ramp.agent.reasoning import Effort, Reasoning
        from ramp.cli.runtime import Runtime

        runtime = await Runtime.create(workdir=workspace, home=isolated_home)
        try:
            runtime.config.model.reasoning = "off"
            runtime.config.model.role_effort = {"subagent": "high"}
            loop = runtime._subagent_loop("sub-1", None)
            assert loop.reasoning is Reasoning.OFF
            assert loop.effort is Effort.HIGH
        finally:
            await runtime.aclose()


class TestSubagentRotationAtRuntime:
    """Concurrent subagents spread across the measured-safe pool, one ref per loop
    construction -- never mid-turn, because resolution and budget are per-turn."""

    async def test_consecutive_loops_alternate_over_the_pool(
        self, workspace, isolated_home  # type: ignore[no-untyped-def]
    ) -> None:
        from ramp.cli.runtime import Runtime

        runtime = await Runtime.create(workdir=workspace, home=isolated_home)
        try:
            runtime._subagent_pool = ["lan2/nvfp4", "lan/nvfp4"]
            refs = [runtime._subagent_loop(f"sub-{i}", None).model_ref for i in range(4)]
            assert refs == ["lan2/nvfp4", "lan/nvfp4", "lan2/nvfp4", "lan/nvfp4"]
        finally:
            await runtime.aclose()

    async def test_a_pool_of_one_is_the_pre_rotation_behaviour(
        self, workspace, isolated_home  # type: ignore[no-untyped-def]
    ) -> None:
        from ramp.cli.runtime import Runtime

        runtime = await Runtime.create(workdir=workspace, home=isolated_home)
        try:
            runtime._subagent_pool = ["only/m"]
            loop = runtime._subagent_loop("sub-1", None)
            assert loop.model_ref == runtime._role_model("subagent")
        finally:
            await runtime.aclose()

    async def test_undiscovered_endpoints_never_rotate(
        self, workspace, isolated_home  # type: ignore[no-untyped-def]
    ) -> None:
        """A bare config has no discovery snapshots, so the pool degrades to the
        chain head and rotation is a no-op -- never a guess."""
        from ramp.cli.runtime import Runtime

        runtime = await Runtime.create(workdir=workspace, home=isolated_home)
        try:
            runtime.config.model.roles = {"subagent": ["lan/x", "lan2/y"]}
            assert len(runtime._rotation_pool()) <= 1
        finally:
            await runtime.aclose()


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

    def test_default_is_inert_once_roles_names_the_role(self) -> None:
        """The defect four surfaces shipped: `model.default` shown as the live model.

        `role_chain` has always ignored the pre-`roles` keys for a role `roles:` covers,
        so a config carrying both dialects routes on `roles:` while the file's `default:`
        sits there looking authoritative. Measured on a real config, the TUI status bar
        rendered `unsloth--Qwen3.8-27B-NVFP4` -- a model that box had stopped serving --
        while every turn ran `Qwen3.8-27B`.
        """
        model = ModelConfig(default="lan/stale", roles={"main": ["lan/fresh"]})

        assert model.primary("main") == "lan/fresh"

    def test_primary_is_the_head_of_the_chain_runtime_uses(self) -> None:
        """One question, one answer: `_role_model` must not grow a second opinion."""
        from ramp.cli.runtime import Runtime

        config = Config(
            model=ModelConfig(default="lan/stale", roles={"main": ["lan/fresh", "lan2/backup"]})
        )
        resolve = Runtime._role_model.__get__(_Fake(config))

        for role in ("main", "subagent", "mechanical"):
            assert resolve(role) == config.model.primary(role)

    def test_a_legacy_only_config_still_routes_on_default(self) -> None:
        """The other half: with no `roles:` block the old keys ARE the routing."""
        model = ModelConfig(default="lan/big", fallback_chain=["lan2/small"])

        assert model.primary("main") == "lan/big"
        assert model.primary("mechanical") == "lan/big"

    def test_primary_is_none_when_nothing_is_configured(self) -> None:
        """A single-endpoint setup configures no model at all and resolves implicitly."""
        assert ModelConfig().primary("main") is None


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


class TestASessionRecordsWhatWillRunIt:
    """`model.default` is the key `roles:` superseded. Consulting it alone meant a
    config written by `ramp scan --auto` -- roles, no default -- created sessions with
    no model recorded: `ramp sessions` printed an empty column and `ramp run --json`
    opened its stream with `"model": ""`, while every turn ran on the chain's head."""

    async def test_the_role_chain_head_is_recorded_when_there_is_no_default(
        self, workspace, isolated_home
    ) -> None:
        from ramp.cli.runtime import Runtime

        (isolated_home / "config.yaml").write_text(
            "providers:\n  - name: test\n    url: http://test.invalid\n"
            "model:\n  roles:\n    main:\n      - test/big\n      - test/small\n",
            encoding="utf-8",
        )
        runtime = await Runtime.create(workdir=workspace, home=isolated_home)
        try:
            session, actor, _ = await runtime.start_session()
            await actor.stop()
            assert session.model == "test/big"
        finally:
            await runtime.aclose()

    async def test_an_explicit_ref_still_wins(self, workspace, isolated_home) -> None:
        from ramp.cli.runtime import Runtime

        (isolated_home / "config.yaml").write_text(
            "providers:\n  - name: test\n    url: http://test.invalid\n"
            "model:\n  default: test/configured\n  roles:\n    main:\n      - test/big\n",
            encoding="utf-8",
        )
        runtime = await Runtime.create(workdir=workspace, home=isolated_home)
        try:
            session, actor, _ = await runtime.start_session(model_ref="test/asked-for")
            await actor.stop()
            assert session.model == "test/asked-for"
        finally:
            await runtime.aclose()


class TestInertLegacyKeys:
    """Dead ink: keys the file still names that no longer decide anything.

    Distinct from `assign.stale_refs`, which asks whether a *live route* still works and
    is fed from `role_chain` alone on purpose. Neither one could see the two keys a real
    config carried -- naming `unsloth--Qwen3.8-27B-NVFP4` and `qwen3.6-27b`, gone from
    every box -- because they are not routes at all.
    """

    def test_a_covered_default_is_named(self) -> None:
        model = ModelConfig(
            default="lan/stale",
            roles={"main": ["a/b"], "subagent": ["a/b"], "mechanical": ["a/b"]},
        )

        [finding] = model.inert_legacy_keys()
        assert "model.default" in finding

    def test_a_legacy_only_config_is_silent(self) -> None:
        """With no `roles:` block the old keys ARE the routing -- the false alarm to avoid."""
        assert ModelConfig(default="lan/big", fallback_chain=["lan2/small"]).inert_legacy_keys() == []

    def test_a_key_still_routing_one_role_is_not_reported(self) -> None:
        """`model.default` can be dead for main and alive for mechanical at the same time."""
        model = ModelConfig(default="lan/big", roles={"main": ["a/b"]})

        assert model.inert_legacy_keys() == []
        assert model.primary("mechanical") == "lan/big", "still routing, so still live"

    def test_a_single_role_key_is_judged_on_its_own_role(self) -> None:
        model = ModelConfig(default="a/b", subagent="c/d", roles={"subagent": ["e/f"]})

        [finding] = model.inert_legacy_keys()
        assert "model.subagent" in finding
        assert "model.default" not in finding, "default still routes main and mechanical"

    def test_compaction_model_is_named_beside_mechanical(self) -> None:
        model = ModelConfig(
            mechanical="a/b", compaction_model="c/d", roles={"mechanical": ["e/f"]}
        )

        named = " ".join(model.inert_legacy_keys())
        assert "model.mechanical" in named
        assert "model.compaction_model" in named

    def test_an_unset_key_is_never_reported(self) -> None:
        model = ModelConfig(roles={"main": ["a/b"], "subagent": ["a/b"], "mechanical": ["a/b"]})

        assert model.inert_legacy_keys() == []

    def test_the_real_shape_reports_both_dialects(self) -> None:
        """The measured config: two inert keys, both naming models that no longer exist."""
        model = ModelConfig(
            default="lan/unsloth--Qwen3.8-27B-NVFP4",
            fallback_chain=["lan2/qwen3.6-27b"],
            roles={
                "main": ["lan/Qwen3.8-27B"],
                "subagent": ["lan2/qwen3.6-35b"],
                "mechanical": ["lan39/awq"],
            },
        )

        named = " ".join(model.inert_legacy_keys())
        assert "model.default" in named and "model.fallback_chain" in named
        assert model.primary("main") == "lan/Qwen3.8-27B"
