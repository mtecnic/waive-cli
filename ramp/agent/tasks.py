"""Work that outlives the step that started it: background subagents, and the inbox
that carries their results -- and anything the user says mid-turn -- to the model.

`delegate` used to be awaited inside the turn. The orchestrator sent its subagents off
and then sat parked in `asyncio.gather` for as long as the slowest of them took, up to
five minutes, unable to do anything else or hear anything the user typed. With
`background: true` the subagents run as tasks owned by the *session*: the tool returns
at once, the turn carries on, and each result is delivered when it is ready.

**Delivery happens at one place only: the top of the loop's next iteration.** Tool
results are stored after the whole wave of calls finishes, so a message added while a
wave is running would land between an assistant's `tool_calls` and their results --
a pairing every provider enforces. The iteration boundary is the one moment nothing is
half-recorded. Steering messages from the user go through the same inbox for the same
reason.

A background *writer* is not landed when it finishes either. Its patch is applied at
that same boundary, never while the main agent is mid-edit, and a file that no longer
applies is saved instead of forced (`deliver`).

When no turn is running, a finished task wakes the session (`wake`), so its result is
not left waiting for the user's next message.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path

from ramp.agent import worktree
from ramp.agent.delegation import DelegationResult, DelegationTask, Delegator, render
from ramp.agent.notes import PREFIX
from ramp.session.message import Message, Role
from ramp.util.log import get_logger

log = get_logger(__name__)

#: What a woken session is told. The results themselves follow as their own messages.
WAKE_PROMPT = (
    f"{PREFIX} Background work finished while you were idle -- subagents, or a process "
    "you were watching; what happened follows. Act on it, and tell the user what it "
    "found, changed or printed."
)


@dataclass(slots=True)
class InboxItem:
    """One message waiting for the next step.

    ``resolve`` is for work that must happen at the boundary itself -- landing a
    background writer's patch -- and produces the message when it runs.
    """

    message: Message | None = None
    resolve: Callable[[], Awaitable[Message]] | None = None
    #: The status line shown when it is delivered.
    label: str = ""


class Inbox:
    """Messages for the model that arrived while it was busy."""

    def __init__(self) -> None:
        self._items: list[InboxItem] = []

    def put(self, item: InboxItem) -> None:
        self._items.append(item)

    def take(self) -> list[InboxItem]:
        items, self._items = self._items, []
        return items

    def __len__(self) -> int:
        return len(self._items)


def steer_message(text: str) -> Message:
    """What the user typed while the agent was working, as the model sees it.

    A real user message -- these are the user's own words -- marked so the model knows
    it arrived mid-task rather than as a new request after the last one finished.
    """
    return Message(role=Role.USER, content=f"(sent while you were working) {text}")


@dataclass(slots=True)
class Watch:
    """Something the model asked to be told about -- a background process printing a
    line, or exiting -- without waiting for it (`process` action='watch')."""

    id: str
    label: str
    future: asyncio.Task[str]
    started: float = field(default_factory=time.monotonic)

    @property
    def running(self) -> bool:
        return not self.future.done()

    def describe(self) -> str:
        if self.running:
            state = f"watching {time.monotonic() - self.started:.0f}s"
        elif self.future.cancelled():
            state = "stopped"
        else:
            state = "fired"
        return f"{self.id} [watch, {state}] {self.label[:100]}"


@dataclass(slots=True)
class BackgroundTask:
    id: str
    task: DelegationTask
    future: asyncio.Task[DelegationResult]
    started: float = field(default_factory=time.monotonic)
    result: DelegationResult | None = None
    #: Its result has been handed to the inbox.
    queued: bool = False

    @property
    def running(self) -> bool:
        return not self.future.done()

    def describe(self) -> str:
        if self.running:
            state = f"running {time.monotonic() - self.started:.0f}s"
        elif self.result is None:
            state = "stopped"
        elif not self.result.ok:
            state = f"failed: {self.result.error}"
        else:
            state = f"done in {self.result.seconds:.0f}s"
        kind = "writer" if self.task.write else "reader"
        return f"{self.id} [{kind}, {state}] {self.task.goal[:100]}"


class BackgroundTasks:
    """The session's background subagents.

    Owned by the session rather than a turn: a turn ending -- or being cancelled with
    esc -- does not stop them. `/tasks cancel`, a new session and shutdown do.
    """

    def __init__(
        self,
        inbox: Inbox,
        *,
        workdir: Path,
        scratch_dir: Path | None = None,
    ) -> None:
        self.inbox = inbox
        self.workdir = workdir
        self.scratch_dir = scratch_dir
        #: Called when a result is queued, so an idle session can be woken. Set by the
        #: runtime once the session's actor exists.
        self.wake: Callable[[], Awaitable[None]] | None = None
        self._tasks: dict[str, BackgroundTask] = {}
        self._watches: dict[str, Watch] = {}
        self._counter = 0
        self._watch_counter = 0
        self._cancel = asyncio.Event()
        self._wakers: set[asyncio.Task[None]] = set()
        #: Torn down: a result arriving after this is dropped with the session.
        self._closed = False

    # --- starting --------------------------------------------------------------------

    def start(self, delegator: Delegator, tasks: list[DelegationTask]) -> list[BackgroundTask]:
        """Start ``tasks`` without waiting for them. Writers do not land on finishing:
        their patch is applied when the result is delivered (`deliver`)."""
        started: list[BackgroundTask] = []
        for task in tasks:
            self._counter += 1
            task_id = f"t{self._counter}"
            if task.write:
                task.land = False
            future = asyncio.create_task(
                delegator.delegate(task, cancel=self._cancel), name=f"background-{task_id}"
            )
            record = BackgroundTask(id=task_id, task=task, future=future)
            self._tasks[task_id] = record
            future.add_done_callback(functools.partial(self._on_done, record))
            started.append(record)
        return started

    def _on_done(self, record: BackgroundTask, _future: object) -> None:
        self._finished(record)

    def _finished(self, record: BackgroundTask) -> None:
        if record.future.cancelled():
            record.result = DelegationResult(
                goal=record.task.goal, ok=False, write=record.task.write, error="cancelled"
            )
        else:
            exc = record.future.exception()
            record.result = record.future.result() if exc is None else DelegationResult(
                goal=record.task.goal, ok=False, write=record.task.write,
                error=f"{type(exc).__name__}: {exc}",
            )
        if self._closed:
            return
        record.queued = True
        self.inbox.put(InboxItem(
            resolve=functools.partial(self.deliver, record),
            label=f"background subagent {record.id} finished",
        ))
        self._wake()

    def _wake(self) -> None:
        if self.wake is not None:
            waker = asyncio.ensure_future(self.wake())
            self._wakers.add(waker)
            waker.add_done_callback(self._wakers.discard)

    # --- watching --------------------------------------------------------------------

    def watch(self, label: str, wait: Awaitable[str]) -> Watch:
        """Run ``wait`` without blocking anyone, and deliver what it returns.

        ``wait`` resolves to the sentence the model should read when the thing it is
        watching happens. It is delivered like a subagent's result -- at the next
        iteration, or by waking an idle session -- so a training run can be left to
        itself while the model does other work, or nothing at all.
        """
        self._watch_counter += 1
        watch_id = f"w{self._watch_counter}"
        future = asyncio.ensure_future(wait)
        record = Watch(id=watch_id, label=label, future=future)
        self._watches[watch_id] = record
        future.add_done_callback(functools.partial(self._watched, record))
        return record

    def _watched(self, record: Watch, _future: object) -> None:
        if record.future.cancelled() or self._closed:
            return
        exc = record.future.exception()
        text = record.future.result() if exc is None else (
            f"the watch on {record.label} failed: {type(exc).__name__}: {exc}"
        )
        self.inbox.put(InboxItem(
            message=Message(role=Role.USER, synthetic=True, content=f"{PREFIX} Watch {record.id}: {text}"),
            label=f"watch {record.id} fired",
        ))
        self._wake()

    @property
    def watches(self) -> list[Watch]:
        return list(self._watches.values())

    @property
    def watching(self) -> list[Watch]:
        return [w for w in self._watches.values() if w.running]

    def select_watches(self, ids: list[str] | None) -> list[Watch]:
        """The named watches, or every watch when ``ids`` is empty or ``["all"]``."""
        if not ids or ids == ["all"]:
            return self.watches
        return [w for i in ids if (w := self._watches.get(i)) is not None]

    async def unwatch(self, records: list[Watch]) -> int:
        """Stop ``records``; how many were still watching."""
        live = [r for r in records if r.running]
        for record in live:
            record.future.cancel()
        if live:
            await asyncio.gather(*(r.future for r in live), return_exceptions=True)
        return len(live)

    async def settle(self) -> None:
        """Wait, with nobody watching the screen, until there is something to deliver:
        every running subagent finished, or else the first watch fired."""
        if self.running:
            await self.wait(self.running, timeout=None)
            return
        pending = [w.future for w in self.watching]
        if pending:
            await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)

    # --- delivering ------------------------------------------------------------------

    async def deliver(self, record: BackgroundTask) -> Message:
        """The result as the model reads it, landing a writer's patch first."""
        result = record.result or DelegationResult(goal=record.task.goal, ok=False, error="lost")
        note = ""
        if result.ok and result.write and result.diff.strip():
            applied, skipped = await worktree.apply_patch(self.workdir, result.diff)
            result.files_changed = applied
            result.skipped = skipped
            if skipped:
                saved = self._save_patch(record.id, result.diff)
                if saved is not None:
                    note = (
                        f"\n\nThe whole patch is saved at {saved}; the files listed as not "
                        "applied changed in your tree meanwhile. Read the patch and apply "
                        "what still makes sense."
                    )
        body = render([result]) + note
        return Message(
            role=Role.USER,
            synthetic=True,
            content=f"{PREFIX} Background subagent {record.id} finished.\n\n{body}",
        )

    def _save_patch(self, task_id: str, patch: str) -> Path | None:
        if self.scratch_dir is None:
            return None
        try:
            self.scratch_dir.mkdir(parents=True, exist_ok=True)
            path = self.scratch_dir / f"background-{task_id}.patch"
            path.write_text(patch, encoding="utf-8")
            return path
        except OSError as exc:
            log.warning("could not save background patch %s: %s", task_id, exc)
            return None

    # --- inspecting and stopping -----------------------------------------------------

    @property
    def tasks(self) -> list[BackgroundTask]:
        return list(self._tasks.values())

    @property
    def running(self) -> list[BackgroundTask]:
        return [t for t in self._tasks.values() if t.running]

    def get(self, task_id: str) -> BackgroundTask | None:
        return self._tasks.get(task_id)

    def select(self, ids: list[str] | None) -> list[BackgroundTask]:
        """The named tasks, or every task when ``ids`` is empty or ``["all"]``."""
        if not ids or ids == ["all"]:
            return self.tasks
        return [t for i in ids if (t := self._tasks.get(i)) is not None]

    async def wait(self, records: list[BackgroundTask], timeout: float | None) -> bool:
        """Wait for ``records`` to finish; whether they all did within ``timeout``."""
        pending = [r.future for r in records if r.running]
        if not pending:
            return True
        _done, still = await asyncio.wait(pending, timeout=timeout)
        return not still

    async def cancel(self, records: list[BackgroundTask]) -> int:
        """Stop ``records``; how many were still running."""
        live = [r for r in records if r.running]
        for record in live:
            record.future.cancel()
        if live:
            await asyncio.gather(*(r.future for r in live), return_exceptions=True)
        return len(live)

    async def cancel_all(self) -> int:
        """Stop everything, for `/clear`, a new session and shutdown. Results not yet
        delivered are dropped with the session."""
        self._closed = True
        self._cancel.set()
        stopped = await self.cancel(self.tasks)
        await self.unwatch(self.watches)
        for waker in list(self._wakers):
            waker.cancel()
        with contextlib.suppress(Exception):
            await asyncio.gather(*self._wakers, return_exceptions=True)
        self.inbox.take()
        return stopped


__all__ = [
    "WAKE_PROMPT",
    "BackgroundTask",
    "BackgroundTasks",
    "Inbox",
    "InboxItem",
    "Watch",
    "steer_message",
]
