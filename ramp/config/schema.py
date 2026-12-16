"""Typed configuration model (ARCH.md §8).

Pydantic is used for validation and defaults only -- loading, layering and env
overlay happen in ``loader.py``. Keeping the model dumb makes it safe to construct in
tests without touching the filesystem.
"""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, field_validator

from ramp.util.url import normalise_address

# Config is a leaf: it cannot import from `ramp.agent` without a cycle, so the
# levels live here as strings and `Runtime` converts to `agent.reasoning.Reasoning`.
ReasoningMode = Literal["off", "low", "hybrid", "high"]
EffortLevel = Literal["default", "low", "medium", "high"]
PermissionPolicy = Literal["auto", "ask", "deny"]
PermissionMode = Literal["safe", "dev", "auto", "plan"]


#: The dialects `ramp/provider/wire/` speaks. Everything local is `openai`.
ProviderApi = Literal["openai", "anthropic", "gemini", "bedrock"]
#: How an endpoint authenticates when not by `api_key`. `gcloud`: the user's own
#: Application Default Credentials (`gcloud auth application-default login`), refreshed
#: for the life of the process -- Vertex AI. `aws`: the AWS credential chain -- Bedrock.
ProviderAuth = Literal["gcloud", "aws"]


class ProviderConfig(BaseModel):
    name: str
    url: str
    #: Which wire to speak. `openai` for every local server and most hosted ones;
    #: `anthropic`, `gemini` and `bedrock` for the three that have their own.
    api: ProviderApi = "openai"
    #: Bedrock's signing region (else `AWS_REGION`); Vertex's location. Unused elsewhere.
    region: str | None = None
    #: A credential that is not a key: see `ProviderAuth`. None means `api_key`.
    auth: ProviderAuth | None = None
    #: The AWS profile to sign with (else `AWS_PROFILE`, else `default`). Bedrock only.
    profile: str | None = None
    #: Plain text, or a reference the file can safely carry: `$ENV:NAME` reads the
    #: environment at startup, `$KEYRING:service/user` reads the OS keyring (needs
    #: `ramp[keyring]`). Resolved once in `ProviderRegistry.add`; `waive config` prints
    #: the reference, never a value. See ramp/config/secrets.py.
    api_key: str | None = None
    #: Bounds connecting and the wait for the first output of a turn (prefill).
    timeout: int = 120
    #: Longest silence tolerated once output has started. vLLM holds an array or
    #: object tool argument until it is complete and sends it as one chunk, so a
    #: large `patch` call is silent for its whole generation; bounding that with
    #: `timeout` killed every edit over ~2k tokens on a slow box.
    stall_timeout: int = 600
    streaming: bool = True
    # Optional override; normally discovered from /v1/models -> max_model_len.
    context_window: int | None = None

    @field_validator("url")
    @classmethod
    def _normalise_url(cls, value: str) -> str:
        return normalise_address(value)


class DiscoveryConfig(BaseModel):
    # Extra hosts to probe *in addition to* the kernel's neighbour table, which `waive
    # scan` reads for itself. It used to default to ["127.0.0.1"] and be the only source
    # of hosts, which made "scan the network" mean "scan this machine".
    scan_hosts: list[str] = Field(default_factory=list)
    # Ports worth a TCP connect. Long because the probe is a handshake against a host
    # already known to exist, so the marginal cost of another port is microseconds --
    # and a port that is not listed is a server that cannot be found at all.
    #   8000/8001 vLLM, llama.cpp · 11434/11435 Ollama · 1234 LM Studio · 1337 Jan
    #   30000 SGLang · 8080/8081/3000/5000/4000 the usual alternates · 7860 Gradio
    scan_ports: list[int] = Field(
        default_factory=lambda: [
            8000, 8001, 11434, 11435, 1234, 1337, 8080, 8081, 5000, 3000, 4000, 7860, 30000
        ]
    )
    ttl_seconds: int = 300
    probe_timeout: float = 2.0
    # While a session is open and idle, re-probe every provider this often, so a box
    # that went down is known before the next prompt rather than found by a request
    # that times out. 0 turns it off.
    refresh_seconds: int = 300


def _default_role_effort() -> dict[str, EffortLevel]:
    """See ModelConfig.role_effort. A function so mypy sees the Literal values."""
    return {"subagent": "low"}


#: The three routing roles, in the order a person is asked about them. Here rather than
#: in `provider/assign.py`, which is where they used to live, because `config` is a leaf
#: and everything else may import it -- the names were three literal tuples in this file
#: plus that definition, and a fourth copy was about to be written.
ROLES: tuple[str, ...] = ("main", "subagent", "mechanical")

