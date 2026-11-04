"""Ranking endpoints into roles.

Pure functions over scan results, so every case here is a table with no network in it.
The seed data is this network as it actually is, measured -- three vLLM boxes with
262,144 / 65,536 / 163,840 context windows and decode speeds within 30% of each other,
which is exactly the shape where a naive "biggest wins" rule assigns all three roles to
one machine and calls it parallelism.
"""

from __future__ import annotations

from ramp.provider.assign import (
    ROLES,
    SUBAGENT_CONTEXT_FLOOR,
    candidates,
    name_for,
    names_for,
    stale_refs,
    suggest,
)
from ramp.provider.cache import DiscoveryResult
from ramp.provider.endpoint import ModelInfo

BIG = "http://192.0.2.24:8000"
SMALL = "http://192.0.2.30:8000"
MID = "http://192.0.2.39:8000"

CONFIGURED = {"lan": BIG, "lan2": SMALL}


def endpoint(address: str, model: str, context: int, speed: float | None = None) -> DiscoveryResult:
    return DiscoveryResult(
        address=address,
        healthy=True,
        models=[ModelInfo(id=f"/app/models/{model}", context_window=context, owned_by="vllm")],
        server="vllm",
        tokens_per_sec={f"/app/models/{model}": speed} if speed is not None else {},
    )


def the_network() -> list[DiscoveryResult]:
    """What `waive scan --bench` returns here, measured."""
    return [
        endpoint(BIG, "unsloth--Qwen3.8-27B-NVFP4", 262144, 78.7),
        endpoint(SMALL, "unsloth--Qwen3.8-27B-NVFP4", 65536, 69.5),
        endpoint(MID, "cyankiwi--Qwen3.8-27B-AWQ-INT4", 163840, 61.6),
    ]


class TestHostedIsNeverAssigned:
    """A configured hosted provider's listing is hundreds of models and the largest
    window on the internet is always one of them. A scan made a free OpenRouter model
    `main` on a machine with four local boxes, and every role's backup chain carried
    428 hosted refs. The pool is local by construction now."""

    def test_the_largest_window_on_the_internet_does_not_take_main(self) -> None:
        results = [
            *the_network(),
            DiscoveryResult(
                address="https://openrouter.ai/api",
                healthy=True,
                server="openai",
                models=[
                    ModelInfo(id="meta/muse-spark-1.3", context_window=1_048_576),
                    ModelInfo(id="ling-3.0-flash-sante:free", context_window=2_000_000),
                ],
            ),
        ]
        tree = suggest(results, {"openrouter": "https://openrouter.ai/api"})
        every_ref = [ref for chain in tree.values() for ref in chain.refs]
        assert every_ref, "the local boxes are still assigned"
        assert not any(ref.startswith("openrouter/") for ref in every_ref)
        assert not tree["main"].refs[0].startswith("openrouter/")

    def test_candidates_are_local_only(self) -> None:
        hosted = DiscoveryResult(
            address="https://api.openai.com", healthy=True,
            models=[ModelInfo(id="gpt-x", context_window=400_000)],
        )
        pool = candidates([*the_network(), hosted])
        assert all(c.address != "https://api.openai.com" for c in pool)
        assert len(pool) == 3


