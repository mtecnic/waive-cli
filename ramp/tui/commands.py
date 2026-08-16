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
    app.transcript.write("")
    for command in sorted(COMMANDS.commands, key=lambda c: c.name):
        usage = command.usage or f"/{command.name}"
        app.transcript.write(f"  [bold cyan]{usage:<22}[/] [dim]{command.summary}[/]")
    app.transcript.write("")
    app.transcript.write("  [dim]ctrl+c cancel turn · ctrl+l clear · ctrl+d quit[/]")


async def _model(app: RampApp, rest: str) -> None:
    if not rest:
        results = await app.runtime.providers.discover_all()
        current = app.model_ref or app.runtime.config.model.default
        for name, result in results.items():
            if not result.healthy:
                app.transcript.write(f"  [red]✗ {name}[/] {result.error}")
                continue
            for info in result.models:
                ref = f"{name}/{info.short_name}"
                mark = " [green]← active[/]" if ref == current else ""
                app.transcript.write(f"  {ref}{mark}")
        app.transcript.write("  [dim]/model <provider/name> to switch[/]")
        return

    app.model_ref = rest
    # Takes effect on the next turn: the loop is rebuilt per prompt, and changing it
    # mid-turn would swap models underneath a response already streaming.
    app.transcript.write(f"[green]model set to {rest}[/] [dim](next turn)[/]")
    app.refresh_status()


async def _plan(app: RampApp, rest: str) -> None:
    wanted = rest.lower() not in ("off", "false", "no")
    app.runtime.plan_mode = wanted
    app.transcript.write(
        "[yellow]plan mode ON[/] [dim]- investigating only; editing tools withheld[/]"
        if wanted
        else "[green]plan mode OFF[/] [dim]- editing enabled again[/]"
    )
    app.refresh_status()


async def _mode(app: RampApp, rest: str) -> None:
    valid = ("safe", "dev", "auto")
    if rest not in valid:
        app.transcript.write(
            f"  current: [bold]{app.runtime.permission.mode}[/]  "
            f"[dim]/mode {' | '.join(valid)}[/]"
        )
        app.transcript.write("  [dim]safe: confirm every change · dev: confirm shell · "
                             "auto: never ask[/]")
        return

    app.runtime.permission.mode = rest  # type: ignore[assignment]
    app.transcript.write(f"[green]permission mode: {rest}[/]")
    app.refresh_status()


async def _undo(app: RampApp, rest: str) -> None:
    from ramp.agent.checkpoint import CheckpointError
    from ramp.cli.undo import preview, restore

    record = await app.runtime.store.latest_checkpoint()
    if record is None:
        app.transcript.write("[dim]no checkpoints — ramp has not edited anything[/]")
        return

    result = await preview(app.runtime.store, record, app.runtime.workdir)
    if result.is_empty:
        app.transcript.write("[dim]nothing has changed since the last checkpoint[/]")
        return

    if rest.lower() not in ("yes", "y", "force"):
        app.transcript.write(f"[bold]checkpoint {record.id}[/] [dim]{record.prompt[:60]}[/]")
        for name in result.modified:
            app.transcript.write(f"  [yellow]M[/] {name}")
        for name in result.created:
            app.transcript.write(f"  [green]+[/] {name} [dim](left in place)[/]")
        app.transcript.write("  [dim]/undo yes to apply[/]")
        return

    try:
        restored = await restore(app.runtime.store, record, app.runtime.workdir)
    except CheckpointError as exc:
        app.transcript.write(f"[red]{exc}[/]")
        return
    app.transcript.write(f"[green]✓ reverted {len(restored)} file(s)[/]")


async def _diff(app: RampApp, rest: str) -> None:
    record = await app.runtime.store.latest_checkpoint()
    if record is None:
        app.transcript.write("[dim]no checkpoint to diff against[/]")
        return

    from ramp.cli.undo import preview

    result = await preview(app.runtime.store, record, app.runtime.workdir)
    if not result.diff.strip():
        app.transcript.write("[dim]no changes since the last checkpoint[/]")
        return

    for line in result.diff.splitlines()[:200]:
        if line.startswith("+") and not line.startswith("+++"):
            app.transcript.write(f"[green]{line}[/]")
        elif line.startswith("-") and not line.startswith("---"):
            app.transcript.write(f"[red]{line}[/]")
        elif line.startswith("@@"):
            app.transcript.write(f"[cyan]{line}[/]")
        else:
            app.transcript.write(f"[dim]{line}[/]")


async def _memory(app: RampApp, rest: str) -> None:
    action, _, value = rest.partition(" ")
    value = value.strip()

    if action == "add" and value:
        app.runtime.memory.append("project", value)
        app.transcript.write(f"[green]✓ remembered:[/] {value}")
        return
    if action == "forget" and value:
        removed = app.runtime.memory.remove("project", value)
        app.transcript.write(
            "[green]✓ removed[/]" if removed else "[yellow]nothing matched[/]"
        )
        return

    scopes = app.runtime.memory.scopes()
    if not scopes:
        app.transcript.write("[dim]nothing remembered · /memory add <fact>[/]")
        return
    for scope in scopes:
        content = app.runtime.memory.read(scope)
        if content:
            app.transcript.write(f"[bold]{scope}[/]")
            for line in content.splitlines():
                app.transcript.write(f"  {line}")