#: Which roles each pre-`roles` key can reach through `ModelConfig.role_chain`'s
#: derivation. Consulted only to answer "is this key still read anywhere", so it lists
#: the roles a key *can* feed, not the one it wins for.
_LEGACY_SOURCES: dict[str, tuple[str, ...]] = {
    "default": ROLES,
    "fallback_chain": ROLES,
    "subagent": ("subagent",),
    "mechanical": ("mechanical",),
    "compaction_model": ("mechanical",),
}

#: The same keys as a flat tuple. `waive config migrate` works from what the *file*
#: names rather than what the model *sets*, so that `compaction_model: null` -- a key
#: doing nothing, under a comment explaining how it relates to a `default:` the
#: migration just removed -- goes with the rest of its dialect.
LEGACY_KEYS: tuple[str, ...] = tuple(_LEGACY_SOURCES)


class ModelConfig(BaseModel):
    default: str | None = None
    fallback_chain: list[str] = Field(default_factory=list)
    # Smaller/faster model used for compaction summaries; None -> use default.
    # Superseded by `mechanical`, and still read when that is unset.
    # How many times the whole provider chain is tried before a turn gives up. Each
    # extra pass waits with exponential backoff and jitter, and only happens when every
    # endpoint failed for a reason that might pass -- so on a healthy machine this costs
    # nothing. 1 disables retrying.
    retry_attempts: int = 3
    compaction_model: str | None = None
    # Where investigation runs. On a single-GPU box, subagents queue behind the agent you
    # are talking to; pointing them at a second endpoint gives real parallelism instead.
    # Measured on this hardware: aggregate throughput roughly triples from one concurrent
    # request to three and then flattens, while per-request latency doubles by eight.
    subagent: str | None = None
    # Compaction summaries, prompt suggestions -- throwaway text, not reasoning.
    mechanical: str | None = None
    # How *often* the model is allowed to think: off | low | hybrid | high.
    # Drives `enable_thinking`, which is absolute.
    reasoning: ReasoningMode = "hybrid"
    # How *hard* it thinks when it does: default | low | medium | high.
    #
    # Sent as `chat_template_kwargs.reasoning_effort` -- a Jinja template variable, not a
    # sampling parameter, and it does nothing at the top level of the request body.
    # Measured on Qwen3.8-27B at temperature 0: low produces 3,433 characters of
    # reasoning against a 9,425-character baseline, medium 5,284, high 9,216. `low` is
    # not a nudge; it removes about three quarters of it.
    #
    # `default` sends nothing, which on this model is the same as `high` but keeps ramp
    # out of the way of a template that spells the levels differently.
    reasoning_effort: EffortLevel = "default"
    # How much of the endpoint's advertised context window RAMP will *budget* against,
    # before any per-provider `context_window` override. 0 disables the cap (trust the
    # server's own `max_model_len` in full).
    #
    # Why it exists at all: `max_model_len` is the server's worst-case single-request
    # length in isolation. A client shares the box with every other client and cannot
    # see the current KV-cache headroom, so a request that fills the whole advertised
    # window can take the engine down when it lands next to another in-flight request
    # (a ~40k prompt + 16k `max_tokens` beside a ~20k decode faulted a single-GPU
    # vLLM engine in the field). Capping the *effective* window makes compaction fire
    # earlier and the derived `max_tokens` smaller, which bounds one request's memory
    # footprint regardless of how generous the server's ceiling is.
    #
    # Default 65,536: matches `RESPONSE_CAP` and the subagent selection floor -- the
    # codebase's standing "plenty for real work, small enough to share a box" number.
    # Below it the cap is a no-op (a 16k or 32k endpoint is untouched). Set 0, or a
    # larger number, or a per-provider `context_window`, to run a dedicated endpoint at
    # its full advertised window.
    # Unset: measure each local box's KV cache and fit within it (`registry._ceiling`),
    # falling back to 65,536 where the server does not say. A number is a hard cap; 0 is
    # none. It was a flat 65,536 for every local box, measured or not.
    context_window_cap: int | None = None
    # Ceiling on one response, reasoning included, and the room the context budget sets
    # aside for it. The request used to carry no `max_tokens` at all, so the server
    # applied its own default -- the whole remaining window, 262,144 tokens on the
    # primary box. At high effort this model will happily spend tens of thousands of them
    # reasoning and then be cut off mid-answer, which is the truncation risk that has to
    # be bounded per request because only the client knows what it can afford.
    #
    # 0 derives it from the window: a quarter, at least 16,384 and at most 65,536. A fixed
    # number cannot serve a 65,536-token endpoint and a 262,144-token one at once, and
    # long code writes are the case that breaks a small ceiling -- the largest recorded
    # `write_file` here needed about 12,113 tokens of arguments, and reasoning comes out
    # of the same budget. Set a number to override.
    max_response_tokens: int = 0
    # Ordered refs per role -- first is the primary, the rest are that role's own
    # fallbacks. Written by `waive scan --auto`, editable by hand.
    #
    #   roles:
    #     main:       [lan/Qwen3.8-27B-NVFP4, lan39/Qwen3.8-27B-AWQ-INT4]
    #     subagent:   [lan39/Qwen3.8-27B-AWQ-INT4, lan2/Qwen3.8-27B-NVFP4]
    #     mechanical: [lan2/Qwen3.8-27B-NVFP4]
    #
    # The single global `fallback_chain` above could not express this: a subagent whose
    # endpoint dies should land somewhere other than the orchestrator's own box, and
    # saying so needs a chain per role. Empty means "derive from the keys above", so a
    # config that predates this behaves exactly as it did.
    roles: dict[str, list[str]] = Field(default_factory=dict)
    # How hard each role thinks; unset roles use `reasoning_effort`. Ships with
    # `subagent: low` because a survey does not need deliberation and measured `low`
    # removes ~75% of reasoning output (see reasoning_effort above) -- and because
    # until 2026-09-01 subagents ignored the effort config entirely (they ran
    # dataclass defaults), so no existing config's expressed intent is overridden
    # by shipping a default here.
    role_effort: dict[str, EffortLevel] = Field(default_factory=_default_role_effort)

    def effort_for(self, role: str) -> EffortLevel:
        """Thinking depth for ``role``: its own entry, else the flat key."""
        return self.role_effort.get(role, self.reasoning_effort)

    def role_chain(self, role: str) -> list[str]:
        """Ordered refs for ``role``, falling back to the pre-`roles` keys.

        The derivation is what keeps old configs working: `subagent` has always meant
        "this ref, then the global fallback chain", and that is exactly a role chain
        with one entry and shared backups.
        """
        explicit = [ref for ref in self.roles.get(role, []) if ref]
        if explicit:
            return list(dict.fromkeys(explicit))

        primary = {
            "main": self.default,
            "subagent": self.subagent or self.default,
            "mechanical": self.mechanical or self.compaction_model or self.default,
        }.get(role, self.default)
        chain = [primary, *self.fallback_chain] if primary else list(self.fallback_chain)
        return list(dict.fromkeys(ref for ref in chain if ref))

    def primary(self, role: str) -> str | None:
        """The ref ``role`` actually runs on. **The one place that question is answered.**

        Every user-facing surface asked it for itself, and four of them asked
        `model.default` -- the pre-`roles` key, which `role_chain` above makes inert the
        moment `roles:` names that role. Measured on a real config: the TUI status bar
        rendered `unsloth--Qwen3.8-27B-NVFP4` while every turn ran `Qwen3.8-27B`, and
        `/model` marked as active a ref that appeared in no live chain. The name the user
        was shown had not been served by that box for weeks.

        The logic is one line and it already existed -- `Runtime._role_model`, at eight
        call sites. This is that method's body, moved somewhere `ramp/tui/` can reach
        without importing `ramp/cli/` (`docs/CURRENT.md` known debt 3: that dependency is
        already bidirectional). It lives on `ModelConfig` rather than `Runtime` because
        the TUI already holds a `Config` via `app.runtime.config` and needs no new import
        at all.

        Known debt 4 records model-ref splitting done four ways. Do not add a fifth: ask
        here, or ask `role_chain` for the whole order.
        """
        chain = self.role_chain(role)
        return chain[0] if chain else None

    def chains_with_primary(self, role: str, ref: str) -> dict[str, list[str]]:
        """Every role's chain, with ``ref`` moved to the front of ``role``'s.

        The shape `set_block(path, "model", "roles", ...)` wants, and the answer to
        "change one role, leave the other two exactly as they were". `providers add
        --role` worked this out inline; `/keep` and `/models <role>` need the same thing,
        and three copies of it would be three chances to drop a role by accident.

        A role whose chain comes out empty is left out rather than written as `[]`: an
        empty list pins the role to nothing, where an absent one falls back through
        `role_chain`'s derivation.
        """
        chains = {name: list(self.role_chain(name)) for name in ROLES}
        chains[role] = [ref, *(other for other in chains.get(role, []) if other != ref)]
        return {name: refs for name, refs in chains.items() if refs}

    def inert_legacy_keys(self) -> list[str]:
        """Legacy keys that are set and can no longer route anything, as complaints.

        Not the same question as `assign.stale_refs`, and the difference is the whole
        point. That one asks "does this route still work?"; `_all_refs` feeds it from
        `role_chain` alone, deliberately, because reporting a superseded ref as a broken
        route was a false alarm and "a diagnostic that reports non-problems teaches you
        to skim it". Correct -- and it left the other half unsaid. A superseded key is
        not a stale route, it is **dead ink**, and the remedy is not "fix this ref" but
        "these lines do nothing". On a real config the two inert keys named
        `unsloth--Qwen3.8-27B-NVFP4` and `qwen3.6-27b`, neither of which existed on any
        box any more, and nothing anywhere said so.

        Judged **per key, not per role**, because `model.default` can be dead for `main`
        while still routing `mechanical`. A key is only reported once every role whose
        legacy derivation could read it has an explicit `roles:` entry -- partially-read
        is still read, and complaining about it would be the false alarm again. With no
        `roles:` block at all this is empty: then the legacy keys *are* the routing.
        """
        findings: list[str] = []
        for key, roles in _LEGACY_SOURCES.items():
            if not getattr(self, key):
                continue
            still_routing = [role for role in roles if not self.roles.get(role)]
            if still_routing:
                continue
            covers = (
                f"model.roles.{roles[0]}"
                if len(roles) == 1
                else "model.roles covers every role that reads it"
            )
            findings.append(f"model.{key} -- {covers}")
        return findings

    @field_validator("roles")
    @classmethod
    def _validate_roles(cls, value: dict[str, list[str]]) -> dict[str, list[str]]:
        for role, refs in value.items():
            for ref in refs:
                if "/" not in ref:
                    raise ValueError(
                        f"model.roles.{role}: {ref!r} is not a provider/model reference"
                    )
        return value

    @field_validator("role_effort")
    @classmethod
    def _validate_role_effort(cls, value: dict[str, EffortLevel]) -> dict[str, EffortLevel]:
        # A typoed role must fail loudly: with `extra: "forbid"` everywhere else, a
        # key that silently does nothing would be the one exception.
        for role in value:
            if role not in ROLES:
                raise ValueError(
                    f"model.role_effort: unknown role {role!r} "
                    "(expected main, subagent or mechanical)"
                )
        return value


