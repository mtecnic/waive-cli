"""Transcript widgets.

The first TUI wrote everything into a single ``RichLog``. That made three things
impossible, and all three matter for a coding agent:

- **Code blocks were unreadable.** The model emits markdown constantly; a flat log
  showed literal ``` fences and re-wrapped code into prose.
- **Tool output was one line.** A failing test suite rendered as
  "===== test session starts", with the actual assertion invisible. You could not see
  why anything failed.
- **Diffs were invisible.** The single most useful thing to show after an edit.

Each message is now its own widget, so it can render as markdown, expand, or be styled
per role.
"""

from __future__ import annotations

import time
from time import monotonic

from rich.text import Text
from textual.widgets import Collapsible, Markdown, Static

from ramp.tui.markup import safe
from ramp.tui.phases import NEUTRAL, PhaseTracker
from ramp.tui.theme import styled

# Tool output longer than this starts collapsed; short output is always visible,
# because collapsing three lines costs a keystroke and saves nothing.
#: Fastest a streamed markdown document is re-rendered. 20 fps reads as continuous and
#: bounds the O(n^2) above at something a long reply can afford. A newline renders
#: immediately regardless, so a finished paragraph never waits.
RENDER_INTERVAL = 0.05

COLLAPSE_OVER_LINES = 6

# Below this, how long a call took is telemetry rather than information.
SHOW_DURATION_OVER_MS = 1000.0
MAX_BODY_LINES = 400


class UserMessage(Static):
    """What the user asked. Marked so turns are visually separable."""

    def __init__(self, text: str) -> None:
        super().__init__(Text(text, style="bold"), classes="user-message")
        self.prompt_text = text


class AssistantMessage(Markdown):
    """Streaming assistant text, rendered as markdown.

    Held as raw source and re-rendered as it grows: markdown cannot be rendered
    incrementally, since a fence is only a fence once it closes.
    """

    def __init__(self) -> None:
        super().__init__("", classes="assistant-message")
        self._source = ""
        self._rendered_at = 0.0
        self._pending_render = False

    @property
    def source(self) -> str:
        return self._source

    async def add_text(self, text: str) -> None:
        """Append streamed text, re-rendering at most every `RENDER_INTERVAL`.

        Named add_text because Markdown already defines append() with a different
        contract; overriding it with an incompatible return type would break any
        Textual internals that call it.

        `Markdown.update` re-parses the whole source and rebuilds its child widget tree,
        so calling it once per delta is O(n^2) in the length of the reply -- and the
        rebuild mounts widgets, which costs far more than the parse. A four-thousand
        token answer meant roughly two thousand full re-parses of a growing document.
        The symptom was not a visible stall: the actor's 64-slot event queue drops
        `TextDeltaEvent`s when the consumer falls behind, so what the user saw was text
        going *missing* from the transcript.
        """
        self._source += text
        now = monotonic()
        if now - self._rendered_at < RENDER_INTERVAL and not text.endswith("\n"):
            self._pending_render = True
            return
        self._pending_render = False
        self._rendered_at = now
        await self.update(self._source)

    async def flush(self) -> None:
        """Render whatever the interval held back. Called when the stream ends."""
        if self._pending_render:
            self._pending_render = False
            self._rendered_at = monotonic()
            await self.update(self._source)

    @property
    def is_empty(self) -> bool:
        return not self._source.strip()


class ToolOutput(Collapsible):
    """A tool result whose body can be opened.

    Errors start expanded. An error the user has to go looking for is an error they
    will miss, and the failure output is the whole reason they are watching.
    """

    def __init__(
        self,
        name: str,
        content: str,
        *,
        is_error: bool = False,
        duration_ms: float = 0.0,
        diff: str | None = None,
        headline: str = "",
    ) -> None:
        self.content = content
        self.body_text = _body_text(content, diff)
        body = Static(
            _render_diff(diff) if diff else Text(self.body_text), classes="tool-body"
        )
        lines = content.count("\n") + 1

        # Two status glyphs used to sit side by side: Collapsible's own disclosure
        # arrow and a tick of ours. The arrow already says "there is more here", so it
        # is the only marker for ordinary rows -- and a green tick on every success
        # spends the one colour that should mean "this mattered". Only failure is
        # marked, and only failure is coloured.
        mark = f"{styled('error', '✗')} " if is_error else ""
        # `headline` comes from the presentation registry -- "Read cli.py · 240 lines"
        # rather than "read_file" plus the first line of a string written for the
        # model. Callers outside the event stream (a /diff preview, a process log)
        # pass their own name and get the old shape.
        # `headline` is plain text, and partly the tool's own output -- a failure's
        # reason is its first line -- so it is escaped here like everything else that
        # came from the model. Unescaped, a failed command's output crashed the screen.
        summary = safe(headline) if headline else f"{safe(name)}  {_summary(content, diff)}"
        timing = styled("faint", f"  {_duration(duration_ms)}") if _duration(duration_ms) else ""
        title = f"{mark}{styled('muted', summary)}{timing}"

        classes = "tool-output error" if is_error else "tool-output quiet"
        super().__init__(
            body,
            title=title,
            collapsed=not is_error and lines > COLLAPSE_OVER_LINES,
            classes=classes,
            collapsed_symbol="\u203a",
            expanded_symbol="\u2304",
        )


