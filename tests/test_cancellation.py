"""Cancelling the actor must end the actor, not just the turn inside it.

Awaiting a task cancels that task when the waiter is cancelled, so the turn always
stopped. What did not stop was the actor: `_run_turn` caught the `CancelledError`,
published `TurnCancelled` and returned normally, so `_run` looped back to
`await self._commands.get()` and sat there in state `cancelling`, alive. `stop()` then
timed out after ten seconds on every shutdown and `Runtime.aclose()` went on to close the
database underneath it.

The two cases are told apart by the cancel token, which `_cancel_turn` sets and nothing
else does -- `task.done()` is True either way.
"""

from __future__ import annotations

import asyncio

import pytest

from ramp.session.actor import SessionActor


class TestTheActorDoesNotOrphanItsTurn:
    async def test_cancelling_the_actor_ends_the_actor(self) -> None:
        """The bug: it ended the turn, published, and carried on consuming commands."""
        started = asyncio.Event()
        stopped = asyncio.Event()

        async def slow_turn(actor: SessionActor, prompt: str) -> None:
            started.set()
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                stopped.set()
                raise

        actor = SessionActor("s1", slow_turn)
        actor.start()
        await actor.prompt("go")
        await asyncio.wait_for(started.wait(), timeout=5)

        assert actor._task is not None
        actor._task.cancel()
        await asyncio.wait_for(
            asyncio.gather(actor._task, return_exceptions=True), timeout=5
        )

        assert stopped.is_set(), "the turn should stop"
        assert actor._task.done(), "the actor swallowed its own cancellation"
        assert actor._task.cancelled()

    async def test_no_turn_task_survives_the_actor(self) -> None:
        """The observable form: nothing of this session is still pending afterwards."""
        started = asyncio.Event()

        async def slow_turn(actor: SessionActor, prompt: str) -> None:
            started.set()
            await asyncio.sleep(30)

        actor = SessionActor("s2", slow_turn)
        actor.start()
        await actor.prompt("go")
        await asyncio.wait_for(started.wait(), timeout=5)

        assert actor._task is not None
        actor._task.cancel()
        await asyncio.gather(actor._task, return_exceptions=True)
        await asyncio.sleep(0)

        leaked = [
            t for t in asyncio.all_tasks()
            if not t.done() and (t.get_name().startswith(("turn-s2", "session-s2")))
        ]
        assert not leaked, f"tasks still running after cancellation: {leaked}"

    async def test_cancelling_the_turn_leaves_the_actor_alive(self) -> None:
        """The other half: a per-turn cancel must not take the actor down with it."""
        started = asyncio.Event()

        async def slow_turn(actor: SessionActor, prompt: str) -> None:
            started.set()
            await asyncio.sleep(30)

        actor = SessionActor("s3", slow_turn)
        actor.start()
        await actor.prompt("go")
        await asyncio.wait_for(started.wait(), timeout=5)

        await actor.request_cancel()
        await asyncio.sleep(0.05)

        assert actor._task is not None and not actor._task.done(), (
            "cancelling one turn must not end the session"
        )
        await actor.stop()

    async def test_stop_waits_for_a_task_it_had_to_cancel(self) -> None:
        """A cancelled task that is never awaited is still pending when the loop closes."""
        unwound = asyncio.Event()

        async def stubborn(actor: SessionActor, prompt: str) -> None:
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                unwound.set()
                raise

        actor = SessionActor("s4", stubborn)
        actor.start()
        await actor.prompt("go")
        await asyncio.sleep(0.05)

        await asyncio.wait_for(actor.stop(), timeout=15)

        assert unwound.is_set()
        leaked = [t for t in asyncio.all_tasks() if not t.done() and "s4" in t.get_name()]
        assert not leaked, f"still pending after stop(): {leaked}"