class PermissionRuleConfig(BaseModel):
    action: str
    policy: PermissionPolicy
    path_pattern: str | None = None


#: What plan mode may still write: the plan it is producing, and its own running notes.
#: Everything here is agent bookkeeping -- deleting any of it loses no user work -- which
#: is the test for adding a pattern. Globs are matched against the workdir-relative path.
DEFAULT_PLAN_NOTES: tuple[str, ...] = (
    "**/PLAN.md",
    "**/*.plan.md",
    "**/NOTES.md",
    "**/DEVLOG.md",
    "devlog/**",
    "logs/**",
    "**/*.log",
)


#: Paths no tool may read or write, in any mode. `!pattern` entries are exemptions.
#: `~/` is the user's home, `{ramp_home}` is ramp's state directory; `**/` matches at
#: any depth. A secret the model has read is a secret in the transcript, the archive
#: and every later request, which is why reads are refused as well as writes.
DEFAULT_PROTECTED_SECRETS: tuple[str, ...] = (
    "**/.env", "**/.env.*", "**/.envrc",
    "!**/.env.example", "!**/.env.sample", "!**/.env.template", "!**/.env.dist",
    "**/id_rsa", "**/id_ed25519", "**/id_ecdsa", "**/id_dsa",
    "~/.ssh/**", "~/.gnupg/**",
    "~/.aws/credentials", "~/.aws/config", "~/.netrc", "~/.docker/config.json",
    "~/.kube/config", "~/.config/gh/hosts.yml", "~/.git-credentials",
    "~/.npmrc", "~/.pypirc", "~/.pgpass",
)

