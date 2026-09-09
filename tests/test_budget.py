"""One place that answers "does this fit?".

Before this, every send site answered for itself and most did not ask. The measurable
consequence: `count_context` counted the system prompt and the messages but not the tool
schemas, which are 3,415 tokens against ramp's own tool set and ride on every request.
A threshold set at 85% of a 65,536 window was therefore firing at an effective 90%, and a
live session logged 273 context overflows in 52 minutes.
"""

from __future__ import annotations

import json

import pytest

from ramp.session import budget as budgeting
from ramp.session.budget import (
    MIN_RESPONSE,
    TEMPLATE_OVERHEAD,
    Budget,
    measure,
    schema_tokens,
    trim_to_fit,
)
from ramp.session.message import Message, Role


def history(n: int, size: int = 200) -> list[Message]:
    return [
        Message(id=i, role=Role.USER if i % 2 == 0 else Role.ASSISTANT, content="x" * size)
        for i in range(n)
    ]


def fake_tools(n: int = 19) -> list[dict]:
    return [
        {"type": "function", "function": {
            "name": f"tool_{i}", "description": "d" * 200,
            "parameters": {"type": "object", "properties": {
                "path": {"type": "string", "description": "p" * 100}}}}}
        for i in range(n)
    ]


@pytest.mark.asyncio
class TestTheAccounting:
    async def test_tool_schemas_are_counted(self) -> None:
        """The omission that caused the overflow storm."""
        without = await measure(window=65536, messages=history(10))
        with_tools = await measure(window=65536, messages=history(10), tools=fake_tools())

        assert with_tools.parts["tools"] > 0
        assert with_tools.used > without.used

    async def test_schema_cost_is_material_against_a_small_window(self) -> None:
        """Not a rounding error: ramp's real schemas measure 3,415 tokens."""
        cost = await schema_tokens(fake_tools())
        assert cost > 2000, cost
        assert cost / 65536 > 0.03

    async def test_no_tools_costs_nothing(self) -> None:
        assert await schema_tokens(None) == 0
        assert await schema_tokens([]) == 0

    async def test_an_exact_schema_count_is_preferred_and_cached(self) -> None:
        """The tool set is fixed for a session, so this is counted once, not per turn.
        Estimating overshot the real payload by 42% -- slack taken from the conversation.
        """
        calls = 0

        async def counter(_text: str) -> int:
            nonlocal calls
            calls += 1
            return 3415

        tools = fake_tools(7)
        first = await schema_tokens(tools, counter)
        second = await schema_tokens(tools, counter)

        assert first == second == 3415
        assert calls == 1, "the second call should have hit the cache"

    async def test_the_note_is_counted(self) -> None:
        """It is appended at the send site, after the old measurement had finished."""
        plain = await measure(window=65536, messages=history(4))
        noted = await measure(window=65536, messages=history(4), note="n" * 4000)
        assert noted.used > plain.used

    async def test_the_response_is_reserved_not_merely_hoped_for(self) -> None:
        b = await measure(window=10_000, messages=history(2), reserve=4000)
        assert b.capacity == 6000
        assert b.window - b.capacity == 4000

    async def test_hidden_messages_do_not_count(self) -> None:
        msgs = history(6)
        msgs[0].hidden = True
        visible = await measure(window=65536, messages=msgs[1:])
        withhidden = await measure(window=65536, messages=msgs)
        assert visible.parts["conversation"] == withhidden.parts["conversation"]

    async def test_an_exact_count_is_marked_as_one(self) -> None:
        async def counter(_text: str) -> int:
            return 1234

        b = await measure(window=65536, messages=history(4), counter=counter)
        assert b.measured is True
        assert b.parts["conversation"] == 1234

    async def test_a_counter_that_declines_falls_back_to_an_estimate(self) -> None:
        async def counter(_text: str) -> None:
            return None

        b = await measure(window=65536, messages=history(4), counter=counter)
        assert b.measured is False
        assert b.parts["conversation"] > 0


