#!/usr/bin/env python3
"""Run the eval corpus against a live model.

    uv run python evals/run.py
    uv run python evals/run.py --task fix_failing_test --repeat 3
    uv run python evals/run.py --model lan2/qwen3.6-27b

Success is measured by inspecting the resulting code, never by reading what the agent
said about it. That distinction is the whole point: an agent that reports success it
did not achieve is exactly the failure this harness exists to catch. This is a canary,
not a leaderboard; the last full corpus run in ``results.jsonl`` is 2026-08-29.

Results append to evals/results.jsonl so a prompt or loop change can be compared
against the previous run.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from rich.console import Console
from rich.table import Table

from evals.tasks import ALL_TASKS, Task, TaskResult
from ramp.cli.headless import HeadlessRenderer
from ramp.cli.runtime import Runtime
from ramp.session.friction import error_kind, is_command_failure
from ramp.session.store import SessionStore

console = Console()
RESULTS = Path(__file__).resolve().parent / "results.jsonl"


@dataclass(slots=True)
class Attempt:
    task: str
    passed: bool
    seconds: float
    detail: str = ""
    turns: int = 0
    # Sum of per-message token counts by who produced them, read back from the session
    # store after the run. None, never 0, when the store had no counts to sum -- a
    # recorded zero would read as "generated nothing" and poison any later comparison.
    # These exist because a 12.1s -> 20.0s median regression sat unexplained for lack
    # of them: "it got slower" instead of "it generated twice the tokens".
    tokens_out: int | None = None
    tokens_in: int | None = None
    error: str = ""
    # Why this attempt did not run (e.g. "npx not on PATH"). A skip is neither a pass
    # nor a fail -- reporting it as either would make the corpus lie about coverage.
    skipped: str = ""
    # How the run went, not only where it ended. 103 of 105 attempts had passed while
    # the session store showed delegate failing 47% of its calls and read-only
    # subagents refused 64 times: a corpus graded on the end state cannot see a run
    # that recovered from ten failed calls. Subagent sessions count -- they share the
    # eval's unique workdir. Harness errors only; a failing test command is the work.
    requests: int | None = None
    model_seconds: float | None = None
    tool_calls: int = 0
    tool_errors: int = 0
    errors_by_kind: dict[str, int] = field(default_factory=dict)
    readonly_refusals: int = 0
    tools_used: list[str] = field(default_factory=list)
    # Passed on disk, but with more harness errors than the task's budget allows.
    noisy: bool = False
    #: Who actually answered, as `provider/model`, from the requests recorded -- not
    #: the configured name, which a fallback chain may not have used.
    served_by: list[str] = field(default_factory=list)


@dataclass(slots=True)
class RunSummary:
    model: str
    started: str
    attempts: list[Attempt] = field(default_factory=list)
    #: What produced these numbers, so a result can be traced back: ramp's version and
    #: commit, the endpoint behind each provider, and a quantisation label (`--quant`,
    #: since no server reports one). Every run before 2026-11 recorded only `model`,
    #: and that was "(config default)" every time.
    ramp_version: str = ""
    git_sha: str = ""
    quant: str = ""
    endpoints: dict[str, str] = field(default_factory=dict)
    scripted: bool = False

    @property
    def passed(self) -> int:
        return sum(1 for a in self.attempts if a.passed)

    @property
    def total(self) -> int:
        return len(self.attempts)

    @property
    def rate(self) -> float:
        return self.passed / self.total if self.total else 0.0


@dataclass(slots=True)
class Conduct:
    """What the store recorded about one attempt's sessions, the parent's and its
    subagents'."""

    requests: int | None = None
    model_seconds: float | None = None
    tool_calls: int = 0
    tool_errors: int = 0
    errors_by_kind: dict[str, int] = field(default_factory=dict)
    readonly_refusals: int = 0
    tools_used: list[str] = field(default_factory=list)
    served_by: list[str] = field(default_factory=list)


