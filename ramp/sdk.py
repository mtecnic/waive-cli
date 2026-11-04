"""Embed ramp: the agent loop as a library.

    import asyncio
    from ramp.sdk import Session

    async def main() -> None:
        async with Session.open("path/to/repo", mode="auto") as session:
            async for event in session.stream("add a --verbose flag"):
                if event["type"] == "text_delta":
                    print(event["text"], end="")
            result = await session.run("now write the test for it")
            print(result.outcome, result.files_changed)

    asyncio.run(main())

Events are the same dicts `waive run --json` prints (`docs/EVENTS.md`), so one parser
serves the CLI and the library. `run()` at module level is the one-shot form.

Permission questions go to ``approve``: ``True`` allows everything the mode would ask
about, ``False`` refuses it (an unattended run), or a callable receives the
`PermissionRequest` and returns whether to allow it.
"""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from types import TracebackType
from typing import Any

from ramp.cli.headless import EventConsumer
from ramp.cli.jsonl import outcome_for
from ramp.cli.runtime import Runtime
from ramp.permission.manager import PermissionRequest
from ramp.session import events as ev
from ramp.session.events import to_wire

Approver = bool | Callable[[PermissionRequest], bool | Awaitable[bool]]
#: The mode names the CLI and the TUI dial use, mapped to permission presets.
MODES: dict[str, str] = {"manual": "safe", "safe": "safe", "normal": "dev", "dev": "dev", "auto": "auto"}


@dataclass(slots=True)
class Result:
    """What one prompt came to."""

    outcome: str  # ok · error · iteration_limit · cancelled
    text: str
    files_changed: list[str] = field(default_factory=list)
    iterations: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    error: str | None = None
    events: list[dict[str, Any]] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.outcome == "ok"


@dataclass
class _Queue(EventConsumer):
    queue: asyncio.Queue[dict[str, Any] | None] = field(default_factory=asyncio.Queue)

    def handle(self, event: ev.SessionEvent) -> None:
        self.queue.put_nowait(to_wire(event))


class Session:
    """One ramp session in one workspace. Open it with `Session.open`."""

    def __init__(self, runtime: Runtime, actor: Any, session_id: str) -> None:
        self.runtime = runtime
        self._actor = actor
        self.id = session_id
        self._busy = asyncio.Lock()

    @classmethod
    def open(
        cls,
        workdir: str | Path | None = None,
        *,
        model: str | None = None,
        mode: str = "normal",
        approve: Approver = False,
        session_id: str | None = None,
        profile: str | None = None,
        home: Path | None = None,
        prepare: Callable[[Runtime], Any] | None = None,
    ) -> _Opening:
        """An async context manager yielding the session; closes everything on exit.

        ``prepare`` runs on the runtime before the session starts -- the seam a test or
        a scripted eval uses to install a fake model (`ramp.testing.scripted.install`).
        """
        return _Opening(cls, workdir, model, mode, approve, session_id, profile, home, prepare)

    async def stream(self, prompt: str) -> AsyncIterator[dict[str, Any]]:
        """Send ``prompt``; yield each event as it happens. One prompt at a time."""
        async with self._busy:
            consumer = _Queue()
            task = asyncio.create_task(self._drive(consumer, prompt))
            try:
                while True:
                    item = await consumer.queue.get()
                    if item is None:
                        break
                    yield item
            finally:
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def _drive(self, consumer: _Queue, prompt: str) -> None:
        try:
            await consumer.run(self._actor, prompt)
        finally:
            consumer.queue.put_nowait(None)

    async def run(self, prompt: str) -> Result:
        """Send ``prompt`` and wait for the turn to end."""
        events = [event async for event in self.stream(prompt)]
        return _result(events)

    async def cancel(self) -> None:
        """Stop the turn in flight."""
        await self._actor.request_cancel()

    async def close(self) -> None:
        try:
            await self._actor.stop()
        finally:
            await self.runtime.aclose()


class _Opening:
    def __init__(self, cls: type[Session], *args: Any) -> None:
        self._cls, self._args = cls, args
        self._session: Session | None = None

    async def __aenter__(self) -> Session:
        workdir, model, mode, approve, session_id, profile, home, prepare = self._args
        preset = MODES.get(mode)
        if preset is None:
            raise ValueError(f"unknown mode {mode!r}; choose from {sorted(MODES)}")
        runtime = await Runtime.create(
            workdir=Path(workdir) if workdir else None,
            profile=profile,
            home=home,
            cli_overrides={"permission": {"mode": preset}},
            non_interactive=approve is False,
        )
        try:
            if prepare is not None:
                prepare(runtime)
            runtime.set_confirm_handler(_handler(approve))
            session, actor, _loop = await runtime.start_session(session_id, model)
        except BaseException:
            await runtime.aclose()
            raise
        self._session = self._cls(runtime, actor, session.id)
        return self._session

    async def __aexit__(
        self, kind: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> None:
        if self._session is not None:
            await self._session.close()


def _handler(approve: Approver) -> Callable[[PermissionRequest], Awaitable[tuple[bool, bool]]]:
    async def confirm(request: PermissionRequest) -> tuple[bool, bool]:
        if isinstance(approve, bool):
            return approve, False
        answer = approve(request)
        if inspect.isawaitable(answer):
            answer = await answer
        return bool(answer), False

    return confirm


def _result(events: list[dict[str, Any]]) -> Result:
    complete = next((e for e in reversed(events) if e["type"] == "turn_complete"), None)
    error = next((e for e in reversed(events) if e["type"] == "error"), None)
    cancelled = any(e["type"] == "turn_cancelled" for e in events)
    outcome, _code = outcome_for(
        complete=ev.TurnComplete(
            session_id=complete["session_id"], text=complete["text"],
            iterations=complete["iterations"], hit_iteration_limit=complete["hit_iteration_limit"],
        ) if complete else None,
        errored=error is not None,
        cancelled=cancelled,
    )
    return Result(
        outcome=outcome,
        text=complete["text"] if complete else "",
        files_changed=list(complete["files_changed"]) if complete else [],
        iterations=complete["iterations"] if complete else 0,
        prompt_tokens=complete["prompt_tokens"] if complete else 0,
        completion_tokens=complete["completion_tokens"] if complete else 0,
        error=error["message"] if error else None,
        events=events,
    )


def run(prompt: str, workdir: str | Path | None = None, **options: Any) -> Result:
    """One prompt, start to finish, from synchronous code."""

    async def once() -> Result:
        async with Session.open(workdir, **options) as session:
            return await session.run(prompt)

    return asyncio.run(once())


__all__ = ["MODES", "Result", "Session", "run"]
