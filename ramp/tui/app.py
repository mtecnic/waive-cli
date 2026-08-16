"""Textual TUI (ARCH.md §11).

Every Textual API used here was verified against the *installed* version (8.2.8), not
against ARCH.md's snippets, which were written for the 0.x line. The prior
implementation's only logged crash was ``'CLIIDE2App' object has no attribute
'is_screen_active'`` -- an API that genuinely does not exist in 8.x. Checking first is
the whole lesson.

The UI is a pure event consumer. It never drives the loop; it renders what the actor
publishes and sends commands back on the queue. That separation is what keeps the
headless path (cli/headless.py) working from exactly the same events.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import ClassVar

from textual import on
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.widgets import Footer, Header, Input, RichLog, Static

from ramp.agent.loop import AgentLoop
from ramp.cli.runtime import Runtime
from ramp.context.references import expand
from ramp.error.escalation import Escalation, EscalationChoice
from ramp.permission.manager import PermissionRequest
from ramp.session import events as ev
from ramp.session.actor import SessionActor
from ramp.tui.commands import dispatch, parse


@dataclass(slots=True)
class PendingAsk:
    """A question waiting on the user, and the future its answer resolves."""

    text: str
    future: asyncio.Future[str]


class StatusBar(Static):
    """Model, context usage and turn state."""

    # The last text rendered. Textual's Static does not expose its content back, and
    # both the tests and /context need to read what the user is currently shown.
    last_text: str = ""

    def show(
        self,
        model: str = "",
        context: str = "",
        state: str = "ready",
    ) -> None:
        parts = [f"[bold]{state}[/]"]
        if model:
            parts.append(model)
        if context:
            parts.append(f"ctx {context}")
        self.last_text = "  ·  ".join(parts)
        self.update(self.last_text)


class RampApp(App[None]):
    """The ramp terminal UI."""

    CSS = """
    Screen { layout: vertical; }
    #transcript { height: 1fr; border: none; padding: 0 1; }
    #status { height: 1; background: $panel; color: $text-muted; padding: 0 1; }
    #prompt { dock: bottom; }
    """

    BINDINGS: ClassVar = [
        Binding("ctrl+c", "cancel", "Cancel turn", priority=True),
        Binding("ctrl+d", "quit", "Quit", priority=True),
        Binding("ctrl+l", "clear", "Clear", show=False),
        Binding("ctrl+p", "toggle_plan", "Plan mode", priority=True),
    ]

    def __init__(self, runtime: Runtime, model_ref: str | None = None) -> None:
        super().__init__()
        self.runtime = runtime
        self.model_ref = model_ref
        self.actor: SessionActor | None = None
        self.loop: AgentLoop | None = None
        self.session_id: str | None = None
        self.last_context: str = ""
        self._pending_ask: PendingAsk | None = None
        self._busy = False
        self._text_buffer = ""

    # --- layout ---------------------------------------------------------------------

    def compose(self) -> ComposeResult:
        yield Header(show_clock=False)
        with Vertical():
            yield RichLog(id="transcript", wrap=True, markup=True, auto_scroll=True)
            yield StatusBar(id="status")
            yield Input(placeholder="Ask ramp to do something…", id="prompt")
        yield Footer()

    @property
    def transcript(self) -> RichLog:
        return self.query_one("#transcript", RichLog)

    @property
    def status(self) -> StatusBar:
        return self.query_one("#status", StatusBar)

    # --- lifecycle ------------------------------------------------------------------

    async def on_mount(self) -> None:
        self.title = "ramp"
        self.sub_title = str(self.runtime.workdir)

        # Route permission prompts and escalations into the input line.
        self.runtime.set_confirm_handler(self._confirm)
        self.runtime.set_escalation_handler(self._escalate)

        session, actor, loop = await self.runtime.start_session(model_ref=self.model_ref)
        self.actor = actor
        self.loop = loop
        self.session_id = session.id
        self.sub_title = f"{self.runtime.workdir}  ·  {session.id[:8]}"

        self.refresh_status()
        self.transcript.write(
            "[dim]ramp ready. [bold]/help[/bold] for commands · ctrl+c cancels · ctrl+d quits[/]"
        )
        self.query_one("#prompt", Input).focus()

        self.run_worker(self._consume_events(), name="events", exit_on_error=False)

    async def on_unmount(self) -> None:
        if self.actor is not None:
            await self.actor.stop()
        await self.runtime.aclose()

    # --- input ----------------------------------------------------------------------

    @on(Input.Submitted, "#prompt")
    async def on_submit(self, event: Input.Submitted) -> None:
        text = event.value.strip()
        event.input.value = ""
        if not text:
            return

        # An outstanding permission question takes priority over a new prompt.
        if self._pending_ask is not None:
            ask, self._pending_ask = self._pending_ask, None
            if not ask.future.done():
                ask.future.set_result(text)
            return

        command = parse(text)
        if command is not None:
            self.transcript.write(f"\n[bold cyan]>[/] {text}")
            await dispatch(self, *command)
            return

        if self._busy:
            self.transcript.write("[yellow]still working — Ctrl+C to cancel first[/]")
            return

        expansion = expand(text, self.runtime.workdir)
        self.transcript.write(f"\n[bold cyan]>[/] {text}")
        if expansion.included:
            self.transcript.write(f"[dim]  included: {', '.join(expansion.included)}[/]")
        if self.actor is not None:
            await self.actor.prompt(expansion.prompt)

    async def action_toggle_plan(self) -> None:
        await dispatch(self, "plan", "off" if self.runtime.plan_mode else "")

    async def action_cancel(self) -> None:
        if self.actor is not None and self._busy:
            self.transcript.write("[yellow]cancelling…[/]")
            await self.actor.request_cancel()
        else:
            self.exit()

    def action_clear(self) -> None:
        self.transcript.clear()

    # --- status ---------------------------------------------------------------------

    def refresh_status(self) -> None:
        """Redraw the status bar from current state, including the active modes."""
        flags = []
        if self.runtime.plan_mode:
            flags.append("PLAN")
        mode = self.runtime.permission.mode
        if mode != "dev":
            flags.append(mode.upper())

        self.status.show(
            model=self.model_ref or self.runtime.config.model.default or "",
            context=self.last_context,
            state=("working" if self._busy else "ready") + (
                "  " + " ".join(f"[reverse] {f} [/]" for f in flags) if flags else ""
            ),
        )

    def current_context(self):  # type: ignore[no-untyped-def]
        """The ToolContext as it would be built right now, for /tools."""
        return self.runtime.tool_context(self.session_id or "preview")

    # --- prompting ------------------------------------------------------------------

    async def _confirm(self, request: PermissionRequest) -> tuple[bool, bool]:
        answer = await self._ask(
            f"[yellow]allow[/] {request.describe()}?  [y]es / [n]o / [a]lways"
        )
        answer = answer.strip().lower()
        if answer.startswith("a"):
            return True, True
        return answer.startswith("y"), False

    async def _escalate(self, escalation: Escalation) -> EscalationChoice:
        answer = await self._ask(f"[yellow]{escalation.summary}[/]  [c]ontinue / [a]bort")
        return (
            EscalationChoice.CONTINUE
            if answer.strip().lower().startswith("c")
            else EscalationChoice.ABORT
        )

    async def _ask(self, text: str) -> str:
        """Put a question on screen and await the next submitted line."""
        future: asyncio.Future[str] = asyncio.get_running_loop().create_future()
        self._pending_ask = PendingAsk(text=text, future=future)

        self.transcript.write(f"\n{text}")
        self.query_one("#prompt", Input).focus()
        return await future

    # --- event rendering -------------------------------------------------------------

    async def _consume_events(self) -> None:
        if self.actor is None:
            return
        async for event in self.actor.events():
            self._render(event)

    def _render(self, event: ev.SessionEvent) -> None:
        log = self.transcript

        match event:
            case ev.TurnStart(iteration=iteration):
                self._busy = True
                self.refresh_status()
                if iteration > 1:
                    self.status.show(state=f"working (step {iteration})")

            case ev.ReasoningDeltaEvent():
                if self.runtime.config.tui.show_reasoning:
                    self.status.show(state="thinking")

            case ev.TextDeltaEvent(text=text):
                # RichLog is line-oriented; buffering deltas into whole lines keeps
                # the transcript readable rather than one word per row.
                self._buffer_text(text)

            case ev.ToolCallStartEvent(name=name):
                self._flush_text()
                log.write(f"[cyan]▸[/] {name}")

            case ev.ToolResultEvent(result=result, duration_ms=duration):
                if result.is_error:
                    log.write(f"  [red]✗[/] {_first_line(result.content)}")
                else:
                    log.write(
                        f"  [green]✓[/] [dim]{_first_line(result.display or result.content)}"
                        f" ({duration:.0f}ms)[/]"
                    )

            case ev.CheckpointEvent(ref=ref, files_tracked=count):
                log.write(f"  [dim]checkpoint {ref} ({count} files)[/]")

            case ev.CompactionEvent(messages_before=before, messages_after=after):
                log.write(f"[yellow]compacted context: {before} → {after} messages[/]")

            case ev.DoomLoopEvent(tool_name=name, repeat_count=count):
                log.write(f"[yellow]⚠ {name} repeated {count} times without progress[/]")

            case ev.StatusEvent(text=text, level=level):
                colour = {"warning": "yellow", "error": "red"}.get(level, "dim")
                log.write(f"[{colour}]{text}[/]")

            case ev.TurnComplete() as complete:
                self._flush_text()
                self._busy = False
                self.last_context = _context_text(complete)
                self.refresh_status()
                log.write("")

            case ev.TurnCancelled(reason=reason):
                self._flush_text()
                self._busy = False
                self.refresh_status()
                log.write(f"[yellow]{reason}[/]")

            case ev.ErrorEvent() as error:
                self._flush_text()
                self._busy = False
                self.refresh_status()
                log.write(f"[red]error:[/] {error.message}")

            case _:
                pass

    def _buffer_text(self, text: str) -> None:
        self._text_buffer += text
        while "\n" in self._text_buffer:
            line, _, self._text_buffer = self._text_buffer.partition("\n")
            self.transcript.write(line)

    def _flush_text(self) -> None:
        if self._text_buffer:
            self.transcript.write(self._text_buffer)
            self._text_buffer = ""


def _first_line(text: str, limit: int = 90) -> str:
    line = text.strip().split("\n", 1)[0]
    return line if len(line) <= limit else line[:limit] + "…"


def _context_text(complete: ev.TurnComplete) -> str:
    if not complete.context_window:
        return ""
    marker = "" if complete.context_measured else "~"
    pct = complete.context_used / complete.context_window * 100
    return f"{marker}{pct:.0f}%"


async def launch(runtime: Runtime, model_ref: str | None = None) -> None:
    await RampApp(runtime, model_ref).run_async()
