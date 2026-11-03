"""The shell work of a session, where the user can reach it: `ctrl+o` or `/shell`.

Until this existed, a command the agent ran was a 48-character headline folded into
"Ran N commands"; its full text was never on screen, a spilled output was a path printed
as plain text, and a background server was visible only through `/processes`, a snapshot
nobody knew to type. A command the agent was waiting on could not be stopped without
stopping the turn, and a server a command had backgrounded was reported only after
ramp exited.

Two tabs on one screen, because they answer one question -- what has the shell been
doing:

- **Commands**: every `terminal` call this session, newest first -- the agent's, its
  subagents', and the user's own `!` commands -- with the whole command, exit, duration
  and the whole output (a spilled one is read from its file, not the inline cut).
- **Processes**: everything ramp started that is still alive. Foreground commands in
  flight, background processes, and *strays*: processes still running in the session of
  a command that already returned (`nohup server &`). Each with its ports, and a key to
  kill it. Found by session id -- every command spawns with `start_new_session` -- so a
  process that calls `setsid` itself leaves that session and is not listed.

A `Screen`, not a modal: it is browsed rather than answered, and the turn keeps running
underneath it.
"""

from __future__ import annotations

import os
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar

from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, VerticalScroll
from textual.screen import Screen
from textual.widgets import Input, OptionList, Static, TabbedContent, TabPane
from textual.widgets.option_list import Option

from ramp.terminal import TerminalSession
from ramp.tui.markup import safe
from ramp.tui.theme import styled
from ramp.util.listeners import left_listening, processes_in
from ramp.util.proc import kill_group

if TYPE_CHECKING:
    from ramp.tool.base import ToolResult

#: Commands kept for the screen. A long session runs thousands; the newest are the ones
#: anyone comes looking for, and each holds its output.
MAX_COMMANDS = 500

#: Lines of output shown in a detail pane. A Static holding a megabyte repaints slowly
#: enough to feel broken; the whole output is still one `y` away.
DETAIL_LINES = 3000

_SPILL = re.compile(r"saved to (\S+)")


# --- commands --------------------------------------------------------------------------


@dataclass(slots=True)
class CommandRecord:
    """One command, from the moment it started."""

    key: str
    command: str
    origin: str
    started_at: float
    duration_ms: float | None = None
    exit_code: int | None = None
    timed_out: bool = False
    killed: bool = False
    background: bool = False
    failed: bool = False
    output: str = ""

    @property
    def running(self) -> bool:
        return self.duration_ms is None

    def status(self) -> str:
        """A short word for the row: what happened, in the order it matters."""
        if self.running:
            return "running"
        if self.killed:
            return "killed"
        if self.timed_out:
            return "timed out"
        if self.background:
            return "background"
        if self.exit_code not in (None, 0):
            return f"exit {self.exit_code}"
        return "failed" if self.failed else "ok"

    def full_output(self) -> str:
        """The whole output: the spill file when the result was cut to fit, else as is."""
        match = _SPILL.search(self.output)
        if match is not None:
            path = Path(match.group(1).rstrip(".)"))
            try:
                return path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                pass
        return self.output


@dataclass(slots=True)
class CommandLog:
    """Every command this session ran, fed by the events the app already receives."""

    limit: int = MAX_COMMANDS
    _records: dict[str, CommandRecord] = field(default_factory=dict)
    #: Bumped on every change, so a screen can tell whether to redraw.
    version: int = 0

    def started(self, key: str, command: str, origin: str) -> None:
        if not command or key in self._records:
            return
        self._records[key] = CommandRecord(key, command, origin, time.time())
        while len(self._records) > self.limit:
            self._records.pop(next(iter(self._records)))
        self.version += 1

    def finished(self, key: str, result: ToolResult, duration_ms: float) -> None:
        record = self._records.get(key)
        if record is None:
            return
        meta = result.metadata
        record.duration_ms = duration_ms
        record.exit_code = meta.get("exit_code")
        record.timed_out = bool(meta.get("timed_out"))
        record.killed = bool(meta.get("killed_by_user"))
        record.background = "process_id" in meta
        record.failed = result.is_error
        record.output = result.content
        self.version += 1

    def newest_first(self) -> list[CommandRecord]:
        return list(reversed(self._records.values()))

    def get(self, key: str) -> CommandRecord | None:
        return self._records.get(key)