async def measure_conduct(store: SessionStore, workdir: Path) -> Conduct:
    """Read the attempt's tool calls, results and requests back out of the store."""
    conduct = Conduct()
    async with store.db.execute(
        "SELECT id FROM sessions WHERE workdir = ?", (str(workdir),)
    ) as cursor:
        ids = [str(row["id"]) for row in await cursor.fetchall()]
    if not ids:
        return conduct
    marks = ",".join("?" * len(ids))
    async with store.db.execute(
        f"SELECT role, tool_calls, is_error, substr(content, 1, 400) AS head FROM messages "
        f"WHERE session_id IN ({marks}) AND role IN ('assistant', 'tool')",
        ids,
    ) as cursor:
        rows = list(await cursor.fetchall())
    used: set[str] = set()
    for row in rows:
        if row["role"] == "assistant":
            for call in json.loads(row["tool_calls"] or "[]"):
                used.add(str(call.get("function", {}).get("name", "")))
            continue
        conduct.tool_calls += 1
        head = str(row["head"] or "")
        if not row["is_error"] or is_command_failure(head):
            continue
        conduct.tool_errors += 1
        kind = error_kind(head)
        conduct.errors_by_kind[kind] = conduct.errors_by_kind.get(kind, 0) + 1
        if "read-only errand" in head:
            conduct.readonly_refusals += 1
    conduct.tools_used = sorted(used - {""})
    async with store.db.execute(
        f"SELECT COUNT(*) AS n, SUM(duration_ms) AS ms FROM usage_events "
        f"WHERE session_id IN ({marks})",
        ids,
    ) as cursor:
        usage = await cursor.fetchone()
    if usage is not None and usage["n"]:
        conduct.requests = int(usage["n"])
        conduct.model_seconds = round(float(usage["ms"] or 0.0) / 1000, 1)
    async with store.db.execute(
        f"SELECT DISTINCT provider, model FROM usage_events WHERE session_id IN ({marks}) "
        "ORDER BY provider, model",
        ids,
    ) as cursor:
        conduct.served_by = [f"{row['provider']}/{row['model']}" for row in await cursor.fetchall()]
    return conduct


def scripted_provider(task: Task):  # type: ignore[no-untyped-def]
    """The task's recorded model, served through the real endpoint and SSE parser."""
    from ramp.testing.scripted import ScriptedProvider, text_turn, tool_turn

    bodies = []
    for index, turn in enumerate(task.script or []):
        if "tool" in turn:
            bodies.append(tool_turn((f"call_{index}", str(turn["tool"]), dict(turn.get("args") or {}))))  # type: ignore[call-overload]
        else:
            bodies.append(text_turn(str(turn.get("text", ""))))
    return ScriptedProvider(*bodies)


def provenance() -> tuple[str, str]:
    from ramp import __version__

    try:
        sha = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"], cwd=Path(__file__).resolve().parent,
            capture_output=True, text=True, check=False,
        ).stdout.strip()
    except OSError:
        sha = ""
    return __version__, sha


