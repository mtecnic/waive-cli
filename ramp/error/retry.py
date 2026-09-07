"""Retry with exponential backoff and jitter.

Deliberately narrow: ``RetryPolicy.execute`` takes a *factory* rather than a coroutine,
because retrying requires building a fresh attempt each time. The previous
implementation of this project passed a pre-built stream collector in from outside the
retry loop, so a second attempt appended to the first attempt's partial output and
produced duplicated text and garbled tool-call arguments. Taking a factory makes that
mistake impossible to express.
"""

from __future__ import annotations

import asyncio
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TypeVar

from ramp.error.types import LLMError, ToolError
from ramp.util.log import get_logger

T = TypeVar("T")

log = get_logger(__name__)


@dataclass(slots=True)
class RetryPolicy:
    max_attempts: int = 3
    base_delay: float = 1.0
    max_delay: float = 30.0
    jitter: bool = True
    #: The longest wait a server may ask for. Past it the error is raised instead of
    #: slept on (pi does the same): a minute of nothing is a wait, an hour is a
    #: failure the user should see.
    max_server_delay: float = 60.0

    def delay_for(self, attempt: int) -> float:
        """Delay before the attempt numbered ``attempt`` (0-indexed retry count)."""
        delay = min(self.base_delay * (2**attempt), self.max_delay)
        if self.jitter:
            delay *= random.uniform(0.5, 1.5)
        return delay

    def server_delay(self, error: LLMError) -> float | None:
        """What the server asked us to wait, verbatim -- no jitter, no doubling --
        or None when it said nothing. Raises when the ask exceeds the cap."""
        told = error.retry_after
        if told is None:
            return None
        if told > self.max_server_delay:
            raise LLMError(
                error.kind,
                f"server asked to wait {told:.0f}s (max {self.max_server_delay:.0f}s): "
                f"{error.detail}",
                error.provider,
                error.status_code,
                retry_after=told,
            )
        return told

    async def execute(self, factory: Callable[[], Awaitable[T]]) -> T:
        """Run ``factory()`` until it succeeds, is non-retryable, or attempts run out.

        ``factory`` must construct a *complete, fresh* attempt on each call. Any state
        accumulated by a failed attempt must not leak into the next one.
        """
        last: BaseException | None = None

        for attempt in range(self.max_attempts):
            try:
                return await factory()
            except (ToolError, LLMError) as exc:
                last = exc
                if not exc.is_retryable:
                    raise
                if attempt == self.max_attempts - 1:
                    raise
                told = self.server_delay(exc) if isinstance(exc, LLMError) else None
                delay = told if told is not None else self.delay_for(attempt)
                log.warning(
                    "attempt %d/%d failed (%s); retrying in %.1fs",
                    attempt + 1,
                    self.max_attempts,
                    exc,
                    delay,
                )
                await asyncio.sleep(delay)

        # Unreachable: the loop either returns or raises. Kept for type-checker clarity.
        raise last if last is not None else RuntimeError("retry loop exited without result")
