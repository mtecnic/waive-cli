"""Headless agent runner -- a full turn rendered to the terminal (ARCH.md §11 adjunct).

This is the path that keeps ramp usable when the TUI is broken or unwanted: cron jobs,
scripts, CI, and debugging the loop itself. The previous implementation had no such
path, so a single Textual API mismatch made the whole agent unusable.

Rendering is deliberately plain rich output -- no full-screen app, no alternate screen
buffer, so output scrolls in the user's normal terminal and can be piped.
"""

from __future__ import annotations

import asyncio
import sys
from dataclasses import dataclass, field

from rich.console import Console
from rich.markup import escape

from ramp.permission.manager import PermissionRequest
from ramp.session import events as ev
from ramp.session.actor import SessionActor


@dataclass
class EventConsumer:
    """Drives one prompt through an actor and hands every event to ``handle``.

    The base the rich renderer and the JSON renderer share: one drain loop, one set
    of read-back facts (final text, files changed, whether the ceiling was hit), so
    `--json` could not drift from the human output in what it considers the end of a
    turn.
    """

    _final_text: str = field(default="", init=False)
    last_files_changed: list[str] = field(default_factory=list, init=False)
    last_hit_limit: bool = field(default=False, init=False)
    last_complete: ev.TurnComplete | None = field(default=None, init=False)
    last_error: ev.ErrorEvent | None = field(default=None, init=False)
    last_cancelled: bool = field(default=False, init=False)

    async def run(self, actor: SessionActor, prompt: str) -> str:
        """Send one prompt and render until the turn ends. Returns the final text."""
        done = asyncio.Event()
        self.last_complete, self.last_error, self.last_cancelled = None, None, False

        async def consume() -> None:
            # `finally`, because the stream can end without a terminal event. `events()`
            # also returns on the sentinel `_close_events` pushes when the actor shuts
            # down, and `_publish_bounded` drops an event outright if nothing has drained
            # the queue within two seconds. Either way `consume` returned, nothing set
            # the flag, and `await done.wait()` below blocked forever -- an unattended
            # `waive run` or cron job hung with no output and no error.
            try:
                async for event in actor.events():
                    self._observe(event)
                    self.handle(event)
                    if isinstance(
                        event, (ev.TurnComplete, ev.TurnCancelled, ev.ErrorEvent)
                    ):
                        return
            finally:
                done.set()

        task = asyncio.create_task(consume())
        try:
            await actor.prompt(prompt)
            await done.wait()
        finally:
            # The consumer outlives an exception here -- a cancelled prompt still leaves
            # a task reading a queue nobody will close.
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        return self._final_text

    def _observe(self, event: ev.SessionEvent) -> None:
        """The bookkeeping every consumer needs, done once."""
        if isinstance(event, ev.TurnComplete):
            self._final_text = event.text
            self.last_files_changed = list(event.files_changed)
            self.last_hit_limit = event.hit_iteration_limit
            self.last_complete = event
        elif isinstance(event, ev.ErrorEvent):
            self.last_error = event
        elif isinstance(event, ev.TurnCancelled):
            self.last_cancelled = True

    def handle(self, event: ev.SessionEvent) -> None:
        raise NotImplementedError


