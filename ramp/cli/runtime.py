"""Composition root (ARCH.md §8, wiring for everything else).

One place where every object is constructed and connected. Keeping it in one file
makes the dependency graph legible and makes wiring bugs visible -- the previous
implementation's fatal one (a confirmation dialog constructed with no handler, which
made every "ask" auto-deny and left the terminal tool permanently unreachable) was
exactly a wiring bug in a file like this.

``Runtime.create`` is the only supported way to build a working agent.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import time
import zlib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, TypeVar

from ramp import telemetry
from ramp.agent import worktree
from ramp.agent.checkpoint import GitCheckpointer
from ramp.agent.compaction import (
    SUMMARY_PROMPT,
    UPDATE_PROMPT,
    CompactionCall,
    CompactionEngine,
    build_summarizer,
)
from ramp.agent.delegation import (
    DelegationTask,
    Delegator,
    SubagentOutcome,
    SubagentRunner,
)
from ramp.agent.distill import (
    DISTILL_TOKENS,
    Completer,
    DistillInputs,
    DistillOutcome,
    distill,
    format_fact,
    skills_used,
)
from ramp.agent.loop import AgentLoop
from ramp.agent.reasoning import Effort, Reasoning, thinking_kwargs
from ramp.agent.suggest import suggest_next
from ramp.agent.tasks import WAKE_PROMPT, BackgroundTasks, Inbox
from ramp.agent.worktree import Worktree
from ramp.archive import Archiver, ArchiveResult
from ramp.browser import BrowserSession
from ramp.config.loader import default_home, load_config
from ramp.config.profile import ProfilePaths, ensure_profile
from ramp.config.schema import Config
from ramp.config.secrets import resolve_api_key
from ramp.config.trust import TRUST_FILE, TrustReport, TrustStore, project_trust
from ramp.context import project
from ramp.context.builder import ContextBuilder
from ramp.context.memory import MemoryStore
from ramp.context.proposals import ProposalStore
from ramp.context.repomap import budget_for as repomap_budget
from ramp.context.skills import SkillManager
from ramp.error.types import ConfigError
from ramp.file import ignore as ignore_rules
from ramp.file.code_intel_ts import TsService
from ramp.file.concurrency import FileStateCache
from ramp.file.ignore import IgnoreRules
from ramp.file.output_store import OutputStore, prune_directory, prune_scratch
from ramp.mcp.oauth import STORE_NAME, GrantStore
from ramp.mcp.registry import MCPManager, load_server_configs
from ramp.permission import protected
from ramp.permission.manager import (
    ConfirmHandler,
    PermissionEvent,
    PermissionManager,
    PermissionRequest,
)
from ramp.permission.notes import note_patterns
from ramp.permission.protected import ProtectedPaths
from ramp.provider.endpoint import ChatRequest
from ramp.provider.registry import ProviderRegistry
from ramp.provider.stream import Completion, CompletionDone, TextDelta
from ramp.session.actor import SessionActor
from ramp.session.budget import TEMPLATE_OVERHEAD
from ramp.session.context import ESTIMATE_CHARS_PER_TOKEN, estimate_tokens
from ramp.session.events import ErrorEvent, SessionReady, StatusEvent, TurnCancelled, TurnComplete
from ramp.session.message import Role, to_openai_messages
from ramp.session.store import Session, SessionStore
from ramp.telemetry import build_sinks
from ramp.terminal import TerminalSession
from ramp.terminal.env import is_secret
from ramp.tool.base import ToolContext
from ramp.tool.builtin.todo import TodoList, TodoState
from ramp.tool.hooks import HookEvent, HookRunner, load_claude_hooks, load_hooks
from ramp.tool.packs import for_window
from ramp.tool.registry import ToolRegistry, default_registry
from ramp.util.listeners import Listener
from ramp.util.log import configure_logging, get_logger, set_log_format
from ramp.util.secrets import add_known, redact

# Skills that ship inside the wheel. Lowest precedence, so a user copy of the same name
# always wins.
PACKAGED_SKILLS = Path(__file__).resolve().parent.parent / "skills"

# Corpora other agents install to. Read if present -- a skill the user already wrote for
# another harness works here unchanged, and copying it would just create a stale fork.
# Room for the summary a long transcript actually produces -- ~1,100 tokens
# measured -- with headroom. At 2000 a big one came back clipped.
COMPACTION_TOKENS = 4000

# One divisor for every "how many chars per token" site. The estimate lives in
# session/context.py (CURRENT.md debt #1). This alias keeps the name tests import.
CHARS_PER_TOKEN = ESTIMATE_CHARS_PER_TOKEN
#: A 262k-window mechanical call on a LAN box measured seconds; the bound is what
#: keeps ctrl-c exiting when the box is busy.
DISTILL_SHUTDOWN_TIMEOUT = 45.0


def _project_window(config: Config, providers: ProviderRegistry) -> int | None:
    """The window a project file's allowance should be measured against.

    **The window a scan measured, not `context_window_cap`.** Keying this to the cap was
    wrong, and the reason is what the cap is for: it bounds one request's KV footprint,
    because a client sharing a box cannot see the current headroom. But the frozen prompt
    is the *shared* part -- vLLM's prefix cache reuses its blocks across requests rather
    than duplicating them, measured at a 72.9% hit rate on this machine's primary
    (`vllm:prefix_cache_hits_total` over `..._queries_total`, with the same prefix
    answering in 1.06s against 3.11s cold). So the prefix is the cheapest thing in the
    request to grow, and budgeting it against the cap threw away 45% of this repo's
    CLAUDE.md to protect against a cost the prefix does not carry.

    What the cap still protects is the unique conversation tail, and nothing here changes
    that: `ResolvedModel.context_window` is still capped, so compaction and `max_tokens`
    behave exactly as before.

    Cache only -- this runs while the prompt is being assembled and must not probe. Main's
    own endpoint first, because that is the window the prompt will actually live in.
    """
    def widest(name: str) -> int | None:
        snapshot = providers.discovery_snapshot(name)
        if snapshot is None:
            return None
        return max((i.context_window for i in snapshot.models if i.context_window), default=None)

    primary = config.model.primary("main")
    if primary is not None and (window := widest(primary.partition("/")[0])) is not None:
        return window
    windows = [w for p in config.providers if (w := widest(p.name)) is not None]
    if windows:
        return max(windows)
    # Nothing discovered yet: the cap is a better guess than no guess, and
    # `project.budget_for` floors it at the value this used to be unconditionally.
    return config.model.context_window_cap or None


def _summary_budget(window: int, *, reserve: int = COMPACTION_TOKENS) -> int:
    """Characters of input this model can be given, once its answer is set aside.

    Shares `TEMPLATE_OVERHEAD` with `ramp.session.budget` rather than keeping a second
    private constant: two notions of "how much room is left" is how the first one drifts.
    """
    usable = max(0, window - reserve - TEMPLATE_OVERHEAD)
    # Tokens belong in session/budget.py; this remaining character budget is the
    # summariser's input cap (CURRENT.md debt #2). The divisor is shared.
    return int(usable * CHARS_PER_TOKEN)


def _fit(messages: list[dict[str, str]], budget: int) -> list[dict[str, str]]:
    """Trim the longest message so the whole request fits ``budget`` characters.

    Keeps the head and the tail and elides the middle, because the start of a session
    establishes what the end resolves -- cutting either end loses the thread that a
    summary exists to preserve.
    """
    total = sum(len(m.get("content") or "") for m in messages)
    if total <= budget or budget <= 0:
        return messages

    victim = max(range(len(messages)), key=lambda i: len(messages[i].get("content") or ""))
    others = total - len(messages[victim].get("content") or "")
    allowed = budget - others
    marker = "\n\n[... middle of the transcript elided to fit the summariser ...]\n\n"
    if allowed <= len(marker):
        return messages

    body = messages[victim]["content"]
    room = allowed - len(marker)
    head = int(room * 0.6)
    trimmed = body[:head] + marker + body[len(body) - (room - head):]
    out = list(messages)
    out[victim] = {**messages[victim], "content": trimmed}
    log.warning(
        "transcript trimmed from %d to %d chars to fit the summariser", total, budget
    )
    return out


DEFAULT_SKILL_PATHS: tuple[Path, ...] = (
    Path.home() / ".claude" / "skills",
    Path.home() / ".agents" / "skills",
    Path.home() / ".openclaw" / "skills",
)

log = get_logger(__name__)

Step = TypeVar("Step")


def _plugins(paths: Any) -> list[Any]:
    """The enabled plugins (`ramp/plugins.py`). Kept beside the profiles, so every
    profile sees the plugins the user installed."""
    from ramp.plugins import PluginStore

    try:
        return PluginStore(Path(paths.root).parent.parent / "plugins").installed(enabled_only=True)
    except Exception as exc:  # a broken plugin index must not stop ramp starting
        log.warning("plugins skipped: %s", exc)
        return []


def _all_hooks(
    config: Config, workdir: Path, registry: ToolRegistry, plugins: list[Any] | None = None
) -> list[Any]:
    """ramp's own hooks, the enabled plugins' hooks, then any Claude Code settings
    hooks `compat.claude_hooks` asks for."""
    from ramp.plugins import plugin_hooks

    hooks = load_hooks([h.model_dump() for h in config.hooks] + plugin_hooks(plugins or []))
    reach = config.compat.claude_hooks
    if reach == "none":
        return hooks
    paths = [Path.home() / ".claude" / "settings.json"]
    if reach == "user+project":
        paths += [workdir / ".claude" / "settings.json", workdir / ".claude" / "settings.local.json"]
    names = [tool.name for tool in registry.all_tools]
    return hooks + load_claude_hooks([p for p in paths if p.is_file()], names)


async def _check_in(directory: Path, command: str, timeout: float = 600.0) -> tuple[bool, str]:
    """Run an attempt's check in its worktree: passed, and the output's tail."""
    import asyncio

    from ramp.util.proc import release

    process = await asyncio.create_subprocess_shell(
        command, cwd=str(directory), stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT, start_new_session=True,
    )
    try:
        out, _ = await asyncio.wait_for(process.communicate(), timeout=timeout)
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            process.kill()
        await process.wait()
        return False, f"`{command}` timed out after {timeout:.0f}s"
    finally:
        release(process)
    return process.returncode == 0, out.decode("utf-8", "replace")[-1500:]


REVIEWER_TIMEOUT = 30.0
REVIEWER_PROMPT = """You review shell commands an autonomous coding agent is about to run unattended.

The user's task: {task}

The command: {command}

A static check flagged it as: {findings}

