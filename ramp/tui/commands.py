"""Slash commands for the TUI.

Before these, the TUI was a strictly worse client than the CLI: three keybindings and
no way to switch model, undo, compact, or see what the agent remembers without quitting
and running a different command. Everything reachable from the shell should be
reachable from the session you are already in.

Commands are data, not methods, so ``/help`` is generated from the same table that
dispatches -- a command cannot exist without being documented.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ramp.tui.app import RampApp

Handler = Callable[["RampApp", str], Awaitable[None]]


@dataclass(slots=True)
class Command:
    name: str
    summary: str
    handler: Handler
    usage: str = ""
    aliases: tuple[str, ...] = ()

    @property
    def names(self) -> tuple[str, ...]:
        return (self.name, *self.aliases)


@dataclass
class Registry:
    commands: list[Command] = field(default_factory=list)

    def add(self, command: Command) -> None:
        self.commands.append(command)

    def find(self, name: str) -> Command | None:
        return next((c for c in self.commands if name in c.names), None)

    def matching(self, prefix: str) -> list[Command]:
        return [c for c in self.commands if c.name.startswith(prefix)]


def parse(text: str) -> tuple[str, str] | None:
    """Split ``/name rest`` into its parts, or None if this is not a command."""
    stripped = text.strip()
    if not stripped.startswith("/") or len(stripped) < 2:
        return None
    body = stripped[1:]
    name, _, rest = body.partition(" ")
    return name.lower(), rest.strip()


# --- handlers ----------------------------------------------------------------------


async def _help(app: RampApp, rest: str) -> None:
    lines = [
        f"  [bold cyan]{(c.usage or '/' + c.name):<22}[/] [dim]{c.summary}[/]"
        for c in sorted(COMMANDS.commands, key=lambda c: c.name)
    ]
    lines.append("")
    lines.append("  [dim]ctrl+c cancel · ctrl+l clear · ctrl+p plan · ctrl+u undo[/]")
    await app.write("\n".join(lines))


async def _model(app: RampApp, rest: str) -> None:
    if not rest:
        results = await app.runtime.providers.discover_all()
        current = app.model_ref or app.runtime.config.model.default
        for name, result in results.items():
            if not result.healthy:
                await app.write(f"  [red]✗ {name}[/] {result.error}")
                continue
            for info in result.models:
                ref = f"{name}/{info.short_name}"
                mark = " [green]← active[/]" if ref == current else ""
                await app.write(f"  {ref}{mark}")
        await app.write("  [dim]/model <provider/name> to switch[/]")
        return

    app.model_ref = rest
    # Takes effect on the next turn: the loop is rebuilt per prompt, and changing it
    # mid-turn would swap models underneath a response already streaming.
    await app.write(f"[green]model set to {rest}[/] [dim](next turn)[/]")
    app.refresh_status()


async def _plan(app: RampApp, rest: str) -> None:
    wanted = rest.lower() not in ("off", "false", "no")
    app.runtime.plan_mode = wanted
    await app.write(
        "[yellow]plan mode ON[/] [dim]- investigating only; editing tools withheld[/]"
        if wanted
        else "[green]plan mode OFF[/] [dim]- editing enabled again[/]"
    )
    app.refresh_status()


async def _mode(app: RampApp, rest: str) -> None:
    from ramp.tui import modes

    wanted = modes.resolve(rest) if rest else None
    if wanted is None:
        current = modes.spec_for(app.mode)
        lines = [f"  current: {current.badge}", ""]
        lines.extend(f"  {line}" for line in modes.describe_all())
        lines.append("")
        lines.append("  [dim]shift+tab cycles · /mode <name> sets directly[/]")
        if rest:
            lines.insert(0, f"  [yellow]unknown mode {rest!r}[/]")
        await app.write("\n".join(lines))
        return

    await app.set_mode(wanted)


async def _undo(app: RampApp, rest: str) -> None:
    from ramp.agent.checkpoint import CheckpointError
    from ramp.cli.undo import preview, restore

    record = await app.runtime.store.latest_checkpoint()
    if record is None:
        await app.write("[dim]no checkpoints — ramp has not edited anything[/]")
        return

    result = await preview(app.runtime.store, record, app.runtime.workdir)
    if result.is_empty:
        await app.write("[dim]nothing has changed since the last checkpoint[/]")
        return

    if rest.lower() not in ("yes", "y", "force"):
        await app.write(f"[bold]checkpoint {record.id}[/] [dim]{record.prompt[:60]}[/]")
        for name in result.modified:
            await app.write(f"  [yellow]M[/] {name}")
        for name in result.created:
            await app.write(f"  [green]+[/] {name} [dim](left in place)[/]")
        await app.write("  [dim]/undo yes to apply[/]")
        return

    try:
        restored = await restore(app.runtime.store, record, app.runtime.workdir)
    except CheckpointError as exc:
        await app.write(f"[red]{exc}[/]")
        return
    await app.write(f"[green]✓ reverted {len(restored)} file(s)[/]")


async def _diff(app: RampApp, rest: str) -> None:
    record = await app.runtime.store.latest_checkpoint()
    if record is None:
        await app.write("[dim]no checkpoint to diff against[/]")
        return

    from ramp.cli.undo import preview

    result = await preview(app.runtime.store, record, app.runtime.workdir)
    if not result.diff.strip():
        await app.write("[dim]no changes since the last checkpoint[/]")
        return

    from ramp.tui.widgets import ToolOutput

    await app.mount_widget(
        ToolOutput("changes since checkpoint", result.diff, diff=result.diff)
    )


async def _memory(app: RampApp, rest: str) -> None:
    action, _, value = rest.partition(" ")
    value = value.strip()

    if action == "add" and value:
        app.runtime.memory.append("project", value)
        await app.write(f"[green]✓ remembered:[/] {value}")
        return
    if action == "forget" and value:
        removed = app.runtime.memory.remove("project", value)
        await app.write(
            "[green]✓ removed[/]" if removed else "[yellow]nothing matched[/]"
        )
        return

    scopes = app.runtime.memory.scopes()
    if not scopes:
        await app.write("[dim]nothing remembered · /memory add <fact>[/]")
        return
    for scope in scopes:
        content = app.runtime.memory.read(scope)
        if content:
            await app.write(f"[bold]{scope}[/]")
            for line in content.splitlines():
                await app.write(f"  {line}")


async def _tools(app: RampApp, rest: str) -> None:
    from ramp.tool.packs import describe

    for toolset, names in describe(app.runtime.registry).items():
        await app.write(f"[bold]{toolset}[/] [dim]{', '.join(names)}[/]")

    available = {t.name for t in app.runtime.registry.available(app.current_context())}
    hidden = {t.name for t in app.runtime.registry.all_tools} - available
    if hidden:
        await app.write(f"[dim]withheld right now: {', '.join(sorted(hidden))}[/]")


async def _skills(app: RampApp, rest: str) -> None:
    loaded = app.runtime.skills.load()
    if not loaded:
        await app.write(f"[dim]no skills in {app.runtime.paths.skills_dir}[/]")
        return
    selected = {s.name for s in app.runtime.skills.select(rest)} if rest else set()
    for skill in loaded:
        mark = " [green]←[/]" if skill.name in selected else ""
        await app.write(f"  {skill.name}{mark} [dim]{skill.description[:60]}[/]")


async def _compact(app: RampApp, rest: str) -> None:
    """Compact now rather than waiting for the threshold."""
    from ramp.agent.compaction import summary_message

    if app.loop is None or app.loop.compaction is None:
        await app.write("[dim]compaction is not configured[/]")
        return

    messages = await app.runtime.store.get_messages(app.session_id or "")
    await app.write("[dim]summarising…[/]")

    outcome = await app.loop.compaction.compact(messages)
    if not outcome.performed:
        await app.write(f"[yellow]{outcome.reason}[/]")
        return

    await app.runtime.store.add_message(
        app.session_id or "", summary_message(outcome.summary)
    )
    await app.runtime.store.hide_messages(outcome.hidden_ids)
    await app.write(
        f"[green]✓ compacted[/] [dim]{outcome.messages_before} → "
        f"{outcome.messages_after} messages[/]"
    )


async def _sessions(app: RampApp, rest: str) -> None:
    found = await app.runtime.store.list_sessions(limit=10, profile=app.runtime.config.profile)
    if not found:
        await app.write("[dim]no sessions[/]")
        return
    for item in found:
        count = await app.runtime.store.count_messages(item.id)
        mark = " [green]← this one[/]" if item.id == app.session_id else ""
        await app.write(
            f"  {item.id[:8]}  [dim]{item.updated_at:%m-%d %H:%M}  "
            f"{count} msgs[/]  {item.title or ''}{mark}"
        )


async def _context(app: RampApp, rest: str) -> None:
    """Show where the context window is going."""
    builder = app.loop.context_builder if app.loop else None
    parts = builder.parts if builder else None
    if parts is None:
        await app.write("[dim]the prompt has not been built yet[/]")
        return

    for name, size in sorted(parts.sizes().items(), key=lambda kv: -kv[1]):
        if size:
            await app.write(f"  {name:<12} [dim]{size:,} chars[/]")
    await app.write(f"  [dim]last turn: {app.last_context or 'unknown'}[/]")


async def _reasoning(app: RampApp, rest: str) -> None:
    """Show the thinking behind the last answer.

    Reasoning is captured and stored on every turn but never rendered as answer
    text, so without this it is written to the database and seen by nobody.
    """
    from ramp.tui.widgets import ToolOutput

    text = app.last_reasoning
    if not text.strip() and app.session_id:
        # Fall back to the transcript, so this still works after a restart.
        messages = await app.runtime.store.get_messages(app.session_id)
        reasoned = [m for m in messages if m.reasoning.strip()]
        text = reasoned[-1].reasoning if reasoned else ""

    if not text.strip():
        await app.write(
            "[dim]no reasoning recorded — this model may not emit any[/]"
        )
        return

    await app.mount_widget(ToolOutput("reasoning", text.strip()))


async def _processes(app: RampApp, rest: str) -> None:
    """Background processes the agent started.

    Previously only the model could see these: it could start a dev server that the
    user had no way to inspect, tail or kill.
    """
    terminal = app.runtime.terminal_for(app.session_id or "")
    processes = terminal.manager.processes

    if not processes:
        await app.write("[dim]no background processes[/]")
        return

    action, _, target = rest.partition(" ")
    target = target.strip()

    if action in ("kill", "log") and target:
        process = terminal.manager.get(target)
        if process is None:
            await app.write(f"[yellow]no process {target!r}[/]")
            return
        if action == "kill":
            await process.kill()
            await app.write(f"[green]killed {target}[/]")
        else:
            from ramp.tui.widgets import ToolOutput

            await app.mount_widget(ToolOutput(f"log {target}", process.read_log(200)))
        return

    for process in processes:
        await app.write(f"  {process.describe()}")
    await app.write("  [dim]/processes log <id> · /processes kill <id>[/]")


async def _goal(app: RampApp, rest: str) -> None:
    """Work toward a goal across many turns until it is done or the budget runs out."""
    if not rest.strip():
        await app.write(
            "[dim]/goal <what you want done>  ·  /goal --turns 40 --until 'pytest -q' <goal>[/]"
        )
        return
    if app.goal_running:
        await app.write("[yellow]a goal loop is already running — ctrl+c to stop it[/]")
        return

    goal, turns, until = _parse_goal_args(rest)
    if not goal:
        await app.write("[yellow]give the goal some text[/]")
        return

    await app.start_goal(goal, max_turns=turns, verify_command=until)


def _parse_goal_args(rest: str) -> tuple[str, int, str | None]:
    """Pull --turns and --until out of the free text, leaving the goal."""
    import shlex

    from ramp.agent.goal import DEFAULT_MAX_TURNS

    try:
        parts = shlex.split(rest)
    except ValueError:
        parts = rest.split()

    turns = DEFAULT_MAX_TURNS
    until: str | None = None
    words: list[str] = []

    index = 0
    while index < len(parts):
        token = parts[index]
        if token in ("--turns", "-n") and index + 1 < len(parts):
            with_value = parts[index + 1]
            turns = int(with_value) if with_value.isdigit() else turns
            index += 2
        elif token == "--until" and index + 1 < len(parts):
            until = parts[index + 1]
            index += 2
        else:
            words.append(token)
            index += 1

    return " ".join(words), turns, until


async def _approve(app: RampApp, rest: str) -> None:
    """Show, add or clear the standing approvals for this session."""
    scope = app.runtime.permission.scope
    argument = rest.strip()

    if argument in ("clear", "reset", "--clear"):
        scope.clear()
        await app.write("[green]cleared every standing approval[/]")
        return

    if argument:
        app.runtime.permission.grant_for_session(argument)
        await app.write(
            f"[green]{argument} is approved for the rest of this session[/]"
        )
        return

    granted = scope.granted()
    denied = scope.denied()
    if not granted and not denied:
        await app.write(
            "[dim]nothing standing — answer 'a' at a prompt, or /approve <action>[/]"
        )
        return

    lines = []
    for action, resource in granted:
        lines.append(f"  [green]✓[/] {action}" + (f" {resource}" if resource else ""))
    for action, resource in denied:
        lines.append(f"  [red]✗[/] {action}" + (f" {resource}" if resource else ""))
    lines.append("  [dim]/approve clear to drop them[/]")
    await app.write("\n".join(lines))


COMMANDS = Registry()
for _command in (
    Command("help", "Show this list", _help, aliases=("?",)),
    Command("model", "List models, or switch", _model, usage="/model [ref]"),
    Command("plan", "Toggle plan mode (investigate only)", _plan, usage="/plan [off]"),
    Command(
        "mode",
        "How much ramp may do without asking (shift+tab cycles)",
        _mode,
        usage="/mode [name]",
    ),
    Command(
        "approve",
        "Standing approvals for this session",
        _approve,
        usage="/approve [action|clear]",
    ),
    Command("undo", "Revert to the last checkpoint", _undo, usage="/undo [yes]"),
    Command("diff", "Changes since the last checkpoint", _diff),
    Command("memory", "Show, add or forget facts", _memory, usage="/memory [add|forget]"),
    Command("tools", "Tools by group, and what is withheld", _tools),
    Command("skills", "Skills, and what a task matches", _skills, usage="/skills [task]"),
    Command("compact", "Summarise history now", _compact),
    Command("sessions", "Recent sessions", _sessions),
    Command("context", "Where the context window is going", _context),
    Command(
        "goal",
        "Work toward a goal across many turns",
        _goal,
        usage="/goal [--turns N] [--until CMD] <goal>",
    ),
    Command("reasoning", "The thinking behind the last answer", _reasoning),
    Command(
        "processes",
        "Background processes the agent started",
        _processes,
        usage="/processes [log|kill <id>]",
    ),
):
    COMMANDS.add(_command)


async def dispatch(app: RampApp, name: str, rest: str) -> bool:
    """Run a command. Returns False if there is no such command."""
    command = COMMANDS.find(name)
    if command is None:
        near = COMMANDS.matching(name)
        suggestion = f" Did you mean /{near[0].name}?" if near else ""
        await app.write(f"[yellow]unknown command /{name}[/]{suggestion} [dim]/help[/]")
        return False

    await command.handler(app, rest)
    return True
