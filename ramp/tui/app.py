"""Textual TUI (ARCH.md §11).

Every Textual API used here was verified against the *installed* version (8.2.8), not
against ARCH.md's snippets, which were written for the 0.x line. The prior
implementation's only logged crash was ``'CLIIDE2App' object has no attribute
'is_screen_active'`` -- an API that genuinely does not exist in 8.x.

The transcript is a scrollable column of widgets rather than one flat log, so
assistant text renders as markdown, tool output expands, and diffs are highlighted.
See ``widgets.py`` for why a flat log made all three impossible.

The UI is a pure event consumer. It never drives the loop; it renders what the actor
publishes and sends commands back on the queue. That separation is what keeps the
headless path (cli/headless.py) working from exactly the same events.
"""

from __future__ import annotations

import asyncio
import os
import signal
import time
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar

from textual import on, work
from textual.actions import SkipAction
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import VerticalScroll
from textual.screen import ModalScreen
from textual.widget import Widget
from textual.widgets import Static

from ramp.agent.goal import GoalTurn, TurnResult
from ramp.agent.loop import AgentLoop
from ramp.agent.tasks import InboxItem, steer_message
from ramp.cli.runtime import Runtime
from ramp.context.references import expand
from ramp.permission.manager import PermissionRequest
from ramp.session import events as ev
from ramp.session.actor import SessionActor
from ramp.terminal import RunningCommand
from ramp.tui import modes, splash
from ramp.tui.commands import COMMANDS, dispatch, parse
from ramp.tui.dialogs import PERMISSION_CHOICES, TRUST_CHOICES, Choice, ChoiceDialog, ModelPicker
from ramp.tui.input import PromptInput
from ramp.tui.lane import ActivityGroup, ActivityLane
from ramp.tui.markup import safe
from ramp.tui.presentation import Kind, kind_of, title_for, verb
from ramp.tui.shell import CommandLog, ShellScreen, snapshot
from ramp.tui.theme import RAMP_THEME, mark, pill, resolve, styled
from ramp.tui.widgets import (
    AssistantMessage,
    Notice,
    SessionCard,
    Thinking,
    TodoPanel,
    ToolOutput,
    UserMessage,
    looks_like_diff,
)


@dataclass(slots=True)
class PendingAsk:
    """A question waiting on the user, and the future its answer resolves."""

    text: str
    future: asyncio.Future[Any]
    #: Any modal, whatever it resolves to -- ChoiceDialog and ModelPicker answer with a
    #: string, ModelManager with an intent object. Only `is_running` and `dismiss` are
    #: ever used, which is all a ModalScreen promises, so the result type is not this
    #: registry's business.
    dialog: ModalScreen[Any] | None = None
    #: The permission question this is, when it is one: a mode change re-asks the
    #: manager whether it still needs an answer (`_settle_moot_permission_asks`).
    request: PermissionRequest | None = None


class StatusBar(Widget):
    """Model, context usage, timing and active modes, split left and right.

    Two cells in a grid rather than one string. The previous version concatenated the
    "right" group after three literal spaces, so it drifted with the width of whatever
    was on the left and was never actually right-aligned.
    """

    # The last text rendered. Textual's Static does not expose its content back, and
    # both the tests and /context need to read what the user is currently shown.
    last_text: str = ""

    def compose(self) -> ComposeResult:
        yield Static(id="status-left")
        yield Static(id="status-right")

    def show(
        self,
        *,
        state: str = "ready",
        model: str = "",
        context: str = "",
        modes: list[str] | None = None,
        elapsed: str = "",
        tokens: str = "",
        jobs: str = "",
    ) -> None:
        # A pill, and its colour is the one bit of state worth glancing at: accent
        # while a turn is running, quiet otherwise. Not `success` -- that is reserved
        # for things that actually succeeded, and "ready" is just the resting state.
        left = [pill("muted" if state == "ready" else "accent", state)]
        if elapsed:
            left.append(styled("muted", elapsed))
        if tokens:
            left.append(styled("muted", tokens))
        if jobs:
            # What ramp left running, and where -- the one place it is always visible.
            left.append(styled("accent", safe(jobs)) + styled("faint", " ctrl+o"))

        right = []
        if model:
            right.append(styled("muted", safe(model.rsplit("/", 1)[-1])))
        if context:
            right.append(styled("muted", f"ctx {context}"))
        right.extend(modes or [])

        left_text = "  ".join(left)
        right_text = "   ".join(right)
        self.last_text = f"{left_text}   {right_text}" if right_text else left_text

        cells = list(self.query(Static))
        if len(cells) == 2:
            cells[0].update(left_text)
            cells[1].update(right_text)


class HintBar(Static):
    """Slash-command matches while you type, and nothing at all otherwise.

    This used to sit under the prompt permanently, listing four key bindings. A fixed
    wall of shortcuts is read once and then becomes furniture, so it is gone: `/help`
    prints every binding, generated from BINDINGS so it cannot drift, and the prompt
    placeholder points at it. The bar now only appears when it has something specific
    to say.
    """

    def __init__(self) -> None:
        super().__init__("", id="hint")
        self.hint_text = ""
        self.display = False

    def show(self, matches: list[str]) -> None:
        if not matches:
            self.hint_text = ""
            self.display = False
            self.update("")
            return

        shown = "  ".join(styled("accent", f"/{m}") for m in matches[:8])
        more = styled("faint", f"  +{len(matches) - 8} more") if len(matches) > 8 else ""
        self.hint_text = f"{shown}{more}"
        self.display = True
        self.update(self.hint_text)


