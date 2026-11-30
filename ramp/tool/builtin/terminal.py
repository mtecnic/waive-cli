"""terminal -- run a shell command, foreground or background."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

from ramp.error.types import ToolError, ToolErrorKind
from ramp.permission.manager import PermissionRequest
from ramp.sandbox.base import DENIED_MARKERS, NETWORK_DENIED_MARKERS
from ramp.terminal import remote
from ramp.terminal.foreground import DEFAULT_TIMEOUT, run_command
from ramp.terminal.pty import run_in_pty
from ramp.tool import readonly_shell, shell_risk
from ramp.tool.access import protection_for
from ramp.tool.base import ToolBase, ToolContext, ToolResult
from ramp.tool.registry import register
from ramp.util.log import get_logger

log = get_logger(__name__)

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
            "Run detached and return immediately. Use for servers and watchers; then "
            "`process` action='wait' with `until` set to its ready line, rather than "
            "sleeping a guess."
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
        "Set background=true for long-running processes. A job on another machine over "
        "ssh lives only as long as the connection: start it detached there (tmux new -d, "
        "nohup … &) and read its log."
    )
    toolset = "terminal"
    permission_action = "bash"
    input_model = TerminalInput
    # Offered while planning, but only for commands that read -- see the check in run().
    gates_itself_in_plan_mode = True

    def resource_for(self, args: TerminalInput) -> str | None:
        return args.command

    def permission_request_for(
        self, args: TerminalInput, context: ToolContext
    ) -> PermissionRequest | None:
        """The `bash` request, carrying what the risk classifier saw.

        While planning, a command that provably only reads *and* trips no finding
        needs no approval: plan mode implies the `safe` preset, where `bash` asks, and
        prompting for `git log` is friction with nothing behind it. A read that touches
        a protected path (`cat .env`) is not exempt -- it reaches the manager and its
        deny tier. A command plan mode will refuse anyway still goes through the
        request so the refusal, not an unanswerable prompt, is what arrives.
        """
        verdict = shell_risk.classify(
            args.command, workdir=context.workdir, protected=protection_for(context)
        )
        if context.read_only and verdict.clean:
            return None
        return PermissionRequest(
            action=self.permission_action or "bash",
            resource=args.command,
            tool_name=self.name,
            findings=verdict.findings,
            triggers=verdict.triggers,
        )

    # `mutates` stays True: the registry must keep withholding the shell by default,
    # because most of what it does writes. Plan mode is the exception, and it is handled
    # below rather than by flipping this -- see `available_in_plan_mode`.
    def json_schema(self, context: ToolContext | None = None) -> dict[str, Any]:
        """Declare the timeout bounds this deployment actually enforces.

        The default and the ceiling are part of the text the model reads, so a config
        that cannot reach them controls nothing. `terminal.default_timeout` and
        `terminal.max_timeout` were declared, documented in `waive config --explain`, and
        read by nobody: the schema took its numbers from the module constants below.
        """
        schema = super().json_schema(context)
        # The starting directory goes INTO the description the model reads. Without
        # it, 67% of real terminal calls opened with `cd <the session's own workdir>
        # && ` -- ~18k tokens a week of the model defensively re-establishing a fact
        # the harness always knew.
        workdir = getattr(context, "workdir", None)
        if workdir is not None:
            schema["function"]["description"] = (
                f"{self.description} Commands start in {workdir} -- no need to cd there."
            )
        config = getattr(context, "config", None)
        terminal = getattr(config, "terminal", None)
        if terminal is None:
            return schema
        field = schema["function"]["parameters"]["properties"].get("timeout")
        if isinstance(field, dict):
            field["default"] = int(terminal.default_timeout)
            field["maximum"] = int(terminal.max_timeout)
        return schema

    async def run(self, args: TerminalInput, context: ToolContext) -> ToolResult:
        if context.read_only and not readonly_shell.is_read_only(args.command):
            # `read_only` is set by plan mode *and* by a read-only subagent, and the
            # context says which: without it a reader was told 146 times that "plan mode
            # is active" and to wait for a plan nobody was writing.
            raise ToolError(
                ToolErrorKind.PERMISSION_DENIED,
                readonly_shell.refusal(
                    args.command, planning=context.read_only_reason != "errand"
                ),
            )

        session = context.terminal
        if session is None:
            raise ToolError(
                ToolErrorKind.EXECUTION_ERROR, "no terminal is available in this context, and none will be -- it is not "
                "wired in this session. Answer from what you can read instead."
            )

        if args.background:
            process = await session.manager.spawn(
                args.command, context.workdir, env=session.child_env(), sandbox=session.sandbox
            )
            return ToolResult(
                content=(
                    f"started background process {process.id} (pid {process.pid}).\n"
                    "Use the `process` tool to poll, read its log, watch it, or kill it."
                    + remote.advice(args.command, background=True)
                ),
                metadata={"process_id": process.id, **_sandbox_meta(session)},
            )

        if args.pty:
            pty_result = await run_in_pty(
                args.command,
                context.workdir,
                timeout=float(args.timeout),
                env=session.child_env(),
                max_output=context.max_output_bytes,
                tracker=session,
                sandbox=session.sandbox,
            )
            killed = _killed_note(session, pty_result.pid)
            output = pty_result.output.strip() or "[no output]"
            return ToolResult(
                content=killed + output + _walls_note(session, pty_result.ok, output),
                is_error=not pty_result.ok,
                metadata={
                    "exit_code": pty_result.exit_code,
                    "pty": True,
                    "command": args.command,
                    "killed_by_user": bool(killed),
                    **_sandbox_meta(session),
                },
            )

        timeout = await _effective_timeout(args, context, session)
        result = await run_command(
            args.command,
            context.workdir,
            timeout=timeout,
            env=session.child_env(),
            state=session.state_for_next_command(),
            max_output=context.max_output_bytes,
            derived_timeout=timeout > args.timeout,
            tracker=session,
            sandbox=session.sandbox,
            state_dir=session.state_dir,
        )
        killed = _killed_note(session, result.session_id)
        if not result.detached:
            # A detached command's duration so far is not how long it takes.
            session.timings.observe(
                args.command, result.duration_ms, completed=not result.timed_out
            )
        session.note(result)
        return ToolResult(
            # Uncut when there is somewhere to spill it: cut here first and the spill
            # file held the 32K cut, not the output, so "the full output is at <path>"
            # pointed at a file with the middle already gone. The capture is bounded
            # by `max_output_bytes`, so the spill is too.
            content=killed
            + result.render(0 if context.output_store is not None else context.max_result_chars)
            + _walls_note(session, result.ok, result.stdout + result.stderr)
            + remote.advice(
                args.command,
                seconds=result.duration_ms / 1000,
                timed_out=result.timed_out,
                detached=bool(result.detached),
            ),
            is_error=not result.ok,
            metadata={
                "exit_code": result.exit_code,
                "timed_out": result.timed_out,
                "killed_by_user": bool(killed),
                "background_child": result.background_child,
                "command": args.command,
                **({"process_id": result.detached, "detached": True} if result.detached else {}),
                # Recorded so the next derivation can read the tool's own numbers, and
                # so the TUI can show what a command actually cost.
                "duration_ms": round(result.duration_ms),
                "timeout": timeout,
                "listeners": [item.describe() for item in result.listeners],
                **_sandbox_meta(session),
            },
        )


register(TerminalTool())


def _sandbox_meta(session: Any) -> dict[str, str]:
    sandbox = getattr(session, "sandbox", None)
    return {"sandbox": sandbox.name} if sandbox is not None else {}


def _walls_note(session: Any, ok: bool, output: str) -> str:
    """One sentence when a sandboxed command failed against the sandbox's walls, so
    the model stops retrying a write that can never succeed and says what to change."""
    sandbox = getattr(session, "sandbox", None)
    if ok or sandbox is None:
        return ""
    if getattr(sandbox, "proxy_socket", None) is not None and any(
        marker in output for marker in NETWORK_DENIED_MARKERS
    ):
        return (
            "\n[sandbox] The network is limited to an allowlist and this host is not on "
            "it. If the command needs it, tell the user; they can add the host to "
            "sandbox.network_allow in ~/.ramp/config.yaml."
        )
    if not any(marker in output for marker in DENIED_MARKERS):
        return ""
    return (
        "\n[sandbox] This command runs sandboxed: it may write only the workspace, the "
        "session scratch directory, /tmp and existing tool caches, and secrets files are "
        "hidden. If it needs another path, tell the user; they can add it to "
        "sandbox.writable in ~/.ramp/config.yaml."
    )


async def _effective_timeout(
    args: TerminalInput, context: ToolContext, session: Any
) -> float:
    """The timeout to actually use: the model's value, raised by what history shows.

    The model has no way to know how long this project's typecheck takes -- in one
    recorded session it chose ten different values across 169 calls and left the field
    unset on 91 of them. ramp has watched every one of those commands run.

    Never lowers the model's value, and never raises anything without at least three
    past runs of the same kind of command. A failure to read history is not a failure to
    run the command.
    """
    requested = float(args.timeout)
    store = context.session_store
    if store is None:
        return requested

    if session.timings.stale:
        try:
            rows = await store.command_timings(str(context.workdir))
        except Exception as exc:  # advisory; never break a command over a stale cache
            log.debug("could not read command timings: %s", exc)
            return requested
        session.timings.load(rows)

    return session.timings.timeout_for(args.command, requested, ceiling=MAX_TIMEOUT)


def _killed_note(session: Any, pid: int) -> str:
    """The first line of a result the user stopped, or "" when they did not.

    Without it a user kill reads as `Exit code: -15` -- a crash, which the model answers
    by running the same command again.
    """
    if not pid or pid not in session.killed_by_user:
        return ""
    session.killed_by_user.discard(pid)
    return (
        "The user stopped this command while it ran. Do not run it again unless they "
        "ask; anything it printed is below.\n\n"
    )
