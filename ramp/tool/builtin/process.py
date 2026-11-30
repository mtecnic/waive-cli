"""process -- manage background processes started by the terminal tool."""

from __future__ import annotations

import re

from pydantic import BaseModel, Field

from ramp.error.types import ToolError, ToolErrorKind
from ramp.terminal.background import BackgroundProcess, ProcessState
from ramp.tool.base import ToolBase, ToolContext, ToolResult
from ramp.tool.registry import register

ACTIONS = ("list", "poll", "log", "write", "kill", "wait", "watch")


class ProcessInput(BaseModel):
    action: str = Field(description=f"One of: {', '.join(ACTIONS)}")
    process_id: str | None = Field(default=None, description="Target process; not needed for list")
    data: str | None = Field(default=None, description="Text to send, for action='write'")
    lines: int = Field(default=200, ge=1, le=2000, description="Log lines to return")
    timeout: int = Field(default=30, ge=1, le=600, description="Seconds, for action='wait'")
    until: str | None = Field(
        default=None,
        description=(
            "For action='wait' or 'watch': a regex. Return as soon as a NEW line of the "
            "process's output matches it (e.g. 'listening on|ready in'), instead of "
            "waiting for exit. Use this rather than sleeping before you hit a server you "
            "started."
        ),
    )


class ProcessTool(ToolBase[ProcessInput]):
    name = "process"
    description = (
        "Inspect and control background processes: list them, poll status, read output, "
        "send stdin, wait for exit -- or, with `until`, for a line of output such as a "
        "server's ready message -- or kill. `watch` is `wait` without the waiting: it "
        "returns at once, and you are told when the line appears or the process exits, "
        "even after your turn has ended. Use it for anything that takes longer than "
        "`wait` can, like a training run or a long build."
    )
    toolset = "terminal"
    permission_action = "bash"
    input_model = ProcessInput

    async def run(self, args: ProcessInput, context: ToolContext) -> ToolResult:
        session = context.terminal
        if session is None:
            raise ToolError(
                ToolErrorKind.EXECUTION_ERROR, "no terminal is available in this context, and none will be -- background "
                "jobs need a terminal this session does not have. Work from what you "
                "can read instead."
            )
        manager = session.manager

        if args.action == "list":
            processes = manager.processes
            if not processes:
                return ToolResult(content="[no background processes]")
            return ToolResult(content="\n".join(p.describe() for p in processes))

        if args.action not in ACTIONS:
            raise ToolError(
                ToolErrorKind.INVALID_ARGS,
                f"unknown action {args.action!r}; expected one of {', '.join(ACTIONS)}",
            )

        if not args.process_id:
            raise ToolError(
                ToolErrorKind.INVALID_ARGS, f"process_id is required for action={args.action!r}"
            )

        process = manager.get(args.process_id)
        if process is None:
            known = ", ".join(p.id for p in manager.processes) or "none"
            raise ToolError(
                ToolErrorKind.NOT_FOUND,
                f"no background process {args.process_id!r} (running: {known})",
            )

        if args.action == "poll":
            return ToolResult(content=process.describe())

        if args.action == "log":
            return ToolResult(content=process.read_log(args.lines))

        if args.action == "write":
            if args.data is None:
                raise ToolError(ToolErrorKind.INVALID_ARGS, "data is required for action='write'")
            await process.write(args.data)
            return ToolResult(content=f"sent {len(args.data)} characters to {process.id}")

        pattern = _pattern(args.until) if args.until else None

        if args.action == "watch":
            return _watch(process, pattern, args.until, context)

        if args.action == "wait" and pattern is not None:
            line, state = await process.wait_for_output(pattern, timeout=float(args.timeout))
            if line is not None:
                head = f"{process.id}: matched {args.until!r}: {line}"
            elif state is ProcessState.RUNNING:
                head = f"{process.id}: still running, no new output matched {args.until!r} in {args.timeout}s"
            else:
                head = f"{process.id}: {state.value} before any output matched {args.until!r}"
            return ToolResult(
                content=f"{head}\n\n{process.read_log(30)}",
                is_error=line is None,
                metadata={"matched": line is not None, "state": state.value},
            )

        if args.action == "wait":
            state = await process.wait(timeout=float(args.timeout))
            return ToolResult(content=f"{process.id}: {state.value}\n\n{process.read_log(50)}")

        await process.kill()
        return ToolResult(content=f"killed {process.id}")


def _pattern(until: str) -> re.Pattern[str]:
    try:
        return re.compile(until)
    except re.error as exc:
        raise ToolError(ToolErrorKind.INVALID_ARGS, f"until is not a valid regex: {exc}") from exc


def _watch(
    process: BackgroundProcess, pattern: re.Pattern[str] | None, until: str | None,
    context: ToolContext,
) -> ToolResult:
    """Hand the waiting to the session (`BackgroundTasks.watch`) and return at once."""
    background = context.background
    if background is None:
        raise ToolError(
            ToolErrorKind.SERVICE_UNAVAILABLE,
            "watching needs the session's background tasks, which a subagent does not "
            "have; use action='wait' instead",
        )
    if process.poll() is not ProcessState.RUNNING:
        return ToolResult(
            content=f"{process.id} has already {process.state.value}; nothing to watch.\n\n"
            + process.read_log(30)
        )

    async def fired() -> str:
        if pattern is not None:
            line, state = await process.wait_for_output(pattern, timeout=float("inf"))
        else:
            await process.wait(timeout=None)
            line, state = None, process.poll()
        head = (
            f"process {process.id} printed a line matching {until!r}: {line}"
            if line is not None
            else f"process {process.id} {state.value}"
            + (f" (exit {process.exit_code})" if process.exit_code is not None else "")
            + (f" before any line matched {until!r}" if until else "")
        )
        return f"{head}\nCommand: {process.command[:200]}\n\nLast output:\n{process.read_log(30)}"

    target = f"{process.id} ({process.command[:60]})"
    watch = background.watch(target, fired())
    what = f"a new line matches {until!r} or it exits" if until else "it exits"
    return ToolResult(
        content=(
            f"Watching {target} as {watch.id}: you will be told when {what}, even if "
            "your turn has ended by then. Carry on with other work, or end your turn -- "
            "do not poll it."
        ),
        metadata={"watch_id": watch.id, "process_id": process.id},
    )


register(ProcessTool())
