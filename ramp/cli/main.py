"""The ``ramp`` command (ARCH.md entry points)."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.table import Table

from ramp import __version__
from ramp.cli.headless import (
    HeadlessRenderer,
    make_confirm_handler,
    make_escalation_handler,
)
from ramp.cli.runtime import Runtime
from ramp.config.loader import default_home, global_config_path, load_config
from ramp.config.profile import list_profiles
from ramp.provider.discovery import AutoDiscovery, normalise_address
from ramp.util.log import configure_logging

app = typer.Typer(
    name="ramp",
    help="Local-first, LLM-driven CLI IDE and coding agent.",
    no_args_is_help=False,
    add_completion=False,
)
console = Console()


def _run(coro):  # type: ignore[no-untyped-def]
    try:
        return asyncio.run(coro)
    except KeyboardInterrupt:
        console.print("\n[dim]interrupted[/]")
        raise typer.Exit(130) from None


@app.callback(invoke_without_command=True)
def main(
    ctx: typer.Context,
    version: Annotated[bool, typer.Option("--version", help="Show the version")] = False,
) -> None:
    if version:
        console.print(f"ramp {__version__}")
        raise typer.Exit
    if ctx.invoked_subcommand is None:
        console.print(ctx.get_help())


@app.command()
def run(
    prompt: Annotated[list[str] | None, typer.Argument(help="The task")] = None,
    model: Annotated[str | None, typer.Option("--model", "-m", help="provider/model")] = None,
    session: Annotated[str | None, typer.Option("--session", "-s", help="Resume a session")] = None,
    workdir: Annotated[Path | None, typer.Option("--dir", "-C")] = None,
    profile: Annotated[str | None, typer.Option("--profile", "-p")] = None,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Auto-approve every action")] = False,
    quiet: Annotated[bool, typer.Option("--quiet", "-q", help="Only print the final answer")] = False,
    reasoning: Annotated[bool, typer.Option("--reasoning", help="Show the model's thinking")] = False,
) -> None:
    """Run the agent on a task, headless.

    With no prompt, reads one from stdin -- so `echo 'fix the tests' | ramp run` works.
    """
    text = " ".join(prompt) if prompt else (sys.stdin.read().strip() if not sys.stdin.isatty() else "")
    if not text:
        console.print("[red]no prompt given[/]")
        raise typer.Exit(2)

    _run(_run_agent(text, model, session, workdir, profile, yes, quiet, reasoning))


async def _run_agent(
    prompt: str,
    model: str | None,
    session_id: str | None,
    workdir: Path | None,
    profile: str | None,
    assume_yes: bool,
    quiet: bool,
    reasoning: bool,
) -> None:
    runtime = await Runtime.create(workdir=workdir, profile=profile)
    # Wired unconditionally: an unwired prompt handler is what made the previous
    # implementation's terminal tool permanently unreachable.
    runtime.set_confirm_handler(make_confirm_handler(console, assume_yes=assume_yes))
    runtime.set_escalation_handler(make_escalation_handler(console))

    try:
        session, actor, _ = await runtime.start_session(session_id, model)
        if not quiet:
            console.print(f"[dim]session {session.id} · {runtime.workdir}[/]")

        renderer = HeadlessRenderer(console=console, show_reasoning=reasoning, quiet=quiet)
        await renderer.run(actor, prompt)
        await actor.stop()
    finally:
        await runtime.aclose()


@app.command()
def discover(
    address: Annotated[str, typer.Argument(help="host:port of an OpenAI-compatible server")],
    refresh: Annotated[bool, typer.Option("--refresh", help="Ignore the cache")] = False,
) -> None:
    """Probe an endpoint and list the models it serves."""
    _run(_discover(address, refresh))


async def _discover(address: str, refresh: bool) -> None:
    configure_logging()
    discovery = AutoDiscovery(default_home() / "cache")
    try:
        result = await discovery.discover(normalise_address(address), force=refresh)
    finally:
        await discovery.aclose()

    if not result.healthy:
        console.print(f"[red]✗[/] {result.address} — {result.error}")
        raise typer.Exit(1)

    console.print(
        f"[green]✓[/] {result.address}"
        + (f" ({result.server})" if result.server else "")
        + (f" · {result.latency_ms:.0f}ms" if result.latency_ms else "")
    )

    table = Table(show_header=True, header_style="bold", box=None, pad_edge=False)
    table.add_column("model")
    table.add_column("context", justify="right")
    for info in result.models:
        table.add_row(
            info.id, f"{info.context_window:,}" if info.context_window else "[dim]?[/]"
        )
    console.print(table)
    console.print(
        f"\n[dim]add to config:  providers: [{{name: local, url: {result.address}}}][/]"
    )


@app.command()
def scan(
    hosts: Annotated[list[str] | None, typer.Option("--host", help="Hosts to probe")] = None,
) -> None:
    """Scan the usual local LLM ports for OpenAI-compatible servers."""
    _run(_scan(hosts))


async def _scan(hosts: list[str] | None) -> None:
    configure_logging()
    config = load_config()
    discovery = AutoDiscovery(default_home() / "cache", config.discovery)
    targets = hosts or config.discovery.scan_hosts

    console.print(
        f"[dim]scanning {', '.join(targets)} "
        f"on ports {', '.join(str(p) for p in config.discovery.scan_ports)}…[/]"
    )
    try:
        found = await discovery.scan(hosts=targets)
    finally:
        await discovery.aclose()

    if not found:
        console.print("[yellow]nothing found.[/] Is a server running?")
        raise typer.Exit(1)

    for result in found:
        console.print(f"[green]✓[/] {result.address} — {len(result.models)} model(s)")
        for info in result.models[:5]:
            window = f" ({info.context_window:,} ctx)" if info.context_window else ""
            console.print(f"    {info.id}{window}")


@app.command(name="models")
def models_command() -> None:
    """List the models available from every configured provider."""
    _run(_models())


async def _models() -> None:
    runtime = await Runtime.create()
    try:
        results = await runtime.providers.discover_all()
        if not results:
            console.print("[yellow]no providers configured.[/] Run `ramp discover <host:port>`.")
            raise typer.Exit(1)

        default = runtime.config.model.default
        for name, result in results.items():
            if not result.healthy:
                console.print(f"[red]✗ {name}[/] — {result.error}")
                continue
            console.print(f"[green]✓ {name}[/] [dim]{result.address}[/]")
            for info in result.models:
                ref = f"{name}/{info.short_name}"
                marker = " [green]← default[/]" if default in (ref, f"{name}/{info.id}") else ""
                window = f"[dim]{info.context_window:,} ctx[/]" if info.context_window else ""
                console.print(f"    {ref}  {window}{marker}")
    finally:
        await runtime.aclose()


@app.command(name="sessions")
def sessions_command(
    limit: Annotated[int, typer.Option("--limit", "-n")] = 20,
    search: Annotated[str | None, typer.Option("--search", help="Full-text search")] = None,
) -> None:
    """List or search previous sessions."""
    _run(_sessions(limit, search))


async def _sessions(limit: int, search: str | None) -> None:
    runtime = await Runtime.create()
    try:
        if search:
            hits = await runtime.store.search(search, limit=limit)
            if not hits:
                console.print(f"[yellow]nothing matching {search!r}[/]")
                return
            for hit in hits:
                when = hit.created_at.strftime("%Y-%m-%d %H:%M")
                console.print(f"[dim]{when}[/] {hit.session_id[:8]}  {hit.snippet}")
            return

        sessions = await runtime.store.list_sessions(limit=limit, profile=runtime.config.profile)
        if not sessions:
            console.print("[dim]no sessions yet[/]")
            return

        table = Table(show_header=True, header_style="bold", box=None)
        table.add_column("id")
        table.add_column("updated")
        table.add_column("messages", justify="right")
        table.add_column("title")
        for item in sessions:
            count = await runtime.store.count_messages(item.id)
            table.add_row(
                item.id[:8],
                item.updated_at.strftime("%m-%d %H:%M"),
                str(count),
                item.title or "[dim]—[/]",
            )
        console.print(table)
    finally:
        await runtime.aclose()


@app.command(name="config")
def config_command(
    show_path: Annotated[bool, typer.Option("--path", help="Print the config file path")] = False,
) -> None:
    """Show the effective configuration."""
    import yaml

    if show_path:
        console.print(str(global_config_path()))
        return

    config = load_config()
    console.print(f"[dim]profile: {config.profile}[/]")
    console.print(
        yaml.safe_dump(config.model_dump(mode="json", exclude_none=True), sort_keys=False)
    )


@app.command(name="profiles")
def profiles_command() -> None:
    """List the profiles that exist."""
    names = list_profiles()
    if not names:
        console.print("[dim]no profiles yet[/]")
        return
    active = load_config().profile
    for name in names:
        console.print(f"{'[green]●[/]' if name == active else ' '} {name}")


@app.command()
def tools() -> None:
    """List the tools available to the agent."""
    _run(_tools())


async def _tools() -> None:
    runtime = await Runtime.create()
    try:
        table = Table(show_header=True, header_style="bold", box=None)
        table.add_column("tool")
        table.add_column("set")
        table.add_column("permission")
        table.add_column("description")
        for tool in runtime.registry.available():
            table.add_row(
                tool.name,
                tool.toolset,
                tool.permission_action or "[dim]none[/]",
                tool.description.split(".")[0][:60],
            )
        console.print(table)
    finally:
        await runtime.aclose()


if __name__ == "__main__":
    app()