@dataclass
class HeadlessRenderer(EventConsumer):
    """Renders a session's event stream to a console."""

    console: Console = field(default_factory=lambda: Console(stderr=False))
    show_reasoning: bool = False
    quiet: bool = False

    _in_text: bool = field(default=False, init=False)
    _in_reasoning: bool = field(default=False, init=False)

    def handle(self, event: ev.SessionEvent) -> None:
        match event:
            case ev.ReasoningDeltaEvent(text=text):
                if self.show_reasoning:
                    self._close_text()
                    if not self._in_reasoning:
                        self.console.print("[dim italic]thinking…[/]")
                        self._in_reasoning = True
                    self.console.print(f"[dim]{text}[/]", end="")

            case ev.TextDeltaEvent(text=text):
                self._close_reasoning()
                self._in_text = True
                self.console.print(text, end="", highlight=False)

            case ev.ToolCallStartEvent(name=name):
                self._close_all()
                if not self.quiet:
                    self.console.print(f"[cyan]▸ {name}[/]")

            case ev.ToolResultEvent(name=name, result=result, duration_ms=duration):
                if self.quiet:
                    return
                if result.is_error:
                    self.console.print(f"  [red]✗[/] {_first_line(result.content)}")
                else:
                    summary = _first_line(result.display or result.content)
                    self.console.print(f"  [green]✓[/] [dim]{summary} ({duration:.0f}ms)[/]")

            case ev.CheckpointEvent(ref=ref, files_tracked=count):
                if not self.quiet:
                    self.console.print(f"[dim]  checkpoint {ref} ({count} files)[/]")

            case ev.CompactionEvent(messages_before=before, messages_after=after):
                self._close_all()
                self.console.print(
                    f"[yellow]compacted context: {before} → {after} messages[/]"
                )

            case ev.DoomLoopEvent(tool_name=name, repeat_count=count):
                self._close_all()
                self.console.print(
                    f"[yellow]⚠ {escape(name)} repeated {count} times without progress[/]"
                )

            case ev.PermissionDecisionEvent(allowed=False, prompted=False) as denial:
                # A denial the user never saw a dialog for: a preset, a rule, a
                # remembered answer, an unattended run. The prompted ones were on screen.
                self._close_all()
                self.console.print(
                    f"[yellow]denied: {escape(denial.action)} {escape(denial.resource or '')} — "
                    f"{escape(denial.reason.replace('_', ' '))}[/]"
                )

            case ev.HookFiredEvent(event=name, blocked=blocked, output=output):
                if not self.quiet:
                    verb = "blocked by" if blocked else "ran"
                    detail = f" -- {output.strip()[:120]}" if output.strip() else ""
                    colour = "yellow" if blocked else "dim"
                    self.console.print(f"[{colour}]{escape(f'{verb} {name} hook{detail}')}[/]")

            case ev.StatusEvent(text=text, level=level):
                if not self.quiet:
                    colour = {"warning": "yellow", "error": "red"}.get(level, "dim")
                    # Plain text, often quoting a tool or a server: escaped, or a stray
                    # `[/]` in it raises MarkupError and takes the run down.
                    self.console.print(f"[{colour}]{escape(text)}[/]")

            case ev.TurnComplete() as complete:
                self._close_all()
                if complete.files_changed and not self.quiet:
                    self.console.print(
                        f"[green]changed:[/] {escape(', '.join(complete.files_changed))}"
                    )
                if not self.quiet:
                    self.console.print(_summary_line(complete), style="dim")

            case ev.TurnCancelled(reason=reason):
                self._close_all()
                self.console.print(f"[yellow]cancelled: {escape(reason)}[/]")

            case ev.ErrorEvent() as error:
                self._close_all()
                self.console.print(f"[red]error: {escape(error.message)}[/]")

            case _:
                pass

    def _close_text(self) -> None:
        if self._in_text:
            self.console.print()
            self._in_text = False

    def _close_reasoning(self) -> None:
        if self._in_reasoning:
            self.console.print()
            self._in_reasoning = False

    def _close_all(self) -> None:
        self._close_text()
        self._close_reasoning()


def _first_line(text: str, limit: int = 100) -> str:
    """One line of tool output, safe to hand to Rich.

    Escaped, because this is arbitrary text: a file listing, a stack trace, a
    screenshot's `[image: …]` marker. Rich reads square brackets as markup and silently
    swallows anything that parses as a tag -- which is how a screenshot's summary line
    came out completely blank. The TUI has had ``tui/markup.safe`` for this all along;
    headless did not.
    """
    line = text.strip().split("\n", 1)[0]
    if len(line) > limit:
        line = line[:limit] + "…"
    return escape(line)


