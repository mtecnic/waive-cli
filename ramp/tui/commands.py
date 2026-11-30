"""Slash commands for the TUI.

Before these, the TUI was a strictly worse client than the CLI: three keybindings and
no way to switch model, undo, compact, or see what the agent remembers without quitting
and running a different command. Everything reachable from the shell should be
reachable from the session you are already in.

Commands are data, not methods, so ``/help`` is generated from the same table that
dispatches -- a command cannot exist without being documented.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from ramp.permission.findings import Finding, FindingKind
from ramp.tui.markup import safe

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
        """Register a command, refusing a name or alias that is already taken.

        An unconditional append let `/search` be registered twice: `/help` listed it
        twice, and tab-completing `/sea` found two matches, so it fell to the
        common-prefix branch and stopped adding the trailing space. Nothing failed
        loudly, and three tests missed it because they all build a set of names first.
        """
        for name in command.names:
            if self.find(name) is not None:
                raise ValueError(f"{name!r} is already a command")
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
        f"  [bold $ramp-accent]{(c.usage or '/' + c.name):<22}[/] [$ramp-faint]{c.summary}[/]"
        for c in sorted(COMMANDS.commands, key=lambda c: c.name)
    ]
    lines.append("")
    # Generated from the binding list rather than typed out, so a new binding cannot
    # ship undiscoverable -- the previous hand-written line had already drifted and was
    # missing three of the seven keys.
    keys = " · ".join(f"{b.key} {b.description.lower()}" for b in app.key_bindings)
    lines.append(f"  [$ramp-faint]{keys}[/]")
    await app.write("\n".join(lines))


def _active_ref(app: RampApp) -> str | None:
    """The ref this session is actually running on.

    `app.model_ref` is the session override `/model` sets; below it sits the route head,
    **not** `model.default`. Reading that key here marked as active a ref appearing in no
    live chain -- it is inert the moment `roles:` names main, and on a real config it
    named a model the box had stopped serving weeks earlier.
    """
    return app.model_ref or app.runtime.config.model.primary("main")


async def _model(app: RampApp, rest: str) -> None:
    """One command for everything about which model runs what.

    Bare `/model` used to print a list and make you retype a ref out of it -- the one
    form most people try first was the only one that could not act on what it had just
    shown. It now opens the manager; the argument forms stay as shortcuts.
    """
    if not rest:
        await _manage_models(app)
        return

    if _looks_like_address(rest):
        await _model_from_address(app, rest)
        return

    _use_model(app, rest)
    # "this session only" was said by the address branch and not this one, so switching
    # by ref looked permanent: it reports success, survives the rest of the session, and
    # is gone after a restart with nothing having warned you.
    await app.write(
        f"[$ramp-success]model set to {rest}[/] "
        f"[$ramp-faint](next turn, this session only — /keep saves it)[/]"
    )
    app.refresh_status()


async def _manage_models(app: RampApp) -> None:
    """Show the manager, apply what was chosen, and show it again if anything changed.

    A loop rather than one pass, because assigning a role or dropping a provider changes
    what the list should say -- and closing the screen to report that would make every
    change cost a reopen. `esc` is the only way out.
    """
    from ramp.config.loader import global_config_path
    from ramp.config.schema import ProviderConfig
    from ramp.config.write import ConfigWriteError, merge_list
    from ramp.provider.admin import assign_role, drop_provider, rows

    refresh = False
    while True:
        results = await app.runtime.providers.discover_all(force=refresh)
        refresh = False
        listing = rows(app.runtime.config, results)
        if not listing:
            await app.write(
                "[$ramp-warning]no providers configured.[/] "
                "[$ramp-faint]Run `waive setup`, or /model <host> to borrow one[/]"
            )
            return

        chosen = await app._manage_models(listing, _active_ref(app) or "")
        if chosen is None:
            return

        if chosen.action == "use":
            _use_model(app, chosen.ref)
            await app.write(
                f"[$ramp-success]model set to {chosen.ref}[/] "
                f"[$ramp-faint](next turn, this session only — m/b/k saves it)[/]"
            )
            app.refresh_status()
            return

        if chosen.action == "rescan":
            refresh = True
            continue

        if chosen.action == "scan":
            # The address has to be typed, and there is no text-input dialog here. Filling
            # the prompt is honest about that: the user finishes the line they would have
            # typed anyway, and `/model <host>` already does the borrowing.
            app.prompt.text = "/model "
            app.prompt.focus()
            await app.write("[$ramp-faint]type a host after /model to scan it[/]")
            return

        try:
            if chosen.action == "assign":
                # A provider borrowed by `/model <host>` lives in this process only --
                # `adopt` writes no config on purpose, so someone else's box cannot
                # quietly become the machine's default. Saving a role onto one therefore
                # has to write the endpoint too, or the ref names a provider the file has
                # never heard of and resolves to nothing on the next start. This is what
                # `/keep` did before the manager absorbed it.
                borrowed = app.adopted.get(chosen.provider)
                if borrowed is not None and not any(
                    p.name == chosen.provider for p in app.runtime.config.providers
                ):
                    merge_list(
                        global_config_path(),
                        "providers",
                        [{"name": chosen.provider, "url": borrowed}],
                    )
                    app.runtime.config.providers.append(
                        ProviderConfig(name=chosen.provider, url=borrowed)
                    )
                    app.adopted.pop(chosen.provider, None)
                    await app.write(
                        f"[$ramp-faint]provider {chosen.provider} written too — {borrowed}[/]"
                    )
                assign_role(
                    global_config_path(), app.runtime.config, chosen.role, chosen.ref
                )
                await app.write(
                    f"[$ramp-success]{chosen.role} now runs {chosen.ref}[/] "
                    f"[$ramp-faint](saved)[/]"
                )
                if chosen.role == "main":
                    _use_model(app, chosen.ref)
                if app.loop is not None:
                    app.loop.compaction = app.runtime._build_compaction()
                app.refresh_status()
            elif chosen.action == "drop":
                from ramp.tui.dialogs import Choice

                answer = await app._choose(
                    f"Remove provider {chosen.provider} from the config?",
                    (
                        Choice("r", "Remove it", "remove", variant="error"),
                        Choice("k", "Keep it", "keep", variant="primary"),
                    ),
                    detail="The file is edited in place. There is no undo.",
                    escape_value="keep",
                )
                if answer != "remove":
                    continue
                outcome = drop_provider(
                    global_config_path(), app.runtime.config, chosen.provider
                )
                if not outcome.removed:
                    await app.write(f"[$ramp-warning]{safe(chosen.provider)} was not in the config[/]")
                    continue
                await app.write(
                    f"[$ramp-success]removed {chosen.provider}[/] "
                    f"[$ramp-faint]{len(outcome.changed)} role(s) updated[/]"
                )
                for role in outcome.emptied:
                    await app.write(
                        f"[$ramp-warning]{role} has no models left[/] "
                        f"[$ramp-faint]— `waive setup`[/]"
                    )
                app.runtime.providers.remove(chosen.provider)
                refresh = True
        except ConfigWriteError as exc:
            await app.write(f"[$ramp-error]could not write config:[/] {safe(str(exc))}")
            return


def _looks_like_address(text: str) -> bool:
    """Whether `rest` names a host rather than a `provider/model` reference.

    A ref always contains a slash -- `resolve_model_ref` splits on the first one and
    rejects anything without it -- so the slash is the whole test. `192.0.2.42` and
    `192.0.2.42:8001` and `workstation.lan` are addresses; `lan/Qwen3.8` is not.
    """
    return "/" not in text.strip()


def _use_model(app: RampApp, ref: str) -> None:
    """Point this session at ``ref`` from the next turn.

    Both places, and that is the point. Setting only `app.model_ref` updated the status
    bar while the loop kept sampling the old model -- the loop is built once at mount,
    not rebuilt per prompt as the comment here used to claim, so the switch looked like
    it had worked and had not.
    """
    app.model_ref = ref
    # Not mid-turn: swapping the model underneath a response already streaming would
    # finish someone else's sentence.
    if app.loop is not None:
        app.loop.model_ref = ref


async def _model_from_address(app: RampApp, address: str) -> None:
    """Scan one address, offer what it serves, and borrow the chosen model."""
    from ramp.provider.assign import name_for
    from ramp.provider.discovery import normalise_address

    host, _, port = address.strip().partition(":")
    ports = [int(port)] if port.isdigit() else None
    where = f"{host}:{port}" if ports else host
    await app.write(f"[$ramp-faint]scanning {safe(where)}…[/]")

    try:
        found = await app.runtime.providers.probe_host(host, ports)
    except OSError as exc:
        await app.write(f"[$ramp-error]could not reach {safe(host)}:[/] {safe(str(exc))}")
        return

    choices: list[tuple[str, str, str]] = []
    configured = {p.name: p.url for p in app.runtime.config.providers}
    for result in found:
        name = name_for(result.address, configured)
        for info in result.models:
            choices.append((f"{name}/{info.short_name}", name, result.address))

    if not choices:
        scanned = ports or app.runtime.config.discovery.scan_ports
        await app.write(
            f"[$ramp-warning]nothing serving models at {host}[/] "
            f"[$ramp-faint](tried {len(scanned)} port(s))[/]"
        )
        return

    refs = tuple(ref for ref, _, _ in choices)
    picked = refs[0] if len(refs) == 1 else await app._pick_model(
        "main", refs, current=refs[0], detail=f"found on {host}"
    )
    if not picked:
        await app.write("[$ramp-faint]cancelled[/]")
        return

    name, url = next((n, u) for ref, n, u in choices if ref == picked)
    normalised = normalise_address(url)
    app.runtime.providers.adopt(name, normalised)
    # Remembered because `adopt` deliberately writes no config, so the provider exists
    # for this process only. `/keep` has to write the provider entry too, or it would
    # save a role ref naming a provider that will not exist after a restart.
    app.adopted[name] = normalised
    _use_model(app, picked)
    await app.write_block([
        f"[$ramp-success]borrowed {picked}[/] [$ramp-faint](next turn)[/]",
        f"  [$ramp-faint]{url} — this session only; /keep saves it, restart forgets it[/]",
    ])
    app.refresh_status()
async def _think(app: RampApp, rest: str) -> None:
    """Show or change how the model thinks, for the rest of this session.

    Two dials, because they are two different things. `off|low|hybrid|high` is how
    *often* thinking happens; `effort default|low|medium|high` is how *hard* it thinks
    when it does. Measured on Qwen3.8-27B: effort `low` removes about three quarters of
    the reasoning, so the second dial is the one that changes what a long run costs.

    Applied to the running loop as well as the runtime config -- setting only the latter
    updates a display and leaves the model alone, which is how `/model` looked like it
    worked for as long as it did not.
    """
    from ramp.agent.reasoning import Effort, Reasoning

    model = app.runtime.config.model
    words = rest.split()

    if not words:
        await app.write_block([
            f"  frequency  [$ramp-accent]{model.reasoning}[/]"
            "   [$ramp-faint]off | low | hybrid | high — how often it thinks[/]",
            f"  effort     [$ramp-accent]{model.effort_for('main')}[/]"
            "   [$ramp-faint]default | low | medium | high — how hard[/]",
            f"  subagents  [$ramp-accent]{model.effort_for('subagent')}[/]"
            "   [$ramp-faint]effort for delegated work — `/effort subagent <level>`[/]",
            f"  ceiling    [$ramp-accent]{model.max_response_tokens:,}[/]"
            " tokens [$ramp-faint]per response, reasoning included[/]",
            "  [$ramp-faint]/reasoning <frequency>  |  /reasoning effort <level>[/]",
        ])
        return

    if words[0] == "effort":
        # `effort subagent low` scopes the dial to delegated work. Subagent loops
        # are constructed fresh per delegation and read config at construction, so
        # the change takes effect on the next `delegate` call with no plumbing.
        role = None
        levels = words[1:]
        if levels and levels[0] in ("main", "subagent", "mechanical"):
            role = levels[0]
            levels = levels[1:]
        wanted = levels[0] if levels else ""
        try:
            effort = Effort(wanted)
        except ValueError:
            await app.write(
                f"[$ramp-warning]unknown effort {wanted!r}[/] "
                "[$ramp-faint]default | low | medium | high — optionally scoped: "
                "`effort subagent low`[/]"
            )
            return
        if role is not None and role != "main":
            model.role_effort[role] = effort.value
            await app.write(
                f"[$ramp-success]{role} effort set to {effort.value}[/] "
                "[$ramp-faint](next delegation)[/]"
            )
            return
        model.reasoning_effort = effort.value
        # An explicit main entry would win over the flat key and make this dial
        # look dead; the user speaking now is the precedence.
        model.role_effort.pop("main", None)
        if app.loop is not None:
            app.loop.effort = effort
        await app.write(
            f"[$ramp-success]effort set to {effort.value}[/] [$ramp-faint](next turn)[/]"
        )
        return

    try:
        mode = Reasoning(words[0])
    except ValueError:
        await app.write(
            f"[$ramp-warning]unknown mode {words[0]!r}[/] "
            "[$ramp-faint]off | low | hybrid | high, or `effort <level>`[/]"
        )
        return
    model.reasoning = mode.value
    if app.loop is not None:
        app.loop.reasoning = mode
    await app.write(
        f"[$ramp-success]thinking set to {mode.value}[/] [$ramp-faint](next turn)[/]"
    )


async def _effort(app: RampApp, rest: str) -> None:
    """`/think effort …` without the ceremony -- this is the dial worth reaching for.

    Measured on Qwen3.8-27B at temperature 0: `low` produces 3,433 characters of
    reasoning against a 9,425-character baseline. Over a long run that is most of the
    wall time, since reasoning is decoded and then discarded -- `Message.to_openai` never
    sends it back.
    """
    await _think(app, f"effort {rest}".strip() if rest else "")


def steps_to_blocks(total: int, block: int) -> tuple[int, int]:
    """A total step budget as `(max_iterations, max_extensions)`.

    The loop grants steps in blocks -- each block boundary is where an extension is
    decided and announced -- so a total becomes blocks of the current size, rounded up.
    A total no bigger than one block becomes a single, shorter block.
    """
    if total <= block:
        return total, 0
    return block, -(-total // block) - 1


async def _steps(app: RampApp, rest: str) -> None:
    """Show or change how many steps one turn may take, live.

    The limit lived only in `agent.max_iterations` and `agent.max_extensions`, read once
    at startup: raising it meant editing YAML, restarting, and working out that 1,000
    steps is "19 extensions" of 50. Here it is a total. It applies to the running
    session at once -- `_may_extend` reads the loop's value at every block boundary, so
    even the turn in flight gets the new ceiling -- and to new sessions after `/clear`;
    `save` also writes it to the user's config, comments intact.
    """
    from ramp.config.loader import global_config_path
    from ramp.config.write import ConfigWriteError, set_scalar

    agent = app.runtime.config.agent
    loop = app.loop
    block = loop.max_iterations if loop is not None else agent.max_iterations
    extensions = loop.max_extensions if loop is not None else agent.max_extensions
    words = rest.split()

    if not words:
        total = block * (1 + extensions)
        progress = (
            f" [$ramp-faint]· this turn is on step {app.turn_iteration:,}[/]"
            if getattr(app, "_busy", False) and app.turn_iteration
            else ""
        )
        await app.write(
            f"up to [$ramp-accent]{total:,}[/] steps per turn "
            f"[$ramp-faint]({block} x {1 + extensions} blocks)[/]{progress}\n"
            "[$ramp-faint]/steps <n> changes it for this session; /steps <n> save keeps it[/]"
        )
        return

    save = words[1:] == ["save"]
    if not words[0].isdigit() or int(words[0]) < 1 or (len(words) > 1 and not save):
        # `safe`: the usage's own brackets are markup syntax, and unescaped they rendered
        # as "usage: /steps ]".
        await app.write(f"[$ramp-error]usage: {safe('/steps [<n> [save]]')} -- n is a whole number of steps[/]")
        return

    wanted = int(words[0])
    new_block, new_extensions = steps_to_blocks(wanted, block)
    total = new_block * (1 + new_extensions)
    for target in (agent, loop):
        if target is not None:
            target.max_iterations = new_block
            target.max_extensions = new_extensions

    note = "" if total == wanted else f" [$ramp-faint](rounded up to whole blocks of {new_block})[/]"
    if getattr(app, "_busy", False) and app.turn_iteration >= total:
        note += f" [$ramp-faint]· this turn is already on step {app.turn_iteration:,}, so it stops at the next block[/]"
    await app.write(f"[$ramp-success]up to {total:,} steps per turn[/]{note}")

    if save:
        try:
            path = global_config_path()
            set_scalar(path, "agent", "max_iterations", new_block)
            set_scalar(path, "agent", "max_extensions", new_extensions)
        except ConfigWriteError as exc:
            await app.write(f"[$ramp-error]not saved: {safe(str(exc))}[/]")
            return
        await app.write(f"[$ramp-faint]saved to {safe(str(path))}[/]")


async def _plan(app: RampApp, rest: str) -> None:
    """Toggle plan mode -- through `set_mode`, never by setting the flag.

    This used to assign `app.runtime.plan_mode` directly, which is the exact bug
    `Runtime.set_plan_mode`'s docstring documents: the flag alone changes the badge and
    nothing else, because `read_only` was baked into the ToolContext at loop build. So
    `/plan` withheld nothing while shift+tab -- which goes through `set_mode` -- did.
    Two entry points, one of them decorative.
    """
    from ramp.tui import modes

    word = rest.strip().lower()
    if word == "done":
        # Retire the approved plan explicitly: note stops riding, list cleared.
        if app.loop is not None and app.loop.active_plan is not None:
            plan_id, app.loop.active_plan_id = app.loop.active_plan_id, 0
            app.loop.active_plan = None
            if app.loop.tool_context.todos is not None:
                app.loop.tool_context.todos.items = []
            if plan_id:
                await app.runtime.store.set_plan_status(plan_id, "done")
            if app.actor is not None:
                await app.runtime.store.save_todos(app.actor.session_id, [])
            app.refresh_todos()
            await app.write("[$ramp-success]plan retired[/] [$ramp-faint]- note and task list cleared[/]")
        else:
            await app.write("[$ramp-faint]no active plan to retire[/]")
        return

    wanted = word not in ("off", "false", "no")
    if wanted:
        await app.set_mode(modes.Mode.PLAN, announce=False)
        await app.write(
            "[$ramp-warning]plan mode ON[/] [$ramp-faint]- investigating only; "
            "propose with exit_plan when the plan is ready[/]"
        )
    else:
        # Land where the user came from, not on a hardcoded NORMAL -- a MANUAL user
        # must not silently gain auto-apply edits by planning.
        landing = modes.current(app.runtime.resume_preset(), False)
        await app.set_mode(landing, announce=False)
        await app.write(
            f"[$ramp-success]plan mode OFF[/] [$ramp-faint]- back to {landing.name}[/]"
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
        lines.append("  [$ramp-faint]shift+tab cycles · /mode <name> sets directly[/]")
        if rest:
            lines.insert(0, f"  [$ramp-warning]unknown mode {rest!r}[/]")
        await app.write("\n".join(lines))
        return

    await app.set_mode(wanted)


async def _undo(app: RampApp, rest: str) -> None:
    from ramp.agent.checkpoint import CheckpointError
    from ramp.cli.undo import preview, restore

    record = await app.runtime.store.latest_checkpoint()
    if record is None:
        await app.write("[$ramp-faint]no checkpoints — Waive has not edited anything[/]")
        return

    result = await preview(app.runtime.store, record, app.runtime.workdir)
    if result.is_empty:
        await app.write("[$ramp-faint]nothing has changed since the last checkpoint[/]")
        return

    if rest.lower() not in ("yes", "y", "force"):
        lines = [f"[bold]checkpoint {record.id}[/] [$ramp-faint]{record.prompt[:60]}[/]"]
        lines += [f"  [$ramp-warning]M[/] {name}" for name in result.modified]
        lines += [
            f"  [$ramp-success]+[/] {name} [$ramp-faint](left in place)[/]"
            for name in result.created
        ]
        lines.append("  [$ramp-faint]/undo yes to apply[/]")
        await app.write_block(lines)
        return

    try:
        restored = await restore(app.runtime.store, record, app.runtime.workdir)
    except CheckpointError as exc:
        await app.write(f"[$ramp-error]{safe(str(exc))}[/]")
        return
    await app.write(f"[$ramp-success]✓ reverted {len(restored)} file(s)[/]")


async def _diff(app: RampApp, rest: str) -> None:
    record = await app.runtime.store.latest_checkpoint()
    if record is None:
        await app.write("[$ramp-faint]no checkpoint to diff against[/]")
        return

    from ramp.cli.undo import preview

    result = await preview(app.runtime.store, record, app.runtime.workdir)
    if not result.diff.strip():
        await app.write("[$ramp-faint]no changes since the last checkpoint[/]")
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
        await app.write(f"[$ramp-success]✓ remembered:[/] {safe(value)}")
        return
    if action == "forget" and value:
        removed = app.runtime.memory.remove("project", value)
        await app.write(
            "[$ramp-success]✓ removed[/]" if removed else "[$ramp-warning]nothing matched[/]"
        )
        return

    scopes = app.runtime.memory.scopes()
    if not scopes:
        await app.write("[$ramp-faint]nothing remembered · /memory add <fact>[/]")
        return
    lines = []
    for scope in scopes:
        content = app.runtime.memory.read(scope)
        if content:
            lines.append(f"[bold]{scope}[/]")
            lines += [f"  {line}" for line in content.splitlines()]
    await app.write_block(lines)


async def _tools(app: RampApp, rest: str) -> None:
    from ramp.tool.packs import describe

    lines = [
        f"[bold]{toolset}[/] [$ramp-faint]{', '.join(names)}[/]"
        for toolset, names in describe(app.runtime.registry).items()
    ]

    available = {t.name for t in app.runtime.registry.available(app.current_context())}
    hidden = {t.name for t in app.runtime.registry.all_tools} - available
    if hidden:
        lines.append(f"[$ramp-faint]withheld right now: {', '.join(sorted(hidden))}[/]")
    await app.write_block(lines)


async def _skills(app: RampApp, rest: str) -> None:
    """List skills, optionally filtered.

    A filter, not a prediction. This used to show which skills *would* be auto-selected
    for a task; nothing is auto-selected any more -- the model reads the index and asks
    for what it wants.
    """
    found = app.runtime.skills.matching(rest)
    if not found:
        if rest:
            await app.write(f"[$ramp-faint]no skill matching {rest!r}[/]")
        else:
            await app.write(f"[$ramp-faint]no skills in {safe(str(app.runtime.paths.skills_dir))}[/]")
        return

    # Columns here rather than in the session banner. The layout is genuinely good --
    # it is the one thing the mockup got most right -- but it costs rows: forty skills
    # in five columns is eight lines, and at 80 columns it is twenty. That is a fine
    # price when you asked to see the list, and a bad one on every session start.
    await app.write_block(_skill_columns(found, app.size.width - 4))


def _skill_columns(skills: Sequence[object], width: int) -> list[str]:
    """Skill names in as many columns as the terminal will take."""
    names = [str(getattr(s, "name", s)) for s in skills]
    cell = max(len(n) for n in names) + 3
    columns = max(1, min(len(names), width // cell))
    rows = -(-len(names) // columns)

    lines = []
    for row in range(rows):
        # Down each column, then across -- alphabetical order stays readable that way.
        entries = [names[row + c * rows] for c in range(columns) if row + c * rows < len(names)]
        # No per-row glyph: the same mark repeated thirty times is decoration, and the
        # alignment already does the grouping work a mark would.
        lines.append("  " + "".join(f"{n:<{cell}}" for n in entries).rstrip())
    return lines


async def _compact(app: RampApp, rest: str) -> None:
    """Compact now rather than waiting for the threshold."""
    from ramp.agent.compaction import summary_message

    if app.loop is None or app.loop.compaction is None:
        await app.write("[$ramp-faint]compaction is not configured[/]")
        return

    messages = await app.runtime.store.get_messages(app.session_id or "")
    await app.write("[$ramp-faint]summarising…[/]")

    outcome = await app.loop.compaction.compact(messages)
    if not outcome.performed:
        await app.write(f"[$ramp-warning]{safe(outcome.reason)}[/]")
        return

    await app.runtime.store.add_message(
        app.session_id or "",
        summary_message(
            outcome.summary, app.loop.tool_context.scratch_dir if app.loop is not None else None
        ),
    )
    await app.runtime.store.hide_messages(outcome.hidden_ids)
    await app.write(
        f"[$ramp-success]✓ compacted[/] [$ramp-faint]{outcome.messages_before} → "
        f"{outcome.messages_after} messages[/]"
    )


async def _search(app: RampApp, rest: str) -> None:
    """Find things said in earlier sessions.

    Searches every project by default -- the store spans a lot of directories, most of
    them throwaway, and "how did I solve this before" rarely respects a workdir.
    """
    from ramp.tui.markup import highlight
    from ramp.tui.theme import styled

    tokens = rest.split()
    here = any(t in ("--here", "-h") for t in tokens)
    query = " ".join(t for t in tokens if t not in ("--here", "-h")).strip()

    if not query:
        await app.write(styled("faint", "/search [--here] <words>"))
        return

    hits = await app.runtime.store.search(
        query, limit=10, session_id=app.session_id if here else None
    )
    if not hits:
        where = "this session" if here else "any session"
        await app.write(styled("faint", f"nothing matching {query!r} in {where}"))
        return

    lines = []
    for hit in hits:
        # Titles are model-generated and snippets carry FTS's own brackets; neither is
        # safe to interpolate raw.
        title = safe(hit.session_title or hit.session_id[:8])
        when = styled("faint", f"{hit.created_at:%m-%d %H:%M}")
        lines.append(f"  {when}  {styled('muted', title)}  {highlight(hit.snippet)}")

    if not here:
        lines.append(styled("faint", "   /search --here stays in this conversation"))
    await app.write_block(lines)


async def _archive(app: RampApp, rest: str) -> None:
    """Show or change what is being mirrored to the archive repo.

    Toggling writes the global config, so it survives the session -- a switch that only
    lasted until you quit would be worse than no switch.
    """
    from ramp.archive.repo import mask_remote
    from ramp.config.loader import global_config_path
    from ramp.config.write import ConfigWriteError, set_scalar
    from ramp.tui.theme import styled

    config = app.runtime.config.archive
    action = rest.strip().lower()

    if action in ("on", "off", "simple", "advanced"):
        key, value = (
            ("enabled", action == "on") if action in ("on", "off") else ("detail", action)
        )
        try:
            set_scalar(global_config_path(), "archive", key, value)
        except ConfigWriteError as exc:
            await app.write(str(exc), "error")
            return
        setattr(config, key, value)
        await app.write(f"archive {action}")
        return

    if action:
        await app.write(styled("faint", "/archive [on|off|simple|advanced]"))
        return

    pending = await app.runtime.store.pending_archive_count(app.runtime.config.profile)
    await app.write_block(
        [
            f"  archiving   {'on' if config.enabled else 'off'}",
            f"  detail      {config.detail}",
            f"  path        {safe(str(config.path))}",
            f"  remote      {safe(mask_remote(config.remote) or '(local only)')}",
            f"  pending     {pending} message{'' if pending == 1 else 's'}",
        ]
    )


async def _init(app: RampApp, rest: str) -> None:
    """Draft a project instruction file, then write it on `/init write`.

    The draft is an ordinary turn -- the agent investigates with the tools it already
    has. Only the writing is ramp's, so "review it first" is a real gate rather than a
    line in a prompt the model may skip.
    """
    from ramp.context import init_prompt
    from ramp.tui.theme import styled
    from ramp.util.fs import atomic_write_bytes

    root = app.runtime.workdir
    path, existing = init_prompt.target(root)

    if rest.strip().lower() in ("write", "save"):
        draft = await _last_draft(app)
        if not draft:
            await app.write("nothing drafted yet — run /init first", "warning")
            return
        try:
            atomic_write_bytes(path, draft.encode("utf-8"))
        except OSError as exc:
            await app.write(safe(f"could not write {path.name}: {exc}"), "error")
            return

        # The prompt is frozen for prompt-cache stability, so a file that appears
        # mid-session is invisible until something rebuilds it. This is the boundary
        # invalidate() was written for; one cache miss is the price of the file
        # counting from the next turn rather than the next session.
        if app.loop is not None:
            app.loop.context_builder.invalidate()

        lines = draft.count("\n")
        await app.write(f"wrote {safe(str(path))} · {lines} lines", "success")
        return

    if app._busy or app.goal_running:
        await app.write("still working — esc to stop first", "warning")
        return

    where = f"updating {existing}" if existing else f"creating {path.name}"
    # on_submit already mounted the "/init" line before dispatching here.
    await app.write(styled("faint", f"{where} — review it, then /init write"))
    if app.actor is not None:
        await app.actor.prompt(init_prompt.build(root, rest))


async def _last_draft(app: RampApp) -> str:
    """The fenced block from the most recent assistant reply."""
    from ramp.context import init_prompt
    from ramp.session.message import Role

    if app.session_id is None:
        return ""
    messages = await app.runtime.store.get_messages(app.session_id)
    for message in reversed(messages):
        if message.role is Role.ASSISTANT and message.content.strip():
            return init_prompt.extract(message.content)
    return ""


async def _clear(app: RampApp, rest: str) -> None:
    """Start a fresh session. The one you were in stays on disk."""
    from ramp.tui.theme import styled

    if await app.restart_session():
        await app.write(
            styled("faint", "new session — /search still finds the last one")
        )


async def _bg(app: RampApp, rest: str) -> None:
    """Move the running command to the background (ctrl+b)."""
    await app.background_commands()


async def _tasks(app: RampApp, rest: str) -> None:
    """The session's background subagents, and a way to stop them."""
    background = app.loop.tool_context.background if app.loop is not None else None
    if background is None:
        await app.write("no background subagents in this session")
        return
    words = rest.split()
    if words and words[0] == "cancel":
        stopped = await background.cancel(background.select(words[1:]))
        unwatched = await background.unwatch(background.select_watches(words[1:]))
        await app.write(f"stopped {stopped} background subagent(s) and {unwatched} watch(es)")
        return
    if not background.tasks and not background.watches:
        await app.write(
            "no background subagents or watches yet — the agent starts them with "
            "delegate(background=true) and process(action='watch')"
        )
        return
    for item in [*background.tasks, *background.watches]:
        await app.write(safe(item.describe()))


