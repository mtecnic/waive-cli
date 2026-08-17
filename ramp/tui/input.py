"""The prompt box.

Three things a single-line ``Input`` cannot do, all of which came up immediately in
practice: paste a stack trace, recall the last thing you typed, and discover the slash
commands without reading the source.

Enter submits and Shift+Enter inserts a newline, which is the convention every chat
client has trained people on. The box grows with its content up to a cap, so a short
prompt does not waste half the screen.
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field
from typing import ClassVar

from textual import events, on
from textual.binding import Binding
from textual.message import Message
from textual.widgets import TextArea

MIN_HEIGHT = 1
MAX_HEIGHT = 12
HISTORY_LIMIT = 200


@dataclass
class History:
    """Prompt history, newest last, with an in-progress draft preserved."""

    entries: list[str] = field(default_factory=list)
    _cursor: int | None = field(default=None, init=False)
    _draft: str = field(default="", init=False)

    def add(self, text: str) -> None:
        text = text.strip()
        if not text:
            return
        # Skip an immediate duplicate: re-running the same prompt is common and
        # should not fill the history with copies of itself.
        if not self.entries or self.entries[-1] != text:
            self.entries.append(text)
        del self.entries[:-HISTORY_LIMIT]
        self.reset()

    def reset(self) -> None:
        self._cursor = None
        self._draft = ""

    def previous(self, current: str) -> str | None:
        if not self.entries:
            return None
        if self._cursor is None:
            self._draft = current
            self._cursor = len(self.entries)
        if self._cursor == 0:
            return None
        self._cursor -= 1
        return self.entries[self._cursor]

    def next(self) -> str | None:
        if self._cursor is None:
            return None
        self._cursor += 1
        if self._cursor >= len(self.entries):
            self._cursor = None
            return self._draft
        return self.entries[self._cursor]


class PromptInput(TextArea):
    """Multi-line prompt entry with history and slash-command completion.

    Note ``prompt_history`` rather than ``history``: TextArea already owns a
    ``history`` attribute for its own undo/redo stack, and shadowing it silently
    breaks in-editor undo.
    """

    BINDINGS: ClassVar = [
        Binding("enter", "submit", "Send", priority=True, show=False),
        Binding("shift+enter", "newline", "Newline", show=False),
        Binding("up", "history_prev", "Previous", show=False),
        Binding("down", "history_next", "Next", show=False),
        Binding("tab", "complete", "Complete", show=False),
        Binding("escape", "clear", "Clear", show=False),
    ]

    class Submitted(Message):
        def __init__(self, text: str) -> None:
            super().__init__()
            self.text = text

    # One is picked per session. Rotating on every keystroke would be motion for its
    # own sake; a different greeting each time you open the app is just pleasant.
    OPENINGS = (
        "Ask ramp to do something",
        "What are we working on",
        "Point ramp at something",
        "What needs doing",
    )

    @classmethod
    def opening(cls) -> str:
        return f"{random.choice(cls.OPENINGS)}…"

    def __init__(self, completions: list[str] | None = None) -> None:
        # The placeholder is not decoration. Without it a TextArea with no border
        # renders as a blank line, and there is no visible indication that the app
        # accepts input at all.
        super().__init__(
            "",
            soft_wrap=True,
            tab_behavior="focus",
            id="prompt",
            placeholder=self.opening(),
        )
        self.prompt_history = History()
        self.completions = completions or []
        # A suggested next prompt, shown as ghost text in the placeholder. Held
        # separately from the placeholder so accepting it cannot pick up a greeting.
        self.suggestion = ""
        # The greeting is drawn once, not per call: `opening()` picks at random, so
        # re-deriving it when a suggestion clears made the placeholder change text on
        # every submit for no reason anyone could act on.
        self.greeting = self.placeholder

    def on_mount(self) -> None:
        self.styles.height = MIN_HEIGHT

    @on(TextArea.Changed)
    def _resize(self) -> None:
        """Grow with the content, up to a cap."""
        lines = max(MIN_HEIGHT, min(MAX_HEIGHT, self.document.line_count))
        self.styles.height = lines

    # --- actions --------------------------------------------------------------------

    def action_submit(self) -> None:
        text = self.text.strip()
        if not text:
            return
        self.prompt_history.add(text)
        self.text = ""
        self.post_message(self.Submitted(text))

    def action_newline(self) -> None:
        self.insert("\n")

    def action_clear(self) -> None:
        self.text = ""
        self.prompt_history.reset()

    def action_history_prev(self) -> None:
        # Only take over the arrow key on the first line; inside a multi-line draft
        # the user is navigating text, not history.
        if self.cursor_location[0] > 0:
            self.move_cursor_relative(rows=-1)
            return
        previous = self.prompt_history.previous(self.text)
        if previous is not None:
            self.text = previous
            self.move_cursor(self.document.end)

    def action_history_next(self) -> None:
        if self.cursor_location[0] < self.document.line_count - 1:
            self.move_cursor_relative(rows=1)
            return
        following = self.prompt_history.next()
        if following is not None:
            self.text = following
            self.move_cursor(self.document.end)

    def suggest(self, text: str) -> None:
        """Offer a next prompt as ghost text, or clear the offer with ""."""
        self.suggestion = text.strip()
        self.placeholder = self.suggestion or self.greeting

    def action_complete(self) -> None:
        """Accept a suggestion, or complete a slash command.

        Tab does both because they never overlap: a suggestion is only offered while
        the box is empty, and a completion needs something typed to complete.
        """
        text = self.text
        if not text and self.suggestion:
            self.text = self.suggestion
            self.move_cursor(self.document.end)
            self.suggest("")
            return

        if not text.startswith("/") or "\n" in text:
            return

        typed = text[1:]
        matches = [c for c in self.completions if c.startswith(typed)]
        if not matches:
            return
        if len(matches) == 1:
            self.text = f"/{matches[0]} "
        else:
            self.text = "/" + _common_prefix(matches)
        self.move_cursor(self.document.end)

    def suggestions(self) -> list[str]:
        """Commands matching what has been typed so far, for the hint line."""
        text = self.text
        if not text.startswith("/") or "\n" in text:
            return []
        return [c for c in self.completions if c.startswith(text[1:])]

    async def _on_key(self, event: events.Key) -> None:
        # TextArea inserts a newline for enter by default; the binding handles it.
        if event.key == "enter":
            event.prevent_default()
        else:
            await super()._on_key(event)


def _common_prefix(values: list[str]) -> str:
    if not values:
        return ""
    shortest = min(values, key=len)
    for index, char in enumerate(shortest):
        if any(value[index] != char for value in values):
            return shortest[:index]
    return shortest