def _summary_line(complete: ev.TurnComplete) -> str:
    parts = [f"{complete.iterations} step{'s' if complete.iterations != 1 else ''}"]
    parts.append(f"{complete.duration_ms / 1000:.1f}s")
    if complete.context_window:
        marker = "" if complete.context_measured else "~"
        pct = complete.context_used / complete.context_window * 100
        parts.append(f"context {marker}{pct:.0f}%")
    return "  " + " · ".join(parts)


def make_plan_handler(  # type: ignore[no-untyped-def]
    console: Console, *, approve: bool, preset: str, quiet: bool = False
):
    """The headless PlanHandler: nobody clicks, so the flags decide.

    `--execute` (or an explicit landing mode) means the flag IS the approval; without
    it the plan is printed and declined, which leaves plan mode intact and the run
    read-only to the end. `handler.fired` records whether exit_plan ever called it --
    the CLI's fallback path treats a turn that planned in prose without submitting as
    a plan too.
    """

    async def decide(request):  # type: ignore[no-untyped-def]
        from ramp.agent.plan import PlanDecision

        decide.fired = True  # type: ignore[attr-defined]
        decide.last_request = request  # type: ignore[attr-defined]
        if not quiet:
            console.print(f"\n[bold]plan:[/] {request.title}\n")
            console.print(request.body)
            console.print()
        if approve:
            console.print(f"[dim]plan approved ({preset}) · executing[/]")
            return PlanDecision(approved=True, preset=preset, reason="--execute approval")
        return PlanDecision(approved=False, reason="no --execute; plan recorded only")

    decide.fired = False  # type: ignore[attr-defined]
    decide.last_request = None  # type: ignore[attr-defined]
    decide.preset = preset  # type: ignore[attr-defined]
    return decide


def make_ask_handler(console: Console):  # type: ignore[no-untyped-def]
    """The headless AskHandler: the question on the terminal, the answer off stdin.

    Only wired when stdin is a tty -- an unattended run never gets one, which keeps
    the `ask_user` tool out of its schema entirely (the registry's `requires_handler`
    gate). So the empty-answer path here is for EOF and a user who just hits enter,
    both of which mean "no answer", never consent to anything.
    """

    async def ask(request) -> str:  # type: ignore[no-untyped-def]
        console.print()
        console.print(f"[bold]question:[/] {escape(request.question)}")
        for index, option in enumerate(request.options, start=1):
            console.print(f"  [dim]{index}.[/] {escape(option)}")
        hint = "  answer (number or text, empty for none): " if request.options else "  answer: "
        answer = (await _ask(console, hint)).strip()
        # A bare number picks the option it labels; anything else is the answer.
        if answer.isdigit() and request.options and 1 <= int(answer) <= len(request.options):
            return str(request.options[int(answer) - 1])
        return answer

    return ask


def make_confirm_handler(console: Console, assume_yes: bool = False):  # type: ignore[no-untyped-def]
    """A real interactive permission prompt.

    Its absence is what made the prior implementation's terminal tool unreachable, so
    this is wired unconditionally by the CLI.
    """

    async def confirm(request: PermissionRequest) -> tuple[bool, bool]:
        if assume_yes:
            return True, True

        console.print()
        console.print(f"[yellow]Permission needed:[/] {request.describe()}")
        if request.prompt_detail:
            console.print(f"[dim]{escape(request.prompt_detail)}[/]")

        answer = await _ask(console, "  allow? [y]es / [n]o / [a]lways this session: ")
        answer = answer.strip().lower()

        if answer.startswith("a"):
            return True, True
        return answer.startswith("y"), False

    return confirm


async def _ask(console: Console, prompt: str) -> str:
    """Read a line without blocking the event loop.

    input() would stall every other task in the process, including background
    processes the agent has running.
    """
    if not sys.stdin.isatty():
        return ""
    console.print(prompt, end="")
    return await asyncio.to_thread(sys.stdin.readline)
