"""Reasoning depth, and the response ceiling.

`reasoning_effort` is a Jinja template variable, so it only works inside
`chat_template_kwargs`. An earlier measurement in this repo put it at the top level of
the request body, read the difference through temperature noise, and concluded the
parameter was inert -- a conclusion that shaped the whole reasoning module. At
temperature 0 with a fixed seed against Qwen3.8-27B, every level produces a distinct
output: baseline 9,425 characters of reasoning, low 3,433, medium 5,284, high 9,216.
"""

from __future__ import annotations

from ramp.agent.reasoning import Effort, Reasoning, Step, thinking_kwargs, wants_thinking


class TestTheWireFormat:
    def test_effort_travels_inside_chat_template_kwargs(self) -> None:
        """Not at the top level. That reaches a different, weaker path."""
        assert thinking_kwargs(True, Effort.LOW) == {
            "chat_template_kwargs": {"reasoning_effort": "low"}
        }

    def test_every_level_has_a_distinct_wire_form(self) -> None:
        seen = {
            str(thinking_kwargs(True, level)) for level in Effort if level is not Effort.DEFAULT
        }
        assert len(seen) == 3

    def test_default_sends_nothing(self) -> None:
        """An empty extra keeps the request byte-identical to what it was, and keeps ramp
        out of the way of a template that spells the levels differently."""
        assert thinking_kwargs(True, Effort.DEFAULT) == {}

    def test_thinking_off_wins_over_effort(self) -> None:
        """Effort grades reasoning that is not going to happen."""
        assert thinking_kwargs(False, Effort.HIGH) == {
            "chat_template_kwargs": {"enable_thinking": False}
        }

    def test_one_block_carries_both_dials(self) -> None:
        """Two separate `chat_template_kwargs` keys in one request body would have the
        second overwrite the first."""
        for enabled in (True, False):
            for level in Effort:
                out = thinking_kwargs(enabled, level)
                assert list(out) in ([], ["chat_template_kwargs"])


class TestTheTwoDialsAreSeparate:
    def test_frequency_still_decides_whether_to_think(self) -> None:
        assert wants_thinking(Reasoning.OFF, Step.OPENING) is False
        assert wants_thinking(Reasoning.HIGH, Step.ROUTINE) is True
        assert wants_thinking(Reasoning.LOW, Step.ROUTINE) is False
        assert wants_thinking(Reasoning.HYBRID, Step.RECOVERING) is True

    def test_effort_does_not_change_whether(self) -> None:
        """A depth dial must not silently become a frequency dial."""
        for level in Effort:
            assert thinking_kwargs(True, level).get("chat_template_kwargs", {}).get(
                "enable_thinking"
            ) is None


class TestTheResponseCeiling:
    async def test_the_request_asks_for_what_the_budget_reserved(self, harness) -> None:  # type: ignore[no-untyped-def]
        """The budget always set room aside; the request never requested it, so the
        server applied its own default -- the entire remaining window."""
        from tests.scripted import ScriptedProvider, text_turn

        store, build, _ = harness
        provider = ScriptedProvider(text_turn("done"))
        loop = build(provider, max_response_tokens=1234)

        from tests.scripted import run_turn

        await run_turn(store, loop, "hello")

        assert provider.requests[0]["max_tokens"] == 1234

    async def test_effort_reaches_the_wire(self, harness) -> None:  # type: ignore[no-untyped-def]
        from tests.scripted import ScriptedProvider, run_turn, text_turn

        store, build, _ = harness
        provider = ScriptedProvider(text_turn("done"))
        loop = build(provider, effort=Effort.LOW)

        await run_turn(store, loop, "hello")

        assert provider.requests[0]["chat_template_kwargs"] == {"reasoning_effort": "low"}


class TestTheCommands:
    def test_both_dials_have_a_command(self) -> None:
        from ramp.tui.commands import COMMANDS

        assert COMMANDS.find("think") is not None
        assert COMMANDS.find("effort") is not None

    def test_reasoning_still_shows_the_last_answer(self) -> None:
        """The viewer predates this and keeps its name; the settings live elsewhere."""
        from ramp.tui.commands import COMMANDS

        command = COMMANDS.find("reasoning")
        assert command is not None
        assert "last answer" in command.summary
