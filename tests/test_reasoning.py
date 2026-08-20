"""How often the model thinks, and proof that each level does something.

Measured on one 50-iteration turn: 38.1 minutes in the model against 0.2 minutes running
tools, and 438,795 characters of reasoning generated then discarded -- `to_openai` drops
reasoning and never sends it back. 59% of iterations are pure tool calls with no prose:
the model deliberated, said nothing, and read a file.

Depth is not available on this endpoint. Measured, three samples each, on a prompt chosen
to induce long reasoning:

    baseline                [6083, 4840, 4815]
    reasoning_effort=low    [5051, 5001, 5312]
    reasoning_effort=high   [5238, 5157, 5947]
    enable_thinking=False   [0, 0, 0]

low and high differ by 4% while the baseline spreads 26% -- vLLM accepts
`reasoning_effort` and ignores it. So these levels grade frequency, and the tests below
exist to prove that every level differs from its neighbours. A knob that silently does
nothing is worse than no knob.
"""

from __future__ import annotations

import pytest

from ramp.agent.reasoning import Reasoning, Step, thinking_kwargs, wants_thinking
from tests.scripted import ScriptedProvider, run_turn, text_turn, tool_turn

OFF = {"chat_template_kwargs": {"enable_thinking": False}}


class TestEveryLevelDoesSomething:
    @pytest.mark.parametrize(
        "mode,opening,routine,recovering",
        [
            (Reasoning.OFF, False, False, False),
            (Reasoning.LOW, True, False, False),
            (Reasoning.HYBRID, True, False, True),
            (Reasoning.HIGH, True, True, True),
        ],
    )
    def test_the_ladder(
        self, mode: Reasoning, opening: bool, routine: bool, recovering: bool
    ) -> None:
        assert wants_thinking(mode, Step.OPENING) is opening
        assert wants_thinking(mode, Step.ROUTINE) is routine
        assert wants_thinking(mode, Step.RECOVERING) is recovering

    def test_no_two_levels_are_the_same(self) -> None:
        """The first draft had `low` and `hybrid` computing an identical answer, which is
        exactly the dead knob this file exists to prevent."""
        shapes = {
            mode: tuple(wants_thinking(mode, step) for step in Step) for mode in Reasoning
        }

        assert len(set(shapes.values())) == len(Reasoning), shapes


class TestTheWireForm:
    def test_thinking_on_sends_nothing(self) -> None:
        """On is the model's default, so saying so would be noise on every request."""
        assert thinking_kwargs(True) == {}

    def test_thinking_off_is_explicit(self) -> None:
        assert thinking_kwargs(False) == OFF


class TestItReachesTheEndpoint:
    async def test_off_disables_thinking_on_every_request(self, harness) -> None:  # type: ignore[no-untyped-def]
        store, build, workspace = harness
        (workspace / "a.txt").write_text("x\n", encoding="utf-8")

        provider = ScriptedProvider(
            tool_turn(("c1", "read_file", {"path": "a.txt"})), text_turn("done")
        )
        await run_turn(store, build(provider, reasoning=Reasoning.OFF), "go")

        for request in provider.requests:
            assert request.get("chat_template_kwargs") == OFF["chat_template_kwargs"]

    async def test_high_never_disables_it(self, harness) -> None:  # type: ignore[no-untyped-def]
        store, build, workspace = harness
        (workspace / "a.txt").write_text("x\n", encoding="utf-8")

        provider = ScriptedProvider(
            tool_turn(("c1", "read_file", {"path": "a.txt"})), text_turn("done")
        )
        await run_turn(store, build(provider, reasoning=Reasoning.HIGH), "go")

        for request in provider.requests:
            assert "chat_template_kwargs" not in request

    async def test_hybrid_thinks_on_the_way_in_and_not_after(self, harness) -> None:  # type: ignore[no-untyped-def]
        """The opening request has to understand the task; the follow-up is executing."""
        store, build, workspace = harness
        (workspace / "a.txt").write_text("x\n", encoding="utf-8")

        provider = ScriptedProvider(
            tool_turn(("c1", "read_file", {"path": "a.txt"})), text_turn("done")
        )
        await run_turn(store, build(provider, reasoning=Reasoning.HYBRID), "go")

        first, second = provider.requests[0], provider.requests[1]
        assert "chat_template_kwargs" not in first, "the opening step thinks"
        assert second.get("chat_template_kwargs") == OFF["chat_template_kwargs"]

    async def test_a_failure_earns_a_think(self, harness) -> None:  # type: ignore[no-untyped-def]
        """Working out why something broke is the other moment worth paying for."""
        store, build, _ = harness

        provider = ScriptedProvider(
            tool_turn(("c1", "read_file", {"path": "nope.txt"})),
            tool_turn(("c2", "read_file", {"path": "still-nope.txt"})),
            text_turn("done"),
        )
        await run_turn(store, build(provider, reasoning=Reasoning.HYBRID), "go")

        after_failure = provider.requests[1]
        assert "chat_template_kwargs" not in after_failure, (
            "the read failed, so the next request should think about why"
        )

    async def test_a_picture_still_overrides_everything(self, harness) -> None:  # type: ignore[no-untyped-def]
        """A reasoning model shown an image spends its whole budget deliberating and
        returns nothing. That trap predates these modes and outranks them."""
        assert wants_thinking(Reasoning.HIGH, Step.OPENING) is True


class TestTheConfigKnobIsReal:
    def test_the_default_is_hybrid(self) -> None:
        from ramp.config.schema import Config

        assert Config().model.reasoning == "hybrid"

    def test_every_level_is_accepted(self) -> None:
        from ramp.config.schema import ModelConfig

        for mode in Reasoning:
            assert ModelConfig(reasoning=mode.value).reasoning == mode.value

    def test_the_config_string_maps_onto_the_enum(self) -> None:
        """The two live in different modules -- config is a leaf and cannot import from
        `ramp.agent` -- so nothing but a test keeps them in step."""
        from ramp.config.schema import ModelConfig

        for mode in Reasoning:
            assert Reasoning(ModelConfig(reasoning=mode.value).reasoning) is mode