#: Paths tools may read but never write: git internals (a hook is code that runs on
#: the next commit), ramp's own configuration and session database, shell startup
#: files (login-time code). Reading `.git/config` for `git remote -v` is legitimate.
DEFAULT_PROTECTED_GUARDED: tuple[str, ...] = (
    "**/.git/config", "**/.git/hooks/**", "**/.git/modules/**/hooks/**",
    "{ramp_home}/config.yaml", "{ramp_home}/profiles/*/config.yaml",
    "{ramp_home}/profiles/*/sessions.db*", "{ramp_home}/profiles/*/mcp_servers.yaml",
    "~/.gitconfig", "~/.bashrc", "~/.bash_profile", "~/.profile",
    "~/.zshrc", "~/.zshenv", "~/.zprofile",
)


#: The shell-risk finding kinds, spelled here so config validation needs nothing from
#: `ramp.permission` (config is the leaf). A test asserts this matches `FindingKind`.
FINDING_KINDS: tuple[str, ...] = (
    "destructive", "publishes", "fetches_and_executes", "protected_path",
    "env_injection", "opaque_shell", "catastrophic",
)


class PermissionConfig(BaseModel):
    mode: PermissionMode = "dev"
    rules: list[PermissionRuleConfig] = Field(default_factory=list)
    # Shell-risk findings that run without asking even where the policy is `auto`.
    # Empty means every finding asks -- except in AUTO mode, which asks only for
    # `catastrophic` and `protected_path` (`permission.findings.AUTO_ASKS`). `all` accepts
    # every ask-tier finding; the deny tier (pinned secret access) is never accepted.
    accept_findings: list[str] = Field(default_factory=list)
    # Restore the TUI's last mode per workspace on the next launch (never plan mode,
    # and never over an explicit --auto/--safe/--plan). Off: a mode is per session.
    remember_mode: bool = False
    # A second model reads every flagged shell command AUTO would run unasked, with the
    # task it serves. `veto`: it can refuse the command (the model is told why).
    # `advise`: its opinion is only recorded. Catastrophic questions show its opinion
    # either way. Runs on `reviewer_model`, else the mechanical role.
    reviewer: Literal["off", "veto", "advise"] = "off"
    reviewer_model: str | None = None

    @field_validator("accept_findings")
    @classmethod
    def _known_findings(cls, value: list[str]) -> list[str]:
        unknown = [v for v in value if v != "all" and v not in FINDING_KINDS]
        if unknown:
            raise ValueError(
                f"unknown finding kind(s) {unknown}; choose from {list(FINDING_KINDS)} or 'all'"
            )
        return value
    # Extra protected paths (secret tier: refused for reading and writing by every
    # tool and in shell commands, in every mode), and exemptions from the built-in set.
    protect: list[str] = Field(default_factory=list)
    unprotect: list[str] = Field(default_factory=list)
    # Files `write_file` and `patch` may still touch while plan mode is active. The
    # registry withholds every other mutating tool; these two stay for exactly this list.
    plan_notes: list[str] = Field(default_factory=lambda: list(DEFAULT_PLAN_NOTES))