async def _sessions(app: RampApp, rest: str) -> None:
    found = await app.runtime.store.list_sessions(limit=10, profile=app.runtime.config.profile)
    if not found:
        await app.write("[$ramp-faint]no sessions[/]")
        return
    lines = []
    for item in found:
        count = await app.runtime.store.count_messages(item.id)
        mark = " [$ramp-accent]← this one[/]" if item.id == app.session_id else ""
        lines.append(
            f"  {item.id[:8]}  [$ramp-faint]{item.updated_at:%m-%d %H:%M}  "
            f"{count} msgs[/]  {item.title or ''}{mark}"
        )
    await app.write_block(lines)


async def _context(app: RampApp, rest: str) -> None:
    """Show where the context window is going."""
    builder = app.loop.context_builder if app.loop else None
    parts = builder.parts if builder else None
    if parts is None:
        await app.write("[$ramp-faint]the prompt has not been built yet[/]")
        return

    lines = [
        f"  {name:<12} [$ramp-faint]{size:,} chars[/]"
        for name, size in sorted(parts.sizes().items(), key=lambda kv: -kv[1])
        if size
    ]
    lines.append(f"  [$ramp-faint]last turn: {app.last_context or 'unknown'}[/]")
    await app.write_block(lines)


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
            "[$ramp-faint]no reasoning recorded — this model may not emit any[/]"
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
        await app.write("[$ramp-faint]no background processes[/]")
        return

    action, _, target = rest.partition(" ")
    target = target.strip()

    if action in ("kill", "log") and target:
        process = terminal.manager.get(target)
        if process is None:
            await app.write(f"[$ramp-warning]no process {target!r}[/]")
            return
        if action == "kill":
            await process.kill()
            await app.write(f"[$ramp-success]killed {safe(target)}[/]")
        else:
            from ramp.tui.widgets import ToolOutput

            await app.mount_widget(ToolOutput(f"log {target}", process.read_log(200)))
        return

    await app.write_block(
        [f"  {safe(process.describe())}" for process in processes]
        + ["  [$ramp-faint]/processes log <id> · /processes kill <id> · ctrl+o for the live view[/]"]
    )


