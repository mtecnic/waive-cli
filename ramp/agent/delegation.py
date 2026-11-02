"""Subagent delegation (ARCH.md §3).

Spawns an isolated agent to answer a bounded question and report back a summary. The
value is context economy: exploring a large codebase to answer "where is auth handled?"
can consume tens of thousands of tokens, and the parent only needs the answer.

Constraints that keep it from becoming a liability:

- **Depth 1.** A subagent cannot delegate. Nested delegation is how an agent quietly
  spawns an unbounded tree of work.
- **Read-only by default.** A subagent investigates; the parent decides and acts. Two
  agents editing the same tree concurrently is a race nobody wants to debug.
- **Its own conversation.** Nothing the subagent read enters the parent's context
  except the summary it returns.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from ramp.config.schema import AgentConfig
from ramp.util.log import get_logger

log = get_logger(__name__)

DEFAULT_MAX_CONCURRENT = 3
#: A hard backstop only: the subagent's own deadline (`agent.delegate_timeout`) is kept
#: by its runner, which asks it for its findings when time is up. Taken from the schema
#: so there is one default -- this said 600 while the config said 300, and the config won.
DEFAULT_TIMEOUT = AgentConfig.model_fields["delegate_timeout"].default


@dataclass(slots=True)
class DelegationTask:
    goal: str
    context: str = ""
    write: bool = False
    """Whether this subagent may change files, in its own worktree."""
    #: Apply the work to the parent's tree when it finishes. False for one attempt of
    #: a best-of-N delegation, where only the winner lands.
    land: bool = True
    #: A shell command run in the subagent's worktree when it finishes; its exit status
    #: is the attempt's verdict (`check_passed`).
    check: str | None = None

    def to_prompt(self) -> str:
        parts = [self.goal]
        if self.context:
            parts.append(f"\nBackground you have been given:\n{self.context}")
        if self.write:
            parts.append(
                "\nCarry this out in the working directory you have been given -- it is "
                "your own private copy of the repository, so edit and run whatever you "
                "need. Report what you changed and what you ran to verify it."
            )
        else:
            parts.append(
                "\nInvestigate and report back. You are answering a question for another "
                "agent, not talking to a person: give the findings, the file paths, and "
                "the specifics. No preamble, no offer to help further. If the answer "
                "is more than a screen, write it to your scratch directory and reply "
                "with the path and a short summary."
            )
        return "\n".join(parts)


@dataclass(slots=True)
class DelegationResult:
    goal: str
    summary: str = ""
    ok: bool = True
    error: str = ""
    seconds: float = 0.0
    write: bool = False
    files_changed: list[str] = field(default_factory=list)
    skipped: list[tuple[str, str]] = field(default_factory=list)
    diff: str = ""
    workdir: str = ""
    """Where the work landed.

    Kept on the result because a writing subagent's worktree is removed as soon as it
    finishes: the parent gets the patch and the file list, not a directory it can still
    go and look at. Printing a path that no longer exists would be worse than useless,
    so this is for logs and messages, never for the model to open.
    """
    #: It ran out of time, and `summary` is what it reported when told so -- an answer,
    #: just possibly an incomplete one.
    partial: bool = False
    #: Files it wrote into the shared scratch directory. They outlive the subagent, and
    #: a report sitting in one is worth more than any summary of it.
    scratch_files: list[str] = field(default_factory=list)
    check_passed: bool | None = None
    check_output: str = ""


@dataclass(slots=True)
class SubagentOutcome:
    """What one subagent run produced."""

    summary: str
    files_changed: list[str] = field(default_factory=list)
    #: Files whose changes did NOT land, with git's first line of why. A skip is a
    #: named fact the parent reacts to; the old shape -- the whole diff vetoed by one
    #: colliding artefact -- was a silent loss of everyone else's work.
    skipped: list[tuple[str, str]] = field(default_factory=list)
    diff: str = ""
    workdir: str = ""
    #: It ran out of time; `summary` is what it reported when told so.
    partial: bool = False
    #: Files it wrote into the shared scratch directory, which outlive it.
    scratch_files: list[str] = field(default_factory=list)
    #: The task's `check` in its worktree: passed, failed, or not run.
    check_passed: bool | None = None
    check_output: str = ""


# Runs one subagent and reports back. Widened from `(str) -> str` when subagents gained
# the ability to write: the parent needs to know which files moved, not just what the
# subagent claims it did.
SubagentRunner = Callable[[DelegationTask], Awaitable[SubagentOutcome]]


class _Abandoned(Exception):
    """The parent turn was cancelled while this subagent was still running."""


@dataclass
class Delegator:
    """Runs subagents for the parent loop."""

    runner: SubagentRunner
    max_concurrent: int = DEFAULT_MAX_CONCURRENT
    timeout: float = DEFAULT_TIMEOUT
    _semaphore: asyncio.Semaphore | None = field(default=None, init=False, repr=False)

    def __post_init__(self) -> None:
        self._semaphore = asyncio.Semaphore(self.max_concurrent)

    async def delegate(
        self, task: DelegationTask, cancel: asyncio.Event | None = None
    ) -> DelegationResult:
        """Run one subagent, giving up promptly if the parent turn is cancelled.

        `cancel` is the parent's turn token, and racing it matters more than it looks.
        The parent actor is parked in `await task` for the whole delegation, so a queued
        `Cancel` command is never dequeued and `_cancel_turn` never runs -- ctrl-c during
        a delegation used to do nothing at all until every subagent finished, or until
        this timeout expired ten minutes later. Watching the token here is what makes the
        app answer.
        """
        assert self._semaphore is not None
        loop = asyncio.get_running_loop()
        started = loop.time()

        async with self._semaphore:
            try:
                outcome = await self._race(task, cancel)
            except _Abandoned:
                return DelegationResult(
                    goal=task.goal,
                    ok=False,
                    write=task.write,
                    error="cancelled"
                    + (" and its work was discarded" if task.write else ""),
                    seconds=loop.time() - started,
                )
            except TimeoutError:
                return DelegationResult(
                    goal=task.goal,
                    ok=False,
                    write=task.write,
                    error=(
                        f"subagent exceeded {self.timeout:.0f}s"
                        + (" and its work was discarded" if task.write else "")
                    ),
                    seconds=loop.time() - started,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.exception("subagent failed")
                return DelegationResult(
                    goal=task.goal,
                    ok=False,
                    write=task.write,
                    error=f"{type(exc).__name__}: {exc}",
                    seconds=loop.time() - started,
                )

        return DelegationResult(
            goal=task.goal,
            summary=outcome.summary,
            write=task.write,
            files_changed=outcome.files_changed,
            skipped=outcome.skipped,
            diff=outcome.diff,
            workdir=outcome.workdir,
            partial=outcome.partial,
            scratch_files=list(outcome.scratch_files),
            seconds=loop.time() - started,
            check_passed=outcome.check_passed,
            check_output=outcome.check_output,
        )

    async def _race(
        self, task: DelegationTask, cancel: asyncio.Event | None
    ) -> SubagentOutcome:
        """The subagent against the parent's cancel token, whichever lands first."""
        work: asyncio.Task[SubagentOutcome] = asyncio.ensure_future(
            asyncio.wait_for(self.runner(task), timeout=self.timeout)
        )
        if cancel is None:
            return await work

        watch: asyncio.Task[bool] = asyncio.ensure_future(cancel.wait())
        try:
            done, _ = await asyncio.wait(
                {work, watch}, return_when=asyncio.FIRST_COMPLETED
            )
        except asyncio.CancelledError:
            # `asyncio.wait` does not cancel what it is waiting on, so a cancellation
            # arriving here left the subagent running detached -- holding a git worktree
            # that nothing would await the removal of. A worktree left behind makes every
            # later delegation of the same name fail, and the administrative entry keeps
            # the name reserved even once the directory is gone.
            work.cancel()
            await asyncio.gather(work, return_exceptions=True)
            raise
        finally:
            watch.cancel()
            await asyncio.gather(watch, return_exceptions=True)

        if work in done:
            return await work

        # The token fired first. Cancel the subagent and let its own `finally` remove the
        # worktree -- that path exists and is tested, it was simply never reached.
        work.cancel()
        try:
            await work
        except asyncio.CancelledError:
            # The subagent's own cancellation, expected. A cancellation aimed at *this*
            # coroutine arrives as a second one and must not be turned into an ordinary
            # `DelegationResult(ok=False)`, which is what suppressing everything did --
            # the parent loop then carried on as though nothing had been cancelled.
            if cancel.is_set():
                raise _Abandoned from None
            raise
        except Exception:
            log.debug("subagent failed while being abandoned: %.60s", task.goal)
        raise _Abandoned

    async def delegate_all(
        self, tasks: list[DelegationTask], cancel: asyncio.Event | None = None
    ) -> list[DelegationResult]:
        """Run several subagents concurrently, preserving input order."""
        return list(
            await asyncio.gather(*(self.delegate(t, cancel) for t in tasks))
        )