class TestNaming:
    def test_a_configured_name_always_wins(self) -> None:
        """Renaming an endpoint invalidates every ref pointing at it."""
        assert name_for(BIG, CONFIGURED) == "lan"
        assert name_for(SMALL, CONFIGURED) == "lan2"

    def test_an_unknown_endpoint_is_named_after_its_address(self) -> None:
        assert name_for(MID, CONFIGURED) == "lan39"

    def test_loopback_is_local(self) -> None:
        assert name_for("http://127.0.0.1:8000") == "local"
        assert name_for("http://localhost:11434") == "local"

    def test_a_hostname_keeps_its_first_label(self) -> None:
        assert name_for("http://workstation.lan:8000") == "workstation"

    def test_a_second_port_on_a_named_host_gets_the_port_appended(self) -> None:
        """vLLM on :8000 and llama.cpp on :8080 are one machine, two endpoints.

        The bare name made both of them `lan42`: role refs pointed at the llama.cpp
        model while merge_list saw the name as already configured and never wrote the
        second URL, so every session resolved the refs against the wrong port.
        """
        taken = {"lan42": "http://192.0.2.42:8000"}
        assert name_for("http://192.0.2.42:8000", taken) == "lan42"
        assert name_for("http://192.0.2.42:8080", taken) == "lan42-8080"

    def test_a_batch_names_two_unconfigured_ports_distinctly(self) -> None:
        """Configured collisions aside, two fresh ports on one host must differ too."""
        both = ["http://10.0.0.7:8080", "http://10.0.0.7:8000"]
        assert names_for(both) == {
            "http://10.0.0.7:8000": "lan7",
            "http://10.0.0.7:8080": "lan7-8080",
        }

    def test_batch_naming_does_not_depend_on_input_order(self) -> None:
        """The scan table, the entries and the role refs each name the batch alone."""
        both = ["http://10.0.0.7:8080", "http://10.0.0.7:8000"]
        assert names_for(both) == names_for(list(reversed(both)))

    def test_candidates_on_two_ports_of_one_host_get_distinct_refs(self) -> None:
        """The live shape of the bug: a scan of one machine serving two engines."""
        results = [
            endpoint("http://192.0.2.42:8000", "old-vllm-model", 131072),
            DiscoveryResult(
                address="http://192.0.2.42:8080",
                healthy=True,
                models=[ModelInfo(id="qwen-flash", context_window=261888, owned_by="llamacpp")],
                server="llama.cpp",
                tokens_per_sec={},
            ),
        ]
        found = candidates(results, {"lan42": "http://192.0.2.42:8000"})
        assert {c.provider for c in found} == {"lan42", "lan42-8080"}


class TestRefs:
    def test_the_short_name_is_used_when_it_is_unambiguous(self) -> None:
        """vLLM ids are absolute paths, so `provider/id` gives `lan//app/models/...`.

        It resolves -- `resolve_model_ref` splits on the first slash only -- but nobody
        would type it, and config is read by people.
        """
        [candidate] = candidates([the_network()[0]], CONFIGURED)
        assert candidate.ref == "lan/unsloth--Qwen3.8-27B-NVFP4"

    def test_a_collision_falls_back_to_the_full_id(self) -> None:
        clash = DiscoveryResult(
            address=BIG,
            healthy=True,
            models=[
                ModelInfo(id="/v1/qwen", context_window=65536),
                ModelInfo(id="/v2/qwen", context_window=65536),
            ],
        )
        assert {c.ref for c in candidates([clash], CONFIGURED)} == {
            "lan//v1/qwen",
            "lan//v2/qwen",
        }


