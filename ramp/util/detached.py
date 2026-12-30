"""Blocking work the process may abandon.

`asyncio.to_thread` runs on the loop's default executor, and its worker threads are
joined when the interpreter exits (`concurrent.futures`' atexit hook). Cancelling the
`await` never stops the thread, so blocking work there that takes minutes -- a walk of
a folder full of `node_modules`, a hung DNS lookup -- holds the exit for minutes after
the user has quit. Work that only informs the session, and is worthless once it is
over, runs here instead: on a daemon thread, which exit abandons rather than joins.
"""

from __future__ import annotations

import asyncio
import contextlib
import threading
from collections.abc import Callable
from typing import Any, TypeVar

_Result = TypeVar("_Result")


def run_detached(fn: Callable[..., _Result], *args: Any) -> asyncio.Future[_Result]:
    """Run ``fn(*args)`` on a daemon thread; the returned future resolves on this loop.

    Never use it for work with effects that must complete (a write, a commit): the
    process may exit with it half done. If the loop is gone when ``fn`` returns, the
    result is dropped.
    """
    loop = asyncio.get_running_loop()
    future: asyncio.Future[_Result] = loop.create_future()

    def settle(outcome: Callable[[], None]) -> None:
        if not future.done():
            outcome()

    def work() -> None:
        try:
            result = fn(*args)
        except BaseException as exc:  # handed to the awaiting side, not swallowed
            error = exc
            with contextlib.suppress(RuntimeError):  # the loop has closed
                loop.call_soon_threadsafe(settle, lambda: future.set_exception(error))
        else:
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(settle, lambda: future.set_result(result))

    threading.Thread(target=work, name=f"detached-{getattr(fn, '__name__', 'work')}", daemon=True).start()
    return future