@pytest.mark.asyncio
class TestFitting:
    async def test_a_request_that_overflows_does_not_fit(self) -> None:
        """The exact arithmetic from the live failure: 61,537 + 4,000 vs 65,536."""
        async def counter(_text: str) -> int:
            return 61537

        b = await measure(window=65536, messages=history(4), reserve=4000, counter=counter)
        assert not b.fits()

    async def test_the_same_request_fits_in_a_larger_window(self) -> None:
        async def counter(_text: str) -> int:
            return 61537

        b = await measure(window=262144, messages=history(4), reserve=4000, counter=counter)
        assert b.fits()

    async def test_template_overhead_is_charged(self) -> None:
        """The failure overshot by exactly one token, so 'close enough' is not."""
        async def counter(_text: str) -> int:
            return 100

        b = await measure(window=10_000, messages=history(2), counter=counter)
        assert b.used == 100 + TEMPLATE_OVERHEAD

    async def test_describe_names_what_filled_the_window(self) -> None:
        b = await measure(window=65536, messages=history(20), tools=fake_tools())
        text = b.describe()
        assert "tools" in text and "conversation" in text and "reserve" in text

    async def test_it_still_produces_the_usage_the_ui_consumes(self) -> None:
        b = await measure(window=65536, messages=history(4))
        usage = b.usage()
        assert usage.window == 65536
        assert usage.used == b.used
        assert 0.0 <= usage.fraction <= 1.0


class TestTrimming:
    def test_a_fitting_request_is_left_alone(self) -> None:
        msgs = history(10)
        b = Budget(window=65536, parts={"conversation": 100})
        kept, dropped = trim_to_fit(msgs, b)
        assert dropped == []
        assert kept == msgs

    def test_the_oldest_go_first(self) -> None:
        msgs = history(20, size=4000)
        b = Budget(window=10_000, reserve=MIN_RESPONSE, parts={"conversation": 20_000})
        kept, dropped = trim_to_fit(msgs, b)

        assert len(dropped) > 0
        assert kept[-1] is msgs[-1], "the newest must survive"
        assert msgs[0] not in kept

    def test_the_current_exchange_is_never_trimmed(self) -> None:
        """Trimming it produces an answer to a question nobody asked."""
        msgs = history(20, size=40_000)
        b = Budget(window=1000, reserve=500, parts={"conversation": 500_000})
        kept, _ = trim_to_fit(msgs, b, keep_recent=4)
        assert kept[-4:] == msgs[-4:]

    def test_it_refuses_to_empty_the_conversation(self) -> None:
        msgs = history(3)
        b = Budget(window=100, reserve=50, parts={"conversation": 10_000})
        kept, dropped = trim_to_fit(msgs, b, keep_recent=4)
        assert dropped == []
        assert kept == msgs

    def test_nothing_to_measure_means_nothing_to_trim(self) -> None:
        msgs = history(10)
        b = Budget(window=100, reserve=50, parts={})
        kept, dropped = trim_to_fit(msgs, b)
        assert dropped == []
        assert kept == msgs


class TestItReplacesTheOldUnderCount:
    @pytest.mark.asyncio
    async def test_the_threshold_now_reflects_what_is_sent(self) -> None:
        """An 85% limit computed without the schemas was really firing at ~94%.

        Same conversation, same window: including the schemas moves it over the line,
        which is the entire point.
        """
        async def counter(_text: str) -> int:
            return 53_000

        window, threshold = 65536, 0.85
        without = await measure(window=window, messages=history(4), counter=counter)
        with_tools = await measure(
            window=window, messages=history(4), tools=fake_tools(), counter=counter
        )

        assert not without.over(threshold), "the old accounting saw room"
        assert with_tools.over(threshold), "the real request is over the line"

    @pytest.mark.asyncio
    async def test_the_schema_estimate_tracks_payload_size(self) -> None:
        small = await schema_tokens(fake_tools(2))
        large = await schema_tokens(fake_tools(19))
        assert large > small * 4

    @pytest.mark.asyncio
    async def test_schemas_are_costed_from_compact_json(self) -> None:
        """Whitespace in a debug dump is not tokens on the wire."""
        tools = fake_tools(3)
        compact = len(json.dumps(tools, separators=(",", ":")))
        pretty = len(json.dumps(tools, indent=2))
        assert compact < pretty
        assert await schema_tokens(tools) < pretty