async def run_task(
    task: Task,
    model: str | None,
    keep: bool,
    *,
    scripted: bool = False,
    endpoints: dict[str, str] | None = None,
) -> Attempt:
    if task.available is not None and (reason := task.available()) is not None:
        return Attempt(task=task.name, passed=False, seconds=0.0, skipped=reason)
    if scripted and task.script is None:
        return Attempt(task=task.name, passed=False, seconds=0.0, skipped="no recorded script")

    workdir = Path(tempfile.mkdtemp(prefix=f"ramp-eval-{task.name}-"))
    started = time.monotonic()
    # Measured in the runtime's `finally`, so a timed-out attempt still says what it
    # spent its 300 seconds on -- the attempts most worth explaining are those.
    conduct = Conduct()

    try:
        task.materialise(workdir)

        home: Path | None = None
        if scripted:
            from ramp.testing.scripted import scripted_config

            home = Path(tempfile.mkdtemp(prefix="ramp-eval-home-"))
            (home / "config.yaml").write_text(scripted_config())
        runtime = await Runtime.create(workdir=workdir, non_interactive=True, home=home)
        if scripted:
            from ramp.testing.scripted import install

            install(runtime, scripted_provider(task))
        if endpoints is not None:
            endpoints.update({p.name: p.url for p in runtime.config.providers})
        # Evals run unattended, so everything is auto-approved. This is why the eval
        # workspace is a throwaway temp directory and never the user's project.
        runtime.permission.mode = "auto"

        turns = 0
        tokens_out: int | None = None
        tokens_in: int | None = None
        try:
            session, actor, agent_loop = await runtime.start_session(model_ref=model)
            renderer = HeadlessRenderer(console=console, quiet=True)
            if task.goal_until is not None:
                # Multi-turn: the same GoalRunner the CLI's `ramp goal --until` uses,
                # verified by the shell command between turns. task.check() below is
                # still the on-disk truth -- the goal loop's own verdict is not trusted.
                from ramp.agent.goal import GoalRunner, TurnResult
                from ramp.agent.loop import persistent_doom
                from ramp.cli.loop import CommandCheck

                async def one_turn(prompt: str) -> TurnResult:
                    text = await renderer.run(actor, prompt)
                    return TurnResult(
                        text=text,
                        files_changed=list(renderer.last_files_changed),
                        hit_limit=renderer.last_hit_limit,
                    )

                check_cmd = CommandCheck(command=task.goal_until, workdir=workdir)
                with persistent_doom(agent_loop):
                    await asyncio.wait_for(
                        GoalRunner(
                            runner=one_turn,
                            verify=check_cmd.run,
                            max_turns=task.goal_turns,
                        ).run(task.prompt),
                        timeout=task.max_seconds,
                    )
            else:
                await asyncio.wait_for(
                    renderer.run(actor, task.prompt), timeout=task.max_seconds
                )
            await actor.stop()
            # Read the transcript back before the runtime closes: turns and tokens are
            # what make a slow run attributable. Only measured numbers are recorded --
            # a message row without a count contributes nothing rather than a guess.
            messages = await runtime.store.get_messages(session.id, limit=10_000)
            turns = sum(1 for m in messages if m.role == "assistant")
            out = [m.tokens for m in messages if m.role == "assistant" and m.tokens]
            other = [m.tokens for m in messages if m.role != "assistant" and m.tokens]
            tokens_out = sum(out) if out else None
            tokens_in = sum(other) if other else None
        finally:
            try:
                conduct = await measure_conduct(runtime.store, workdir)
            finally:
                await runtime.aclose()

        # Checked against the code on disk, not against what the agent claimed.
        result = task.check(workdir)
        missing = [name for name in task.requires_tools if name not in conduct.tools_used]
        if result.passed and missing:
            result = TaskResult(False, f"never called {', '.join(missing)}")
        return Attempt(
            task=task.name,
            passed=result.passed,
            seconds=time.monotonic() - started,
            detail=result.detail[:400],
            turns=turns,
            tokens_out=tokens_out,
            tokens_in=tokens_in,
            requests=conduct.requests,
            model_seconds=conduct.model_seconds,
            tool_calls=conduct.tool_calls,
            tool_errors=conduct.tool_errors,
            errors_by_kind=conduct.errors_by_kind,
            readonly_refusals=conduct.readonly_refusals,
            tools_used=conduct.tools_used,
            noisy=result.passed and conduct.tool_errors > task.max_tool_errors,
            served_by=conduct.served_by,
        )

    except TimeoutError:
        return Attempt(
            task=task.name,
            passed=False,
            seconds=time.monotonic() - started,
            error=f"exceeded {task.max_seconds:.0f}s",
            requests=conduct.requests,
            model_seconds=conduct.model_seconds,
            tool_calls=conduct.tool_calls,
            tool_errors=conduct.tool_errors,
            errors_by_kind=conduct.errors_by_kind,
            readonly_refusals=conduct.readonly_refusals,
            tools_used=conduct.tools_used,
        )
    except Exception as exc:
        return Attempt(
            task=task.name,
            passed=False,
            seconds=time.monotonic() - started,
            error=f"{type(exc).__name__}: {exc}",
        )
    finally:
        if keep:
            console.print(f"[dim]  kept {workdir}[/]")
        else:
            shutil.rmtree(workdir, ignore_errors=True)


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--task", help="Run only this task")
    parser.add_argument("--model", help="provider/model override")
    parser.add_argument("--repeat", type=int, default=1, help="Runs per task")
    parser.add_argument("--keep", action="store_true", help="Keep the scratch dirs")
    parser.add_argument(
        "--tasks-dir", action="append", default=[], type=Path,
        help="Also load tasks from this directory of <task>/task.yaml (repeatable)",
    )
    parser.add_argument(
        "--only-dir", action="store_true", help="With --tasks-dir: run only those tasks"
    )
    parser.add_argument(
        "--scripted", action="store_true",
        help="Replay each task's recorded model instead of calling one (CI; no GPU)",
    )
    parser.add_argument("--quant", default="", help="Quantisation label to record, e.g. q4_k_m")
    parser.add_argument("--no-record", action="store_true", help="Do not append to results.jsonl")
    args = parser.parse_args()

    from evals.external import load_dir

    corpus = [] if args.only_dir else list(ALL_TASKS)
    for directory in args.tasks_dir:
        corpus += load_dir(directory)
    tasks = [t for t in corpus if args.task is None or t.name == args.task]
    if not tasks:
        console.print(f"[red]no task named {args.task!r}[/]")
        console.print(f"available: {', '.join(t.name for t in corpus)}")
        return 2

    version, sha = provenance()
    summary = RunSummary(
        model=args.model or ("scripted" if args.scripted else "(config default)"),
        started=time.strftime("%Y-%m-%dT%H:%M:%S"),
        ramp_version=version,
        git_sha=sha,
        quant=args.quant,
        scripted=args.scripted,
    )

    console.print(f"[bold]running {len(tasks)} task(s) x {args.repeat}[/]\n")

    for task in tasks:
        for run_index in range(args.repeat):
            label = task.name + (f" #{run_index + 1}" if args.repeat > 1 else "")
            console.print(f"[dim]▸ {label}…[/]")

            attempt = await run_task(
                task, args.model, args.keep, scripted=args.scripted, endpoints=summary.endpoints
            )
            summary.attempts.append(attempt)

            if attempt.skipped:
                console.print(f"  [yellow]∅ skipped[/] [dim]{attempt.skipped}[/]")
            elif attempt.passed:
                noise = f" · {attempt.tool_errors} tool errors" if attempt.noisy else ""
                console.print(f"  [green]✓ pass[/] [dim]{attempt.seconds:.0f}s{noise}[/]")
            else:
                reason = attempt.error or attempt.detail.split("\n")[0]
                console.print(f"  [red]✗ fail[/] [dim]{attempt.seconds:.0f}s[/] {reason[:120]}")

    table = Table(show_header=True, header_style="bold", box=None)
    table.add_column("task")
    table.add_column("result")
    table.add_column("time", justify="right")
    table.add_column("requests", justify="right")
    table.add_column("tool errors", justify="right")
    for attempt in summary.attempts:
        verdict = (
            "[yellow]skip[/]" if attempt.skipped
            else "[yellow]pass (noisy)[/]" if attempt.noisy
            else "[green]pass[/]" if attempt.passed
            else "[red]fail[/]"
        )
        errors = ", ".join(f"{k} {n}" for k, n in sorted(attempt.errors_by_kind.items()))
        table.add_row(
            attempt.task,
            verdict,
            f"{attempt.seconds:.0f}s",
            "-" if attempt.requests is None else str(attempt.requests),
            f"{attempt.tool_errors}/{attempt.tool_calls}" + (f"  {errors}" if errors else ""),
        )
    console.print()
    console.print(table)
    ran = [a for a in summary.attempts if not a.skipped]
    skips = len(summary.attempts) - len(ran)
    passed = sum(1 for a in ran if a.passed)
    noisy = sum(1 for a in ran if a.noisy)
    calls = sum(a.tool_calls for a in ran)
    errors = sum(a.tool_errors for a in ran)
    console.print(
        f"\n[bold]{passed}/{len(ran)} passed[/]"
        + (f" ({noisy} noisy)" if noisy else "")
        + (f"  ·  tool errors {errors}/{calls}" if calls else "")
        + (f"  ·  {skips} skipped" if skips else "")
        + f"  ·  model {summary.model}"
    )

    served = sorted({s for a in summary.attempts for s in a.served_by})
    if served:
        console.print(f"[dim]served by {', '.join(served)}[/]")
    if not args.no_record and not args.scripted:
        RESULTS.parent.mkdir(parents=True, exist_ok=True)
        with RESULTS.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(asdict(summary)) + "\n")
        console.print(f"[dim]appended to {RESULTS.name}[/]")

    return 0 if passed == len(ran) else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