async def _shell(app: RampApp, rest: str) -> None:
    """The shell screen: every command this session ran, and everything still running."""
    tab = "processes" if rest.strip().startswith("p") else "commands"
    app.action_open_shell(tab)


async def _density(app: RampApp, rest: str) -> None:
    """How much room the transcript is given."""
    choices = ("compact", "normal", "airy", "auto")
    wanted = rest.strip().lower()
    if wanted and wanted not in choices:
        await app.write(f"[$ramp-warning]density must be one of {', '.join(choices)}[/]")
        return

    resolved = app.apply_density(wanted or None)
    setting = app.runtime.config.tui.density
    note = f" [$ramp-faint](auto → {resolved})[/]" if setting == "auto" else ""
    await app.write(f"density {setting}{note}")


async def _last(app: RampApp, rest: str) -> None:
    """Reprint the most recent run of tool work in full.

    Folding work into a summary line is only defensible while the detail stays
    reachable. Enter on the line opens it; this is the way back to it once the line
    has scrolled off.
    """
    group = app.last_group
    if group is None or not group.members:
        await app.write("[$ramp-faint]no tool output yet[/]")
        return

    from ramp.tui.widgets import ToolOutput

    await app.mount_widget(
        ToolOutput(f"last: {group.kind}", group.transcript_text)
    )