class TestSuggestion:
    def test_main_takes_the_largest_window(self) -> None:
        """It is the role that runs long enough to run out."""
        tree = suggest(the_network(), CONFIGURED)
        assert tree["main"].primary == "lan/unsloth--Qwen3.8-27B-NVFP4"
        assert "262,144" in tree["main"].reason

    def test_subagent_lands_on_a_different_box_from_main(self) -> None:
        """The measured throughput knee belongs to one server, so a subagent sharing the
        orchestrator's endpoint is a queue rather than parallelism."""
        tree = suggest(the_network(), CONFIGURED)
        assert tree["subagent"].primary != tree["main"].primary
        assert not tree["subagent"].primary.startswith("lan/")

    def test_main_and_subagent_never_share_an_endpoint_when_they_need_not(self) -> None:
        """Spreading is worth real throughput -- but only where it is free.

        This used to assert all three roles land on different endpoints. That was wrong:
        `mechanical` summarises main's transcript, so it must sit on an endpoint whose
        window can hold it. On this network only one box can, so mechanical correctly
        shares with main. Parallelism for subagents is the spread that actually pays.
        """
        tree = suggest(the_network(), CONFIGURED)
        assert tree["main"].primary != tree["subagent"].primary

    def test_mechanical_spreads_when_a_second_box_also_fits(self) -> None:
        net = [
            endpoint(BIG, "a", 262144, 70.0),
            endpoint(MID, "b", 262144, 88.0),
            endpoint(SMALL, "c", 262144, 60.0),
        ]
        tree = suggest(net, CONFIGURED)
        assert len({c.primary for c in tree.values()}) == 3

    def test_every_role_can_fail_over_to_every_other_model(self) -> None:
        """A backup list that stops short leaves a role dead with a live endpoint idle.

        This is the assertion that caught the first version: narrowing the pool to pick a
        primary also narrowed what the role was allowed to fall back to, and `mechanical`
        shipped with a chain of one.
        """
        tree = suggest(the_network(), CONFIGURED)
        every = {c.ref for c in candidates(the_network(), CONFIGURED)}

        for role in ROLES:
            assert set(tree[role].refs) == every, role
            assert len(tree[role].refs) == len(set(tree[role].refs)), f"{role} repeats"

    def test_each_role_orders_its_backups_differently(self) -> None:
        """Otherwise there is no reason for a chain per role."""
        tree = suggest(the_network(), CONFIGURED)
        assert tree["main"].refs != tree["subagent"].refs

    def test_a_single_endpoint_still_gets_every_role(self) -> None:
        """Refusing to assign is worse than assigning to the only thing there is."""
        tree = suggest([the_network()[0]], CONFIGURED)

        assert all(tree[role].primary == "lan/unsloth--Qwen3.8-27B-NVFP4" for role in ROLES)
        assert "queue behind the orchestrator" in tree["subagent"].reason

    def test_nothing_reachable_is_empty_rather_than_an_exception(self) -> None:
        tree = suggest([], CONFIGURED)
        assert all(tree[role].primary is None for role in ROLES)

    def test_an_unhealthy_endpoint_is_never_a_candidate(self) -> None:
        dead = DiscoveryResult(address=MID, healthy=False, error="refused")
        tree = suggest([*the_network()[:1], dead], CONFIGURED)
        assert all("lan39" not in ref for chain in tree.values() for ref in chain.refs)

    def test_a_tiny_model_is_skipped_unless_it_is_all_there_is(self) -> None:
        tiny = endpoint("http://10.0.0.9:8000", "toy", 4096, 200.0)
        tree = suggest([*the_network(), tiny], CONFIGURED)
        assert all("toy" not in ref for chain in tree.values() for ref in chain.refs)

        alone = suggest([tiny], CONFIGURED)
        assert alone["main"].primary == "lan9/toy"

    def test_an_unbenchmarked_model_does_not_outrank_a_measured_one(self) -> None:
        """Missing data must sort last, not first.

        Three endpoints, not two: with two, the winner of `main` takes one of them and
        the endpoint-diversity rule hands `subagent` the only survivor, whatever its
        speed. That is correct behaviour and it hides this one.
        """
        unknown = endpoint("http://10.0.0.9:8000", "mystery", 65536)
        tree = suggest([the_network()[0], the_network()[1], unknown], CONFIGURED)

        assert tree["main"].primary == "lan/unsloth--Qwen3.8-27B-NVFP4"
        assert tree["subagent"].primary == "lan2/unsloth--Qwen3.8-27B-NVFP4"
        assert tree["subagent"].refs[-1] == "lan9/mystery", "unmeasured sorts last"

    def test_the_subagent_floor_is_a_preference_not_a_veto(self) -> None:
        small_only = [endpoint("http://10.0.0.9:8000", "compact", 32768, 90.0)]
        assert SUBAGENT_CONTEXT_FLOOR > 32768
        assert suggest(small_only, CONFIGURED)["subagent"].primary == "lan9/compact"

    def test_bench_noise_does_not_decide_a_placement(self) -> None:
        """The same endpoint benched 69.5, 78, 82, 83 and 87 tok/s across five scans.

        Ranking on the raw figure let that swing choose which machine ran subagents, so
        the proposal an operator is asked to approve changed between runs. Within a band
        the context window decides instead, which is stable and means something.
        """
        fast_small = endpoint(SMALL, "small", 65536, 78.0)
        slow_big = endpoint(MID, "big", 163840, 76.0)
        big = endpoint(BIG, "huge", 262144, 79.0)

        tree = suggest([big, fast_small, slow_big], CONFIGURED)
        assert tree["subagent"].primary == "lan39/big", "same band -- context breaks it"

    def test_a_real_speed_difference_still_wins(self) -> None:
        """Banding must not flatten everything; 2x is not noise."""
        slow_big = endpoint(MID, "big", 163840, 20.0)
        fast_small = endpoint(SMALL, "small", 65536, 80.0)
        big = endpoint(BIG, "huge", 262144, 79.0)

        tree = suggest([big, fast_small, slow_big], CONFIGURED)
        assert tree["subagent"].primary == "lan2/small"

    def test_mechanical_must_hold_what_main_produces(self) -> None:
        """Shipped broken: `mechanical` was ranked onto the *smallest* window because
        the work is "small". Its input is main's transcript, so a 65,536 box summarising
        for a 262,144 orchestrator fails on every attempt once the session passes 65k --
        which a real session did, 273 times in 52 minutes.
        """
        tree = suggest(the_network(), CONFIGURED)
        main_ctx = 262144
        mech = tree["mechanical"].primary

        by_ref = {c.ref: c for c in candidates(the_network(), CONFIGURED)}
        assert by_ref[mech].context_window >= main_ctx, tree["mechanical"].reason

    def test_mechanical_prefers_speed_among_those_that_fit(self) -> None:
        big_slow = endpoint(BIG, "slow", 262144, 40.0)
        big_fast = endpoint(MID, "fast", 262144, 90.0)
        tree = suggest([big_slow, big_fast], CONFIGURED)
        assert tree["mechanical"].primary == "lan39/fast"

    def test_when_nothing_fits_it_says_so_rather_than_failing(self) -> None:
        """A small network still gets a mechanical model -- with a warning, not silence."""
        net = [endpoint(BIG, "huge", 262144, 70.0), endpoint(SMALL, "small", 65536, 90.0)]
        tree = suggest(net, CONFIGURED)
        if tree["mechanical"].primary == "lan2/small":
            assert "trimmed" in tree["mechanical"].reason

    def test_the_suggestion_is_deterministic(self) -> None:
        """It is written to a config file; the same scan must produce the same tree."""
        assert suggest(the_network(), CONFIGURED) == suggest(the_network(), CONFIGURED)


