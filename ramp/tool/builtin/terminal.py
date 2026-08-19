"""terminal -- run a shell command, foreground or background."""

from __future__ import annotations

from pydantic import BaseModel, Field

from ramp.error.types import ToolError, ToolErrorKind
from ramp.terminal.foreground import DEFAULT_TIMEOUT, run_command
from ramp.terminal.pty import run_in_pty
from ramp.tool import readonly_shell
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
    # Offered while planning, but only for commands that read -- see the check in run().
    gates_itself_in_plan_mode = True

    def resource_for(self, args: TerminalInput) -> str | None:
        return args.command

    def permission_action_for(self, args: TerminalInput, context: ToolContext) -> str | None:
        """No approval for a command that provably only reads, while planning.

        Plan mode implies the `safe` preset, where `bash` asks. Prompting for `git log`
        during planning is friction with nothing behind it -- the same predicate that
        decides whether the command is allowed has already established it writes
        nothing. One predicate, both decisions, so they cannot drift apart.
        """
        if context.read_only:
            # Either the command only reads, so there is nothing to approve, or it is
            # about to be refused outright by run(). Asking "allow bash?" for a command
            # plan mode will reject anyway is a question with no useful answer -- and
            # where nobody is watching it is a prompt that never gets answered, so the
            # refusal never arrives either.
            return None
        return self.permission_action

    # `mutates` stays True: the registry must keep withholding the shell by default,
    # because most of what it does writes. Plan mode is the exception, and it is handled
    # below rather than by flipping this -- see `available_in_plan_mode`.
    async def run(self, args: TerminalInput, context: ToolContext) -> ToolResult:
        if context.read_only and not readonly_shell.is_read_only(args.command):
            raise ToolError(
                ToolErrorKind.PERMISSION_DENIED, readonly_shell.refusal(args.command)
            )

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