class AgentConfig(BaseModel):
    max_iterations: int = 50
    # How many extra blocks of `max_iterations` a turn may earn by asking. Three turns of
    # one real session hit the ceiling and had to be restarted by hand with "continue".
    max_extensions: int = 2
    # Whether a run with nobody watching may extend itself. Off, so cron jobs and evals
    # stay bounded and reproducible; the interactive surfaces turn it on.
    auto_extend: bool = False
    # Warm the model server's prompt-prefix cache when a session opens, by sending the
    # system prompt and tool schemas once with a one-token reply. `auto`: local
    # endpoints only, because a hosted call costs money.
    prewarm: Literal["auto", "on", "off"] = "auto"
    # Run lengths that earn a loop-hygiene reminder, ascending. A list rather than one
    # number because the reminder escalates: the first is a short nudge, the rest name
    # the tool, the run length and the arguments. Nothing is ever vetoed on the strength
    # of these -- they are advice to the model, not a limit.
    doom_thresholds: list[int] = Field(default_factory=lambda: [3, 5, 8])
    # Superseded by `doom_thresholds`, still read so an existing config keeps working: a
    # config key that silently stops being honoured is worse than one renamed loudly.
    doom_threshold: int | None = None
    # 8, not 5, because 8 is what has actually been running: the value was declared
    # here, documented in `waive config`, and passed to nothing, so the detector always
    # used its own default. Wiring it at 5 would silently narrow the window and make
    # detection less sensitive than it has been all along.
    doom_window: int = 8
    compaction_threshold: float = 0.85
    # Old tool output is sent as a one-line stub past this share of the budget, which
    # sits below `compaction_threshold` so a session sheds bulk before it has to
    # summarise. 0 disables it. Every stub names `session_search`, and the original
    # content is never touched.
    demote_threshold: float = 0.6
    # Only results and call arguments at least this large. Measured on a real store:
    # 37% of tool results are over 2,000 chars and they hold 84% of the bytes.
    demote_min_chars: int = 2_000
    # A pass must reclaim at least this many tokens to be worth running. Rewriting
    # history ends the provider's cached prefix, so a small saving costs more than it
    # returns; after a pass the transcript must grow past the trigger again.
    demote_min_reclaim_tokens: int = 2_000

    @property
    def doom_chain(self) -> tuple[int, ...]:
        """The thresholds actually in force, honouring the superseded single key."""
        if self.doom_threshold is not None:
            return (self.doom_threshold,)
        return tuple(sorted({t for t in self.doom_thresholds if t >= 2}))

    # Reserve headroom so a compaction summary itself cannot overflow the window.
    compaction_reserve_tokens: int = 4096
    max_parallel_tools: int = 4
    # Subagents are bounded harder than the parent, but exploring a large codebase
    # legitimately takes steps -- too tight and every subagent ends on its cap.
    subagent_max_iterations: int = 30
    # Subagents investigating at once. 3 is not arbitrary: measured on a single-GPU
    # vLLM box, aggregate throughput roughly triples from one concurrent request to
    # three and then flattens, while per-request latency doubles by eight. Past the knee
    # you buy throughput by making every individual request slower, which is the wrong
    # trade while someone is waiting.
    max_subagents: int = 3
    # How long one subagent may run before it is abandoned. Was hardcoded at 600s and
    # never passed, which meant a wedged subagent held the parent for ten minutes.
    delegate_timeout: float = 300.0
    checkpoint_enabled: bool = True


