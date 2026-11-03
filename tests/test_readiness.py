"""What a session can actually reach, said once, out loud.

`waive models` and `waive scan` have always checked this. A session never did: it logged
`runtime ready: ... providers=lan,lan2,lan23,lan39,lan33,lan42,lan42-8080` -- the
configured names, three of which had been unreachable for a fortnight -- and told the
user nothing either way. Measured on this machine in September: 64 "provider is down"
warnings and 22 for a provider whose key was never exported, all of them in a log file
nobody opens.

`SessionReady`'s docstring already had the principle: "Skills and memory are injected
into the system prompt silently; without this the user has no way to know which ones are
shaping the answers." It was applied to skills and memory, and not to which endpoints
answered or which model a role landed on.
"""

from __future__ import annotations

import pytest

from ramp.provider.cache import DiscoveryResult
from ramp.provider.endpoint import ModelInfo
from ramp.provider.readiness import Readiness, RoleStatus, assess

URLS = {
    "lan": "http://192.0.2.10:8000",
    "lan2": "http://192.0.2.11:8000",
    "dead": "http://192.0.2.12:8000",
}


def result(address: str, *models: str, healthy: bool = True) -> DiscoveryResult:
    return DiscoveryResult(
        address=address,
        healthy=healthy,
        models=[ModelInfo(id=name, context_window=131072) for name in models],
        error=None if healthy else "All connection attempts failed",
    )


def network(**overrides: DiscoveryResult) -> dict[str, DiscoveryResult]:
    base = {
        "lan": result(URLS["lan"], "big-model"),
        "lan2": result(URLS["lan2"], "small-model"),
        "dead": result(URLS["dead"], healthy=False),
    }
    base.update(overrides)
    return base


class TestWhereARoleActuallyLanded:
    def test_a_healthy_chain_reports_its_primary(self) -> None:
        report = assess({"main": ["lan/big-model"]}, network(), URLS)
        main = next(s for s in report.roles if s.role == "main")
        assert main.ref == "lan/big-model"
        assert not main.demoted

    def test_it_names_the_fallback_a_session_is_really_running_on(self) -> None:
        """The failure this exists for: the session works, on its second choice, and
        nothing ever said which."""
        report = assess({"main": ["dead/gone", "lan/big-model"]}, network(), URLS)
        main = next(s for s in report.roles if s.role == "main")
        assert main.ref == "lan/big-model"
        assert main.configured == "dead/gone"
        assert main.skipped == ("dead/gone",)
        assert main.demoted
        assert "main fell back to lan/big-model" in report.summary()

    def test_a_role_with_nothing_reachable_is_named(self) -> None:
        report = assess({"mechanical": ["dead/gone"]}, network(), URLS)
        assert [s.role for s in report.unreachable_roles] == ["mechanical"]
        assert "mechanical has nothing reachable" in report.summary()

    def test_a_role_pointed_nowhere_is_not_a_failure(self) -> None:
        """`resolve` picks implicitly from the sole configured provider, which is what
        makes a single-endpoint setup work with no model configuration at all. Warning
        about it would make the supported case look broken."""
        report = assess({}, network(), URLS)
        assert report.unreachable_roles == ()
        assert "has nothing reachable" not in report.summary()

    def test_a_provider_nobody_probed_counts_as_down(self) -> None:
        """Not having looked is not the same as being fine -- which is how three dead
        boxes stayed in a config for a fortnight."""
        report = assess({"main": ["lan/big-model"]}, network(), URLS)
        assert "dead" in report.down
        assert "lan" in report.up


class TestTheLine:
    def test_it_says_something_even_when_everything_works(self) -> None:
        """A user who only hears from the harness when it breaks cannot tell a healthy
        session from a silent one."""
        chains = {role: ["lan/big-model"] for role in ("main", "subagent", "mechanical")}
        report = assess(chains, {"lan": network()["lan"]}, URLS)
        line = report.summary()
        assert "1/1 providers" in line
        assert "main lan/big-model" in line
        assert not report.degraded

    def test_a_dead_provider_makes_it_a_warning(self) -> None:
        report = assess({"main": ["lan/big-model"]}, network(), URLS)
        assert report.degraded
        assert "down: dead" in report.summary()

    def test_mcp_tools_are_counted_not_assumed(self) -> None:
        report = assess(
            {"main": ["lan/big-model"]}, network(), URLS, mcp_tools=2, mcp_servers=("webot",)
        )
        assert "2 MCP tool(s)" in report.summary()

    def test_a_stale_ref_is_reported(self) -> None:
        """A fallback ref is only exercised once the primary has failed, so a wrong one
        turns a recoverable outage into a hard stop at the worst moment."""
        report = assess({"main": ["lan/big-model", "lan2/model-that-moved"]}, network(), URLS)
        assert report.stale
        assert "no longer serves" in report.summary()
        assert report.degraded

    def test_an_empty_report_says_nothing_alarming(self) -> None:
        assert Readiness().summary() == "0/0 providers"
        assert not Readiness().degraded


