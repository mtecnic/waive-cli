"""Letting go of a subprocess.

Reaping a child is not the same as releasing it. ``process.wait()`` and
``communicate()`` tell you the child has exited; they do **not** close the transport, and
the transport holds its three pipes registered with the event loop as readers. Nothing
drops those references until the transport is garbage collected -- and if that happens
after ``asyncio.run`` has returned, its ``__del__`` calls ``close()``, which calls
``call_soon`` on a dead loop:

    Exception ignored in: <function BaseSubprocessTransport.__del__>
    RuntimeError: Event loop is closed

printed to stderr with a full traceback, after the program has finished. It is noise, it
looks like a crash, and it hides real errors underneath it.

This lived as a private ``_release`` copied into four modules while six other spawn sites
never got it at all -- which is the argument for it being one function in one place.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
from typing import Any


def release(process: asyncio.subprocess.Process | Any) -> None:
    """Close a finished subprocess's transport. Never raises.

    Call it in a ``finally``, next to whatever reaps the process. Safe to call twice, and
    safe on a process that never started.

    ``_transport`` is private because asyncio offers no public way to close a subprocess
    transport -- ``Process`` exposes the pipes and the return code and nothing else.
    """
    transport = getattr(process, "_transport", None)
    if transport is None:
        return
    with contextlib.suppress(Exception):
        transport.close()


#: Between SIGTERM and SIGKILL: long enough for a dev server to close its sockets.
KILL_GRACE = 3.0


def _group_alive(group: int) -> bool:
    try:
        os.killpg(group, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


async def kill_group(pid: int, *, force: bool = False, grace: float = KILL_GRACE) -> bool:
    """Stop the process group ``pid`` leads, by pid alone. True if anything was signalled.

    For processes ramp has no ``Process`` handle on -- a stray a command left behind, or
    a command another coroutine is running -- which is every kill the user asks for from
    the TUI. Every command ramp spawns leads its own group (``start_new_session``), so the
    group is the unit: a test runner's workers and a shell's pipeline go with it. SIGTERM
    first, SIGKILL if anything is left after ``grace``; ``force`` goes straight there.
    """
    try:
        group = os.getpgid(pid)
    except ProcessLookupError:
        return False
    try:
        os.killpg(group, signal.SIGKILL if force else signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        return False
    if force:
        return True
    loop = asyncio.get_running_loop()
    deadline = loop.time() + grace
    # Polled: a group has no handle to wait on, which is why this exists at all.
    while True:
        if not _group_alive(group) or loop.time() >= deadline:
            break
        await asyncio.sleep(0.05)
    if _group_alive(group):
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(group, signal.SIGKILL)
    return True