async def _tools(app: RampApp, rest: str) -> None:
    from ramp.tool.packs import describe

    for toolset, names in describe(app.runtime.registry).items():
        app.transcript.write(f"[bold]{toolset}[/] [dim]{', '.join(names)}[/]")

    available = {t.name for t in app.runtime.registry.available(app.current_context())}
    hidden = {t.name for t in app.runtime.registry.all_tools} - available
    if hidden:
        app.transcript.write(f"[dim]withheld right now: {', '.join(sorted(hidden))}[/]")


async def _skills(app: RampApp, rest: str) -> None:
    loaded = app.runtime.skills.load()
    if not loaded:
        app.transcript.write(f"[dim]no skills in {app.runtime.paths.skills_dir}[/]")
        return
    selected = {s.name for s in app.runtime.skills.select(rest)} if rest else set()
    for skill in loaded:
        mark = " [green]←[/]" if skill.name in selected else ""
        app.transcript.write(f"  {skill.name}{mark} [dim]{skill.description[:60]}[/]")


async def _compact(app: RampApp, rest: str) -> None:
    """Compact now rather than waiting for the threshold."""
    from ramp.agent.compaction import summary_message

    if app.loop is None or app.loop.compaction is None:
        app.transcript.write("[dim]compaction is not configured[/]")
        return

    messages = await app.runtime.store.get_messages(app.session_id or "")
    app.transcript.write("[dim]summarising…[/]")

    outcome = await app.loop.compaction.compact(messages)
    if not outcome.performed:
        app.transcript.write(f"[yellow]{outcome.reason}[/]")
        return

    await app.runtime.store.add_message(
        app.session_id or "", summary_message(outcome.summary)
    )
    await app.runtime.store.hide_messages(outcome.hidden_ids)
    app.transcript.write(
        f"[green]✓ compacted[/] [dim]{outcome.messages_before} → "
        f"{outcome.messages_after} messages[/]"
    )


async def _sessions(app: RampApp, rest: str) -> None:
    found = await app.runtime.store.list_sessions(limit=10, profile=app.runtime.config.profile)
    if not found:
        app.transcript.write("[dim]no sessions[/]")
        return
    for item in found:
        count = await app.runtime.store.count_messages(item.id)
        mark = " [green]← this one[/]" if item.id == app.session_id else ""
        app.transcript.write(
            f"  {item.id[:8]}  [dim]{item.updated_at:%m-%d %H:%M}  "
            f"{count} msgs[/]  {item.title or ''}{mark}"
        )


async def _context(app: RampApp, rest: str) -> None:
    """Show where the context window is going."""
    builder = app.loop.context_builder if app.loop else None
    parts = builder.parts if builder else None
    if parts is None:
        app.transcript.write("[dim]the prompt has not been built yet[/]")
        return

    for name, size in sorted(parts.sizes().items(), key=lambda kv: -kv[1]):
        if size:
            app.transcript.write(f"  {name:<12} [dim]{size:,} chars[/]")
    app.transcript.write(f"  [dim]last turn: {app.last_context or 'unknown'}[/]")


COMMANDS = Registry()
for _command in (
    Command("help", "Show this list", _help, aliases=("?",)),
    Command("model", "List models, or switch", _model, usage="/model [ref]"),
    Command("plan", "Toggle plan mode (investigate only)", _plan, usage="/plan [off]"),
    Command("mode", "Permission mode: safe | dev | auto", _mode, usage="/mode [name]"),
    Command("undo", "Revert to the last checkpoint", _undo, usage="/undo [yes]"),
    Command("diff", "Changes since the last checkpoint", _diff),
    Command("memory", "Show, add or forget facts", _memory, usage="/memory [add|forget]"),
    Command("tools", "Tools by group, and what is withheld", _tools),
    Command("skills", "Skills, and what a task matches", _skills, usage="/skills [task]"),
    Command("compact", "Summarise history now", _compact),
    Command("sessions", "Recent sessions", _sessions),
    Command("context", "Where the context window is going", _context),
):
    COMMANDS.add(_command)


async def dispatch(app: RampApp, name: str, rest: str) -> bool:
    """Run a command. Returns False if there is no such command."""
    command = COMMANDS.find(name)
    if command is None:
        near = COMMANDS.matching(name)
        suggestion = f" Did you mean /{near[0].name}?" if near else ""
        app.transcript.write(f"[yellow]unknown command /{name}[/]{suggestion} [dim]/help[/]")
        return False

    await command.handler(app, rest)
    return True
