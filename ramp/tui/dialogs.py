"""Modal questions: permission prompts and model choices.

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

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, ClassVar

from textual import on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.events import Key
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Markdown, OptionList, Static
from textual.widgets.option_list import Option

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
#: Asked once, before the session starts, when a project's .ramp.yaml declares hooks,
#: skill directories, providers or another executable part this machine has not yet
#: trusted. Escape is "not now": nothing executable loads.
TRUST_CHOICES: tuple[Choice, ...] = (
    Choice("t", "Trust this project", "trust", variant="primary"),
    Choice("o", "This run only", "once"),
    Choice("n", "Not now", "no", variant="error"),
)

PERMISSION_CHOICES: tuple[Choice, ...] = (
    Choice("y", "Allow once", "yes", variant="primary"),
    Choice("a", "Always this", "always"),
    Choice("n", "Deny", "no", variant="error"),
    Choice("!", "Auto mode", "auto", variant="warning"),
)


class ModelPicker(ModalScreen[str]):
    """Pick one model for one role, from a scrolling list.

    Deliberately *not* a `ChoiceDialog`. That one lays its answers out in a `Horizontal`
    row which does not wrap, so it is sized for about four short labels -- see its own
    CSS comment. A model list is neither short nor bounded: three endpoints here already
    make three entries, and an Ollama box with a dozen pulled models would make twelve.

    `OptionList` scrolls, so the list length stops mattering, and it is verified present
    in the installed Textual (8.2.8) rather than taken from a documentation snippet.

    The current assignment is pre-highlighted, so the common answer -- "yes, that one" --
    is a single keypress, and escape keeps what is already configured rather than
    clearing it.
    """

    DEFAULT_CSS = """
    ModelPicker {
        align: center middle;
    }
    ModelPicker > #dialog {
        width: 70%;
        max-width: 90%;
        height: auto;
        max-height: 80%;
        border: round $ramp-accent;
        background: $surface;
        padding: 1 2;
    }
    ModelPicker #question {
        color: $ramp-text;
        margin: 0 0 1 0;
    }
    ModelPicker #detail {
        color: $ramp-muted;
        margin: 0 0 1 0;
    }
    ModelPicker OptionList {
        height: auto;
        max-height: 12;
        background: $surface;
        border: none;
    }
    ModelPicker #escape-hint {
        color: $ramp-faint;
        margin: 1 0 0 0;
    }
    """

    BINDINGS: ClassVar = [Binding("escape", "refuse", "Keep current", show=False)]

    def __init__(
        self,
        role: str,
        refs: tuple[str, ...],
        *,
        current: str = "",
        detail: str = "",
    ) -> None:
        super().__init__()
        self.role = role
        self.refs = refs
        self.current = current
        self.detail = detail
        #: Kept for tests: Textual 8.x `Static` does not expose its content back.
        self.question_text = f"which model runs {role}?"

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Static(safe(self.question_text), id="question")
            if self.detail:
                yield Static(safe(self.detail), id="detail")
            # Identity by INDEX, never by Option id. An id is required to be unique and
            # a ref is not -- one endpoint serving `llama3:8b` and `org/llama3:8b`
            # shortens both to the same ref, and `OptionList` then raises DuplicateID
            # while the screen mounts: the picker crashed the TUI for having two
            # similar models. The index is unique by construction.
            yield OptionList(*(Option(safe(ref)) for ref in self.refs), id="choices")
            yield Static(styled("faint", "enter to choose · esc keeps current"), id="escape-hint")

    def on_mount(self) -> None:
        options = self.query_one("#choices", OptionList)
        if self.current in self.refs:
            options.highlighted = self.refs.index(self.current)
        options.focus()

    @on(OptionList.OptionSelected)
    def _selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        self.dismiss(self.refs[event.option_index])

    def action_refuse(self) -> None:
        self.dismiss(self.current)

#: Every line of the manager's key legend fits this many columns. 66 because the dialog
#: is 90% of the terminal and pads 2 either side, so an 80-column terminal -- the
#: narrowest anyone still uses, and the width `cli/wizard.py` budgets its table against
#: -- leaves 68. One line over it is not cosmetic: the tail is cut mid-word and `r
#: rescan` and `esc close` simply vanish, which is worse than showing no legend at all.
#: A test holds the budget.
LEGEND_WIDTH = 66

LEGEND: tuple[str, ...] = (
    "enter  use now (session)    m/b/k  save as main/sub/mech",
    "s  scan host    r  rescan    d  drop provider    esc  close",
    "lower-case mark = primary · upper-case = fallback",
)


@dataclass(frozen=True, slots=True)
class ManagerResult:
    """What the user asked the manager to do. Applying it is the caller's job.

    The screen stays a view: it knows how to show rows and which key means what, and
    nothing about writing config or confirming a deletion. That keeps every mutation in
    one testable place (`ramp/provider/admin.py` plus the command handler) rather than
    spread into a Textual screen where it can only be reached by driving a terminal.
    """

    action: str
    ref: str = ""
    provider: str = ""
    role: str = ""


class ModelManager(ModalScreen[ManagerResult | None]):
    """Everything about which model runs what, in one place.

    `/model` listed refs as text and made you retype one; `/models` walked all three
    roles; `/keep` promoted the current pick; `/model <host>` borrowed from an address.
    Four commands for one question -- and the one most people try first, bare `/model`,
    was the only one that could not act on what it had just shown you.

    The keys name their consequence rather than relying on the command name to carry it,
    which is what lets session-only and saved live on one screen: `enter` uses a model
    now, `m`/`b`/`k` write it as a role's primary. That distinction was previously the
    difference between `/model` and `/models`, one letter apart, and nothing said so.
    """

    DEFAULT_CSS = """
    ModelManager {
        align: center middle;
    }
    ModelManager > #dialog {
        width: 90%;
        max-width: 110;
        height: auto;
        max-height: 90%;
        border: round $ramp-accent;
        background: $surface;
        padding: 1 2;
    }
    ModelManager #heading {
        color: $ramp-muted;
        margin: 0 0 1 0;
    }
    ModelManager OptionList {
        height: auto;
        max-height: 14;
        background: $surface;
        border: none;
    }
    ModelManager #keys {
        color: $ramp-faint;
        margin: 1 0 0 0;
    }
    """

    BINDINGS: ClassVar = [
        Binding("escape", "close", "Close", show=False),
        Binding("m", "assign('main')", "main", show=False),
        Binding("b", "assign('subagent')", "subagent", show=False),
        Binding("k", "assign('mechanical')", "mechanical", show=False),
        Binding("d", "drop", "Drop", show=False),
        Binding("s", "scan", "Scan a host", show=False),
        Binding("r", "rescan", "Rescan", show=False),
    ]

    def __init__(self, rows: Sequence[Any], *, current: str = "") -> None:
        super().__init__()
        self.rows = list(rows)
        self.current = current
        #: Kept for tests: Textual 8.x `Static` does not expose its content back.
        self.heading_text = "models · enter uses one now, m/b/k save it to a role"
        # Two lines, because one did not fit: at 80 columns -- the narrowest terminal
        # anyone still uses, and the width the wizard's table is budgeted against -- the
        # tail was cut off mid-word, so `r rescan` and `esc close` were invisible. A
        # legend that hides half the keys is worse than no legend.
        self.keys_text = "\n".join(LEGEND)

    def _line(self, row: Any) -> str:
        """One row, padded. Widths come from the data so a long vLLM id still lines up."""
        ref_width = max((len(r.ref) or len(r.provider) for r in self.rows), default=20)
        ref_width = min(max(ref_width, 18), 52)
        if not row.selectable:
            return f"✗ {row.provider:<{ref_width}}  {row.error[:28]}"
        window = f"{row.context_window:,}" if row.context_window else "?"
        active = " ←" if row.ref == self.current else ""
        return f"  {row.ref:<{ref_width}}  {window:>9}  {row.marks:<4}{active}"

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Static(safe(self.heading_text), id="heading")
            # Identity by INDEX, for the reason `ModelPicker` records: a ref is not
            # unique -- one endpoint serving `llama3:8b` and `org/llama3:8b` shortens
            # both to the same thing -- and an `Option` id must be, so ids raised
            # DuplicateID while the screen mounted.
            yield OptionList(*(Option(safe(self._line(r))) for r in self.rows), id="rows")
            yield Static(styled("faint", safe(self.keys_text)), id="keys")

    def on_mount(self) -> None:
        options = self.query_one("#rows", OptionList)
        refs = [r.ref for r in self.rows]
        if self.current in refs:
            options.highlighted = refs.index(self.current)
        else:
            options.highlighted = next(
                (i for i, r in enumerate(self.rows) if r.selectable), 0
            )
        options.focus()

    @property
    def _highlighted(self) -> Any | None:
        options = self.query_one("#rows", OptionList)
        at = options.highlighted
        return self.rows[at] if at is not None and at < len(self.rows) else None

    @on(OptionList.OptionSelected)
    def _selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        row = self.rows[event.option_index]
        if not row.selectable:
            return
        self.dismiss(ManagerResult("use", ref=row.ref, provider=row.provider))

    def action_assign(self, role: str) -> None:
        row = self._highlighted
        if row is None or not row.selectable:
            return
        self.dismiss(ManagerResult("assign", ref=row.ref, provider=row.provider, role=role))

    def action_drop(self) -> None:
        row = self._highlighted
        if row is None:
            return
        self.dismiss(ManagerResult("drop", provider=row.provider))

    def action_scan(self) -> None:
        self.dismiss(ManagerResult("scan"))

    def action_rescan(self) -> None:
        self.dismiss(ManagerResult("rescan"))

    def action_close(self) -> None:
        self.dismiss(None)


class PlanDialog(ModalScreen[str]):
    """The plan, and the one decision that ends plan mode.

    Modeled on `ModelPicker`, not `ChoiceDialog` -- that one lays its answers in a
    Horizontal row sized for about four short labels, and these labels are sentences
    over a body that is unbounded. The plan scrolls; the buttons stack vertically;
    nothing clips. The full text is always in PLAN.md, and the hint says so.

    Answers: "approve" (land on the remembered mode -- the default, so Enter
    approves), "auto", "manual", "tweak" (stay in plan mode; esc is the same,
    because a dismissed question is never consent).
    """

    DEFAULT_CSS = """
    PlanDialog {
        align: center middle;
    }
    PlanDialog > #dialog {
        width: 80%;
        max-width: 100;
        height: auto;
        max-height: 90%;
        border: round $ramp-accent;
        background: $surface;
        padding: 1 2;
    }
    PlanDialog #plan-title {
        color: $ramp-text;
        text-style: bold;
        margin: 0 0 1 0;
    }
    PlanDialog #plan-body {
        max-height: 60%;
        background: $surface;
        border: none;
        margin: 0 0 1 0;
    }
    PlanDialog .plan-choice {
        width: 100%;
        margin: 0 0 0 0;
    }
    PlanDialog #plan-hint {
        color: $ramp-faint;
        margin: 1 0 0 0;
    }
    """

    BINDINGS: ClassVar = [Binding("escape", "tweak", "Keep planning", show=False)]

    def __init__(self, title: str, body: str, resume_label: str) -> None:
        super().__init__()
        self.plan_title = title
        self.body_text = body
        self.resume_label = resume_label
        #: Kept for tests: Textual 8.x `Static` does not expose its content back.
        self.question_text = f"approve this plan? — {title}"

    def _choices(self) -> list[tuple[str, str, str]]:
        """(key, label, value). The fixed entry equal to the remembered mode drops."""
        rows = [("y", f"y  Approve — back to {self.resume_label}", "approve")]
        if self.resume_label != "AUTO":
            rows.append(("a", "a  Approve into AUTO", "auto"))
        if self.resume_label != "MANUAL":
            rows.append(("m", "m  Approve into MANUAL", "manual"))
        rows.append(("t", "t  Tweak the plan", "tweak"))
        return rows

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Static(safe(self.plan_title), id="plan-title")
            with VerticalScroll(id="plan-body"):
                yield Markdown(self.body_text)
            for _key, label, value in self._choices():
                yield Button(
                    label,
                    id=f"choice-{value}",
                    classes="plan-choice",
                    variant="warning" if value == "auto" else "primary" if value == "approve" else "default",
                )
            yield Static(
                styled("faint", "full plan is in PLAN.md · esc = keep planning"),
                id="plan-hint",
            )

    def on_mount(self) -> None:
        self.query_one("#choice-approve", Button).focus()

    def on_button_pressed(self, event: object) -> None:
        button_id = str(getattr(getattr(event, "button", None), "id", "") or "")
        if button_id.startswith("choice-"):
            self.dismiss(button_id.removeprefix("choice-"))

    def on_key(self, event: Key) -> None:
        # Letters answer directly; matched by character so shifted/keypad variants
        # cannot miss (see ChoiceDialog's punctuation-trap comment).
        char = (event.character or "").lower()
        for key, _label, value in self._choices():
            if char == key:
                event.stop()
                self.dismiss(value)
                return

    def action_tweak(self) -> None:
        self.dismiss("tweak")


class AskDialog(ModalScreen[str]):
    """The model's question: quick-answer buttons and a free-text line.

    Modeled on `PlanDialog`, not `ChoiceDialog` -- the options are the model's own
    words, unbounded in length, so they stack vertically and never clip. Free text is
    always available underneath, because the options are shortcuts, not the answer
    space. No letter matching: the `Input` owns the keyboard while focused, so keys
    navigate (tab/arrows) and enter answers -- a stray keystroke can never answer a
    question by accident.

    Dismissing with "" is the no-answer path, and every route out that is not an
    explicit answer takes it: escape, ctrl-c, a cancelled turn.
    """

    DEFAULT_CSS = """
    AskDialog {
        align: center middle;
    }
    AskDialog > #dialog {
        width: 80%;
        max-width: 100;
        height: auto;
        border: round $ramp-accent;
        background: $surface;
        padding: 1 2;
    }
    AskDialog #question {
        color: $ramp-text;
        margin: 0 0 1 0;
    }
    AskDialog .ask-option {
        width: 100%;
        margin: 0 0 0 0;
    }
    AskDialog #answer {
        margin: 1 0 0 0;
    }
    AskDialog #ask-hint {
        color: $ramp-faint;
        margin: 1 0 0 0;
    }
    """

    BINDINGS: ClassVar = [Binding("escape", "refuse", "No answer", show=False)]

    def __init__(self, question: str, options: tuple[str, ...] = ()) -> None:
        super().__init__()
        #: Kept for tests: Textual 8.x `Static` does not expose its content back.
        self.question_text = question
        self.options = options

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Static(safe(self.question_text), id="question")
            # Identity by INDEX, like ModelPicker: option text is arbitrary and two
            # options may render identically, but the index is unique by construction.
            for index, option in enumerate(self.options):
                yield Button(
                    option,
                    id=f"option-{index}",
                    classes="ask-option",
                    variant="primary" if index == 0 else "default",
                    compact=True,
                )
            yield Input(placeholder="type an answer…", id="answer")
            yield Static(
                styled("faint", "enter answers · tab moves · esc = no answer"),
                id="ask-hint",
            )

    def on_mount(self) -> None:
        # First option focused when there are options, so the common case is one
        # keypress; otherwise the text line, so typing starts immediately.
        if self.options:
            self.query_one("#option-0", Button).focus()
        else:
            self.query_one("#answer", Input).focus()

    @on(Button.Pressed)
    def _pressed(self, event: Button.Pressed) -> None:
        index = int((event.button.id or "option-0").removeprefix("option-"))
        event.stop()
        self.dismiss(self.options[index])

    @on(Input.Submitted)
    def _submitted(self, event: Input.Submitted) -> None:
        event.stop()
        # Enter on an empty line is a no-op, not a refusal: refusing takes an
        # explicit escape, so a reflexive enter cannot dismiss the question.
        if event.value.strip():
            self.dismiss(event.value.strip())

    def action_refuse(self) -> None:
        self.dismiss("")