class TestStaleRefs:
    def test_a_ref_naming_a_model_the_endpoint_dropped_is_reported(self) -> None:
        """The live case: `fallback_chain: [lan2/qwen3.6-27b]` against a box that has
        served Qwen3.8 for months. Only ever exercised once the primary has failed."""
        [complaint] = stale_refs(["lan2/qwen3.6-27b"], the_network(), CONFIGURED)

        assert "lan2/qwen3.6-27b" in complaint
        assert "unsloth--Qwen3.8-27B-NVFP4" in complaint, "name what it does serve"

    def test_a_correct_ref_is_silent(self) -> None:
        assert stale_refs(["lan/unsloth--Qwen3.8-27B-NVFP4"], the_network(), CONFIGURED) == []

    def test_the_full_id_resolves_as_well_as_the_short_name(self) -> None:
        assert stale_refs(["lan//app/models/unsloth--Qwen3.8-27B-NVFP4"],
                          the_network(), CONFIGURED) == []

    def test_an_unreachable_endpoint_is_not_accused(self) -> None:
        """It cannot be checked, and "down right now" is not "misconfigured"."""
        assert stale_refs(["lan3/anything"], the_network(), CONFIGURED) == []


class TestAllRefsHonoursSupersession:
    """`_all_refs` feeds `stale_refs`, and it must only name routing that is in force.

    The false alarm this pins: a `roles:` config with a stale ref left in the
    superseded `fallback_chain` printed `✗ lan2/qwen3.6-27b` on every scan, for a ref
    the router would never resolve.
    """

    def _config(self, **model: object):
        from ramp.config.schema import Config

        return Config(model=model)  # type: ignore[arg-type]

    def _refs(self, config) -> list[str]:
        from ramp.cli.main import _all_refs

        return _all_refs(config)

    def test_a_superseded_fallback_ref_is_not_reported(self) -> None:
        config = self._config(
            roles={
                "main": ["lan/good"],
                "subagent": ["lan/good"],
                "mechanical": ["lan/good"],
            },
            fallback_chain=["lan2/qwen3.6-27b"],
        )
        assert "lan2/qwen3.6-27b" not in self._refs(config)
        assert "lan/good" in self._refs(config)

    def test_a_stale_ref_inside_roles_is_still_reported(self) -> None:
        config = self._config(roles={"main": ["lan/good", "lan2/stale"]})
        assert "lan2/stale" in self._refs(config)

    def test_a_legacy_config_still_checks_its_fallback_chain(self) -> None:
        """No `roles:` block -- the old keys ARE the routing, so they are checked."""
        config = self._config(default="lan/good", fallback_chain=["lan2/old"])
        refs = self._refs(config)
        assert "lan/good" in refs
        assert "lan2/old" in refs

    def test_refs_are_deduplicated(self) -> None:
        config = self._config(
            roles={"main": ["lan/a"], "subagent": ["lan/a"], "mechanical": ["lan/a"]}
        )
        assert self._refs(config) == ["lan/a"]


