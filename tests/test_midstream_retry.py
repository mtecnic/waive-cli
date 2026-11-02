"""A stream that dies after output began is resampled, not the end of the turn.

The provider layer will not fail over once output reached the caller -- that would
splice two answers -- and said "let the loop retry cleanly". Nothing did: one dropped
connection mid-answer ended the turn. Same scripted harness as the overflow tests.
"""

from __future__ import annotations

from ramp.agent.loop import MIDSTREAM_RETRIES
from ramp.session import events as ev
from tests.scripted import ScriptedProvider, in_stream_error, run_turn, text_turn

DROPPED = "upstream connection reset by peer"


def complete(events: list) -> ev.TurnComplete | None:  # type: ignore[type-arg]
    return next((e for e in events if isinstance(e, ev.TurnComplete)), None)


async def test_a_dropped_stream_is_sent_again_and_the_turn_completes(harness) -> None:  # type: ignore[no-untyped-def]
    store, build, _ = harness
    provider = ScriptedProvider(in_stream_error(DROPPED, after_text="half an ans"), text_turn("the whole answer"))

    events = await run_turn(store, build(provider), "go")

    done = complete(events)
    assert done is not None and done.text == "the whole answer"
    assert provider.turns == 2
    assert any(
        isinstance(e, ev.StatusEvent) and "mid-answer" in e.text for e in events
    ), "the user is told the partial answer was discarded"
    stored = [m.content for m in await store.get_messages("s1")]
    assert not any("half an ans" in (c or "") and "whole" not in (c or "") for c in stored)


async def test_it_gives_up_after_the_retry_budget(harness) -> None:  # type: ignore[no-untyped-def]
    store, build, _ = harness
    bodies = [in_stream_error(DROPPED, after_text="x") for _ in range(MIDSTREAM_RETRIES + 1)]
    provider = ScriptedProvider(*bodies, text_turn("never reached"))

    events = await run_turn(store, build(provider), "go")

    assert complete(events) is None
    assert any(isinstance(e, ev.ErrorEvent) for e in events)
    assert provider.turns == MIDSTREAM_RETRIES + 1
