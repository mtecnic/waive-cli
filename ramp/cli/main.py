"""The ``waive`` command (ARCH.md entry points)."""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import os
import re
import signal
import sys
import threading
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any

import typer
from rich.console import Console
from rich.markup import escape
from rich.prompt import Prompt
from rich.table import Table

from ramp import __version__
from ramp.cli.headless import (
    EventConsumer,
    HeadlessRenderer,
    make_ask_handler,
    make_confirm_handler,
)
from ramp.cli.runtime import DEFAULT_SKILL_PATHS, PACKAGED_SKILLS, Runtime
from ramp.cli.wizard import Wizard
from ramp.config.loader import default_home, global_config_path, load_config
from ramp.config.profile import list_profiles
from ramp.config.schema import LEGACY_KEYS, Config, ProviderConfig
from ramp.config.write import ConfigWriteError, merge_list, set_block
from ramp.provider.admin import drop_provider
from ramp.provider.assign import (
    MIN_USABLE_CONTEXT,
    ROLES,
    candidates,
    names_for,
    stale_refs,
    suggest,
)
from ramp.provider.discovery import AutoDiscovery, ScanReport, normalise_address
from ramp.provider.endpoint import ModelInfo
from ramp.provider.hosts import is_local_address
from ramp.provider.registry import ProviderRegistry
from ramp.session.actor import SessionActor
from ramp.util.log import configure_logging, install_crash_logging

app = typer.Typer(
    name="waive",
    help="Waive: a local-first agentic coding harness for the models you run yourself.",
    no_args_is_help=False,
    add_completion=False,
)
console = Console()


class _Interrupted(Exception):
    """ctrl-c, delivered as a cancellation rather than as a KeyboardInterrupt."""


async def _graceful(coro):  # type: ignore[no-untyped-def]
    """Run ``coro``, turning ctrl-c into an orderly shutdown.

    Without a handler, SIGINT raises KeyboardInterrupt straight out of
    ``run_until_complete``; ``asyncio.run`` then cancels every task and closes the loop,
    so cleanup runs -- if it runs at all -- inside an already-cancelled coroutine, where
    the next ``await`` can be cancelled again. Anything skipped there is a subprocess
    whose transport is finalised after the loop is gone, which prints
    ``RuntimeError: Event loop is closed`` and a traceback over the top of the exit.

    Cancelling the task ourselves instead means the ``finally`` blocks -- including
    ``Runtime.aclose`` -- run normally, on a live loop, with time to shut down MCP
    servers and close pipes.
    """
    loop = asyncio.get_running_loop()
    task = asyncio.current_task()
    assert task is not None
    hit = False

    def interrupt() -> None:
        nonlocal hit
        if hit:
            # A second ctrl-c means "stop asking". The first one is still unwinding;
            # this one gives up on doing it tidily.
            raise KeyboardInterrupt
        hit = True
        task.cancel()

    installed = True
    try:
        loop.add_signal_handler(signal.SIGINT, interrupt)
    except (NotImplementedError, RuntimeError):
        # Not every platform or embedding allows this; the old behaviour is the fallback.
        installed = False

    try:
        return await coro
    except asyncio.CancelledError:
        if hit:
            raise _Interrupted from None
        raise
    finally:
        if installed:
            with contextlib.suppress(NotImplementedError, RuntimeError):
                loop.remove_signal_handler(signal.SIGINT)


def _run(coro):  # type: ignore[no-untyped-def]
    # Every async command funnels through here, so this is the one place a crash hook
    # covers the whole binary. It is not installed from `configure_logging` because
    # `Runtime.create` calls that too, and patching `sys.excepthook` and the event-loop
    # policy underneath pytest is not worth the surprise.
    install_crash_logging()
    try:
        return _run_loop(_graceful(coro))
    except (KeyboardInterrupt, _Interrupted):
        console.print("\n[dim]interrupted[/]")
        raise typer.Exit(130) from None


#: How long the exit waits for the loop's pool threads before it stops waiting.
EXIT_WAIT_SECONDS = 2.0


def _run_loop(coro):  # type: ignore[no-untyped-def]
    """`asyncio.run`, except that the end does not wait on stuck pool threads.

    `asyncio.run` closes by joining the default executor's threads -- for up to five
    minutes on 3.12, without limit on 3.11 -- and a thread blocked in work asyncio
    cannot cancel (a walk of a huge folder, a hung DNS lookup) held a quit that long.
    Here that wait is bounded; `entry` then leaves without joining what is left.

    The loop's default executor is our own so the wait can be bounded on every
    supported Python: 3.11's `shutdown_default_executor` ends in an unconditional
    `thread.join()` that no timeout around it can cut short.
    """
    from concurrent.futures import ThreadPoolExecutor

    loop = asyncio.new_event_loop()
    executor = ThreadPoolExecutor(thread_name_prefix="asyncio")
    loop.set_default_executor(executor)
    try:
        asyncio.set_event_loop(loop)
        return loop.run_until_complete(coro)
    finally:
        try:
            pending = [task for task in asyncio.all_tasks(loop) if not task.done()]
            for task in pending:
                task.cancel()
            if pending:
                loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            loop.run_until_complete(loop.shutdown_asyncgens())
            closing = threading.Thread(
                target=executor.shutdown, kwargs={"wait": True}, name="executor-shutdown", daemon=True
            )
            closing.start()
            closing.join(EXIT_WAIT_SECONDS)
        finally:
            asyncio.set_event_loop(None)
            loop.close()


def _stuck_threads() -> list[threading.Thread]:
    """Live non-daemon threads besides this one: what the interpreter joins at exit."""
    current = threading.current_thread()
    return [t for t in threading.enumerate() if t is not current and t.is_alive() and not t.daemon]


def _leave(code: int) -> None:
    """Exit with ``code`` -- at once, if a thread would otherwise hold the process.

    By now every command has closed what it owns (stores, MCP servers, pipes) on a live
    loop. A thread still running is blocked in something nobody can interrupt, and the
    interpreter's exit would join it: the report was a quit that hung in
    `concurrent.futures`' exit hook until a third ctrl+c.
    """
    stuck = _stuck_threads()
    if stuck:
        import logging

        logging.getLogger(__name__).warning(
            "exiting without waiting for %s", ", ".join(t.name for t in stuck)
        )
        for stream in (sys.stdout, sys.stderr):
            with contextlib.suppress(Exception):
                stream.flush()
        logging.shutdown()
        os._exit(code)
    raise SystemExit(code)


@app.callback(invoke_without_command=True)
def main(
    ctx: typer.Context,
    version: Annotated[bool, typer.Option("--version", help="Show the version")] = False,
) -> None:
    if version:
        console.print(f"waive {__version__}")
        raise typer.Exit
    if ctx.invoked_subcommand is None:
        console.print(ctx.get_help())
        _hint_if_unconfigured()


def _hint_if_unconfigured() -> None:
    """One line after the help when there is nothing to talk to.

    Bare `waive` is what someone types first, and the help lists nineteen commands
    without saying which to run. Guarded because a config that cannot be parsed must
    still leave `waive --help` working -- the one command someone reaches for when
    something is already wrong.
    """
    try:
        configured = bool(load_config().providers)
    except Exception:  # a broken config is not a reason to break --help
        return
    if not configured:
        console.print("[yellow]no providers configured yet.[/] Run `waive setup` first.")


@app.command()
def run(
    prompt: Annotated[list[str] | None, typer.Argument(help="The task")] = None,
    model: Annotated[str | None, typer.Option("--model", "-m", help="provider/model")] = None,
    session: Annotated[str | None, typer.Option("--session", "-s", help="Resume a session")] = None,
    workdir: Annotated[Path | None, typer.Option("--dir", "-C")] = None,
    profile: Annotated[str | None, typer.Option("--profile", "-p")] = None,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Auto-approve every action")] = False,
    quiet: Annotated[
        bool, typer.Option("--quiet", "-q", help="Only print the final answer")
    ] = False,
    reasoning: Annotated[
        bool, typer.Option("--reasoning", help="Show the model's thinking")
    ] = False,
    plan: Annotated[bool, typer.Option("--plan", help="Investigate only; change nothing")] = False,
    auto: Annotated[bool, typer.Option("--auto", help="Shorthand for --mode auto")] = False,
    safe: Annotated[bool, typer.Option("--safe", help="Shorthand for --mode manual")] = False,
    mode: Annotated[
        str | None,
        typer.Option("--mode", help="plan | manual | normal | auto"),
    ] = None,
    tools: Annotated[
        str | None, typer.Option("--tools", help="Limit toolsets, e.g. 'file,shell'")
    ] = None,
    until: Annotated[
        str | None,
        typer.Option("--until", help="Retry until this command exits 0, e.g. 'pytest -q'"),
    ] = None,
    attempts: Annotated[int, typer.Option("--attempts", help="Max --until attempts")] = 5,
    json_output: Annotated[
        bool,
        typer.Option(
            "--json",
            help="Newline-delimited JSON events on stdout; everything human goes to stderr",
        ),
    ] = False,
    extend: Annotated[
        bool,
        typer.Option(
            "--extend",
            "-e",
            help="Let the run earn extra iteration blocks past the per-turn ceiling",
        ),
    ] = False,
    execute: Annotated[
        bool,
        typer.Option(
            "--execute",
            help="With --plan: approve the plan (the flag is the approval) and carry it out",
        ),
    ] = False,
) -> None:
    """Run the agent on a task, headless.

    With no prompt, reads one from stdin -- so `echo 'fix the tests' | waive run` works.
    """
    text = (
        " ".join(prompt) if prompt else (sys.stdin.read().strip() if not sys.stdin.isatty() else "")
    )
    if not text:
        console.print("[red]no prompt given[/]")
        raise typer.Exit(2)

    if auto and safe:
        console.print("[red]--auto and --safe are opposites; pick one[/]")
        raise typer.Exit(2)

    resolved_mode, plan, landing = _resolve_mode(mode, auto=auto, safe=safe, plan=plan)
    if plan and landing is not None and not execute:
        # An explicit landing mode alongside --plan implies execution: "--plan --auto"
        # reads as "plan first, AUTO once approved", and approving into a mode you
        # never run would be a flag that does nothing.
        execute = True

    _run(
        _run_agent(
            text,
            model,
            session,
            workdir,
            profile,
            yes,
            quiet,
            reasoning,
            plan,
            mode=resolved_mode,
            packs=[p.strip() for p in tools.split(",")] if tools else None,
            until=until,
            attempts=attempts,
            extend=extend,
            plan_landing=landing,
            execute=execute,
            json_output=json_output,
        )
    )


@app.command()
def review(
    base: Annotated[
        str | None, typer.Option("--base", help="Review the change since this ref (default: origin's default branch)")
    ] = None,
    model: Annotated[str | None, typer.Option("--model", "-m")] = None,
    workdir: Annotated[Path | None, typer.Option("--dir", "-C")] = None,
    json_output: Annotated[bool, typer.Option("--json", help="Print the review as JSON")] = False,
    post_review: Annotated[
        bool, typer.Option("--post", help="Post it as a review on this branch's pull request (needs gh)")
    ] = False,
    pr: Annotated[int | None, typer.Option("--pr", help="The pull request to post to")] = None,
    fail_on: Annotated[
        str, typer.Option("--fail-on", help="Exit 1 when a finding is at least: high | medium | low | never")
    ] = "never",
) -> None:
    """Review the current branch with the local model, read-only, and print or post it."""
    if fail_on not in ("high", "medium", "low", "never"):
        console.print("[red]--fail-on takes high, medium, low or never[/]")
        raise typer.Exit(2)
    _run(_review(base, model, workdir, json_output, post_review, pr, fail_on))


async def _review(
    base: str | None,
    model: str | None,
    workdir: Path | None,
    json_output: bool,
    post_review: bool,
    pr: int | None,
    fail_on: str,
) -> None:
    from ramp.cli import review as reviewing

    err = Console(stderr=True)
    root = (workdir or Path.cwd()).resolve()
    try:
        base, diff = reviewing.collect_diff(root, base)
    except reviewing.ReviewError as exc:
        err.print(f"[red]{exc}[/]")
        raise typer.Exit(2) from None
    if not diff.strip():
        err.print(f"[dim]nothing to review against {base}[/]")
        return

    runtime = await Runtime.create(workdir=root, non_interactive=True)
    try:
        # Plan mode: every mutating tool is withheld, so a review cannot change the
        # code it is reviewing, whatever the model decides to try.
        runtime.enter_plan(None)
        runtime.set_confirm_handler(make_confirm_handler(err, assume_yes=False))
        _session, actor, _loop = await runtime.start_session(model_ref=model)
        renderer = HeadlessRenderer(console=err, quiet=True)
        text = await renderer.run(actor, reviewing.prompt_for(base, diff))
        await actor.stop()
    finally:
        await runtime.aclose()

    try:
        result = reviewing.parse(text, base)
    except reviewing.ReviewError as exc:
        err.print(f"[red]{exc}[/]\n{text[:2000]}")
        raise typer.Exit(1) from None

    if json_output:
        sys.stdout.write(json.dumps(result.to_json(), indent=2) + "\n")
    else:
        console.print(reviewing.markdown(result), markup=False, highlight=False)
    if post_review:
        try:
            url = reviewing.post(result, root, pr=pr)
        except (reviewing.ReviewError, FileNotFoundError) as exc:
            err.print(f"[red]could not post: {exc}[/]")
            raise typer.Exit(1) from None
        err.print(f"[green]posted[/] {url}")
    worst = result.worst()
    order = {"high": 0, "medium": 1, "low": 2}
    if fail_on != "never" and worst is not None and order[worst] <= order[fail_on]:
        raise typer.Exit(1)


