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

from ramp.util.log import get_logger

log = get_logger(__name__)

DEFAULT_MAX_CONCURRENT = 3
DEFAULT_TIMEOUT = 600.0


@dataclass(slots=True)
class DelegationTask:
    goal: str
    context: str = ""

    def to_prompt(self) -> str:
        parts = [self.goal]
        if self.context:
            parts.append(f"\nBackground you have been given:\n{self.context}")
        parts.append(
            "\nInvestigate and report back. You are answering a question for another "
            "agent, not talking to a person: give the findings, the file paths, and the "
            "specifics. No preamble, no offer to help further."
        )
        return "\n".join(parts)


@dataclass(slots=True)
class DelegationResult:
    goal: str
    summary: str = ""
    ok: bool = True
    error: str = ""
    seconds: float = 0.0


# Runs one subagent prompt and returns its final text.
SubagentRunner = Callable[[str], Awaitable[str]]


@dataclass
class Delegator:
    """Runs subagents for the parent loop."""

    runner: SubagentRunner
    max_concurrent: int = DEFAULT_MAX_CONCURRENT
    timeout: float = DEFAULT_TIMEOUT
    _semaphore: asyncio.Semaphore | None = field(default=None, init=False, repr=False)

    def __post_init__(self) -> None:
        self._semaphore = asyncio.Semaphore(self.max_concurrent)

    async def delegate(self, task: DelegationTask) -> DelegationResult:
        assert self._semaphore is not None
        loop = asyncio.get_running_loop()
        started = loop.time()

        async with self._semaphore:
            try:
                summary = await asyncio.wait_for(
                    self.runner(task.to_prompt()), timeout=self.timeout
                )
            except TimeoutError:
                return DelegationResult(
                    goal=task.goal,
                    ok=False,
                    error=f"subagent exceeded {self.timeout:.0f}s",
                    seconds=loop.time() - started,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.exception("subagent failed")
                return DelegationResult(
                    goal=task.goal,
                    ok=False,
                    error=f"{type(exc).__name__}: {exc}",
                    seconds=loop.time() - started,
                )

        return DelegationResult(
            goal=task.goal, summary=summary, seconds=loop.time() - started
        )

    async def delegate_all(self, tasks: list[DelegationTask]) -> list[DelegationResult]:
        """Run several subagents concurrently, preserving input order."""
        return list(await asyncio.gather(*(self.delegate(t) for t in tasks)))


def render(results: list[DelegationResult]) -> str:
    """Format subagent findings for the parent's context."""
    if not results:
        return "[no subagents ran]"

    blocks = []
    for result in results:
        if result.ok:
            blocks.append(f"### {result.goal}\n{result.summary.strip()}")
        else:
            blocks.append(f"### {result.goal}\n[failed: {result.error}]")
    return "\n\n".join(blocks)
