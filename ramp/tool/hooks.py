"""User-defined hooks around tool calls (absent from ARCH.md).

Lets a project say "run the formatter after every edit" or "never let the agent run
`git push`" without changing ramp. Configured in ``.ramp.yaml``:

    hooks:
      - event: post_tool
        tools: [patch, write_file]
        command: "ruff format {path}"
      - event: pre_tool
        tools: [terminal]
        command: "grep -qv 'git push' <<< {args}"
        block_on_failure: true

A ``pre_tool`` hook with ``block_on_failure`` turns a non-zero exit into a refusal the
model sees, which is how the deny case works. ``post_tool`` hooks are advisory: their
output is appended to the result, and a failure is reported but does not undo the call.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import shlex
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any

from ramp.util.env import Passthrough, child_env
from ramp.util.log import get_logger
from ramp.util.proc import release

log = get_logger(__name__)

DEFAULT_TIMEOUT = 30.0


class HookEvent(StrEnum):
    PRE_TOOL = "pre_tool"
    POST_TOOL = "post_tool"


@dataclass(slots=True)
class Hook:
    event: HookEvent
    command: str
    tools: list[str] = field(default_factory=list)  # empty = every tool
    block_on_failure: bool = False
    timeout: float = DEFAULT_TIMEOUT

    def applies_to(self, tool_name: str) -> bool:
        return not self.tools or tool_name in self.tools


@dataclass(slots=True)
class HookOutcome:
    ok: bool
    output: str = ""
    blocked: bool = False
    reason: str = ""


class HookRunner:
    """Runs hooks around tool execution."""

    def __init__(
        self, hooks: list[Hook], workdir: Path, *, env_passthrough: Passthrough = ()
    ) -> None:
        self.hooks = hooks
        self.workdir = workdir
        self.env_passthrough = env_passthrough

    def for_event(self, event: HookEvent, tool_name: str) -> list[Hook]:
        return [h for h in self.hooks if h.event is event and h.applies_to(tool_name)]

    async def run(
        self,
        event: HookEvent,
        tool_name: str,
        arguments: dict[str, Any],
        result_text: str = "",
    ) -> HookOutcome:
        """Run every hook for this event. Stops at the first blocking failure."""
        outputs: list[str] = []

        for hook in self.for_event(event, tool_name):
            command = _substitute(hook.command, tool_name, arguments, result_text)
            ok, output = await _execute(
                command, self.workdir, hook.timeout, child_env(self.env_passthrough)
            )

            if output.strip():
                outputs.append(f"[{hook.event.value} hook] {output.strip()[:500]}")

            if not ok and hook.block_on_failure:
                return HookOutcome(
                    ok=False,
                    output="\n".join(outputs),
                    blocked=True,
                    reason=(
                        f"blocked by a {hook.event.value} hook: {command}"
                        + (f"\n{output.strip()[:300]}" if output.strip() else "")
                    ),
                )
            if not ok:
                log.info("non-blocking hook failed: %s", command)

        return HookOutcome(ok=True, output="\n".join(outputs))


def _substitute(
    template: str, tool_name: str, arguments: dict[str, Any], result_text: str
) -> str:
    """Fill {tool}, {path}, {args} and {result} in a hook command.

    Every value is shell-quoted. A hook command runs with the agent's privileges, and
    the values come from model output, so interpolating them raw would be an injection
    hole in the one place designed to prevent them.
    """
    path = arguments.get("path") or arguments.get("file") or ""
    replacements = {
        "{tool}": shlex.quote(tool_name),
        "{path}": shlex.quote(str(path)),
        "{args}": shlex.quote(json.dumps(arguments, default=str)),
        "{result}": shlex.quote(result_text[:2000]),
    }
    for token, value in replacements.items():
        template = template.replace(token, value)
    return template


async def _execute(
    command: str, workdir: Path, timeout: float, env: dict[str, str]
) -> tuple[bool, str]:
    try:
        process = await asyncio.create_subprocess_exec(
            "/bin/bash",
            "-c",
            command,
            cwd=str(workdir),
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            stdin=asyncio.subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError as exc:
        return False, f"could not run hook: {exc}"

    try:
        try:
            stdout, _ = await asyncio.wait_for(process.communicate(), timeout=timeout)
        except TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            await process.wait()
            return False, f"hook timed out after {timeout:.0f}s"

        return process.returncode == 0, stdout.decode("utf-8", "replace")
    finally:
        release(process)


def load_hooks(raw: list[dict[str, Any]] | None) -> list[Hook]:
    """Build hooks from config, skipping malformed entries rather than failing."""
    hooks: list[Hook] = []
    for entry in raw or []:
        if not isinstance(entry, dict):
            continue
        try:
            event = HookEvent(str(entry.get("event", "")))
        except ValueError:
            log.warning("skipping hook with unknown event: %r", entry.get("event"))
            continue

        command = entry.get("command")
        if not isinstance(command, str) or not command.strip():
            log.warning("skipping hook with no command: %r", entry)
            continue

        hooks.append(
            Hook(
                event=event,
                command=command,
                tools=[str(t) for t in entry.get("tools") or []],
                block_on_failure=bool(entry.get("block_on_failure", False)),
                timeout=float(entry.get("timeout", DEFAULT_TIMEOUT)),
            )
        )
    return hooks