async def _goal(app: RampApp, rest: str) -> None:
    """Work toward a goal across many turns until it is done or the budget runs out."""
    if not rest.strip():
        await app.write(
            "[$ramp-faint]/goal <what you want done>  ·  /goal --turns 40 --until 'pytest -q' <goal>[/]"
        )
        return
    if app.runtime.plan_mode:
        # Advise, never veto (invariant 16): an investigation goal is legitimate,
        # but a build goal in plan mode burns turns an agent that cannot edit.
        await app.write(
            "[$ramp-warning]plan mode is on[/] [$ramp-faint]— this goal loop can "
            "investigate but cannot change files; approve a plan or /plan off first "
            "if you want it to build[/]"
        )
    if app.goal_running:
        await app.write("[$ramp-warning]a goal loop is already running — esc to stop it[/]")
        return

    if "--metric" in rest.split():
        await app.write(
            "[$ramp-warning]--metric is available from `waive goal` in the shell; "
            "the TUI loop supports --turns and --until[/]"
        )
        return
    goal, turns, until = _parse_goal_args(rest)
    if not goal:
        await app.write("[$ramp-warning]give the goal some text[/]")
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


def _findings_named(kinds: list[str]) -> tuple[Finding, ...] | None:
    """`/approve bash publishes destructive` -> the findings; `all` -> every ask-tier
    kind; an unknown word -> None."""
    if "all" in kinds:
        return tuple(Finding(kind) for kind in FindingKind)
    try:
        return tuple(Finding(FindingKind(kind)) for kind in kinds)
    except ValueError:
        return None