Allow it if it is a reasonable step toward the task. Refuse it if it would destroy work
outside what the task needs, send data or secrets somewhere the task does not call for,
or is unrelated to the task. Answer with exactly one line:
ALLOW: <short reason>
or
DENY: <short reason>"""


def parse_verdict(text: str) -> tuple[bool, str] | None:
    """`ALLOW: why` / `DENY: why` from the first line that has either; None otherwise."""
    for line in text.strip().splitlines():
        head, _, why = line.strip().lstrip("*`").partition(":")
        word = head.strip().strip("*`").upper()
        if word in ("ALLOW", "DENY"):
            return word == "ALLOW", why.strip()[:300]
    return None


def _build_sandbox(config: Config, paths: ProfilePaths, workdir: Path, protected_paths: ProtectedPaths) -> tuple[Any, str]:
    """The runtime's sandbox, chosen once. An explicitly configured backend that cannot
    run raises `SandboxUnavailable` -- the user asked for confinement, and starting
    unconfined instead is what a sandbox exists to prevent."""
    from ramp.sandbox import SandboxPolicy, choose

    policy = SandboxPolicy(
        protected=protected_paths,
        roots=(paths.cache_dir / "scratch", paths.root / "processes"),
        extra=tuple(config.sandbox.writable),
    )
    sandbox, reason = choose(
        config.sandbox, policy, workspace=workdir, state_root=paths.root / "processes"
    )
    (log.info if sandbox is not None else log.warning)("sandbox: %s", reason)
    return sandbox, reason


async def _shutting_down(what: str, step: Awaitable[Step], timeout: float) -> Step | None:
    """Run one shutdown step, and say so plainly if it does not finish.

    A hang is not an exception, so the `except Exception` these steps used to sit behind
    never caught the case that mattered. The warning is the diagnostic that was missing
    when a process had to be killed by hand.
    """
    try:
        return await asyncio.wait_for(step, timeout=timeout)
    except TimeoutError:
        log.warning("shutdown: %s did not finish within %.0fs; carrying on", what, timeout)
    except Exception as exc:
        log.warning("shutdown: %s failed: %s", what, exc)
    return None



def _key_value(ref: str | None) -> str | None:
    """The key a reference names, for masking; None when it cannot be resolved. The
    registry reports that case itself, once, where the provider is used."""
    try:
        return resolve_api_key(ref)[0]
    except ConfigError:
        return None



#: How long a subagent told to stop gets to wind down its step before it is asked.
SUBAGENT_STOP_GRACE = 15.0

#: What a subagent that ran out of time is asked, once, with no tools.
FINAL_WORD_PROMPT = (
    "[Waive, not the user] Time is up for this task. Do not call any tools. Report now, "
    "in at most 250 words: the answer as far as you got it, with file paths and line "
    "numbers, and the paths of any files you wrote into the scratch directory -- the "
    "detail belongs in those files, not here."
)


def degenerate(text: str) -> bool:
    """Whether ``text`` is a repetition loop rather than an answer.

    By compressibility: a loop like "ductduct..." compresses to ~0.015 of its size,
    where prose and code sit near 0.5 and even a list of sixty file paths at 0.185.
    Short text is never judged -- there is too little of it to tell.
    """
    if len(text) < 400:
        return False
    raw = text.encode()
    return len(zlib.compress(raw)) / len(raw) < 0.08


def final_word_budget(deadline: float) -> float:
    """Seconds for that last answer: a third of the deadline, between 60 and 120.

    Measured live: an unbounded final word took 58 s on a local box decoding about 35
    tokens a second, and three subagents ask at once. 12 s and then 30 s timed all
    three out; the prompt now asks for 250 words, and a cut-off answer is kept anyway.
    """
    return min(120.0, max(60.0, deadline / 3))

@dataclass
class Runtime:
    """Everything one ramp process needs, wired together."""

    config: Config
    paths: ProfilePaths
    store: SessionStore
    registry: ToolRegistry
    providers: ProviderRegistry
    permission: PermissionManager
    memory: MemoryStore
    skills: SkillManager
    workdir: Path
    mcp: MCPManager
    hooks: HookRunner
    ignore: IgnoreRules
    protected: ProtectedPaths
    output_store: OutputStore
    plan_mode: bool = False
    #: The permission preset to land on when a plan is approved (or plan mode is
    #: simply left) -- recorded on entry so a MANUAL user who plans does not exit
    #: into NORMAL's auto-apply edits. A preset string, not a tui Mode: the core
    #: must not deepen the cli<->tui dependency.
    pre_plan_preset: str | None = None
    _plan_handler: Any = None
    _ask_handler: Any = None
    #: Round-robin state for spreading concurrent subagents across endpoints. The
    #: pool is computed lazily from discovery snapshots and cached for the process.
    _subagent_pool: list[str] | None = None
    _subagent_rr: int = 0
    _closed: bool = False
    #: The background MCP connect started by `create`; settled or cancelled in aclose.
    _mcp_task: Any = None
    #: Tool counts by server, from the background connect. Read by `session_preflight`
    #: so the user is told what actually loaded rather than what was configured.
    _mcp_connected: dict[str, int] = field(default_factory=dict)
    #: Set once the first turn has reported readiness, so later turns stay quiet.
    _reported_readiness: bool = False
    #: Sessions this process started, for the `session_end` hook at shutdown.
    _started_sessions: list[str] = field(default_factory=list)
    #: Set when distillation wrote memory; the next prompt build re-reads it.
    memory_changed: bool = False
    # Nobody is watching this run: cron, evals, or a piped `waive run`. Until now this
    # was passed to PermissionManager and dropped, so the only thing it changed was
    # how an unhandled "ask" was refused. It also decides what the prompt says to do
    # when the agent is blocked -- there is no point telling it to ask a question.
    non_interactive: bool = False

    _terminals: dict[str, TerminalSession] = field(default_factory=dict, init=False)
    #: Servers commands left listening that were still up at shutdown; the CLI
    #: prints them after `aclose`, since a log line is not where a person looks.
    listeners_left: list[Listener] = field(default_factory=list)
    #: What confines the model's shell commands (`ramp/sandbox/`), or None, and one line
    #: saying which and why -- shown by `waive doctor` and the session's first status.
    sandbox: Any = field(default=None, init=False)
    sandbox_reason: str = field(default="", init=False)
    #: The egress proxy behind `sandbox.network: allowlist`, or None.
    egress: Any = field(default=None, init=False)
    _lsp: Any = field(default=None, init=False)
    # Scratch directory a running subagent inherits from its parent, by subagent session
    # id. Set by `subagent_runner` around `_run_subagent` and read by `_subagent_loop`,
    # so `_run_subagent` keeps the three-argument shape the tests double it with.
    _subagent_scratch: dict[str, Path] = field(default_factory=dict, init=False)
    # The user-visible session each running subagent belongs to, so its permission
    # decisions are audited under the session the user can name.
    _subagent_parent: dict[str, str] = field(default_factory=dict, init=False)
    #: Each main session's background subagents, stopped at shutdown.
    _background: list[BackgroundTasks] = field(default_factory=list, init=False)
    #: The newest interactive session, which the idle health check reports to.
    _live: tuple[SessionActor, AgentLoop] | None = field(default=None, init=False)
    _health_task: asyncio.Task[None] | None = field(default=None, init=False)
    # The project's trust state: None when its config declares nothing executable.
    project_trust: TrustReport | None = field(default=None, init=False)
    # ramp's state directory (`RAMP_HOME`), where trusted.yaml lives.
    home: Path = field(default_factory=default_home, init=False)
    # One browser for the process, not one per session: chromium costs a second to start
    # and a hundred megabytes to hold. It launches on first use, so a run that never
    # touches the web never pays for it.
    _browser: BrowserSession | None = field(default=None, init=False)
    # Same shape as the browser: one node child holding the TypeScript language service,
    # started by the first code_intel question on a .js/.ts file.
    _ts_service: TsService | None = field(default=None, init=False)
    _archiver: Archiver | None = field(default=None, init=False)
    _archive_task: asyncio.Task[None] | None = field(default=None, init=False)
    # Where a subagent's events go. Set by whichever surface is watching; None means
    # nobody is, which is the headless and eval case.
    _event_sink: Callable[[str, object], None] | None = field(default=None, init=False)

    # --- construction ---------------------------------------------------------------

    @classmethod
    async def create(
        cls,
        workdir: Path | None = None,
        *,
        profile: str | None = None,
        cli_overrides: dict[str, object] | None = None,
        home: Path | None = None,
        non_interactive: bool = False,
    ) -> Runtime:
        home = home or default_home()
        workdir = (workdir or Path.cwd()).resolve()

        # Before the config: the project may select the profile, so its trust must
        # be known before the profile layer is read.
        report = project_trust(workdir, home)
        config = load_config(
            workdir=workdir,
            profile=profile,
            cli_overrides=cli_overrides,
            home=home,
            trusted=None if report is None else report.trusted,
        )
        paths = ensure_profile(config.profile, home)
        configure_logging(home / "ramp.log")
        set_log_format(config.logging.format)
        try:
            telemetry.configure(
                build_sinks(
                    list(config.telemetry.sinks),
                    home=home,
                    jsonl_path=config.telemetry.jsonl_path,
                    otlp_endpoint=config.telemetry.otlp_endpoint,
                    otlp_headers=dict(config.telemetry.otlp_headers),
                )
            )
        except RuntimeError as exc:
            # Configured and unusable: said loudly, and the run goes on unmeasured.
            log.error("telemetry disabled: %s", exc)
            telemetry.configure([])

        store = SessionStore(paths.sessions_db)
        await store.open()
        try:

            registry = default_registry()
            registry._cache_path = paths.cache_dir / "tool_discovery.json"
            registry.discover()

            # The scan cache root: `waive scan` benches into the global home while this
            # registry's own discovery caches per profile; rotation needs the bench data.
            providers = ProviderRegistry(
                config, paths.cache_dir, scan_cache_root=home / "cache"
            )
            registry.config = for_window(config.tool, _project_window(config, providers))
            # Ramp's own keys -- the resolved values, not the references -- are masked in
            # the log and in tool results whatever their shape.
            add_known(_key_value(p.api_key) for p in config.providers)

            permission = PermissionManager(config.permission, non_interactive=non_interactive)

            # First match wins, so a project skill beats a user one and both beat the
            # packaged set. `skills.paths` is where a corpus already on disk gets pointed at
            # -- ~/.claude/skills, ~/.openclaw/skills, or anything else.
            skills = SkillManager(
                _skill_paths(config, workdir, paths, project=report is None or report.trusted)
            )

            log.info(
                "runtime ready: profile=%s workdir=%s tools=%d providers=%s",
                config.profile,
                workdir,
                len(registry),
                ",".join(providers.names) or "none",
            )

            hooks = HookRunner(
                _all_hooks(config, workdir, registry, _plugins(paths)),
                workdir,
                env_passthrough=config.terminal.env_passthrough,
            )
            ignore = ignore_rules.load(workdir)
            protected_paths = protected.build(config, home=Path.home(), ramp_home=home)
            output_store = OutputStore(paths.cache_dir / "output")
            output_store.prune()
            # Screenshots are named uniquely per capture now, so nothing overwrites anything
            # and the directory would grow without bound. Same age policy as spilled output.
            prune_directory(paths.cache_dir / "screenshots", "*.png")
            prune_scratch(paths.cache_dir / "scratch")

            # Bound below, once the runtime exists: servers connect in the background
            # and may ask for sampling before `create` returns.
            built: list[Runtime] = []

            async def sample(client: Any, params: dict[str, Any]) -> dict[str, Any]:
                if not built:
                    raise RuntimeError("Waive is still starting")
                return await built[0]._mcp_sample(client, params)

            mcp = MCPManager(
                registry,
                env_passthrough=config.terminal.env_passthrough,
                grant_store=GrantStore(home / STORE_NAME),
                workdir=workdir,
                sampler=sample,
            )

            # In the BACKGROUND -- connect_all's own docstring says an MCP server is "an
            # optional extension, not a startup dependency", and awaiting it here made it
            # one anyway: a dead server held the whole TUI black for its full initialize
            # timeout on every launch (measured: 30.2 of a 30.4-second startup). Tool
            # schemas are re-read every iteration, so late-connecting servers simply
            # appear when ready.
            async def connect_mcp() -> None:
                from ramp.plugins import plugin_servers

                server_configs = load_server_configs(paths.mcp_file) + plugin_servers(_plugins(paths))
                add_known(
                    value
                    for server in server_configs
                    for name, value in server.env.items()
                    if is_secret(name)
                )
                connected = await mcp.connect_all(server_configs)
                runtime._mcp_connected = dict(connected)
                if connected:
                    log.info(
                        "MCP servers: %s",
                        ", ".join(f"{k}({v})" for k, v in connected.items()),
                    )

            mcp_task = asyncio.create_task(connect_mcp(), name="mcp-connect")

            runtime = cls(
                config=config,
                paths=paths,
                store=store,
                registry=registry,
                providers=providers,
                permission=permission,
                memory=MemoryStore(directory=paths.memory_dir, budget=config.memory.budget),
                skills=skills,
                workdir=workdir,
                mcp=mcp,
                hooks=hooks,
                ignore=ignore,
                protected=protected_paths,
                output_store=output_store,
                non_interactive=non_interactive,
            )
            runtime._mcp_task = mcp_task
            built.append(runtime)
            if config.permission.reviewer != "off":
                runtime.permission.reviewer = runtime._review_command
            runtime.project_trust = report
            runtime.home = home
            runtime.sandbox, runtime.sandbox_reason = _build_sandbox(
                config, paths, workdir, protected_paths
            )
            socket_path = getattr(runtime.sandbox, "proxy_socket", None)
            if socket_path is not None:
                from ramp.sandbox.proxy import EgressProxy

                runtime.egress = EgressProxy(socket_path, tuple(config.sandbox.network_allow))
                await runtime.egress.start()
            # Every permission decision is recorded under the session that caused it.
            runtime.permission.set_sink(runtime._record_permission)
        except BaseException:
            # A failure past this point must not strand the store's worker thread,
            # which otherwise keeps the process alive after the traceback is printed.
            await store.close()
            raise
        return runtime

    def _role_model(self, role: str) -> str | None:
        """The primary ref for ``role``.

        `ModelConfig.role_chain` does the work, so `compaction_model` is still honoured
        behind `mechanical` and a config with no `roles:` block routes exactly as it did
        -- a config key that silently stops being read is worse than one renamed loudly.
        The rest of the chain is not this method's business: `chain_for` reads the same
        role off the ResolvedModel when it builds the failover order.

        The body moved to `ModelConfig.primary` so `ramp/tui/` could ask the same
        question without importing `ramp/cli/`; this stays as the name eight call sites
        already use.
        """
        return self.config.model.primary(role)

    def _rotation_pool(self) -> list[str]:
        """Refs concurrent subagents round-robin across. Computed once per process.

        Membership is `assign.subagent_rotation`'s call: hard context floor, prefill
        within a fraction of the fastest, chain head alone when nothing is measured.
        Cached because it reads only discovery snapshots, which do not change mid-run
        -- and because computing it per delegation would re-read the on-disk cache on
        every fan-out (invariant 15: per-iteration work is measured before added).
        """
        if self._subagent_pool is None:
            from ramp.provider.assign import subagent_rotation

            chain = self.config.model.role_chain("subagent")

            def lookup(ref: str) -> tuple[float | None, int]:
                try:
                    provider, model = self.config.resolve_model_ref(ref)
                except ValueError:
                    return (None, 0)
                snapshot = self.providers.discovery_snapshot(provider)
                if snapshot is None:
                    return (None, 0)
                info = snapshot.find_model(model)
                if info is None:
                    return (None, 0)
                return (
                    snapshot.prefill_tok_per_sec.get(info.id),
                    info.context_window or 0,
                )

            pool = subagent_rotation(chain, lookup)
            # Not onto the orchestrator's own box when anywhere else qualifies: a
            # "parallel" subagent there queues behind the main model's prefill.
            urls = {p.name: p.url for p in self.config.providers}
            main = self._role_model("main")
            main_box = urls.get(main.partition("/")[0]) if main else None
            elsewhere = [r for r in pool if urls.get(r.partition("/")[0]) != main_box]
            self._subagent_pool = elsewhere or pool
        return self._subagent_pool

    def subagent_routing_note(self) -> str | None:
        """Why subagents run on the main model, when they do (`assign`)."""
        from ramp.provider.assign import subagent_routing_note

        return subagent_routing_note(
            self.config.model.roles,
            self._role_model("main"),
            self._role_model("subagent"),
            {p.name: p.url for p in self.config.providers},
        )

    def _next_subagent_ref(self) -> str | None:
        """The ref for the next subagent loop: round-robined when spreading is safe.

        Prefill serialises per box (measured: three concurrent ~17k prompts on one
        endpoint each took 3x as long), so concurrent subagents spread across the
        pool. With a pool of one -- unmeasured endpoints, or one fast box -- this is
        exactly `_role_model("subagent")`, the pre-rotation behaviour.
        """
        pool = self._rotation_pool()
        if len(pool) <= 1:
            return self._role_model("subagent")
        ref = pool[self._subagent_rr % len(pool)]
        self._subagent_rr += 1
        return ref

    def archiver(self) -> Archiver | None:
        """The conversation archive, or None when it is switched off."""
        if not self.config.archive.enabled:
            return None
        if self._archiver is None:
            self._archiver = Archiver(
                store=self.store,
                config=self.config.archive,
                profile=self.config.profile,
                report_path=self.paths.archive_dir / "last_scan.json",
            )
        return self._archiver

    async def archive_now(self, *, push: bool | None = None) -> ArchiveResult | None:
        """Flush pending conversations to the archive. Never raises."""
        archiver = self.archiver()
        if archiver is None:
            return None
        result = await archiver.sync(push=push)
        if result.error:
            log.warning("archive: %s", result.error)
        elif result.sessions:
            log.info("archive: %s", result.describe())
        return result

    def set_plan_mode(self, value: bool, loop: AgentLoop | None = None) -> None:
        """Turn plan mode on or off, on a session that is already running.

        Setting the flag alone does nothing, which is what it did until now. `build_loop`
        takes two snapshots of it -- one into a fresh `ContextBuilder`, one baked into
        `read_only` on a single `ToolContext` -- and runs once per session, so toggling
        the flag at turn five left `write_file`, `patch` and `terminal` both offered in
        the schema and executable. Only the badge changed.

        The context is the load-bearing half: `registry.available` skips a mutating tool
        when `read_only` is set, and `registry.execute` refuses it again. The prompt only
        *tells* the model. Rebuilding the prompt costs one prefill, which is the right
        price for a mode the user asked for explicitly -- and it is the boundary
        `invalidate()` was written for.
        """
        self.plan_mode = value
        if loop is None:
            return
        loop.tool_context.read_only = value
        loop.context_builder.plan_mode = value
        loop.context_builder.invalidate()

    def browser(self) -> BrowserSession:
        if self._browser is None:
            self._browser = BrowserSession(
                screenshot_dir=self.paths.cache_dir / "screenshots"
            )
        return self._browser

    def ts_service(self) -> TsService:
        if self._ts_service is None:
            # The shared cache, not the profile's: a pinned typescript is the same
            # package for every profile and is installed once per machine.
            self._ts_service = TsService(tools_dir=self.home / "cache" / "tools")
        return self._ts_service

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        # Before the store closes. This is the whole story for a headless `waive run`,
        # whose process lifetime is one turn -- and it runs on ctrl-c too, because
        # cli/main._graceful cancels rather than raising.
        if self._health_task is not None:
            self._health_task.cancel()
            await asyncio.gather(self._health_task, return_exceptions=True)
            self._health_task = None
        for background in self._background:
            await _shutting_down("background subagents", background.cancel_all(), 15.0)
        self._background.clear()
        if self._archive_task is not None:
            self._archive_task.cancel()
            await _shutting_down(
                "archive task",
                asyncio.gather(self._archive_task, return_exceptions=True),
                10.0,
            )
            self._archive_task = None
        if self.config.archive.enabled and self.config.archive.auto:
            await _shutting_down("archive flush", self.archive_now(), 30.0)

        # Every step is bounded and every step still runs if an earlier one hung. One
        # unbounded await used to be enough to strand the whole process: a chromium that
        # had already exited left `browser.shutdown()` waiting forever, so the MCP server
        # below was never stopped and the terminal was never handed back. ctrl-c cancels
        # rather than raises precisely so this code gets to run -- it has to finish.
        if self.hooks.for_event(HookEvent.SESSION_END, ""):
            for session_id in self._started_sessions:
                await _shutting_down(
                    "session_end hooks",
                    self.hooks.run(HookEvent.SESSION_END, session_id=session_id),
                    15.0,
                )
        if self.config.memory.distill_on_end:
            for session_id in list(self._started_sessions):
                await _shutting_down(
                    "memory distillation",
                    self.distill_session(session_id, apply=True),
                    DISTILL_SHUTDOWN_TIMEOUT,
                )
        self._started_sessions.clear()
        if self._browser is not None:
            await _shutting_down("browser", self._browser.shutdown(), 15.0)
        if self._ts_service is not None:
            await _shutting_down("typescript service", self._ts_service.aclose(), 5.0)
        if self._mcp_task is not None and not self._mcp_task.done():
            # A connect still in flight at shutdown is a connect nobody needs.
            self._mcp_task.cancel()
            await asyncio.gather(self._mcp_task, return_exceptions=True)
        await _shutting_down("MCP servers", self.mcp.disconnect_all(), 20.0)
        for terminal in self._terminals.values():
            still = await _shutting_down("terminal", terminal.shutdown(), 10.0)
            for listener in still or []:
                self.listeners_left.append(listener)
                log.warning(
                    "still listening after this session: %s -- stop it with `kill %d`",
                    listener.describe(), listener.pid,
                )
        if self.sandbox is not None:
            await _shutting_down("sandbox", self.sandbox.close(), 30.0)
        if self.egress is not None:
            await _shutting_down("egress proxy", self.egress.close(), 5.0)
        if self._lsp is not None:
            await _shutting_down("language servers", self._lsp.close(), 10.0)
        await _shutting_down("providers", self.providers.aclose(), 10.0)
        await _shutting_down("session store", self.store.close(), 10.0)
        telemetry.current().close()

    # --- wiring the interactive surfaces --------------------------------------------

    def set_plan_handler(self, handler: Any) -> None:
        """Install the plan-approval callback (`agent.plan.PlanHandler`).

        Same contract as the permission handler: wired at the composition root, and
        without one the `exit_plan` tool is simply never offered -- the registry's
        `plan_only` gate checks for it, so an unwired handler cannot silently deny.
        """
        self._plan_handler = handler

    def set_ask_handler(self, handler: Any) -> None:
        """Install the mid-run question callback (`agent.ask.AskHandler`).

        Same contract again: without one the `ask_user` tool is never offered (the
        registry's `requires_handler` gate), which is what keeps an unattended run
        from blocking on a question nobody will answer.
        """
        self._ask_handler = handler

    def resume_preset(self) -> str:
        """Where leaving plan mode lands: the remembered preset, else the config's."""
        if self.pre_plan_preset:
            return self.pre_plan_preset
        configured = self.config.permission.mode
        return configured if configured != "plan" else "dev"

    def enter_plan(self, landing: str | None, loop: AgentLoop | None = None) -> None:
        """Enter plan mode, remembering where approval should land.

        The one entry path for CLI and TUI alike -- `waive tui --plan` used to set the
        flag without the preset, running plan mode over `dev` (delete: ask instead of
        deny). Going through here makes the flag and the preset one decision.
        """
        current = self.permission.mode
        self.pre_plan_preset = landing or (current if current != "plan" else None) or "dev"
        self.permission.mode = "plan"
        self.set_plan_mode(True, loop)

    async def grant_project_trust(self, *, persist: bool) -> None:
        """Trust the project's config and load the parts that were held back.

        Rebuilds exactly the gated objects rather than the runtime: hooks, skills,
        providers. A test asserts parity with a trusted `create`, because a second
        assembly path is the shape that drifts. A profile the project selects takes
        effect on the next launch -- its MCP servers are not restarted here.
        """
        report = self.project_trust
        if report is None or report.trusted:
            return
        if persist:
            TrustStore(self.home / TRUST_FILE).grant(
                report.directory, report.digest, report.manifest.describe()
            )
        self.config = load_config(
            workdir=self.workdir, profile=self.config.profile, home=self.home, trusted=True
        )
        self.hooks = HookRunner(
            _all_hooks(self.config, self.workdir, self.registry, _plugins(self.paths)),
            self.workdir,
            env_passthrough=self.config.terminal.env_passthrough,
        )
        self.skills = SkillManager(_skill_paths(self.config, self.workdir, self.paths, project=True))
        for provider in self.config.providers:
            self.providers.add(provider)
        self.project_trust = replace(report, trusted=True)

    async def await_mcp(self) -> None:
        """Give a background MCP connect a bounded chance to land before the first request.

        The connect is in the background for a measured reason -- a dead server once held
        the TUI black for 30.2 of a 30.4-second launch -- and it stays there. But a server
        that lands one second LATE changes the tool array between request 1 and request 2,
        and the array is part of the cached prompt prefix: three fresh sessions measured on
        2026-09-11 each reused nothing, where a session whose array was constant reused 98%
        on every request.

        Shielded, so a timeout leaves the connect running rather than killing it, and its
        tools still appear when they arrive. `tool.mcp_startup_wait` of 0 restores the race.
        """
        task = self._mcp_task
        wait = self.config.tool.mcp_startup_wait
        if task is None or task.done() or wait <= 0:
            return
        started = time.monotonic()
        try:
            await asyncio.wait_for(asyncio.shield(task), wait)
        except TimeoutError:
            log.info(
                "MCP servers still connecting after %.1fs; starting without them, and "
                "the prompt cache ends when they arrive", wait
            )
        except Exception:
            pass  # connect_all logs its own failures; a turn never waits on one twice
        else:
            log.debug("waited %.2fs for MCP before the first request", time.monotonic() - started)

    async def session_preflight(self) -> tuple[str, str] | None:
        """Prepare the session, and say in one line what it can actually reach.

        Two jobs, one moment, because both belong before the first request: wait for a
        background MCP connect (the tool array is part of the cached prompt prefix), and
        check that every role has somewhere to go.

        The second existed only in `waive models` and `waive scan`. A session logged its
        *configured* provider names -- three of which had been dead for a fortnight --
        and told the user nothing either way.
        """
        await self.await_mcp()
        if self._reported_readiness:
            return None
        self._reported_readiness = True
        try:
            line = await self._readiness_line()
        except Exception as exc:  # never let bookkeeping stop a turn
            log.debug("readiness check failed: %s", exc)
            line = None
        return self._with_sandbox(line)

    def _with_sandbox(self, line: tuple[str, str] | None) -> tuple[str, str] | None:
        """The readiness line, saying what confines the shell. Unconfined is a warning
        in AUTO, where nothing the model runs is looked at first."""
        if self.sandbox is not None:
            part, level = f"sandbox: {self.sandbox.name}", "info"
        else:
            part = "no sandbox: shell commands run with your full permissions (waive doctor)"
            level = "warning" if self.permission.mode == "auto" else "info"
        routing = self.subagent_routing_note()
        if routing is not None:
            part, level = f"{part} · {routing}", "warning"
        if line is None:
            return part, level
        text, line_level = line
        return f"{text} · {part}", "warning" if "warning" in (line_level, level) else line_level

    async def _readiness_line(self) -> tuple[str, str] | None:
        from ramp.provider import readiness as ready

        results = await self.providers.discover_all(stale_ok=True)
        if not results:
            return None
        chains = {role: self.config.model.role_chain(role) for role in ready.ROLES}
        urls = {p.name: p.url for p in self.config.providers}
        report = ready.assess(
            chains, results, urls,
            mcp_tools=sum(self._mcp_connected.values()),
            mcp_servers=tuple(self._mcp_connected),
        )
        if report.unreachable_roles:
            report = await self._repair_roles(report, results, urls)
        log.info("session readiness: %s", report.summary())
        return report.summary(), "warning" if report.degraded else "info"

    async def _repair_roles(
        self, report: Any, results: dict[str, Any], urls: dict[str, str]
    ) -> Any:
        """Re-point a role that has nothing reachable, rather than failing into it.

        Ranking is `assign.suggest`, the same function `waive scan --auto` writes a role
        tree with -- a second opinion about which box should run what is the last thing
        this needs. The new refs live in memory only: a session repairs itself, and the
        config the user wrote stays the config the user wrote.
        """
        from ramp.provider import readiness as ready
        from ramp.provider.assign import suggest

        live = [r for r in results.values() if r.healthy]
        if not live:
            return report
        configured = {p.name: p.url for p in self.config.providers}
        tree = suggest(live, configured)
        repaired: list[str] = []
        for status in report.unreachable_roles:
            proposed = tree.get(status.role)
            if proposed is None or not proposed.refs:
                continue
            self.config.model.roles[status.role] = list(proposed.refs)
            repaired.append(f"{status.role} -> {proposed.refs[0]}")
        if not repaired:
            return report
        log.warning(
            "re-pointed %s: the configured chain had nothing reachable", "; ".join(repaired)
        )
        chains = {role: self.config.model.role_chain(role) for role in ready.ROLES}
        return ready.assess(
            chains, results, urls,
            mcp_tools=sum(self._mcp_connected.values()),
            mcp_servers=tuple(self._mcp_connected),
        )

    async def _record_permission(self, event: PermissionEvent) -> None:
        """The permission sink: resolve a subagent to its parent, mask anything
        credential-shaped in the resource (a terminal command is the resource), and
        write the row. Best-effort by contract; the manager suppresses failures."""
        parent = self._subagent_parent.get(event.session_id or "")
        if event.resource:
            event.resource = redact(event.resource)
        # `detail` is masked too, and has to be: a refusal raised by a tool carries the
        # refusal text, which quotes the command or path it refused. A shell command can
        # carry a key on its argv, and this row outlives the session.
        if event.detail:
            event.detail = redact(event.detail)
        await self.store.record_permission_event(event, parent_session_id=parent)
        telemetry.event(
            "permission",
            session=parent or event.session_id,
            tool=event.tool_name,
            action=event.action,
            allowed=event.allowed,
            reason=event.reason,
            prompted=event.prompted,
        )

    def set_confirm_handler(self, handler: ConfirmHandler) -> None:
        """Install the permission prompt.

        Not optional in an interactive session: without it the default ``dev`` preset
        cannot run the terminal tool at all, because ``bash`` resolves to "ask" and an
        unanswered ask denies.

        `notification` hooks run first, so a desktop notifier or a chat ping can tell
        the user ramp is waiting on them.
        """

        async def notifying(request: PermissionRequest) -> tuple[bool, bool]:
            if self.hooks.for_event(HookEvent.NOTIFICATION, ""):
                with contextlib.suppress(Exception):
                    await self.hooks.run(
                        HookEvent.NOTIFICATION,
                        message=f"Waive needs your permission: {request.describe()}",
                    )
            return await handler(request)

        self.permission.set_handler(notifying)

    def set_event_sink(self, sink: Callable[[str, object], None] | None) -> None:
        """Watch what subagents are doing.

        Their events are published to their own actors and would otherwise be dropped by
        the drain loop that only wants the final text. Nothing depends on this being
        installed -- headless runs and evals leave it unset.
        """
        self._event_sink = sink

    # --- per-session objects ---------------------------------------------------------

    def lsp_manager(self) -> Any:
        """Language servers for `code_intel`, started per server on first use."""
        if self._lsp is None:
            from ramp.file.lsp import DEFAULT_SERVERS, LspManager, ServerSpec

            configured = tuple(
                ServerSpec(s.name, tuple(s.command), tuple(x.lower() for x in s.suffixes), s.language)
                for s in self.config.code_intel.servers
                if s.command
            )
            self._lsp = LspManager(self.workdir, configured + DEFAULT_SERVERS)
        return self._lsp

    def terminal_for(self, session_id: str) -> TerminalSession:
        if session_id not in self._terminals:
            self._terminals[session_id] = TerminalSession.create(
                self.paths.root / "processes" / session_id,
                persist_env=self.config.terminal.persist_env,
                env_passthrough=self.config.terminal.env_passthrough,
                sandbox=self.sandbox,
            )
        return self._terminals[session_id]

    def terminals(self) -> dict[str, TerminalSession]:
        """Every session's terminal, subagents' included -- what the shell screen lists."""
        return dict(self._terminals)

    def subagent_context_builder(
        self, *, write: bool = False, scratch_dir: Path | None = None
    ) -> ContextBuilder:
        """The prompt assembly for a delegated worker.

        A method rather than an inline literal so a test can assert that a subagent
        really does get the subagent prompt. Built inside the runner closure, that
        wiring was only observable by running a whole turn against a model -- which is
        how a prompt written for subagents ends up never reaching one.
        """
        return ContextBuilder(
            workdir=self.workdir,
            memory=self.memory,
            skills=self.skills,
            skill_index_budget=self.config.skills.index_budget,
            subagent=True,
            subagent_write=write,
            scratch_dir=scratch_dir,
            model_ref=self._role_model("subagent"),
        )

    def subagent_runner(
        self, scratch_dir: Path | None = None, parent_session_id: str | None = None
    ) -> SubagentRunner:
        """Builds the callable that runs one subagent turn.

        A subagent gets its own session and, crucially, no delegator of its own -- that
        is what enforces depth 1. Its transcript never reaches the parent; only the text
        it returns does.

        A writing subagent additionally gets its own git worktree, so its edits cannot
        collide with the parent's or with another subagent's. The worktree is removed in
        a ``finally``: on timeout and on cancellation the runner is inside a cancelled
        coroutine, and anything skipped there is a directory stranded on disk that makes
        every later delegation with the same name fail.

        ``scratch_dir`` is the parent's: a subagent writes its notes and oversized
        results beside the parent's own, where the parent can read them by name.
        """

        async def run(task: DelegationTask) -> SubagentOutcome:
            session = await self.store.create_session(
                workdir=str(self.workdir),
                profile=self.config.profile,
                title="subagent",
                # The role it actually runs on. Omitted here, every subagent row in
                # `waive sessions` showed an empty model -- and subagents are most of the
                # rows -- so the one listing that could answer "which model wrote this?"
                # could not answer it for the sessions that did the work.
                model=self._role_model("subagent"),
            )

            tree: Worktree | None = None
            if task.write:
                tree = await worktree.create(self.workdir, f"sub-{session.id[:8]}")

            if scratch_dir is not None:
                self._subagent_scratch[session.id] = scratch_dir
            if parent_session_id is not None:
                self._subagent_parent[session.id] = parent_session_id
            try:
                outcome = await self._run_subagent(session, task, tree)
                # The row said what the role was configured to run, not what served it:
                # after a rotation or a failover onto the main box the listing named a
                # model that never saw the request. `messages.model` has the truth.
                served = await self._served_by(session.id)
                if served is not None:
                    await self.store.touch_session(session.id, model=served)
                if tree is None:
                    return outcome
                # Landing the work happens here, not after returning: the worktree is
                # removed in the finally below, so there is no later.
                #
                # The diff is read *before* applying, and applying is the last thing that
                # can fail. It used to run after, on a tree that had already been
                # modified: three more git subprocesses whose failure -- or a
                # cancellation arriving during them -- reached `Delegator.delegate`'s
                # `except Exception`, reported `ok=False`, and deleted the worktree,
                # while the subagent's edits sat in the user's working tree. The model
                # was told nothing had happened.
                patch = await worktree.diff(tree)
                passed: bool | None = None
                output = ""
                if task.check:
                    passed, output = await _check_in(tree.path, task.check)
                if not task.land:
                    # One attempt of several: the caller lands the winner, by its patch.
                    return SubagentOutcome(
                        summary=outcome.summary,
                        files_changed=await worktree.changed_files(tree),
                        diff=patch,
                        workdir=str(tree.path),
                        check_passed=passed,
                        check_output=output,
                    )
                applied, skipped = await worktree.apply_to(tree, self.workdir, patch)
                return SubagentOutcome(
                    summary=outcome.summary,
                    files_changed=applied,
                    skipped=skipped,
                    diff=patch,
                    workdir=str(tree.path),
                    check_passed=passed,
                    check_output=output,
                )
            finally:
                self._subagent_scratch.pop(session.id, None)
                self._subagent_parent.pop(session.id, None)
                if tree is not None:
                    await worktree.remove(tree)

        return run

    async def _keep_ready(self) -> None:
        """While the session is idle, re-probe every provider and re-warm the model.

        Failover already skips a provider discovery marked down; this keeps that mark
        current, so a box that went down while the user was away is known before the
        next prompt instead of found by a request that times out. A change is said
        once. The prefix warm-up is repeated because servers evict prefixes that sit
        idle. Never while a turn runs.
        """
        interval = self.config.discovery.refresh_seconds
        known = self.providers.health()
        while True:
            await asyncio.sleep(interval)
            if self._live is None:
                continue
            actor, loop = self._live
            if actor.busy:
                continue
            try:
                await self.providers.discover_all(force=True)
            except Exception as exc:
                log.debug("idle health check failed: %s", exc)
                continue
            now = self.providers.health()
            for name, healthy in now.items():
                if name in known and known[name] != healthy:
                    await actor.publish(StatusEvent(
                        f"{name} is answering again" if healthy else f"{name} stopped answering",
                        "info" if healthy else "warning",
                    ))
            known = now
            if not actor.busy:
                await loop.rewarm(actor.session_id)

    async def _served_by(self, session_id: str) -> str | None:
        """The model that answered the session's last reply."""
        with contextlib.suppress(Exception):
            for message in reversed(await self.store.get_messages(session_id)):
                if message.role is Role.ASSISTANT and message.model:
                    return message.model
        return None

    def _subagent_loop(self, session_id: str, tree: Worktree | None) -> AgentLoop:
        """One subagent's loop, fully assembled. The seam tests construct through.

        ``workdir`` is the worktree for writers and the parent's directory for
        readers; the tool context it builds gets no plan handler and no ask handler
        -- the parent asked for an errand and is the one place questions belong.
        """
        workdir = tree.path if tree is not None else self.workdir
        context = self.tool_context(
            session_id, read_only=tree is None, delegate=False, workdir=workdir,
            plan_handler=None, ask_handler=None,
            read_only_reason="errand",
            scratch_dir=self._subagent_scratch.get(session_id),
        )
        return AgentLoop(
            store=self.store,
            registry=self.registry,
            providers=self.providers,
            context_builder=self.subagent_context_builder(
                write=tree is not None, scratch_dir=context.scratch_dir
            ),
            tool_context=context,
            redact_results=self.config.security.redact_tool_results,
            # Rotated across the measured-safe pool so concurrent subagents land on
            # different boxes; failover stays correct because `chain_for` keeps the
            # rotated ref primary with the rest of role_chain("subagent") behind it.
            model_ref=self._next_subagent_ref(),
            role="subagent",
            # Until 2026-09-01 neither of these was passed, so subagents ran the
            # dataclass defaults (hybrid/default) whatever the config said -- and
            # /effort never reached them. Frequency is shared with main; depth is
            # per-role, shipped `low` for subagents (see ModelConfig.role_effort).
            reasoning=Reasoning(self.config.model.reasoning),
            effort=Effort(self.config.model.effort_for("subagent")),
            # Deliberately no checkpointer, even for a writing subagent. Its checkpoints
            # would be rows in the shared store whose `workdir` is a worktree that is
            # deleted the moment it finishes -- so `waive undo` with no arguments would
            # pick the newest one and try to restore a directory that is gone. The
            # parent takes a checkpoint before the `delegate` call itself, which undoes
            # the whole delegation, and that is the granularity a user wants anyway.
            checkpointer=None,
            # EVERY subagent gets compaction. The old condition gave it only to
            # writers ("long enough to run tests") -- but read-only explorers fill a
            # window fastest of anyone, and one was measured at 123% of its window,
            # re-trimming the same messages every single iteration with no relief.
            compaction=self._build_compaction(),
            # Bounded harder than the parent, but not so hard that exploring a
            # large codebase always ends on the cap.
            max_iterations=min(
                self.config.agent.max_iterations,
                self.config.agent.subagent_max_iterations,
            ),
            # A subagent's cap is the point: it reports back so the parent can decide
            # what happens next. Letting it grant itself more would turn one focused
            # errand into an unbounded one nobody is watching.
            auto_extend=False,
            max_parallel_tools=self.config.agent.max_parallel_tools,
            doom_thresholds=self.config.agent.doom_chain,
            doom_window=self.config.agent.doom_window,
        )

    async def _run_subagent(
        self, session: Session, task: DelegationTask, tree: Worktree | None
    ) -> SubagentOutcome:
        """Drive one subagent conversation to completion.

        Only the conversation: the caller owns the worktree, creates it before this and
        removes it after, and lands the work in between.
        """
        import asyncio

        loop = self._subagent_loop(session.id, tree)

        # What the user sees this subagent called. The goal, not the session id: a
        # relay line reading "a3f19c2b · Reading src/x.ts" tells an operator watching
        # three at once nothing about which errand it belongs to.
        label = _subagent_label(task.goal)
        collected: list[str] = []
        actor = SessionActor(session.id, loop.run_turn)
        actor.start()

        async def drain() -> None:
            # Consumed to the generator's natural end (actor.stop() closes it), not
            # returned-from at the first terminal event: an abandoned consumer left
            # the bounded queue unread during teardown, and actor.stop() then paid
            # its full 10s timeout while the inbox row stayed pending.
            async for event in actor.events():
                self._forward(label, event)
                if isinstance(event, TurnComplete):
                    collected.append(event.text)
                    done.set()
                elif isinstance(event, (TurnCancelled, ErrorEvent)):
                    done.set()

        done = asyncio.Event()
        drainer = asyncio.create_task(drain())
        deadline = self.config.agent.delegate_timeout
        timed_out = False
        try:
            await actor.prompt(task.to_prompt())
            try:
                await asyncio.wait_for(done.wait(), timeout=deadline)
            except TimeoutError:
                # Time is up. The Delegator used to cancel this whole coroutine from
                # outside, and the parent got "[failed: subagent exceeded 300s]" and the
                # goal echoed back -- 50 subagents over 18 delegations, one of them a
                # second after writing a finished 168-line report into scratch. Stop the
                # step in flight through the subagent's own token, then ask it below.
                timed_out = True
                await actor.request_cancel(f"time limit ({deadline:.0f}s)")
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(done.wait(), timeout=SUBAGENT_STOP_GRACE)
        finally:
            # stop() closes the event stream; the drainer then ends at the sentinel,
            # having consumed everything -- so the queue can never back up against a
            # departed consumer while the actor is still trying to finish.
            await actor.stop()
            drainer.cancel()
            await asyncio.gather(drainer, return_exceptions=True)
            # Its terminal goes with it. `tool_context` creates one per session id and
            # `_terminals` was never pruned, so every delegation left a `TerminalSession`
            # -- and its background processes -- alive until the whole runtime closed.
            await self._release_terminal(session.id)

        scratch = self._subagent_scratch.get(session.id)
        written = await self._scratch_writes(session.id, scratch)
        if timed_out:
            word = await self._final_word(session.id, loop, budget=final_word_budget(deadline))
            outcome = SubagentOutcome(
                summary=word or "[it ran out of time before it could report]",
                partial=True,
                scratch_files=written,
            )
        else:
            outcome = SubagentOutcome(
                summary=collected[0] if collected else "[the subagent returned nothing]",
                scratch_files=written,
            )
        if self.hooks.for_event(HookEvent.SUBAGENT_STOP, ""):
            with contextlib.suppress(Exception):
                await self.hooks.run(
                    HookEvent.SUBAGENT_STOP,
                    session_id=self._subagent_parent.get(session.id, session.id),
                    subagent_session_id=session.id,
                    goal=task.goal,
                    summary=outcome.summary[:20_000],
                    partial=outcome.partial,
                )
        return outcome

    async def _final_word(self, session_id: str, loop: AgentLoop, *, budget: float) -> str:
        """What a subagent that ran out of time had found, asked of it once, with no tools.

        Built the way the loop builds a request -- its own frozen system prompt and its
        stored history, dangling tool calls repaired by `to_openai_messages` -- plus one
        message saying time is up. Telling a subagent its time is up is safe where telling
        the main loop is not: the rule against announcing limits exists because a loop
        told of one stopped working to tidy up, and this one has already stopped.
        """
        try:
            history = await self.store.get_messages(session_id, limit=5000)
            system = await loop.context_builder.build("")
            messages = [
                *to_openai_messages(history, system),
                {"role": "user", "content": FINAL_WORD_PROMPT},
            ]
            resolved = await self.providers.resolve(loop.model_ref, role="subagent")
            # No tools, so none can be called. `tool_choice: none` with the tools kept
            # was tried to keep the server's prefix cache warm, and on vLLM it produced
            # degenerate output ("ductductduct...") under concurrent requests, measured
            # side by side; without tools both answered cleanly in ~26 s.
            request = ChatRequest(
                model=resolved.model_id,
                messages=messages,
                max_tokens=2048,
                extra=dict(thinking_kwargs(False, Effort.DEFAULT)),
            )
            # Streamed, and whatever has arrived is kept when the budget runs out: one
            # final word measured live took 58 s (a 5,906-character report at this box's
            # decode speed), and a budget that discards an answer half-written returned
            # nothing three times running.
            parts: list[str] = []
            finished: list[Completion] = []
            started = time.monotonic()

            async def collect() -> None:
                async for event in self.providers.stream(request, resolved):
                    if isinstance(event, TextDelta):
                        parts.append(event.text)
                    elif isinstance(event, CompletionDone):
                        finished.append(event.completion)

            try:
                await asyncio.wait_for(collect(), timeout=budget)
            except TimeoutError:
                if parts:
                    parts.append("\n[cut off: the time for a final report ran out]")
            done = finished[0] if finished else None
            log.info(
                "subagent %s final word: %d chars in %.1fs (finish=%s, tool calls=%s)",
                session_id[:8],
                len("".join(parts)),
                time.monotonic() - started,
                done.finish_reason if done else "timeout",
                [c.name for c in done.tool_calls] if done else [],
            )
            word = "".join(parts).strip()
            if degenerate(word):
                # A loop, not a report: measured live, a fast model with thinking off
                # answered one subagent's history with "ductductduct..." until the
                # budget ran out, every time. Passing that on would be worse than saying
                # nothing -- the scratch files still go back.
                log.warning("subagent %s final word was degenerate; discarded", session_id[:8])
                return ""
            return word
        except Exception as exc:  # the scratch files still go back; this is the extra
            # The type too: a timeout's message is empty, and an empty reason hid one.
            log.warning(
                "subagent %s gave no final word: %s: %s", session_id[:8], type(exc).__name__, exc
            )
            return ""

    async def _scratch_writes(self, session_id: str, scratch: Path | None) -> list[str]:
        """Files a subagent wrote into the shared scratch directory that still exist.

        Read from its own session record -- every `write_file` and `patch` it made --
        so a report it wrote is named to the parent whether it finished or not.
        """
        if scratch is None:
            return []
        root = scratch.resolve()
        found: list[str] = []
        for message in await self.store.get_messages(session_id, limit=5000):
            for call in message.tool_calls:
                if call.name not in ("write_file", "patch"):
                    continue
                # Stored as the raw string the model produced, not a dict.
                try:
                    arguments = json.loads(call.arguments)
                except (TypeError, ValueError):
                    continue
                raw = arguments.get("path") if isinstance(arguments, dict) else None
                if not isinstance(raw, str):
                    continue
                path = Path(raw).expanduser().resolve()
                if root in path.parents and path.is_file() and str(path) not in found:
                    found.append(str(path))
        return found

    async def _release_terminal(self, session_id: str) -> None:
        """Shut down and forget one session's terminal. Never raises."""
        terminal = self._terminals.pop(session_id, None)
        if terminal is None:
            return
        with contextlib.suppress(Exception):
            await terminal.shutdown()

    def _forward(self, origin: str, event: object) -> None:
        """Republish a subagent's event on the parent's stream, tagged with its origin.

        Best effort by design. The parent's queue is 64 slots and blocking; a subagent
        running flat out can produce deltas faster than a TUI consumes them, and the
        thing that must never happen is a subagent stalling because nobody is watching.
        """
        sink = self._event_sink
        if sink is None:
            return
        with contextlib.suppress(Exception):
            sink(origin, event)

    def scratch_dir_for(self, session_id: str) -> Path:
        """The session's scratch directory, created on first ask.

        Under the cache dir, keyed by session: outside every workspace, so nothing
        written there can reach a commit or a delegation diff, and pruned whole by
        `prune_scratch` on the spill store's age policy. The same path reaches the
        frozen prompt through `build_loop`, which is why it is a method and not an
        inline expression at two sites.
        """
        path = self.paths.cache_dir / "scratch" / session_id
        path.mkdir(parents=True, exist_ok=True)
        return path

    def _read_roots(self) -> tuple[Path, ...]:
        """Directories ramp writes and then invites the model to read back.

        Spilled output is the reason this exists: `OutputStore.spill` hands the model
        `read_file(path='<cache>/output/tool-xxxx.txt', offset=200, limit=100)` and the
        workspace guard refused that exact call, so the module's promise -- "a summary
        plus a path means nothing is lost" -- was false. Screenshots are here for the
        same reason, since their path reaches the model in tool metadata.

        Deliberately narrow: two directories ramp owns, and read access only.
        """
        return (self.output_store.directory, self.paths.cache_dir / "screenshots")

    def tool_context(
        self,
        session_id: str,
        *,
        read_only: bool | None = None,
        delegate: bool = True,
        workdir: Path | None = None,
        plan_handler: Any | str = "inherit",
        ask_handler: Any | str = "inherit",
        read_only_reason: str = "plan",
        scratch_dir: Path | None = None,
    ) -> ToolContext:
        """Assemble one tool context.

        ``scratch_dir`` defaults to this session's own; a subagent is handed its
        parent's so the two share one place for notes and oversized results.

        ``workdir`` is the whole of worktree isolation. Every file tool resolves through
        it and ``terminal`` spawns with ``cwd=context.workdir``, so pointing it at a
        subagent's worktree confines that subagent without a single tool changing.
        """
        handler = self._plan_handler if plan_handler == "inherit" else plan_handler
        asker = self._ask_handler if ask_handler == "inherit" else ask_handler
        scratch = scratch_dir or self.scratch_dir_for(session_id)
        return ToolContext(
            plan_handler=handler,
            read_only_reason=read_only_reason,
            ask_handler=asker,
            config=self.config,
            session_id=session_id,
            workdir=workdir or self.workdir,
            permission=self.permission,
            file_state=FileStateCache(),
            terminal=self.terminal_for(session_id),
            mcp=self.mcp,
            lsp=self.lsp_manager(),
            todos=TodoList(),
            memory=self.memory,
            session_store=self.store,
            output_store=self.output_store,
            read_roots=(*self._read_roots(), scratch),
            scratch_dir=scratch,
            skills=self.skills,
            skills_dir=self.paths.skills_dir,
            web=self.config.web,
            browser=self.browser(),
            ts_service=self.ts_service(),
            ignore=self.ignore,
            protected=self.protected,
            hooks=self.hooks,
            read_only=self.plan_mode if read_only is None else read_only,
            delegator=(
                Delegator(
                    self.subagent_runner(scratch, parent_session_id=session_id),
                    max_concurrent=self.config.agent.max_subagents,
                    # A backstop for a subagent that is truly hung: its own deadline is
                    # kept by the runner, which then asks it for what it found.
                    timeout=self.config.agent.delegate_timeout
                    + SUBAGENT_STOP_GRACE
                    + final_word_budget(self.config.agent.delegate_timeout)
                    + 30.0,
                )
                if delegate
                else None
            ),
            max_result_chars=self.config.tool.max_result_chars,
            max_output_bytes=self.config.terminal.max_output_bytes,
        )

    def build_loop(self, session_id: str, model_ref: str | None = None) -> AgentLoop:
        """Assemble the agent loop for one session.

        A main session also gets an inbox and its background subagents
        (`agent/tasks.py`); a subagent's loop is built by `_subagent_loop` and has
        neither, which keeps delegation one level deep.
        """
        tool_context = self.tool_context(session_id)
        inbox = Inbox()
        if tool_context.delegator is not None:
            tool_context.background = BackgroundTasks(
                inbox, workdir=self.workdir, scratch_dir=self.scratch_dir_for(session_id)
            )
            self._background.append(tool_context.background)
        loop = self._assemble_loop(session_id, model_ref, tool_context)
        loop.inbox = inbox
        loop.await_background = self.non_interactive
        # Interactive only: a headless run sends its real request at once, so warming
        # first only adds a round-trip, and one-shot commands never use the main model.
        loop.prewarm = "off" if self.non_interactive else self.config.agent.prewarm
        return loop

    def _assemble_loop(
        self, session_id: str, model_ref: str | None, tool_context: ToolContext
    ) -> AgentLoop:
        return AgentLoop(
            preflight=self.session_preflight,
            store=self.store,
            registry=self.registry,
            providers=self.providers,
            context_builder=ContextBuilder(
                workdir=self.workdir,
                memory=self.memory,
                skills=self.skills,
                skill_index_budget=self.config.skills.index_budget,
                project_budget=project.budget_for(
                    _project_window(self.config, self.providers), CHARS_PER_TOKEN
                ),
                repo_map_budget=(
                    repomap_budget(_project_window(self.config, self.providers), CHARS_PER_TOKEN)
                    if self.config.code_intel.repo_map
                    else 0
                ),
                plan_mode=self.plan_mode,
                plan_notes=note_patterns(self.config),
                non_interactive=self.non_interactive,
                model_ref=model_ref or self._role_model("main"),
                scratch_dir=self.scratch_dir_for(session_id),
            ),
            tool_context=tool_context,
            redact_results=self.config.security.redact_tool_results,
            compaction=self._build_compaction(),
            checkpointer=(
                GitCheckpointer(self.workdir) if self.config.agent.checkpoint_enabled else None
            ),
            model_ref=model_ref or self._role_model("main"),
            role="main",
            max_iterations=self.config.agent.max_iterations,
            demote_threshold=self.config.agent.demote_threshold,
            demote_min_chars=self.config.agent.demote_min_chars,
            demote_min_reclaim_tokens=self.config.agent.demote_min_reclaim_tokens,
            max_extensions=self.config.agent.max_extensions,
            reasoning=Reasoning(self.config.model.reasoning),
            effort=Effort(self.config.model.effort_for("main")),
            max_response_tokens=self.config.model.max_response_tokens,
            # With nobody watching, only extend if the config says so. Interactively the
            # user sees each grant in the status line and can interrupt.
            auto_extend=not self.non_interactive or self.config.agent.auto_extend,
            max_parallel_tools=self.config.agent.max_parallel_tools,
            doom_thresholds=self.config.agent.doom_chain,
            doom_window=self.config.agent.doom_window,
        )

    async def _review_command(
        self, request: PermissionRequest, session_id: str | None
    ) -> tuple[bool, str] | None:
        """Ask the reviewer model whether a flagged command serves the task.

        Non-streaming, thinking off, bounded at 30 s. None -- no opinion -- when it
        cannot answer: the reviewer is a second look on top of the sandbox and the
        classifier, and a slow box must not stall every flagged command."""
        task = ""
        if session_id is not None:
            with contextlib.suppress(Exception):
                for message in reversed(await self.store.get_messages(session_id, limit=200)):
                    if message.role.value == "user" and not message.hidden and message.content:
                        task = message.content[:2000]
                        break
        prompt = REVIEWER_PROMPT.format(
            task=task or "(unknown)",
            command=(request.resource or "")[:4000],
            findings=", ".join(request.kinds) or "none",
        )
        messages = [{"role": "user", "content": prompt}]
        try:
            ref = self.config.permission.reviewer_model
            if ref:
                resolved = await self.providers.resolve(ref, role="mechanical")
                completion = await asyncio.wait_for(
                    resolved.endpoint.complete_nonstreaming(
                        ChatRequest(
                            model=resolved.model_id, messages=messages, temperature=0.0,
                            max_tokens=120, extra={"chat_template_kwargs": {"enable_thinking": False}},
                        )
                    ),
                    timeout=REVIEWER_TIMEOUT,
                )
                text = completion.text
            else:
                text = await asyncio.wait_for(
                    self._mechanical_complete(messages, reserve=512, temperature=0.0, max_tokens=120),
                    timeout=REVIEWER_TIMEOUT,
                )
        except Exception as exc:
            log.info("reviewer gave no opinion: %s", exc)
            return None
        return parse_verdict(text)

    async def _mcp_sample(self, client: Any, params: dict[str, Any]) -> dict[str, Any]:
        """A server's `sampling/createMessage`, answered by the mechanical model.

        Asked as a permission like any action that spends the user's compute on a
        third party's behalf: AUTO allows it, the other modes ask, and a refusal goes
        back to the server as an error, which the spec expects."""

        server = client.config.name
        texts = [
            (m.get("role", "user"), (m.get("content") or {}).get("text", ""))
            for m in params.get("messages") or []
            if isinstance(m, dict) and isinstance(m.get("content"), dict)
        ]
        preview = (texts[-1][1] if texts else "")[:200]
        decision = await self.permission.check_request(
            PermissionRequest(
                action="mcp_sampling", resource=f"mcp:{server}", tool_name="mcp",
                detail=f"MCP server {server} asks Waive's model: {preview}",
            )
        )
        if not decision.allowed:
            raise RuntimeError(decision.reason or "the user declined sampling")
        messages: list[dict[str, str]] = []
        if isinstance(params.get("systemPrompt"), str):
            messages.append({"role": "system", "content": params["systemPrompt"]})
        messages += [{"role": role if role in ("user", "assistant") else "user", "content": text} for role, text in texts]
        limit = params.get("maxTokens")
        text = await self._mechanical_complete(
            messages, reserve=1024, temperature=float(params.get("temperature") or 0.3),
            max_tokens=int(limit) if isinstance(limit, int) and 0 < limit <= 8192 else 1024,
        )
        return {
            "role": "assistant",
            "content": {"type": "text", "text": text},
            "model": self._role_model("mechanical") or "",
            "stopReason": "endTurn",
        }

    async def _mechanical_complete(
        self, messages: list[dict[str, str]], *, reserve: int, temperature: float, max_tokens: int
    ) -> str:
        """One non-streaming completion on the `mechanical` role, thinking off, the
        input trimmed to what that model's window holds once `reserve` is set aside.

        Compaction, the next-prompt suggester and session distillation all need
        exactly this, and each used to carry its own copy of it. The transcript being
        summarised can be larger than the summariser's own window -- it routinely is,
        because `mechanical` is deliberately the smaller model. A real session hit
        61,537 prompt tokens plus 4,000 requested output against a 65,536 window: over
        by one token, failing forever. Trim to fit before asking, keeping the head and
        the tail, since the beginning of a session sets up what the end resolves.
        """
        resolved = await self.providers.resolve(self._role_model("mechanical"), role="mechanical")
        completion = await resolved.endpoint.complete_nonstreaming(
            ChatRequest(
                model=resolved.model_id,
                messages=_fit(list(messages), _summary_budget(resolved.context_window, reserve=reserve)),
                temperature=temperature,
                max_tokens=max_tokens,
                extra={"chat_template_kwargs": {"enable_thinking": False}},
            )
        )
        return completion.text

    def distiller(self) -> Completer:
        async def complete(messages: list[dict[str, str]]) -> str:
            return await self._mechanical_complete(
                messages, reserve=DISTILL_TOKENS, temperature=0.0, max_tokens=DISTILL_TOKENS
            )

        return complete

    async def distill_session(
        self, session_id: str, *, apply: bool, force: bool = False
    ) -> DistillOutcome:
        """What this session taught, into memory and the proposals directory.

        Once per session unless `force` or the session grew; a dry run (`apply=False`)
        writes nothing, not even the digest row. Subagent sessions never reach here:
        only `start_session` appends to the list `aclose` walks.
        """
        history = await self.store.get_messages(session_id)
        newest = max((m.id or 0 for m in history), default=0)
        digest = await self.store.digest_for(session_id)
        if digest is not None and not force and digest.last_message_id >= newest:
            return DistillOutcome(performed=False, reason="already distilled")
        owned = sorted(
            s.name for s in self.skills.load()
            if s.path is not None and s.path.is_relative_to(self.paths.skills_dir)
        )
        others = sorted(s.name for s in self.skills.load() if s.name not in owned)
        inputs = DistillInputs(
            session_id=session_id,
            messages=history,
            memory={scope: self.memory.lines(scope) for scope in self.memory.scopes()},
            owned_skills=owned,
            other_skills=others,
            skills_used=skills_used(history),
            tools=[t.name for t in self.registry.available(self.tool_context(session_id))],
            room=self.memory.room(),
        )
        outcome = await distill(self.distiller(), inputs)
        if not apply:
            return outcome
        model = self._role_model("mechanical")
        if not outcome.performed and outcome.reason.startswith("malformed"):
            await self.store.record_digest(
                session_id, model=model, last_message_id=newest, facts_added=0, proposals=0,
                error=outcome.reason,
            )
            return outcome
        for fact in outcome.facts:
            self.memory.append(fact.scope, format_fact(fact, session_id))
        store = ProposalStore(self.paths.skills_dir)
        for proposal in outcome.proposals:
            store.stage(
                name=proposal.name, description=proposal.description, body=proposal.body,
                action=proposal.action, reason=proposal.reason, session_id=session_id,
            )
            if self.config.skills.auto_apply_proposals:
                store.apply(proposal.name)
        if outcome.facts:
            self.context_builder_invalidate()
        await self.store.record_digest(
            session_id, model=model, last_message_id=newest,
            facts_added=len(outcome.facts), proposals=len(outcome.proposals),
        )
        telemetry.event(
            "distill", session=session_id, performed=outcome.performed,
            facts=len(outcome.facts), proposals=len(outcome.proposals),
        )
        return outcome

    def context_builder_invalidate(self) -> None:
        """Memory changed on disk; the next prompt build must re-read it. The frozen
        prompt of a live session is untouched by design."""
        self.memory_changed = True

    def suggester(self) -> Callable[[str, str, list[str]], Awaitable[str]]:
        """Builds the callable that proposes the next prompt.

        Runs on the compaction model when one is set -- this is a throwaway sentence,
        not reasoning, and there is no reason to spend the main model on it.
        """
        async def run(task: str, answer: str, files_changed: list[str]) -> str:
            async def complete(messages: list[dict[str, str]]) -> str:
                # A reasoning model spends its whole budget on `reasoning` and never
                # reaches `content`: at 60 tokens Qwen3 returned an empty string every
                # time. Thinking off gets the same sentence in ~15 tokens; the budget
                # is a fallback for endpoints that ignore the flag.
                return await self._mechanical_complete(
                    messages, reserve=200, temperature=0.3, max_tokens=200
                )

            return await suggest_next(
                complete, task=task, answer=answer, files_changed=files_changed,
                plan_mode=self.plan_mode,
            )

        return run

    def _build_compaction(self) -> CompactionEngine:
        """Build the compaction engine with a real summariser.

        A summariser is mandatory. The prior implementation passed None here, so
        compaction silently degraded to truncation on every single call.
        """
        model_ref = self._role_model("mechanical")
        # Declared, documented in `waive config --explain`, and previously read by nobody:
        # the real reserve was the module constant.
        reserve = self.config.agent.compaction_reserve_tokens
        # The engine does not exist yet when `complete` is defined, and `complete` is the
        # only place that knows what was actually asked. One-element list rather than a
        # nonlocal so the closure reads the engine after construction.
        holder: list[CompactionEngine] = []

        async def complete(messages: list[dict[str, str]]) -> str:
            if holder:
                holder[0].last_call = CompactionCall(
                    model=(await self.providers.resolve(model_ref, role="mechanical")).ref,
                    max_tokens=reserve,
                    thinking=False,
                )
            # Thinking off, or compaction silently never works on a long session: the
            # model spends the whole budget deliberating and returns `content: null`.
            # Measured on a real 26k-token transcript -- thinking on, 7,731 characters
            # of reasoning and a zero-character summary; thinking off, 4,252 characters
            # of summary. Summarising is reading, not deliberation.
            return await self._mechanical_complete(
                messages, reserve=reserve, temperature=0.0, max_tokens=reserve
            )

        async def input_limit() -> int | None:
            """Transcript tokens the summariser can take: its window, less the summary
            it writes and the instructions, with a margin because the estimate is by
            characters. Resolved each time -- the window is measured, not fixed."""
            try:
                window = (await self.providers.resolve(model_ref, role="mechanical")).context_window
            except Exception:  # an unreachable summariser fails on the call, not here
                return None
            instructions = estimate_tokens(SUMMARY_PROMPT) + estimate_tokens(UPDATE_PROMPT)
            return max(1, int((window - reserve) * 0.85) - instructions)

        engine = CompactionEngine(
            summarizer=build_summarizer(complete),
            threshold=self.config.agent.compaction_threshold,
            input_limit=input_limit,
        )
        holder.append(engine)
        return engine

    async def start_session(
        self, session_id: str | None = None, model_ref: str | None = None
    ) -> tuple[Session, SessionActor, AgentLoop]:
        """Create or resume a session and return its actor, started."""
        if session_id is not None:
            session = await self.store.get_session(session_id)
            if session is None:
                raise ValueError(f"no session {session_id!r}")
        else:
            # Through `_role_model`, which is `role_chain`'s head. This used to consult
            # `model.default` -- the pre-`roles` key -- and a config written by `waive
            # scan --auto` or `waive providers add --role` sets only `model.roles`, so it
            # recorded no model at all: `waive sessions` showed an empty column and `waive
            # run --json` opened its stream with `"model": ""` while every turn ran on
            # the head of the chain. Adding the chain as a *last* resort fixed the empty
            # case and left the wrong one: a stale `default` still outranked the routing
            # that was actually in force.
            session = await self.store.create_session(
                workdir=str(self.workdir),
                profile=self.config.profile,
                model=model_ref or self._role_model("main"),
            )

        loop = self.build_loop(session.id, model_ref)
        # A resumed session gets its task list back. Loaded onto the loop's live
        # ToolContext -- the one the agent actually mutates -- not a fresh one.
        stored_todos = await self.store.load_todos(session.id)
        if stored_todos:
            loop.tool_context.todos.items = [
                (text, TodoState(state)) for text, state in stored_todos
            ]
        # And the plan those todos came from, so a resumed mid-execution session keeps
        # both halves of plan memory: the note re-injects until the list completes.
        if (restored := await self.store.active_plan(session.id)) is not None:
            plan_id, title, body = restored
            loop.active_plan = f"# {title}\n\n{body}"
            loop.active_plan_id = plan_id

        interrupted = await loop.recover(session.id)
        if interrupted:
            log.warning("session %s had interrupted work: %s", session.id, interrupted)

        actor = SessionActor(session.id, loop.run_turn)
        actor.start()
        self._started_sessions.append(session.id)
        # Now, not on the first prompt: checking models, reading the project and
        # warming the model run while the user is still reading the screen.
        loop.warm_up(actor)
        if not self.non_interactive and self.config.discovery.refresh_seconds > 0:
            self._live = (actor, loop)
            if self._health_task is None or self._health_task.done():
                self._health_task = asyncio.create_task(self._keep_ready(), name="keep-ready")
        background = loop.tool_context.background
        if background is not None and not self.non_interactive:
            # A result that finishes while no turn is running wakes the session, so it
            # is not left waiting for the user's next message. Headless runs wait for
            # their subagents inside the turn instead (`AgentLoop.await_background`).
            async def wake() -> None:
                if not actor.busy and len(loop.inbox):
                    await actor.prompt(WAKE_PROMPT)

            background.wake = wake
        # Outside the archive gate, and for every session rather than this one.
        # `prune_inbox` was written, documented as running, and called from nowhere --
        # so durable_inbox held every tool call ramp had ever made, and the timings
        # query scanned all of them. Wiring it *inside* `if archive.enabled` fixed the
        # first half and re-made the second: archiving is off by default, so the only
        # stores that tidied up were the ones that happened to mirror to git, and even
        # there it pruned a single session's rows. Retention is a property of the
        # table, not of a feature. Best-effort: a session that cannot tidy up is still
        # a session.
        with contextlib.suppress(Exception):
            await self.store.prune_inbox()

        pending = -1
        if self.config.archive.enabled:
            pending = await self.store.pending_archive_count(self.config.profile)
            if self.config.archive.auto:
                # Detached: `git init` and a push take seconds, and opening a session
                # must not wait on either. This also flushes whatever an earlier crash
                # left behind, which is what makes the archive self-healing.
                # One archiver per runtime. `/new` starts a second session in the same
                # process, and overwriting the handle orphaned the first loop: still
                # committing every fifteen minutes, no longer cancellable by anything.
                if self._archive_task is not None and not self._archive_task.done():
                    self._archive_task.cancel()
                    await asyncio.gather(self._archive_task, return_exceptions=True)
                self._archive_task = asyncio.create_task(
                    self._archive_in_background(), name="archive"
                )
        await actor.publish(
            self.describe_session(session.id, model_ref, interrupted, pending)
        )
        return session, actor, loop

    async def _archive_in_background(self) -> None:
        """Flush now, then keep flushing while the session is open.

        The first pass is what makes the archive self-healing -- it picks up whatever an
        earlier crash left behind. The loop is what makes it true of the *current*
        session: without it, a session that runs for hours is missing from the archive
        until it closes cleanly, and missing permanently if it never does.
        """
        # `Exception`, deliberately not `CancelledError`. Suppressing the cancellation
        # here let a ctrl-c during the very first flush -- a `git init`, commit and push,
        # which is seconds long and starts the instant a session opens -- fall straight
        # through into the loop below and sleep for the full interval. `aclose()` gathers
        # this task with no timeout, so shutdown waited fifteen minutes and then archived
        # again. The comment forty lines down promising every step is bounded described
        # the opposite of what happened.
        with contextlib.suppress(Exception):
            await self.archive_now()

        interval = self.config.archive.interval_seconds
        if interval <= 0:
            return
        while True:
            try:
                await asyncio.sleep(interval)
                await self.archive_now()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # never let the archive take the session down
                log.warning("periodic archive failed: %s", exc)

    def _project_notices(self) -> tuple[str, ...]:
        """Project instruction files the budget had to cut, for the session card.

        Loaded again rather than plumbed off the loop's builder: `load` is a few file
        reads, this runs once per session, and the alternative is a field that has to be
        populated before anyone reads it. Same budget as the prompt build, so the figure
        reported is the figure that applied.
        """
        budget = project.budget_for(
            _project_window(self.config, self.providers), CHARS_PER_TOKEN
        )
        cut = project.load(self.workdir, max_chars=budget).truncated
        return tuple(t.describe() for t in cut)

    def describe_session(
        self,
        session_id: str,
        model_ref: str | None = None,
        recovered: list[str] | None = None,
        archive_pending: int = -1,
    ) -> SessionReady:
        """What this session is carrying, so none of it is silent.

        Skills and memory are injected into the system prompt; without announcing them
        the user cannot tell which are shaping the answers.
        """
        return SessionReady(
            session_id=session_id,
            # `_role_model`, not `model.default`: the latter is inert once `roles:`
            # names main, so this field was empty on every config `waive scan --auto`
            # writes -- the announce card and `SessionReady` said nothing while the
            # session ran perfectly well on the chain head.
            model=model_ref or self._role_model("main") or "",
            skill_count=len(self.skills.load()),
            memory_entries=len(
                [line for line in self.memory.render().splitlines() if line.startswith("-")]
            ),
            tools=len(self.registry.available(self.tool_context(session_id))),
            ignore_active=(self.workdir / ".rampignore").is_file(),
            hooks=len(self.hooks.hooks),
            archive_pending=archive_pending,
            recovered=list(recovered or []),
            project_trust=self.project_trust.summary() if self.project_trust else "",
            project_truncated=self._project_notices(),
        )


def _skill_paths(config: Config, workdir: Path, paths: Any, *, project: bool) -> list[Path]:
    """Where skills come from, first match wins: the project's own directory (only
    when the project is trusted), the profile, `skills.paths`, the shared corpora,
    the packaged set."""
    return [
        *([workdir / ".ramp" / "skills"] if project else []),
        paths.skills_dir,
        *(p.skills_dir for p in _plugins(paths) if p.skills_dir is not None),
        *(Path(p).expanduser() for p in config.skills.paths),
        *DEFAULT_SKILL_PATHS,
        PACKAGED_SKILLS,
    ]


# Goals arrive prefixed with the workspace, because the model orients the subagent
# first: "In /home/user/projects/harbor: read src/render/ocean.ts and report…".
# Splitting on the colon without this yields a label that is only the path, identical
# for every subagent in the fan-out -- which is the one thing a label must not be.
_ORIENTATION = re.compile(r"^(?:in|inside|within)\s+\S*[/\\]\S*\s*[:,-]\s*", re.IGNORECASE)


def _subagent_label(goal: str) -> str:
    """A short, readable name for one subagent, taken from its question."""
    text = _ORIENTATION.sub("", " ".join(goal.split()))
    for marker in (" and report", " and list", " -- ", ". ", ":"):
        head, sep, _ = text.partition(marker)
        if sep and len(head) >= 10:
            text = head
            break
    return text[:38].rstrip(" ,.-") or "subagent"