@app.command(name="fix-ci")
def fix_ci(
    log: Annotated[str, typer.Option("--log", help="The failing CI log: a file, or - for stdin")] = "-",
    until: Annotated[
        str | None, typer.Option("--until", help="The check that must pass, e.g. 'pytest -q'")
    ] = None,
    attempts: Annotated[int, typer.Option("--attempts", help="Max --until attempts")] = 3,
    model: Annotated[str | None, typer.Option("--model", "-m")] = None,
    workdir: Annotated[Path | None, typer.Option("--dir", "-C")] = None,
    mode: Annotated[str, typer.Option("--mode", help="plan | manual | normal | auto")] = "auto",
    json_output: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Fix a failing CI run from its log. Unattended by default: --mode auto."""
    text = sys.stdin.read() if log == "-" else Path(log).read_text(encoding="utf-8", errors="replace")
    if not text.strip():
        console.print("[red]the log is empty[/]")
        raise typer.Exit(2)
    lines = text.splitlines()
    tail = "\n".join(lines[-400:])[-30_000:]
    cut = f"(the last {len(tail.splitlines())} of {len(lines)} lines)" if len(lines) > 400 else ""
    prompt = (
        f"A CI run failed. Its log {cut}:\n\n```\n{tail}\n```\n\nFind the cause in this "
        "repository and fix it. Reproduce the failure locally first if you can, change only "
        "what the failure needs, and do not skip, disable or loosen a test to make it pass."
        + (f" The fix is done when `{until}` passes." if until else "")
    )
    resolved, plan, landing = _resolve_mode(mode, auto=False, safe=False, plan=False)
    _run(
        _run_agent(
            prompt, model, None, workdir, None, False, False, False, plan,
            mode=resolved, until=until, attempts=attempts, plan_landing=landing,
            json_output=json_output,
        )
    )


@app.command()
def acp() -> None:
    """Speak the Agent Client Protocol on stdin/stdout, for an editor (Zed, JetBrains, VS Code)."""
    from ramp.server.acp import serve_stdio

    _run(serve_stdio())


@app.command()
def serve(
    socket_path: Annotated[
        Path | None, typer.Option("--socket", help="Unix socket to listen on (default ~/.ramp/ramp.sock)")
    ] = None,
) -> None:
    """A long-lived ramp on a Unix socket, speaking the Agent Client Protocol."""
    from ramp.config.loader import default_home
    from ramp.server.acp import serve_socket

    path = socket_path or default_home() / "ramp.sock"
    Console(stderr=True).print(f"[dim]listening on {path}[/]")
    _run(serve_socket(path))


def _report_listeners(runtime: Runtime) -> None:
    """After `aclose`: what a command left listening that is still up."""
    for listener in runtime.listeners_left:
        console.print(
            f"[yellow]still listening after this session:[/] {listener.describe()} "
            f"— stop it with `kill {listener.pid}`"
        )


async def _run_agent(
    prompt: str,
    model: str | None,
    session_id: str | None,
    workdir: Path | None,
    profile: str | None,
    assume_yes: bool,
    quiet: bool,
    reasoning: bool,
    plan_mode: bool = False,
    mode: str | None = None,
    packs: list[str] | None = None,
    until: str | None = None,
    attempts: int = 5,
    extend: bool = False,
    plan_landing: str | None = None,
    execute: bool = False,
    json_output: bool = False,
) -> None:
    from ramp.cli.jsonl import JsonRenderer
    from ramp.cli.loop import CommandCheck, run_until
    from ramp.context.references import expand
    from ramp.session.events import WIRE_SCHEMA

    overrides: dict[str, object] = {}
    if mode is not None and not plan_mode:
        # In plan mode the preset is set by `enter_plan` below, which also remembers
        # the config's own preset as the default landing -- an override here would
        # overwrite the config before the memory could be taken.
        overrides["permission"] = {"mode": mode}
    if packs:
        overrides["tool"] = {"packs": packs}
    if extend:
        # The config key exists and is honoured; headless just had no switch. The
        # default stays bounded -- evals and CI must be reproducible -- but unattended
        # endurance is now choosable instead of impossible.
        overrides["agent"] = {"auto_extend": True}

    # A piped run has nobody at the keyboard. headless.py's _ask already knows this --
    # it answers "" to every question when stdin is not a tty -- so without this the
    # agent was told to stop and ask when blocked, and then had its question silently
    # answered "no".
    #
    # Deliberately not `--yes`: that pre-approves *permission* prompts, which is a
    # different thing from nobody being there. Someone running with --yes is still
    # watching and can still answer a question about an ambiguous requirement.
    unattended = not sys.stdin.isatty()
    # With --json, stdout is the machine's; prompts, notices and the session line
    # go to stderr so `| jq` never sees a line it cannot parse.
    human = Console(stderr=True) if json_output else console

    runtime = await Runtime.create(
        workdir=workdir,
        profile=profile,
        cli_overrides=overrides or None,
        non_interactive=unattended,
    )
    if plan_mode:
        runtime.enter_plan(plan_landing, None)
    # Wired unconditionally: an unwired prompt handler is what made the previous
    # implementation's terminal tool permanently unreachable.
    runtime.set_confirm_handler(make_confirm_handler(human, assume_yes=assume_yes))
    # The question handler is NOT unconditional: wiring it for a piped run would put
    # `ask_user` in the schema of a session whose every question EOFs to "no answer".
    # Unwired, the registry never offers the tool at all.
    if not unattended:
        runtime.set_ask_handler(make_ask_handler(human))

    _print_untrusted(runtime, human)
    try:
        expansion = expand(prompt, runtime.workdir)

        session, actor, agent_loop = await runtime.start_session(session_id, model)
        if not quiet:
            mode = " · plan mode" if plan_mode else ""
            named = session.model or "unassigned"
            human.print(f"[dim]session {session.id} · {named} · {runtime.workdir}{mode}[/]")
            # Headless never consumes SessionReady -- it prints this line instead -- so
            # the truncation notice has to be said here or it reaches nobody outside the
            # log. A project file is the most authoritative text in the prompt, and
            # losing most of it used to be entirely silent.
            for note in runtime._project_notices():
                human.print(f"[yellow]{note}[/]")
            if expansion.included:
                human.print(f"[dim]included: {', '.join(expansion.included)}[/]")
            if expansion.images:
                human.print(f"[dim]attached: {', '.join(expansion.images)}[/]")

        renderer: EventConsumer = (
            JsonRenderer(show_reasoning=reasoning, quiet=quiet)
            if json_output
            else HeadlessRenderer(console=human, show_reasoning=reasoning, quiet=quiet)
        )
        turns = 0
        if isinstance(renderer, JsonRenderer):
            renderer.emit(
                {
                    "type": "session",
                    "schema_version": WIRE_SCHEMA,
                    "session_id": session.id,
                    "model": session.model or model or "",
                    "workdir": str(runtime.workdir),
                    "version": __version__,
                    "plan": plan_mode,
                }
            )

        if plan_mode:
            await _run_plan_phase(
                runtime,
                actor,
                agent_loop,
                renderer,
                expansion.prompt,
                execute=execute,
                quiet=quiet,
                out=human,
            )
            await actor.stop()
            _finish_json(renderer, turns=1)
            return

        if until is None:
            await renderer.run(actor, expansion.prompt)
            await actor.stop()
            _finish_json(renderer, turns=1)
            return

        # --until measures success by running the command itself, so a self-reported
        # success that does not survive it is simply another iteration.
        check = CommandCheck(command=until, workdir=runtime.workdir)

        async def one_attempt(task: str) -> str:
            nonlocal turns
            turns += 1
            return await renderer.run(actor, task)

        def report(attempt: object) -> None:
            number = attempt.number  # type: ignore[attr-defined]
            passed = attempt.passed  # type: ignore[attr-defined]
            if isinstance(renderer, JsonRenderer):
                renderer.emit(
                    {"type": "attempt", "number": number, "passed": passed, "command": until}
                )
                return
            mark = "[green]✓[/]" if passed else "[yellow]✗[/]"
            human.print(f"{mark} [dim]attempt {number}: `{until}`[/]")

        from ramp.agent.loop import persistent_doom

        with persistent_doom(agent_loop):
            outcome = await run_until(
                expansion.prompt,
                check,
                one_attempt,
                max_attempts=attempts,
                on_attempt=report,
            )
        await actor.stop()

        if isinstance(renderer, JsonRenderer):
            _finish_json(renderer, turns=turns, until_ok=outcome.succeeded)
        if outcome.succeeded:
            human.print(f"\n[green]✓ `{until}` passes[/] [dim]after {outcome.count} attempt(s)[/]")
        else:
            human.print(f"\n[red]✗ {outcome.reason}[/]")
            raise typer.Exit(1)
    finally:
        await runtime.aclose()
        _report_listeners(runtime)


async def _run_plan_phase(
    runtime: Runtime,
    actor: SessionActor,
    agent_loop: object,
    renderer: EventConsumer,
    prompt: str,
    *,
    execute: bool,
    quiet: bool,
    out: Console = console,
) -> None:
    """One planning turn, then -- with --execute -- the handoff and the work.

    Headless has nobody to click, so the flag IS the approval: the handler approves
    into the landing preset the CLI remembered. Without --execute the handler
    declines, the plan is printed and written to PLAN.md, and the run says how to
    carry it out. When the model never calls exit_plan but execution was requested,
    the turn's final text is treated as the plan (its first line as the title) --
    a plan the model wrote but forgot to submit is still a plan.
    """
    from ramp.agent import plan as plan_module
    from ramp.cli.headless import make_plan_handler

    handler = make_plan_handler(out, approve=execute, preset=runtime.resume_preset(), quiet=quiet)
    runtime.set_plan_handler(handler)
    # The handler is wired after the loop was built, and contexts snapshot it.
    agent_loop.tool_context.plan_handler = handler  # type: ignore[attr-defined]

    final = await renderer.run(actor, prompt)

    if handler.fired and execute:
        # The handler only ANSWERS; landing is the caller's act (the TUI's handler
        # lands inline because its modal is the approval -- headless approves by
        # flag, so the landing happens here, after the plan turn has ended and
        # before the execution turn begins). Missing this line was a live bug: the
        # run printed "approved · executing" and then executed nothing, because
        # read_only was still on and the plan was never seeded.
        request = handler.last_request
        await plan_module.land(
            runtime,
            agent_loop,
            runtime.store,
            actor.session_id,
            title=request.title,
            body=request.body,
            preset=handler.preset,
        )

    if not execute:
        if not handler.fired:
            plan_module.write_plan_file(runtime.workdir, "Proposed plan", final or "(no plan text)")
        out.print(
            "[dim]plan written to PLAN.md — rerun with --execute (or --auto/--safe, "
            "or open the TUI) to carry it out[/]"
        )
        return

    if not handler.fired:
        # Fallback: the final text is the plan.
        text = (final or "").strip()
        if not text:
            out.print("[red]the planning turn produced no plan[/]")
            raise typer.Exit(1)
        first = text.splitlines()[0].lstrip("# ").strip()
        title = first[:80] if first else "Plan"
        preset = runtime.resume_preset()
        await plan_module.land(
            runtime,
            agent_loop,
            runtime.store,
            actor.session_id,
            title=title,
            body=text,
            preset=preset,
        )
        out.print(f"[dim]plan approved ({preset}) · executing[/]")

    await renderer.run(actor, plan_module.EXECUTION_PROMPT)


def _resolve_mode(
    name: str | None, *, auto: bool, safe: bool, plan: bool
) -> tuple[str | None, bool, str | None]:
    """Turn the mode flags into (permission preset, plan mode, landing preset).

    --mode takes the friendly names the TUI dial uses, so the two front ends describe
    the same thing the same way.

    The third element is where approval LANDS when planning: `--plan --auto` reads as
    "plan first, AUTO once approved". A mode name combined with --plan used to drop
    the plan flag silently; now plan wins and the name becomes the landing.
    """
    from ramp.tui import modes

    if name:
        resolved = modes.resolve(name)
        if resolved is None:
            console.print(f"[red]unknown mode {name!r}[/] — expected plan, manual, normal or auto")
            raise typer.Exit(2)
        spec = modes.spec_for(resolved)
        if plan and not spec.plan:
            return "plan", True, spec.permission
        return spec.permission, spec.plan, None

    if plan:
        # Bare --plan gets plan mode's own preset, same as the dial. Left at the
        # config's preset, a headless `waive run --plan` inherited `dev`, where the
        # network asks -- and with nobody to answer, "ask" is "deny", so an unattended
        # plan silently lost the web.
        landing = "auto" if auto else "safe" if safe else None
        return "plan", True, landing
    if auto:
        return "auto", False, None
    if safe:
        return "safe", False, None
    return None, False, None


@app.command()
def tui(
    model: Annotated[str | None, typer.Option("--model", "-m", help="provider/model")] = None,
    workdir: Annotated[Path | None, typer.Option("--dir", "-C")] = None,
    profile: Annotated[str | None, typer.Option("--profile", "-p")] = None,
    plan: Annotated[bool, typer.Option("--plan", help="Start in plan mode")] = False,
    auto: Annotated[bool, typer.Option("--auto", help="Permission mode: never prompt, except before deleting a whole project, repo or disk")] = False,
    safe: Annotated[bool, typer.Option("--safe", help="Permission mode: confirm changes")] = False,
    tools: Annotated[str | None, typer.Option("--tools", help="Limit toolsets")] = None,
) -> None:
    """Launch the interactive terminal UI."""
    if auto and safe:
        console.print("[red]--auto and --safe are opposites; pick one[/]")
        raise typer.Exit(2)
    _run(
        _tui(
            model,
            workdir,
            profile,
            plan,
            "auto" if auto else "safe" if safe else None,
            [p.strip() for p in tools.split(",")] if tools else None,
        )
    )


async def _tui(
    model: str | None,
    workdir: Path | None,
    profile: str | None,
    plan: bool = False,
    mode: str | None = None,
    packs: list[str] | None = None,
) -> None:
    from ramp.tui import launch

    overrides: dict[str, object] = {}
    if mode is not None:
        overrides["permission"] = {"mode": mode}
    if packs:
        overrides["tool"] = {"packs": packs}

    runtime = await Runtime.create(
        workdir=workdir, profile=profile, cli_overrides=overrides or None
    )
    if plan:
        # Through the one entry path, so plan mode runs on its own preset and approval
        # lands on --auto/--safe (or the configured mode). Setting the flag alone ran
        # plan mode over `dev`, the bug `Runtime.enter_plan`'s docstring names.
        runtime.enter_plan(mode)
    # launch() owns the runtime from here; RampApp.on_unmount closes it.
    await launch(runtime, model, restore_mode=mode is None and not plan)
    _report_listeners(runtime)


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
        table.add_row(info.id, f"{info.context_window:,}" if info.context_window else "[dim]?[/]")
    console.print(table)
    # The command, not the YAML. This printed a snippet to copy into the file by hand
    # while `waive providers add` existed and does the probe and the write itself -- so
    # the shortest path ran through a text editor for no reason. Not a `--save` flag
    # here: that would be a second writer for what `providers add` already does.
    console.print(f"\n[dim]save it:  waive providers add local --url {result.address}[/]")


@app.command()
def scan(
    hosts: Annotated[
        list[str] | None, typer.Option("--host", help="Probe these hosts only")
    ] = None,
    ports: Annotated[
        list[int] | None, typer.Option("--port", help="Probe these ports only")
    ] = None,
    deep: Annotated[
        bool, typer.Option("--deep", help="Sweep the whole subnet, not just known hosts")
    ] = False,
    force: Annotated[bool, typer.Option("--force", help="Allow a sweep wider than a /22")] = False,
    bench: Annotated[
        bool, typer.Option("--bench/--no-bench", help="Time a short completion per model")
    ] = True,
    auto: Annotated[
        bool, typer.Option("--auto", help="Propose and save a role assignment")
    ] = False,
    save: Annotated[
        bool, typer.Option("--save", help="Add discovered endpoints to config")
    ] = False,
    prune: Annotated[
        bool, typer.Option("--prune", help="Offer to drop configured providers that did not answer")
    ] = False,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Do not ask before writing")] = False,
) -> None:
    """Find OpenAI-compatible servers on this network.

    Staged: the kernel's neighbour table names the hosts worth probing, a TCP connect
    eliminates the dead ports, and only the survivors are asked for /v1/models. Across a
    /24 that is well under a second, which is why `--deep` is available but rarely needed.
    """
    _run(_scan(hosts, ports, deep, force, bench, auto, save, yes, prune))


@app.command(name="setup")
def setup_command(
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Do not ask before writing")] = False,
) -> None:
    """Find the models on this network and assign the roles -- run this first."""
    # An alias for `waive scan --auto`, which already *is* the onboarding flow: the
    # wizard in `cli/wizard.py` ranks what it found, makes that ranking the default at
    # every prompt, and writes the provider list and the role tree. Nothing new happens
    # here, deliberately -- the same coroutine with the same arguments, so there is one
    # implementation rather than two to keep in step. `save` stays False because it only
    # gates the "neither flag given" branch; with `auto` set it changes nothing, and
    # passing it would make this quietly different from the command it aliases.
    #
    # It exists because the flow could not be found. `ramp init` sounds like setup and
    # is not -- it writes a project instruction file *by asking the model*, so it needs
    # a working model already. Meanwhile three places told an unconfigured user three
    # different things, one naming `model.default`, a key that goes inert the moment
    # `roles:` exists. A first command has to be guessable.
    _run(_scan(None, None, False, False, True, True, False, yes, False))


def _scan_progress() -> Callable[[str, int, int], None]:
    """One line per completed stage.

    Stages are named and counted separately because they are not comparable: 260 TCP
    probes and 12 HTTP probes take about the same wall time, so a single bar over their
    sum would crawl and then leap.
    """
    labels = {
        "tcp": "ports probed",
        "http": "endpoints asked",
        "bench": "models timed",
    }

    def report(stage: str, done: int, total: int) -> None:
        if done == total:
            console.print(f"[dim]  {labels.get(stage, stage):18} {total}[/]")

    return report


async def _scan(
    hosts: list[str] | None,
    ports: list[int] | None,
    deep: bool,
    force: bool,
    bench: bool,
    auto: bool,
    save: bool,
    yes: bool,
    prune: bool = False,
) -> None:
    configure_logging()
    config = load_config()
    discovery = AutoDiscovery(default_home() / "cache", config.discovery)

    scope = "the whole subnet" if deep else "known hosts"
    console.print(f"[dim]scanning {scope}…[/]")
    try:
        report = await discovery.scan(
            hosts=hosts or None,
            ports=ports or None,
            deep=deep,
            force=force,
            bench=bench,
            healthy_only=False,
            progress=_scan_progress(),
        )
    finally:
        await discovery.aclose()

    for warning in report.warnings:
        console.print(f"[yellow]![/] {warning}")

    live = report.healthy
    if not live and not any(r.auth_required for r in report):
        console.print(
            f"[yellow]nothing found[/] across {report.hosts_probed} host(s) "
            f"x {report.ports_probed} port(s)."
            + ("" if deep else " Try [bold]--deep[/] to sweep the whole subnet.")
        )
        raise typer.Exit(1)

    configured = {p.name: p.url for p in config.providers}
    hosted = [r for r in live if not is_local_address(r.address)]
    if hosted:
        live = [r for r in live if is_local_address(r.address)]
        for result in hosted:
            console.print(
                f"[dim]{result.address}: hosted, left out of role assignment; route to it "
                f"with `waive providers add NAME --role main --model ID` or /model[/]"
            )
    console.print(
        f"\n[green]{len(live)}[/] endpoint(s) across "
        f"{report.hosts_probed} host(s) x {report.ports_probed} port(s)\n"
    )
    _print_endpoints(report, configured)

    complaints = stale_refs(_all_refs(config), live, configured)
    if complaints:
        console.print("\n[yellow]configured but not served:[/]")
        for complaint in complaints:
            console.print(f"  [red]✗[/] {complaint}")

    if prune:
        _offer_prune(config, live, yes)

    if not (auto or save):
        if not prune:
            console.print(
                "\n[dim]--auto assigns roles and saves; --save adds endpoints only; "
                "--prune drops what no longer answers[/]"
            )
        return

    interactive = auto and not yes and sys.stdin.isatty()
    chosen: dict[str, list[str]] = {}
    if interactive:
        wizard = Wizard.build(live, configured, _ask_line, _say_plain)
        if wizard is None:
            console.print("[yellow]nothing usable to assign[/]")
            raise typer.Exit(1)
        console.print(
            "\n[bold]choose what runs each role[/] [dim]— enter takes the "
            "suggestion, d ends a chain[/]"
        )
        chosen = wizard.run()

    tree = suggest(live, configured) if auto and not interactive else {}
    # names_for, not name_for: the roles below come out of candidates(), which names
    # the same batch the same way -- per-address naming here let a second port on a
    # configured host reuse its name, and the roles then referenced a provider whose
    # URL was never written.
    names = names_for([r.address for r in live], configured)
    entries = [
        {"name": names[r.address], "url": r.address}
        for r in live
        if not any(_same_host(url, r.address) for url in configured.values())
    ]

    if entries:
        console.print("\n[bold]new endpoints[/]")
        for entry in entries:
            console.print(f"  {entry['name']:10} {entry['url']}")
    if tree:
        # A model the ranking passed over must be named. Silently dropping it looks
        # identical to not having found it, and the operator has no way to tell which.
        placed = {ref for chain in tree.values() for ref in chain.refs}
        skipped = [c for c in candidates(live, configured) if c.ref not in placed]
        if skipped:
            console.print("\n[bold]not assigned[/]")
            for candidate in skipped:
                window = f"{candidate.context_window:,}" if candidate.context_window else "unknown"
                console.print(
                    f"  [dim]{candidate.ref} — context {window}, "
                    f"under the {MIN_USABLE_CONTEXT:,} floor[/]"
                )

        console.print("\n[bold]proposed roles[/]")
        for role, chain in tree.items():
            console.print(f"  [green]{role:11}[/] {chain.primary}")
            console.print(f"  {'':11} [dim]{chain.reason}[/]")
            for backup in chain.refs[1:]:
                console.print(f"  {'':11} [dim]↳ {backup}[/]")

    if chosen:
        console.print("\n[bold]chosen[/]")
        for role, refs in chosen.items():
            console.print(f"  [green]{role:11}[/] {refs[0]}")
            for backup in refs[1:]:
                console.print(f"  {'':11} [dim]↳ {backup}[/]")

    if not entries and not tree and not chosen:
        console.print("\n[dim]nothing to change[/]")
        return

    path = global_config_path()
    if not yes and not typer.confirm(f"\nwrite this to {path}?", default=True):
        console.print("[dim]nothing written[/]")
        return

    try:
        if entries:
            merge_list(path, "providers", entries)
        roles = chosen or {r: c.refs for r, c in tree.items()}
        if roles:
            set_block(path, "model", "roles", roles)
    except ConfigWriteError as exc:
        console.print(f"[red]could not write config:[/] {exc}")
        raise typer.Exit(1) from exc
    console.print(f"[green]✓[/] wrote {path}")

    if interactive:
        _reasoning_reminder(config, path)


def _say_plain(line: str) -> None:
    """Print the wizard's own text verbatim.

    Three Rich behaviours all have to be off. `markup=False` because the list is plain
    text and a bracketed token is markup -- an early version printed its sort hints as
    `[n]ame` and Rich rendered `ame`, silently, since `n` is not a known style.
    `highlight=False` because Rich colours anything that looks like a number or an IP, so
    a table of addresses and context windows comes out as confetti. And `soft_wrap=True`
    because Rich wraps at the console width, and a wrapped row puts the number on one line
    and the context window on the next -- a table that reads as unnumbered and out of
    order, which is exactly how this was first reported.
    """
    console.print(line, markup=False, highlight=False, soft_wrap=True)


def _emit_json(payload: Mapping[str, Any]) -> None:
    """One JSON object on one line, whatever the console is.

    `--json` output is read by a pipe, and Rich soft-wraps at the console width whenever
    stdout is not a terminal -- which is precisely when the flag is used. Both `ramp
    usage --json` and `waive audit --json` split their records across lines at 80
    columns, so `jq` failed on output that looked fine on the author's terminal.
    `soft_wrap=True` is the same fix `_say_plain` carries, for the same reason.

    It takes a mapping rather than the record itself because the other half of this bug
    was `row.__dict__` on a `slots=True` dataclass, which has none: `waive usage --json`
    exited 1 with an AttributeError. A caller now has to say how its record becomes a
    mapping, and `dataclasses.asdict` is the answer for the slotted ones.
    """
    console.print(
        json.dumps(dict(payload), ensure_ascii=False, default=str),
        markup=False,
        highlight=False,
        soft_wrap=True,
    )


def _ask_line(prompt: str, default: str) -> str:
    """One line from the operator, with the suggestion shown as the default."""
    # `Prompt.ask` has no `markup` switch in rich 15, so the text is escaped instead:
    # a model name is arbitrary text off an endpoint, and a bracket in one would be
    # parsed as a style and dropped from the prompt naming the model.
    return Prompt.ask(escape(prompt), default=default, show_default=True, console=console)


def _reasoning_reminder(config: Config, path: Path) -> None:
    """Name the current reasoning settings, and offer to change them.

    Worth a prompt rather than a printed line: the default effort is `default`, which on
    Qwen3.8-27B means full-depth reasoning -- measured at 9,425 characters against 3,433
    for `low` -- and reasoning is decoded and then discarded, so on a long run it is most
    of the wall time. Someone who has just been told their subagent runs on a separate box
    for throughput reasons is exactly the person who wants to know that.
    """
    from ramp.config.write import set_scalar

    model = config.model
    console.print(
        f"\n[bold]reasoning[/]  frequency [cyan]{model.reasoning}[/]"
        f"  effort [cyan]{model.reasoning_effort}[/]"
    )
    console.print(
        "  [dim]effort `low` removes about three quarters of the reasoning on "
        "Qwen3.8-27B; `/think` and `/effort` change either mid-session[/]"
    )
    if not typer.confirm("  change them now?", default=False):
        console.print(f"  [dim]left as they are — model.reasoning* in {path}[/]")
        return

    frequency = Prompt.ask(
        "  frequency",
        choices=["off", "low", "hybrid", "high"],
        default=model.reasoning,
        console=console,
    )
    effort = Prompt.ask(
        "  effort",
        choices=["default", "low", "medium", "high"],
        default=model.reasoning_effort,
        console=console,
    )
    try:
        set_scalar(path, "model", "reasoning", frequency)
        set_scalar(path, "model", "reasoning_effort", effort)
    except ConfigWriteError as exc:
        console.print(f"[red]could not write config:[/] {exc}")
        return
    console.print(f"  [green]✓[/] reasoning {frequency}, effort {effort}")


def _same_host(left: str, right: str) -> bool:
    from urllib.parse import urlparse

    a, b = urlparse(left), urlparse(right)
    return (a.hostname, a.port or 80) == (b.hostname, b.port or 80)


def _offer_prune(config: Config, live: list[Any], assume_yes: bool) -> None:
    """Offer to drop configured providers that did not answer this scan.

    **A powered-off box looks exactly like a decommissioned one**, which is why this is
    opt-in, names every provider it would remove, and defaults to no. The convenience is
    real -- a config here had accumulated three dead endpoints, and `scan --save` can
    only add -- but deleting a laptop that happened to be asleep is not a trade anyone
    agreed to.

    Roles are repaired by stripping refs, never re-ranked, the same restraint
    `providers remove` and `_repair_roles` both apply.
    """
    from ramp.config.write import ConfigWriteError

    answered = {r.address for r in live}
    dead = [
        provider
        for provider in config.providers
        # Local only. A LAN scan cannot reach api.openai.com or openrouter.ai, so every
        # hosted provider is "silent" by construction -- the first run of this offered to
        # delete a configured OpenRouter key, which is not a dead endpoint, it is one this
        # command has no business having an opinion about. `assign.candidates` gates on
        # the same predicate for the same reason.
        if is_local_address(provider.url)
        and not any(_same_host(provider.url, address) for address in answered)
    ]
    if not dead:
        console.print("\n[dim]every configured provider answered; nothing to prune[/]")
        return

    console.print("\n[bold]configured but silent this scan[/]")
    for provider in dead:
        console.print(f"  [yellow]{provider.name:12}[/] [dim]{provider.url}[/]")
    console.print(
        "  [dim]a host that is merely switched off looks the same as one that is gone[/]"
    )

    if not assume_yes:
        if not sys.stdin.isatty():
            console.print("[yellow]not pruned[/] — pass --yes to prune without asking")
            return
        if not typer.confirm(f"remove {len(dead)} provider(s)?", default=False):
            console.print("[dim]not pruned[/]")
            return

    path = global_config_path()
    removed: list[str] = []
    emptied: set[str] = set()
    try:
        for provider in dead:
            outcome = drop_provider(path, config, provider.name)
            if outcome.removed:
                removed.append(provider.name)
            emptied.update(outcome.emptied)
    except ConfigWriteError as exc:
        console.print(f"[red]could not write config:[/] {exc}")
        return

    console.print(f"[green]✓[/] pruned {', '.join(removed) or 'nothing'}")
    for role in sorted(emptied):
        console.print(f"  [yellow]{role} has no models left[/] — run `waive setup`")


def _print_inert_keys(config: Config) -> None:
    """Name the keys the file still carries that no longer decide anything.

    Deliberately a different block from "configured but not served", with a different
    verb and no red ✗: that one means a route is broken, this one means the lines are
    dead ink and the remedy is deletion, not repair. Conflating them is what kept both
    unsaid -- `_all_refs` walks `role_chain` on purpose, so a superseded ref was never a
    candidate for the staleness check, and nothing else ever looked.
    """
    findings = config.model.inert_legacy_keys()
    if not findings:
        return
    console.print("\n[yellow]set but never read:[/]")
    for finding in findings:
        console.print(f"  [dim]·[/] {finding}")
    console.print("  [dim]`waive config migrate` writes the tree and removes them[/]")


def _all_refs(config: Config) -> list[str]:
    """Every model ref actually in force -- the routes, not the file's whole contents.

    This used to collect every key the file *names*, superseded ones included, so a
    `roles:` config with a stale ref left behind in `fallback_chain` printed a red ✗
    for routing that could never run. A diagnostic that reports non-problems teaches
    you to skim it. Going through `role_chain` -- the same derivation the router uses --
    means this check and the routing can never disagree about what counts.
    """
    from ramp.config.schema import ROLES

    refs: list[str] = []
    for role in ROLES:
        refs.extend(config.model.role_chain(role))
    return list(dict.fromkeys(refs))


def _print_endpoints(report: ScanReport, configured: dict[str, str]) -> None:
    table = Table(show_header=True, header_style="bold", box=None, pad_edge=False)
    table.add_column("name", no_wrap=True)
    table.add_column("address", no_wrap=True, style="dim")
    # The one column allowed to wrap: at 80 columns something has to give, and a model
    # name truncated to `cyankiwi--Qwen3.8-27B-AWQ-IN...` is still readable where a
    # truncated context window ("163,...") is not.
    table.add_column("model")
    table.add_column("ctx", justify="right", no_wrap=True)
    table.add_column("tok/s", justify="right", no_wrap=True)
    table.add_column("connect", justify="right", no_wrap=True)

    names = names_for([r.address for r in report.endpoints if r.healthy], configured)
    for result in sorted(report.endpoints, key=lambda r: r.address):
        where = result.address.removeprefix("http://").removeprefix("https://")
        if result.auth_required:
            table.add_row("[yellow]?[/]", where, "[yellow]needs an api_key[/]", "", "", "")
            continue
        if not result.healthy:
            continue
        name = names[result.address]
        connect = f"{result.connect_ms:.0f}ms" if result.connect_ms is not None else ""
        for index, info in enumerate(result.models):
            speed = result.tokens_per_sec.get(info.id)
            table.add_row(
                name if index == 0 else "",
                where if index == 0 else "",
                info.short_name,
                f"{info.context_window:,}" if info.context_window else "[dim]?[/]",
                f"{speed:.0f}" if speed else "[dim]-[/]",
                connect if index == 0 else "",
            )
    console.print(table)


@app.command(name="models")
def models_command(
    roles: Annotated[bool, typer.Option("--roles/--all", help="Show the role tree")] = True,
) -> None:
    """List available models and which role each one runs."""
    _run(_models(roles))


async def _models(show_roles: bool) -> None:
    runtime = await Runtime.create()
    try:
        results = await runtime.providers.discover_all()
        if not results:
            console.print("[yellow]no providers configured.[/] Run `waive setup`.")
            raise typer.Exit(1)

        config = runtime.config
        assigned = {ref: role for role in ROLES for ref in config.model.role_chain(role)[:1]}

        for name, result in results.items():
            if not result.healthy:
                console.print(f"[red]✗ {name}[/] — {result.error}")
                continue
            console.print(f"[green]✓ {name}[/] [dim]{result.address}[/]")
            for info in result.models:
                ref = f"{name}/{info.short_name}"
                role = assigned.get(ref) or assigned.get(f"{name}/{info.id}")
                marker = f" [green]← {role}[/]" if role else ""
                window = f"[dim]{info.context_window:,} ctx[/]" if info.context_window else ""
                console.print(f"    {ref}  {window}{marker}")

        if not show_roles:
            return

        console.print("\n[bold]roles[/]")
        for role in ROLES:
            chain = config.model.role_chain(role)
            if not chain:
                console.print(f"  [yellow]{role:11}[/] [dim]unassigned[/]")
                continue
            console.print(f"  [green]{role:11}[/] {chain[0]}")
            for backup in chain[1:]:
                console.print(f"  {'':11} [dim]↳ {backup}[/]")
        if not config.model.roles:
            console.print(
                "\n[dim]derived from model.default/subagent/mechanical -- "
                "`waive scan --auto` writes an explicit tree[/]"
            )

        # Before `stale_refs` below, which ends the function with `Exit(1)` -- anything
        # printed after it is unreachable on exactly the configs that need this. And
        # advisory only: dead ink is not a reason to fail the command (invariant 16).
        _print_inert_keys(config)

        # Validate every ref against what its endpoint actually serves. A fallback is
        # only exercised once the primary has already failed, so a ref naming a model
        # that moved looks correct right up until it is the only thing left.
        providers = {p.name: p.url for p in config.providers}
        complaints = stale_refs(
            _all_refs(config), [r for r in results.values() if r.healthy], providers
        )
        if complaints:
            console.print("\n[yellow]configured but not served:[/]")
            for complaint in complaints:
                console.print(f"  [red]✗[/] {complaint}")
            raise typer.Exit(1)
    finally:
        await runtime.aclose()


model_app = typer.Typer(
    help="Which model runs what: list, assign a role, drop a provider, rescan.",
    invoke_without_command=True,
)
app.add_typer(model_app, name="model")


@model_app.callback()
def model_root(ctx: typer.Context) -> None:
    """Every model this machine can reach, and the role each one holds.

    The single entry point, mirroring the TUI's `/model` screen. `waive models`,
    `waive providers add/remove` and `waive scan` all still work and are what the examples
    and any existing script use -- this is one door, not a demolition.
    """
    if ctx.invoked_subcommand is None:
        _run(_model_list())


async def _model_list() -> None:
    from ramp.provider.admin import rows

    runtime = await Runtime.create()
    try:
        results = await runtime.providers.discover_all()
        listing = rows(runtime.config, results)
        if not listing:
            console.print("[yellow]no providers configured.[/] Run `waive setup`.")
            raise typer.Exit(1)

        table = Table(show_header=True, header_style="bold", box=None, pad_edge=False)
        table.add_column("model")
        table.add_column("context", justify="right")
        table.add_column("roles")
        table.add_column("endpoint", style="dim")
        for row in listing:
            if not row.selectable:
                table.add_row(f"[red]✗ {row.provider}[/]", "", "", f"{row.url} — {row.error}")
                continue
            window = f"{row.context_window:,}" if row.context_window else "[dim]?[/]"
            table.add_row(row.ref, window, row.marks or "[dim]—[/]", row.url)
        console.print(table)
        console.print(
            "\n[dim]lower-case = that role's primary · upper-case = in its fallback chain"
            " · m main · s subagent · k mechanical[/]"
        )
        _print_inert_keys(runtime.config)
    finally:
        await runtime.aclose()


@model_app.command("set")
def model_set(
    role: Annotated[str, typer.Argument(help="main | subagent | mechanical")],
    ref: Annotated[str, typer.Argument(help="provider/model")],
) -> None:
    """Make a model a role's primary, saved to the config."""
    from ramp.config.write import ConfigWriteError
    from ramp.provider.admin import assign_role

    if role not in ROLES:
        console.print(f"[red]no role {role!r}[/] [dim]({', '.join(ROLES)})[/]")
        raise typer.Exit(2)
    config = load_config()
    if "/" not in ref:
        console.print(f"[red]{ref!r} is not a provider/model reference[/]")
        raise typer.Exit(2)
    provider = ref.partition("/")[0]
    if not any(p.name == provider for p in config.providers):
        known = ", ".join(p.name for p in config.providers) or "none"
        console.print(f"[red]no provider {provider!r}[/] [dim](configured: {known})[/]")
        raise typer.Exit(1)
    try:
        assign_role(global_config_path(), config, role, ref)
    except ConfigWriteError as exc:
        console.print(f"[red]could not write config:[/] {exc}")
        raise typer.Exit(1) from exc
    console.print(f"[green]✓[/] {role} now runs {ref} first")


@model_app.command("drop")
def model_drop(
    name: Annotated[str, typer.Argument(help="The provider to remove")],
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Do not ask before removing")] = False,
) -> None:
    """Remove a provider, and drop it from any role that pointed at it."""
    _run(_providers_remove(name, yes))


@model_app.command("scan")
def model_scan(
    prune: Annotated[
        bool, typer.Option("--prune", help="Offer to drop providers that did not answer")
    ] = False,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Do not ask before writing")] = False,
) -> None:
    """Re-probe the network and assign the roles -- `waive scan --auto`, from here."""
    _run(_scan(None, None, False, False, True, True, False, yes, prune))


@app.command(name="sessions")
def sessions_command(
    limit: Annotated[int, typer.Option("--limit", "-n")] = 20,
    search: Annotated[str | None, typer.Option("--search", help="Full-text search")] = None,
    export: Annotated[
        str | None,
        typer.Option("--export", help="Print one session as JSONL, secrets masked, for a bug report"),
    ] = None,
) -> None:
    """List or search previous sessions, or export one."""
    _run(_sessions(limit, search, export))


async def _sessions(limit: int, search: str | None, export: str | None = None) -> None:
    runtime = await Runtime.create()
    try:
        if export is not None:
            await _export_session(runtime, export)
            return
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
        # `Session.model` has been recorded since sessions existed and was never shown,
        # so "which model wrote this?" could only be answered by resuming the session.
        table.add_column("model")
        table.add_column("title")
        for item in sessions:
            count = await runtime.store.count_messages(item.id)
            table.add_row(
                item.id[:8],
                item.updated_at.strftime("%m-%d %H:%M"),
                str(count),
                item.model or "[dim]—[/]",
                item.title or "[dim]—[/]",
            )
        console.print(table)
    finally:
        await runtime.aclose()


def _finish_json(renderer: EventConsumer, *, turns: int, until_ok: bool | None = None) -> None:
    """Close a --json stream with its summary and exit with the code it names."""
    from ramp.cli.jsonl import JsonRenderer

    if not isinstance(renderer, JsonRenderer):
        return
    _outcome, code = renderer.summary(turns=turns, until_ok=until_ok)
    if code:
        raise typer.Exit(code)


def _print_untrusted(runtime: Runtime, out: Console = console) -> None:
    """Headless never prompts and never trusts on its own: say what was skipped."""
    report = runtime.project_trust
    if report is None or report.trusted:
        return
    skipped = ", ".join(report.manifest.describe()[:3])
    more = "…" if len(report.manifest.describe()) > 3 else ""
    out.print(
        f"[yellow]project config not trusted; skipped: {skipped}{more}. "
        f"Run `waive trust {report.directory}` to allow it.[/]"
    )


@app.command(name="trust")
def trust_command(
    directory: Annotated[
        Path | None, typer.Argument(help="Project directory; the current one when omitted")
    ] = None,
    revoke: Annotated[
        bool, typer.Option("--revoke", help="Forget the grant for this directory")
    ] = False,
    show: Annotated[
        bool, typer.Option("--show", help="List what the project wants to run, and stop")
    ] = False,
    list_all: Annotated[bool, typer.Option("--list", help="Every trusted directory")] = False,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Grant without asking")] = False,
) -> None:
    """Allow a project's .ramp.yaml to run hooks, load skills and choose providers.

    Until a directory is trusted its config's executable parts are skipped; the rest
    loads. A change to those parts asks again.
    """
    from ramp.config.loader import default_home
    from ramp.config.trust import TRUST_FILE, TrustStore, project_trust

    home = default_home()
    store = TrustStore(home / TRUST_FILE)
    if list_all:
        entries = store.entries()
        if not entries:
            console.print("[dim]no trusted projects[/]")
            return
        for path, entry in sorted(entries.items()):
            console.print(f"{path}  [dim]{entry.get('granted_at', '')}[/]")
            for line in entry.get("summary") or []:
                console.print(f"    {line}")
        return
    target = (directory or Path.cwd()).resolve()
    if revoke:
        console.print(
            "[green]✓[/] revoked" if store.revoke(target) else "[dim]nothing was trusted there[/]"
        )
        return
    report = project_trust(target, home)
    if report is None:
        console.print("[dim]this project's config declares nothing executable; nothing to trust[/]")
        return
    console.print(f"{report.config_path or report.directory} wants to:")
    for line in report.manifest.describe():
        console.print(f"  {line}")
    if show:
        console.print(f"[dim]{'trusted' if report.trusted else 'not trusted'} · {report.digest}[/]")
        return
    if report.trusted:
        console.print("[green]✓[/] already trusted")
        return
    if not yes and not _ask_line("Trust it?", "n").strip().lower().startswith("y"):
        console.print("[dim]left untrusted[/]")
        return
    store.grant(report.directory, report.digest, report.manifest.describe())
    console.print(f"[green]✓[/] trusted {report.directory}")


@app.command("friction")
def friction_command(
    since: Annotated[str, typer.Option("--since", help="Window: 24h, 7d, 30d, or all")] = "7d",
    as_json: Annotated[bool, typer.Option("--json", help="One JSON object")] = False,
) -> None:
    """What the harness refused, broke or dead-ended on -- the cost of ramp, not of the model."""
    _run(_friction(since, as_json))


async def _friction(since: str, as_json: bool) -> None:
    runtime = await Runtime.create()
    try:
        report = await runtime.store.friction_report(since=_since(since))
    finally:
        await runtime.aclose()

    if as_json:
        # `asdict` walks the Ranked rows into objects, so a consumer gets
        # {"key", "count", "first", "last"} rather than a bare pair -- the date is the
        # field that says whether a ranked failure is still happening.
        payload = asdict(report)
        payload["error_rate"] = round(report.error_rate, 4)
        payload["plan_conversion"] = round(report.plan_conversion, 4)
        _emit_json(payload)
        return

    if not report.tool_calls:
        console.print(f"[dim]no tool calls recorded in the last {since}[/]")
        return

    rate = report.error_rate * 100
    console.print(
        f"[bold]{report.sessions}[/] sessions · [bold]{report.tool_calls}[/] tool calls · "
        f"[bold]{report.tool_errors}[/] refused or broken ({rate:.1f}%)"
    )
    if report.command_failures:
        # Counted apart, and said out loud: a failing test is the work, not friction.
        console.print(
            f"[dim]plus {report.command_failures} command(s) the model ran that exited "
            "non-zero -- the work failing, not the harness[/]"
        )
    if report.dead_end_sessions:
        console.print(
            f"[yellow]{report.dead_end_sessions}[/] session(s) ended on a failed tool call "
            "-- the model never got to answer"
        )
    if report.longest_error_run > 2:
        console.print(
            f"longest run of consecutive failures: [bold]{report.longest_error_run}[/] "
            f"in {report.longest_error_run_session[:8]}"
        )
    if report.plan_sessions:
        console.print(
            f"plan mode: [bold]{report.plan_sessions}[/] session(s), "
            f"{report.plans_proposed} plan(s) proposed, {report.plans_approved} approved"
        )

    today = datetime.now(UTC).date()
    for heading, rows in (
        ("errors by kind", report.errors_by_kind),
        ("most repeated failures", report.top_failures),
    ):
        if not rows:
            continue
        table = Table(show_header=True, header_style="bold", box=None, title=heading,
                      title_justify="left", title_style="bold")
        table.add_column("kind" if "kind" in heading else "failure")
        table.add_column("count", justify="right")
        table.add_column("last seen", justify="right")
        for row in rows:
            # A count with no date on it is how a solved problem stays top of the table:
            # this report's first real use ranked a failure that had been fixed a
            # fortnight earlier at number one, with 114.
            age = (today - date.fromisoformat(row.last)).days if row.last else None
            stale = age is not None and age > 7
            when = "—" if age is None else "today" if age == 0 else f"{age}d ago"
            table.add_row(
                f"[dim]{row.key}[/]" if stale else row.key,
                f"[dim]{row.count}[/]" if stale else str(row.count),
                f"[dim]{when}[/]" if stale else when,
            )
        console.print()
        console.print(table)
        if any(r.last and (today - date.fromisoformat(r.last)).days > 7 for r in rows):
            console.print("[dim]dimmed rows last happened over a week ago[/]")


@app.command("usage")
def usage_command(
    since: Annotated[str, typer.Option("--since", help="Window: 24h, 7d, 30d, or all")] = "7d",
    by: Annotated[str, typer.Option("--by", help="model | day | session | role")] = "model",
    as_json: Annotated[bool, typer.Option("--json", help="One JSON object per line")] = False,
    delegations: Annotated[
        bool, typer.Option("--delegations", help="Count delegate calls and subagents per day")
    ] = False,
) -> None:
    """Tokens and requests per model, day, session or role, from every completion
    recorded. `--by role` shows which model served the main agent and which served
    its subagents; `--delegations` counts how often it delegated."""
    if by not in ("model", "day", "session", "role"):
        raise typer.BadParameter("--by is model, day, session or role")
    if delegations:
        _run(_delegations(since, as_json))
        return
    _run(_usage(since, by, as_json))


async def _delegations(since: str, as_json: bool) -> None:
    runtime = await Runtime.create()
    try:
        rows = await runtime.store.delegation_rollup(since=_since(since))
    finally:
        await runtime.aclose()
    if as_json:
        for row in rows:
            _emit_json(asdict(row))
        return
    if not rows:
        console.print(f"[dim]no delegations recorded in the last {since}[/]")
        return
    table = Table(show_header=True, header_style="bold", box=None)
    for column in ("day", "calls", "subagents", "background", "writing"):
        table.add_column(column, justify="left" if column == "day" else "right")
    for row in rows:
        table.add_row(row.day, str(row.calls), str(row.subagents), str(row.background), str(row.writing))
    table.add_row(
        "[bold]total[/]",
        *(str(sum(getattr(r, f) for r in rows)) for f in ("calls", "subagents", "background", "writing")),
    )
    console.print(table)


def _since(window: str) -> datetime | None:
    if window == "all":
        return None
    match = re.fullmatch(r"(\d+)([hd])", window)
    if match is None:
        raise typer.BadParameter("--since is like 24h, 7d, or all")
    amount, unit = int(match.group(1)), match.group(2)
    delta = timedelta(hours=amount) if unit == "h" else timedelta(days=amount)
    return datetime.now(UTC) - delta


async def _usage(since: str, by: str, as_json: bool) -> None:
    runtime = await Runtime.create()
    try:
        rows = await runtime.store.usage_rollup(since=_since(since), by=by)
    finally:
        await runtime.aclose()
    if as_json:
        for row in rows:
            _emit_json(asdict(row))
        return
    if not rows:
        console.print(f"[dim]no completions recorded in the last {since}[/]")
        return
    table = Table(show_header=True, header_style="bold", box=None)
    columns = (
        by,
        "requests",
        "failed",
        "prompt",
        "completion",
        "cache read",
        "cache write",
        "reasoning",
        "time",
    )
    for column in columns:
        table.add_column(column, justify="left" if column == by else "right")
    totals = [0, 0, 0, 0, 0, 0, 0, 0.0]
    for row in rows:
        values = (
            row.requests,
            row.failures,
            row.prompt_tokens,
            row.completion_tokens,
            row.cache_read_tokens,
            row.cache_write_tokens,
            row.reasoning_tokens,
            row.duration_ms,
        )
        table.add_row(row.key if by != "session" else row.key[:8], *_usage_cells(values))
        for k, value in enumerate(values):
            totals[k] += value
    table.add_row("[bold]total[/]", *_usage_cells(tuple(totals)))
    console.print(table)


def _usage_cells(values: tuple[Any, ...]) -> list[str]:
    requests, failures, prompt, completion, cache_read, cache_write, reasoning, duration = values
    return [
        str(int(requests)),
        str(int(failures)) if failures else "",
        f"{int(prompt):,}",
        f"{int(completion):,}",
        f"{int(cache_read):,}" if cache_read else "",
        f"{int(cache_write):,}" if cache_write else "",
        f"{int(reasoning):,}" if reasoning else "",
        f"{duration / 1000:.0f}s",
    ]


@app.command(name="audit")
def audit_command(
    session: Annotated[
        str | None, typer.Argument(help="Session id or prefix; the newest when omitted")
    ] = None,
    denied: Annotated[bool, typer.Option("--denied", help="Only what was refused")] = False,
    as_json: Annotated[bool, typer.Option("--json", help="One JSON object per line")] = False,
) -> None:
    """Every permission decision a session caused, subagents included."""
    _run(_audit(session, denied, as_json))


async def _audit(session: str | None, denied: bool, as_json: bool) -> None:
    runtime = await Runtime.create()
    try:
        target = session
        if target is None:
            newest = await runtime.store.list_sessions(limit=1, profile=runtime.config.profile)
            if not newest:
                console.print("[dim]no sessions yet[/]")
                return
            target = newest[0].id
        elif len(target) < 16:
            candidates = [
                s
                for s in await runtime.store.list_sessions(
                    limit=500, profile=runtime.config.profile
                )
                if s.id.startswith(target)
            ]
            if len(candidates) != 1:
                console.print(f"[red]{target!r} matches {len(candidates)} sessions[/]")
                raise typer.Exit(2)
            target = candidates[0].id
        rows = await runtime.store.permission_events(target, denied_only=denied)
        if as_json:
            for row in rows:
                record = {
                    "ts": row.ts.isoformat(),
                    "tool": row.tool,
                    "action": row.action,
                    "resource": row.resource,
                    "mode": row.mode,
                    "allowed": row.allowed,
                    "reason": row.reason,
                    "prompted": row.prompted,
                    "findings": list(row.findings),
                    "via": row.subagent_session_id,
                }
                _emit_json(record)
            return
        if not rows:
            console.print(f"[dim]no permission decisions recorded for {target[:8]}[/]")
            return
        table = Table(show_header=True, header_style="bold", box=None)
        for column in ("time", "tool", "action", "resource", "mode", "outcome", "reason", "via"):
            table.add_column(column)
        for row in rows:
            outcome = "[green]allowed[/]" if row.allowed else "[red]denied[/]"
            findings = f" [{', '.join(row.findings)}]" if row.findings else ""
            table.add_row(
                row.ts.strftime("%H:%M:%S"),
                row.tool or "",
                row.action,
                ((row.resource or "")[:60]) + findings,
                row.mode,
                outcome + (" ·asked" if row.prompted else ""),
                row.reason.replace("_", " "),
                (row.subagent_session_id or "")[:8],
            )
        console.print(table)
    finally:
        await runtime.aclose()


config_app = typer.Typer(
    help="The effective configuration, and the one edit that cannot be eyeballed after.",
    invoke_without_command=True,
)
app.add_typer(config_app, name="config")


@config_app.callback()
def config_command(
    ctx: typer.Context,
    show_path: Annotated[bool, typer.Option("--path", help="Print the config file path")] = False,
    explain: Annotated[
        bool, typer.Option("--explain", help="Describe every setting, not just the set ones")
    ] = False,
) -> None:
    """Show the effective configuration."""
    if ctx.invoked_subcommand is not None:
        return

    if show_path:
        console.print(str(global_config_path()))
        return

    config = load_config()

    if explain:
        from ramp.config.explain import explain as describe

        table = Table(show_header=True, header_style="bold", box=None, pad_edge=False)
        table.add_column("setting")
        table.add_column("value")
        table.add_column("what it does")
        for setting in describe(config):
            value = setting.render_value()
            table.add_row(
                setting.key,
                f"[dim]{value}[/]" if setting.is_default else f"[green]{value}[/]",
                setting.description,
            )
        console.print(table)
        _print_inert_keys(config)
        console.print(f"\n[dim]green = changed from the default · file: {global_config_path()}[/]")
        return

    console.print(f"[dim]profile: {config.profile}[/]")
    console.print(_config_yaml(config))


@config_app.command("migrate")
def config_migrate(
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Write without asking")] = False,
) -> None:
    """Write an explicit `roles:` tree and remove the keys it supersedes."""
    from ramp.config.write import ConfigWriteError, key_lines, remove_key, set_block

    config = load_config()
    path = global_config_path()

    # Derived through `role_chain`, so the tree written is byte-for-byte the routing
    # already in force -- a migration that changed which model ran would be a different
    # and much worse thing than one that writes down what was already true.
    chains = {role: config.model.role_chain(role) for role in ROLES}
    chains = {role: refs for role, refs in chains.items() if refs}
    if not chains:
        console.print("[yellow]nothing to migrate[/] — no model is configured at all")
        console.print("[dim]`waive scan --auto` finds what this machine can reach[/]")
        raise typer.Exit(1)

    # What the file names, not what the model sets: a key present as `null` is still
    # part of the superseded dialect, and its comment still explains a key being removed.
    doomed = [key for key in LEGACY_KEYS if key_lines(path, "model", key)]
    if not doomed and config.model.roles:
        console.print("[green]already migrated[/] — `model.roles` is the only dialect here")
        return

    console.print(f"[dim]{path}[/]\n")
    console.print("[bold]roles to write[/] [dim](the routing already in force)[/]")
    for role, refs in chains.items():
        console.print(f"  [green]{role:11}[/] {refs[0]}")
        for backup in refs[1:]:
            console.print(f"  {'':11} [dim]↳ {backup}[/]")

    removals = {key: key_lines(path, "model", key) for key in doomed}
    if removals:
        console.print("\n[bold]lines to remove[/]")
        for lines in removals.values():
            for line in lines:
                console.print(f"  [red]-[/] [dim]{line}[/]")

    if not yes and not typer.confirm("\nwrite this?", default=False):
        console.print("[dim]not written[/]")
        return

    try:
        set_block(path, "model", "roles", chains)
        for key in removals:
            remove_key(path, "model", key)
    except ConfigWriteError as exc:
        console.print(f"[red]could not write config:[/] {exc}")
        raise typer.Exit(1) from exc

    console.print(f"[green]✓[/] migrated · {len(removals)} key(s) removed")


def _config_yaml(config: Config) -> str:
    """The effective config as YAML, with every plain api_key shown as «set»."""
    import yaml

    from ramp.config.secrets import describe_key

    dumped = config.model_dump(mode="json", exclude_none=True)
    for provider in dumped.get("providers") or []:
        if provider.get("api_key"):
            provider["api_key"] = describe_key(provider["api_key"])
    return yaml.safe_dump(dumped, sort_keys=False, allow_unicode=True)


@app.command(name="doctor")
def doctor_command(
    probe: Annotated[
        bool,
        typer.Option("--probe/--no-probe", help="Send one tiny tool call to the main model"),
    ] = True,
) -> None:
    """Check everything a first run depends on, and say what to do about each."""
    _run(_doctor(probe))


async def _doctor(probe: bool) -> None:
    from ramp.cli.doctor import diagnose

    runtime = await Runtime.create()
    try:
        checks = await diagnose(runtime, probe=probe)
    finally:
        await runtime.aclose()
    marks = {"ok": "[green]✓[/]", "warn": "[yellow]![/]", "fail": "[red]✗[/]"}
    for check in checks:
        console.print(f"{marks[check.status]} [bold]{check.name}[/]  {escape(check.detail)}")
    failed = sum(check.status == "fail" for check in checks)
    warned = sum(check.status == "warn" for check in checks)
    console.print(
        f"\n[dim]{failed} problem(s), {warned} warning(s)[/]" if failed or warned else "\n[dim]all good[/]"
    )
    if failed:
        raise typer.Exit(1)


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
        # A context, so ``web.enabled`` / consent and the browser probe match what a
        # session would see. ``available()`` with no context is the schema preview
        # and fails open on config.
        ctx = runtime.tool_context("tools", delegate=False)
        for tool in runtime.registry.available(ctx):
            table.add_row(
                tool.name,
                tool.toolset,
                tool.permission_action or "[dim]none[/]",
                tool.description.split(".")[0][:60],
            )
        console.print(table)
    finally:
        await runtime.aclose()


@app.command()
def goal(
    text: Annotated[list[str] | None, typer.Argument(help="What you want done")] = None,
    turns: Annotated[int, typer.Option("--turns", "-n", help="Turn budget")] = 25,
    until: Annotated[
        str | None, typer.Option("--until", help="Stop when this command exits 0")
    ] = None,
    model: Annotated[str | None, typer.Option("--model", "-m")] = None,
    workdir: Annotated[Path | None, typer.Option("--dir", "-C")] = None,
    yes: Annotated[bool, typer.Option("--yes", "-y")] = False,
    metric: Annotated[
        str | None,
        typer.Option("--metric", help="A command whose stdout is the number to improve"),
    ] = None,
    minimize: Annotated[bool, typer.Option("--minimize", help="Lower is better")] = False,
    maximize: Annotated[bool, typer.Option("--maximize", help="Higher is better")] = False,
    target: Annotated[
        float | None, typer.Option("--target", help="Stop once the metric reaches this")
    ] = None,
    plateau: Annotated[
        int, typer.Option("--plateau", help="Stop after this many turns without improvement")
    ] = 3,
    json_output: Annotated[
        bool, typer.Option("--json", help="Newline-delimited JSON events on stdout (docs/EVENTS.md)")
    ] = False,
) -> None:
    """Work toward a goal across many turns until it is done or the budget runs out.

    With --until the stopping condition is objective. Without it, ramp asks the model
    to judge -- in a turn of its own, because a model asked to declare itself finished
    mid-answer says "done" about unfinished work.

    With --metric the goal is a number: each turn is measured and kept only when it
    beats the best so far; otherwise the tree is reverted. --until then gates what may
    be kept rather than stopping the loop.
    """
    goal_text = " ".join(text) if text else ""
    if not goal_text:
        console.print("[red]give it a goal[/]")
        raise typer.Exit(2)
    options = _metric_options(metric, minimize, maximize, target, plateau)
    _run(_goal(goal_text, turns, until, model, workdir, yes, options, json_output=json_output))


@dataclass(slots=True)
class MetricOptions:
    command: str
    direction: str
    target: float | None
    plateau: int


def _metric_options(
    metric: str | None, minimize: bool, maximize: bool, target: float | None, plateau: int
) -> MetricOptions | None:
    """Exit 2 on every combination that would run and do the wrong thing: a direction
    is required because a default reverts every good turn without a word."""
    if metric is None:
        if minimize or maximize or target is not None:
            console.print("[red]--minimize, --maximize and --target need --metric[/]")
            raise typer.Exit(2)
        return None
    if minimize == maximize:
        console.print("[red]--metric needs exactly one of --minimize or --maximize[/]")
        raise typer.Exit(2)
    if plateau < 1:
        console.print("[red]--plateau must be at least 1[/]")
        raise typer.Exit(2)
    return MetricOptions(
        command=metric,
        direction="minimize" if minimize else "maximize",
        target=target,
        plateau=plateau,
    )


async def _goal(
    goal_text: str,
    turns: int,
    until: str | None,
    model: str | None,
    workdir: Path | None,
    assume_yes: bool,
    metric: MetricOptions | None = None,
    *,
    json_output: bool = False,
) -> None:
    from ramp.agent.checkpoint import GitCheckpointer
    from ramp.agent.goal import GoalRunner, GoalTurn, TurnResult
    from ramp.agent.metric import (
        CheckpointKeeper,
        Direction,
        MetricCommand,
        MetricError,
        MetricLoop,
        guarded_paths,
    )
    from ramp.cli.jsonl import JsonRenderer
    from ramp.cli.loop import CommandCheck
    from ramp.session.events import WIRE_SCHEMA

    # With --json, stdout is the event stream and everything human goes to stderr.
    say = Console(stderr=True) if json_output else console
    runtime = await Runtime.create(workdir=workdir)
    runtime.set_confirm_handler(make_confirm_handler(say, assume_yes=assume_yes))
    if sys.stdin.isatty():
        runtime.set_ask_handler(make_ask_handler(say))

    try:
        session, actor, agent_loop = await runtime.start_session(model_ref=model)
        renderer: HeadlessRenderer | JsonRenderer = (
            JsonRenderer(quiet=True) if json_output else HeadlessRenderer(console=console)
        )
        if isinstance(renderer, JsonRenderer):
            renderer.emit({
                "type": "session", "schema_version": WIRE_SCHEMA, "session_id": session.id,
                "model": session.model or model or "", "workdir": str(runtime.workdir),
                "version": __version__, "plan": False,
            })
        check = CommandCheck(command=until, workdir=runtime.workdir) if until else None

        loop: MetricLoop | None = None
        keeper: CheckpointKeeper | None = None
        if metric is not None:
            keeper = CheckpointKeeper(
                GitCheckpointer(runtime.workdir), store=runtime.store, session_id=session.id
            )
            if not await keeper.available():
                say.print(
                    "[red]--metric needs a git repository: it reverts turns that made the number worse[/]"
                )
                raise typer.Exit(2)
            loop = MetricLoop(
                measure=MetricCommand(
                    CommandCheck(command=metric.command, workdir=runtime.workdir)
                ).measure,
                keeper=keeper,
                direction=Direction(metric.direction),
                command=metric.command,
                target=metric.target,
                plateau=metric.plateau,
                session=session.id,
                guarded_files=guarded_paths(metric.command, runtime.workdir),
            )
            try:
                baseline = await loop.baseline()
            except MetricError as exc:
                say.print(f"[red]{exc}[/]")
                raise typer.Exit(2) from None

        say.print(f"[bold]goal:[/] {goal_text}")
        if metric is not None:
            assert loop is not None
            sign = "≤" if metric.direction == "minimize" else "≥"
            say.print(
                f"[dim]up to {turns} turns · {metric.direction} `{metric.command}` · "
                f"baseline {baseline:g}"
                + (f" · target {sign} {metric.target:g}" if metric.target is not None else "")
                + f" · stop after {metric.plateau} turns without improvement"
                + (f" · kept only when `{until}` passes" if until else "")
                + "[/]\n"
            )
        else:
            say.print(
                f"[dim]up to {turns} turns · "
                + (f"until `{until}` passes" if until else "judged each turn")
                + "[/]\n"
            )

        async def one_turn(prompt: str) -> TurnResult:
            text = await renderer.run(actor, prompt)
            return TurnResult(
                text=text,
                files_changed=list(renderer.last_files_changed),
                hit_limit=renderer.last_hit_limit,
            )

        def report(turn: GoalTurn) -> None:
            if isinstance(renderer, JsonRenderer):
                renderer.emit({
                    "type": "goal_turn", "number": turn.number, "verified": turn.verified,
                    "text": turn.text, "files_changed": list(turn.files_changed),
                    "metric": (
                        {"value": turn.metric.value, "kept": turn.metric.kept}
                        if turn.metric is not None else None
                    ),
                })
            if turn.metric is not None and loop is not None and loop.history is not None:
                colour = "green" if turn.metric.kept else "yellow"
                best = loop.history
                say.print(
                    f"[dim]— turn {turn.number} · [{colour}]{turn.metric.describe()}[/{colour}]"
                    f" (best {best.best:g} at turn {best.best_turn}) —[/]"
                )
                return
            mark = (
                ""
                if turn.verified is None
                else (" [green]verified[/]" if turn.verified else " [yellow]not yet[/]")
            )
            say.print(f"[dim]— turn {turn.number}{mark} —[/]")

        from ramp.agent.loop import persistent_doom

        try:
            with persistent_doom(agent_loop):
                outcome = await GoalRunner(
                    runner=one_turn,
                    verify=(check.run if check else None),
                    max_turns=turns,
                    on_turn=report,
                    metric=loop,
                ).run(goal_text)
        except asyncio.CancelledError:
            if loop is not None:
                # Stop the actor first: reverting under a running tool would race it.
                await actor.request_cancel()
                await actor.stop()
                await loop.settle()
                say.print("[yellow]cancelled; the tree is at the best state measured[/]")
            raise

        await actor.stop()

        if isinstance(renderer, JsonRenderer):
            renderer.summary(turns=len(outcome.turns), until_ok=outcome.succeeded)
        colour = "green" if outcome.succeeded else "yellow"
        say.print(f"\n[{colour}]{outcome.summary()}[/]")
        say.print(f"[dim]{outcome.seconds:.0f}s[/]")
        if keeper is not None and keeper.baseline_row_id is not None:
            say.print(
                f"[dim]back to where the loop started: waive undo {keeper.baseline_row_id}[/]"
            )
        if not outcome.succeeded:
            raise typer.Exit(1)
    finally:
        await runtime.aclose()


@app.command(name="continue")
def continue_command(
    prompt: Annotated[list[str] | None, typer.Argument(help="What to do next")] = None,
    yes: Annotated[bool, typer.Option("--yes", "-y")] = False,
) -> None:
    """Resume the most recent session, without having to copy its id."""
    _run(_continue(" ".join(prompt) if prompt else "", yes))


async def _continue(prompt: str, assume_yes: bool) -> None:
    runtime = await Runtime.create()
    try:
        sessions = await runtime.store.list_sessions(limit=1, profile=runtime.config.profile)
        if not sessions:
            console.print("[yellow]no sessions to continue[/]")
            raise typer.Exit(1)
        latest = sessions[0]
        count = await runtime.store.count_messages(latest.id)
        console.print(
            f"[dim]resuming {latest.id[:8]} ({count} messages, {latest.updated_at:%m-%d %H:%M})[/]"
        )
    finally:
        await runtime.aclose()

    if not prompt:
        console.print('[dim]give it something to do, e.g. `waive continue "now add tests"`[/]')
        raise typer.Exit(2)

    await _run_agent(prompt, None, latest.id, None, None, assume_yes, False, False)


@app.command()
def check(
    paths: Annotated[list[str] | None, typer.Argument(help="Files or dirs")] = None,
    workdir: Annotated[Path | None, typer.Option("--dir", "-C")] = None,
) -> None:
    """Run static diagnostics yourself -- the same check the agent uses."""
    _run(_check(paths, workdir))


async def _check(paths: list[str] | None, workdir: Path | None) -> None:
    from ramp.file.diagnostics import available_checkers, run_diagnostics

    root = (workdir or Path.cwd()).resolve()
    found = available_checkers(root=root)
    if not found:
        console.print(
            "[yellow]no checkers found.[/] Install ruff, mypy, pyright or tsc "
            "in the project's .venv or on PATH."
        )
        raise typer.Exit(1)

    console.print(f"[dim]running {', '.join(c.name for c in found)}…[/]")
    report = await run_diagnostics(root, paths or None)
    console.print(report.render())
    if report.errors:
        raise typer.Exit(1)


@app.command(name="init")
def init_command(
    notes: Annotated[list[str] | None, typer.Argument(help="Extra guidance")] = None,
    model: Annotated[str | None, typer.Option("--model", "-m")] = None,
    workdir: Annotated[Path | None, typer.Option("--dir", "-C")] = None,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Write without asking")] = False,
) -> None:
    """Write a project instruction file for this repository."""
    _run(_init(" ".join(notes or []), model, workdir, yes))


async def _init(notes: str, model: str | None, workdir: Path | None, assume_yes: bool) -> None:
    from ramp.context import init_prompt
    from ramp.util.fs import atomic_write_bytes

    runtime = await Runtime.create(workdir=workdir)
    runtime.set_confirm_handler(make_confirm_handler(console, assume_yes=True))
    try:
        path, existing = init_prompt.target(runtime.workdir)
        console.print(
            f"[dim]{'updating' if existing else 'creating'} {path.name} in {runtime.workdir}[/]"
        )

        _session, actor, _ = await runtime.start_session(model_ref=model)
        renderer = HeadlessRenderer(console=console, quiet=False)
        answer = await renderer.run(actor, init_prompt.build(runtime.workdir, notes))
        await actor.stop()

        draft = init_prompt.extract(answer)
        if not draft.strip():
            console.print("[yellow]no file was drafted[/] — nothing written")
            raise typer.Exit(1)

        if not assume_yes and sys.stdin.isatty():
            answer_yn = typer.prompt(
                f"write {draft.count(chr(10))} lines to {path.name}? [y/N]",
                default="n",
                show_default=False,
            )
            if not answer_yn.strip().lower().startswith("y"):
                console.print("[dim]not written[/]")
                return

        atomic_write_bytes(path, draft.encode("utf-8"))
        console.print(f"[green]✓[/] wrote {path} · {draft.count(chr(10))} lines")
    finally:
        await runtime.aclose()


archive_app = typer.Typer(help="Mirror conversations into a git repo you own.")
app.add_typer(archive_app, name="archive")


@archive_app.command("init")
def archive_init(
    remote: Annotated[str | None, typer.Option("--remote", help="Git remote URL")] = None,
    create: Annotated[
        bool, typer.Option("--create/--no-create", help="Create a private GitHub repo with gh")
    ] = True,
) -> None:
    """Set up the archive repository."""
    _run(_archive_init(remote, create))


async def _archive_init(remote: str | None, create: bool) -> None:
    from ramp.archive.repo import ArchiveRepo, mask_remote
    from ramp.config.write import set_scalar

    runtime = await Runtime.create()
    try:
        config = runtime.config.archive
        repo = ArchiveRepo(config)
        created = await repo.ensure()
        console.print(f"[green]✓[/] {'created' if created else 'using'} {repo.root}")

        url = remote or config.remote
        if create and not url:
            url = await _gh_create_repo(repo.root)

        path = global_config_path()
        set_scalar(path, "archive", "enabled", True)
        if url:
            set_scalar(path, "archive", "remote", url)
            set_scalar(path, "archive", "push", True)
            console.print(f"[green]✓[/] remote {mask_remote(url)}")
        console.print(f"[dim]updated {path}[/]")

        console.print(
            "\n[yellow]This archive is not encrypted.[/] It holds everything Waive has "
            "seen — files it read, terminal output, anything you pasted. Keep the "
            "remote private."
        )
        console.print("[dim]next: waive archive sync[/]")
    finally:
        await runtime.aclose()


async def _gh_create_repo(root: Path) -> str:
    """Create a private GitHub repo with `gh`, and report honestly if we cannot.

    ramp never handles a token: `gh` already owns the credential, and `gh auth
    setup-git` wires git to ask it. Creating the repo is the one step that needs the
    API, and gh is the only thing here that talks to it.
    """
    import asyncio

    async def gh(*args: str) -> tuple[int, str]:
        try:
            process = await asyncio.create_subprocess_exec(
                "gh",
                *args,
                cwd=str(root),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                start_new_session=True,
            )
        except (OSError, FileNotFoundError):
            return 127, "gh is not installed"
        try:
            out, _ = await asyncio.wait_for(process.communicate(), timeout=60)
        finally:
            from ramp.util.proc import release

            release(process)
        return process.returncode or 0, out.decode("utf-8", "replace").strip()

    code, _ = await gh("auth", "status")
    if code != 0:
        console.print(
            "[yellow]gh is not logged in.[/] Run [bold]gh auth login[/], then "
            "[bold]waive archive init[/] again — or set archive.remote by hand."
        )
        return ""

    code, out = await gh(
        "repo", "create", "ramp-archive", "--private", "--source", ".", "--remote", "origin"
    )
    if code != 0:
        console.print(f"[yellow]could not create the repo:[/] {out.splitlines()[-1][:200]}")
        return ""

    # Read back the remote gh actually set, rather than asking for the ssh URL. gh
    # honours the user's configured protocol -- https here -- so requesting sshUrl
    # writes a config value that disagrees with origin forever, and every sync logs
    # "remote 'origin' is …, not the configured …" while working perfectly.
    from ramp.util.git import GitError, run_git

    try:
        return (await run_git(root, "remote", "get-url", "origin")).strip()
    except GitError:
        return ""


@archive_app.command("on")
def archive_on() -> None:
    """Turn archiving on."""
    _archive_set("enabled", True, "archiving on")


@archive_app.command("off")
def archive_off() -> None:
    """Turn archiving off."""
    _archive_set("enabled", False, "archiving off")


@archive_app.command("detail")
def archive_detail(
    mode: Annotated[str, typer.Argument(help="simple | advanced")],
) -> None:
    """Choose how much of each conversation is kept."""
    if mode not in ("simple", "advanced"):
        console.print("[red]detail must be 'simple' or 'advanced'[/]")
        raise typer.Exit(2)
    _archive_set("detail", mode, f"archive detail: {mode}")


def _archive_set(key: str, value: object, message: str) -> None:
    from ramp.config.write import ConfigWriteError, set_scalar

    path = global_config_path()
    try:
        set_scalar(path, "archive", key, value)
    except ConfigWriteError as exc:
        console.print(f"[red]{exc}[/]")
        raise typer.Exit(1) from exc
    console.print(f"[green]✓[/] {message}  [dim]{path}[/]")


@archive_app.command("sync")
def archive_sync(
    push: Annotated[bool | None, typer.Option("--push/--no-push")] = None,
) -> None:
    """Export pending conversations and commit them."""
    _run(_archive_sync(push))


async def _archive_sync(push: bool | None) -> None:
    runtime = await Runtime.create()
    try:
        if not runtime.config.archive.enabled:
            console.print("[yellow]archiving is off[/] — waive archive on")
            raise typer.Exit(1)

        result = await runtime.archive_now(push=push)
        if result is None:
            return
        if result.error:
            console.print(f"[red]✗[/] {result.error}")
            raise typer.Exit(1)

        console.print(f"[green]✓[/] {result.describe()}")
        if result.push_error:
            console.print(f"[yellow]push failed:[/] {result.push_error.splitlines()[0][:200]}")
            console.print("[dim]the commit is local; the next sync will retry it[/]")
        _print_findings(result.findings, runtime)
    finally:
        await runtime.aclose()


@archive_app.command("status")
def archive_status() -> None:
    """Where the archive is, and what is waiting for it."""
    _run(_archive_status())


async def _archive_status() -> None:
    from ramp.archive.repo import ArchiveRepo, mask_remote

    runtime = await Runtime.create()
    try:
        config = runtime.config.archive
        repo = ArchiveRepo(config)
        pending = await runtime.store.pending_archive_count(runtime.config.profile)

        table = Table(show_header=False, box=None)
        table.add_row("archiving", "on" if config.enabled else "off")
        table.add_row("detail", config.detail)
        table.add_row("path", str(repo.root))
        table.add_row("repo", "yes" if await repo.exists() else "not created")
        table.add_row("branch", config.branch)
        table.add_row("remote", mask_remote(config.remote) or "(local only)")
        table.add_row("push", "yes" if config.push else "no")
        table.add_row("head", await repo.head() or "—")
        table.add_row("pending", f"{pending} message{'' if pending == 1 else 's'}")
        console.print(table)
    finally:
        await runtime.aclose()


@archive_app.command("scan")
def archive_scan() -> None:
    """Look for credential-shaped strings in what is waiting to be archived."""
    _run(_archive_scan())


async def _archive_scan() -> None:
    from ramp.archive.redact import scan_records

    runtime = await Runtime.create()
    try:
        findings = []
        sessions = await runtime.store.sessions_pending_archive(runtime.config.profile)
        for session in sessions:
            cursor = await runtime.store.archive_cursor(session.id)
            messages = await runtime.store.messages_after(session.id, cursor)
            findings.extend(scan_records(session.id, [m.to_archive() for m in messages]))

        if not findings:
            console.print(f"[green]✓[/] nothing obvious in {len(sessions)} pending session(s)")
        _print_findings(findings, runtime)
    finally:
        await runtime.aclose()


def _print_findings(findings: list, runtime: Runtime) -> None:
    if not findings:
        return
    console.print(
        f"\n[yellow]⚠ {len(findings)} credential-shaped string(s)[/] in what was archived:"
    )
    for finding in findings[:20]:
        console.print(f"  [dim]{finding.describe()}[/]")
    if len(findings) > 20:
        console.print(f"  [dim]… and {len(findings) - 20} more[/]")
    console.print("[dim]this is a pattern match, not a guarantee — it never blocks a commit[/]")
    console.print(f"[dim]full report: {runtime.paths.archive_dir / 'last_scan.json'}[/]")


providers_app = typer.Typer(help="Model providers: add a hosted one by name, list them.")
app.add_typer(providers_app, name="providers")


@providers_app.command("list")
def providers_list() -> None:
    """Every configured provider, with where its key comes from and never the key."""
    from ramp.config.secrets import describe_key

    config = load_config()
    if not config.providers:
        console.print(
            "[dim]no providers configured; `waive setup` finds them, or "
            "`waive providers add` if you know the address[/]"
        )
        return
    table = Table(show_header=True, header_style="bold", box=None, pad_edge=False)
    table.add_column("name")
    table.add_column("url")
    table.add_column("api")
    table.add_column("key")
    for provider in config.providers:
        table.add_row(provider.name, provider.url, provider.api, describe_key(provider.api_key))
    console.print(table)


@providers_app.command("remove")
def providers_remove(
    name: Annotated[str, typer.Argument(help="The provider to remove")],
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Do not ask before removing")] = False,
) -> None:
    """Remove a provider, and drop it from any role that pointed at it."""
    _run(_providers_remove(name, yes))


async def _providers_remove(name: str, assume_yes: bool) -> None:
    from ramp.config.write import (
        ConfigWriteError,
        list_entry_lines,
    )

    config = load_config()
    path = global_config_path()
    provider = next((p for p in config.providers if p.name == name), None)
    if provider is None:
        known = ", ".join(p.name for p in config.providers) or "none"
        console.print(f"[red]no provider {name!r}[/] [dim](configured: {known})[/]")
        raise typer.Exit(1)

    doomed = list_entry_lines(path, "providers", name=name)
    # What would change, computed before anything is written so the preview is honest.
    preview = {
        role: [ref for ref in config.model.role_chain(role) if ref.partition("/")[0] != name]
        for role in ROLES
    }
    losing = {
        role: refs
        for role, refs in preview.items()
        if refs != list(config.model.role_chain(role))
    }

    console.print(f"[dim]{path}[/]\n")
    console.print(f"[bold]removing {name}[/] [dim]{provider.url}[/]")
    for line in doomed:
        console.print(f"  [red]-[/] [dim]{line}[/]")
    for role, refs in losing.items():
        head = refs[0] if refs else "[red]nothing left[/]"
        console.print(f"  [yellow]{role}[/] loses a ref — now {head}")

    if not assume_yes:
        if not sys.stdin.isatty():
            # Refuse rather than delete: this edits a file a person hand-wrote and
            # commented, and there is no undo for it.
            console.print("[yellow]not removed[/] — pass --yes to remove without asking")
            raise typer.Exit(1)
        if not typer.confirm(f"remove {name} ({provider.url})?", default=False):
            console.print("[dim]not removed[/]")
            return

    try:
        outcome = drop_provider(path, config, name)
    except ConfigWriteError as exc:
        console.print(f"[red]could not write config:[/] {exc}")
        raise typer.Exit(1) from exc

    if not outcome.removed:
        console.print(f"[yellow]{name} was not in {path}[/]")
        return
    updated = f" · {len(outcome.changed)} role(s) updated" if outcome.changed else ""
    console.print(f"[green]✓[/] removed {name}{updated}")
    for role in outcome.emptied:
        console.print(
            f"  [yellow]{role} has no models left[/] — `waive setup`, or "
            f"`waive providers add <name> --url <host:port> --role {role} --model <id>`"
        )


@providers_app.command("add")
def providers_add(
    name: Annotated[str, typer.Argument(help="A preset (openrouter, openai, anthropic, gemini, deepseek, groq, mistral, together) or a name of your own")],
    url: Annotated[str | None, typer.Option("--url", help="Base URL; implied by a preset")] = None,
    api: Annotated[
        str | None, typer.Option("--api", help="openai | anthropic | gemini | bedrock; implied by a preset")
    ] = None,
    key_env: Annotated[
        str | None, typer.Option("--key-env", help="Environment variable holding the key")
    ] = None,
    key: Annotated[
        bool, typer.Option("--key", help="Read the key from a hidden prompt (or stdin) and store it in the config")
    ] = False,
    region: Annotated[str | None, typer.Option("--region", help="Bedrock region")] = None,
    auth: Annotated[str | None, typer.Option("--auth", help="gcloud | aws instead of a key")] = None,
    model: Annotated[str | None, typer.Option("--model", help="Model id to route a role to")] = None,
    role: Annotated[
        str | None, typer.Option("--role", help="main | subagent | mechanical: make --model this role's primary")
    ] = None,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Never prompt")] = False,
) -> None:
    """Add a provider and probe it. `waive providers add openrouter` is the whole command
    when OPENROUTER_API_KEY is exported; otherwise it asks for the key once.

    The key never goes on the command line. It is referenced from the environment,
    or read from a hidden prompt (or stdin) and stored in the config file, which is
    then made private to you.
    """
    _run(_providers_add(name, url, api, key_env, key, region, auth, model, role, yes))




def _read_key(prompt: str) -> str:
    if sys.stdin.isatty():
        return str(typer.prompt(prompt, hide_input=True)).strip()
    return sys.stdin.readline().strip()


async def _providers_add(
    name: str,
    url: str | None,
    api: str | None,
    key_env: str | None,
    key: bool,
    region: str | None,
    auth: str | None,
    model: str | None,
    role: str | None,
    assume_yes: bool,
) -> None:
    from ramp.config.secrets import ENV_REF_PREFIX, describe_key
    from ramp.provider.hosted import PRESETS

    preset = PRESETS.get(name)
    if url is None and preset is None:
        console.print(
            f"[red]{name} is not a preset[/]; give its base URL with --url "
            f"(presets: {', '.join(PRESETS)})"
        )
        raise typer.Exit(2)
    url = (url or (preset.url if preset else "")).rstrip("/")
    if not url.startswith(("http://", "https://")):
        console.print("[red]--url must start with http:// or https://[/]")
        raise typer.Exit(2)
    api = api or (preset.api if preset else "openai")
    if role is not None and role not in ROLES:
        console.print(f"[red]--role must be one of {', '.join(ROLES)}[/]")
        raise typer.Exit(2)
    if role is not None and model is None:
        console.print("[red]--role needs --model: the id this role should run[/]")
        raise typer.Exit(2)

    # The key: a reference to the environment when the variable is set, a stored value
    # when the person pastes one, and an unset reference with a warning otherwise.
    env_name = key_env or (preset.key_env if preset else None)
    ref: str | None = None
    stored_plain = False
    if key:
        value = _read_key("key")
        if not value:
            console.print("[red]no key given[/]")
            raise typer.Exit(2)
        ref, stored_plain = value, True
    elif env_name:
        if os.environ.get(env_name):
            ref = f"{ENV_REF_PREFIX}{env_name}"
        elif sys.stdin.isatty() and not assume_yes:
            value = _read_key(f"{env_name} is not set; paste the key to store it (empty to reference the variable)")
            if value:
                ref, stored_plain = value, True
            else:
                ref = f"{ENV_REF_PREFIX}{env_name}"
        else:
            ref = f"{ENV_REF_PREFIX}{env_name}"
    elif auth is None and api != "openai":
        console.print(f"[yellow]{api} needs a key: pass --key-env NAME or --key[/]")

    entry: dict[str, Any] = {"name": name, "url": url}
    if api != "openai":
        entry["api"] = api
    if ref is not None:
        entry["api_key"] = ref
    if region:
        entry["region"] = region
    if auth:
        entry["auth"] = auth

    path = global_config_path()
    existing = load_config().providers
    same = next((p for p in existing if p.url.rstrip("/") == url or p.name == name), None)
    if same is not None and same.url.rstrip("/") == url:
        # `merge_list` would skip it silently, and "added" would then be a lie.
        console.print(f"[dim]{url} is already configured as {same.name}; nothing written[/]")
        name, entry = same.name, {"name": same.name, "url": same.url, "api_key": same.api_key, "api": same.api}
        ref = same.api_key
    else:
        if same is not None and same.name == name:
            # The name is taken by a *different* url: the box moved. `merge_list` raises
            # here on purpose -- writing the name against one url while roles resolve
            # against another is how a scan once pointed every ref at the wrong port --
            # but "rename one of them" was the only way out, so a machine that changed
            # address could not be re-pointed at all without hand-editing YAML. Remove
            # then merge, which is the same write in two steps and keeps that guard for
            # every case it was built for.
            from ramp.config.write import remove_list_entry

            console.print(f"[yellow]{name} moves[/] {same.url} → {url}")
            remove_list_entry(path, "providers", name=name)
        try:
            merge_list(path, "providers", [entry])
        except ConfigWriteError as exc:
            console.print(f"[red]could not write config:[/] {exc}")
            raise typer.Exit(1) from exc
        if stored_plain:
            os.chmod(path, 0o600)
        console.print(f"[green]✓[/] added {name} ({url}, {api}) to {path}")
    console.print(f"  key: {describe_key(ref)}" + (" · stored in the config, file mode 0600" if stored_plain else ""))
    if ref is not None and ref.startswith(ENV_REF_PREFIX) and not os.environ.get(env_name or ""):
        console.print(f"  [yellow]export {env_name}=… before running Waive; the reference is written, the value is not[/]")

    if role is not None and model is not None:
        config = load_config()
        target = f"{name}/{model}"
        chains = config.model.chains_with_primary(role, target)
        try:
            set_block(path, "model", "roles", chains)
        except ConfigWriteError as exc:
            console.print(f"[red]could not write roles:[/] {exc}")
            raise typer.Exit(1) from exc
        console.print(f"[green]✓[/] {role} now runs {target} first")

    probe = ProviderConfig(**entry)
    healthy, models, error = await _probe_provider(probe)
    if healthy:
        console.print(f"[green]✓[/] {url} serves {len(models)} model{'s' if len(models) != 1 else ''}")
        for info in models[:8]:
            window = f"{info.context_window:,}" if info.context_window else "?"
            console.print(f"    {info.id}  [dim]{window}[/]")
        if len(models) > 8:
            console.print(f"    [dim]… `waive models` lists all {len(models)}[/]")
        if role is None:
            console.print(f"[dim]route a role: waive providers add {name} --role main --model <id>, or /model {name}/<id> in the TUI[/]")
    else:
        console.print(f"[yellow]not reachable yet:[/] {error}")


async def _probe_provider(provider: ProviderConfig) -> tuple[bool, list[ModelInfo], str]:
    """What the new provider serves, through the registry so the key and the wire are
    the ones a session would use. Never raises: an unset key is a report, not a crash."""
    from ramp.error.types import ConfigError

    try:
        registry = ProviderRegistry(Config(providers=[provider]), default_home() / "cache")
    except ConfigError as exc:
        return False, [], str(exc)
    try:
        if provider.name in registry.unavailable:
            return False, [], registry.unavailable[provider.name]
        models = await registry.models_for(provider.name)
        snapshot = registry.discovery_snapshot(provider.name)
    finally:
        await registry.aclose()
    if models:
        return True, models, ""
    error = snapshot.error if snapshot is not None and snapshot.error else "no models listed"
    return False, [], error


memory_app = typer.Typer(help="Inspect what Waive remembers between sessions.")
app.add_typer(memory_app, name="memory")


@memory_app.command("list")
def memory_list() -> None:
    """Show everything ramp is carrying into each conversation."""
    _run(_memory_list())


async def _memory_list() -> None:
    runtime = await Runtime.create()
    try:
        scopes = runtime.memory.scopes()
        if not scopes:
            console.print("[dim]nothing remembered[/]")
            return
        for scope in scopes:
            content = runtime.memory.read(scope)
            if content:
                console.print(f"[bold]{scope}[/]")
                for line in content.splitlines():
                    console.print(f"  {line}")
                console.print()
        hidden = runtime.memory.hidden()
        total = sum(len(runtime.memory.read(s)) for s in scopes)
        console.print(f"[dim]{total} chars, budget {runtime.memory.budget}[/]")
        if hidden:
            cut = ", ".join(
                f"{scope} ({'all' if n >= len(runtime.memory.read(scope)) else f'last {n}'})"
                for scope, n in hidden.items()
            )
            console.print(
                f"[yellow]over budget: the model never sees {cut}. "
                "Raise memory.budget or `waive memory forget` what is stale.[/]"
            )
    finally:
        await runtime.aclose()


@memory_app.command("add")
def memory_add(
    text: Annotated[str, typer.Argument(help="The fact to remember")],
    scope: Annotated[str, typer.Option("--scope", "-s")] = "project",
) -> None:
    """Record a durable fact yourself."""
    _run(_memory_write("add", scope, text))


@memory_app.command("forget")
def memory_forget(
    text: Annotated[str, typer.Argument(help="Substring of the entry to drop")],
    scope: Annotated[str, typer.Option("--scope", "-s")] = "project",
) -> None:
    """Remove a remembered fact."""
    _run(_memory_write("forget", scope, text))


@memory_app.command("distill")
def memory_distill(
    session: Annotated[
        str | None, typer.Option("--session", help="Session id or prefix; the newest when omitted")
    ] = None,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Show what would be kept")] = False,
    apply: Annotated[bool, typer.Option("--apply", help="Write without asking")] = False,
    force: Annotated[
        bool, typer.Option("--force", help="Distil a session already distilled")
    ] = False,
) -> None:
    """Ask the mechanical model what a finished session taught, and keep it."""
    code = _run(_memory_distill(session, dry_run, apply, force))
    if code:
        raise typer.Exit(code)


async def _memory_distill(session: str | None, dry_run: bool, apply: bool, force: bool) -> int:
    from rich.markup import escape

    runtime = await Runtime.create()
    try:
        try:
            target = await _resolve_session(runtime, session)
        except LookupError as exc:
            console.print(f"[red]{escape(str(exc))}[/]")
            return 2
        outcome = await runtime.distill_session(target, apply=False, force=force)
        if not outcome.performed:
            if outcome.reason.startswith("malformed"):
                console.print(f"[red]✗ {escape(outcome.reason)}[/]")
                console.print(f"[dim]{escape(outcome.raw[:300])}[/]")
                return 1
            console.print(f"[dim]{escape(outcome.reason)}[/]")
            return 0
        for fact in outcome.facts:
            # `escape` covers the brackets too: Rich read `[project]` as a markup
            # tag and dropped it, so every kept fact printed without its scope.
            console.print(f"[green]+[/] {escape(f'[{fact.scope}]')} {escape(fact.text)}")
        for fact, why in outcome.skipped_facts:
            console.print(f"[dim]  skipped ({why}): {escape(fact.text[:80])}[/]")
        for proposal in outcome.proposals:
            mark = "~ patch" if proposal.action == "patch" else "+ create"
            console.print(f"[green]{mark}[/] {proposal.name} [dim]({escape(proposal.reason)})[/]")
        for proposal, why in outcome.skipped_proposals:
            console.print(f"[dim]  skipped ({why}): {proposal.action} {proposal.name}[/]")
        if dry_run:
            return 0
        if not apply:
            if not sys.stdin.isatty():
                console.print("[dim]no terminal to confirm in; nothing written (pass --apply)[/]")
                return 0
            if not typer.confirm("apply?", default=False):
                return 0
        applied = await runtime.distill_session(target, apply=True, force=True)
        console.print(
            f"[green]✓[/] {len(applied.facts)} fact(s) remembered, "
            f"{len(applied.proposals)} proposal(s) staged"
            + (" -- `waive skills proposals` to review" if applied.proposals else "")
        )
        return 0
    finally:
        await runtime.aclose()


async def _export_session(runtime: Runtime, prefix: str) -> None:
    """One session as JSONL: a header line, then every message in archive form.

    For bug reports, where "what did it do" was answerable only by resuming the session
    or opening the database. `to_archive` is the lossless form -- reasoning, tool calls,
    token counts, timestamps -- and every string in it goes through `redact`, because
    the point of an export is to be pasted somewhere public.
    """
    import json

    from ramp import __version__
    from ramp.util.secrets import redact

    try:
        session_id = await _resolve_session(runtime, prefix)
    except LookupError as exc:
        console.print(f"[red]{exc}[/]")
        raise typer.Exit(1) from exc
    session = await runtime.store.get_session(session_id)
    count = await runtime.store.count_messages(session_id)
    messages = await runtime.store.get_messages(session_id, limit=max(count, 1))

    def masked(value: object) -> object:
        if isinstance(value, str):
            return redact(value)
        if isinstance(value, dict):
            return {k: masked(v) for k, v in value.items()}
        if isinstance(value, list):
            return [masked(v) for v in value]
        return value

    header = {
        "session": session_id,
        "model": session.model if session else None,
        "messages": len(messages),
        "ramp": __version__,
    }
    sys.stdout.write(json.dumps(header) + "\n")
    for message in messages:
        sys.stdout.write(json.dumps(masked(message.to_archive()), default=str) + "\n")


async def _resolve_session(runtime: Runtime, session: str | None) -> str:
    """A full session id from a prefix, or the newest in the profile."""
    if session is None:
        newest = await runtime.store.list_sessions(limit=1, profile=runtime.config.profile)
        if not newest:
            raise LookupError("no sessions yet")
        return newest[0].id
    if len(session) >= 16:
        return session
    candidates = [
        s
        for s in await runtime.store.list_sessions(limit=500, profile=runtime.config.profile)
        if s.id.startswith(session)
    ]
    if len(candidates) != 1:
        raise LookupError(f"{session!r} matches {len(candidates)} sessions")
    return candidates[0].id


async def _memory_write(action: str, scope: str, text: str) -> None:
    runtime = await Runtime.create()
    try:
        if action == "add":
            runtime.memory.append(scope, text)
            console.print(f"[green]✓[/] remembered in {scope}")
        elif runtime.memory.remove(scope, text):
            console.print(f"[green]✓[/] removed from {scope}")
        else:
            console.print(f"[yellow]nothing matching {text!r} in {scope}[/]")
            raise typer.Exit(1)
    finally:
        await runtime.aclose()


plugins_app = typer.Typer(
    help="Plugins: skills, hooks and MCP servers installed together from one repository.",
    no_args_is_help=True,
)
app.add_typer(plugins_app, name="plugins")


def _plugin_store() -> Any:
    from ramp.config.loader import default_home
    from ramp.plugins import PluginStore

    return PluginStore(default_home() / "plugins")


async def _plugin_fetch(source_spec: str, yes: bool, force: bool, *, replacing: str | None = None) -> int:
    """Fetch, read, scan, show, confirm, install -- `add` and `update` alike."""
    from rich.markup import escape

    from ramp.context.skill_guard import highest, render
    from ramp.context.skill_install import SkillInstallError
    from ramp.plugins import PluginError, read_manifest, scan

    installer, _paths = _installer()
    try:
        source = installer.resolve(source_spec)
        fetched = await installer.fetch(source)
    except SkillInstallError as exc:
        console.print(f"[red]✗ {escape(str(exc))}[/]")
        return 2
    try:
        root = fetched.root / source.subpath if source.subpath else fetched.root
        try:
            plugin = read_manifest(root)
        except PluginError as exc:
            console.print(f"[red]✗ {escape(str(exc))}[/]")
            return 2
        if replacing is not None and plugin.name != replacing:
            console.print(f"[red]✗ the source now names itself {plugin.name!r}, not {replacing!r}[/]")
            return 2
        console.print(f"source  {escape(source.describe())}  {fetched.commit[:7] or ''}")
        for line in plugin.describe():
            console.print(escape(line))
        findings = scan(plugin)
        for line in render(findings):
            console.print(f"  [yellow]{escape(line)}[/]")
        if highest(findings) == "high" and not force:
            console.print("[red]✗ high findings; read them, then --force to install anyway[/]")
            return 1
        if not yes and not typer.confirm(f"install {plugin.name}?", default=False):
            return 1
        commit = fetched.commit
        if not commit and (root / ".git").exists():
            # A local checkout: pin what was installed all the same.
            from ramp.util.git import GitError, run_git

            try:
                commit = (await run_git(root, "rev-parse", "HEAD")).strip()
            except GitError:
                commit = ""
        installed = _plugin_store().install(root, source=source_spec, commit=commit)
        console.print(f"[green]✓[/] {installed.name} {installed.version} installed — restart Waive to load it")
        return 0
    finally:
        installer.discard(fetched)


@plugins_app.command("add")
def plugins_add(
    source: Annotated[str, typer.Argument(help="owner/repo[/sub/path][#ref], a git URL, or a path")],
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Do not ask")] = False,
    force: Annotated[bool, typer.Option("--force", help="Install past high findings")] = False,
) -> None:
    """Fetch a plugin, scan everything it would run, show it, and install it when you say so."""
    code = _run(_plugin_fetch(source, yes, force))
    if code:
        raise typer.Exit(code)


@plugins_app.command("list")
def plugins_list() -> None:
    """Installed plugins and what each one adds."""
    plugins = _plugin_store().installed()
    if not plugins:
        console.print("[dim]no plugins installed — waive plugins add <source>[/]")
        return
    for plugin in plugins:
        state = "" if plugin.enabled else " [yellow](disabled)[/]"
        console.print(f"[bold]{plugin.name}[/] {plugin.version}{state}  [dim]{plugin.source} @ {plugin.commit[:7]}[/]")
        for line in plugin.describe()[1:]:
            console.print(f"[dim]{line}[/]", markup=True, highlight=False)


@plugins_app.command("update")
def plugins_update(
    name: Annotated[str, typer.Argument(help="The plugin to update")],
    yes: Annotated[bool, typer.Option("--yes", "-y")] = False,
    force: Annotated[bool, typer.Option("--force")] = False,
) -> None:
    """Fetch the plugin's source again; show the new findings before replacing it."""
    plugin = _plugin_store().find(name)
    if plugin is None:
        console.print(f"[red]no plugin named {name!r}[/]")
        raise typer.Exit(2)
    code = _run(_plugin_fetch(plugin.source, yes, force, replacing=name))
    if code:
        raise typer.Exit(code)


@plugins_app.command("disable")
def plugins_disable(name: Annotated[str, typer.Argument()]) -> None:
    """Keep it installed but load none of it."""
    _plugin_toggle(name, False)


@plugins_app.command("enable")
def plugins_enable(name: Annotated[str, typer.Argument()]) -> None:
    """Load a disabled plugin again."""
    _plugin_toggle(name, True)


def _plugin_toggle(name: str, enabled: bool) -> None:
    from ramp.plugins import PluginError

    try:
        _plugin_store().set_enabled(name, enabled)
    except PluginError as exc:
        console.print(f"[red]{exc}[/]")
        raise typer.Exit(2) from None
    console.print(f"{name} {'enabled' if enabled else 'disabled'} — restart Waive to apply")


@plugins_app.command("remove")
def plugins_remove(name: Annotated[str, typer.Argument()]) -> None:
    """Uninstall a plugin."""
    from ramp.plugins import PluginError

    try:
        _plugin_store().remove(name)
    except PluginError as exc:
        console.print(f"[red]{exc}[/]")
        raise typer.Exit(2) from None
    console.print(f"removed {name}")


skills_app = typer.Typer(
    help="Skills: the procedures the model can read, and where they come from.",
    invoke_without_command=True,
)
app.add_typer(skills_app, name="skills")


@skills_app.callback()
def skills_root(ctx: typer.Context) -> None:
    """List skills; `add`, `remove`, `update` manage the ones from elsewhere."""
    if ctx.invoked_subcommand is None:
        _run(_skills_list(None))


@skills_app.command("list")
def skills_list(
    task: Annotated[str | None, typer.Argument(help="Filter skills by name or description")] = None,
) -> None:
    """List available skills, optionally filtered."""
    _run(_skills_list(task))


async def _skills_list(task: str | None) -> None:
    from ramp.context.skill_install import Manifest

    runtime = await Runtime.create()
    try:
        loaded = runtime.skills.load()
        if not loaded:
            console.print("[dim]no skills found[/]")
            console.print(f"[dim]add markdown files to {runtime.paths.skills_dir}[/]")
            return

        found = runtime.skills.matching(task or "")
        if task:
            console.print(f"[dim]matching: {task}[/]\n")

        installed = Manifest(runtime.paths.skills_dir / "installed.json").load()
        table = Table(show_header=True, header_style="bold", box=None)
        table.add_column("skill")
        table.add_column("description")
        table.add_column("source")
        for skill in found:
            table.add_row(
                skill.name, skill.description[:60], _skill_source(skill, runtime, installed)
            )
        console.print(table)
        if not found:
            console.print(f"[dim]no skill matching {task!r}[/]")
        else:
            console.print(f"\n[dim]{len(found)} of {len(loaded)} skills[/]")
    finally:
        await runtime.aclose()


def _skill_source(skill: Any, runtime: Runtime, installed: dict[str, Any]) -> str:
    """Where a skill came from, for the list: installed, profile, project, a corpus,
    or the box."""
    if skill.path is None:
        return ""
    entry = installed.get(skill.name)
    if entry is not None and skill.path.is_relative_to(runtime.paths.skills_dir):
        commit = f"@{entry.commit[:7]}" if entry.commit else ""
        return f"installed {entry.source.get('spec') or entry.source.get('url', '')}{commit}"
    if skill.path.is_relative_to(runtime.paths.skills_dir):
        return "profile"
    if skill.path.is_relative_to(runtime.workdir):
        return "project"
    if skill.path.is_relative_to(PACKAGED_SKILLS):
        return "packaged"
    for corpus in DEFAULT_SKILL_PATHS:
        if skill.path.is_relative_to(corpus):
            return str(corpus).replace(str(Path.home()), "~")
    return skill.path.parent.name


def _installer() -> tuple[Any, Any]:
    """The installer for this profile, without booting a Runtime -- `waive skills add`
    is config work, like `waive cron add`."""
    from ramp.config.profile import ensure_profile
    from ramp.context.skill_install import Installer

    config = load_config()
    paths = ensure_profile(config.profile)
    return Installer(paths.skills_dir, paths.cache_dir / "skill-staging"), paths


@skills_app.command("add")
def skills_add(
    source: Annotated[
        str,
        typer.Argument(
            help="owner/repo[/sub/path][#ref], a git URL, a URL to a SKILL.md, or a path"
        ),
    ],
    all_: Annotated[
        bool, typer.Option("--all", help="Install every skill the source holds")
    ] = False,
    names: Annotated[
        list[str] | None, typer.Option("--name", help="Pick these from a source with several")
    ] = None,
    force: Annotated[
        bool,
        typer.Option(
            "--force", help="Replace an existing skill; install past high findings with --yes"
        ),
    ] = False,
    yes: Annotated[
        bool, typer.Option("--yes", "-y", help="Do not ask; stops on high findings unless --force")
    ] = False,
) -> None:
    """Fetch a skill, scan it, show it, and install it when you say so."""
    code = _run(_skills_add(source, all_, names or [], force, yes))
    if code:
        raise typer.Exit(code)


async def _skills_add(
    source_spec: str, all_: bool, names: list[str], force: bool, yes: bool
) -> int:
    from rich.markup import escape

    from ramp.context.skill_guard import highest, render, summarise
    from ramp.context.skill_install import SkillInstallError

    installer, _paths = _installer()
    try:
        source = installer.resolve(source_spec)
        fetched = await installer.fetch(source)
    except SkillInstallError as exc:
        console.print(f"[red]✗ {escape(str(exc))}[/]")
        return 2
    try:
        try:
            candidates = installer.discover(fetched, source)
        except SkillInstallError as exc:
            console.print(f"[red]✗ {escape(str(exc))}[/]")
            return 2
        console.print(f"source  {escape(source.describe())}")
        console.print(
            f"fetched {fetched.commit[:7] or 'no commit'} ({fetched.files} files, {fetched.size // 1024} KB)"
        )
        if not candidates:
            console.print("[yellow]no skills found there[/]")
            return 2
        if names:
            chosen = [c for c in candidates if c.name in names]
            missing = sorted(set(names) - {c.name for c in chosen})
            if missing:
                console.print(f"[red]✗ not in the source: {', '.join(missing)}[/]")
                return 2
        elif len(candidates) == 1 or all_:
            chosen = candidates
        elif yes:
            console.print(
                f"[yellow]{len(candidates)} skills there: "
                f"{', '.join(c.name for c in candidates)}; pass --all or --name[/]"
            )
            return 2
        else:
            for number, candidate in enumerate(candidates, start=1):
                console.print(
                    f"  {number:>3}  {candidate.name}  [dim]{escape(candidate.skill.index_line()[:80])}[/]"
                )
            answer = typer.prompt("install which? (numbers, or 'all')", default="all")
            if answer.strip().lower() == "all":
                chosen = candidates
            else:
                picked = {int(t) for t in re.findall(r"\d+", answer)}
                chosen = [c for n, c in enumerate(candidates, start=1) if n in picked]
        other_dirs = [*DEFAULT_SKILL_PATHS, PACKAGED_SKILLS]
        installed = 0
        for candidate in chosen:
            findings = installer.scan(candidate)
            console.print(f"\n[bold]── {candidate.name} ──[/]")
            console.print(f"  {escape(candidate.skill.description or '(no description)')}")
            console.print(f"  [dim]from[/]  {escape(source.describe())}")
            files = candidate.files
            shown = ", ".join(files[:6]) + (f" … +{len(files) - 6}" if len(files) > 6 else "")
            console.print(f"  [dim]files[/] {escape(shown)}")
            note = installer.collision(candidate.name, other_dirs)
            if note:
                console.print(f"  [yellow]note[/]  {escape(note)}")
            console.print(f"  findings: {summarise(findings)}")
            for line in render(findings):
                console.print(f"    {escape(line)}", highlight=False)
            if yes:
                if highest(findings) == "high" and not force:
                    console.print("  [red]high findings; pass --force to install anyway[/]")
                    return 3
            elif not typer.confirm(f"install {candidate.name}?", default=False):
                console.print("  [dim]skipped[/]")
                continue
            try:
                entry = installer.install(candidate, source, fetched, findings, force=force)
            except SkillInstallError as exc:
                console.print(f"  [red]✗ {escape(str(exc))}[/]")
                return 1
            installed += 1
            console.print(
                f"  [green]✓[/] installed {entry.name} → {installer.skills_dir / entry.name}"
            )
        return 0 if installed else 1
    finally:
        installer.discard(fetched)


@skills_app.command("proposals")
def skills_proposals() -> None:
    """Skill edits a session proposed, waiting for review."""
    from ramp.context.proposals import ProposalStore

    _installer_paths = _installer()[1]
    pending = ProposalStore(_installer_paths.skills_dir).list()
    if not pending:
        console.print("[dim]no proposals[/]")
        return
    table = Table(show_header=True, header_style="bold", box=None)
    for column in ("skill", "action", "session", "when", "reason"):
        table.add_column(column)
    for p in pending:
        table.add_row(p.name, p.action, p.session_id[:8], p.created_at[:16], p.reason[:60])
    console.print(table)
    console.print("\n[dim]waive skills review <skill> shows the diff and applies it[/]")


@skills_app.command("review")
def skills_review(
    name: Annotated[str, typer.Argument()],
    yes: Annotated[bool, typer.Option("--yes", "-y")] = False,
) -> None:
    """Show a proposal's diff against the current skill and apply it."""
    _run(_skills_review(name, yes))


async def _skills_review(name: str, yes: bool) -> None:
    from rich.markup import escape

    from ramp.context.proposals import ProposalStore

    runtime = await Runtime.create()
    try:
        store = ProposalStore(runtime.paths.skills_dir)
        proposal = store.get(name)
        if proposal is None:
            console.print(f"[yellow]no proposal named {name!r}[/]")
            raise typer.Exit(1)
        console.print(
            f"[bold]{proposal.name}[/] · {proposal.action} · from session "
            f"{proposal.session_id[:8]} · {escape(proposal.reason)}"
        )
        console.print(escape(store.diff(name, runtime.skills.get(name))), highlight=False)
        if not yes and not typer.confirm(f"apply to {name}?", default=False):
            console.print("[dim]left pending[/]")
            return
        written = store.apply(name)
        console.print(f"[green]✓[/] wrote {written}")
    finally:
        await runtime.aclose()


@skills_app.command("discard")
def skills_discard(name: Annotated[str, typer.Argument()]) -> None:
    """Drop a proposal without applying it."""
    from ramp.context.proposals import ProposalStore

    paths = _installer()[1]
    if ProposalStore(paths.skills_dir).discard(name):
        console.print(f"[green]✓[/] discarded {name}")
    else:
        console.print(f"[yellow]no proposal named {name!r}[/]")
        raise typer.Exit(1)


@skills_app.command("remove")
def skills_remove(
    name: Annotated[str, typer.Argument()],
    yes: Annotated[bool, typer.Option("--yes", "-y")] = False,
) -> None:
    """Remove a skill from the profile."""
    from rich.markup import escape

    from ramp.context.skill_install import SkillInstallError

    installer, _paths = _installer()
    entry = installer.manifest.get(name)
    present = (installer.skills_dir / name).is_dir() or (
        installer.skills_dir / f"{name}.md"
    ).is_file()
    if entry is None and not present:
        if any(
            (d / name / "SKILL.md").is_file() or (d / f"{name}.md").is_file()
            for d in [*DEFAULT_SKILL_PATHS, PACKAGED_SKILLS]
        ):
            console.print(
                f"[yellow]{name} is not in the profile; packaged and corpus skills are not removed here[/]"
            )
        else:
            console.print(f"[yellow]no skill {name!r} in the profile[/]")
        raise typer.Exit(1)
    if entry is None and not yes:
        console.print(f"{name} was not installed by `waive skills add`")
        if not typer.confirm("remove it anyway?", default=False):
            raise typer.Exit(1)
    try:
        installer.remove(name)
    except SkillInstallError as exc:
        console.print(f"[red]✗ {escape(str(exc))}[/]")
        raise typer.Exit(2) from None
    console.print(f"[green]✓[/] removed {name}")


@skills_app.command("update")
def skills_update(
    name: Annotated[
        str | None, typer.Argument(help="One installed skill; all when omitted")
    ] = None,
    yes: Annotated[bool, typer.Option("--yes", "-y")] = False,
) -> None:
    """Re-fetch installed skills from where they came and replace the changed ones."""
    code = _run(_skills_update(name, yes))
    if code:
        raise typer.Exit(code)


async def _skills_update(name: str | None, yes: bool) -> int:
    from rich.markup import escape

    from ramp.context.skill_guard import highest, render, summarise
    from ramp.context.skill_install import SkillInstallError, content_hash

    installer, _paths = _installer()
    entries = installer.manifest.load()
    targets = [entries[name]] if name and name in entries else list(entries.values())
    if name and name not in entries:
        console.print(f"[yellow]{name} was not installed by `waive skills add`[/]")
        return 1
    if not targets:
        console.print("[dim]nothing installed[/]")
        return 0
    failures = 0
    for entry in targets:
        try:
            source, fetched, candidate = await installer.refetch(entry)
        except SkillInstallError as exc:
            console.print(f"[red]✗ {entry.name}: {escape(str(exc))}[/]")
            failures += 1
            continue
        try:
            if content_hash(candidate.root) == entry.content_hash or (
                candidate.root.is_file()
                and content_hash(installer.skills_dir / entry.name) == entry.content_hash
            ):
                console.print(f"[dim]{entry.name} is up to date ({entry.commit[:7] or 'local'})[/]")
                continue
            findings = installer.scan(candidate)
            console.print(
                f"\n[bold]── {entry.name} ──[/]  {entry.commit[:7] or '?'} → {fetched.commit[:7] or '?'}"
            )
            console.print(f"  findings: {summarise(findings)}")
            for line in render(findings):
                console.print(f"    {escape(line)}", highlight=False)
            if yes:
                if highest(findings) == "high":
                    console.print("  [red]high findings; update it interactively[/]")
                    failures += 1
                    continue
            elif not typer.confirm(f"update {entry.name}?", default=False):
                console.print("  [dim]skipped[/]")
                continue
            installer.install(candidate, source, fetched, findings, force=True)
            console.print(f"  [green]✓[/] updated {entry.name}")
        finally:
            installer.discard(fetched)
    return 1 if failures else 0


@app.command()
def watch(
    patterns: Annotated[list[str] | None, typer.Argument(help="Globs, e.g. '**/*.py'")] = None,
    prompt: Annotated[
        str | None, typer.Option("--prompt", help="What to do; {files} is substituted")
    ] = None,
    workdir: Annotated[Path | None, typer.Option("--dir", "-C")] = None,
    interval: Annotated[float, typer.Option("--interval", help="Poll seconds")] = 2.0,
    yes: Annotated[bool, typer.Option("--yes", "-y")] = False,
) -> None:
    """Watch files and run the agent whenever they change."""
    _run(_watch(patterns or ["**/*.py"], prompt, workdir, interval, yes))


async def _watch(
    patterns: list[str],
    prompt: str | None,
    workdir: Path | None,
    interval: float,
    assume_yes: bool,
) -> None:
    from ramp.cli.loop import WatchState
    from ramp.cli.loop import watch as watch_loop

    runtime = await Runtime.create(workdir=workdir)
    runtime.set_confirm_handler(make_confirm_handler(console, assume_yes=assume_yes))
    if sys.stdin.isatty():
        runtime.set_ask_handler(make_ask_handler(console))

    try:
        state = WatchState(root=runtime.workdir, patterns=patterns, ignore=runtime.ignore)
        watched = len(state.scan())
        console.print(
            f"[dim]watching {watched} file(s) matching {', '.join(patterns)} "
            f"in {runtime.workdir}[/]"
        )
        console.print("[dim]Ctrl+C to stop[/]\n")

        async def react(task: str, changed: list[str]) -> None:
            console.print(f"[cyan]▸ changed:[/] {', '.join(changed[:5])}")
            _, actor, _ = await runtime.start_session()
            renderer = HeadlessRenderer(console=console)
            await renderer.run(actor, task)
            await actor.stop()
            console.print()

        await watch_loop(state, react, poll_seconds=interval, prompt_template=prompt or "")
    finally:
        await runtime.aclose()


@app.command()
def undo(
    checkpoint_id: Annotated[int | None, typer.Argument(help="A specific checkpoint id")] = None,
    session: Annotated[str | None, typer.Option("--session", "-s")] = None,
    dry_run: Annotated[bool, typer.Option("--dry-run", "-n", help="Show, do not apply")] = False,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Skip the confirmation")] = False,
) -> None:
    """Roll the working tree back to a checkpoint taken before ramp last edited."""
    _run(_undo(checkpoint_id, session, dry_run, yes))


async def _undo(
    checkpoint_id: int | None, session: str | None, dry_run: bool, assume_yes: bool
) -> None:
    from ramp.agent.checkpoint import CheckpointError
    from ramp.cli.undo import preview, restore

    runtime = await Runtime.create()
    try:
        record = (
            await runtime.store.get_checkpoint(checkpoint_id)
            if checkpoint_id is not None
            else await runtime.store.latest_checkpoint(session)
        )
        if record is None:
            console.print("[yellow]no checkpoints found[/] — Waive has not edited anything yet")
            raise typer.Exit(1)

        result = await preview(runtime.store, record, runtime.workdir)

        console.print(
            f"[bold]checkpoint {record.id}[/] [dim]{record.short}[/]  "
            f"{record.created_at:%Y-%m-%d %H:%M}"
        )
        if record.prompt:
            console.print(f'[dim]  task: "{record.prompt}"[/]')

        if result.is_empty:
            console.print("[dim]nothing has changed since this checkpoint[/]")
            return

        for name in result.modified:
            console.print(f"  [yellow]M[/] {name}  [dim]will be reverted[/]")
        for name in result.created:
            console.print(f"  [green]+[/] {name}  [dim]created after; left in place[/]")

        if dry_run:
            console.print("\n[dim]--dry-run: nothing was changed[/]")
            return

        if not assume_yes and sys.stdin.isatty():
            answer = typer.prompt(
                f"revert {len(result.modified)} file(s)? [y/N]", default="n", show_default=False
            )
            if not answer.strip().lower().startswith("y"):
                console.print("[dim]cancelled[/]")
                return

        try:
            restored = await restore(runtime.store, record, runtime.workdir)
        except CheckpointError as exc:
            console.print(f"[red]{exc}[/]")
            raise typer.Exit(1) from exc

        console.print(f"[green]✓[/] reverted {len(restored)} file(s)")
        if result.created:
            console.print(
                f"[dim]{len(result.created)} newly-created file(s) were left in place; "
                "remove them by hand if unwanted[/]"
            )
    finally:
        await runtime.aclose()


@app.command()
def checkpoints(
    session: Annotated[str | None, typer.Option("--session", "-s")] = None,
    limit: Annotated[int, typer.Option("--limit", "-n")] = 20,
) -> None:
    """List checkpoints ramp has taken."""
    _run(_checkpoints(session, limit))


async def _checkpoints(session: str | None, limit: int) -> None:
    runtime = await Runtime.create()
    try:
        records = await runtime.store.list_checkpoints(session, limit=limit)
        if not records:
            console.print("[dim]no checkpoints yet[/]")
            return

        table = Table(show_header=True, header_style="bold", box=None)
        table.add_column("id", justify="right")
        table.add_column("when")
        table.add_column("files", justify="right")
        table.add_column("task")
        for record in records:
            label = record.prompt or record.label or "[dim]—[/]"
            table.add_row(
                str(record.id) + (" [dim](restored)[/]" if record.restored else ""),
                f"{record.created_at:%m-%d %H:%M}",
                str(record.files_tracked),
                label[:60],
            )
        console.print(table)
        console.print("\n[dim]waive undo            revert the most recent[/]")
        console.print("[dim]waive undo <id> -n    preview a specific one[/]")
    finally:
        await runtime.aclose()


cron_app = typer.Typer(help="Manage scheduled agent jobs.")
mcp_app = typer.Typer(help="Manage MCP tool servers.")
app.add_typer(cron_app, name="cron")
app.add_typer(mcp_app, name="mcp")


@cron_app.command("add")
def cron_add(
    name: Annotated[str, typer.Argument(help="A short name for the job")],
    prompt: Annotated[str, typer.Argument(help="The self-contained task")],
    schedule: Annotated[str, typer.Option("--schedule", "-s", help="cron, or 'daily'/'2h'")],
    model: Annotated[str | None, typer.Option("--model", "-m")] = None,
    workdir: Annotated[Path | None, typer.Option("--dir", "-C")] = None,
    deliver: Annotated[
        str, typer.Option("--deliver", help="log | file:/path | command:notify-send waive")
    ] = "log",
    extend: Annotated[
        bool,
        typer.Option("--extend", help="Allow extra iteration blocks past the per-turn ceiling"),
    ] = False,
) -> None:
    """Schedule a job. The prompt must be self-contained -- nobody is there to answer."""
    from ramp.config.profile import ensure_profile
    from ramp.cron import CronJob, ScheduleError, job_store_for

    config = load_config()
    paths = ensure_profile(config.profile)
    try:
        job = CronJob(
            name=name,
            prompt=prompt,
            schedule=schedule,
            model=model,
            workdir=str((workdir or Path.cwd()).resolve()),
            profile=config.profile,
            deliver=deliver,
            extend=extend,
        )
    except ScheduleError as exc:
        console.print(f"[red]{exc}[/]")
        raise typer.Exit(2) from exc

    job_store_for(paths.cron_dir).add(job)
    console.print(f"[green]✓[/] {job.name} ({job.id}) — next run {job.next_run():%Y-%m-%d %H:%M}")


@cron_app.command("list")
def cron_list() -> None:
    """List scheduled jobs."""
    from ramp.config.profile import ensure_profile
    from ramp.cron import job_store_for

    paths = ensure_profile(load_config().profile)
    jobs = job_store_for(paths.cron_dir).load()
    if not jobs:
        console.print("[dim]no scheduled jobs[/]")
        return

    table = Table(show_header=True, header_style="bold", box=None)
    table.add_column("id")
    table.add_column("name")
    table.add_column("schedule")
    table.add_column("next run")
    table.add_column("runs", justify="right")
    table.add_column("last")
    for job in jobs:
        table.add_row(
            job.id,
            job.name if job.enabled else f"[dim]{job.name} (off)[/]",
            job.schedule,
            f"{job.next_run():%m-%d %H:%M}" if job.enabled else "[dim]—[/]",
            str(job.run_count),
            job.last_status or "[dim]—[/]",
        )
    console.print(table)


@cron_app.command("remove")
def cron_remove(job_id: Annotated[str, typer.Argument(help="Job id or name")]) -> None:
    """Remove a scheduled job."""
    from ramp.config.profile import ensure_profile
    from ramp.cron import job_store_for

    paths = ensure_profile(load_config().profile)
    if job_store_for(paths.cron_dir).remove(job_id):
        console.print(f"[green]✓[/] removed {job_id}")
    else:
        console.print(f"[yellow]no job {job_id!r}[/]")
        raise typer.Exit(1)


@cron_app.command("run")
def cron_run(
    job_id: Annotated[str | None, typer.Argument(help="Run one job now")] = None,
    watch: Annotated[bool, typer.Option("--watch", help="Stay running and poll")] = False,
) -> None:
    """Run due jobs once, a specific job now, or poll continuously."""
    _run(_cron_run(job_id, watch))


async def _cron_run(job_id: str | None, watch: bool) -> None:
    from ramp.config.profile import ensure_profile
    from ramp.cron import CronJob, CronScheduler, job_store_for

    config = load_config()
    paths = ensure_profile(config.profile)
    store = job_store_for(paths.cron_dir)

    async def runner(job: CronJob) -> str:
        # non_interactive: a scheduled job has nobody to answer a permission prompt,
        # so "ask" must refuse cleanly rather than hang forever.
        runtime = await Runtime.create(
            workdir=Path(job.workdir) if job.workdir else None,
            profile=job.profile,
            non_interactive=True,
            cli_overrides={"agent": {"auto_extend": True}} if job.extend else None,
        )
        try:
            _, actor, _ = await runtime.start_session(model_ref=job.model)
            # A scheduled job answers to its log and to `outcome.output`, not to a
            # console nobody is watching. Rendering to `console` here streamed the
            # answer as the turn ran and the caller below printed it again, so every
            # `waive cron run <name>` said everything twice. `quiet` is not the lever:
            # it means "no narration" and `waive run --quiet` still prints the answer.
            renderer = HeadlessRenderer(console=Console(file=io.StringIO()), quiet=True)
            text = await renderer.run(actor, job.prompt)
            await actor.stop()
            return text
        finally:
            await runtime.aclose()

    scheduler = CronScheduler(store, runner)

    if job_id is not None:
        job = store.get(job_id)
        if job is None:
            console.print(f"[red]no job {job_id!r}[/]")
            raise typer.Exit(1)
        outcome = await scheduler.run_job(job)
        console.print(outcome.output if outcome.ok else f"[red]{outcome.error}[/]")
        return

    if watch:
        console.print("[dim]polling for due jobs; Ctrl+C to stop[/]")
        await scheduler.start()
        try:
            await asyncio.Event().wait()
        finally:
            await scheduler.stop()
        return

    outcomes = await scheduler.run_due()
    if not outcomes:
        console.print("[dim]nothing due[/]")
    for outcome in outcomes:
        mark = "[green]✓[/]" if outcome.ok else "[red]✗[/]"
        console.print(f"{mark} {outcome.name}: {outcome.output or outcome.error}")


@mcp_app.command("add")
def mcp_add(
    name: Annotated[str, typer.Argument(help="A short name for the server")],
    command: Annotated[
        str | None, typer.Argument(help="The executable to run (stdio); omit with --url")
    ] = None,
    args: Annotated[list[str] | None, typer.Argument(help="Arguments")] = None,
    env: Annotated[
        list[str] | None,
        typer.Option(
            "--env",
            help="KEY=VALUE the server gets; repeatable. Servers see only the "
            "base environment allowlist plus these, never Waive's whole environment.",
        ),
    ] = None,
    url: Annotated[
        str | None, typer.Option("--url", help="A streamable-HTTP endpoint instead of a command")
    ] = None,
    header: Annotated[
        list[str] | None,
        typer.Option(
            "--header",
            help="NAME=VALUE sent on every request to an HTTP server; the value "
            "may be $ENV:NAME. Repeatable.",
        ),
    ] = None,
    oauth: Annotated[
        bool, typer.Option("--oauth", help="Log in with `waive mcp login NAME` (HTTP only)")
    ] = False,
    trust: Annotated[
        str | None,
        typer.Option(
            "--trust",
            help="full | untrusted. Default: full for a command, untrusted for a "
            "URL -- an untrusted server's descriptions are capped and its results framed.",
        ),
    ] = None,
) -> None:
    """Register an MCP tool server: a command to run, or a URL to reach."""
    from ramp.config.profile import ensure_profile
    from ramp.mcp import MCPServerConfig, load_server_configs, save_server_configs

    if bool(command) == bool(url):
        raise typer.BadParameter("give a command to run, or --url, not both")
    if trust is not None and trust not in ("full", "untrusted"):
        raise typer.BadParameter("--trust is full or untrusted")
    if (oauth or header) and not url:
        raise typer.BadParameter("--oauth and --header apply to --url servers")
    server_env = _pairs(env, "--env")
    paths = ensure_profile(load_config().profile)
    configs = [c for c in load_server_configs(paths.mcp_file) if c.name != name]
    configs.append(
        MCPServerConfig(
            name=name,
            command=command or "",
            args=list(args or []),
            env=server_env,
            url=url,
            headers=_pairs(header, "--header"),
            auth="oauth" if oauth else None,
            trust=trust,  # type: ignore[arg-type]
        )
    )
    save_server_configs(paths.mcp_file, configs)
    console.print(f"[green]✓[/] registered {name} — it will load on the next run")
    if oauth:
        console.print(f"  run [bold]waive mcp login {name}[/] to authorize it")


def _pairs(entries: list[str] | None, flag: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for entry in entries or []:
        key, sep, value = entry.partition("=")
        if not sep or not key:
            raise typer.BadParameter(f"{flag} expects KEY=VALUE, got {entry!r}")
        out[key] = value
    return out


@mcp_app.command("login")
def mcp_login(
    name: Annotated[str, typer.Argument()],
    no_browser: Annotated[bool, typer.Option("--no-browser", help="Print the URL only")] = False,
) -> None:
    """Authorize an `--oauth` HTTP server through its own registration flow."""
    _run(_mcp_login(name, open_browser=not no_browser))


async def _mcp_login(name: str, *, open_browser: bool) -> None:
    from ramp.config.loader import default_home
    from ramp.config.profile import ensure_profile
    from ramp.error.types import ToolError
    from ramp.mcp import load_server_configs
    from ramp.mcp.oauth import STORE_NAME, GrantStore, login

    paths = ensure_profile(load_config().profile)
    config = next((c for c in load_server_configs(paths.mcp_file) if c.name == name), None)
    if config is None or not config.url:
        console.print(f"[red]no HTTP server {name!r}[/]")
        raise typer.Exit(1)
    try:
        grant = await login(
            name,
            config.url,
            GrantStore(default_home() / STORE_NAME),
            open_browser=open_browser,
            say=console.print,
        )
    except ToolError as exc:
        console.print(f"[red]✗ {exc.detail}[/]")
        raise typer.Exit(1) from None
    console.print(f"[green]✓[/] logged in to {name} (client {grant.client_id[:12]}…)")


@mcp_app.command("logout")
def mcp_logout(name: Annotated[str, typer.Argument()]) -> None:
    """Forget a server's OAuth grant."""
    from ramp.config.loader import default_home
    from ramp.mcp.oauth import STORE_NAME, GrantStore

    if GrantStore(default_home() / STORE_NAME).forget(name):
        console.print(f"[green]✓[/] forgot the login for {name}")
    else:
        console.print(f"[dim]no login stored for {name}[/]")


@mcp_app.command("list")
def mcp_list() -> None:
    """List registered MCP servers and probe each one."""
    _run(_mcp_list())


async def _mcp_list() -> None:
    from ramp.config.profile import ensure_profile
    from ramp.mcp import load_server_configs

    paths = ensure_profile(load_config().profile)
    configs = load_server_configs(paths.mcp_file)
    if not configs:
        console.print("[dim]no MCP servers registered[/]")
        return

    from ramp.mcp.registry import MCPManager
    from ramp.tool.registry import ToolRegistry

    manager = MCPManager(ToolRegistry())
    for config in configs:
        if not config.enabled:
            console.print(f"[dim]○ {config.name} (disabled)[/]")
            continue
        client = manager.client_for(config)
        where = config.url or config.command
        tier = "" if config.trusted else " [yellow]untrusted[/]"
        try:
            tools = await client.connect()
            console.print(
                f"[green]✓ {config.name}[/] — {len(tools)} tool(s)  [dim]{where}[/]{tier}"
            )
            for spec in tools:
                console.print(f"    {config.name}__{spec.name}  [dim]{spec.description[:60]}[/]")
        except Exception as exc:
            console.print(f"[red]✗ {config.name}[/] — {exc}")
        finally:
            await client.disconnect()


@mcp_app.command("remove")
def mcp_remove(name: Annotated[str, typer.Argument()]) -> None:
    """Unregister an MCP server."""
    from ramp.config.profile import ensure_profile
    from ramp.mcp import load_server_configs, save_server_configs

    paths = ensure_profile(load_config().profile)
    configs = load_server_configs(paths.mcp_file)
    remaining = [c for c in configs if c.name != name]
    if len(remaining) == len(configs):
        console.print(f"[yellow]no server {name!r}[/]")
        raise typer.Exit(1)
    save_server_configs(paths.mcp_file, remaining)
    console.print(f"[green]✓[/] removed {name}")


def entry() -> None:
    """The console script behind both `waive` and the `ramp` alias.

    Click names the program after argv[0], so the alias would print `Usage: ramp`
    and every help screen would teach the old name. Fixing the name here means both
    commands show `waive`."""
    try:
        app(prog_name="waive")
    except SystemExit as exc:
        code = exc.code
        if isinstance(code, str):  # sys.exit("message"): print it, as Python would
            print(code, file=sys.stderr)
        _leave(code if isinstance(code, int) else 0 if code is None else 1)
    _leave(0)


if __name__ == "__main__":
    entry()