class TestTheServersRefusal:
    """After the endpoint refuses a request the local count said would fit."""

    def test_assume_over_makes_a_fitting_budget_trimmable(self) -> None:
        msgs = history(20, size=400)
        fitting = Budget(window=65536, parts={"conversation": 8000})
        assert fitting.fits()
        over = fitting.assume_over(500)
        assert over.remaining == -500
        kept, dropped = trim_to_fit(msgs, over)
        assert dropped and len(kept) >= 4

    def test_the_servers_numbers_set_the_shortfall(self) -> None:
        from ramp.session.budget import TEMPLATE_OVERHEAD, overflow_shortfall

        detail = (
            "This model's maximum context length is 65536 tokens. However, you requested "
            "66000 tokens (62000 in the messages, 4000 in the completion)."
        )
        assert overflow_shortfall(detail, used=50000) == 66000 - 65536 + TEMPLATE_OVERHEAD
        vllm = "Input length (70000) exceeds model's maximum context length (65536)"
        assert overflow_shortfall(vllm, used=50000) == 70000 - 65536 + TEMPLATE_OVERHEAD

    def test_an_unparseable_message_falls_back_to_a_tenth(self) -> None:
        from ramp.session.budget import overflow_shortfall

        assert overflow_shortfall("nope", used=50000) == 5000
        assert overflow_shortfall("", used=3) == 1


class TestAnchoredMeasurement:
    """`/tokenize` used to be handed the whole transcript on every iteration.

    The provider already counted that history and reported `usage.prompt_tokens`, so
    the anchor keeps the number and costs only what arrived since. It fails closed:
    anything that rewrites history invalidates it, because an anchor that has quietly
    stopped describing the transcript under-counts, and under-counting the window is
    how a session ends up one token over, forever.
    """

    async def _counted(self, seen: list[str]):  # type: ignore[no-untyped-def]
        async def counter(text: str) -> int:
            seen.append(text)
            return len(text) // 4
        return counter

    async def test_only_the_new_tail_is_counted(self) -> None:
        history = [
            Message(role=Role.USER, id=1, content="a" * 400),
            Message(role=Role.ASSISTANT, id=2, content="b" * 400),
            Message(role=Role.USER, id=3, content="c" * 40),
        ]
        seen: list[str] = []
        anchor = budgeting.Anchor(
            tokens=1_000, covers=2, fingerprint=budgeting.fingerprint(history, 2)
        )

        result = await budgeting.measure(
            window=100_000, messages=history, counter=await self._counted(seen),
            anchor=anchor,
        )

        assert result.parts["conversation"] > 1_000
        body = seen[0]
        assert "c" * 40 in body
        assert "a" * 400 not in body, "the anchored prefix is not re-sent to /tokenize"

    async def test_a_rewritten_prefix_drops_the_anchor(self) -> None:
        """A stub, a trim or a compaction changes what the anchor described."""
        history = [
            Message(role=Role.TOOL, id=1, tool_call_id="c1", content="a" * 400),
            Message(role=Role.ASSISTANT, id=2, content="b" * 400),
        ]
        anchor = budgeting.Anchor(
            tokens=1_000, covers=2, fingerprint=budgeting.fingerprint(history, 2)
        )
        history[0].stub = "[terminal -- 400 chars omitted. session_search]"

        seen: list[str] = []
        result = await budgeting.measure(
            window=100_000, messages=history, counter=await self._counted(seen),
            anchor=anchor,
        )

        # Counted afresh, so the total is the real size of the rewritten transcript
        # rather than the stale anchor plus a tail.
        assert result.parts["conversation"] < 1_000
        assert len(seen) == 1 and "assistant: " in seen[0], "the whole thing recounted"

    async def test_no_anchor_counts_everything(self) -> None:
        history = [Message(role=Role.USER, id=1, content="a" * 400)]
        seen: list[str] = []
        await budgeting.measure(
            window=100_000, messages=history, counter=await self._counted(seen)
        )
        assert "a" * 400 in seen[0]
