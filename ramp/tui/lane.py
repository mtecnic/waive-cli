"""The activity lane, and the folding of finished work into one line each.

The transcript used to be a mixed record: what you said, what the model said, and a
block per tool call in between. On a real task that is thirty blocks of tool output
around four sentences of conversation, and the conversation is the part you were
reading.

Two pieces split that apart.

``ActivityLane`` is a single line above the prompt that narrates work *while it
happens* -- "Reading 3 files… 4s". Nothing enters the transcript while a tool is in
flight, so the scroll position stays where you left it.

``ActivityGroup`` is what a finished run of work collapses into: one line per run of
consecutive same-kind calls, holding every call's full output inside it. It is a
``Collapsible``, so enter on the header opens it. That matters more than it sounds --
the point of hiding tool output is only defensible if the detail is one keystroke
away, and building a bespoke expander would have put that keystroke at risk.

Failures never join a group. A failed call mounts on its own, expanded, at full
brightness, exactly as before.
"""

from __future__ import annotations

import time
from pathlib import Path

from textual.widgets import Collapsible, Static

from ramp.tool.base import ToolResult
from ramp.tui.markup import safe
from ramp.tui.presentation import Kind, describe, noun, verb
from ramp.tui.theme import styled
from ramp.tui.widgets import ToolOutput, looks_like_diff

SPINNER = ("⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏")

# Elapsed time is noise on work that finishes as fast as you can read the line. It
# appears once a call has been running long enough that you might wonder.
SHOW_ELAPSED_AFTER = 2.0


class ActivityLane(Static):
    """One line, above the prompt, saying what is happening right now."""

    def __init__(self) -> None:
        super().__init__("", id="lane")
        self._kind: Kind | None = None
        self._detail = ""
        self._count = 0
        self._started = 0.0
        self._frame = 0
        self.display = False

    def on_mount(self) -> None:
        # Driven by a timer rather than by arriving tokens. The old spinner advanced on
        # token arrival, so it stalled during exactly the pauses it existed to cover.
        self.set_interval(1 / 8, self._tick)

    def start(self, kind: Kind, detail: str = "") -> None:
        """A call began. Same-kind calls in flight together count as one activity."""
        if self._kind is not kind:
            self._kind = kind
            self._detail = detail
            self._count = 1
            self._started = time.monotonic()
        else:
            self._count += 1
            self._detail = ""
        self.display = True
        self._repaint()

    def finish(self) -> None:
        """A call ended. The lane clears once nothing is left in flight."""
        self._count = max(0, self._count - 1)
        if self._count == 0:
            self.clear()

    def clear(self) -> None:
        self._kind = None
        self._detail = ""
        self._count = 0
        self.display = False
        self.update("")

    @property
    def active(self) -> bool:
        return self._kind is not None

    def _tick(self) -> None:
        if self._kind is None:
            return
        self._frame = (self._frame + 1) % len(SPINNER)
        self._repaint()

    def _repaint(self) -> None:
        # Not named _render: Widget._render is Textual's own, and overriding it with an
        # incompatible signature breaks rendering in ways mypy is right to refuse.
        if self._kind is None:
            return
        head = verb(self._kind, running=True)
        if self._count > 1:
            body = f"{head} {self._count} {noun(self._kind, self._count)}…"
        elif self._detail:
            body = f"{head} {safe(self._detail)}…"
        else:
            body = f"{head}…"

        elapsed = time.monotonic() - self._started
        tail = styled("faint", f"  {elapsed:.0f}s") if elapsed >= SHOW_ELAPSED_AFTER else ""
        self.update(f"{styled('accent', SPINNER[self._frame])} {styled('muted', body)}{tail}")


class ActivityGroup(Collapsible):
    """A run of consecutive same-kind calls, folded to one line.

    The header exists from the first member rather than appearing when a second
    arrives, so nothing on screen shifts as work accumulates -- only the wording of
    the one line changes.
    """

    def __init__(self, kind: Kind, workdir: Path | None = None) -> None:
        super().__init__(
            title="",
            collapsed=True,
            classes="activity-group",
            collapsed_symbol="›",  # noqa: RUF001 - a disclosure caret, not punctuation
            expanded_symbol="⌄",
        )
        self.kind = kind
        self.workdir = workdir
        self.members: list[tuple[str, ToolResult, float]] = []

    async def add(self, name: str, result: ToolResult, duration_ms: float) -> None:
        self.members.append((name, result, duration_ms))
        await self.query_one(Collapsible.Contents).mount(
            ToolOutput(
                name,
                result.content,
                duration_ms=duration_ms,
                diff=result.display if looks_like_diff(result.display) else None,
                headline=describe(name, result, self.workdir),
            )
        )
        self._retitle()

    def _retitle(self) -> None:
        count = len(self.members)
        if count == 1:
            name, result, _ = self.members[0]
            summary = describe(name, result, self.workdir)
        else:
            summary = f"{verb(self.kind)} {count} {noun(self.kind, count)}"
        self.title = styled("muted", safe(summary))

    @property
    def transcript_text(self) -> str:
        """Every member's full output, for /last."""
        return "\n\n".join(
            f"{describe(name, result, self.workdir)}\n{result.content}"
            for name, result, _ in self.members
        )
