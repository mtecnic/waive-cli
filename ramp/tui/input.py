"""The prompt box.

Three things a single-line ``Input`` cannot do, all of which came up immediately in
practice: paste a stack trace, recall the last thing you typed, and discover the slash
commands without reading the source.

Enter submits and Shift+Enter inserts a newline, which is the convention every chat
client has trained people on. The box grows with its content up to a cap, so a short
prompt does not waste half the screen.

A large paste collapses to a marker -- ``<User pasted #1: 212 lines, 12.1kb>`` -- and
expands back to the full text only in what is *sent*. The full blob is the one thing the
box holds that the user never wants to read or edit there: it fills the cap instantly,
scrolls the draft out of view, and a stray keystroke inside it corrupts data the user
cannot see. Deleting the marker deletes the paste, which is also the only way a 12kb
mispaste can be undone with one key.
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

# A paste bigger than either of these collapses to a one-line marker instead of landing
# in the box. Both matter: a stack trace is many short lines, a minified blob is one
# enormous one. Below both, the paste is something the user will want to edit in place
# -- a path, a command, an error message -- and collapsing it would only add a step.
PASTE_COLLAPSE_LINES = 6
PASTE_COLLAPSE_CHARS = 1_000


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
        """``text`` is the real prompt, pastes expanded. ``display`` is what the
        transcript should show -- the collapsed form, so a 12kb paste does not become
        a 12kb transcript entry."""

        def __init__(self, text: str, display: str | None = None) -> None:
            super().__init__()
            self.text = text
            self.display = display if display is not None else text

    # One is picked per session. Rotating on every keystroke would be motion for its
    # own sake; a different greeting each time you open the app is just pleasant.
    OPENINGS = (
        "Ask Waive to do something",
        "What are we working on",
        "Point Waive at something",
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
        # Collapsed pastes, marker -> full text. Kept for the widget's lifetime rather
        # than popped at submit, so a prompt recalled from history still expands.
        self.pastes: dict[str, str] = {}
        self._paste_count = 0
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

    async def _on_paste(self, event: events.Paste) -> None:
        """Collapse a large paste to a marker; small ones insert as themselves.

        This is NOT an override in the Python sense, and treating it as one inserts
        every paste twice: Textual's `_get_dispatch_methods` walks the MRO and calls
        each class's own ``_on_paste``, so TextArea's handler runs after this one
        regardless. A small paste therefore just returns and lets the base insert;
        a large one calls ``prevent_default()``, which is the documented way to break
        that dispatch chain -- never ``super()._on_paste()``, which the dispatcher
        turns into a second insert.
        """
        text = event.text
        lines = len(text.splitlines()) or 1
        if lines <= PASTE_COLLAPSE_LINES and len(text) <= PASTE_COLLAPSE_CHARS:
            return  # the base handler inserts it, once
        event.prevent_default()
        event.stop()
        if self.read_only:
            return
        self._paste_count += 1
        marker = f"<User pasted #{self._paste_count}: {lines} lines, {_size(text)}>"
        self.pastes[marker] = text
        # Insert the way the base handler does, so selection replacement, undo and
        # cursor placement all behave exactly as an ordinary paste would.
        if result := self._replace_via_keyboard(marker, *self.selection):
            self.move_cursor(result.end_location)
            self.focus()

    def expand_pastes(self, text: str) -> str:
        """Every marker still present becomes its full text. A deleted marker is a
        deleted paste -- nothing is re-attached behind the user's back."""
        for marker, full in self.pastes.items():
            if marker in text:
                text = text.replace(marker, full)
        return text

    # --- actions --------------------------------------------------------------------

    def action_submit(self) -> None:
        shown = self.text.strip()
        if not shown:
            return
        # History keeps the collapsed form: recalling a prompt should restore the short
        # draft, not refill the box with the blob it existed to keep out.
        self.prompt_history.add(shown)
        self.text = ""
        self.post_message(self.Submitted(self.expand_pastes(shown), display=shown))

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
        """Offer a next prompt as ghost text, or clear the offer with "".

        The tab hint is part of the offer, not decoration: the greeting is ALSO ghost
        text, reads exactly like an AI suggestion, and tab on it silently does nothing
        -- reported as "tab doesn't make the suggestion live" by a user looking at the
        greeting. The one ghost that accepts is the one that says so; the one that
        doesn't, doesn't claim to.
        """
        self.suggestion = text.strip()
        self.placeholder = (
            f"{self.suggestion}   — tab accepts" if self.suggestion else self.greeting
        )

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


def _size(text: str) -> str:
    """Human size of the pasted text, as bytes on the wire rather than characters."""
    count = len(text.encode("utf-8"))
    return f"{count}b" if count < 1024 else f"{count / 1024:.1f}kb"


def _common_prefix(values: list[str]) -> str:
    if not values:
        return ""
    shortest = min(values, key=len)
    for index, char in enumerate(shortest):
        if any(value[index] != char for value in values):
            return shortest[:index]
    return shortest