def _summary(content: str, diff: str | None) -> str:
    """The one-line gist shown on the collapsed header."""
    if diff:
        added = sum(1 for line in diff.splitlines() if line.startswith("+") and not line.startswith("+++"))
        removed = sum(1 for line in diff.splitlines() if line.startswith("-") and not line.startswith("---"))
        return f"{styled('success', f'+{added}')} {styled('error', f'-{removed}')}"

    first = content.strip().split("\n", 1)[0]
    lines = content.count("\n") + 1
    extra = styled("faint", f"  +{lines - 1} lines") if lines > 1 else ""
    clipped = first if len(first) <= 70 else first[:70] + "…"
    return f"{styled('muted', safe(clipped))}{extra}"


def _duration(duration_ms: float) -> str:
    """How long it took, when that is worth a person's attention.

    "3ms" on a file read is telemetry, not information -- it appeared on every row and
    told you nothing you would ever act on. A number shows up once the call took long
    enough that you noticed it happening.
    """
    if duration_ms < SHOW_DURATION_OVER_MS:
        return ""
    return f"{duration_ms / 1000:.1f}s"


def looks_like_diff(text: str | None) -> bool:
    """Whether ``ToolResult.display`` should render as a diff rather than plain text."""
    return bool(text and text.lstrip().startswith(("---", "diff --git", "@@")))


def _body_text(content: str, diff: str | None) -> str:
    """The body as plain text, bounded so one runaway result cannot stall rendering."""
    text = diff if diff else content
    lines = text.splitlines()
    if len(lines) > MAX_BODY_LINES:
        omitted = len(lines) - MAX_BODY_LINES
        text = "\n".join(lines[:MAX_BODY_LINES]) + f"\n[... {omitted} more lines ...]"
    return text


def _render_diff(diff: str) -> str:
    """Mark up a unified diff, so + and - read at a glance.

    Hand-rolled rather than Rich's ``Syntax(theme="ansi_dark")``, which was a third
    colour system on screen: it paints additions lime and deletions hot pink, several
    steps louder than anything else in the transcript and unrelated to the theme.
    Here green and red mean added and removed, at the same weight as everywhere else.
    """
    out = []
    for line in diff.splitlines():
        if line.startswith(("+++", "---")):
            out.append(styled("faint", safe(line)))
        elif line.startswith("@@"):
            out.append(styled("muted", safe(line)))
        elif line.startswith("+"):
            out.append(styled("success", safe(line)))
        elif line.startswith("-"):
            out.append(styled("error", safe(line)))
        else:
            out.append(styled("muted", safe(line)))
    return "\n".join(out)


class Notice(Static):
    """A one-line event: checkpoint, compaction, doom loop, error."""

    def __init__(self, text: str, level: str = "info") -> None:
        # Colour comes from the ``.notice.<level>`` CSS rule alone. This used to also
        # wrap the text in a Rich colour name, so a notice was coloured twice by two
        # systems that could disagree.
        super().__init__(text, classes=f"notice {level}")
        # Textual 8.x Static does not expose its content back, and both tests and any
        # future transcript search need to read what was displayed.
        self.notice_text = text