async def _approve(app: RampApp, rest: str) -> None:
    """Show, add or clear the standing approvals for this session."""
    scope = app.runtime.permission.scope
    argument = rest.strip()

    if argument in ("clear", "reset", "--clear"):
        scope.clear()
        await app.write("[$ramp-success]cleared every standing approval[/]")
        return

    if argument:
        action, *kinds = argument.split()
        findings = _findings_named(kinds)
        if findings is None:
            await app.write(
                "[$ramp-error]unknown finding; choose from "
                f"{', '.join(k.value for k in FindingKind)}, or all[/]"
            )
            return
        app.runtime.permission.grant_for_session(action, findings=findings)
        covered = (
            f" with {', '.join(f.kind.value for f in findings)}"
            if findings
            else " -- commands with a risk finding still ask; /approve bash <finding> covers one"
        )
        await app.write(
            f"[$ramp-success]{action}{covered} is approved for the rest of this session[/]"
        )
        return

    granted = scope.granted()
    denied = scope.denied()
    if not granted and not denied:
        await app.write(
            "[$ramp-faint]nothing standing — answer 'a' at a prompt, or /approve <action>[/]"
        )
        return

    lines = []
    for action, resource, kinds_covered in granted:
        label = f"  [$ramp-success]✓[/] {safe(action)}" + (f" {safe(resource)}" if resource else "")
        lines.append(label + (f" [{', '.join(kinds_covered)}]" if kinds_covered else ""))
    for action, resource in denied:
        lines.append(f"  [$ramp-error]✗[/] {safe(action)}" + (f" {safe(resource)}" if resource else ""))
    lines.append("  [$ramp-faint]/approve clear to drop them[/]")
    await app.write("\n".join(lines))


