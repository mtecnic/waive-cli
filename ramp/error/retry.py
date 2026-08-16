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

    def delay_for(self, attempt: int) -> float:
        """Delay before the attempt numbered ``attempt`` (0-indexed retry count)."""
        delay = min(self.base_delay * (2**attempt), self.max_delay)
        if self.jitter:
            delay *= random.uniform(0.5, 1.5)
        return delay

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
                delay = self.delay_for(attempt)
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