class RampApp(App[None]):
    """The ramp terminal UI."""

    # Textual binds ctrl+p to its own command palette, which both collides with the
    # plan-mode key and shows a duplicate entry in the footer. Slash commands already
    # cover discovery, so the palette is redundant here.
    ENABLE_COMMAND_PALETTE = False

    def get_css_variables(self) -> dict[str, str]:
        """Make the palette available to CSS and to markup.

        Overriding here rather than ``get_theme_variable_defaults`` because variable
        substitution is a single pass: a default of ``$foreground`` would reach the
        parser verbatim and fail every rule that used it. By this point the theme's own
        variables are resolved, so the greys can be derived from them.

        The same mapping becomes ``App.theme_variables``, which is what resolves
        ``[$ramp-muted]`` in markup -- so CSS and markup cannot disagree.
        """
        variables = super().get_css_variables()
        return {**variables, **resolve(variables)}

    CSS = """
    Screen { layout: vertical; }

    #transcript { height: 1fr; padding: 0 2; scrollbar-size-vertical: 1; }

    /* One left rail, one weight. The prompt gets a different treatment below so a
       submitted message and an empty input box are never confusable. */
    .user-message {
        margin: 0;
        padding: 0 0 0 1;
        border-left: thick $ramp-accent;
        color: $ramp-text;
    }
    .assistant-message { margin: 0; padding: 0 0 0 2; }
    /* Textual paints inline code orange, which is a colour the palette does not
       otherwise use and reads louder than the prose around it. */
    .assistant-message MarkdownBlock > .code_inline {
        color: $ramp-accent;
        background: transparent;
        text-style: none;
    }

    /* Collapsible ships with a full-width hkey rule along its top and a surface
       background. Stacked, that drew a horizontal ruler between every tool call --
       the single loudest piece of terminal furniture on screen. */
    .tool-output {
        margin: 0;
        border: none;
        background: transparent;
        padding: 0;
    }
    .tool-output > CollapsibleTitle {
        padding: 0;
        color: $ramp-muted;
        text-style: none;
    }
    .tool-output > CollapsibleTitle:focus {
        background: transparent;
        color: $ramp-accent;
        text-style: none;
    }
    .tool-output > Contents { padding: 0 0 0 1; }

    /* Tool output is FULL brightness by default. It used to be uniformly muted,
       which dimmed stack traces -- exactly the content this widget exists to show.
       Muting is now opt-in for uneventful results. */
    .tool-body {
        padding: 0 0 0 2;
        color: $ramp-text;
        border-left: solid $ramp-faint;
    }
    .tool-output.quiet .tool-body { color: $ramp-muted; }

    .notice { color: $ramp-muted; margin: 0; padding: 0 0 0 2; }
    .notice.warning { color: $ramp-warning; }
    .notice.error   { color: $ramp-error; }
    .notice.success { color: $ramp-success; }

    /* Pinned above the lane, so the plan stays visible while the transcript scrolls.
       Hidden entirely when there are no tasks. */
    #todos { height: auto; padding: 0 2; margin: 1 0 0 0; }
    .compact #todos { margin: 0; }

    /* The lane occupies no rows when nothing is running: it sets display=False, and
       a hidden widget in a vertical layout takes no height. */
    #lane { height: auto; padding: 0 2; }

    /* A folded run of work is one line. It gets the same stripped-back treatment as a
       single tool block, and its members indent inside it. */
    .activity-group { border: none; background: transparent; padding: 0; margin: 0; }
    .activity-group > CollapsibleTitle {
        padding: 0;
        color: $ramp-muted;
        text-style: none;
    }
    .activity-group > CollapsibleTitle:focus {
        background: transparent;
        color: $ramp-accent;
    }
    .activity-group > Contents { padding: 0 0 0 2; }

    #status {
        height: 1;
        background: $panel;
        color: $ramp-muted;
        padding: 0 2;
        layout: grid;
        grid-size: 2 1;
        grid-columns: 1fr auto;
    }
    #status-right { width: auto; text-align: right; }
    /* auto, not 1: a hidden widget in a vertical layout takes no rows, so the bar
       costs nothing when there are no completions to show. */
    #hint   { height: auto; padding: 0 2; color: $ramp-faint; }

    /* The rail is the transcript's mark for "you said this". The prompt keeps a rail
       of its own but never the accent one, or a submitted message and an empty input
       box read as the same thing; focus shows as a lift in the background instead. */
    #prompt {
        border: none;
        border-left: thick $ramp-faint;
        background: $surface;
        padding: 0 1;
        max-height: 12;
    }
    #prompt:focus { background: $boost; }

    /* Spacing is applied at boundaries, not per widget: a blank line appears where the
       *kind* of content changes and nowhere inside a run of the same thing. Textual CSS
       has no sibling combinator, so mount_widget marks the boundaries and these rules
       act on the mark. Density scales the one number involved.

       These come last on purpose. Every rule above sets `margin`, and a same-specificity
       rule later in the sheet wins -- written earlier, the boundary would be silently
       overridden by each widget's own margin and no spacing would happen at all. */
    /* The opening card. `round`, not `rounded` -- the latter is not a border type and
       fails CSS parsing at startup. The border costs two rows and two columns. */
    .session-card {
        border: round $ramp-faint;
        border-title-color: $ramp-muted;
        padding: 0 1;
        margin: 0;
        width: 100%;
    }

    .boundary { margin-top: 1; }
    .compact .boundary { margin-top: 0; }
    .airy .boundary { margin-top: 2; }
    """

    # Order is display order for /help, which is now the only place these are listed.
    # Most-reached-for first, quit last.
    BINDINGS: ClassVar = [
        Binding("shift+tab", "cycle_mode", "Mode", priority=True),
        Binding("ctrl+c", "cancel", "Cancel", priority=True),
        # Priority so it is seen before the prompt's own escape (clear the draft); the
        # action skips itself whenever nothing is running or a dialog is open, so both of
        # those keep the meaning escape always had there.
        Binding("escape", "stop", "Stop", priority=True),
        Binding("ctrl+u", "undo", "Undo", priority=True),
        Binding("ctrl+r", "show_diff", "Diff", priority=True),
        Binding("ctrl+o", "open_shell", "Shell", priority=True),
        # Priority, and it skips itself unless a command is running: idle, ctrl+k is the
        # prompt's delete-to-end-of-line and must stay that (the same shape as escape).
        Binding("ctrl+k", "kill_command", "Kill command", priority=True),
        # The same shape as ctrl+k: idle, it skips itself. Inside tmux, whose prefix is
        # ctrl+b, `/bg` does the same.
        Binding("ctrl+b", "background_command", "Background command", priority=True),
        Binding("ctrl+p", "toggle_plan", "Plan", priority=True),
        Binding("ctrl+l", "clear", "Clear"),
        # priority, because TextArea binds ctrl+z to its own undo stack and the prompt
        # almost always has focus. Job control wins the key: it is what ctrl+z means
        # everywhere else in a terminal, and the prompt keeps up/down history anyway.
        Binding("ctrl+z", "suspend", "Suspend", priority=True),
        Binding("ctrl+d", "quit", "Quit", priority=True),
    ]

    def __init__(
        self, runtime: Runtime, model_ref: str | None = None, *, restore_mode: bool = False
    ) -> None:
        super().__init__()
        #: Whether to reopen in the workspace's remembered mode (`mode_memory`): only
        #: when the launch named no mode of its own.
        self.restore_mode = restore_mode
        # Register before mount, and assign by *name* -- passing the Theme object raises
        # InvalidThemeError. Everything else follows from it: the palette derives its
        # greys from $foreground and its accent from $primary.
        self.register_theme(RAMP_THEME)
        self.theme = "ramp"
        self.runtime = runtime
        self.model_ref = model_ref
        #: Providers borrowed this session by `/model <address>`. `ProviderRegistry.adopt`
        #: writes no config on purpose -- a model borrowed from someone else's box must
        #: not become this machine's default -- so `/keep` needs to know which providers
        #: exist only in this process and would have to be written before a role can
        #: name one.
        self.adopted: dict[str, str] = {}
        self.actor: SessionActor | None = None
        self.loop: AgentLoop | None = None
        #: The step the turn in flight is on, from `TurnStart`, for `/steps`.
        self.turn_iteration = 0
        self.session_id: str | None = None
        self.last_context: str = ""
        # A queue, not a single slot. Parallel work (subagents, concurrent tools) can
        # raise two questions at once; overwriting one orphans its future and the turn
        # waiting on it hangs forever.
        self._pending_asks: deque[PendingAsk] = deque()
        #: An approved plan waiting for the planning turn to end so its execution turn
        #: can start. Approving IS the instruction to go, and until 2026-09-11 the TUI
        #: treated it as the end of the conversation.
        self._execute_plan_next = False
        self._busy = False
        self._turn_started = 0.0
        self._assistant: AssistantMessage | None = None
        self._thinking: Thinking | None = None
        self._reasoning = ""
        self._last_reasoning = ""
        # Call ids already announced, so the second, detailed start event for the
        # same call updates the lane rather than counting as another activity.
        self._started_calls: set[str] = set()
        self._tokens = ""
        self._turn_done: asyncio.Future[TurnResult] | None = None
        # The run of same-kind tool calls currently folding into one transcript line,
        # and the last one completed -- /last reprints it in full.
        self._group: ActivityGroup | None = None
        self.last_group: ActivityGroup | None = None
        #: Every command this session ran, for the shell screen (`ctrl+o`).
        self.shell_commands = CommandLog()
        #: The user's own `!` commands since the last prompt, for the model to read.
        self._shell_notes: list[str] = []
        self._user_command: asyncio.Task[None] | None = None
        #: Background processes already announced as exited, so each is said once.
        self._announced_exits: set[str] = set()
        self._last_jobs = ""
        #: What the session is getting ready (`SessionPreparing`), "" once it is.
        self._preparing = ""
        self._goal_task: asyncio.Task[None] | None = None
        self._session_label = ""
        self._last_task = ""

    # --- layout ---------------------------------------------------------------------

    def compose(self) -> ComposeResult:
        # Two chrome rows when idle. Header showed the app's own name in a full-width
        # coloured band -- the most terminal-ish element on screen -- and Footer
        # permanently listed seven bindings that the hint bar carries contextually.
        yield VerticalScroll(id="transcript")
        yield TodoPanel()
        yield ActivityLane()
        # Prompt directly under the lane, status last. The lane narrates in the present
        # tense about work in flight, so it belongs against the thing you are typing
        # into; the status bar is a footer and reads as one at the bottom. The hint bar
        # stays with the prompt because it is about what you are typing, not about the
        # session.
        yield PromptInput(completions=[c.name for c in COMMANDS.commands])
        yield HintBar()
        yield StatusBar(id="status")

    @property
    def transcript(self) -> VerticalScroll:
        return self.query_one("#transcript", VerticalScroll)

    @property
    def status(self) -> StatusBar:
        return self.query_one("#status", StatusBar)

    @property
    def prompt(self) -> PromptInput:
        return self.query_one(PromptInput)

    async def write(self, text: str, level: str = "info") -> None:
        """Append a one-line notice -- the common case for commands and events."""
        await self.mount_widget(Notice(text, level))

    async def write_block(self, lines: list[str], level: str = "info") -> None:
        """Append several lines as ONE notice.

        Seven command handlers used to emit N separate zero-margin widgets in a loop,
        which is the real reason command output rendered as a solid block -- margins
        were only half the story. One widget means one margin to tune.
        """
        rendered = [line for line in lines if line is not None]
        if rendered:
            await self.mount_widget(Notice("\n".join(rendered), level))

    async def mount_widget(self, widget: Widget) -> None:
        # Anything else reaching the transcript ends the current fold, so a summary
        # line can never swallow work that happened after the text below it.
        if self._group is not None and widget is not self._group:
            self._group = None

        # A blank line goes where the kind of content changes, and nowhere inside a run
        # of the same thing. Uniform per-widget margins spent a line between every pair
        # of tool summaries, which is most of what made the screen feel loose.
        previous = self.transcript.children[-1] if self.transcript.children else None
        if (
            previous is not None
            and _content_kind(previous) != _content_kind(widget)
            # Markdown ends a paragraph with a blank line of its own, so adding a
            # boundary after prose spends two lines where every other seam spends one.
            and not isinstance(previous, AssistantMessage)
        ):
            widget.add_class("boundary")
        await self.transcript.mount(widget)
        self.transcript.scroll_end(animate=False)

    # --- lifecycle ------------------------------------------------------------------

    async def on_mount(self) -> None:
        self.title = "waive"
        self.sub_title = str(self.runtime.workdir)

        self.runtime.set_confirm_handler(self._confirm)
        self.runtime.set_plan_handler(self._approve_plan)
        self.runtime.set_ask_handler(self._ask_user)
        self.runtime.set_event_sink(self._relay_subagent)
        self.lane.killable = lambda: self.running_commands() > 0

        pending = self.runtime.project_trust
        if pending is not None and not pending.trusted:
            # Awaiting a dialog on the message pump wedges the app (see the lesson at
            # _confirm), so the trust question and the session start it gates run in
            # a worker. Untrusted projects are the only path that takes it; every
            # other mount stays synchronous, which is what the mount tests expect.
            self.run_worker(self._boot_after_trust(), exclusive=True, group="boot")
            return
        await self._boot()

    async def _boot_after_trust(self) -> None:
        report = self.runtime.project_trust
        assert report is not None
        listing = report.manifest.describe()
        shown = listing[:8] + ([f"…and {len(listing) - 8} more (waive trust --show)"] if len(listing) > 8 else [])
        answer = await self._choose(
            f"This project's .ramp.yaml wants to run things ({report.directory.name}). Trust it?",
            TRUST_CHOICES,
            detail="\n".join(shown),
            escape_value="no",
        )
        if answer in ("trust", "once"):
            await self.runtime.grant_project_trust(persist=answer == "trust")
        await self._boot()

    async def _boot(self) -> None:
        """Start the session. Split from on_mount so the trust question can precede it."""
        session, actor, loop = await self.runtime.start_session(model_ref=self.model_ref)
        self.actor = actor
        self.loop = loop
        self.session_id = session.id
        await self._restore_remembered_mode()
        self.apply_density()
        self.refresh_status()
        self._session_label = f"{_shorten(self.runtime.workdir)} · session {session.id[:8]}"
        # Textual's driver re-enters application mode on SIGCONT and publishes this;
        # without a handler the app comes back correct but with nothing focused.
        self.app_resume_signal.subscribe(self, self._on_resumed)
        # The elapsed time was only recomputed when some event happened to refresh the
        # bar, so during a long wait -- a shell command, an unanswered permission
        # prompt -- it froze at whatever it last happened to say. A live run showed
        # "working · 11s" beside a lane counting 68s.
        self.set_interval(1.0, self._tick_status)

        # The card itself is mounted by _announce, which is the event that knows what
        # the session is carrying. Mounting a half-filled one here and editing it later
        # would put an empty box on screen for the length of a session handshake.
        self.prompt.focus()
        self.consume_events()

    def _relay_subagent(self, origin: str, event: object) -> None:
        """Narrate a subagent's work under the lane.

        Called from the subagent's own drain loop, so it must not await, must not raise,
        and must not mount anything: a delegation with three subagents would otherwise
        interleave three transcripts into one column. Only the newest line survives --
        this is a progress indicator, not a record.
        """
        # Subagents' commands are the session's commands too: the shell screen lists them.
        if isinstance(event, ev.ToolCallStartEvent) and event.name == "terminal":
            self.shell_commands.started(event.call_id, str(event.arguments.get("command", "")), origin)
        elif isinstance(event, ev.ToolResultEvent) and event.name == "terminal":
            self.shell_commands.finished(event.call_id, event.result, event.duration_ms)
        if isinstance(event, ev.ToolCallStartEvent):
            # Only the detailed one. The stream publishes a first, argument-less event
            # as soon as the *name* is known, and relaying that produced lines reading
            # "Reading" with nothing after them.
            if not event.arguments:
                return
            detail = _running_detail(event.arguments)
            doing = verb(kind_of(event.name), running=True)
            self.lane.relay(origin, f"{origin} · {doing} {detail}".rstrip())
        elif isinstance(event, (ev.TurnComplete, ev.TurnCancelled, ev.ErrorEvent)):
            self.lane.relay(origin, "")

    async def on_unmount(self) -> None:
        if self._user_command is not None and not self._user_command.done():
            self._user_command.cancel()
            await asyncio.gather(self._user_command, return_exceptions=True)
        if self.actor is not None:
            await self.actor.stop()
        await self.runtime.aclose()

    # --- input ----------------------------------------------------------------------

    @on(PromptInput.Submitted)
    async def on_submit(self, event: PromptInput.Submitted) -> None:
        # `text` is the prompt with pastes expanded -- what the model gets. `display`
        # keeps the collapsed markers, and is the only form the transcript ever shows:
        # a 12kb paste is already unreadable in a prompt box, and it does not become
        # readable by being mounted in the scrollback.
        text = event.text

        command = parse(text)
        if command is not None:
            await self.mount_widget(UserMessage(event.display))
            # As a WORKER, never awaited on the message pump. A command that opens a
            # dialog (`/models`, `/undo`) awaits a future whose resolving callback is
            # itself queued on this pump -- awaiting dispatch here deadlocked the
            # entire TUI the moment the dialog appeared, keyboard included. Reproduced
            # hard: 200 seconds, zero paints, unkillable short of the terminal.
            self.run_worker(dispatch(self, *command), exclusive=False)
            return

        if text.startswith("!"):
            await self._submit_user_command(text[1:].strip())
            return

        if self.goal_running:
            await self.write(
                "a goal loop is running — esc to stop it first", "warning"
            )
            return

        if self._busy:
            await self._steer(text, event.display)
            return

        if self._user_command is not None and not self._user_command.done():
            await self.write("your ! command is still running — ctrl+k stops it", "warning")
            return

        expansion = expand(text, self.runtime.workdir)
        self._last_task = text
        self.prompt.suggest("")
        await self.mount_widget(UserMessage(event.display))
        if expansion.included:
            await self.write(f"included: {', '.join(expansion.included)}")
        if expansion.images:
            await self.write(f"attached: {', '.join(expansion.images)}")

        if self.actor is not None:
            prompt = expansion.prompt
            if self._shell_notes:
                # What the user ran with `!` since the last prompt, ahead of what they
                # now ask: the model reads it as context, the transcript already showed it.
                prompt = "\n\n".join([*self._shell_notes, prompt])
                self._shell_notes.clear()
            self._begin_turn()
            await self.actor.prompt(prompt)

    def _begin_turn(self) -> None:
        """Show the turn as running the moment it is sent, not when the loop's first
        `TurnStart` arrives. Anything the session still has to get ready happens before
        that event, and the screen used to look idle for all of it."""
        self._busy = True
        self._turn_started = time.monotonic()
        self.lane.clear()
        self.lane.start(Kind.OTHER, self._preparing or "starting")
        self.refresh_status()

    async def _steer(self, text: str, display: str) -> None:
        """A message typed while the agent is working, sent to it mid-turn.

        It used to be refused -- "still working, esc to stop first" -- so the only way to
        say "not that file" was to throw the turn away. Now it waits in the session's
        inbox and reaches the model at its next step, the one point where no tool call
        is half-recorded (`agent/tasks.py`).
        """
        inbox = self.loop.inbox if self.loop is not None else None
        if inbox is None:
            await self.write("still working — esc to stop first", "warning")
            return
        expansion = expand(text, self.runtime.workdir)
        inbox.put(InboxItem(message=steer_message(expansion.prompt), label="your message reached the agent"))
        await self.mount_widget(UserMessage(display))
        await self.write("queued — it reaches the agent at its next step (esc stops the turn)")

    async def _submit_user_command(self, command: str) -> None:
        if not command:
            await self.write("type a command after ! to run it in the session's shell")
            return
        if self._busy or self.goal_running:
            # One shell state, two writers: the agent's next command would start wherever
            # the user's `cd` left it, mid-turn, with nobody having said so.
            await self.write(
                "the agent is using the shell — esc to stop it, or ctrl+o to look", "warning"
            )
            return
        if self._user_command is not None and not self._user_command.done():
            await self.write("your last ! command is still running — ctrl+k stops it", "warning")
            return
        await self.mount_widget(UserMessage(f"!{command}"))
        self._user_command = asyncio.create_task(self._run_user_command(command))

    @on(PromptInput.Changed)
    def on_prompt_changed(self) -> None:
        # A Changed message can still be in flight while the screen is being torn
        # down, so the hint bar may already be gone.
        hint = self.query("#hint")
        if hint:
            hint.first(HintBar).show(self.prompt.suggestions())

    # --- actions --------------------------------------------------------------------

    def action_open_shell(self, tab: str = "commands") -> None:
        """ctrl+o: every command this session ran, and everything still running."""
        if isinstance(self.screen, ShellScreen):
            self.pop_screen()
            return
        if len(self.screen_stack) > 1:
            raise SkipAction()  # a dialog is open and is owed its answer first
        self.push_screen(ShellScreen(self.shell_commands, self.runtime.terminals, tab=tab))

    def running_commands(self) -> int:
        return sum(len(t.running) for t in self.runtime.terminals().values())

    async def action_kill_command(self) -> None:
        """ctrl+k: stop the command the turn is waiting on -- not the turn.

        Idle, the key is the prompt's (delete to end of line), so the action skips itself
        unless something is running, exactly as escape does.
        """
        if len(self.screen_stack) > 1 or not self.running_commands():
            raise SkipAction()
        killed = []
        for terminal in self.runtime.terminals().values():
            killed.extend(await terminal.kill_running())
        if killed:
            names = ", ".join(safe(c.command[:40]) for c in killed)
            await self.write(f"stopped {names} — the turn carries on", "warning")

    async def action_background_command(self) -> None:
        """ctrl+b: move the command the turn is waiting on to the background.

        It keeps running, the turn gets its answer at once, and `process` can read its
        log or watch it. Idle, the key passes through, as ctrl+k's does.
        """
        if len(self.screen_stack) > 1 or not self.running_commands():
            raise SkipAction()
        await self.background_commands()

    async def background_commands(self) -> None:
        """What ctrl+b and `/bg` both do."""
        moved: list[RunningCommand] = []
        stuck: list[RunningCommand] = []
        for terminal in self.runtime.terminals().values():
            moved.extend(terminal.detach_running())
            stuck.extend(c for c in terminal.running.values() if c not in terminal.detachable())
        if moved:
            names = ", ".join(safe(c.command[:40]) for c in moved)
            await self.write(f"moved {names} to the background — it keeps running", "info")
        elif stuck:
            await self.write(
                "a command in a pseudo-terminal cannot be moved to the background — ctrl+k stops it",
                "warning",
            )
        else:
            await self.write("no command is running")

    async def _run_user_command(self, command: str) -> None:
        """`!command`: the user's own, in the session's shell, for the model to read next."""
        from ramp.terminal.foreground import run_command
        from ramp.util.env import TERMINAL_EXTRA, child_env
        from ramp.util.text import cut_middle

        terminal = self.runtime.terminal_for(self.session_id or "")
        key = f"user-{time.monotonic_ns()}"
        self.shell_commands.started(key, command, "you")
        self.lane.start(kind_of("terminal"), command)
        try:
            # The full environment: this argv is the user's, typed at their own prompt.
            # The allowlist exists for argv the model chose (invariant 19).
            result = await run_command(
                command,
                self.runtime.workdir,
                env=child_env("all", extra=TERMINAL_EXTRA),
                state=terminal.state_for_next_command(),
                tracker=terminal,
            )
        finally:
            self.lane.finish()
        terminal.note(result)
        killed = result.session_id in terminal.killed_by_user
        terminal.killed_by_user.discard(result.session_id)
        rendered = result.render(0)
        from ramp.tool.base import ToolResult

        self.shell_commands.finished(
            key,
            ToolResult(content=rendered, is_error=not result.ok,
                       metadata={"exit_code": result.exit_code, "timed_out": result.timed_out,
                                 "killed_by_user": killed}),
            result.duration_ms,
        )
        status = "stopped by you" if killed else ("ok" if result.ok else f"exit {result.exit_code}")
        await self.mount_widget(
            ToolOutput(
                "shell",
                rendered,
                is_error=not result.ok,
                duration_ms=result.duration_ms,
                headline=f"$ {command} · {status}",
            )
        )
        budget = self.runtime.config.tool.max_result_chars
        self._shell_notes.append(
            f"I ran `{command}` in the shell myself ({status}). Its output:\n"
            f"```\n{cut_middle(rendered, budget)}\n```"
        )

    async def action_cancel(self) -> None:
        released = self._release_pending_asks()
        if released:
            await self.write(f"dismissed {released} unanswered question(s)", "warning")
        if not await self._stop_in_flight("ctrl+c"):
            self.exit()

    async def action_stop(self) -> None:
        """Escape: stop what is running, and only that.

        Not a second ctrl+c. Idle, escape keeps its old job in the prompt -- clearing the
        draft -- and never quits; and the draft survives a stop, because the next prompt
        is often typed while the last one is still running. With a dialog open, escape
        belongs to the dialog: it refuses that one question rather than ending the turn
        it was asked from.
        """
        if len(self.screen_stack) > 1 or not (self.goal_running or self._busy):
            raise SkipAction()
        await self._stop_in_flight("esc")

    async def _stop_in_flight(self, key: str = "") -> bool:
        """Stop the goal loop or the turn in flight. False when nothing was running.

        ``key`` says what stopped it, carried into the turn's record: a stop and a
        failure read the same in the log otherwise, and so do the two keys.
        """
        reason = f"cancelled by user ({key})" if key else "cancelled by user"
        if self.goal_running and self._goal_task is not None:
            self._goal_task.cancel()
            self._goal_task = None
            if self.actor is not None and self._busy:
                await self.actor.request_cancel(reason)
            await self.write("stopping the goal loop…", "warning")
            return True

        if self.actor is not None and self._busy:
            await self.write("cancelling…", "warning")
            await self.actor.request_cancel(reason)
            return True
        return False

    async def action_suspend(self) -> None:
        """Drop to the shell. ``fg`` brings the session back exactly as it was.

        Not Textual's ``action_suspend_process``, which signals *this process only*.
        Raw mode is what makes any of this necessary -- it takes ^Z away from the tty,
        so the stop has to be re-issued by hand -- and what the tty would have done is
        signal the whole foreground process group. That is only the same thing when
        ramp is the entire job.

        Measured in a real pty (scratch harness, not a unit test -- job control needs a
        controlling terminal, which ``run_test`` has no way to give it):

        - ``waive tui`` from the installed console script: stops, shell comes back, ``fg``
          redraws with the prompt focused. Works with either signal, since ramp is the
          whole job.
        - ``uv run waive tui``: with the single-process signal the wrapper keeps running,
          bash never counts the job as stopped, and the terminal is simply dead. With
          the group signal both stop and the shell is usable again -- but ``fg`` resumes
          only the wrapper. Resuming the child is uv's to do, so suspend is best used
          on the installed binary.

        Background processes ramp started are unaffected either way: they spawn with
        ``start_new_session=True``, so they are in neither this group nor this session.
        """
        driver = self._driver
        if driver is None or not driver.can_suspend:
            await self.write(
                "this terminal cannot suspend Waive — ctrl+d quits instead", "warning"
            )
            return

        # Leave application mode first, while still able to draw, so the shell inherits
        # a sane terminal rather than the remains of an alternate screen.
        self._suspend_signal()
        os.killpg(os.getpgrp(), signal.SIGTSTP)

    def _on_resumed(self, _app: App[None]) -> None:
        """Back from the shell. Put the cursor where the user left it."""
        self.prompt.focus()
        self.refresh_status()

    async def action_clear(self) -> None:
        """ctrl+l means the same thing as /clear: a fresh session."""
        await self.restart_session()

    async def restart_session(self) -> bool:
        """Start a new session in place. The old one stays on disk.

        Nothing is destroyed -- the previous conversation is still in SQLite and
        `/search` still finds it -- so there is no confirmation. What there is instead
        is an order that has to be right:

        the old actor is stopped *before* it is replaced, or its task leaks; the event
        consumer is re-started, because it iterates the old actor's queue and returns on
        that queue's sentinel rather than following the swap; and the transcript is
        emptied last, so the new SessionReady mounts its card into a clean one.

        This also fixes what ctrl+l used to do. It removed the transcript's children but
        left `_group` and `last_group` pointing at them, so the next same-kind tool call
        appended to an unmounted widget and the output silently vanished.
        """
        if self._busy or self.goal_running:
            await self.write("still working — esc to stop first", "warning")
            return False

        if self.loop is not None and self.loop.tool_context.background is not None:
            stopped = await self.loop.tool_context.background.cancel_all()
            if stopped:
                await self.write(f"stopped {stopped} background subagent(s) from the last session")
        if self.actor is not None:
            await self.actor.stop()

        session, actor, loop = await self.runtime.start_session(model_ref=self.model_ref)
        self.actor = actor
        self.loop = loop
        self.session_id = session.id
        self._session_label = f"{_shorten(self.runtime.workdir)} · session {session.id[:8]}"

        # Everything that referred to the conversation that just ended.
        self._group = None
        self.last_group = None
        self._last_task = ""
        self._last_reasoning = ""
        self._reasoning = ""
        self._tokens = ""
        self.last_context = ""
        self.todos.show([])
        self.lane.clear()
        self._started_calls.clear()
        self.prompt.suggest("")

        await self.transcript.remove_children()
        self.refresh_status()
        self.consume_events()
        return True

    async def action_cycle_mode(self) -> None:
        """shift+tab moves one step round the dial, toward more autonomy."""
        await self.set_mode(modes.cycle(self.mode))

    async def action_toggle_plan(self) -> None:
        if self.mode is modes.Mode.PLAN:
            landing = modes.current(self.runtime.resume_preset(), False)
            await self.set_mode(landing)
        else:
            await self.set_mode(modes.Mode.PLAN)

    @property
    def mode(self) -> modes.Mode:
        """The single dial, read back off the two underlying switches."""
        return modes.current(self.runtime.permission.mode, self.runtime.plan_mode)

    async def set_mode(self, mode: modes.Mode, *, announce: bool = True) -> None:
        spec = modes.spec_for(mode)
        before = self.mode

        if spec.plan and not self.runtime.plan_mode:
            # Through the one entry path, so the landing is remembered: a MANUAL user
            # who plans must exit into MANUAL, not into NORMAL's auto-apply edits.
            self.runtime.enter_plan(None, self.loop)
        else:
            self.runtime.permission.mode = spec.permission  # type: ignore[assignment]
            self.runtime.set_plan_mode(spec.plan, self.loop)
            if not spec.plan:
                self.runtime.pre_plan_preset = None

        # A mid-turn flip leaves the system prompt stale until next turn while the
        # offered tools change immediately. Say so IN the transcript the model reads,
        # or it meets unexplained refusals (or unexplained new powers).
        if self._busy and before is not mode and self.actor is not None:
            from ramp.agent import notes

            note = notes.mode_change_message(before.name, mode.name)
            if self.loop is not None and self.loop.inbox is not None:
                # Through the inbox, which the loop drains at its next step: stored
                # directly, mid-wave, it could land between a tool call and its result.
                self.loop.inbox.put(InboxItem(message=note))
            else:
                await self.runtime.store.add_message(self.actor.session_id, note)

        if announce:
            await self.write(f"{spec.badge}  {spec.summary}")
        self._settle_moot_permission_asks()
        if self.runtime.config.permission.remember_mode and not spec.plan:
            from ramp.tui import mode_memory

            mode_memory.save(self.runtime.paths.root, self.runtime.workdir, mode.value)
        self.refresh_status()

    async def _restore_remembered_mode(self) -> None:
        if not (self.restore_mode and self.runtime.config.permission.remember_mode):
            return
        if self.runtime.plan_mode:
            return
        from ramp.tui import mode_memory

        name = mode_memory.load(self.runtime.paths.root, self.runtime.workdir)
        remembered = modes.resolve(name) if name else None
        if remembered is None or remembered is modes.Mode.PLAN or remembered is self.mode:
            return
        await self.set_mode(remembered, announce=False)
        await self.write(f"{modes.spec_for(remembered).badge}  restored from your last session here")

    def _settle_moot_permission_asks(self) -> None:
        """Answer "yes" to every open permission question the new mode would not ask.

        shift+tab works while a dialog is up, and the dialog's own "Auto mode" button
        turns the dial too; either way the question on screen -- and the ones stacked
        behind it -- used to stay, each still needing an answer the user had just
        given by switching to AUTO.
        """
        permission = self.runtime.permission
        for ask in list(self._pending_asks):
            if ask.request is None or ask.future.done():
                continue
            if not permission.would_allow(ask.request):
                continue
            # `dismiss` pops the *top* screen, whichever it is, so only the dialog on
            # top is closed. The manager shows one permission question at a time, so
            # that is the usual case; one buried under another modal is answered
            # (its waiter runs) and closes as a no-op when it surfaces.
            if ask.dialog is not None and ask.dialog.is_running and self.screen is ask.dialog:
                ask.dialog.dismiss("yes")
            self._settle(ask, "yes")

    async def action_undo(self) -> None:
        # Worker for the same reason as on_submit: /undo opens a confirm dialog.
        self.run_worker(dispatch(self, "undo", ""), exclusive=False)

    async def action_show_diff(self) -> None:
        self.run_worker(dispatch(self, "diff", ""), exclusive=False)

    # --- prompting ------------------------------------------------------------------

    async def _confirm(self, request: PermissionRequest) -> tuple[bool, bool]:
        permission = self.runtime.permission
        detail = request.prompt_detail or ""
        choices = PERMISSION_CHOICES
        if permission.mode == "auto" or self.runtime.plan_mode:
            # Already AUTO: the button would change nothing, and this question is one
            # AUTO asks on purpose. In plan mode it would leave planning with no plan
            # approved -- `exit_plan` is the way out of plan mode.
            choices = tuple(c for c in PERMISSION_CHOICES if c.value != "auto")
        if permission.mode == "auto" and request.findings:
            detail = (
                f"{detail}\nAUTO never asks except before deleting a whole project, "
                "repository, home directory or disk, or touching a secret it cannot pin."
            ).strip()
        answer = await self._choose(
            f"Allow {styled('accent', safe(request.describe()))}?",
            choices,
            detail=detail,
            escape_value="no",
            request=request,
        )

        if answer == "auto":
            # Turn the dial rather than remember a rule. A standing rule for this one
            # action would outlive the mode and quietly grant it again after the user
            # stepped back to NORMAL; the mode is the thing they asked to change, and
            # shift+tab reverses it.
            await self.set_mode(modes.Mode.AUTO)
            return True, False

        if answer == "always":
            return True, True
        return answer == "yes", False

    async def _choose(
        self,
        question: str,
        choices: tuple[Choice, ...],
        *,
        detail: str = "",
        escape_value: str = "",
        request: PermissionRequest | None = None,
    ) -> str:
        """Put a question on screen as a modal and await the answer.

        Questions stack rather than replace each other. Two arriving at once is normal
        -- parallel tool calls, or several subagents -- and losing one wedges whatever
        was waiting on it. Textual's screen stack does the queueing; the registry below
        exists so a cancelled turn can refuse every open question at once.
        """
        loop = asyncio.get_running_loop()
        future: asyncio.Future[str] = loop.create_future()
        dialog = ChoiceDialog(
            question, choices, detail=detail, escape_value=escape_value
        )
        ask = PendingAsk(text=question, future=future, dialog=dialog, request=request)
        self._pending_asks.append(ask)

        def answered(value: str | None) -> None:
            self._settle(ask, value or dialog.escape_value)

        self.push_screen(dialog, answered)
        answer = await future
        # The modal disappears with the question on it, so the transcript keeps the
        # record: what was asked, and what was answered.
        outcome = answer or "refused"
        await self.write(f"{question} {styled('muted', safe(f'-> {outcome}'))}")
        return answer

    async def _approve_plan(self, request: object) -> object:
        """The PlanHandler: show the plan, take one decision, land it.

        Same callback-plus-future shape as `_pick_model`, registered as a PendingAsk
        so ctrl+c during the modal settles as "tweak" -- a dismissed question is
        never consent. If plan mode is already off (a second exit_plan in one
        parallel round, after the first landed), auto-answer approved with no modal.
        """
        from ramp.agent import plan as plan_module
        from ramp.tui.dialogs import PlanDialog

        if not self.runtime.plan_mode:
            return plan_module.PlanDecision(
                approved=True, preset=self.runtime.permission.mode,
                reason="plan already approved this round",
            )

        resume = self.runtime.resume_preset()
        resume_label = modes.current(resume, False).name

        loop = asyncio.get_running_loop()
        future: asyncio.Future[str] = loop.create_future()
        dialog = PlanDialog(request.title, request.body, resume_label)  # type: ignore[attr-defined]
        ask = PendingAsk(text=dialog.question_text, future=future, dialog=dialog)
        self._pending_asks.append(ask)

        def answered(value: str | None) -> None:
            self._settle(ask, value or "tweak")

        self.push_screen(dialog, answered)
        answer = await future or "tweak"

        if answer == "tweak":
            await self.write(
                "[$ramp-warning]keeping plan mode[/] [$ramp-faint]— describe what to change[/]"
            )
            self.prompt.focus()
            return plan_module.PlanDecision(approved=False, reason="tweak requested")

        preset = {"approve": resume, "auto": "auto", "manual": "safe"}[answer]
        assert self.loop is not None
        seeded = await plan_module.land(
            self.runtime, self.loop, self.runtime.store,
            self.actor.session_id if self.actor else "",
            title=request.title, body=request.body, preset=preset,  # type: ignore[attr-defined]
        )
        landed = modes.current(preset, False).name
        await self.write(
            f"[$ramp-success]plan approved → {landed}[/] "
            f"[$ramp-faint]· {seeded} task(s) seeded · PLAN.md updated · starting[/]"
        )
        self.refresh_todos()
        self.refresh_status()
        # Approving is the instruction to go. `exit_plan` ends the turn it was called
        # in -- deliberately, so the model stops sampling against a system prompt that
        # still describes plan mode -- so the execution turn has to be started once
        # this one finishes. Headless has always done this; the TUI landed the plan,
        # said "approved", and went quiet. Live on 2026-09-11: the user approved into
        # AUTO, nothing happened, and the session sat idle until they typed "go".
        self._execute_plan_next = True
        return plan_module.PlanDecision(approved=True, preset=preset)

    async def _ask_user(self, request: object) -> str:
        """The AskHandler: the model's question as a modal, the answer as a string.

        Same callback-plus-future shape as `_choose`, registered as a PendingAsk so
        ctrl+c during the modal settles as "" -- no answer, never a fabricated one.
        The transcript keeps the record, because the modal disappears with the
        question on it.
        """
        from ramp.tui.dialogs import AskDialog

        loop = asyncio.get_running_loop()
        future: asyncio.Future[str] = loop.create_future()
        dialog = AskDialog(
            request.question,  # type: ignore[attr-defined]
            tuple(request.options),  # type: ignore[attr-defined]
        )
        ask = PendingAsk(text=dialog.question_text, future=future, dialog=dialog)
        self._pending_asks.append(ask)

        def answered(value: str | None) -> None:
            self._settle(ask, value or "")

        self.push_screen(dialog, answered)
        answer = await future
        outcome = answer or "no answer"
        await self.write(
            f"{styled('accent', safe(dialog.question_text))} "
            f"{styled('muted', safe(f'-> {outcome}'))}"
        )
        return answer

    async def _pick_model(
        self, role: str, refs: tuple[str, ...], *, current: str = "", detail: str = ""
    ) -> str:
        """Ask which model runs ``role``. Returns ``current`` if the user escapes.

        Same callback-plus-future shape as `_choose`, and for the same reason: slash
        commands are not Textual workers, so `wait_for_dismiss=True` would raise
        NoActiveWorker. Registered as a PendingAsk so a cancelled turn releases it.
        """
        loop = asyncio.get_running_loop()
        future: asyncio.Future[str] = loop.create_future()
        dialog = ModelPicker(role, refs, current=current, detail=detail)
        ask = PendingAsk(text=dialog.question_text, future=future, dialog=dialog)
        self._pending_asks.append(ask)

        def answered(value: str | None) -> None:
            self._settle(ask, value or current)

        self.push_screen(dialog, answered)
        return await future

    async def _manage_models(self, rows: Sequence[Any], current: str) -> Any:
        """Open the model manager and await the intent it returns, or None on escape.

        Same callback-plus-future shape as `_pick_model` and `_choose`, and for the same
        reason recorded there: a slash command is not a Textual worker, so
        `wait_for_dismiss=True` raises NoActiveWorker. Registered as a PendingAsk so a
        cancelled turn releases it rather than leaving the screen waiting forever.
        """
        from ramp.tui.dialogs import ModelManager

        loop = asyncio.get_running_loop()
        future: asyncio.Future[Any] = loop.create_future()
        dialog = ModelManager(rows, current=current)
        ask = PendingAsk(text=dialog.heading_text, future=future, dialog=dialog)
        self._pending_asks.append(ask)

        def answered(value: Any) -> None:
            self._settle(ask, value)

        self.push_screen(dialog, answered)
        return await future

    def _settle(self, ask: PendingAsk, answer: str) -> None:
        """Resolve one question exactly once and drop it from the registry."""
        if ask in self._pending_asks:
            self._pending_asks.remove(ask)
        if not ask.future.done():
            ask.future.set_result(answer)

    def _release_pending_asks(self, answer: str = "") -> int:
        """Answer every outstanding question, so nothing is left waiting.

        Used by cancel: an unanswered question holds a turn open indefinitely, and the
        UI reports "still working" with no way to proceed. The empty default is the
        refusing answer everywhere it is read -- a cancelled question is never consent.
        """
        count = 0
        while self._pending_asks:
            ask = self._pending_asks[0]
            if ask.dialog is not None and ask.dialog.is_running:
                ask.dialog.dismiss(answer)
            self._settle(ask, answer)
            count += 1
        return count

    # --- status ---------------------------------------------------------------------

    @property
    def key_bindings(self) -> list[Binding]:
        """The bindings, typed. BINDINGS also accepts tuples, which /help cannot read."""
        return [b for b in self.BINDINGS if isinstance(b, Binding)]

    @property
    def lane(self) -> ActivityLane:
        return self.query_one(ActivityLane)

    # --- density --------------------------------------------------------------------

    #: Terminal height at or below which "auto" tightens up. A split pane has around
    #: this much room, and blank lines are the first thing to give up there.
    COMPACT_UNDER_ROWS = 24

    def apply_density(self, choice: str | None = None) -> str:
        """Set how much vertical room the transcript is given.

        "auto" is derived on every resize rather than written back to the setting, so
        growing the window restores the roomier layout instead of leaving the terminal
        stuck in whatever shape it was first opened at.
        """
        if choice is not None:
            self.runtime.config.tui.density = choice  # type: ignore[assignment]
        setting = self.runtime.config.tui.density
        resolved = setting
        if setting == "auto":
            resolved = "compact" if self.size.height <= self.COMPACT_UNDER_ROWS else "normal"

        for name in ("compact", "normal", "airy"):
            self.set_class(name == resolved, name)
        # Personality goes with the spacing: if you asked for compact you did not ask
        # for company.
        self.lane.set_charms(resolved != "compact")
        return resolved

    def on_resize(self) -> None:
        self.apply_density()

    @property
    def todos(self) -> TodoPanel:
        return self.query_one(TodoPanel)

    def refresh_todos(self) -> None:
        """Repaint the pinned task list from the live TodoList.

        Read from the loop's own ToolContext -- Runtime.tool_context() builds a fresh
        TodoList each call, so asking it would show an empty list forever.
        """
        live = self.loop.tool_context.todos if self.loop else None
        self.todos.show([(text, str(state)) for text, state in live.items] if live else [])

    def _tick_status(self) -> None:
        jobs = self._jobs_summary()
        if self._busy or jobs != self._last_jobs:
            self._last_jobs = jobs
            self.refresh_status()
        if any(
            process.poll().value == "exited" and process.id not in self._announced_exits
            for terminal in self.runtime.terminals().values()
            for process in terminal.manager.processes
        ):
            self.run_worker(self._announce_exits(), exclusive=False, group="exits")

    def _jobs_summary(self) -> str:
        """`2 running · :5173` while anything ramp started is alive, else empty.

        Background processes and strays only: a foreground command already has the lane.
        """
        rows = [row for row in snapshot(self.runtime.terminals()) if row.kind != "running"]
        background = self.loop.tool_context.background if self.loop is not None else None
        subagents = len(background.running) if background is not None else 0
        parts = []
        if subagents:
            parts.append(f"{subagents} subagent{'' if subagents == 1 else 's'} running")
        if rows:
            ports = sorted({port for row in rows for port in row.ports})
            shown = " ".join(f":{port}" for port in ports[:4])
            parts.append(f"{len(rows)} running" + (f" · {shown}" if shown else ""))
        return " · ".join(parts)

    async def _announce_exits(self) -> None:
        """Say once, in the transcript, when a background process exits by itself."""
        for terminal in self.runtime.terminals().values():
            for process in terminal.manager.processes:
                state = process.poll()
                if state.value != "exited" or process.id in self._announced_exits:
                    continue
                self._announced_exits.add(process.id)
                code = process.exit_code
                await self.write(
                    f"{safe(process.command[:60])} exited"
                    + (f" {code}" if code not in (None, 0) else "")
                    + " — ctrl+o for its log",
                    "warning" if code not in (None, 0) else "info",
                )

    def refresh_status(self) -> None:
        spec = modes.spec_for(self.mode)
        badges = [spec.badge]
        if self.runtime.config.tool.packs:
            packs = "+".join(self.runtime.config.tool.packs).upper()
            badges.append(styled("muted", packs))

        elapsed = (
            f"{time.monotonic() - self._turn_started:.0f}s"
            if self._busy and self._turn_started
            else ""
        )

        self.status.show(
            state="working" if self._busy else (f"{self._preparing}…" if self._preparing else "ready"),
            # The route head, not `model.default`: that key is inert once `roles:` names
            # main, and the bar spent weeks naming a model the box no longer served.
            model=self.model_ref or self.runtime.config.model.primary("main") or "",
            context=self.last_context,
            modes=badges,
            elapsed=elapsed,
            tokens=self._tokens if self.runtime.config.tui.show_tokens else "",
            jobs=self._last_jobs,
        )

    # --- goal loop --------------------------------------------------------------------

    @property
    def goal_running(self) -> bool:
        return self._goal_task is not None and not self._goal_task.done()

    async def start_goal(
        self, goal: str, *, max_turns: int, verify_command: str | None
    ) -> None:
        """Run a goal loop in the background so the UI stays responsive."""
        from ramp.agent.goal import GoalRunner
        from ramp.cli.loop import CommandCheck

        check = (
            CommandCheck(command=verify_command, workdir=self.runtime.workdir)
            if verify_command
            else None
        )

        await self.write(
            f"goal: {goal}", "success"
        )
        await self.write(
            f"up to {max_turns} turns · "
            + (f"until `{verify_command}` passes" if check else "judged each turn")
            + " · ctrl+c stops",
        )

        cancelled = False

        def stop() -> bool:
            return cancelled

        runner = GoalRunner(
            runner=self._run_goal_turn,
            verify=(check.run if check else None),
            max_turns=max_turns,
            on_turn=self._show_goal_turn,
            should_stop=stop,
        )

        async def drive() -> None:
            nonlocal cancelled
            from ramp.agent.loop import persistent_doom

            try:
                with persistent_doom(self.loop):
                    outcome = await runner.run(goal)
            except asyncio.CancelledError:
                cancelled = True
                await self.write("goal loop cancelled", "warning")
                raise
            await self.write(
                outcome.summary(),
                "success" if outcome.succeeded else "warning",
            )

        self._goal_task = asyncio.create_task(drive(), name="goal-loop")

    async def _run_goal_turn(self, prompt: str) -> TurnResult:
        """Send one prompt and wait for the turn to finish, reporting what changed."""
        if self.actor is None:
            return TurnResult()

        loop = asyncio.get_running_loop()
        self._turn_done = loop.create_future()
        await self.actor.prompt(prompt)
        try:
            return await self._turn_done
        finally:
            self._turn_done = None

    def _show_goal_turn(self, turn: GoalTurn) -> None:
        """Mark each turn in the transcript so a long loop is followable."""
        mark = (
            ""
            if turn.verified is None
            else (" · verified" if turn.verified else " · check still failing")
        )
        changed = f" · {safe(', '.join(turn.files_changed[:4]))}" if turn.files_changed else ""
        self.call_later(self.write, f"— goal turn {turn.number}{mark}{changed} —")

    @property
    def last_reasoning(self) -> str:
        """The most recent turn's reasoning, for /reasoning."""
        return self._reasoning or self._last_reasoning

    def current_context(self):  # type: ignore[no-untyped-def]
        """The ToolContext as it would be built right now, for /tools."""
        return self.runtime.tool_context(self.session_id or "preview")

    # --- event rendering -------------------------------------------------------------

    @work
    async def consume_events(self) -> None:
        if self.actor is None:
            return
        async for event in self.actor.events():
            try:
                await self._render(event)
            except Exception as exc:
                await self.write(safe(f"render error: {exc}"), "error")

    async def _render(self, event: ev.SessionEvent) -> None:
        match event:
            case ev.TurnStart(iteration=iteration):
                self.turn_iteration = iteration
                if iteration == 1:
                    self._turn_started = time.monotonic()
                self._busy = True
                await self._finish_assistant()
                self.refresh_status()

            case ev.SessionReady() as ready:
                await self._announce(ready)

            case ev.SessionPreparing(stage=stage):
                self._preparing = stage
                if not self._busy:
                    self.lane.clear()
                    if stage:
                        self.lane.start(Kind.OTHER, stage)
                self.refresh_status()

            case ev.ReasoningDeltaEvent(text=text):
                self._reasoning += text
                # A reasoning model can spend many seconds emitting only reasoning,
                # which is deliberately not shown as answer text. Without a marker the
                # UI looks frozen.
                if self._thinking is None and self._assistant is None:
                    self._thinking = Thinking()
                    # `show_reasoning` no longer gates the *text* -- the tracker always
                    # needs it to work out the phase. It gates whether the phase is
                    # named, which is the only thing the user ever saw of it.
                    self._thinking.set_show_phase(self.runtime.config.tui.show_reasoning)
                    await self.mount_widget(self._thinking)
                if self._thinking is not None:
                    self._thinking.tick(text)

            case ev.TextDeltaEvent(text=text):
                await self._clear_thinking()
                if self._assistant is None:
                    self._assistant = AssistantMessage()
                    await self.mount_widget(self._assistant)
                await self._assistant.add_text(text)
                self.transcript.scroll_end(animate=False)

            case ev.ToolCallStartEvent(call_id=call_id, name=name, arguments=arguments):
                if name == "terminal":
                    self.shell_commands.started(call_id, str(arguments.get("command", "")), "main")
                # Two of these arrive per call: one when the name is known, one when the
                # arguments have finished streaming. The first starts the lane promptly;
                # the second only fills in which file, and must not be counted again.
                if call_id in self._started_calls:
                    self.lane.detail(_running_detail(arguments))
                    return
                self._started_calls.add(call_id)
                await self._clear_thinking()
                await self._finish_assistant()
                # The lane narrates in the present tense while the call runs. Nothing
                # reaches the transcript until it finishes, so the scroll position
                # stays where the user left it.
                self.lane.start(kind_of(name), _running_detail(arguments))

            case ev.ToolResultEvent(call_id=call_id, name=name, result=result, duration_ms=duration):
                self.lane.finish()
                if name == "terminal":
                    self.shell_commands.finished(call_id, result, duration)
                if result.metadata.get("hook_blocked"):
                    await self.write(f"a pre_tool hook blocked {name}", "warning")
                elif result.metadata.get("hook_fired"):
                    await self.write(f"post_tool hook ran after {name}")

                if name == "todo" and not result.is_error:
                    # The list is state, not an event. It goes to the pinned panel
                    # instead of leaving a fresh copy of itself in the transcript.
                    self.refresh_todos()
                    return

                if result.is_error:
                    # A failure is the thing you are watching for. It never folds, never
                    # collapses, and never dims.
                    await self.mount_widget(
                        ToolOutput(
                            name,
                            result.content,
                            is_error=True,
                            duration_ms=duration,
                            diff=result.display if looks_like_diff(result.display) else None,
                            headline=title_for(name, result, self.runtime.workdir),
                        )
                    )
                else:
                    kind = kind_of(name)
                    if self._group is None or self._group.kind is not kind:
                        self._group = ActivityGroup(kind, self.runtime.workdir)
                        await self.mount_widget(self._group)
                        self.last_group = self._group
                    await self._group.add(name, result, duration)

            case ev.CheckpointEvent(ref=ref, files_tracked=count):
                await self.write(f"checkpoint {ref} ({count} files) · ctrl+u to undo")

            case ev.CompactionEvent(messages_before=before, messages_after=after):
                await self.write(f"compacted: {before} → {after} messages", "warning")

            case ev.DoomLoopEvent(tool_name=name, repeat_count=count):
                await self.write(
                    f"{safe(name)} repeated {count} times without progress", "warning"
                )

            case ev.PermissionDecisionEvent(allowed=False, prompted=False) as denial:
                await self.write(
                    safe(
                        f"denied: {denial.action} {denial.resource or ''} — "
                        f"{denial.reason.replace('_', ' ')}"
                    ),
                    "warning",
                )

            case ev.HookFiredEvent(event=name, blocked=blocked, output=output):
                verb = "blocked by" if blocked else "ran"
                detail = f" -- {output.strip()[:120]}" if output.strip() else ""
                await self.write(
                    styled("warning" if blocked else "muted", safe(f"{verb} {name} hook{detail}"))
                )

            case ev.StatusEvent(text=text, level=level):
                # Plain text from the loop, often quoting a tool or a server. `write`
                # takes markup, and these four handlers fed it raw: each crashed the
                # screen on a model's own output.
                await self.write(safe(text), level)

            case ev.TurnComplete() as complete:
                self.last_context = _context_text(complete)
                self._tokens = _token_text(complete)
                self._resolve_turn(
                    TurnResult(
                        text=complete.text,
                        files_changed=list(complete.files_changed),
                        hit_limit=complete.hit_iteration_limit,
                    )
                )
                await self._finish_turn()
                if self._execute_plan_next:
                    # After `_finish_turn`, or the new turn would start against a
                    # transcript the old one has not finished closing.
                    from ramp.agent.plan import EXECUTION_PROMPT

                    self._execute_plan_next = False
                    await self.write(styled("muted", "carrying out the plan"))
                    if self.actor is not None:
                        self._begin_turn()
                        await self.actor.prompt(EXECUTION_PROMPT)
                    return
                self._suggest_next(complete.text, list(complete.files_changed))
                if complete.files_changed:
                    await self.write(
                        f"changed: {safe(', '.join(complete.files_changed))}  ·  "
                        "ctrl+r diff · ctrl+u undo",
                        "success",
                    )

            case ev.TurnCancelled(reason=reason):
                self._resolve_turn(TurnResult())
                await self._finish_turn()
                await self.write(safe(reason), "warning")

            case ev.ErrorEvent() as error:
                self._resolve_turn(TurnResult())
                await self._finish_turn()
                await self.write(safe(error.message), "error")

            case _:
                pass

    async def _announce(self, ready: ev.SessionReady) -> None:
        """Say what this session is carrying, rather than leaving it implicit.

        Counts, not inventories. This used to name every skill -- forty of them, comma
        joined, wrapping over two full-width lines before the first prompt. `/skills`
        is where the list belongs.
        """
        spec = modes.spec_for(self.mode)
        # First, because it is the one fact a session cannot be read without. The card
        # listed tools, skills, memories, hooks and the archive, and never once said
        # which model was about to answer.
        loaded = [
            f"{mark('model')} {ready.model or 'unassigned'}",
            f"{mark('code')} {ready.tools} tools",
            f"{mark('list')} {ready.skill_count} skills",
        ]
        if ready.memory_entries:
            loaded.append(f"{mark('integration')} {ready.memory_entries} memories")
        if ready.hooks:
            loaded.append(f"{mark('ops')} {ready.hooks} hooks")
        if ready.ignore_active:
            loaded.append(f"{mark('ops')} .rampignore")
        if ready.project_trust:
            loaded.append(f"{mark('ops')} project config {ready.project_trust}")
        for note in ready.project_truncated:
            # Its own line, not a chip in the row: this is the one item here the user may
            # want to act on, and the fix (trim the file, raise `model.context_window_cap`)
            # is theirs to make.
            loaded.append(f"{mark('ops')} {note}")
        if ready.archive_pending >= 0:
            waiting = ready.archive_pending
            loaded.append(
                f"{mark('state')} "
                + ("archived" if not waiting else f"{waiting} to archive")
            )

        # The wordmark rides in the card rather than in a widget of its own. A widget
        # yielded from compose() would appear during the session handshake and have the
        # card land underneath it a moment later -- the same race that is the documented
        # reason the card is not mounted in on_mount.
        art = [
            styled("accent", mark_row) + (styled("muted", tail) if tail else "")
            for mark_row, tail in splash.rows(self.size.width)
        ]
        if art:
            art.append("")

        await self.mount_widget(
            SessionCard(
                styled("muted", safe(self._session_label)),
                [
                    *art,
                    f"{pill(spec.role, spec.label)}  {styled('muted', spec.summary)}",
                    styled("faint", "   ".join([*loaded, "   /help"])),
                ],
            )
        )

        if ready.recovered:
            await self.write(
                f"interrupted by an earlier crash: {'; '.join(ready.recovered)}", "warning"
            )

    @work(exclusive=True, group="suggest")
    async def _suggest_next(self, answer: str, files_changed: list[str]) -> None:
        """Propose the next prompt, in the background.

        `group="suggest"` is load-bearing, not tidiness. `exclusive=True` cancels every
        worker in the same group on this node, and workers default to the group
        "default" -- which is where `consume_events` lives. Without its own group this
        worker killed the session event loop the first time a turn completed: the next
        prompt was sent, and nothing ever rendered again. Scoped this way, a fresh
        suggestion supersedes a pending one and nothing else is touched.

        Still a worker, because a slow suggestion must never hold up the next turn. If
        the user has started typing by the time it lands it is dropped -- ghost text
        appearing under a half-typed sentence is worse than no ghost text.
        """
        if not self.runtime.config.tui.suggest_next:
            return

        suggestion = await self.runtime.suggester()(
            self._last_task, answer, files_changed
        )
        if suggestion and not self.prompt.text and not self._busy:
            self.prompt.suggest(suggestion)

    async def _finish_turn(self) -> None:
        self.lane.clear()
        # Keep the reasoning around so /reasoning can show it after the fact.
        if self._reasoning:
            self._last_reasoning = self._reasoning
            self._reasoning = ""
        await self._clear_thinking()
        self._busy = False
        await self._finish_assistant()
        self.refresh_status()

    def _resolve_turn(self, result: TurnResult) -> None:
        """Release a goal loop waiting on this turn.

        Resolved on cancellation and error too, or the loop would hang forever waiting
        for a turn that already ended.
        """
        if self._turn_done is not None and not self._turn_done.done():
            self._turn_done.set_result(result)

    async def _finish_assistant(self) -> None:
        """Render whatever the streaming debounce held back, then let the message go.

        `AssistantMessage.add_text` renders at most every RENDER_INTERVAL, so the last
        few tokens of a reply are usually still unrendered when it ends. Without this the
        message would sit in the transcript missing its final words.
        """
        if self._assistant is not None:
            await self._assistant.flush()
        self._assistant = None

    async def _clear_thinking(self) -> None:
        if self._thinking is not None:
            await self._thinking.remove()
            self._thinking = None


