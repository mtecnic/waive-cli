"""terminal -- run a shell command, foreground or background."""

from __future__ import annotations

from pydantic import BaseModel, Field

from ramp.error.types import ToolError, ToolErrorKind
from ramp.terminal.foreground import DEFAULT_TIMEOUT, run_command
from ramp.terminal.pty import run_in_pty
from ramp.tool.base import ToolBase, ToolContext, ToolResult
from ramp.tool.registry import register

MAX_TIMEOUT = 600.0


class TerminalInput(BaseModel):
    command: str = Field(description="Shell command to run")
    timeout: int = Field(
        default=int(DEFAULT_TIMEOUT),
        ge=1,
        le=int(MAX_TIMEOUT),
        description="Seconds before the command is killed",
    )
    background: bool = Field(
        default=False,
        description=(
            "Run detached and return immediately. Use for servers and watchers; poll "
            "with the `process` tool."
        ),
    )
    pty: bool = Field(
        default=False,
        description=(
            "Attach a pseudo-terminal. Only needed for programs that refuse to run "
            "without one, or that check isatty() and behave differently."
        ),
    )


class TerminalTool(ToolBase[TerminalInput]):
    name = "terminal"
    description = (
        "Run a shell command in the workspace. Working directory and exported "
        "variables persist between calls, so `cd` and virtualenv activation stick. "
        "Set background=true for long-running processes."
    )
    toolset = "terminal"
    permission_action = "bash"
    input_model = TerminalInput

    def resource_for(self, args: TerminalInput) -> str | None:
        return args.command

    async def run(self, args: TerminalInput, context: ToolContext) -> ToolResult:
        session = context.terminal
        if session is None:
            raise ToolError(
                ToolErrorKind.EXECUTION_ERROR, "no terminal is available in this context"
            )

        if args.background:
            process = await session.manager.spawn(args.command, context.workdir)
            return ToolResult(
                content=(
                    f"started background process {process.id} (pid {process.pid}).\n"
                    f"Use the `process` tool to poll, read its log, or kill it."
                ),
                metadata={"process_id": process.id},
            )

        if args.pty:
            pty_result = await run_in_pty(
                args.command,
                context.workdir,
                timeout=float(args.timeout),
                max_output=context.max_output_bytes,
            )
            return ToolResult(
                content=pty_result.output.strip() or "[no output]",
                is_error=not pty_result.ok,
                metadata={
                    "exit_code": pty_result.exit_code,
                    "pty": True,
                    "command": args.command,
                },
            )

        result = await run_command(
            args.command,
            context.workdir,
            timeout=float(args.timeout),
            state=session.shell,
            max_output=context.max_output_bytes,
        )
        return ToolResult(
            content=result.render(context.max_result_chars),
            is_error=not result.ok,
            metadata={
                "exit_code": result.exit_code,
                "timed_out": result.timed_out,
                "command": args.command,
            },
        )


register(TerminalTool())