class HookConfig(BaseModel):
    event: str
    command: str
    tools: list[str] = Field(default_factory=list)
    block_on_failure: bool = False
    timeout: float = 30.0


class ToolConfig(BaseModel):
    # Sized against the measured window, not a guess. 8192 was 0.78% of the 262k
    # context this runs on, so every source file over ~200 lines was spilled and the
    # model saw a fixed 2,742 characters of it -- 5% of a 1,200-line file. `read_file`
    # already caps at 500 lines, which is ~20k chars of typical source; this needs to
    # clear that with room, not sit a quarter of the way below it.
    max_result_chars: int = 32_000
    check_ttl_seconds: float = 30.0
    check_grace_seconds: float = 60.0
    # How long the first request of a session waits for a background MCP connect. The
    # tool array is part of the cached prompt prefix, so a server that lands one second
    # LATE costs the whole session's reuse: measured live on 2026-09-11, three fresh
    # sessions each changed their tool set between request 1 and request 2 and reused
    # nothing, while a session whose array was constant reused 98% on every request.
    # Bounded because connecting is not a startup dependency -- a dead server once held
    # the TUI black for 30.2 of a 30.4-second launch, which is why the connect is in the
    # background at all. 0 disables the wait and restores the race.
    mcp_startup_wait: float = 3.0
    disabled: list[str] = Field(default_factory=list)
    # Toolset groups to enable. Empty means every tool (see tool/packs.py).
    packs: list[str] = Field(default_factory=list)


class TerminalConfig(BaseModel):
    default_timeout: int = 120
    max_timeout: int = 600
    max_output_bytes: int = 1024 * 1024
    persist_env: bool = True
    #: What the agent's shell, MCP servers and hooks may see of ramp's environment
    #: beyond the base allowlist. Exact names always pass; globs skip secret-shaped
    #: names; `!NAME` removes a base name; `all` inherits everything, as before 2026-09.
    env_passthrough: list[str] | Literal["all"] = []


#: Spelled here so config stays the leaf; `sandbox/proxy.DEFAULT_ALLOW` is the same
#: list and a test keeps them equal.
_DEFAULT_ALLOW: tuple[str, ...] = (
    "pypi.org", "files.pythonhosted.org",
    "registry.npmjs.org", "registry.yarnpkg.com",
    "github.com", "*.github.com", "*.githubusercontent.com", "codeload.github.com",
    "gitlab.com",
    "crates.io", "index.crates.io", "static.crates.io",
    "proxy.golang.org", "sum.golang.org",
    "rubygems.org", "repo.maven.apache.org", "repo1.maven.org",
)


class LanguageServerConfig(BaseModel):
    name: str
    command: list[str]
    suffixes: list[str]
    language: str = ""


class CodeIntelConfig(BaseModel):
    #: Extra language servers for `code_intel`, tried before the built-in list
    #: (`file/lsp.DEFAULT_SERVERS`). Each runs over stdio, e.g.
    #: `{name: pyright, command: [pyright-langserver, --stdio], suffixes: [.py]}` --
    #: though Python and JS/TS are answered without one.
    servers: list[LanguageServerConfig] = Field(default_factory=list)
    #: A ranked map of the repository's definitions in the system prompt, about 4% of
    #: the window (`context/repomap.py`). Built once per session.
    repo_map: bool = True


class CompatConfig(BaseModel):
    """Reading other agents' configuration as ramp's own."""

    #: Claude Code `settings.json` hooks. `none` (default): ignored. `user`: the user's
    #: own `~/.claude/settings.json`. `user+project`: also a project's
    #: `.claude/settings.json` and `settings.local.json` -- code a cloned repository
    #: brings, which is why only the user's own config may turn it on.
    claude_hooks: Literal["none", "user", "user+project"] = "none"


