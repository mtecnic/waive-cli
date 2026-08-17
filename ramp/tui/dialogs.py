"""Modal questions: permission prompts and escalations.

These used to be a warning line in the transcript plus an instruction to type `y`,
`n` or `a` into the prompt. Three things were wrong with that. The question scrolled
away like any other line, so a slow answer meant hunting for what was being asked.
The answer went through the same input box as a prompt for the model, which is a
route to accidentally sending "y" to a 27B as a task. And nothing said which keys
were valid except the question text itself.

A modal fixes all three: it stays put, it owns the keyboard while it is up, and the
choices are on screen as buttons you can click.

Two Textual details worth knowing before changing this:

- ``push_screen(..., wait_for_dismiss=True)`` raises ``NoActiveWorker`` unless it is
  called from a Textual worker. Permission handlers are called from the session
  actor's task, which is not one, so the callback-plus-future form is the only option
  here. That is also what the old free-text path used, for the same reason.
- ``Screen`` has no ``on_key`` of its own, so the letter handling below is a real
  handler rather than an override, and it must not swallow keys it does not own --
  ctrl+c has to keep reaching the app or a modal becomes a trap.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import ClassVar

from textual import on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.events import Key
from textual.screen import ModalScreen
from textual.widgets import Button, Static

from ramp.tui.markup import safe
from ramp.tui.theme import styled


@dataclass(frozen=True, slots=True)
class Choice:
    """One answer: a letter, a label, and what the caller gets back."""

    key: str
    label: str
    value: str
    # Button variant. "error" is reserved for the choice that refuses, so the
    # destructive-looking one is never the one you hit by reflex.
    variant: str = "default"


class ChoiceDialog(ModalScreen[str]):
    """A question with a fixed set of answers, by keypress or click."""

    DEFAULT_CSS = """
    ChoiceDialog {
        align: center middle;
    }
    ChoiceDialog > #dialog {
        width: auto;
        /* 90%, and the labels below are kept short, because a Horizontal row does
           not wrap: an over-long choice is silently clipped mid-word rather than
           moved to the next line. Checked by render at 80 columns. */
        max-width: 90%;
        height: auto;
        border: round $ramp-accent;
        background: $surface;
        padding: 1 2;
    }
    ChoiceDialog #question {
        color: $ramp-text;
        margin: 0 0 1 0;
    }
    ChoiceDialog #detail {
        color: $ramp-muted;
        margin: 0 0 1 0;
    }
    ChoiceDialog #choices {
        width: auto;
        height: auto;
    }
    ChoiceDialog Button {
        margin: 0 1 0 0;
    }
    ChoiceDialog #escape-hint {
        color: $ramp-faint;
        margin: 1 0 0 0;
    }
    """

    # Only the escape hatch is a binding. The answer letters vary per dialog, so they
    # are matched in on_key rather than declared here.
    BINDINGS: ClassVar = [Binding("escape", "refuse", "Cancel", show=False)]

    def __init__(
        self,
        question: str,
        choices: tuple[Choice, ...],
        *,
        detail: str = "",
        escape_value: str = "",
    ) -> None:
        super().__init__()
        self.question = question
        self.choices = choices
        self.detail = detail
        # What escape and a cancelled turn mean. Always the refusing answer: a
        # dismissed question must never be read as consent.
        self.escape_value = escape_value or (choices[-1].value if choices else "")

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Static(self.question, id="question")
            if self.detail:
                yield Static(styled("muted", safe(self.detail)), id="detail")
            with Horizontal(id="choices"):
                for choice in self.choices:
                    # compact drops Button's top and bottom edge rows. Those are the
                    # same kind of terminal furniture that was stripped off
                    # Collapsible earlier; a three-row-tall button in a dialog this
                    # small is mostly chrome.
                    yield Button(
                        f"{choice.key.upper()}  {choice.label}",
                        variant=choice.variant,  # type: ignore[arg-type]
                        id=f"choice-{choice.value}",
                        compact=True,
                    )
            yield Static(
                styled("faint", "press a letter, click, or esc to refuse"),
                id="escape-hint",
            )

    def on_mount(self) -> None:
        # Focus the first choice so enter answers without reaching for the mouse, and
        # so the dialog is obviously the thing with the keyboard.
        buttons = self.query(Button)
        if buttons:
            buttons.first().focus()

    def on_key(self, event: Key) -> None:
        # Match on the character, not the key name. Textual names punctuation keys --
        # "!" arrives as "exclamation_mark" -- so comparing against event.key silently
        # never fires for anything but a letter, which is how the auto-mode button was
        # unreachable by keyboard the first time round.
        pressed = event.character or event.key
        for choice in self.choices:
            if pressed == choice.key:
                event.stop()
                self.dismiss(choice.value)
                return

    @on(Button.Pressed)
    def _pressed(self, event: Button.Pressed) -> None:
        value = (event.button.id or "").removeprefix("choice-")
        event.stop()
        self.dismiss(value)

    def action_refuse(self) -> None:
        self.dismiss(self.escape_value)


# The two questions ramp actually asks. Kept here so the letters and their meanings
# live next to the dialog that renders them, rather than being rebuilt at each call.
#
# Order is deliberate. The first three keep the positions they have had, so the
# muscle memory of y/a/n still works, and the one that turns off asking altogether
# sits last, past Deny, where it will not be hit by reflex. Its key is "!" for the
# same reason: no neighbouring letter, and nothing you type by accident. It carries
# the warning colour because that is what the AUTO badge already uses -- see
# modes.py -- so the mode and the button that reaches it look like the same thing.
#
# Deny stays the escape value; callers pass it explicitly rather than relying on
# "last choice wins", which this ordering would otherwise turn into consent.
PERMISSION_CHOICES: tuple[Choice, ...] = (
    Choice("y", "Allow once", "yes", variant="primary"),
    Choice("a", "Always this", "always"),
    Choice("n", "Deny", "no", variant="error"),
    Choice("!", "Auto mode", "auto", variant="warning"),
)
