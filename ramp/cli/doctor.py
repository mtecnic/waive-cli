"""`waive doctor`: everything a first run depends on, checked in one place.

Each piece already existed somewhere -- reachability in the session's readiness line,
superseded keys in `waive config`, a missing program at the point of use, an unknown
window in the log -- so a new user met them one at a time, usually as a failed task.
This asks them all at once, before the first task, and says what to do about each.

The one check nothing else makes is the last: a tiny tool call to the main model. A
vLLM started without `--enable-auto-tool-choice`, or a llama.cpp without `--jinja`,
lists its models and answers a plain prompt perfectly well, and only refuses when the
agent's first real request arrives with tools attached.
"""

from __future__ import annotations

import platform
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from ramp.config.loader import global_config_path
from ramp.config.schema import ROLES
from ramp.error.types import LLMError
from ramp.provider.request import ChatRequest
from ramp.session import budget as budgeting
from ramp.util.install import missing_program

if TYPE_CHECKING:
    from ramp.cli.runtime import Runtime
    from ramp.provider.registry import ResolvedModel

Status = Literal["ok", "warn", "fail"]


@dataclass(frozen=True, slots=True)
class Check:
    status: Status
    name: str
    detail: str


#: One function, no parameters, that any model with tool calling will call.
PING_TOOL = {
    "type": "function",
    "function": {
        "name": "ping",
        "description": "Answer a ping. Call this when asked to ping.",
        "parameters": {"type": "object", "properties": {}},
    },
}


def check_platform() -> list[Check]:
    system = platform.system()
    checks = [Check("ok", "python", sys.version.split()[0])]
    if system == "Windows":
        checks.append(Check(
            "fail", "platform",
            "native Windows is not supported: the shell tool needs a POSIX pty. Use WSL.",
        ))
    elif system == "Darwin":
        checks.append(Check(
            "warn", "platform",
            "macOS works. `waive scan` reads arp and ifconfig when iproute2 is missing; "
            "add servers with `waive providers add` if a host is absent.",
        ))
    else:
        checks.append(Check("ok", "platform", system))
    for program, purpose, required in (
        ("git", "checkpoints, undo and subagent worktrees", True),
        ("rg", "search_files", True),
    ):
        if shutil.which(program):
            checks.append(Check("ok", program, "on PATH"))
        else:
            checks.append(Check(
                "fail" if required else "warn", program,
                missing_program(program, purpose).replace("\n", " "),
            ))
    browsers = Path.home() / ".cache" / "ms-playwright"
    if any(browsers.glob("chromium*")):
        checks.append(Check("ok", "chromium", "installed for the browser tool"))
    else:
        checks.append(Check(
            "warn", "chromium",
            "not installed; the browser tool is unavailable until `playwright install chromium`",
        ))
    return checks


def check_config(runtime: Runtime) -> list[Check]:
    path = global_config_path(runtime.home)
    checks = [
        Check("ok" if path.is_file() else "warn", "config",
              str(path) if path.is_file() else f"no {path} yet -- `waive setup` writes one")
    ]
    for complaint in runtime.config.model.inert_legacy_keys():
        checks.append(Check("warn", "config", f"{complaint} (`waive config migrate` rewrites it)"))
    if runtime.project_trust is not None:
        checks.append(Check("ok", "project", f"project config {runtime.project_trust.summary()}"))
    checks.append(Check("ok", "log", str(runtime.home / "ramp.log")))
    return checks


def check_window(resolved: ResolvedModel, role: str) -> Check:
    """Where one role landed, and whether its window is known and big enough."""
    window = resolved.context_window
    reply = budgeting.response_ceiling(window, resolved.max_output)
    where = f"{resolved.ref} · {window:,} tokens, {reply:,} per reply"
    if resolved.window_basis and resolved.advertised_window:
        where += f" (of {resolved.advertised_window:,}: {resolved.window_basis})"
    if not resolved.context_window_measured:
        return Check(
            "warn", role,
            f"{where} -- the server does not report its window, so this is a guess. Set "
            f"`context_window` on provider {resolved.provider!r} to the size it loads.",
        )
    if budgeting.small_window(window):
        return Check(
            "warn", role,
            f"{where} -- a large file written in one reply may be cut off; 65,536 or more works best.",
        )
    return Check("ok", role, where)


