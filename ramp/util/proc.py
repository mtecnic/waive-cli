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
