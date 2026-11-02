"""What every JSON-RPC speaker in ramp shares: the MCP client and the ACP server."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable
from typing import Any

#: JSON-RPC 2.0's reserved error codes ramp sends.
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603


def spawn_tracked(tasks: set[asyncio.Task[Any]], coroutine: Awaitable[Any]) -> None:
    """Run ``coroutine`` as a task kept alive by ``tasks`` until it finishes --
    asyncio holds only a weak reference to a task nobody else does."""
    task = asyncio.ensure_future(coroutine)
    tasks.add(task)
    task.add_done_callback(tasks.discard)


__all__ = ["INTERNAL_ERROR", "INVALID_PARAMS", "METHOD_NOT_FOUND", "spawn_tracked"]
