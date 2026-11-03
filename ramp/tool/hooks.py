"""User-defined hooks on the agent's lifecycle (absent from ARCH.md).

Lets a project say "run the formatter after every edit", "never let the agent run
`git push`", "load today's notes when a session starts" or "do not stop until the
tests pass" without changing ramp. Configured in ``.ramp.yaml`` (which needs
``waive trust``) or the user's config:

    hooks:
      - event: post_tool
        tools: [patch, write_file]
        command: "ruff format {path}"
      - event: pre_tool
        tools: [terminal]
        command: "grep -qv 'git push' <<< {args}"
        block_on_failure: true
      - event: turn_complete
        command: "uv run pytest -q || { echo 'tests fail; keep going' >&2; exit 2; }"

Events, in the order a session meets them: ``session_start``, ``user_prompt``,
``pre_tool``, ``post_tool``, ``notification`` (ramp is about to ask the user
something), ``subagent_stop``, ``pre_compact``, ``turn_complete``, ``session_end``.

A ``pre_tool`` hook runs *before* the permission check and may decide it: stdout
``{"decision": "allow" | "deny" | "ask"}`` (or Claude Code's
``hookSpecificOutput.permissionDecision``). ``allow`` skips the question but never the
refusal of a protected path; ``ask`` puts the question to the user whatever the mode.
``{"updated_input": {...}}`` (Claude Code: ``updatedInput``) rewrites the call's
arguments, and the rewritten call is what the permission check sees.

Claude Code's own ``settings.json`` hooks are read too (`load_claude_hooks`): the
user's ``~/.claude/settings.json`` by default, and a project's ``.claude/settings*.json``
only when the user's own config says ``compat.claude_hooks: user+project``.

The contract, modelled on the one Claude Code, hermes-agent and pi converged on:

* The command runs under ``/bin/bash -c`` in the workdir -- bash, not ``sh``, so
  bashisms in a one-liner work and a hook script with a ``sh`` shebang is still run by
  its own interpreter -- with a JSON payload on **stdin** --
  ``event``, ``session_id``, ``cwd``, and per event ``tool_name``/``arguments``/
  ``result``, ``prompt``, ``text``/``iterations``/``files_changed``, ``trigger`` --
  and ``RAMP_HOOK_EVENT``/``RAMP_SESSION_ID`` in its environment. The ``{tool}``,
  ``{path}``, ``{args}`` and ``{result}`` substitutions remain for one-liners.
* **Exit 2 blocks**: a ``pre_tool`` call is refused, a ``user_prompt`` turn is not
  started, a ``turn_complete`` is not final -- the model is sent back with the
  hook's output as the reason. ``block_on_failure`` makes any non-zero exit block,
  as before. Other events treat a non-zero exit as a reported failure.
* Stdout that parses as a JSON object may carry ``context`` -- text appended to a
  ``user_prompt`` turn's prompt for the model to read -- and ``reason`` for a block.
  Anything else on stdout is the hook's output, shown and (for ``post_tool``)
  appended to the result.

A ``turn_complete`` hook that keeps sending the model back is bounded by the turn's
iteration limit, like every other loop.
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
    SESSION_START = "session_start"
    USER_PROMPT = "user_prompt"
    PRE_TOOL = "pre_tool"
    POST_TOOL = "post_tool"
    PRE_COMPACT = "pre_compact"
    TURN_COMPLETE = "turn_complete"
    SESSION_END = "session_end"
    SUBAGENT_STOP = "subagent_stop"
    NOTIFICATION = "notification"


#: Exit status that means "block", whatever `block_on_failure` says.
BLOCK_EXIT = 2
#: Events where a block has a meaning the loop can act on.
BLOCKING_EVENTS = frozenset({HookEvent.PRE_TOOL, HookEvent.USER_PROMPT, HookEvent.TURN_COMPLETE})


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
    #: Text a hook asked to put in front of the model (`{"context": ...}` on stdout).
    context: str = ""
    #: A `pre_tool` hook's word on the permission question: allow, deny or ask.
    decision: str | None = None
    #: A `pre_tool` hook's rewrite of the call's arguments.
    updated_input: dict[str, Any] | None = None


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
        tool_name: str = "",
        arguments: dict[str, Any] | None = None,
        result_text: str = "",
        **fields: Any,
    ) -> HookOutcome:
        """Run every hook for this event. Stops at the first block.

        ``fields`` are the event's own payload keys -- `prompt`, `text`, `trigger`,
        `session_id` -- and go to the hook as JSON on stdin beside the tool fields.
        """
        arguments = arguments or {}
        outputs: list[str] = []
        contexts: list[str] = []
        session_id = str(fields.get("session_id") or "")
        payload = {
            "event": event.value,
            "cwd": str(self.workdir),
            "tool_name": tool_name,
            "arguments": arguments,
            "result": result_text[:20_000],
            **fields,
        }
        # Claude Code's field names alongside ramp's, so its hook scripts run unchanged.
        payload["hook_event_name"] = CLAUDE_EVENT_NAMES.get(event, event.value)
        payload["tool_input"] = arguments
        if tool_name:
            payload["claude_tool_name"] = RAMP_TO_CLAUDE.get(tool_name, tool_name)
        env = child_env(
            self.env_passthrough,
            extra={
                "RAMP_HOOK_EVENT": event.value,
                "RAMP_SESSION_ID": session_id,
                # What Claude Code's hook scripts read for the project root.
                "CLAUDE_PROJECT_DIR": str(self.workdir),
            },
        )
        decision: str | None = None
        updated: dict[str, Any] | None = None

        for hook in self.for_event(event, tool_name):
            command = _substitute(hook.command, tool_name, arguments, result_text)
            stdin = json.dumps(payload, default=str).encode("utf-8")
            status, output = await _execute(command, self.workdir, hook.timeout, env, stdin)
            structured = _structured(output)
            if structured is not None:
                if isinstance(structured.get("context"), str) and structured["context"]:
                    contexts.append(structured["context"])
                specific = structured.get("hookSpecificOutput")
                specific = specific if isinstance(specific, dict) else {}
                shown = str(
                    structured.get("reason")
                    or specific.get("permissionDecisionReason")
                    or structured.get("output")
                    or ""
                )
                if event is HookEvent.PRE_TOOL:
                    said = _decision(structured, specific)
                    if said == "deny":
                        status = BLOCK_EXIT
                    elif said is not None and (decision is None or said == "ask"):
                        decision = said  # ask outranks allow
                    rewrite = structured.get("updated_input", specific.get("updatedInput"))
                    if isinstance(rewrite, dict):
                        updated = {str(k): v for k, v in rewrite.items()}
                        arguments = updated
                        payload["arguments"] = payload["tool_input"] = updated
            else:
                shown = output
            if shown.strip():
                outputs.append(f"[{hook.event.value} hook] {shown.strip()[:500]}")

            blocks = status == BLOCK_EXIT and event in BLOCKING_EVENTS
            if blocks or (status != 0 and hook.block_on_failure):
                return HookOutcome(
                    ok=False,
                    output="\n".join(outputs),
                    blocked=True,
                    reason=(
                        f"blocked by a {hook.event.value} hook: {command}"
                        + (f"\n{shown.strip()[:300]}" if shown.strip() else "")
                    ),
                    context="\n\n".join(contexts),
                )
            if status != 0:
                log.info("non-blocking hook failed (exit %s): %s", status, command)

        return HookOutcome(
            ok=True,
            output="\n".join(outputs),
            context="\n\n".join(contexts),
            decision=decision,
            updated_input=updated,
        )


def _decision(structured: dict[str, Any], specific: dict[str, Any]) -> str | None:
    """allow / deny / ask from either ramp's or Claude Code's spelling."""
    raw = specific.get("permissionDecision", structured.get("decision"))
    if not isinstance(raw, str):
        return None
    raw = raw.strip().lower()
    return {"approve": "allow", "block": "deny"}.get(raw, raw) if raw in (
        "allow", "deny", "ask", "approve", "block"
    ) else None


#: Claude Code's tool names, for its matchers and payloads.
RAMP_TO_CLAUDE: dict[str, str] = {
    "terminal": "Bash", "patch": "Edit", "write_file": "Write", "read_file": "Read",
    "list_dir": "LS", "search_files": "Grep", "web_fetch": "WebFetch",
    "web_search": "WebSearch", "delegate": "Task", "todo": "TodoWrite",
}
CLAUDE_EVENTS: dict[str, HookEvent] = {
    "PreToolUse": HookEvent.PRE_TOOL, "PostToolUse": HookEvent.POST_TOOL,
    "UserPromptSubmit": HookEvent.USER_PROMPT, "Stop": HookEvent.TURN_COMPLETE,
    "SubagentStop": HookEvent.SUBAGENT_STOP, "PreCompact": HookEvent.PRE_COMPACT,
    "SessionStart": HookEvent.SESSION_START, "SessionEnd": HookEvent.SESSION_END,
    "Notification": HookEvent.NOTIFICATION,
}
CLAUDE_EVENT_NAMES: dict[HookEvent, str] = {v: k for k, v in CLAUDE_EVENTS.items()}


def load_claude_hooks(paths: list[Path], tool_names: list[str]) -> list[Hook]:
    """Hooks from Claude Code `settings.json` files, as ramp hooks.

    A matcher is a regex over Claude Code's tool names; each ramp tool is matched by
    its Claude name and its own, so `Bash` and `terminal` both reach the shell. An
    empty or `*` matcher means every tool. Unknown events and malformed entries are
    skipped with a log line -- one bad file must not take the others down.
    """
    import re

    hooks: list[Hook] = []
    for path in paths:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        groups = data.get("hooks") if isinstance(data, dict) else None
        if not isinstance(groups, dict):
            continue
        for name, entries in groups.items():
            event = CLAUDE_EVENTS.get(name)
            if event is None or not isinstance(entries, list):
                if event is None:
                    log.info("%s: Claude Code hook event %s has no Waive equivalent", path, name)
                continue
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                matcher = str(entry.get("matcher") or "")
                if matcher in ("", "*"):
                    tools: list[str] = []
                else:
                    try:
                        pattern = re.compile(matcher)
                    except re.error:
                        log.warning("%s: bad matcher %r skipped", path, matcher)
                        continue
                    tools = [
                        t for t in tool_names
                        if pattern.fullmatch(RAMP_TO_CLAUDE.get(t, t)) or pattern.fullmatch(t)
                    ]
                    if not tools:
                        continue
                for spec in entry.get("hooks") or []:
                    if not isinstance(spec, dict) or spec.get("type", "command") != "command":
                        continue
                    command = spec.get("command")
                    if not isinstance(command, str) or not command.strip():
                        continue
                    timeout = spec.get("timeout")
                    hooks.append(
                        Hook(
                            event=event,
                            command=command,
                            tools=tools,
                            timeout=float(timeout) if isinstance(timeout, (int, float)) else DEFAULT_TIMEOUT,
                        )
                    )
    return hooks


def _structured(output: str) -> dict[str, Any] | None:
    """The hook's stdout as a JSON object, if that is what it wrote."""
    text = output.strip()
    if not text.startswith("{"):
        return None
    try:
        parsed = json.loads(text)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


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
    command: str, workdir: Path, timeout: float, env: dict[str, str], stdin: bytes
) -> tuple[int, str]:
    """Run one hook: its exit status and its combined output."""
    try:
        process = await asyncio.create_subprocess_exec(
            "/bin/bash",
            "-c",
            command,
            cwd=str(workdir),
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            stdin=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
    except OSError as exc:
        return 1, f"could not run hook: {exc}"

    try:
        try:
            stdout, _ = await asyncio.wait_for(process.communicate(stdin), timeout=timeout)
        except TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            await process.wait()
            return 1, f"hook timed out after {timeout:.0f}s"

        return process.returncode or 0, stdout.decode("utf-8", "replace")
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
