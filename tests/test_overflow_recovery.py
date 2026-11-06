"""The endpoint refuses a request the local count said would fit.

`CONTEXT_OVERFLOW` was classified and then nothing reacted: the turn ended with the
error. Now the loop makes room once -- compaction when there is an engine, else a
trim sized by the server's own numbers -- and sends again exactly once. Never after
output has started, never twice in a turn. Every case here goes through the real
endpoint and the real SSE parser with scripted bytes.
"""

from __future__ import annotations

from ramp.agent.compaction import CompactionEngine
from ramp.error.types import LLMError, LLMErrorKind
from ramp.session import events as ev
from ramp.session.message import Message, Role
from tests.scripted import (
    OVERFLOW_400,
    ScriptedProvider,
    in_stream_error,
    refusal,
    run_turn,
    text_turn,
)


def seed(n: int = 20) -> list[Message]:
    return [
        Message(role=Role.USER if i % 2 == 0 else Role.ASSISTANT, content=f"filler {i} " * 60)
        for i in range(n)
    ]


async def summarise(_system: str, _transcript: str) -> str:
    # Long enough to pass the engine's floor of four characters per replaced message.
    return "**Goal:** keep going\n\n" + "Earlier turns were filler exchanged to grow the history. " * 6


async def broken(_system: str, _transcript: str) -> str:
    raise RuntimeError("the summariser is down")


def complete(events: list) -> ev.TurnComplete | None:  # type: ignore[type-arg]
    return next((e for e in events if isinstance(e, ev.TurnComplete)), None)


def error(events: list) -> ev.ErrorEvent | None:  # type: ignore[type-arg]
    return next((e for e in events if isinstance(e, ev.ErrorEvent)), None)


def warnings(events: list) -> list[str]:  # type: ignore[type-arg]
    return [e.text for e in events if isinstance(e, ev.StatusEvent) and e.level == "warning"]


class TestRecovery:
    async def test_a_400_overflow_compacts_once_and_retries(self, harness) -> None:  # type: ignore[no-untyped-def]
        store, build, _ = harness
        provider = ScriptedProvider(OVERFLOW_400, text_turn("recovered"))
        loop = build(provider, compaction=CompactionEngine(summarizer=summarise, threshold=0.85))

        events = await run_turn(store, loop, "carry on", seed=seed())

        assert complete(events) is not None and complete(events).text == "recovered"  # type: ignore[union-attr]
        assert provider.turns == 2
        assert any(isinstance(e, ev.CompactionEvent) for e in events)
        assert any("overflow" in w for w in warnings(events))
        assert len(provider.requests[1]["messages"]) < len(provider.requests[0]["messages"])

    async def test_without_a_compaction_engine_the_oldest_messages_are_trimmed(self, harness) -> None:  # type: ignore[no-untyped-def]
        store, build, _ = harness
        provider = ScriptedProvider(OVERFLOW_400, text_turn("recovered"))

        events = await run_turn(store, build(provider), "carry on", seed=seed())

        assert complete(events) is not None
        assert len(provider.requests[1]["messages"]) < len(provider.requests[0]["messages"])
        stored = await store.get_messages("s1")
        assert any("were dropped to fit" in (m.content or "") for m in stored)

    async def test_compaction_that_frees_nothing_falls_back_to_trimming(self, harness) -> None:  # type: ignore[no-untyped-def]
        store, build, _ = harness
        provider = ScriptedProvider(OVERFLOW_400, text_turn("recovered"))
        loop = build(provider, compaction=CompactionEngine(summarizer=broken, threshold=0.85))

        events = await run_turn(store, loop, "carry on", seed=seed())

        assert complete(events) is not None
        assert any("dropped" in w for w in warnings(events))
        assert provider.turns == 2

    async def test_a_second_overflow_in_the_same_turn_is_surfaced(self, harness) -> None:  # type: ignore[no-untyped-def]
        store, build, _ = harness
        provider = ScriptedProvider(OVERFLOW_400, OVERFLOW_400, text_turn("never"))

        events = await run_turn(store, build(provider), "carry on", seed=seed())

        failure = error(events)
        assert failure is not None and isinstance(failure.error, LLMError)
        assert failure.error.kind is LLMErrorKind.CONTEXT_OVERFLOW
        assert provider.turns == 2, "the third body is never requested"

    async def test_nothing_to_free_means_no_retry(self, harness) -> None:  # type: ignore[no-untyped-def]
        """One message of history: the trim keeps the last four, so nothing can go."""
        store, build, _ = harness
        provider = ScriptedProvider(OVERFLOW_400, text_turn("never"))

        events = await run_turn(store, build(provider), "carry on")

        assert error(events) is not None
        assert provider.turns == 1

    async def test_recovery_is_not_attempted_after_output_started(self, harness) -> None:  # type: ignore[no-untyped-def]
        store, build, _ = harness
        provider = ScriptedProvider(
            in_stream_error("the request exceeds the available context size", after_text="partial"),
            text_turn("never"),
        )

        events = await run_turn(store, build(provider), "carry on", seed=seed())

        failure = error(events)
        assert failure is not None and isinstance(failure.error, LLMError)
        assert failure.error.kind is LLMErrorKind.CONTEXT_OVERFLOW
        assert provider.turns == 1

    async def test_the_flag_is_per_turn(self, harness) -> None:  # type: ignore[no-untyped-def]
        store, build, _ = harness
        provider = ScriptedProvider(OVERFLOW_400, text_turn("one"), OVERFLOW_400, text_turn("two"))
        loop = build(provider)

        first = await run_turn(store, loop, "first", session_id="s1", seed=seed())
        second = await run_turn(store, loop, "second", session_id="s2", seed=seed())

        assert complete(first) is not None and complete(first).text == "one"  # type: ignore[union-attr]
        assert complete(second) is not None and complete(second).text == "two"  # type: ignore[union-attr]
        assert provider.turns == 4