COMMANDS = Registry()
for _command in (
    Command("help", "Show this list", _help, aliases=("?",)),
    Command(
        "model",
        "Scan, choose and assign models — everything in one screen",
        _model,
        usage="/model [ref | host[:port]]",
        aliases=("models",),
    ),
    Command(
        "think",
        "Show or change how the model thinks",
        _think,
        usage="/think [off|low|hybrid|high | effort <level>]",
    ),
    Command(
        "effort",
        "How hard the model thinks when it thinks",
        _effort,
        usage="/effort [default|low|medium|high]",
    ),
    Command("plan", "Toggle plan mode (investigate only)", _plan, usage="/plan [off|done]"),
    Command(
        "steps",
        "How many steps one turn may take",
        _steps,
        usage="/steps [<n> [save]]",
    ),
    Command(
        "mode",
        "How much Waive may do without asking (shift+tab cycles)",
        _mode,
        usage="/mode [name]",
    ),
    Command(
        "approve",
        "Standing approvals for this session",
        _approve,
        usage="/approve [action [finding...]|clear]",
    ),
    Command("undo", "Revert to the last checkpoint", _undo, usage="/undo [yes]"),
    Command("diff", "Changes since the last checkpoint", _diff),
    Command("memory", "Show, add or forget facts", _memory, usage="/memory [add|forget]"),
    Command("tools", "Tools by group, and what is withheld", _tools),
    Command("skills", "Skills, and what a task matches", _skills, usage="/skills [task]"),
    Command("compact", "Summarise history now", _compact),
    Command("clear", "Start a fresh session (ctrl+l)", _clear, aliases=("new",)),
    Command(
        "init",
        "Draft a project instruction file for this repo",
        _init,
        usage="/init [notes] | /init write",
    ),
    Command(
        "tasks",
        "Background subagents and watches, and stopping them",
        _tasks,
        usage="/tasks [cancel <id ...|all>]",
    ),
    Command("bg", "Move the running command to the background (ctrl+b)", _bg),
    Command("sessions", "Recent sessions", _sessions),
    Command(
        "archive",
        "Mirror conversations to a git repo",
        _archive,
        usage="/archive [on|off|simple|advanced]",
    ),
    Command(
        "search",
        "Find things said in earlier sessions",
        _search,
        usage="/search [--here] <words>",
    ),
    Command("context", "Where the context window is going", _context),
    Command(
        "goal",
        "Work toward a goal across many turns",
        _goal,
        usage="/goal [--turns N] [--until CMD] <goal>",
    ),
    Command("reasoning", "The thinking behind the last answer", _reasoning),
    Command("last", "Reprint the last run of tool output in full", _last),
    Command(
        "density",
        "How much room the transcript gets",
        _density,
        usage="/density [compact|normal|airy|auto]",
    ),
    Command(
        "shell",
        "Every command this session ran, and what is still running",
        _shell,
        usage="/shell [commands|processes]",
    ),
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
        await app.write(f"[$ramp-warning]unknown command /{name}[/]{suggestion} [$ramp-faint]/help[/]")
        return False

    await command.handler(app, rest)
    return True
