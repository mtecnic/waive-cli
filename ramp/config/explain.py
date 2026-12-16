"""Human descriptions of every configuration key.

``waive config`` prints the effective values, which tells you what is set but not what
*can* be set or what it means. Roughly twenty-five knobs previously existed only if you
read ``schema.py``.

Descriptions live here rather than as Pydantic ``Field(description=...)`` so the schema
stays a data model, and so a missing description is a test failure rather than a
silently blank column.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ramp.config.schema import Config

DESCRIPTIONS: dict[str, str] = {
    # model
    "model.roles": (
        "Which models run each role, most preferred first: `main` holds the conversation, "
        "`subagent` runs delegated work, `mechanical` summarises. Every role's list is its "
        "own fallback chain. Set here, this supersedes `model.default` and `model.subagent`."
    ),
    "model.default": "Model to use, as provider/name. `waive models` lists them.",
    "model.fallback_chain": "Models tried in order if the primary is down or rate-limited.",
    "model.retry_attempts": "Times the provider chain is retried before giving up.",
    "model.reasoning_effort": "How hard it thinks when it thinks.",
    "model.role_effort": (
        "Per-role thinking depth; unset roles use model.reasoning_effort. "
        "Ships with subagent: low."
    ),
    "model.max_response_tokens": "Ceiling on one response, reasoning included.",
    "model.context_window_cap": (
        "Hard cap on the context window RAMP budgets against on a local box, in "
        "tokens. Unset (the default) measures each box's KV cache and fits within it, "
        "falling back to 65,536 where the server does not report one. 0 trusts the "
        "advertised window. A per-provider context_window overrides it."
    ),
    "model.reasoning": "How often the model thinks: off | low | hybrid | high.",
    "model.subagent": "Where subagents run. Empty keeps them on the main model.",
    "model.mechanical": "Model for summaries and suggestions. Empty uses the default.",
    "model.compaction_model": "Smaller model for summarising history. Empty uses the default.",
    # providers
    "providers": (
        "Endpoints to talk to. Each needs a name and url; api_key is optional. "
        "timeout bounds connecting and the first output; stall_timeout the longest "
        "silence once output is flowing."
        "From a project .ramp.yaml this needs `waive trust`."
        " api_key may be plain text, $ENV:NAME (read from the environment at startup) "
        "or $KEYRING:service/user (needs `pip install ramp[keyring]`); waive config never "
        "prints a plain key."
        " api selects the dialect: openai (default; every local server), anthropic, "
        "gemini or bedrock. auth: gcloud uses your own `gcloud auth application-default "
        "login` credentials as a bearer (Vertex AI); bedrock signs with the AWS chain "
        "(AWS_BEARER_TOKEN_BEDROCK, the key variables, or a profile) and takes region."
    ),
    # discovery
    "discovery.scan_hosts": "Extra hosts for `waive scan`, beyond the neighbour table.",
    "discovery.scan_ports": "Ports `waive scan` probes (Ollama, llama.cpp, vLLM, LM Studio).",
    "discovery.ttl_seconds": "How long a discovered model list stays fresh before re-probing.",
    "discovery.probe_timeout": "Seconds to wait for an endpoint before treating it as down.",
    "discovery.refresh_seconds": "While idle, re-probe every provider this often (0: never).",
    # permission
    "permission.mode": "safe = confirm every change · dev = confirm shell · auto = never ask, except before deleting a whole project, repo, home or disk · plan = plan mode's preset (reads and network free, delete denied). A project .ramp.yaml can only lower this.",
    "permission.plan_notes": "Files write_file/patch may still touch in plan mode -- the plan, devlogs, logs. Globs on the workdir-relative path. From a project .ramp.yaml this needs `waive trust`.",
    "permission.rules": "Per-action overrides, matched most-specific-first on a path glob.",
    "permission.accept_findings": (
        "Shell-risk findings that run without asking: destructive, publishes, "
        "fetches_and_executes, protected_path, env_injection, opaque_shell, catastrophic, "
        "or all. Empty means every finding asks in safe/dev; auto mode already runs every "
        "finding except catastrophic and protected_path."
    ),
    "permission.remember_mode": "Reopen the TUI in the last mode you chose for this workspace (never plan mode, never over --auto/--safe/--plan). Off by default.",
    "permission.reviewer": "A second look at AUTO. off (default) · veto: a second model reads each flagged command AUTO would run unasked and may refuse it · advise: its opinion is only recorded. A project may set veto, never off.",
    "permission.reviewer_model": "The reviewer's provider/model; default the mechanical role.",
    "permission.protect": (
        "Extra protected paths as globs or ~-anchored paths. Matches are refused for "
        "reading and writing by every tool and in shell commands, in every mode."
    ),
    "permission.unprotect": (
        "Paths to exempt from the built-in protected set (.env files, ~/.ssh, ~/.gnupg, "
        "credential stores, .git/config and hooks, Waive's own config and session "
        "database, shell startup files). Globs on the resolved path."
    ),
    # agent
    "agent.max_iterations": "Tool-call rounds before the agent stops and asks.",
    "agent.max_extensions": "Extra rounds the agent may earn by asking, in blocks.",
    "agent.auto_extend": "Let unattended runs extend themselves too.",
    "agent.prewarm": "Warm the model's prompt cache at session start: auto, on or off.",
    "agent.doom_thresholds": "Repeat counts that earn an advisory reminder.",
    "agent.doom_threshold": "Superseded by agent.doom_thresholds; still honoured.",
    "agent.doom_window": "How many recent calls are examined for repetition.",
    "agent.demote_threshold": (
        "Share of the budget past which old tool output is sent as a one-line stub "
        "naming what ran and how to recover it. Below the compaction threshold, so a "
        "long session sheds bulk before it has to summarise. 0 turns it off."
    ),
    "agent.demote_min_chars": (
        "Smallest tool result or call argument worth stubbing. Below this the stub "
        "costs about as much as the text it replaces."
    ),
    "agent.demote_min_reclaim_tokens": (
        "How much a stubbing pass must reclaim to run at all. Rewriting history ends "
        "the provider's cached prompt prefix, so a small saving is a net loss."
    ),
    "agent.compaction_threshold": "Context fraction at which history is summarised (0.85 = 85%).",
    "agent.compaction_reserve_tokens": "Headroom kept so a summary itself cannot overflow.",
    "agent.max_parallel_tools": "Independent tool calls run at once in a single turn.",
    "agent.subagent_max_iterations": "Tool-call rounds a subagent gets before it reports back.",
    "agent.delegate_timeout": "Seconds one subagent may run before it is abandoned.",
    "agent.max_subagents": "Subagents that may investigate at once.",
    "agent.checkpoint_enabled": "Take a git checkpoint before the first edit of a turn (`waive undo`).",
    # tool
    "tool.max_result_chars": "Model-facing size cap per tool result; larger output spills to disk.",
    "tool.check_ttl_seconds": "How long a tool's availability probe is cached.",
    "tool.check_grace_seconds": "Window in which a flaky probe does not remove a tool.",
    "tool.mcp_startup_wait": (
        "Seconds the first request waits for MCP servers to finish connecting. The tool "
        "list is part of the cached prompt prefix, so a server arriving late costs the "
        "session's cache reuse. 0 sends the first request without waiting."
    ),
    "tool.disabled": "Tool names to withhold entirely.",
    "tool.packs": (
        "Toolsets to allow: core, file, shell, memory, mcp, general, readonly. Empty = all, "
        "except a main window under 65,536 withholds browser, code_intel, delegate and "
        "skill_write unless packs is set."
    ),
    # hooks
    "hooks": (
        "Commands run on the agent's lifecycle: session_start, user_prompt, pre_tool, "
        "post_tool, pre_compact, turn_complete, session_end. The event's JSON arrives on "
        "stdin; exit 2 blocks (a call, a prompt, or stopping); stdout JSON {context} is "
        "shown to the model. From a project .ramp.yaml this needs `waive trust`."
    ),
    # terminal
    "code_intel.servers": "Extra language servers for code_intel: a list of {name, command: [...], suffixes: [...], language}, tried before the built-in gopls, rust-analyzer, clangd, jdtls, ruby-lsp, lua and zls.",
    "code_intel.repo_map": "Put a ranked map of the repository's definitions (files by recent activity, each with its classes and functions) in the system prompt, about 4% of the window. On by default.",
    "compat.claude_hooks": "Run Claude Code settings.json hooks too: none (default) · user (~/.claude/settings.json) · user+project (also the project's .claude/settings*.json, which a cloned repository brings). Your own config only.",
    "sandbox.backend": "Confinement for the model's shell commands: auto (bubblewrap on Linux, sandbox-exec on macOS, else none with a warning) · bwrap · seatbelt · container · none. A named backend that cannot run is an error. Your own config only.",
    "sandbox.network": "How the sandbox reaches the network. open (default): it shares the host's network · allowlist (bwrap): each command gets its own network namespace and reaches only sandbox.network_allow through Waive's proxy.",
    "sandbox.network_allow": "Hosts an allowlist sandbox may reach: example.com, *.example.com, or *. Defaults to package registries and git hosts.",
    "sandbox.writable": "Extra paths the sandboxed shell may write, beyond the workspace, scratch, /tmp and existing tool caches (~/.cache, ~/.npm, ~/.cargo …).",
    "sandbox.container.image": "Image for sandbox.backend: container -- the toolchain the model's commands run with. Required for that backend.",
    "sandbox.container.runtime": "Which container CLI runs it: auto (docker, else podman) · docker · podman. DOCKER_HOST/CONTAINER_HOST work when the daemon sees the same paths.",
    "sandbox.container.args": "Extra `run` arguments for the sandbox container, e.g. [--network, none] or [--memory, 8g].",
    "terminal.default_timeout": "Seconds before a shell command is killed.",
    "terminal.max_timeout": "Ceiling the agent may request for one command.",
    "terminal.max_output_bytes": "Bytes captured from a command before truncation.",
    "terminal.persist_env": "Carry cd and exported variables between commands.",
    "terminal.env_passthrough": (
        "Extra environment names or globs the agent's shell, MCP servers and hooks may "
        "see beyond the base allowlist (PATH, HOME, locale, proxies, toolchain roots). "
        "Names that look like secrets never pass through a glob; list the exact name to "
        "allow one. Prefix with ! to remove a base name. `all` passes everything."
    ),
    "security.redact_tool_results": (
        "Replace credential-shaped values in tool output with a «redacted:…» marker "
        "before they are stored or shown to the model. Ramp's own configured keys are "
        "always masked. Off means the archive scanner is the only guard."
    ),
    "memory.budget": (
        "Characters of memory carried into every prompt. Past it the newest entries "
        "are cut and `waive memory list` reports what the model never sees."
    ),
    "memory.distill_on_end": (
        "Ask the mechanical model, as a session closes, for durable facts and skill "
        "proposals worth keeping; off because it costs one completion per session."
    ),
    "skills.auto_apply_proposals": (
        "Apply distilled skill proposals immediately instead of staging them for "
        "`waive skills review`."
    ),
    "telemetry.sinks": (
        "Where spans and events go: jsonl (a file under the Waive home), log (the log "
        "file, for logging.format: json), otlp (an OpenTelemetry collector; needs "
        "`pip install ramp[otel]`). Empty means measured and discarded. Every provider "
        "request, tool call and turn is a span; usage, compaction, permission and hook "
        "records are events. No arguments or text ever ride along."
    ),
    "telemetry.jsonl_path": "The jsonl sink's file; default ~/.ramp/telemetry.jsonl.",
    "telemetry.otlp_endpoint": "The OTLP/HTTP traces endpoint for the otlp sink.",
    "telemetry.otlp_headers": "Headers for the otlp sink (an auth token, typically).",
    "logging.format": "Log file format: text (default), or json for one redacted object per line.",
    "web.enabled": "Allow web_search and web_fetch to reach the network.",
    "web.url": (
        "Base URL of the Sorted search instance. Any Sorted deployment works; for "
        "another engine set web.enabled false and add a search MCP server."
        "From a project .ramp.yaml this needs `waive trust`."
    ),
    "web.timeout": "Seconds to wait for a web search or fetch.",
    "web.consent": (
        "Whether queries may go to the shipped default search service, a third party: "
        "unset asks on first use, allow or deny is the answer. A web.url of your own "
        "never asks."
    ),
    "skills.paths": "Extra directories to load skills from (e.g. ~/.claude/skills). From a project .ramp.yaml this needs `waive trust`.",
    "skills.index_budget": "Characters the skill index may take in the system prompt.",

    # tui
    "tui.theme": "Colour theme name; Waive follows the terminal palette by default.",
    "tui.show_tokens": "Show token counts in the status bar.",
    "tui.show_reasoning": "Name what the model is doing while it thinks.",
    "tui.suggest_next": "After each turn, suggest the next prompt as ghost text.",
    "tui.density": "Spacing: compact, normal, airy, or auto (follows terminal height).",
    # top level
    "profile": "Active profile. Profiles isolate sessions, memory, skills and cron jobs. From a project .ramp.yaml this needs `waive trust`.",
    "workdir": "Workspace root. Normally the directory Waive was started in.",
    "archive.enabled": "Mirror conversations into a git repo you own.",
    "archive.detail": "Simple keeps the conversation; advanced adds reasoning, tool calls and subagents.",
    "archive.path": "Where the archive repo lives. Created on `waive archive init`.",
    "archive.remote": "Git remote for the archive. Empty keeps it local. Never put a token here.",
    "archive.branch": "Branch the archive commits to.",
    "archive.push": "Push after committing. Off means the archive never leaves this machine.",
    "archive.auto": "Export when a session opens and closes, not only on `waive archive sync`.",
    "archive.interval_seconds": "How often a long-running session flushes to the archive. 0 disables.",
    "archive.scan_secrets": "Report credential-shaped strings before committing. It warns; it never blocks.",
    "archive.author": "Identity used for archive commits, as 'Name <email>'.",
}


@dataclass(slots=True)
class Setting:
    key: str
    value: Any
    default: Any
    description: str

    @property
    def is_default(self) -> bool:
        return self.value == self.default

    def render_value(self) -> str:
        """A value short enough for a table cell.

        Lists of objects (providers, hooks, rules) are summarised by their identifying
        field; dumping the raw dicts makes the table unreadable and tells you nothing
        `waive config` does not already show.
        """
        if isinstance(self.value, list):
            if not self.value:
                return "(none)"
            if isinstance(self.value[0], dict):
                labels = [
                    str(item.get("name") or item.get("action") or item.get("event") or "?")
                    for item in self.value
                ]
                return f"{len(self.value)}: {', '.join(labels)}"
            return ", ".join(str(v) for v in self.value)
        if self.value is None or self.value == "":
            return "(unset)"
        return str(self.value)


def explain(config: Config | None = None) -> list[Setting]:
    """Every setting with its value, its default, and what it does."""
    effective = _flatten((config or Config()).model_dump(mode="json"))
    defaults = _flatten(Config().model_dump(mode="json"))

    settings = []
    for key, description in DESCRIPTIONS.items():
        settings.append(
            Setting(
                key=key,
                value=effective.get(key),
                default=defaults.get(key),
                description=description,
            )
        )
    return settings


def undocumented(config: Config | None = None) -> list[str]:
    """Keys present in the schema with no description.

    Used by a test: a knob nobody can discover is a knob nobody uses, so adding one
    without documenting it should fail rather than pass quietly.
    """
    known = set(DESCRIPTIONS)
    present = set(_flatten((config or Config()).model_dump(mode="json")))
    return sorted(
        key
        for key in present - known
        # List entries flatten to indexed paths, and role-keyed mappings flatten to
        # per-role paths; in both cases the container is what carries the doc.
        if not any(
            key.startswith(f"{parent}.")
            for parent in (
                "providers", "hooks", "permission.rules",
                "model.roles", "model.role_effort",
            )
        )
    )


def _flatten(payload: dict[str, Any], prefix: str = "") -> dict[str, Any]:
    flat: dict[str, Any] = {}
    for key, value in payload.items():
        path = f"{prefix}.{key}" if prefix else key
        if isinstance(value, dict):
            flat.update(_flatten(value, path))
        else:
            flat[path] = value
    return flat
