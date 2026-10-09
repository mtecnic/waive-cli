"""Session actor -- one asyncio task owning one session's state (ARCH.md §4).

Commands arrive on a queue; events go out on another. The actor owns its history and
its cancellation token, so there are no locks anywhere in the design. If a mutex ever
seems necessary around session state, the actor boundary has been violated.

Cancellation is a single event owned here and passed *into* the turn. The previous
implementation constructed ``asyncio.Event()`` inline at the call site, so the event
the actor set and the event the loop watched were different objects and Ctrl-C did
nothing.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Callable, Coroutine
from dataclasses import dataclass, field
from typing import Any

from ramp.session.events import ErrorEvent, SessionEvent, TurnCancelled
from ramp.util.log import get_logger

log = get_logger(__name__)


@dataclass(slots=True)
class Prompt:
    text: str


@dataclass(slots=True)
class Cancel:
    reason: str = "cancelled by user"


@dataclass(slots=True)
class Shutdown:
    pass


SessionCommand = Prompt | Cancel | Shutdown

# Runs one turn. Receives the actor (for its cancel token and publish) and the prompt.
TurnRunner = Callable[["SessionActor", str], Coroutine[Any, Any, None]]


@dataclass(slots=True)
class TurnHandle:
    """The state of the turn currently in flight."""

    cancel: asyncio.Event = field(default_factory=asyncio.Event)
    #: What stopped it, when something did -- "cancelled by user (esc)". Kept with the
    #: token so the turn's record says it, not just that it happened.
    cancel_reason: str = "cancelled by user"
    task: asyncio.Task[Any] | None = None


class SessionActor:
    """Serialises work for one session and publishes typed events."""

    def __init__(
        self,
        session_id: str,
        runner: TurnRunner,
        *,
        queue_size: int = 64,
    ) -> None:
        self.session_id = session_id
        self._runner = runner
        self._commands: asyncio.Queue[SessionCommand] = asyncio.Queue()
        self._events: asyncio.Queue[SessionEvent | None] = asyncio.Queue(queue_size)
        self._turn = TurnHandle()
        self._task: asyncio.Task[None] | None = None
        self._running = False

    # --- lifecycle -----------------------------------------------------------------

    def start(self) -> None:
        if self._task is None:
            self._running = True
            self._task = asyncio.create_task(self._run(), name=f"session-{self.session_id}")

    async def stop(self) -> None:
        if self._task is None:
            return
        await self._commands.put(Shutdown())
        try:
            await asyncio.wait_for(self._task, timeout=10.0)
        except TimeoutError:
            log.warning("session %s did not shut down cleanly; cancelling", self.session_id)
            self._task.cancel()
            # Awaited, not just cancelled. Dropping the reference to a task that has not
            # finished unwinding leaves it pending when the loop closes -- "Task was
            # destroyed but it is pending" -- and any cleanup it still owed never runs.
            await asyncio.gather(self._task, return_exceptions=True)
        finally:
            self._task = None
            self._running = False

    @property
    def busy(self) -> bool:
        return self._turn.task is not None and not self._turn.task.done()

    # --- commands ------------------------------------------------------------------

    async def send(self, command: SessionCommand) -> None:
        await self._commands.put(command)

    async def prompt(self, text: str) -> None:
        await self.send(Prompt(text))

    async def request_cancel(self, reason: str = "cancelled by user") -> None:
        """Signal the in-flight turn to stop.

        Sets the token synchronously as well as queueing the command, so cancellation
        takes effect even while the actor is blocked inside a turn.
        """
        self._turn.cancel_reason = reason
        self._turn.cancel.set()
        await self.send(Cancel(reason))

    @property
    def cancel_reason(self) -> str:
        """What the in-flight turn was cancelled by, once it was."""
        return self._turn.cancel_reason

    @property
    def cancel_token(self) -> asyncio.Event:
        """The event a turn must poll. Owned here, never reconstructed elsewhere."""
        return self._turn.cancel

    @property
    def cancelled(self) -> bool:
        return self._turn.cancel.is_set()

    # --- events --------------------------------------------------------------------

    async def publish(self, event: SessionEvent) -> None:
        await self._events.put(event)

    def publish_nowait(self, event: SessionEvent) -> None:
        """Publish without awaiting, dropping the event if the consumer is behind.

        Used for high-frequency token deltas, where dropping a frame is better than
        stalling generation on a slow renderer.
        """
        try:
            self._events.put_nowait(event)
        except asyncio.QueueFull:
            log.debug("event queue full; dropping %s", type(event).__name__)

    async def _publish_bounded(self, event: SessionEvent, timeout: float = 2.0) -> None:
        """Publish on a teardown path, where blocking forever is not an option.

        `publish` blocks deliberately -- backpressure is what stops a fast turn
        outrunning a slow renderer. This one is different: it is reached from inside a
        `CancelledError` handler, on the same shutdown path that cancelled the turn, and
        an await started there gets no second cancellation to rescue it. If the consumer
        has gone the queue never drains and the actor never finishes.

        Bounded rather than dropped outright, so the event still lands when the consumer
        is merely behind instead of absent.
        """
        try:
            await asyncio.wait_for(self._events.put(event), timeout=timeout)
        except TimeoutError:
            log.debug(
                "dropped %s: nothing is draining the event queue", type(event).__name__
            )

    def _close_events(self) -> None:
        """Tell the consumer no more events are coming, without ever blocking.

        This runs in `_run`'s `finally`, which is reached *because* the task was
        cancelled -- and an await started there gets no second cancellation to rescue it.
        The queue is bounded and the consumer that drains it is the first thing to go at
        shutdown, so a blocking `put` here is a deadlock with a full stack of reasons to
        happen. Observed live: the actor sat in `put(None)` forever, its task was left
        pending, and the process stayed alive holding the terminal after Textual had
        already restored the screen -- shell prompt back, nothing accepting input.

        If the queue is full the oldest event is dropped to make room. Nobody is reading
        it, and the sentinel is the only one that still means anything.
        """
        try:
            self._events.put_nowait(None)
            return
        except asyncio.QueueFull:
            pass

        with contextlib.suppress(asyncio.QueueEmpty):
            self._events.get_nowait()
        with contextlib.suppress(asyncio.QueueFull):
            self._events.put_nowait(None)

    async def events(self) -> AsyncIterator[SessionEvent]:
        """Consume events until the actor shuts down."""
        while True:
            event = await self._events.get()
            if event is None:
                return
            yield event

    # --- main loop -----------------------------------------------------------------

    async def _run(self) -> None:
        try:
            while True:
                command = await self._commands.get()

                if isinstance(command, Shutdown):
                    await self._cancel_turn("shutting down")
                    return

                if isinstance(command, Cancel):
                    await self._cancel_turn(command.reason)
                    continue

                if isinstance(command, Prompt):
                    await self._run_turn(command.text)
        finally:
            self._running = False
            self._close_events()

    async def _run_turn(self, text: str) -> None:
        # Fresh token per turn: a cancel from a previous turn must not pre-cancel
        # the next one.
        self._turn = TurnHandle()
        task: asyncio.Task[None] = asyncio.create_task(
            self._runner(self, text), name=f"turn-{self.session_id}"
        )
        self._turn.task = task

        try:
            await task
        except asyncio.CancelledError:
            # Whose cancellation was it? Awaiting a task cancels that task when the
            # waiter is cancelled, so the turn stops either way and `task.done()` cannot
            # tell the two apart. The token can: `_cancel_turn` sets it before cancelling,
            # and nothing else does.
            #
            # Treating both as "the turn was cancelled" meant the actor swallowed its own
            # cancellation and went back to `await self._commands.get()` -- alive, in
            # state `cancelling`, never exiting. `stop()` then timed out after ten
            # seconds on every shutdown, and `Runtime.aclose()` proceeded to close the
            # database with the actor still holding it.
            if not self._turn.cancel.is_set():
                raise
            await self._publish_bounded(TurnCancelled(self.session_id))
        except Exception as exc:
            log.exception("turn failed in session %s", self.session_id)
            await self._publish_bounded(ErrorEvent(exc))
        finally:
            self._turn.task = None

    async def _cancel_turn(self, reason: str) -> None:
        self._turn.cancel.set()
        task = self._turn.task
        if task is None or task.done():
            return

        # Give the turn a moment to notice the token and unwind cleanly, so tool
        # results already computed still get recorded.
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=2.0)
        except TimeoutError:
            log.info("turn did not stop on request; cancelling hard")
            task.cancel()
            with_suppress = asyncio.gather(task, return_exceptions=True)
            await with_suppress
        except asyncio.CancelledError:
            # Cancelled while waiting for the turn to notice. `shield` kept `task` alive
            # through it, so it has to be stopped explicitly and the cancellation passed
            # on -- otherwise shutdown continues with the turn still running.
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            raise
        except Exception:
            log.exception("turn failed while being cancelled in %s", self.session_id)
        finally:
            # Third instance of the same trap: a `finally` on the shutdown path, so the
            # consumer may already be gone and a blocking put would never return.
            await self._publish_bounded(TurnCancelled(self.session_id, reason))