async def check_tool_calling(resolved: ResolvedModel, timeout: float = 90.0) -> Check:
    """One tiny request with a tool attached, to the model that will run the agent."""
    request = ChatRequest(
        model=resolved.model_id,
        messages=[{"role": "user", "content": "Ping. Use the ping tool."}],
        tools=[PING_TOOL],
        max_tokens=256,
        extra={"chat_template_kwargs": {"enable_thinking": False}},
    )
    try:
        completion = await resolved.endpoint.complete_nonstreaming(request, timeout=timeout)
    except LLMError as exc:
        return Check("fail", "tool calling", f"{resolved.ref} refused a request with tools: {exc}")
    if completion.tool_calls:
        return Check("ok", "tool calling", f"{resolved.ref} called the tool")
    return Check(
        "warn", "tool calling",
        f"{resolved.ref} accepted tools but answered in text; it may not be tuned for tool "
        "use, or its server's tool-call parser does not match the model.",
    )


def check_sandbox(runtime: Runtime) -> list[Check]:
    """What confines the model's shell commands. Unconfined is a warning, not a
    failure: it is how ramp ran before there was a sandbox, and `sandbox.backend: none`
    is a legitimate choice."""
    sandbox = getattr(runtime, "sandbox", None)
    reason = getattr(runtime, "sandbox_reason", "") or "not configured"
    if sandbox is not None:
        return [Check("ok", "sandbox", reason)]
    return [Check("warn", "sandbox", reason)]


def check_subagents(runtime: Runtime) -> list[Check]:
    """Whether subagents really run somewhere other than the main model."""
    note = runtime.subagent_routing_note() if hasattr(runtime, "subagent_routing_note") else None
    if note is None:
        return [Check("ok", "subagents", runtime.config.model.primary("subagent") or "not set")]
    return [Check("warn", "subagents", note)]


def check_plugins(runtime: Runtime) -> list[Check]:
    """What each enabled plugin adds -- a plugin is code the user chose to run."""
    from ramp.cli.runtime import _plugins

    out: list[Check] = []
    for plugin in _plugins(runtime.paths):
        parts = []
        if names := plugin.skill_names():
            parts.append(f"{len(names)} skill(s)")
        if plugin.hooks:
            parts.append(f"{len(plugin.hooks)} hook(s)")
        if plugin.mcp_servers:
            parts.append(f"{len(plugin.mcp_servers)} MCP server(s)")
        pinned = f" @ {plugin.commit[:7]}" if plugin.commit else ""
        out.append(Check("ok", f"plugin {plugin.name}", f"{plugin.version}{pinned}: {', '.join(parts) or 'nothing'}"))
    return out


async def diagnose(runtime: Runtime, *, probe: bool = True) -> list[Check]:
    checks = [
        *check_platform(), *check_config(runtime), *check_sandbox(runtime),
        *check_subagents(runtime), *check_plugins(runtime),
    ]

    if not runtime.config.providers:
        checks.append(Check(
            "fail", "providers",
            "none configured -- `waive setup` finds servers on this network, or "
            "`waive providers add <name> --url <host:port>` adds one",
        ))
        return checks

    results = await runtime.providers.discover_all()
    for provider in runtime.config.providers:
        result = results.get(provider.name)
        unusable = runtime.providers.unavailable.get(provider.name)
        if unusable is not None:
            # Never probed: its key could not be resolved. Saying "nothing answered"
            # here sent the user looking for a server that was never asked.
            checks.append(Check("fail", provider.name, f"not usable: {unusable}"))
        elif result is not None and result.healthy:
            count = len(result.models)
            checks.append(Check("ok", provider.name, f"{provider.url} · {count} model(s)"))
        elif result is not None and result.auth_required:
            checks.append(Check(
                "fail", provider.name,
                f"{provider.url} wants a key; `waive providers add {provider.name} --url "
                f"{provider.url} --key-env <VAR>`",
            ))
        else:
            checks.append(Check(
                "fail", provider.name,
                f"nothing answered at {provider.url}; is the model server running?",
            ))

    main: ResolvedModel | None = None
    for role in ROLES:
        ref = runtime.config.model.primary(role)
        try:
            resolved = await runtime.providers.resolve(ref, role=role)
        except LLMError as exc:
            checks.append(Check("fail", role, str(exc)))
            continue
        checks.append(check_window(resolved, role))
        if role == "main":
            main = resolved

    if probe and main is not None:
        checks.append(await check_tool_calling(main))
    return checks
