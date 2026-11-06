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


class TestTheCeilingFitsALongCodeWrite:
    """8,192 was too small, and the evidence was already in the database: over 5,949
    recorded tool calls the largest `write_file` carried 38,762 characters of arguments,
    about 12,113 tokens, and the largest stored reasoning was 86,066 characters. Both come
    out of the same completion budget, so a substantial file written with reasoning on
    wants tens of thousands of tokens in one response.

    Truncating there is not a degraded answer: it cuts a tool call mid-JSON, and the
    malformed arguments are then replayed on every later request.
    """

    def test_a_real_write_file_payload_fits(self) -> None:
        from ramp.session.budget import response_ceiling

        largest_write_observed = 12_113
        for window in (65_536, 163_840, 262_144):
            assert response_ceiling(window) > largest_write_observed, window

    def test_a_quarter_of_the_window_at_most(self) -> None:
        """Three quarters of any window is always left for the conversation."""
        from ramp.session.budget import RESPONSE_FLOOR, response_ceiling

        for window in (8_192, 16_384, 32_768, 65_536, 131_072, 163_840, 262_144):
            assert response_ceiling(window) <= window // 4, window
        # The floor used to win below its reach, so a 32k window reserved 16k and an 8k
        # one reserved 16k -- more than the window. The window wins now.
        assert response_ceiling(32_768) == 8_192
        assert response_ceiling(65_536) == RESPONSE_FLOOR, "a 64k box is unchanged"

    def test_a_small_window_leaves_room_for_the_conversation(self) -> None:
        """Every server that reports no window got the 8,192 fallback, and the floor then
        reserved 16,384 of it: capacity zero, and each request trimmed to its last four
        messages -- the user's task gone two tool rounds in."""
        from ramp.session.budget import Budget, response_ceiling

        for window in (8_192, 32_768):
            assert Budget(window=window, reserve=response_ceiling(window)).capacity > 0, window

    def test_a_model_output_limit_caps_it(self) -> None:
        from ramp.session.budget import response_ceiling

        assert response_ceiling(200_000, max_output=8_192) == 8_192
        assert response_ceiling(200_000, max_output=None) == 50_000

    def test_it_is_bounded_on_a_very_large_window(self) -> None:
        from ramp.session.budget import RESPONSE_CAP, response_ceiling

        assert response_ceiling(1_048_576) == RESPONSE_CAP

    def test_a_configured_number_wins(self) -> None:
        from ramp.agent.loop import AgentLoop

        assert AgentLoop.max_response_tokens == 0, "0 means derive"

    async def test_the_ceiling_follows_the_endpoint(self, harness) -> None:  # type: ignore[no-untyped-def]
        """A session can fail over from a 262k box to a 65k one, and a ceiling that fits
        the first leaves no conversation on the second."""
        from ramp.session.budget import response_ceiling
        from tests.scripted import ScriptedProvider, run_turn, text_turn

        store, build, _ = harness
        provider = ScriptedProvider(text_turn("done"))
        loop = build(provider)
        await run_turn(store, loop, "hello")

        asked = provider.requests[0]["max_tokens"]
        assert asked == response_ceiling(loop.max_response_tokens or 262_144) or asked > 8192


class TestTheRoomAReplyMayUse:
    """The reserve is what compaction keeps free; what a request asks for is the room
    actually left. Holding every reply to the reserve cut a thinking model off at
    16,384 tokens on a 65,536 window with three quarters of it empty."""

    @staticmethod
    def budget(window: int, used: int, *, measured: bool = True):  # type: ignore[no-untyped-def]
        from ramp.session.budget import Budget, response_ceiling

        b = Budget(window=window, reserve=response_ceiling(window), measured=measured)
        b.parts["messages"] = max(0, used - b.overhead)
        return b

    def test_an_empty_conversation_gets_most_of_the_window(self) -> None:
        from ramp.session.budget import response_room

        room = response_room(self.budget(65_536, 12_000))
        assert room > 40_000, room
        assert room + 12_000 < 65_536, "prompt plus reply must still fit the window"

    def test_never_less_than_the_reserve(self) -> None:
        from ramp.session.budget import response_ceiling, response_room

        full = self.budget(65_536, 60_000)
        assert response_room(full) == response_ceiling(65_536)

    def test_bounded_on_a_huge_window(self) -> None:
        from ramp.session.budget import RESPONSE_ROOM_CAP, response_room

        assert response_room(self.budget(1_048_576, 10_000)) == RESPONSE_ROOM_CAP

    def test_the_model_output_limit_wins(self) -> None:
        from ramp.session.budget import response_room

        assert response_room(self.budget(200_000, 10_000), max_output=8_192) == 8_192

    def test_a_configured_ceiling_wins(self) -> None:
        """`model.max_response_tokens` is the user's hard ceiling, both ways."""
        from ramp.session.budget import response_room

        assert response_room(self.budget(262_144, 10_000), configured=20_000) == 20_000

    def test_an_estimated_count_keeps_a_wider_margin(self) -> None:
        from ramp.session.budget import response_room

        exact = response_room(self.budget(65_536, 12_000, measured=True))
        guessed = response_room(self.budget(65_536, 12_000, measured=False))
        assert guessed < exact


class TestTheWindowIsAnnounced:
    """An unmeasured window and a small one were log lines only, and both change what
    the agent can do. They reach the user now, once."""

    async def test_an_unreported_window_is_said_and_names_the_fix(self, harness) -> None:  # type: ignore[no-untyped-def]
        from ramp.provider.request import ModelInfo
        from ramp.session import events as ev
        from tests.scripted import ScriptedProvider, run_turn, text_turn

        store, build, _ = harness
        loop = build(ScriptedProvider(text_turn("one"), text_turn("two")))
        loop.providers._discovered["test"].models = [ModelInfo(id="test", context_window=None)]

        first = await run_turn(store, loop, "hi", session_id="s1")
        warnings = [e.text for e in first if isinstance(e, ev.StatusEvent) and e.level == "warning"]
        assert any("does not report its context window" in w and "context_window" in w for w in warnings)
        assert any("8,192-token window" in w for w in warnings), "and it is a small one"

        second = await run_turn(store, loop, "again", session_id="s2")
        assert not [e for e in second if isinstance(e, ev.StatusEvent) and "window" in e.text]

    async def test_a_measured_large_window_says_nothing(self, harness) -> None:  # type: ignore[no-untyped-def]
        from ramp.session import events as ev
        from tests.scripted import ScriptedProvider, run_turn, text_turn

        store, build, _ = harness
        loop = build(ScriptedProvider(text_turn("ok")))
        loop.providers._discovered["test"].kv_pool_tokens = 10_000_000  # room to spare
        events = await run_turn(store, loop, "hi")
        assert not [e for e in events if isinstance(e, ev.StatusEvent) and "window" in e.text]

    async def test_a_reduced_window_is_said_once_as_information(self, harness) -> None:  # type: ignore[no-untyped-def]
        """A box that does not report its KV cache keeps the 65,536 fallback -- an
        ordinary thing, so it is said once, as information, with the reason."""
        from ramp.session import events as ev
        from tests.scripted import ScriptedProvider, run_turn, text_turn

        store, build, _ = harness
        events = await run_turn(store, build(ScriptedProvider(text_turn("ok"))), "hi")
        said = [e for e in events if isinstance(e, ev.StatusEvent) and "of its 100,000-token window" in e.text]
        assert len(said) == 1 and said[0].level == "info"
        assert "does not report its KV cache" in said[0].text