def render(results: list[DelegationResult]) -> str:
    """Format subagent findings for the parent's context.

    A writing subagent's changed files are listed but its diff is not: a patch is
    frequently larger than everything else in the turn put together, and the parent can
    read the files, which are now in its own tree. The diff stays on the result for the
    UI to show.
    """
    if not results:
        return "[no subagents ran]"

    blocks = []
    for result in results:
        if not result.ok:
            blocks.append(f"### {result.goal}\n[failed: {result.error}]")
            continue

        heading = f"### {result.goal}"
        if result.partial:
            heading += (
                f"\n[ran out of time after {result.seconds:.0f}s -- this is what it had "
                "found; it may be incomplete]"
            )
        block = f"{heading}\n{result.summary.strip()}"
        if result.scratch_files:
            listed = "\n".join(f"- {path}" for path in result.scratch_files)
            block += f"\n\nIt wrote these to the scratch directory (read them for detail):\n{listed}"
        if result.write:
            if result.files_changed:
                listed = "\n".join(f"- {path}" for path in result.files_changed)
                block += (
                    f"\n\nIt changed these files, and the changes are now in your "
                    f"working tree:\n{listed}"
                )
            else:
                block += "\n\n[it changed no files]"
            if result.skipped:
                # Named, per file, with git's reason: the parent decides whether to
                # re-run, hand-apply, or drop -- silence decided for it before.
                lines = "\n".join(f"- {path}: {reason}" for path, reason in result.skipped)
                block += (
                    f"\n\nThese files did NOT apply (everything above did):\n{lines}"
                )
        blocks.append(block)
    return "\n\n".join(blocks)