class TestSubagentRotation:
    """Which refs may receive round-robined subagents. Prefill decides, not decode:
    measured 2026-09-01, the AWQ box decodes in-band and prefills 3-4x slower, and
    rotating onto it made a 3-goal fan-out slower than queueing on one box."""

    @staticmethod
    def _lookup(table: dict[str, tuple[float | None, int]]):  # type: ignore[no-untyped-def]
        return lambda ref: table.get(ref, (None, 0))

    def test_the_measured_network_rotates_across_the_nvfp4_boxes_only(self) -> None:
        from ramp.provider.assign import subagent_rotation

        chain = ["lan2/nvfp4", "lan/nvfp4", "lan39/awq"]
        pool = subagent_rotation(
            chain,
            self._lookup({
                "lan2/nvfp4": (6200.0, 65536),   # measured 2.7s for ~17k tokens
                "lan/nvfp4": (4800.0, 262144),   # 3.5s
                "lan39/awq": (1550.0, 163840),   # 10.8s -- excluded
            }),
        )
        assert pool == ["lan2/nvfp4", "lan/nvfp4"]

    def test_a_mildly_slower_box_stays_in_the_pool(self) -> None:
        """The two good boxes differ by ~23% and must rotate together -- the reason
        the rule is fraction-of-fastest, not SPEED_BAND's 10% quantisation."""
        from ramp.provider.assign import subagent_rotation

        pool = subagent_rotation(
            ["a/m", "b/m"],
            self._lookup({"a/m": (5000.0, 100000), "b/m": (3900.0, 100000)}),
        )
        assert pool == ["a/m", "b/m"]

    def test_the_context_floor_is_hard_here(self) -> None:
        """Unlike ranking, where floors are preferences: a rotated-onto box is chosen
        at runtime with nobody watching, so 'all there is' never applies."""
        from ramp.provider.assign import subagent_rotation

        pool = subagent_rotation(
            ["a/m", "b/m"],
            self._lookup({"a/m": (5000.0, 100000), "b/m": (6000.0, 32768)}),
        )
        assert pool == ["a/m"]

    def test_no_prefill_data_means_no_rotation(self) -> None:
        """Never rotate blind: the chain head alone is the pre-rotation behaviour."""
        from ramp.provider.assign import subagent_rotation

        pool = subagent_rotation(["a/m", "b/m"], self._lookup({}))
        assert pool == ["a/m"]

    def test_chain_order_is_preserved(self) -> None:
        from ramp.provider.assign import subagent_rotation

        pool = subagent_rotation(
            ["b/m", "a/m"],
            self._lookup({"a/m": (5000.0, 100000), "b/m": (4900.0, 100000)}),
        )
        assert pool == ["b/m", "a/m"]

    def test_an_empty_chain_is_an_empty_pool(self) -> None:
        from ramp.provider.assign import subagent_rotation

        assert subagent_rotation([], self._lookup({})) == []


class TestPrefillLeadsTheSubagentOrder:
    def test_a_slow_prefill_box_sorts_last_however_well_it_decodes(self) -> None:
        results = the_network()
        # Give every box a prefill figure: the AWQ box decodes respectably but
        # prefills at a quarter of the speed.
        results[0].prefill_tok_per_sec = {"/app/models/unsloth--Qwen3.8-27B-NVFP4": 4800.0}
        results[1].prefill_tok_per_sec = {"/app/models/unsloth--Qwen3.8-27B-NVFP4": 6200.0}
        results[2].prefill_tok_per_sec = {"/app/models/cyankiwi--Qwen3.8-27B-AWQ-INT4": 1550.0}
        chains = suggest(results, CONFIGURED)
        assert chains["subagent"].refs[-1].startswith("192.0.2.39/") or (
            "AWQ" in chains["subagent"].refs[-1]
        )
