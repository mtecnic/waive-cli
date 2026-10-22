"""Bounding text for the model: one cut, shared by every place that has to make one."""

from __future__ import annotations


def cut_middle(text: str, room: int) -> str:
    """``text`` in at most ``room`` characters: head and tail around a marker.

    The marker is sized into the budget, not added on top of it. It used to be added on
    top: `render(2000)` returned 2,039 characters, and the result's own cap
    (`ToolResult.truncated`) then cut 39 more off the end -- the tail, where a failing
    run prints its summary.
    """
    if len(text) <= max(room, 0):
        return text
    marker = "\n\n[... {} characters omitted ...]\n\n"
    # Sized for the longest count it could print; the real one is never longer.
    keep = max(0, room - len(marker.format(len(text))))
    head = keep // 2
    tail = keep - head
    return text[:head] + marker.format(len(text) - head - tail) + text[len(text) - tail :]