class ContainerConfig(BaseModel):
    #: The image the sandbox container runs. Required for `sandbox.backend: container`:
    #: it decides which toolchain the model's commands get.
    image: str | None = None
    runtime: Literal["auto", "docker", "podman"] = "auto"
    #: Extra `run` arguments, e.g. `["--network", "none"]` or `["--memory", "8g"]`.
    args: list[str] = Field(default_factory=list)


class SandboxConfig(BaseModel):
    """OS confinement for the model's shell commands (`ramp/sandbox/`). `auto` uses
    bubblewrap on Linux and sandbox-exec on macOS when they can run, and none
    otherwise; naming a backend makes an unusable one an error. Only the user's own
    config may set any of this (`config/trust.py`)."""

    backend: Literal["auto", "bwrap", "seatbelt", "container", "none"] = "auto"
    #: Extra paths the sandboxed shell may write, beyond the workspace, scratch, temp
    #: and the tool caches that exist (`sandbox/policy.CACHE_DIRS`).
    writable: list[str] = Field(default_factory=list)
    container: ContainerConfig = Field(default_factory=ContainerConfig)
    #: `open`: the sandbox shares the host's network. `allowlist` (bwrap): the command
    #: gets its own network namespace and reaches out only through ramp's proxy, to
    #: the hosts in `network_allow`. Each command then has its own loopback, so a
    #: background server is not reachable from a later command.
    network: Literal["open", "allowlist"] = "open"
    #: Hosts an `allowlist` sandbox may reach: `example.com`, `*.example.com`, `*`.
    #: The default is package registries and git hosts.
    network_allow: list[str] = Field(default_factory=lambda: list(_DEFAULT_ALLOW))


#: The Sorted instance ramp ships pointed at, run by ramp's author. Not local: a query
#: sent here leaves the machine, which is why the first one asks (`WebConfig.consent`).
DEFAULT_WEB_URL = "https://waive.online/sorted"


class WebConfig(BaseModel):
    """Live web access through Sorted.

    `url` may name any Sorted instance. For a different engine, set `enabled` false
    and add a search MCP server (`waive mcp add`).
    """

    enabled: bool = True
    url: str = DEFAULT_WEB_URL
    timeout: float = 15.0
    #: Whether queries may go to the shipped default instance, a third party. Unset
    #: means ask on first use; `allow` or `deny` is the answer, written here by "Always
    #: this". A `url` of your own never asks: you chose where queries go.
    consent: Literal["allow", "deny"] | None = None


class TelemetryConfig(BaseModel):
    #: Where spans and events go: `jsonl` (a file under the ramp home), `log` (the
    #: log, for `logging.format: json` pipelines), `otlp` (needs `ramp[otel]`). Empty
    #: means measured and discarded.
    sinks: list[Literal["jsonl", "log", "otlp"]] = Field(default_factory=list)
    jsonl_path: Path | None = None
    otlp_endpoint: str | None = None
    otlp_headers: dict[str, str] = Field(default_factory=dict)


class LoggingConfig(BaseModel):
    #: `json`: one object per line with the fields a pipeline wants, still redacted.
    format: Literal["text", "json"] = "text"


class MemoryConfig(BaseModel):
    #: Characters of memory rendered into every prompt. Past it the *newest* entries
    #: are cut -- `MemoryStore.render` keeps the top of the file -- and `waive memory
    #: list` says what the model never sees. ~250 tokens per thousand characters.
    budget: int = 4000
    #: As a session closes, ask the mechanical model for durable facts and skill
    #: proposals worth keeping. Off because it costs one completion per session.
    distill_on_end: bool = False


class SecurityConfig(BaseModel):
    # Replace credential-shaped values in tool output with a «redacted:…» marker before
    # they are stored or shown to the model. The store is what the model re-reads every
    # iteration, so "redact before storing" and "redact what the model sees" are the
    # same act. Ramp's own configured keys are masked regardless of this switch.
    redact_tool_results: bool = True


ArchiveDetail = Literal["simple", "advanced"]