# --- processes -------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ProcessRow:
    """One live process ramp started."""

    kind: str  # "running" | "background" | "stray"
    pid: int
    command: str
    seconds: float
    ports: tuple[int, ...]
    terminal: str
    process_id: str = ""

    @property
    def key(self) -> str:
        return f"{self.kind}:{self.pid}"


def _proc_command(pid: int) -> str:
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return ""
    return raw.replace(b"\0", b" ").decode("utf-8", "replace").strip()


def _proc_seconds(pid: int) -> float:
    """How long ``pid`` has been running, from /proc. 0 when it cannot be read."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
        started = int(stat.rsplit(")", 1)[1].split()[19])
        uptime = float(Path("/proc/uptime").read_text().split()[0])
        return max(0.0, uptime - started / os.sysconf("SC_CLK_TCK"))
    except (OSError, ValueError, IndexError):
        return 0.0


def _ports(session: int) -> tuple[int, ...]:
    return tuple(sorted({listener.port for listener in left_listening({session})}))


def snapshot(terminals: Mapping[str, TerminalSession]) -> list[ProcessRow]:
    """Everything still alive that a command in any of ``terminals`` started."""
    rows: list[ProcessRow] = []
    for name, terminal in terminals.items():
        known: set[int] = set()
        for command in list(terminal.running.values()):
            known.add(command.pid)
            rows.append(ProcessRow("running", command.pid, command.command, command.seconds,
                                   _ports(command.pid), name))
        for process in terminal.manager.processes:
            if process.poll().value != "running":
                continue
            known.add(process.pid)
            rows.append(ProcessRow("background", process.pid, process.command,
                                   process.uptime_seconds, _ports(process.pid), name,
                                   process_id=process.id))
        finished = terminal.command_sessions - known
        for entry in processes_in(finished):
            pid = int(entry.name)
            argv = _proc_command(pid)
            if not argv:
                continue  # a zombie or one that exited between the scan and the read
            ports = tuple(sorted({item.port for item in left_listening(finished) if item.pid == pid}))
            rows.append(ProcessRow("stray", pid, argv, _proc_seconds(pid), ports, name))
    return rows


async def kill_row(row: ProcessRow, terminals: Mapping[str, TerminalSession], *, force: bool = False) -> None:
    """Stop one listed process the way its kind needs."""
    terminal = terminals.get(row.terminal)
    if row.kind == "running" and terminal is not None:
        await terminal.kill_running(row.pid, force=force)
    elif row.kind == "background" and terminal is not None and not force:
        process = terminal.manager.get(row.process_id)
        if process is not None:
            await process.kill()
    else:
        await kill_group(row.pid, force=force)


def _age(seconds: float) -> str:
    if seconds < 60:
        return f"{seconds:.0f}s"
    if seconds < 3600:
        return f"{seconds // 60:.0f}m{seconds % 60:02.0f}s"
    return f"{seconds // 3600:.0f}h{seconds % 3600 // 60:02.0f}m"


def _duration(ms: float | None) -> str:
    return "…" if ms is None else _age(ms / 1000) if ms >= 1000 else f"{ms:.0f}ms"


def _status_role(status: str) -> str:
    if status in ("ok", "background"):
        return "muted"
    if status == "running":
        return "accent"
    return "error" if status.startswith("exit") or status == "failed" else "warning"


def _one_line(text: str, width: int) -> str:
    """``text`` on one row of ``width`` cells: newlines shown, the end ellipsised.

    An OptionList wraps a long prompt onto the next row, so a pytest invocation with
    its flags read as two commands -- seen in a rendered screenshot, not in the code.
    """
    flat = text.replace("\n", " ⏎ ")
    return flat if len(flat) <= width else flat[: max(1, width - 1)] + "…"


def _tail(text: str, lines: int = DETAIL_LINES) -> str:
    split = text.splitlines()
    if len(split) <= lines:
        return text
    return f"[showing the last {lines} of {len(split)} lines; y copies all of it]\n" + "\n".join(split[-lines:])


# --- the screen ------------------------------------------------------------------------


class ShellScreen(Screen[None]):
    """Commands and processes, browsed while the session carries on."""

    DEFAULT_CSS = """
    ShellScreen { background: $background; }
    ShellScreen #shell-title { color: $ramp-muted; padding: 0 1; height: 1; }
    ShellScreen #shell-keys { color: $ramp-faint; padding: 0 1; height: 1; dock: bottom; }
    ShellScreen TabbedContent { height: 1fr; }
    ShellScreen TabPane { height: 1fr; padding: 0; }
    ShellScreen #filter { display: none; height: 3; margin: 0 1; }
    ShellScreen #filter.shown { display: block; }
    ShellScreen OptionList { width: 55%; height: 1fr; border: none; background: $background; }
    ShellScreen VerticalScroll { width: 1fr; height: 1fr; padding: 0 1;
        border-left: tall $ramp-faint; }
    ShellScreen .detail { color: $ramp-text; }
    """

    BINDINGS: ClassVar = [
        Binding("escape", "close", "Back"),
        Binding("1", "tab('commands')", "Commands", show=False),
        Binding("2", "tab('processes')", "Processes", show=False),
        Binding("k", "kill", "Kill"),
        Binding("K", "kill(True)", "Kill now", show=False),
        Binding("r", "restart", "Restart", show=False),
        Binding("c", "copy_command", "Copy command", show=False),
        Binding("y", "copy_output", "Copy output", show=False),
        Binding("slash", "filter", "Filter", show=False),
    ]

    def __init__(self, commands: CommandLog, terminals: Any, *, tab: str = "commands") -> None:
        super().__init__()
        self.commands = commands
        #: A callable returning the runtime's terminals: subagents come and go.
        self._terminals = terminals
        self._tab = tab
        self._seen_version = -1
        self._filter = ""
        self._rows: list[ProcessRow] = []
        self._follow: tuple[str, int] | None = None
        self._followed = ""
        #: What is on screen, for tests: Textual 8.x Static does not expose its content.
        self.command_rows: list[str] = []
        self.process_rows: list[str] = []
        self.command_detail_text = ""
        self.process_detail_text = ""

    def compose(self) -> ComposeResult:
        yield Static("shell · what this session has run, and what is still running", id="shell-title")
        with TabbedContent(initial=self._tab):
            with TabPane("Commands", id="commands"):
                yield Input(placeholder="filter commands", id="filter")
                with Horizontal():
                    yield OptionList(id="command-list")
                    with VerticalScroll():
                        yield Static("", id="command-detail", classes="detail")
            with TabPane("Processes", id="processes"), Horizontal():
                yield OptionList(id="process-list")
                with VerticalScroll():
                    yield Static("", id="process-detail", classes="detail")
        yield Static(
            "esc back · 1/2 tabs · k kill · K kill now · r restart · c copy command · "
            "y copy output · / filter",
            id="shell-keys",
        )

    def on_mount(self) -> None:
        self._refresh_commands(force=True)
        self._refresh_processes()
        # Rows are cut to the list's width, which is 0 until the first layout: drawn
        # once more after it, or every row is cut to a guess.
        self.call_after_refresh(self._relayout)
        self.set_interval(1.0, self._tick)
        self.query_one("#command-list" if self._tab == "commands" else "#process-list").focus()

    def _relayout(self) -> None:
        self._refresh_commands(force=True)
        self._refresh_processes()

    def on_resize(self) -> None:
        self.call_after_refresh(self._relayout)

    def _tick(self) -> None:
        self._refresh_commands()
        self._refresh_processes()

    # --- commands tab ---------------------------------------------------------------

    def _visible_commands(self) -> list[CommandRecord]:
        records = self.commands.newest_first()
        if self._filter:
            needle = self._filter.lower()
            records = [r for r in records if needle in r.command.lower() or needle in r.output.lower()]
        return records

    def _refresh_commands(self, *, force: bool = False) -> None:
        if not force and self.commands.version == self._seen_version:
            return
        self._seen_version = self.commands.version
        listing = self.query_one("#command-list", OptionList)
        current = self._highlighted_id(listing)
        records = self._visible_commands()
        # What is left of the row: status, duration and origin take 31 cells, and the
        # list's own padding and scrollbar gutter another 6 (measured, 66 -> 60).
        room = max(8, (listing.size.width or 80) - 37)
        options = []
        self.command_rows = []
        for record in records:
            status = record.status()
            plain = f"{status:>10}  {_duration(record.duration_ms):>7}  {record.origin:<9} {record.command}"
            self.command_rows.append(plain)
            options.append(Option(
                f"{styled(_status_role(status), f'{status:>10}')}  "
                f"{styled('faint', f'{_duration(record.duration_ms):>7}')}  "
                f"{styled('muted', f'{record.origin:<9}')} {safe(_one_line(record.command, room))}",
                id=record.key,
            ))
        listing.clear_options()
        listing.add_options(options or [Option(styled("faint", "no commands yet"), disabled=True)])
        self._restore(listing, current, [r.key for r in records])
        self._show_command()

    def _show_command(self) -> None:
        record = self._selected_command()
        detail = self.query_one("#command-detail", Static)
        if record is None:
            self.command_detail_text = ""
            detail.update(styled("faint", "nothing selected"))
            return
        when = time.strftime("%H:%M:%S", time.localtime(record.started_at))
        head = f"{record.status()} · {_duration(record.duration_ms)} · {record.origin} · started {when}"
        output = record.full_output() if not record.running else "(still running -- its output arrives when it finishes)"
        self.command_detail_text = f"{head}\n$ {record.command}\n\n{output}"
        detail.update(
            f"{styled(_status_role(record.status()), safe(head))}\n"
            f"{styled('accent', '$')} {safe(record.command)}\n\n{safe(_tail(output))}"
        )

    def _selected_command(self) -> CommandRecord | None:
        key = self._highlighted_id(self.query_one("#command-list", OptionList))
        return self.commands.get(key) if key else None

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        if event.option_list.id == "command-list":
            self._show_command()
        else:
            self._show_process(reset=True)

    def on_input_changed(self, event: Input.Changed) -> None:
        self._filter = event.value
        self._refresh_commands(force=True)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self.query_one("#command-list", OptionList).focus()

    # --- processes tab --------------------------------------------------------------

    def _refresh_processes(self) -> None:
        self._rows = snapshot(self._terminals())
        listing = self.query_one("#process-list", OptionList)
        current = self._highlighted_id(listing)
        room = max(8, (listing.size.width or 80) - 36)  # 30 cells of columns, 6 of list
        options = []
        self.process_rows = []
        for row in self._rows:
            ports = " ".join(f":{port}" for port in row.ports)
            plain = f"{row.kind:>10}  {row.pid:>7}  {_age(row.seconds):>7}  {ports}  {row.command}"
            self.process_rows.append(plain)
            role = {"running": "accent", "stray": "warning"}.get(row.kind, "muted")
            options.append(Option(
                f"{styled(role, f'{row.kind:>10}')}  {styled('faint', f'{row.pid:>7}  {_age(row.seconds):>7}')}  "
                f"{styled('accent', ports)}{'  ' if ports else ''}"
                f"{safe(_one_line(row.command, room - len(ports) - (2 if ports else 0)))}",
                id=row.key,
            ))
        listing.clear_options()
        listing.add_options(options or [Option(styled("faint", "nothing Waive started is running"), disabled=True)])
        self._restore(listing, current, [r.key for r in self._rows])
        self._show_process()

    def _selected_process(self) -> ProcessRow | None:
        key = self._highlighted_id(self.query_one("#process-list", OptionList))
        return next((r for r in self._rows if r.key == key), None)

    def _show_process(self, *, reset: bool = False) -> None:
        row = self._selected_process()
        detail = self.query_one("#process-detail", Static)
        if row is None:
            self.process_detail_text = ""
            detail.update(styled("faint", "nothing selected"))
            return
        ports = ", ".join(f":{p}" for p in row.ports) or "none"
        head = f"{row.kind} · pid {row.pid} · up {_age(row.seconds)} · listening {ports}"
        body = ""
        if row.kind == "background":
            # Followed, not re-read: only what the log gained since the last second.
            terminal = self._terminals().get(row.terminal)
            process = terminal.manager.get(row.process_id) if terminal is not None else None
            if process is not None:
                if reset or self._follow is None or self._follow[0] != row.key:
                    self._follow, self._followed = (row.key, 0), ""
                text, offset = process.read_since(self._follow[1])
                self._follow = (row.key, offset)
                self._followed = (self._followed + text)[-200_000:]
                body = self._followed or "(no output yet)"
        elif row.kind == "running":
            body = "(a foreground command: its output arrives when it finishes, or when you kill it)"
        else:
            body = "(left running by a command that already returned)"
        self.process_detail_text = f"{head}\n$ {row.command}\n\n{body}"
        detail.update(
            f"{styled('muted', safe(head))}\n{styled('accent', '$')} {safe(row.command)}\n\n{safe(_tail(body))}"
        )

    # --- shared ---------------------------------------------------------------------

    @staticmethod
    def _highlighted_id(listing: OptionList) -> str | None:
        index = listing.highlighted
        if index is None or index >= listing.option_count:
            return None
        return listing.get_option_at_index(index).id

    @staticmethod
    def _restore(listing: OptionList, key: str | None, keys: list[str]) -> None:
        if not keys:
            return
        listing.highlighted = keys.index(key) if key in keys else 0

    def _on_processes_tab(self) -> bool:
        return self.query_one(TabbedContent).active == "processes"

    # --- actions --------------------------------------------------------------------

    def action_close(self) -> None:
        if self.query_one("#filter", Input).has_class("shown"):
            box = self.query_one("#filter", Input)
            box.value = ""
            box.remove_class("shown")
            self.query_one("#command-list", OptionList).focus()
            return
        self.app.pop_screen()

    def action_tab(self, tab: str) -> None:
        self.query_one(TabbedContent).active = tab
        self.query_one("#command-list" if tab == "commands" else "#process-list").focus()

    async def action_kill(self, force: bool = False) -> None:
        terminals = self._terminals()
        if self._on_processes_tab():
            row = self._selected_process()
            if row is not None:
                await kill_row(row, terminals, force=force)
                self.notify(f"{'killed' if force else 'stopping'} pid {row.pid}")
        else:
            record = self._selected_command()
            if record is not None and record.running:
                for terminal in terminals.values():
                    for command in list(terminal.running.values()):
                        if command.command == record.command:
                            await terminal.kill_running(command.pid, force=force)
                self.notify("stopping the command")
        self._refresh_processes()

    async def action_restart(self) -> None:
        row = self._selected_process() if self._on_processes_tab() else None
        if row is None or row.kind != "background":
            self.notify("only a background process can be restarted", severity="warning")
            return
        terminal = self._terminals().get(row.terminal)
        if terminal is not None and await terminal.manager.restart(row.process_id) is not None:
            self.notify(f"restarted {safe(row.command[:40])}")
        self._refresh_processes()

    def action_copy_command(self) -> None:
        text = self._selected_text(command=True)
        if text:
            self.app.copy_to_clipboard(text)
            self.notify("command copied")

    def action_copy_output(self) -> None:
        text = self._selected_text(command=False)
        if text:
            self.app.copy_to_clipboard(text)
            self.notify(f"output copied ({len(text.splitlines())} lines)")

    def _selected_text(self, *, command: bool) -> str:
        if self._on_processes_tab():
            row = self._selected_process()
            if row is None:
                return ""
            return row.command if command else self._followed
        record = self._selected_command()
        if record is None:
            return ""
        return record.command if command else record.full_output()

    def action_filter(self) -> None:
        if self._on_processes_tab():
            return
        box = self.query_one("#filter", Input)
        box.add_class("shown")
        box.focus()
