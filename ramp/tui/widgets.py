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

from rich.syntax import Syntax
from rich.text import Text
from textual.widgets import Collapsible, Markdown, Static

# Tool output longer than this starts collapsed; short output is always visible,
# because collapsing three lines costs a keystroke and saves nothing.
COLLAPSE_OVER_LINES = 6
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

    @property
    def source(self) -> str:
        return self._source

    async def add_text(self, text: str) -> None:
        """Append streamed text and re-render.

        Named add_text because Markdown already defines append() with a different
        contract; overriding it with an incompatible return type would break any
        Textual internals that call it.
        """
        self._source += text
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
    ) -> None:
        self.content = content
        self.body_text = _body_text(content, diff)
        body = Static(
            _render_diff(diff) if diff else Text(self.body_text), classes="tool-body"
        )
        lines = content.count("\n") + 1

        mark = "[red]✗[/]" if is_error else "[green]✓[/]"
        summary = _summary(content, diff)
        timing = f" [dim]{duration_ms:.0f}ms[/]" if duration_ms else ""
        title = f"{mark} [bold]{name}[/]  {summary}{timing}"

        super().__init__(
            body,
            title=title,
            collapsed=not is_error and lines > COLLAPSE_OVER_LINES,
            classes="tool-output error" if is_error else "tool-output",
        )


def _summary(content: str, diff: str | None) -> str:
    """The one-line gist shown on the collapsed header."""
    if diff:
        added = sum(1 for line in diff.splitlines() if line.startswith("+") and not line.startswith("+++"))
        removed = sum(1 for line in diff.splitlines() if line.startswith("-") and not line.startswith("---"))
        return f"[dim][green]+{added}[/] [red]-{removed}[/][/]"

    first = content.strip().split("\n", 1)[0]
    lines = content.count("\n") + 1
    extra = f" [dim](+{lines - 1} lines)[/]" if lines > 1 else ""
    clipped = first if len(first) <= 70 else first[:70] + "…"
    return f"[dim]{clipped}[/]{extra}"


def _body_text(content: str, diff: str | None) -> str:
    """The body as plain text, bounded so one runaway result cannot stall rendering."""
    text = diff if diff else content
    lines = text.splitlines()
    if len(lines) > MAX_BODY_LINES:
        omitted = len(lines) - MAX_BODY_LINES
        text = "\n".join(lines[:MAX_BODY_LINES]) + f"\n[... {omitted} more lines ...]"
    return text


def _render_diff(diff: str) -> Syntax:
    """Syntax-highlight a unified diff, so + and - read at a glance."""
    return Syntax(
        diff, "diff", theme="ansi_dark", background_color="default", word_wrap=False
    )


class Notice(Static):
    """A one-line event: checkpoint, compaction, doom loop, error."""

    def __init__(self, text: str, level: str = "info") -> None:
        colour = {
            "warning": "yellow",
            "error": "red",
            "success": "green",
        }.get(level, "dim")
        super().__init__(f"[{colour}]{text}[/]", classes=f"notice {level}")
        # Textual 8.x Static does not expose its content back, and both tests and any
        # future transcript search need to read what was displayed.
        self.notice_text = text


class Thinking(Static):
    """Shown while the model reasons before producing anything visible.

    Without it a reasoning model looks frozen: it can spend many seconds emitting
    only `delta.reasoning`, which is deliberately not rendered as answer text.
    """

    FRAMES = ("⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏")

    # How much of the live reasoning to show when tui.show_reasoning is on. A tail
    # rather than the whole thing: this is a one-line status, not a transcript.
    TAIL_CHARS = 110

    def __init__(self) -> None:
        super().__init__("", classes="thinking")
        self._frame = 0
        self._tokens = 0
        self._text = ""

    def tick(self, added_tokens: int = 0, text: str = "") -> None:
        self._frame = (self._frame + 1) % len(self.FRAMES)
        self._tokens += added_tokens
        self._text += text

        spinner = f"[cyan]{self.FRAMES[self._frame]}[/]"
        if self._text.strip():
            tail = " ".join(self._text.split())[-self.TAIL_CHARS :]
            self.update(f"{spinner} [dim italic]{tail}[/]")
            return

        suffix = f" [dim]({self._tokens} tokens)[/]" if self._tokens else ""
        self.update(f"{spinner} [dim]thinking…[/]{suffix}")
