# Roadmap

Where ramp stands against Claude Code, OpenCode, Hermes Agent (Nous Research) and
DeepSeek Harness (`dsh`), and the ordered work to meet or pass them. Written 2026-11-02
from a read of this repo and of each competitor's public docs; `docs/CURRENT.md` stays
the record of what is built.

## Where ramp stands

| Capability | ramp | Claude Code | OpenCode | Hermes Agent | DeepSeek dsh |
|---|---|---|---|---|---|
| Local models first-class | ✓ | ✗ | ✓ | ✓ | partial |
| LAN discovery + role assignment | ✓ (unique) | ✗ | ✗ | ✗ | ✗ |
| Fallback chains | ✓ | via gateway | ? | ✓ | ? |
| OS sandbox for shell | ✓ (bwrap · Seatbelt · container) | ✓ | ✗ | ✓ (containers) | partial |
| Subagents in git worktrees by default | ✓ | opt-in | ✗ | opt-in | experimental |
| Checkpoints every turn | ✓ (whole tree) | ✓ | ✓ | opt-in | ? |
| IDE surfaces | ✗ | ✓ | ✓ | ACP | community |
| SDK | ✗ | ✓ | ✓ | partial | ✓ |
| Managed / enterprise policy | ✗ | ✓ | partial | ✗ | ✗ |
| Repo config gated until trusted | ✓ | partial | ? | ? | ? |
| Published harness benchmarks | ✗ | ? | ? | ✗ | ✗ |

**Ahead on:** LAN discovery and role assignment, server-reported context windows,
whole-tree checkpoints every turn, writer worktrees by default, `goal --metric`, trust
gating. **Behind on:** IDE, SDK, managed policy, CI/PR bots, MCP
completeness, general LSP, benchmarks, distribution. **Thesis:** close reach gaps through
standard protocols (ACP, LSP, MCP, an SDK), then go past the field on what local fleets
allow for free: a reviewer model, judge models, best-of-N attempts.

## Done

- **Phase 1 — AUTO means AUTO.** AUTO asks only before catastrophic actions; a mode
  switch answers waiting questions; prompts say why; MCP grants keyed per tool;
  `permission.remember_mode`. (See CHANGELOG, Unreleased.)
- **Phase 2 — reliability core, first pass.** Mid-stream retry; journal rows always
  settle; crash recovery tells the model; writer waves and patch landing serialised;
  dependency dirs linked into worktrees; stale worktree sweep; tool-call JSON repair and
  text-call recovery; unique call ids.
- **Phase 3a — sandbox.** bubblewrap (Linux) and Seatbelt (macOS) by default where they
  run, a docker/podman container backend opt-in; writes confined, secrets hidden, git
  config and hooks read-only, host pids and network shared. The egress allowlist
  (`sandbox.network: allowlist`) followed. **Still open in Phase 3:** the allowlist for
  the container and macOS backends, an SSH runner with remote files, Landlock as a
  fallback where bwrap cannot run, and sandbox-aware checkpoints.
- **Still open from Phase 2:** explicit store transactions and a write lock (compaction's
  summary insert and hide are two commits on one shared connection), real schema
  migrations (`SCHEMA_VERSION` is written, never read), doom-loop state that persists
  across the turns of a goal run.

## Phase 3 — Sandbox: make AUTO safe to leave alone (top gap vs Claude Code and Hermes)
1. A new `ramp/sandbox/` package with backends selected by `sandbox.backend: auto|bwrap|landlock|seatbelt|container|none`:
   - **Linux:** bubblewrap. The workspace is mounted read-write; `~`, `/etc` and system directories are
     read-only; `$HOME` secrets are hidden (reusing the protected-path list); a private `/tmp`. Landlock is
     the fallback when bwrap is missing.
   - **macOS:** a `sandbox-exec` profile that mirrors the bwrap rules.
   - **Container:** a podman or docker image with the workspace bind-mounted and `--cap-drop ALL`, plus
     remote and SSH runners. This matches Hermes's backends.
2. **Network:** an egress proxy with a domain allowlist (`sandbox.network.allow`). In the sandbox the
   network is off by default, and allowed domains are added per project.
3. **Wiring:** `terminal/foreground.py`, `terminal/background.py` and `terminal/pty.py` run commands
   through the backend. `doctor` reports which backend is active.
4. **Policy coupling:**
   - In AUTO with a sandbox active, the `publishes` and `fetch-and-run` findings are handled by the
     network policy rather than prompts.
   - In AUTO with no sandbox, the first turn shows a one-time banner saying so.
   - `--yolo` is not needed; AUTO plus a sandbox is the safe "never ask".

---

## Phase 4 — What production teams need
(Admin-managed policy and audit/cost are deferred; see "Deferred" below.)
1. **CI and GitHub:**
   - A `ramp-action` GitHub Action and a GitLab template running `ramp run --json` in a container sandbox.
   - `ramp review <pr>` posts inline review comments.
   - `ramp fix-ci` works from failing logs.
2. **SDK and stable protocol:**
   - A versioned event schema (`schema_version` plus explicit wire DTOs instead of `asdict`,
     `session/events.py:214`).
   - A public `ramp.sdk` (`Session`, `run()`, `stream()`, tool registration).
   - `ramp serve`, a long-lived daemon speaking JSON-RPC over a socket (this replaces one `asyncio.run` per
     command).
   - Light dependencies: `playwright` becomes an extra (`ramp[browser]`).
