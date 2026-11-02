"""A provider that serves recorded SSE **bytes**.

This is the seam ARCH.md requires and the previous implementation got wrong: its fake
sat *above* the SSE parser and yielded ready-made chunk objects, which is how three
parser bugs shipped. Everything here goes through httpx.MockTransport, so a turn built
with these helpers exercises the real endpoint code, the real parser and the real delta
assembler.

Shared rather than local to one test file because more than one module now needs to
drive a whole turn -- see ``tests/test_vision.py``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence

from ramp.agent.loop import AgentLoop
from ramp.session import events as ev
from ramp.session.actor import SessionActor
from ramp.session.message import Message
from ramp.session.store import SessionStore
from ramp.testing.scripted import (  # noqa: F401 -- re-exported for the test modules
    OVERFLOW_400,
    ScriptedProvider,
    chunk,
    in_stream_error,
    refusal,
    text_turn,
    tool_turn,
)


async def run_turn(
    store: SessionStore,
    loop: AgentLoop,
    prompt: str,
    session_id: str = "s1",
    seed: Sequence[Message] = (),
) -> list:
    """Run one turn through a real actor and collect its events.

    ``session_id`` is a parameter because a test that runs two turns against one store
    otherwise trips the sessions.id unique constraint -- which reads as a mysterious
    IntegrityError rather than "you asked for the same session twice". ``seed`` is
    history added before the prompt, for tests that need compaction or trimming to
    have something to work with.
    """
    session = await store.create_session(session_id=session_id)
    for message in seed:
        await store.add_message(session.id, message)
    collected: list = []

    actor = SessionActor(session.id, loop.run_turn)
    actor.start()

    async def drain() -> None:
        async for event in actor.events():
            collected.append(event)
            if isinstance(event, (ev.TurnComplete, ev.TurnCancelled, ev.ErrorEvent)):
                break

    task = asyncio.create_task(drain())
    await actor.prompt(prompt)
    await asyncio.wait_for(task, timeout=30)
    await actor.stop()
    return collected


async def until(
    condition: Callable[[], bool], *, timeout: float = 10.0, poll: float = 0.01
) -> None:
    """Wait for ``condition``, or fail saying it never held.

    Sleeping for a fixed duration and hoping enough happened is the commonest way a
    suite becomes untrustworthy: the number is tuned on an idle machine and the test
    fails on a busy one, so a real failure and a loaded CI box look identical. Waiting
    on the condition itself is both deterministic and faster -- it returns as soon as
    the thing is true rather than always paying the worst case.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if condition():
            return
        await asyncio.sleep(poll)
    raise AssertionError(f"condition never held within {timeout}s")