def _content_kind(widget: Widget) -> str:
    """Which run of content a widget belongs to, for spacing purposes."""
    if isinstance(widget, ActivityGroup | ToolOutput):
        return "work"
    if isinstance(widget, UserMessage):
        return "user"
    if isinstance(widget, AssistantMessage | Thinking):
        return "assistant"
    return "notice"


def _shorten(path: Path, limit: int = 40) -> str:
    """The workspace path for the card title, short enough to keep its company.

    Trimmed from the left, because the border truncates from the right: a long path
    would otherwise eat the session id sitting next to it, and the tail of a path is
    the part that identifies it anyway.
    """
    text = str(path).replace(str(Path.home()), "~")
    if len(text) <= limit:
        return text
    parts = text.split("/")
    for keep in range(2, len(parts)):
        candidate = ".../" + "/".join(parts[-keep:])
        if len(candidate) > limit:
            return ".../" + "/".join(parts[-(keep - 1) :]) if keep > 2 else candidate
    return text


def _running_detail(arguments: dict[str, object]) -> str:
    """What to name in the lane while a call is still running.

    Only the result carries metadata, so this is the one place a summary reads model
    arguments. It takes the first of a few known keys and nothing else -- guessing at
    an unfamiliar argument shape is how a status line ends up asserting something
    untrue about what is happening.
    """
    for key in ("path", "command", "pattern", "prompt"):
        value = arguments.get(key)
        if isinstance(value, str) and value.strip():
            text = value.strip().replace("\n", " ")
            shortened = Path(text).name if key == "path" else text
            return shortened if len(shortened) <= 40 else shortened[:40] + "…"
    return ""


def _token_text(complete: ev.TurnComplete) -> str:
    """Tokens in and out. Collected on every turn and previously discarded."""
    if not (complete.prompt_tokens or complete.completion_tokens):
        return ""
    return f"{_short(complete.prompt_tokens)}↑ {_short(complete.completion_tokens)}↓"


def _short(count: int) -> str:
    return f"{count / 1000:.1f}k" if count >= 1000 else str(count)


def _context_text(complete: ev.TurnComplete) -> str:
    if not complete.context_window:
        return ""
    marker = "" if complete.context_measured else "~"
    pct = complete.context_used / complete.context_window * 100
    return f"{marker}{pct:.0f}%"


async def launch(
    runtime: Runtime, model_ref: str | None = None, *, restore_mode: bool = False
) -> None:
    await RampApp(runtime, model_ref, restore_mode=restore_mode).run_async()