3. **IDE:**
   - An ACP server (`ramp acp`) on top of `ramp serve`. That gives Zed and JetBrains (via ACP) and the VS
     Code ACP clients without separate plugins.
   - A thin VS Code extension later, for diffs and approvals.
4. **Distribution:** a PyPI name (for example `ramp-agent`), `uv tool install` and Homebrew recipes, a docs
   site generated from the `examples/` corpus, a public repo, and a stability and semver policy.
5. **Multi-user:** shared sessions over `ramp serve` with per-user identity; SSO only through the managed
   gateway (OIDC header passthrough). This comes after the rest.

---

## Phase 5 — Reach and depth of the agent
1. **A general LSP client** (`file/code_intel.py`) speaking LSP to whatever servers are installed
   (pyright, gopls, rust-analyzer, jdtls, clangd), with jedi and TS kept as zero-install fallbacks.
   Diagnostics after edits for every language with a server.
2. **Repo map and semantic search:** a tree-sitter symbol map (an aider-style ranked repo map) in the
   context builder, plus an optional embedding index served by the fleet's own embedding model on the
   `mechanical` role.
3. **MCP completeness** (`ramp/mcp/`): resources, prompts, sampling (routed to a fleet role), roots,
   elicitation, `list_changed`, and legacy SSE.
4. **Hooks parity** (`tool/hooks.py`): hooks may rewrite arguments, return allow/deny/ask decisions, and
   receive SubagentStop, Notification, PreCompact and SessionEnd events. Read Claude Code and Codex hook
   formats as well (as dsh does).
5. **Plugins:** a light bundle format (skills, hooks, MCP servers and commands in one directory, with a
   manifest), installed through the existing skill guard and `ramp trust`. No marketplace server; install
   from git URLs.
6. **Windows:** a native PowerShell terminal backend once the sandbox abstraction exists.

---

## Phase 6 — Measure it, so "better" is a number
1. **A real eval corpus:**
   - SWE-bench Verified and Lite subsets, and Terminal-Bench 2.0 through the Harbor adapter.
   - Real tasks mined from the session store's failure modes: `delegate` fails 47%, `code_intel` 40%,
     `terminal` 11%.
   - Record model, quantisation and endpoint per run (today every run says "(config default)").
2. **Nightly CI evals** against a pinned local model (self-hosted runner), with alerts on regressions.
3. **Publish results** for ramp plus Qwen/GLM/DeepSeek local models next to the same models in OpenCode
   and Hermes. That is the honest head-to-head none of the competitors publish.
4. **Refresh the debt record.** The "Known debt" list in `docs/CURRENT.md` is stale: `cli/main.py` is now
   3,765 lines against the 1,793 recorded. Add a gate that fails when a recorded number drifts more than
   20%.

---

## Phase 7 — Go beyond the competitors (local-fleet advantages)
1. **Reviewer model for AUTO, on your own hardware:**
   - Claude Code's and Hermes's smart approvals cost API calls; ramp can put a free LAN model in the
     reviewer role.
   - It sees each catastrophic or flagged action with its context and can veto, escalate or approve. That
     lets AUTO stay silent even more safely.
2. **Best-of-N in worktrees:** run N writer subagents on N boxes, pick the winner with tests, `--until` or
   `--metric`, and apply only that patch. The worktrees and metric loop already exist; this is mostly
   orchestration.
3. **Speculative routing:** a small fast model drafts and the main model verifies or edits. Role assignment
   from `ramp setup` picks the pair automatically.
4. **Checkpoints of everything:** extend checkpoints to cover the side effects the sandbox can see,
   including writes outside the workspace inside the overlay, which neither Claude Code nor OpenCode can
   undo.

---

## Architecture work alongside the phases
- Move the composition root out of `cli/` into `ramp/app/` (`Runtime`, mode dial), breaking the
  `cli <-> tui` cycle (`cli/main.py:521,581`, `tui/app.py:40`).
- Split `cli/main.py` into a command per module.
- Merge the three "is this safe" lists (`loop.READ_ONLY_TOOLS`, `tool.mutates`, `permission_action`)
  into one tool attribute.
- Remove the four superseded config keys through `config/migrate.py`.
- Replace the process-wide registries (`tool/registry.py:499`, `util/secrets.py:73`, `telemetry.py:247`)
  with instances owned by the runtime. This is needed for `ramp serve` with multiple sessions.

## Order and sizing
1. Phase 1: ships first, small.
2. Phase 2: reliability, medium.
3. Phase 3: sandbox, medium-large.
4. Phase 6.1–6.2: needed to prove everything after it.
5. Phase 4.2: SDK, schema and serve, which unblock IDE, ACP and CI.
6. Phase 4: the rest of the team work.
7. Phase 5.
8. Phase 7.

Each phase lands as its own PR series.

## Deferred
1. **Admin-managed policy:**
   - A new top layer, `/etc/ramp/managed.yaml` (or `RAMP_MANAGED_CONFIG`), that no other layer can
     override. It can lock or deny modes, force a sandbox backend, pin providers, deny tools or MCP
     servers, and require audit export.
   - Fix the layer order so CLI flags outrank environment variables (`config/loader.py:5-13,39`).
2. **Audit and cost:**
   - Stream the audit to a JSONL file, syslog or OTLP, signed with a hash chain so tampering shows.
   - Add `user`, `team` and `repo` attributes to telemetry spans (`ramp/telemetry.py`).
   - A price table per provider, so `ramp usage` shows dollars for hosted fallbacks.