class TestTheShape:
    @pytest.mark.parametrize("skipped,expected", [((), False), (("dead/gone",), True)])
    def test_demoted_needs_both_a_landing_and_a_skip(self, skipped, expected) -> None:  # type: ignore[no-untyped-def]
        status = RoleStatus(role="main", ref="lan/x", configured="dead/gone", skipped=skipped)
        assert status.demoted is expected

    def test_an_unreachable_role_is_never_demoted(self) -> None:
        """Demoted means "running somewhere else"; nothing is running here at all."""
        status = RoleStatus(role="main", ref=None, configured="dead/gone")
        assert not status.demoted and not status.reachable


class TestWhatIsNotWorthSaying:
    """Over-reporting is the same gap as under-reporting, from the other side.

    A two-step session printed `could not compact history: not enough history to be
    worth compacting` twice, in yellow. Nothing was wrong; there was simply nothing to
    compact. A warning that fires when everything is fine teaches the reader to ignore
    the ones that matter -- and the one it is competing with here ("compaction failed")
    marks a session whose context silently stopped being trimmed for 810 messages.
    """

    def test_nothing_to_compact_is_not_a_failure(self) -> None:
        from ramp.agent.compaction import CompactionOutcome

        assert CompactionOutcome(
            performed=False, reason="not enough history to be worth compacting"
        ).benign
        assert CompactionOutcome(performed=False, reason="nothing outside the kept tail").benign

    def test_a_real_failure_is_not_benign(self) -> None:
        from ramp.agent.compaction import CompactionOutcome

        assert not CompactionOutcome(
            performed=False, reason="could not summarise the conversation: timeout"
        ).benign
        assert not CompactionOutcome(performed=False, reason="summary rejected: too short").benign

    def test_a_successful_pass_is_not_benign_either(self) -> None:
        """`benign` means "nothing to do", not "no problem" -- a performed compaction is
        reported through its own event, not this flag."""
        from ramp.agent.compaction import CompactionOutcome

        assert not CompactionOutcome(performed=True, reason="").benign

    def test_every_benign_reason_is_one_the_engine_can_produce(self) -> None:
        """A reason list that drifts from the strings the engine returns would silently
        stop suppressing anything -- the failure mode is invisible by construction."""
        import inspect

        from ramp.agent import compaction

        source = inspect.getsource(compaction)
        for reason in compaction.BENIGN_OUTCOMES:
            assert f'"{reason}"' in source, reason


class TestAStaleCacheDoesNotResurrectADeadBox:
    """The discovery cache on disk never expires.

    Measured on this machine: four entries were 9 to 15 days old and still
    `healthy: true`, naming models that had since moved -- `/model`, `glm-5.3-flash`,
    `QuantTrio-Qwen3.6-35B-A3B-AWQ`. `discovery_snapshot` read them with no freshness
    check at all, so a box this process had just watched fail could still vote itself
    into the subagent rotation on a fortnight-old memory of being alive. Every subagent
    sent there pays a failover to find out.
    """

    def _registry(self, tmp_path):  # type: ignore[no-untyped-def]
        from ramp.config.schema import Config, ProviderConfig
        from ramp.provider.registry import ProviderRegistry

        config = Config(providers=[ProviderConfig(name="lan", url=URLS["lan"])])
        return ProviderRegistry(config, cache_root=tmp_path / "cache")

    def test_a_live_failure_beats_a_stale_healthy_entry(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        registry = self._registry(tmp_path)
        stale = result(URLS["lan"], "a-model-that-moved")
        stale.prefill_tok_per_sec = {"a-model-that-moved": 3000.0}
        registry._discovery.cache.store(stale)

        registry._discovered["lan"] = result(URLS["lan"], healthy=False)
        assert registry.discovery_snapshot("lan") is None

    def test_a_live_success_still_borrows_the_measured_speed(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        """The trade this method exists for is intact: only `waive scan --bench` measures
        prefill, and an ordinary runtime discovery is fresher but blind to speed."""
        registry = self._registry(tmp_path)
        benched = result(URLS["lan"], "big-model")
        benched.prefill_tok_per_sec = {"big-model": 3000.0}
        registry._discovery.cache.store(benched)

        registry._discovered["lan"] = result(URLS["lan"], "big-model")
        snapshot = registry.discovery_snapshot("lan")
        assert snapshot is not None
        assert snapshot.prefill_tok_per_sec == {"big-model": 3000.0}

    def test_an_endpoint_nothing_probed_is_still_allowed_to_report(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        """Never probed is not the same as probed and dead."""
        registry = self._registry(tmp_path)
        registry._discovery.cache.store(result(URLS["lan"], "big-model"))
        assert registry.discovery_snapshot("lan") is not None