class TodoPanel(Static):
    """The task list, pinned rather than reprinted.

    Before this, every todo update mounted a fresh block, so a five-step plan left
    five stale copies of itself in the transcript and the current one was whichever
    happened to be furthest down. The list is a piece of *state*, not an event, and
    state belongs in a fixed place that updates.

    It reads TodoList.items -- the structured source of truth the UI had never touched
    -- rather than the rendered string the model sees.
    """

    # Enough to see where you are without the panel eating the screen. The in-progress
    # item is always among them.
    VISIBLE = 6

    def __init__(self) -> None:
        super().__init__("", id="todos")
        self.items: list[tuple[str, str]] = []
        # Textual's Static does not hand its content back, and both the tests and any
        # future transcript search need to read what was displayed.
        self.panel_text = ""
        self.display = False

    def show(self, items: list[tuple[str, str]]) -> None:
        self.items = items
        if not items:
            self.display = False
            self.panel_text = ""
            self.update("")
            return

        done = sum(1 for _, state in items if state == "completed")
        header = styled("faint", f"Tasks {done}/{len(items)}")

        rows = [header]
        for text, state in self._window(items):
            if state == "in_progress":
                # The only coloured row. Everything else is settled or not started,
                # and neither is where your attention should go.
                rows.append(f"{styled('warning', '▸')} {styled('text', safe(text))}")
            elif state == "completed":
                rows.append(f"{styled('faint', '✓')} {styled('faint', safe(text))}")
            else:
                rows.append(f"{styled('faint', '·')} {styled('muted', safe(text))}")

        hidden = len(items) - len(self._window(items))
        if hidden:
            rows.append(styled("faint", f"  +{hidden} more"))

        self.display = True
        self.panel_text = "\n".join(rows)
        self.update(self.panel_text)

    def _window(self, items: list[tuple[str, str]]) -> list[tuple[str, str]]:
        """The slice to show, always containing whatever is in progress."""
        if len(items) <= self.VISIBLE:
            return items
        current = next(
            (i for i, (_, state) in enumerate(items) if state == "in_progress"), 0
        )
        start = max(0, min(current - 1, len(items) - self.VISIBLE))
        return items[start : start + self.VISIBLE]


class SessionCard(Static):
    """The opening block: where you are, what mode, and what is loaded.

    A bordered card rather than two loose notices. It replaced, among other things, a
    comma-joined list of every skill name -- forty of them, wrapping across the width of
    the terminal, which was the loudest thing on screen and told you nothing you could
    act on.
    """

    def __init__(self, title: str, lines: list[str]) -> None:
        super().__init__("\n".join(lines), classes="session-card")
        self.border_title = title
        self.card_text = "\n".join(lines)


class Thinking(Static):
    """Shown while the model reasons before producing anything visible.

    It used to show a sliding window over the raw reasoning tokens, which nobody could
    read: reasoning arrives at a median 76 chars/sec against a comfortable reading speed
    of 4-5 words/sec, so the whole line was replaced every 1.4 seconds. It names the
    phase instead -- see `ramp.tui.phases` for how that is derived, and why it declines
    to guess.
    """

    FRAMES = ("⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏")

    # Elapsed now shows throughout. The two branches used to be exclusive, so the clock
    # vanished the moment any reasoning arrived -- exactly when a long think most needs
    # to prove it is still running.
    SHOW_ELAPSED_AFTER = 3.0

    def __init__(self) -> None:
        super().__init__("", classes="thinking")
        self._frame = 0
        self._tracker = PhaseTracker()
        self._started = time.monotonic()
        self._show_phase = True
        # Textual 8.x Static does not hand its content back; tests read this.
        self.thinking_text = ""

    def on_mount(self) -> None:
        # Driven by a timer rather than by arriving tokens. The old spinner advanced on
        # token arrival, so it stalled during exactly the pauses it existed to cover.
        self.set_interval(1 / 8, self._advance)

    def set_show_phase(self, enabled: bool) -> None:
        """Whether to name the phase or only spin. Wired to `tui.show_reasoning`."""
        self._show_phase = enabled

    def tick(self, text: str = "") -> None:
        """Record newly arrived reasoning. Animation is the timer's job."""
        self._tracker.feed(text, time.monotonic())
        self._repaint()

    def _advance(self) -> None:
        self._frame = (self._frame + 1) % len(self.FRAMES)
        self._repaint()

    def _repaint(self) -> None:
        now = time.monotonic()
        waited = now - self._started
        label = self._tracker.label(now) if self._show_phase else NEUTRAL
        # Every string here is ramp's own, never the model's, so `safe()` is not needed
        # and no model text can reach the screen to be parsed as markup.
        suffix = (
            styled("faint", f"  {waited:.0f}s")
            if waited >= self.SHOW_ELAPSED_AFTER
            else ""
        )
        spinner = styled("accent", self.FRAMES[self._frame])
        self.thinking_text = label
        self.update(f"{spinner} {styled('muted', label)}{suffix}")
