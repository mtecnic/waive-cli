"""Compaction summaries are validated, not merely non-empty.

The regression this file exists for: five real compactions replaced 237-388 messages
with a first-person continuation sentence — the model read the transcript and simply
carried on. `if summary.strip()` accepted all five. One fired nine minutes before the
user wrote that they wanted to quit.
"""

from __future__ import annotations

from ramp.agent.compaction import (
    SUMMARY_MARKER,
    CompactionEngine,
    CompactionTrigger,
    validate_summary,
)
from ramp.session.message import Message, Role

#: Verbatim from session 0ea498559ddd4daf, 2026-08-26 03:35:46, covering 332 messages.
THE_REAL_GARBAGE = "Let me verify the final state of the code and run the full gate."

GOOD = "**Goal:** " + "Fix the sailing model; touched src/sim/sailing.ts. " * 20


def messages(n: int) -> list[Message]:
    return [
        Message(id=i, role=Role.USER if i % 2 == 0 else Role.ASSISTANT, content=f"m{i}")
        for i in range(n)
    ]


class TestValidateSummary:
    def test_the_real_world_garbage_is_rejected(self) -> None:
        reason = validate_summary(THE_REAL_GARBAGE, messages_covered=332)
        assert reason is not None
        assert SUMMARY_MARKER in reason or "chars" in reason

    def test_a_genuine_structured_summary_passes(self) -> None:
        assert validate_summary(GOOD, messages_covered=100) is None

    def test_a_preamble_before_the_marker_is_tolerated(self) -> None:
        assert validate_summary("Here is the summary:\n\n" + GOOD, 50) is None

    def test_the_floor_scales_with_coverage(self) -> None:
        short = "**Goal:** fix it. " * 12  # ~216 chars
        assert validate_summary(short, messages_covered=20) is None
        assert validate_summary(short, messages_covered=200) is not None

    def test_empty_fails(self) -> None:
        assert validate_summary("", messages_covered=10) is not None


class TestCheckedRetry:
    async def test_garbage_then_good_costs_exactly_two_calls(self) -> None:
        calls: list[str] = []

        async def summariser(_instructions: str, payload: str) -> str:
            calls.append(payload)
            return THE_REAL_GARBAGE if len(calls) == 1 else GOOD

        engine = CompactionEngine(summarizer=summariser, threshold=0.85)
        outcome = await engine.compact(messages(40), CompactionTrigger.PRESSURE)
        assert outcome.performed
        assert len(calls) == 2
        assert "not a summary" in calls[1], "the retry must carry the nudge"

    async def test_persistent_garbage_reports_honest_non_performance(self) -> None:
        async def summariser(_instructions: str, _payload: str) -> str:
            return THE_REAL_GARBAGE

        engine = CompactionEngine(summarizer=summariser, threshold=0.85)
        outcome = await engine.compact(messages(40), CompactionTrigger.PRESSURE)
        assert not outcome.performed
        assert "rejected" in outcome.reason

    async def test_good_summary_costs_one_call(self) -> None:
        calls = 0

        async def summariser(_instructions: str, _payload: str) -> str:
            nonlocal calls
            calls += 1
            return GOOD

        engine = CompactionEngine(summarizer=summariser, threshold=0.85)
        outcome = await engine.compact(messages(40), CompactionTrigger.PRESSURE)
        assert outcome.performed and calls == 1

    async def test_the_trailer_restates_the_instruction_after_the_transcript(self) -> None:
        payloads: list[str] = []

        async def summariser(_instructions: str, payload: str) -> str:
            payloads.append(payload)
            return GOOD

        engine = CompactionEngine(summarizer=summariser, threshold=0.85)
        await engine.compact(messages(40), CompactionTrigger.PRESSURE)
        assert payloads[0].rstrip().endswith("beginning with **Goal:**]")


class TestRollingUpdate:
    async def test_updates_carry_no_already_covered_content(self) -> None:
        """After the first full summary, every prefix call is an UPDATE whose payload
        contains the cached summary plus only the delta."""
        payloads: list[tuple[str, str]] = []

        async def summariser(instructions: str, payload: str) -> str:
            payloads.append((instructions, payload))
            return GOOD

        engine = CompactionEngine(summarizer=summariser, threshold=0.85)
        base = messages(40)
        await engine._summarise_prefix(base)
        grown = [*base, *(
            Message(id=100 + i, role=Role.USER, content=f"NEWCONTENT{i}") for i in range(14)
        )]
        await engine._summarise_prefix(grown)

        assert len(payloads) == 2
        assert "Newer messages to fold in" in payloads[1][1]
        assert "m0" not in payloads[1][1], "covered content must not be re-sent"
        assert "NEWCONTENT3" in payloads[1][1]

    async def test_warm_cache_and_empty_tail_costs_zero_calls(self) -> None:
        calls = 0

        async def summariser(_instructions: str, _payload: str) -> str:
            nonlocal calls
            calls += 1
            return GOOD

        engine = CompactionEngine(summarizer=summariser, threshold=0.85, keep_recent=4)
        base = messages(40)
        await engine._summarise_prefix(base[:-4])  # cache covers everything but the tail
        calls_after_prefix = calls
        outcome = await engine.compact(base, CompactionTrigger.PRESSURE)
        assert outcome.performed
        assert calls == calls_after_prefix, "the validated cache is reused verbatim"

    async def test_a_rejected_update_keeps_the_previous_cache(self) -> None:
        state = {"good": True}

        async def summariser(_instructions: str, _payload: str) -> str:
            return GOOD if state["good"] else THE_REAL_GARBAGE

        engine = CompactionEngine(summarizer=summariser, threshold=0.85)
        base = messages(40)
        await engine._summarise_prefix(base)
        cached = engine._prefix_summary
        state["good"] = False
        grown = [*base, *(Message(id=100 + i, role=Role.USER, content="x") for i in range(14))]
        await engine._summarise_prefix(grown)
        assert engine._prefix_summary == cached, "garbage must not replace a good cache"


class TestTheSummaryKeepsScratchPointers:
    def test_scratch_paths_are_asked_for_verbatim(self) -> None:
        """After compaction the only route back to a parked note is its exact path."""
        from ramp.agent.compaction import SUMMARY_PROMPT, UPDATE_PROMPT

        assert "scratch-directory paths, verbatim" in SUMMARY_PROMPT
        assert "scratch paths verbatim" in UPDATE_PROMPT

