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
import sys
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from rich.console import Console
from rich.table import Table

from evals.tasks import ALL_TASKS, Task
from ramp.cli.headless import HeadlessRenderer
from ramp.cli.runtime import Runtime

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


@dataclass(slots=True)
class RunSummary:
    model: str
    started: str
    attempts: list[Attempt] = field(default_factory=list)

    @property
    def passed(self) -> int:
        return sum(1 for a in self.attempts if a.passed)

    @property
    def total(self) -> int:
        return len(self.attempts)

    @property
    def rate(self) -> float:
        return self.passed / self.total if self.total else 0.0


async def run_task(task: Task, model: str | None, keep: bool) -> Attempt:
    if task.available is not None and (reason := task.available()) is not None:
        return Attempt(task=task.name, passed=False, seconds=0.0, skipped=reason)

    workdir = Path(tempfile.mkdtemp(prefix=f"ramp-eval-{task.name}-"))
    started = time.monotonic()

    try:
        task.materialise(workdir)

        runtime = await Runtime.create(workdir=workdir, non_interactive=True)
        # Evals run unattended, so everything is auto-approved. This is why the eval
        # workspace is a throwaway temp directory and never the user's project.
        runtime.permission.mode = "auto"

        turns = 0
        tokens_out: int | None = None
        tokens_in: int | None = None
        try:
            session, actor, _ = await runtime.start_session(model_ref=model)
            renderer = HeadlessRenderer(console=console, quiet=True)
            if task.goal_until is not None:
                # Multi-turn: the same GoalRunner the CLI's `ramp goal --until` uses,
                # verified by the shell command between turns. task.check() below is
                # still the on-disk truth -- the goal loop's own verdict is not trusted.
                from ramp.agent.goal import GoalRunner, TurnResult
                from ramp.cli.loop import CommandCheck

                async def one_turn(prompt: str) -> TurnResult:
                    text = await renderer.run(actor, prompt)
                    return TurnResult(
                        text=text,
                        files_changed=list(renderer.last_files_changed),
                        hit_limit=renderer.last_hit_limit,
                    )

                check_cmd = CommandCheck(command=task.goal_until, workdir=workdir)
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
            await runtime.aclose()

        # Checked against the code on disk, not against what the agent claimed.
        result = task.check(workdir)
        return Attempt(
            task=task.name,
            passed=result.passed,
            seconds=time.monotonic() - started,
            detail=result.detail[:400],
            turns=turns,
            tokens_out=tokens_out,
            tokens_in=tokens_in,
        )

    except TimeoutError:
        return Attempt(
            task=task.name,
            passed=False,
            seconds=time.monotonic() - started,
            error=f"exceeded {task.max_seconds:.0f}s",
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
    args = parser.parse_args()

    tasks = [t for t in ALL_TASKS if args.task is None or t.name == args.task]
    if not tasks:
        console.print(f"[red]no task named {args.task!r}[/]")
        console.print(f"available: {', '.join(t.name for t in ALL_TASKS)}")
        return 2

    summary = RunSummary(
        model=args.model or "(config default)",
        started=time.strftime("%Y-%m-%dT%H:%M:%S"),
    )

    console.print(f"[bold]running {len(tasks)} task(s) x {args.repeat}[/]\n")

    for task in tasks:
        for run_index in range(args.repeat):
            label = task.name + (f" #{run_index + 1}" if args.repeat > 1 else "")
            console.print(f"[dim]▸ {label}…[/]")

            attempt = await run_task(task, args.model, args.keep)
            summary.attempts.append(attempt)

            if attempt.skipped:
                console.print(f"  [yellow]∅ skipped[/] [dim]{attempt.skipped}[/]")
            elif attempt.passed:
                console.print(f"  [green]✓ pass[/] [dim]{attempt.seconds:.0f}s[/]")
            else:
                reason = attempt.error or attempt.detail.split("\n")[0]
                console.print(f"  [red]✗ fail[/] [dim]{attempt.seconds:.0f}s[/] {reason[:120]}")

    table = Table(show_header=True, header_style="bold", box=None)
    table.add_column("task")
    table.add_column("result")
    table.add_column("time", justify="right")
    for attempt in summary.attempts:
        verdict = (
            "[yellow]skip[/]" if attempt.skipped
            else "[green]pass[/]" if attempt.passed
            else "[red]fail[/]"
        )
        table.add_row(attempt.task, verdict, f"{attempt.seconds:.0f}s")
    console.print()
    console.print(table)
    ran = [a for a in summary.attempts if not a.skipped]
    skips = len(summary.attempts) - len(ran)
    passed = sum(1 for a in ran if a.passed)
    console.print(
        f"\n[bold]{passed}/{len(ran)} passed[/]"
        + (f"  ·  {skips} skipped" if skips else "")
        + f"  ·  model {summary.model}"
    )

    RESULTS.parent.mkdir(parents=True, exist_ok=True)
    with RESULTS.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(asdict(summary)) + "\n")
    console.print(f"[dim]appended to {RESULTS.name}[/]")

    return 0 if passed == len(ran) else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