class ArchiveConfig(BaseModel):
    """Conversations mirrored into a git repo you own.

    Off by default, and local-only until you set a remote: this copies everything ramp
    has ever seen -- pasted files, terminal output, keys the model echoed back -- into a
    directory whose whole purpose is to be pushed somewhere else.
    """

    enabled: bool = False
    # simple = the conversation, the way you would read it back.
    # advanced = everything: reasoning traces, tool calls, token counts, the messages
    # compaction hid, and the subagents' own transcripts. Simple is for people,
    # advanced is what you would train on.
    detail: ArchiveDetail = "advanced"
    # Kept out of the profile directory: it is a git repo you push and back up, and
    # several profiles may point at one archive.
    path: Path = Path("~/.ramp/archive")
    # A git remote URL, or empty for local-only. Never embed a token -- `waive config`
    # prints this verbatim.
    remote: str = ""
    branch: str = "main"
    # Separate from `remote` on purpose: committing locally is cheap and reversible,
    # pushing is neither.
    push: bool = False
    # Export when a session opens and again when it closes, rather than only on demand.
    auto: bool = True
    # Flush again this often in a long-lived TUI; 0 disables. Open-and-close alone loses
    # a day's work if the terminal is killed rather than quit. Declared, documented in
    # `waive config`, and read by nothing at all until the flush loop was written: a
    # ten-hour session was simply absent from the archive for its whole life.
    interval_seconds: int = 900
    # Look for credential-shaped strings and report them. It never blocks a commit --
    # it is a sieve, not a boundary.
    scan_secrets: bool = True
    # Used as `git -c user.name=... -c user.email=...`, so the archive never depends on
    # or modifies your global git identity.
    author: str = "ramp <ramp@localhost>"


class SkillConfig(BaseModel):
    # Extra directories to read skills from, beyond the project and profile dirs.
    # Point this at ~/.claude/skills, ~/.openclaw/skills, or any corpus on disk.
    paths: list[Path] = Field(default_factory=list)
    # How much of the system prompt the skill index may occupy. Past this the index
    # degrades to bare names rather than dropping skills the model would never then ask
    # for -- but names alone lose the routing signal, so the default is sized for the
    # real case rather than the packaged one: ~31 shipped skills plus a user corpus of
    # a dozen came to 3.1 KB, which the first default of 2500 silently truncated.
    # 6000: 44 shipped skills at short descriptions take ~3.5 KB (~900 tokens); this
    # leaves the full tier room for the user's own before the index degrades.
    index_budget: int = 6000
    #: Apply distilled skill proposals as they are made instead of staging them for
    #: `waive skills review`. Off: a procedure the next session will trust deserves a look.
    auto_apply_proposals: bool = False


class TuiConfig(BaseModel):
    theme: str = "dark"
    show_tokens: bool = True
    show_reasoning: bool = True
    # After a turn, ask the model what to suggest typing next. One small extra call per
    # turn, so it is a switch.
    suggest_next: bool = True
    # How much room the transcript is given. "auto" follows the terminal height, so a
    # split pane tightens up on its own and going full screen relaxes again.
    density: Literal["compact", "normal", "airy", "auto"] = "auto"


class Config(BaseModel):
    model: ModelConfig = Field(default_factory=ModelConfig)
    providers: list[ProviderConfig] = Field(default_factory=list)
    discovery: DiscoveryConfig = Field(default_factory=DiscoveryConfig)
    permission: PermissionConfig = Field(default_factory=PermissionConfig)
    agent: AgentConfig = Field(default_factory=AgentConfig)
    tool: ToolConfig = Field(default_factory=ToolConfig)
    hooks: list[HookConfig] = Field(default_factory=list)
    terminal: TerminalConfig = Field(default_factory=TerminalConfig)
    sandbox: SandboxConfig = Field(default_factory=SandboxConfig)
    compat: CompatConfig = Field(default_factory=CompatConfig)
    code_intel: CodeIntelConfig = Field(default_factory=CodeIntelConfig)
    skills: SkillConfig = Field(default_factory=SkillConfig)
    web: WebConfig = Field(default_factory=WebConfig)
    tui: TuiConfig = Field(default_factory=TuiConfig)
    archive: ArchiveConfig = Field(default_factory=ArchiveConfig)
    security: SecurityConfig = Field(default_factory=SecurityConfig)
    memory: MemoryConfig = Field(default_factory=MemoryConfig)
    telemetry: TelemetryConfig = Field(default_factory=TelemetryConfig)
    logging: LoggingConfig = Field(default_factory=LoggingConfig)

    profile: str = "default"
    workdir: Path | None = None

    model_config = {"extra": "forbid"}

    def provider_by_name(self, name: str) -> ProviderConfig | None:
        return next((p for p in self.providers if p.name == name), None)

    def resolve_model_ref(self, ref: str) -> tuple[str, str]:
        """Split a ``provider/model`` reference.

        Model IDs frequently contain slashes (``/app/models/unsloth--Qwen3.8-27B``),
        so only the first segment is treated as the provider name.
        """
        provider, sep, model = ref.partition("/")
        if not sep:
            raise ValueError(f"model reference {ref!r} must be 'provider/model'")
        return provider, model
