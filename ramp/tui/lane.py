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
from collections.abc import Callable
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

# After this long on one activity, the stopwatch is replaced by a sentence. A number
# ticking upward reads as a warning; a sentence reads as company. Strictly rationed --
# the failure mode of a friendly interface is one that keeps talking.
CHARM_AFTER = 8.0
CHARM_INTERVAL = 10.0
MAX_CHARMS = 2

CHARMS: dict[Kind, tuple[str, ...]] = {
    Kind.READ: ("still reading…", "this one's long…"),
    Kind.SEARCH: ("casting a wide net…", "still looking…"),
    Kind.LIST: ("big directory…", "still walking it…"),
    Kind.EDIT: ("careful with this one…", "still editing…"),
    Kind.WRITE: ("still writing…", "nearly there…"),
    Kind.DELETE: ("removing it…", "still deleting…"),
    Kind.RUN: ("this one takes a while…", "still running…"),
    Kind.CHECK: ("checking everything…", "still checking…"),
    Kind.PLAN: ("thinking it through…", "still planning…"),
    Kind.MEMORY: ("still writing that down…", "one moment…"),
    Kind.SKILL: ("reading up on this…", "checking the procedure…"),
    Kind.WEB: ("still searching…", "reading the page…"),
    Kind.BROWSE: ("waiting for the page…", "still loading…"),
    Kind.DELEGATE: ("the subagents are working…", "still waiting on them…"),
    Kind.ASK: ("waiting for your answer…", "still waiting on you…"),
    Kind.CODE: ("resolving the symbol…", "still resolving…"),
    Kind.OTHER: ("still working…", "hang on…"),
}


class ActivityLane(Static):
    """One line, above the prompt, saying what is happening right now."""

    def __init__(self) -> None:
        super().__init__("", id="lane")
        self._kind: Kind | None = None
        self._detail = ""
        self._count = 0
        self._started = 0.0
        self._frame = 0
        self._charms_shown = 0
        self._last_charm = 0.0
        self._charms_enabled = True
        self._relay: dict[str, str] = {}
        #: Whether a shell command is in flight that ctrl+k could stop; set by the app.
        self.killable: Callable[[], bool] | None = None
        #: The line as last painted, for tests (Textual 8.x Static keeps it private).
        self.last_line = ""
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
            self._charms_shown = 0
            self._last_charm = 0.0
            self._relay.clear()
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
        self._charms_shown = 0
        self._last_charm = 0.0
        self._relay.clear()
        self.display = False
        self.update("")

    def relay(self, origin: str, text: str) -> None:
        """What one subagent is doing right now, shown beneath the lane.

        Keyed by subagent, because three of them run at once and a single string meant
        last-writer-wins: the line flickered between three unrelated activities and told
        you nothing about any of them. An empty ``text`` retires that subagent's line.

        Only while something is running. Without this a delegation is one line reading
        "the subagents are working…" for half a minute, with no way to tell one running
        tests from one that has hung.
        """
        if text:
            self._relay[origin] = text
        else:
            self._relay.pop(origin, None)
        if self._kind is not None:
            self._repaint()

    def detail(self, text: str) -> None:
        """Fill in what the running activity is working on, without restarting it."""
        if self._kind is None or not text or self._count > 1:
            return
        self._detail = text
        self._repaint()

    def set_charms(self, enabled: bool) -> None:
        """Personality is opt-out. Compact density turns it off with everything else."""
        self._charms_enabled = enabled

    def _charm(self, elapsed: float) -> str:
        """A sentence instead of a stopwatch, at most twice per activity."""
        if not self._charms_enabled or self._kind is None:
            return ""
        if elapsed < CHARM_AFTER or self._charms_shown >= MAX_CHARMS:
            return ""
        if self._last_charm and elapsed - self._last_charm < CHARM_INTERVAL:
            # Between charms the previous one stays put rather than snapping back to
            # the timer, which would read as flickering.
            return CHARMS[self._kind][self._charms_shown - 1]
        self._last_charm = elapsed
        self._charms_shown += 1
        return CHARMS[self._kind][self._charms_shown - 1]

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
        charm = self._charm(elapsed)
        if charm:
            tail = styled("faint", f"  {charm}")
        elif elapsed >= SHOW_ELAPSED_AFTER:
            tail = styled("faint", f"  {elapsed:.0f}s")
        else:
            tail = ""
        if elapsed >= SHOW_ELAPSED_AFTER and self.killable is not None and self.killable():
            # Said only once a command has been running a while: under that, it would be
            # a hint on every `ls`.
            tail += styled("faint", " · ctrl+k to stop it, ctrl+b to background it")
        line = f"{styled('accent', SPINNER[self._frame])} {styled('muted', body)}{tail}"
        for text in self._relay.values():
            line += "\n" + styled("faint", f"   {safe(text)}")
        self.last_line = line
        self.update(line)

    @property
    def relay_text(self) -> str:
        """Textual 8.x Static does not hand its content back; tests read this."""
        return "\n".join(self._relay.values())

    @property
    def relay_lines(self) -> dict[str, str]:
        """One line per subagent, keyed by whatever the runtime labelled it."""
        return dict(self._relay)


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