class TestTheReplySizeIsWhatOverflowed:
    """A request now asks for the free room, and a count that ran low can make prompt
    plus reply too big while the prompt alone fits. Compacting would cost the
    conversation for nothing; asking for the reserve is free."""

    REPLY_TOO_BIG = refusal(
        400,
        '{"object":"error","message":"This model\'s maximum context length is 100000 tokens. '
        "However, you requested 110000 tokens (20000 in the messages, 90000 in the completion). "
        'Please reduce the length of the messages or completion.","type":"BadRequestError"}',
    )

    async def test_it_retries_smaller_without_compacting(self, harness) -> None:  # type: ignore[no-untyped-def]
        store, build, _ = harness
        provider = ScriptedProvider(self.REPLY_TOO_BIG, text_turn("fits now"))
        calls: list[str] = []

        async def counting(system: str, transcript: str) -> str:
            calls.append(transcript)
            return await summarise(system, transcript)

        loop = build(provider, compaction=CompactionEngine(summarizer=counting, threshold=0.85))
        events = await run_turn(store, loop, "carry on", seed=seed())

        done = complete(events)
        assert done is not None and done.text == "fits now"
        assert any("smaller one" in w for w in warnings(events)), warnings(events)
        assert not calls, "the conversation was compacted for a reply-size refusal"
        first, second = provider.requests[0]["max_tokens"], provider.requests[1]["max_tokens"]
        assert second < first

    def test_the_numbers_are_read_from_the_refusal(self) -> None:
        from ramp.error.classifier import stated_prompt, stated_window

        text = (
            "This model's maximum context length is 100,000 tokens. However, you requested "
            "110000 tokens (20000 in the messages, 90000 in the completion)."
        )
        assert stated_window(text) == 100_000
        assert stated_prompt(text) == 20_000
        assert stated_prompt("prompt is too long") is None


class TestRateLimitThroughTheLoop:
    async def test_a_rate_limited_turn_waits_as_told_then_succeeds(self, harness) -> None:  # type: ignore[no-untyped-def]
        store, build, _ = harness
        provider = ScriptedProvider(refusal(429, "slow", **{"Retry-After": "0"}), text_turn("ok"))

        events = await run_turn(store, build(provider), "go")

        assert complete(events) is not None and complete(events).text == "ok"  # type: ignore[union-attr]
        assert provider.turns == 2
