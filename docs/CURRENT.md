# Waive — what is actually built

*The delta document. `ARCH.md` is the frozen 2026-08 design; this file records where
the build deviated, why, and what debt is known and deliberately unpaid. Amend this
file, never the spec. Scorecard re-measured 2026-10-13; the 2026-08-27 three-way audit
still stands for the deviations, not the counts.*

## Scorecard

| Measure | Value |
|---|---|
| ARCH pattern-table rows implemented | **43 / 50** (5 partial, 2 absent — all listed below) |
| Source | 48,935 LOC, 182 files (excl. vendored `ramp/skills/`; re-measured 2026-10-13) |
| Tests | 4,448 hermetic + 18 opt-in live, 137 `test_*.py` modules; random order; both 3.11 and 3.12 in CI |
| Built-in tools | 21 · slash commands 25 · CLI commands 21 top-level + 34 in eight groups · config keys 83 · packaged skills 41 · examples 18 indexed |
| Demonstrated capability | a 23k-line TypeScript/Three.js game, 317 passing vitest specs, built over 8 days at a 4.2% tool-error rate |
| Evals | 13-task canary in `evals/`, graded on tool errors and requests as well as the result; last full run 2026-10-26 (`evals/results.jsonl`). Not a benchmark. |

## Deliberate deviations from ARCH.md

Each of these is an improvement discovered during the build, not drift. The reasons are
one line here; the full arguments live as comments at the named sites.

- **Doom loop is advisory, never a veto** (ARCH #11 specified escalation-to-user).
  Edit/re-check/edit repeats commands by necessity; blocking an autonomous run on a
  human answer was the wrong instrument. `agent/doom_loop.py`, invariant 16.
- **Recovery reports interrupted calls, never replays them** (ARCH #9 specified
  replay). A half-finished write may already have landed. `agent/loop.py:157`.
  The inbox's `promote()`/`promoted_at` concept went with it.
- **Memory is markdown files, not SQLite rows** (ARCH #19). Human-editable beats
  queryable for facts a human curates. `context/memory.py`.
- **Shell state persists via a dump file, not fd 3/4** (ARCH #30). `terminal/env.py`.
- **The actor lives in `session/`, the inbox in `session/store.py`** — ARCH placed
  both in `agent/`. State belongs beside its store.
- **Permission presets live in `config/preset.py`**, not `permission/` — they are
  config, and gained a fourth preset (`plan`) plus a `network` action.
- **`cli/runtime.py` is the composition root.** ARCH named none; every wiring bug this
  project has records the cost of leaving that implicit.
- **`error/escalation.py` was deleted, not built** (ARCH #41): constructed at four
  sites, handed handlers, and `ask` was never called — a half-wired mechanism is worse
  than a missing one (`scripts/uncalled.py` exists because of it).
- **Six unspecified tables** (`meta`, `checkpoints`, `message_flags`,
  `compaction_runs`, `request_facts`, `archive_state`) — evolution is by new table
  only; `CREATE TABLE IF NOT EXISTS` re-runs on open and there is no ALTER path.
- **The plan → action handoff** (never in ARCH.md; designed 2026-08-29): the
  `exit_plan` tool + `PlanHandler` wired at the composition root; approval lands on
  the remembered pre-plan mode, seeds todos from the plan's checkboxes, writes
  PLAN.md, checkpoints, and injects the plan per-turn until done. Headless:
  `waive run --plan [--execute]`. See `ramp/agent/plan.py`.
- **A provider has two timeouts, not one** (2026-09-06; ARCH's `Endpoint` had a single
  `timeout`). `timeout` bounds connecting and the wait for a turn's first output;
  `stall_timeout` (default 600) bounds silence once output is flowing. vLLM holds an
  array- or object-typed tool argument until it is complete and sends it as one chunk,
  so a large `patch` is silent for its whole generation, and the single bound killed
  every edit over ~2k tokens on a slow box -- after output had started, where the
  chain cannot fail over. `provider/endpoint.py:_generation_timeout`,
  `tests/test_endpoint_timeouts.py`.
- **A session scratch directory** (2026-09-06; not in ARCH). The one place to write
  outside the workspace, under the cache dir, shared with subagents, named in the
  frozen prompt, pruned whole by age. Working notes and probe scripts had been going
  into the user's tree. The prompt states why (survives compaction; large results and
  subagent answers travel by path), gated on the directory existing; the summariser is
  told to keep scratch paths verbatim; scratch writes are not "changed files".
  `Runtime.scratch_dir_for`, `tests/test_scratch.py`, `tests/test_context.py`.
- **Tool calls run in waves, not all at once** (2026-09-06; ARCH #12 said parallel).
  Non-mutating calls overlap; a mutating call runs alone in the model's order. A shell
  write followed by a read of the same file raced. `AgentLoop._waves`.
- **Unspecified packages that earned their place:** `archive/` (git conversation
  mirror), `browser/` (persistent Playwright session), plus ~47 module files the spec
  never named — the pattern table is the contract, not the file list.

## Partial and absent, honestly

- **#8 MCP — stdio and streamable HTTP** (since 2026-09-07); the legacy SSE transport
  is not implemented.
- **#18 — no epoch tracking.** `session/budget.py` owns "does it fit" instead.
- **#25 fuzzy patch — 7 of 9 strategies, plus `shifted-indent`, which ARCH did not name.** Line-ending normalisation is handled by
  `TextForm` upstream; comment-only matching was judged unworkable and deleted.
- **#39 — 16 of 17 error kinds.** `BEHAVIOR_UNSUPPORTED` was never added. Eight of
  the sixteen have no raise site in `ramp/` and live in `UNUSED_TOOL_ERROR_KINDS`.
  Do not invent a producer so the set is empty; add a raise where the failure
  actually happens, then take the kind out of the set.
- **#49 session-scoped tool availability — used, not fully used.**
  `available(context)` gates plan mode, missing handlers, hard-denied permission
  actions, and `web.enabled` / `web.consent: deny`. Browser's `check_fn` hides the
  tool when Playwright or Chromium is missing. Mid-session pack switching remains
  unused.
- **#50 persistent async loops — absent.** One `asyncio.run` per CLI command. Nothing
  has needed the loop to outlive a command.
- **The plugin rung — struck.** The ladder is skill → MCP → CLI → core tool. MCP
  covers what plugins would have done; a fifth mechanism is a fifth thing to keep
  correct.

## Limits we are not closing

These were listed as product gaps. They stay closed by decision, not by accident.

- **PyPI.** The name `ramp` is taken. GitHub tags ship the wheel; Trusted Publishing
  waits on a distribution name (`PYPI_PACKAGE`). The CLI entry point stays `ramp`.
- **A rewrite in Rust or TypeScript.** The harness is Python with the invariant suite
  that made it. A rewrite throws that away.
- **Desktop or web UI.** The loop already publishes typed events; `waive run --json`
  is the second renderer. A GUI is a new product.
- **Legacy MCP SSE.** stdio and streamable HTTP are implemented. SSE is the old
  transport.
- **Native Windows.** The shell tool needs a POSIX pty. Doctor fails native Windows
  and names WSL.
- **Bundled git/ripgrep.** Doctor names the install command. Shipping binaries is a
  supply-chain surface.

## Known debt (measured 2026-08-27, deliberately unfixed)

Recorded so the drift is on the books; the decision to leave code untouched was
explicit. The gates (`deadcode`/`duplication`/`uncalled`) pass — these are the shapes
they structurally cannot see.

1. ~~**"How many chars per token" answered twice**~~ — closed 2026-10-13:
   `cli/runtime.py` imports `ESTIMATE_CHARS_PER_TOKEN` from `session/context.py`.
2. **"Does this fit" answered in two units**: `session/budget.py` in tokens (the
   stated one place) vs `cli/runtime.py:_summary_budget` in characters — the latter's
   own comment names the risk while creating it. The divisor is now shared.
3. **The mode dial lives in `tui/modes.py`** and headless code imports it
   (`cli/main.py:278`); `cli` ↔ `tui` is a bidirectional dependency broken by
   deferred imports rather than by design. 91% of all function-body `ramp.*` imports
   sit in `cli/main.py` (37) and `tui/commands.py` (33).
4. **Model-ref splitting done four ways**: `config/schema.py:resolve_model_ref` is
   the stated one place; `provider/registry.py:305`, `provider/assign.py:315` do
   their own `partition("/")`; three sites do `rsplit("/", 1)[-1]`.
5. ~~**`SPILL_THRESHOLD` vs `tool.max_result_chars`**~~ — closed 2026-10-16:
   `skill` and `web_fetch` pass `context.max_result_chars` the way `registry._bound`
   already did. `SPILL_THRESHOLD` stays the default when a caller does not pass a
   limit.
6. ~~**`delete` permission action is unreachable**~~ — closed 2026-10-13:
   `delete_file` emits `permission_action = "delete"`. Directories are refused.
7. ~~**`skills.index_budget` is read by nobody**~~ — closed 2026-09-07:
   `ContextBuilder.skill_index_budget` is set from config at both composition-root
   sites (`cli/runtime.py`). The 2026-08-27 line was left in this list by mistake.
8. **Superseded config keys (4)**: `model.fallback_chain`, `model.subagent`,
   `model.compaction_model`, `agent.doom_threshold` — each a second way to say
   something. "Honoured so old configs keep routing" was only ever half true for the
   three `model.*` ones: `role_chain` honours them when `roles:` does **not** cover that
   role, and ignores them entirely when it does. A config carrying both dialects
   therefore had inert keys that looked authoritative — measured, naming two models that
   existed on no box. `ModelConfig.inert_legacy_keys` now names them in `ramp models` and
   `waive config --explain`, and `waive config migrate` writes the explicit tree and
   removes them. `agent.doom_threshold` is different and this does not apply to it:
   `AgentConfig.doom_chain` reads it unconditionally whenever it is set.
9. **Two front ends, ten concepts implemented twice** (`/undo` vs `waive undo`,
   `/tools` vs `ramp tools`, …) with independent presentation above a shared core.
10. **Size concentration**: `cli/main.py` 1,793 LOC, `tui/app.py` 1,258,
    `session/store.py` 1,044 — 24% of the package in six files.

## Capability gaps (ranked; all nine now addressed — dates inline, #8 by deliberate non-tool)

1. ~~Evals cannot fail~~ → corpus extended (TS build, wide refactor, delegation,
   goal-mode endurance) — see `evals/tasks.py`.
2. ~~The agent cannot look at an image it produced~~ → `ToolResult.images` +
   `read_file` on image files.
3. ~~Delegation's whole-diff veto~~ → per-file apply with a skip report.
4. ~~Todos die on resume~~ → persisted per session in the store.
5. ~~No code intelligence~~ → `code_intel` (2026-09-01): definition / references /
   rename for Python via jedi — a pinned dependency, not an LSP client, because no
   language server can be assumed on a box and this one has none. Symbols are
   addressed by path + line + name (models cannot count columns); rename writes
   through `write_text` and refuses changes outside the workspace. TypeScript
   remains `diagnostics`/ripgrep, and the tool says so.
6. ~~No PDF reading~~ → a `documents.py` extractor shelling out to `pdftotext`
   (2026-09-01); a missing binary names the poppler install line. ~~No notebook
   support~~ → oversized unranged `.ipynb` reads render a cell view
   (`file/notebook.py`, skeleton.py's trade): sources whole, outputs trimmed,
   base64 blobs one line each. The view is unnumbered and never unlocks `patch` —
   notebook JSON lines are the edit surface, and the header says to range-read them.
7. ~~No way to ask the user a question~~ → `ask_user` (2026-09-01), built like the
   plan handoff: an `AskHandler` on `ToolContext`, wired at the composition roots
   (TUI modal with free text + option buttons; headless reads a line when stdin is
   a tty). The tool *vanishes* when no handler is wired (`requires_handler` gate) —
   an unattended run is never offered a tool that would block on a human, per
   invariant 16 — and a dismissed question comes back as "no answer", never consent.
8. ~~No git tool~~ → deliberately still no tool; the gap was never access (the shell
   suffices — 106 calls) but *procedure*, which is the skill rung of the ladder:
   `skills/structuring-commits.md` (2026-09-01) covers slicing work into reviewable
   commits when asked, reconciled with checkpoints-and-undo's "committing is the
   user's call". Checkpoints and worktrees stay invisible to the model.
9. ~~Compaction discards long-horizon intent~~ → for plans, now a mechanism: an
   approved plan (via `exit_plan`) is re-injected as a per-turn note until its seeded
   task list completes — compaction-immune by construction. DEVLOG remains a
   convention for everything that is not a plan.

## Production tranche (2026-09-07)

Ten steps, planned against five reference agents (deepseek-harness, Grok Build,
hermes-agent, opencode, pi) and recorded here one entry per landed step.

1. **Secret rules live in `ramp/util/secrets.py`**, one home for the archive scanner
   and the log formatter. `RedactingFormatter` masks credential-shaped values and
   ramp's own configured keys (provider `api_key`s, secret-named MCP env values,
   registered at the composition root) in every log line, tracebacks included, behind
   a literal pre-check so the regexes run only on candidate text. Modelled on
   hermes-agent `agent/redact.py`; a static test forbids provider/MCP log calls that
   name headers or payloads. `tests/test_secrets.py`, `tests/test_log_redaction.py`.
2. **Child processes get an allowlist, never `os.environ`** (`ramp/util/env.py`).
   The agent's shell, MCP servers, hooks and cron delivery are spawned with a vetted
   base (PATH, HOME, locale, TERM, proxies, CA bundles, toolchain roots,
   `SSH_AUTH_SOCK` by decision) plus `terminal.env_passthrough`; exact names always
   pass, globs skip secret-shaped names, `!NAME` removes, `all` inherits as before.
   Measured before: a keyring password and a messaging token reached every command.
   Harness-owned spawns (git, ripgrep, diagnostics) keep the full environment on
   purpose. `waive mcp add --env` is how a server gets a token. Modelled on
   hermes-agent `tools/env_passthrough.py`. `tests/test_child_env.py`.
3. **Protected paths** (`ramp/permission/protected.py`, defaults beside
   `DEFAULT_PLAN_NOTES`). A `secret` tier (`.env*` minus templates, ssh and gpg keys,
   cloud and registry credential files) refused for reading and writing, and a
   `guarded` tier (`.git/config` and hooks, ramp's own config and session database,
   shell rc files) refused for writing, in every mode. Symlinks are resolved first.
   `tool/external.py` became `tool/access.py` with one resolver per direction --
   `resolve_readable` for every reader, `resolve_writable` for `write_file`, `patch`
   and the rename loop -- so the check has one home; `search_files` passes negated
   ripgrep globs so secret contents never surface. Rules cannot lift it;
   `permission.protect` widens, `permission.unprotect` narrows. Modelled on
   hermes-agent `agent/file_safety.py` and Grok Build `crates/codegen/xai-grok-permission-rules/src/shell_access.rs`.
   `tests/test_protected_paths.py`.
4. **Shell risk classifier** (`ramp/tool/shell_parse.py`, `shell_risk.py`,
   `ramp/permission/findings.py`). One quote-aware parse, two judges: the read-only
   judge plan mode always had, and a risk judge that yields static findings --
   `destructive`, `publishes`, `fetches_and_executes`, `protected_path`,
   `env_injection`, `opaque_shell` -- never command text (a test renders them and
   checks every line is a fixed description). `terminal` attaches the verdict to its
   permission request; the manager turns `auto` into `ask` for a finding unless
   `permission.accept_findings` names it, a session grant remembers the findings it
   was shown so `/approve bash` covers clean commands only, and pinned access to a
   protected path is a deny tier nothing lifts. Documented non-findings: `rm file`,
   `npx`, `uvx`, `docker run`, `PYTHONPATH=src pytest`, `export FOO=bar`. Modelled on
   Grok Build `crates/codegen/xai-grok-permission-rules/src/exec_risk.rs` and `bash_command_splitting.rs`, hermes-agent
   `tools/approval.py`. `tests/test_shell_risk.py`, `tests/test_shell_parse.py`,
   `tests/test_permission.py::TestFindings`.
5. **Permission audit** (`permission_events` table, `waive audit`). Every decision --
   preset, rule, session grant, user answer, no handler, non-interactive, risk
   finding, hook block -- is a `PermissionEvent` the manager emits to a sink set at
   the composition root (the manager never imports the store), written before the
   decision is returned so a crash after an allow still shows the allow (SIGKILL
   test). Subagent decisions are filed under the parent session. The resource is
   stored redacted. The loop publishes a `PermissionDecisionEvent` from the result's
   metadata, replacing the never-published `PermissionAskEvent`; renderers show only
   the denials nobody saw a dialog for. `waive audit [session] [--denied] [--json]`.
   Modelled on Grok Build
   `crates/codegen/xai-grok-workspace/src/permission/types.rs::PermissionEvent`.
   `tests/test_permission_audit.py`.
6. **Project-config trust gate** (`ramp/config/trust.py`, `waive trust`). A project's
   `.ramp.yaml` could run hooks, index skills as instructions, replace the providers
   (and so route prompts elsewhere), point the archive at a remote, set the web URL
   and select the profile whose MCP servers start -- on clone, before the model did
   anything; `.ramp/skills` did the same with no config file. Those keys now load only
   once the directory is trusted (`~/.ramp/trusted.yaml`, keyed by canonical path and
   a digest of the gated subtree, so a changed hook re-asks and an edited
   `agent.max_iterations` does not); everything else loads regardless. Separately and
   unconditionally, a project may only lower `permission.mode` and its `auto` rules
   are dropped. The TUI asks once from a boot worker (trust / this run only / not
   now); headless and cron never prompt and never grant, they say what was skipped.
   `grant_project_trust` re-derives exactly the gated objects and a parity test keeps
   it equal to a trusted `create`. Modelled on Grok Build
   `crates/codegen/xai-grok-agent/src/plugins/trust.rs`.
   `tests/test_trust.py`.
7. **Redaction where the model reads, and key references.** The loop redacts
   `ToolResult.content` with a non-reusable `«redacted:<rule>»` sentinel before the
   inbox row, the message row and the event -- the store is what the model re-reads
   every iteration, so "before storing" and "what the model sees" are one act. User
   prompts, model-authored arguments and the frozen prompt are never touched;
   `security.redact_tool_results` (default on) covers the shape rules, and ramp's own
   configured keys are masked regardless. `api_key` accepts `$ENV:NAME` and
   `$KEYRING:service/user` (`ramp[keyring]` extra), resolved once in
   `ProviderRegistry.add`; `waive config` prints the reference or `«set»`, never a
   value. Modelled on hermes-agent `agent/redact.py` and deepseek-harness
   `credentials-local`. `tests/test_agent_loop.py::TestToolResultsAreRedacted`,
   `tests/test_key_references.py`.
8. **Overflow markers, `Retry-After`, reactive overflow recovery.**
   `is_context_overflow` in `error/classifier.py` is the union of pi's and opencode's
   marker lists as regexes with exclusions checked first (throttling text that
   mentions tokens is not overflow), and the in-stream error path uses the same
   predicate. `Retry-After` / `retry-after-ms` (seconds or an HTTP date) ride on the
   error; the chain sleeps the server's number verbatim, refuses one above
   `RetryPolicy.max_server_delay` (60s, pi's rule) and the endpoint's cooldown takes
   it too. In the loop a `CONTEXT_OVERFLOW` refusal with nothing yielded compacts
   once (or, without an engine, marks the budget over by the server's own numbers
   and trims the oldest messages) and retries exactly once; never after output
   started, never twice in a turn. `tests/test_overflow_recovery.py`,
   `tests/test_error.py::TestOverflowPhrasings`, `tests/test_retry.py::TestTheServerSaysHowLong`.
9. **`waive run --json`** (`ramp/cli/jsonl.py`, `events.to_wire`). One object per line
   with a stable `type` from `EVENT_NAMES` (an exhaustiveness test walks the union);
   deltas by default, `--reasoning` opt-in, `--quiet` keeps structure only; a
   `session` object opens the stream and a `summary` closes it with an explicit
   `exit_code` (ok 0, error 1, iteration_limit 3, cancelled 130, usage 2). Everything
   human goes to stderr. `HeadlessRenderer` and `JsonRenderer` share an
   `EventConsumer` base -- one drain loop, one reading of what ends a turn -- so the
   two cannot drift. `turn_complete.text` is authoritative; deltas can be dropped
   under load. Modelled on pi's `--mode json`. `tests/test_json_output.py`.
10. **CI, release, docs, version.** `.github/workflows/ci.yml`: a lint job (ruff,
    mypy, the three gates) and a test matrix on 3.11 and 3.12 with ripgrep, a cached
    chromium and `uv sync --locked`, plus `uv lock --check`; actions SHA-pinned and
    the uv version pinned (hermes-agent's manifest-fetch incident). `release.yml` on
    a `v*` tag builds with `uv build`, refuses a tag that disagrees with
    `ramp.__version__`, `CITATION.cff` or the changelog, and attaches the artefacts to
    a GitHub release with that section as notes; no PyPI until the distribution name
    is chosen. The version has one source, `ramp/__init__.py`, read by hatchling.
    `CHANGELOG.md` (Keep a Changelog), `CONTRIBUTING.md`, `SECURITY.md`, a README
    badge. `tests/test_version.py`. Rehearsed: the first run failed twice (no
    ripgrep in the lint job; `uv run` re-resolving the 3.11 leg to the runner's
    3.12 and rebuilding the venv without the dev extra -- `UV_PYTHON` is now job-wide
    and every `uv run` is `--no-sync`), the second was green on both interpreters;
    a throwaway `v0.1.0` tag produced a release with the wheel, the sdist and the
    changelog section as notes, a mismatched tag was refused by the guard, and both
    were deleted afterwards. The real `v0.1.0` is the user's call.

**Found on the way (2026-09-07; fixed the same day):** `waive sessions` and `waive audit`
printed `RuntimeError: Event loop is closed` from a subprocess transport finaliser after
they returned. `Runtime.aclose` cancels the background MCP connect, the cancellation
landed inside the handshake, and `MCPClient.connect` caught `Exception` -- not the
`CancelledError` -- so the server it had spawned was in no registry and nobody stopped
it; its transport was finalised after the loop closed. `connect` now disconnects on
`BaseException` and `connect_all` re-raises the cancellation rather than returning it
as a value (invariant 13). `tests/test_mcp.py::TestCancelledConnect` fails on the old
client.

## Native provider wires (2026-09-07)

Tier 2 opens with the decision recorded on 2026-09-07: Anthropic, Gemini and Bedrock in
their own dialects, alongside the OpenAI wire every local server speaks. The reference
reading (pi's `packages/ai/src/api/*`, opencode's `packages/llm/src/protocols/*`) is in
this session's explorer reports; each step below names what it was modelled on.

1. **The wire seam** (`ramp/provider/wire/`). `Endpoint` was transport and dialect in
   one file. It is now transport only -- the pooled client, the two timeouts, the
   first-output wait, error classification -- and a `Wire` owns what differs: the chat
   URL, the headers, a per-request signature over the body, the body, and how the
   response bytes become `StreamEvent`s. The OpenAI wire moved out unchanged, so its
   recorded fixtures still prove it. The internal canonical form stays OpenAI-shaped
   messages (what the store holds; what `Message.to_openai` renders) and a native wire
   translates at the send site, the way images already become `image_url` parts there.
   `ProviderConfig.api` selects the wire. The body is serialised once, compactly, and
   that byte string is what any signature covers. Proven by `tests/test_wire_seam.py`
   with a dialect that shares nothing with OpenAI. Modelled on opencode's
   `Route`/`Protocol`/`Auth` split in `packages/llm`.

2. **Anthropic** (`ramp/provider/wire/anthropic.py`, `api: anthropic`). The Messages
   API directly: `system` as a block array, content blocks, `input_schema` tools, SSE
   with `event:`/`data:` pairs decoded by index. Three prompt-cache breakpoints -- the
   system block, the last tool, the last block of the newest message -- which is where
   pi and opencode both put them: the frozen prompt and fixed tool set are the stable
   prefix, and the newest message caches the conversation so far for the next turn.
   Tool arguments arrive as JSON fragments and go through the OpenAI wire's finaliser,
   so invariant 1 holds without a second implementation. Usage counts cache reads and
   writes as prompt, since the window holds them; `Usage` gained the split for the
   transcript. Thinking has the two families -- a token budget for older models, and
   `adaptive` plus an effort level for the 4.6+/5 family -- and is replayed signed:
   the API requires the last tool-calling turn's thinking blocks back verbatim, so
   `Completion.provider_state` carries them, a new `message_provider_state` table
   keeps them (a table, never a column), and `Message.to_openai` hands them to the
   wire under a key the OpenAI wire strips before sending. Unsigned blocks are dropped
   from the replay rather than refused by the API. An orphaned tool result -- its call
   trimmed or compacted away -- is rendered as text, because a `tool_result` without
   its `tool_use` is a 400. Listing comes from `/v1/models` with windows from
   `ramp/provider/catalog.py` (the listing carries none); counting from
   `/v1/messages/count_tokens`. Proven on opencode's recordings of the real API
   (`tests/fixtures/native/`, MIT, byte-for-byte) through the real transport, plus
   adversarial streams: fragmented and interleaved calls, a cut-off call, an error
   event, a drop before `message_stop`. The consumer OAuth flow both references
   carried -- Claude Code's client id, a mandatory "You are Claude Code" system block,
   a `claude-cli` user agent -- impersonates another client, and opencode has since
   removed it; it is not implemented. Keys go in `api_key`, with the
   `$ENV:`/`$KEYRING:` forms from Tier 1.

3. **Gemini, and Vertex through the user's own credentials** (`ramp/provider/wire/
   gemini.py`, `api: gemini`; `ramp/provider/gcloud.py`, `auth: gcloud`). `contents` of
   user/model turns, `systemInstruction`, `functionDeclarations` with the schema reduced
   to the OpenAPI subset the `parameters` field accepts (Pydantic's
   `additionalProperties`, `$defs` and `const` are refused or misspelled there),
   thinking under `generationConfig` in each family's vocabulary -- a budget for 2.5, a
   level for 3, which cannot switch it off. A function call has no id on this API, so
   ramp mints one and remembers which ids the API did issue, because a minted id must
   not be echoed back as the API's. Thought signatures are replayed part by part
   through the same `provider_state` channel as Anthropic's thinking. Usage: the
   ceiling covers answer and thoughts, so both count as completion; the prompt count
   already includes the cache. Vertex AI is the same wire behind a different base and
   a bearer: `Auth` gained a `refresher` the transport awaits before every request,
   and `ADCRefresher` renews the hour-long token from the refresh token that `gcloud
   auth application-default login` leaves behind -- Google's own client, the user's
   own grant, which is the OAuth this tranche implements. Service-account files need
   an RSA-signed assertion and are refused with the reason. Proven on the three Gemini
   recordings and adversarial streams; the ADC refresh on a mock token endpoint.
   Modelled on pi's `google-shared.ts` (signature handling, response folding) and
   opencode's `gemini.ts` (the `parameters` subset).

4. **Bedrock, signed by hand** (`ramp/provider/wire/bedrock.py`, `api: bedrock`;
   `ramp/provider/aws.py`, `ramp/provider/eventstream.py`). The Converse API on the
   region's runtime host: content blocks, `toolSpec`s with `inputSchema.json`,
   `inferenceConfig`, Claude's thinking forwarded verbatim through
   `additionalModelRequestFields` -- it is the Anthropic wire's own config, imported,
   because Claude is Claude behind either door -- and two cache points where opencode
   puts them, emitted only for Claude since only Claude honours them. SigV4 is a few
   dozen lines in `aws.py`, proven against two cases of AWS's own signing test suite
   (`awslabs/aws-c-auth`); the SDK that would otherwise do it weighs more than ramp. A
   Bedrock API key in `AWS_BEARER_TOKEN_BEDROCK` skips signing entirely; else the
   access-key variables, else a profile in `~/.aws/credentials` and `~/.aws/config`.
   Instance roles, SSO and STS are not read. Missing credentials are recorded at
   startup and raised, typed, on the first request, so one misconfigured provider
   does not stop the runtime. The response is the binary event stream:
   `eventstream.py` decodes the framing with both CRCs checked, whatever the chunk
   boundaries, and an exception frame becomes a typed error (`throttlingException`
   is a rate limit; an "input is too long" validation error is an overflow). Text and
   reasoning blocks have no start event, so a block opens on its first delta; tool
   arguments are fragments through the shared finaliser. Nova thinks inline between
   `<thinking>` tags, which the shared tag stripper now takes as parameters and
   folds into reasoning -- visible in the recording. Listing is on the control-plane
   host, signed, with windows from the catalog; there is no count endpoint, so the
   budget estimates and says so. Proven on the four Bedrock recordings (real frames,
   real CRCs), a corrupted frame, a cut frame, exception frames, and the request
   shape against what Bedrock accepted.

5. **Lifecycle hooks** (`ramp/tool/hooks.py`). The pre/post tool hooks grew into seven
   events -- `session_start`, `user_prompt`, `pre_tool`, `post_tool`, `pre_compact`,
   `turn_complete`, `session_end` -- on the contract Claude Code, hermes-agent and pi
   converged on: the event's JSON on stdin (`RAMP_HOOK_EVENT`/`RAMP_SESSION_ID` in the
   environment; the `{tool}`/`{path}`/`{args}`/`{result}` substitutions kept), exit 2
   blocks where a block has a meaning -- a call refused, a prompt not started, a turn
   not final -- and stdout JSON `{context}` appended to a prompt for the model,
   `{reason}` for a block. A `turn_complete` hook that exits 2 sends the model back with
   its reason as a synthetic user message and asks again, which is "do not stop until
   the tests pass"; the iteration limit bounds it like every other loop, and a turn
   that hit the limit is final whatever the hook says. `session_start` fires on a
   loop's first turn, `session_end` from `Runtime.aclose` for every session the
   process started, each step bounded. Every event publishes `HookFiredEvent`, so a
   hook rewriting files is visible in the transcript and the JSON stream (the transcript
   half was only true of the JSON until 2026-09-11: `to_wire` is generic, but neither
   human renderer had a case for the event and it fell through to `case _`). Project
   hooks still need `waive trust`. `tests/test_lifecycle_hooks.py` drives the real loop
   with real bash hooks that write what they received.

6. **MCP over streamable HTTP, OAuth by registration, and per-server trust**
   (`ramp/mcp/transport.py`, `ramp/mcp/oauth.py`). The client was written against a
   process's pipes; it now speaks to a `Transport`, and there are two: the spawned
   process it always had, and a streamable-HTTP endpoint (MCP 2025-03-26) where every
   message is a POST answered by a JSON body or an SSE stream, the `Mcp-Session-Id`
   from initialize rides every later request, the agreed protocol version is a
   header (sent from the first request too -- hermes-agent found servers that refuse
   a session-less POST without it), and a DELETE ends the session. Neither reference
   hand-rolls this -- both use the official SDK -- but the surface ramp needs is a
   POST, a session header and the SSE decoder it already has, and a dependency that
   size is not worth carrying for that. Static headers take `$ENV:`/`$KEYRING:`
   values, whole or embedded. OAuth is the grant the server itself publishes how to
   obtain: RFC 9728 protected-resource metadata names the authorization server, RFC
   8414 names its endpoints, RFC 7591 dynamic registration issues ramp a client id
   (a public client; PKCE does the work a secret would), then the code flow through
   a loopback listener on an ephemeral port, with `resource` (RFC 8707) binding the
   token to the server. `waive mcp login <name>` runs it once; grants live in
   `~/.ramp/mcp_auth.json` (0600) with an absolute expiry, and `GrantSource` refreshes
   ahead of it, retrying a 401 once with a fresh token before naming the login
   command. The registration body is the one opencode and hermes-agent send. Trust
   tiers: a process you started is `full`; an endpoint on the network is
   `untrusted` unless the config says otherwise -- its tool descriptions are capped
   to one printable line and marked with the server's name, since they enter the
   frozen prompt as instructions the other party wrote, and its results are framed
   in an `<mcp_result>` boundary the way `web_fetch` frames a page. hermes-agent's
   tiers gate write-capable tools behind approval on untrusted servers; ramp already
   gates every MCP tool like a shell command, so the framing is what was missing.
   Proven by a fake endpoint and a fake authorization server behind MockTransport
   with the loopback callback exercised for real, and against a server on the
   official SDK: `mcp<2`'s FastMCP served two tools on `127.0.0.1:8765/mcp`; `waive mcp
   add --url` registered it, `waive mcp list` listed both through the real transport
   with the session id the server issued, and a headless run on the LAN model called
   both and reported `STREAMABLE HTTP WORKS` and `42` inside the untrusted frame.
   The OAuth flow has run only against the fake authorization server: no real
   OAuth-protected MCP server was reachable from this machine.

7. **The telemetry seam, structured logs, and a usage rollup** (`ramp/telemetry.py`,
   `waive usage`, `logging.format`). Three things in the agent are worth a number and
   each now says so once, through one module: a `provider.request` span per attempt
   in the fallback chain (endpoint, model, tokens, finish reason, whether it failed
   over), a `tool.call` span per call in the registry (tool, outcome, error kind,
   permission policy), a `turn` span per turn in the loop (iterations, tokens, files
   changed, outcome); and events for the facts -- `usage` per completion,
   `compaction`, `permission`, `hook`. Records are flat JSON with scalar attributes
   and never carry arguments, text or file contents, which is what makes them safe to
   ship anywhere; a test dumps every record from a turn and asserts the prompt, the
   path and the file's contents are absent. The sinks are the vendor part:
   `jsonl` (a file under the ramp home, flushed per record so a tail sees each span
   as it ends), `log` (structured lines for a `logging.format: json` pipeline), and
   `otlp` through the OpenTelemetry SDK behind `ramp[otel]`, loaded dynamically so
   the extra is a config error with the install named rather than an ImportError at
   the first span. A sink that raises is dropped with a log line; bookkeeping never
   fails the work it describes. Every completion is also a row in a new
   `usage_events` table (a table, never a column) -- errors and truncations
   included, so a failing endpoint shows in the rollup rather than vanishing from it
   -- and `waive usage --since 7d --by model|day|session` sums them. `logging.format:
   json` makes the log one redacted object per line; the redaction runs on the text
   before it is wrapped, so a key in a traceback is masked inside the JSON too. The
   OTLP sink has not met a collector here; the JSONL sink and the rollup ran live.
   Modelled on opencode's `Bus`/`Log` split and hermes-agent's usage tables.

## Community skills (2026-09-07)

Prompted by a Hermes-ecosystem list of nineteen "skills". Thirteen are skill files
or a CLI a skill wraps, two are MCP servers, four are harness features; ramp already
ships 31 skills in the same `SKILL.md` layout and loads `~/.claude/skills` by default,
so the files were never the gap. What follows closes the harness gaps the list exposed.

1. **The loader reads a corpus honestly** (`ramp/context/skills.py`). A directory
   holding `SKILL.md` is a leaf: `references/old/SKILL.md` kept beside a skill is
   support material, not a second skill named `old` (hermes-agent prunes the same
   set). A flat `.md` with neither `name` nor `description` in its frontmatter is a
   README, not a skill. A BOM before the frontmatter is tolerated. Descriptions are
   summarised sentence-aware to 160 characters instead of cut at 70 -- community
   skills write 200-500 character descriptions whose first sentence is the routing
   signal, and the cut removed exactly that -- and the index degrades in three tiers
   (full, short, names) rather than two. The shipped set keeps to 70 so it stays in
   the full tier with room for the user's own. `skills.index_budget` now reaches both
   `ContextBuilder` sites (known debt #7, closed); `NAME_PATTERN` and the description
   limit live in one place and `skill_write` imports them. `CLAUDE.md` no longer
   claims skills are selected from the first message.

2. **The skill guard** (`ramp/context/skill_guard.py`). A skill body enters the
   model's context as instruction, and its scripts run with the agent's leave, so a
   skill fetched from elsewhere is read first: 36 text rules for the ways a hostile
   file talks to a model (ignore your instructions, hide this from the user, you are
   now …) or to a shell (curl into sh, the environment to a URL, `authorized_keys`),
   a structural pass (a symlink out of the tree, a binary, an oversized tree, a
   mismatched name), the invisible-character set, and `ramp.util.secrets`' own
   credential rules with visible placeholders excused. Findings are harness-owned
   static labels with the matched span only -- escaped, redacted, ≤ 48 chars; never
   the surrounding line, which is the attacker's text in the terminal the user is
   deciding from (hermes-agent's guard prints it). Severity is a signal for the card,
   not a verdict. Every rule has a fixture, and the 31 shipped skills are the noise
   guard: the first pass tripped six rules on legitimate lines (`host` in prose, `cat
   id_ed25519.pub`, a token sent to the API it belongs to, a mention of an agent's
   config path, `curl | python -m json.tool`), and each was tuned or demoted rather
   than tolerated. Modelled on hermes-agent `tools/skills_guard.py`'s pattern
   families, without its trust tiers, verdicts and scan cache.

3. **`waive skills add`** (`ramp/context/skill_install.py`; `waive skills` is now a
   group: `list [task]`, `add`, `remove`, `update`). A source is `owner/repo[/sub/
   path][#ref]`, a git URL, a URL to one `SKILL.md`, or a local path; it is fetched
   into staging by a shallow clone through `ramp/util/git.py` (a sha must be the
   full forty characters -- a remote will not serve a short one), the skills in it
   are found by the loader's own rule, each is scanned, and the card shows the
   description, files, any collision with a packaged or corpus skill, and the
   findings before `install <name>? [y/N]`. `--yes` installs through medium and low
   findings and stops with exit 3 on a high one unless `--force`, the posture the
   user chose. Installed skills are always `<skills_dir>/<name>/SKILL.md`, whatever
   form the source used, and `installed.json` records source, commit, content hash
   and finding ids -- never excerpts -- so `update` can tell a changed skill by hash
   and a manifest cannot become a secrets log. The manifest's `path` must equal the
   name on every read and write (hermes-agent's lockfile once aimed `rmtree`
   outside the skills directory); a symlink out of a staged skill is the one refusal
   at copy time. Proven against a local bare repository standing in for GitHub
   through the installer's `github_base` seam, and live against GitHub (see
   below). Modelled on hermes-agent `hermes_cli/skills_hub.py`'s resolve → fetch →
   quarantine → scan → confirm → install → lock sequence, without its hub, index,
   publishing and trust tiers.

4. **Thirteen more skills in the box** (`ramp/skills/`; 45 after this, 39 after the
   2026-09-28 dedupe below). From the list, the MIT-licensed skill files that are not
   CLIs or systems: humanizer, i-have-adhd, make-interfaces-feel-better, loopy, five of
   Addy Osmani's engineering skills that do not overlap ramp's own
   (debugging-and-error-recovery, code-simplification, performance-optimization,
   security-and-hardening, deprecation-and-migration) and four of Matt Pocock's
   (diagnosing-bugs, domain-modeling, resolving-merge-conflicts, to-tickets).
   **"Do not overlap ramp's own" was the wrong test** and is why the dedupe was needed:
   each batch was checked against the skills already shipped, never against the other
   batch, so two authors' debugging skills and two authors' simplification skills were
   admitted in the same commit. Each carries `author`/`license`/`source`
   frontmatter as the earlier hermes ports do, a description rewritten to the
   shipped set's 70 characters, and its `scripts/`/`references/`; editor-specific
   `agents/openai.yaml` and packaging validators are left behind. `loop-library` is a
   compatibility alias for `loopy` and was not taken. The guard's noise test passes
   over all 44. The index budget default rose from 4000 to 6000 (~900 tokens for the
   whole shipped set at short descriptions) so the full tier keeps room for the
   user's own. The rest of the list -- Agent-Reach, youtube-full, Defuddle, the
   818-skill security library, oh-my-hermes -- is one `waive skills add` away; the
   README's starter stack says which.

5. **What a session taught, kept** (`ramp/agent/distill.py`, `waive memory distill`,
   `memory.distill_on_end`). Nothing summarised a session into anything that outlived
   it; the same preference was explained session after session. Now one call to the
   mechanical model, thinking off, over the visible transcript (compaction's summary
   already is the digest of the hidden part), asks what is durable: facts, one line
   each, `user` scope only for how the person likes work done; and procedures. The
   reply is one fenced JSON block validated whole by a strict pydantic model -- or the
   word NOTHING, a correct and common answer -- retried once with a nudge, then
   reported with nothing written. Facts are deduplicated against memory in either
   scope after normalisation, capped at five a session and by the memory budget, and
   written with `(from session abc12345, date)` so `waive memory forget "session
   abc12345"` reverts one session in one command. A new `session_digests` table (a
   table, never a column) makes it once per session; `--force` or new messages run
   it again; a dry run writes not even that. Off by default: one completion per
   session, bounded at shutdown by `DISTILL_SHUTDOWN_TIMEOUT` so ctrl-c still exits.
   On the way, compaction, the next-prompt suggester and the distiller now share one
   `_mechanical_complete` -- a third copy of "resolve mechanical, trim to its window,
   thinking off" is what `duplication.py` exists for. Modelled on hermes-agent
   `agent/background_review.py`: its "do not capture" list and its preference for
   patching a skill the session used are borrowed nearly verbatim; its every-turn
   agent fork on the main model is not.

6. **Skills that improve from real sessions, staged** (`ramp/context/proposals.py`,
   `waive skills proposals|review|discard`, `skills.auto_apply_proposals`). The same
   pass may propose a `patch` of a skill the profile owns -- above all one the session
   viewed -- or a `create` for a repeated procedure. Proposals are whole replacement
   bodies written to `<skills_dir>/.proposals/<name>.md` with the session and reason
   in their header, never applied: `review` shows the unified diff against the
   current skill and applies on confirmation through the one skill writer
   `skill_write` also uses. The loader never sees `.proposals` (a test pins it), a
   new proposal for the same name replaces the pending one, and packaged and corpus
   skills are never targets. That is the SkillClaw idea -- digest sessions, propose
   consolidated edits -- with a human step where SkillClaw has none. Risks on the
   books: a *wrong* fact is not mitigated (a transient one is); `_fit`'s middle
   elision can drop a mid-session correction; provenance costs ~35 chars a line in
   the prompt, with a `render()` strip held in reserve.

7. **Goal loops that measure** (`ramp/agent/metric.py`; `waive goal "..." --metric CMD
   --minimize|--maximize [--target N] [--plateau K] [--until CHECK]`). `--until` and
   the goal runner know done and not-done; a tuning job has a number, and the first
   attempt is rarely the best. A baseline is snapshotted and measured, every turn is
   measured after it, a turn that made the number *strictly* better becomes the new
   best, and any other turn -- equal, worse, unmeasurable -- is reverted to the best
   tree before the model hears the verdict, the number, the best so far and what it
   tried. Stop on the target, after `--plateau` turns without improvement (default
   3), on the turn budget, or on ctrl-c, which settles the tree at the best state
   after the actor has stopped. The Loopy pain, inside `GoalRunner` rather than a
   runner of its own, so budget, cancel and the no-progress guard compose; the
   judge is skipped, since the number is the judge. Decisions: exactly one
   direction flag, because a default reverts every good turn without a word; a
   failed measurement is never zero; a failed *baseline* is fatal ("make it run
   first, with `waive run --until`"); the files the metric command names are
   guarded, and a turn that edits them is rejected unmeasured -- the cheapest way
   to improve a number is to change how it is computed; `--until` with `--metric`
   gates what may be kept rather than stopping the loop, which is the recommended
   pairing (a suite that must still pass, a number that must fall). The metric
   command runs with the full environment, spelled out at the spawn: its argv is
   the user's, and the allowlist exists for argv the model chose. Reverting is
   `GitCheckpointer.revert_to`: tree-to-tree `diff --name-status`, `git restore
   --source=<tree> --worktree` for what changed and an unlink for what the turn
   added, each path resolved inside the workspace; the user's index and git-ignored
   files are never touched. Only the baseline becomes a checkpoint row, so `waive
   undo` keeps meaning "the last turn" and the summary prints `waive undo <id>` as
   the way back to where the loop started. `waive run --until` stays as it is: a
   boolean has no "worse", and reverting throws away the partial progress its retry
   prompt is built on. The TUI's `/goal` says `--metric` is a shell-side option
   rather than swallowing the flag into the goal text. Risks on the books: Goodhart
   through a module the guard cannot see (`--metric-guard PATH` is the extension);
   a noisy timing metric kept as an improvement (`--min-delta` is the follow-up); a
   second ctrl-c skips the settle, and the baseline row is the recovery; `git
   restore --source` needs git 2.23.

8. **`harness-principles`, a skill rather than a prompt** (`ramp/skills/
   harness-principles/`, 45 in the box). A spec-first principles document -- design
   artifact, approval as a commit hash, checks the writer cannot edit, staged
   autonomy, ratchet-not-loosen -- arrived as a candidate for standing instructions.
   Most of it ramp already does in measured form (deterministic loops with hard
   stops, `--until`/`--metric`/hook gates, the modes dial, the invariants list), and
   the parts it does not -- a spec hash, protected check paths -- are structural
   items that earn their place after a real failure, per the document's own rule.
   So it ships as a skill for users who want the discipline on their projects,
   mapped onto ramp's mechanisms (plan mode for intake and design, `waive goal
   --until` as the orchestrator, a bundled `pre_tool` hook script that exits 2 on a
   checker path), not as prompt weight in every session. The hook matches paths as
   text in the call's arguments, so a redirect into `tests/` is caught and a program
   writing there from inside is not; the skill says so.

9. **`waive providers add`** (`ramp/provider/hosted.py`). Powering ramp with an API
   key was four manual steps -- export, edit YAML, check `waive config`, route a
   role -- for a thing every hosted-model tool does in one. Now a preset names the
   URL, the wire and the vendor's own variable, and `waive providers add openrouter`
   writes the entry, probes it and says how to route to it. The key never goes on
   the command line: it is `$ENV:` referenced when the variable is set; when it is
   not, an interactive run asks once and stores the value with the config file
   chmod 0600, and a non-interactive one writes the reference and says to export it.
   `--role main --model ID` puts the ref first in that role's chain through
   `set_block`, the other roles untouched. Found on the way: the registry listed an
   OpenAI-wire provider through the shared *unauthenticated* discovery probe
   regardless of its key, so OpenAI's own `/v1/models` came back 401 and every
   model on it fell to the default window. A keyed OpenAI-wire endpoint now lists
   through itself, like the native wires, and a LAN box without a key keeps the
   cached probe.

10. **A hosted provider is never assigned by a scan** (2026-09-08, after an incident).
    Minutes after `waive providers add openrouter` existed, a `waive scan --auto` on
    this machine ranked OpenRouter's 428-model listing -- cached by a session's
    discovery -- into every role's chain and made `ling-3.0-flash-sante:free` the
    primary for `main`, ahead of four local boxes, because "main takes the largest
    window" and the largest window on the internet is always hosted. The next TUI
    session ran 610k prompt tokens through two free OpenRouter models without a word,
    from a home directory with no git and so no checkpoints, and left a `python -m
    http.server` serving that home directory on every interface. Three fixes, each
    with a test: `assign.candidates` drops any address that is not local
    (`hosts.is_local_address`: private, loopback or link-local IP, or a dotless or
    LAN-suffixed name), so no ranking above it can place a hosted model and the scan
    prints what it left out; a provider whose `$ENV:` key is unset is recorded as
    unavailable with the reason instead of failing the registry's constructor, so
    `waive sessions` runs without OpenRouter's key; and `Runtime.create` closes the
    store when anything after opening it raises, because the aiosqlite worker
    thread was what kept a failed `waive sessions` alive after its traceback. Routing
    to a hosted model is an explicit act -- `waive providers add NAME --role R --model
    ID`, or `/model` for a session -- and stays one. Not fixed: a session's `model`
    column records the configured default rather than what served it, and the
    served model appears only per message and in `waive usage`; and the harness has
    no notion of "this address is a third party", so nothing yet says so in the
    status bar when a turn leaves the LAN. Both are on the list.

11. **A listener left behind is said out loud** (`ramp/util/listeners.py`). The same
    session started `python3 -m http.server 8080` in the home directory to work
    around a `file://` problem, bound to every interface, and the session ended with
    it still serving that directory to the LAN; the shell had exited 0 and the
    background-child note is about the output pipe, not the socket. Every foreground
    command runs with `start_new_session=True`, so the shell's pid is the session id
    of everything it spawned, however deep, and a listening socket is attributed to
    a command by reading `/proc/net/tcp{,6}` and each process's session id -- exact,
    never a guess about ports or program names. The result the model reads names
    the process, the address, whether every interface can reach it, and the way out
    (`kill <pid>`, or `background=true` so ramp owns it); the TUI's activity line
    carries it; and `TerminalSession.shutdown` sweeps every command's session id
    once more and the runtime logs what is still up, because a server that bound
    late is the one the per-command check misses. A command whose children are
    still alive is re-checked for up to a second; one that left nothing costs a
    single pass. Reported, never killed: the process was never handed to ramp, and
    the user who wanted a dev server running does not want it shot at exit. The
    user chose this over a LAN-leaving warning in the status bar: the model is the
    user's choice, the socket is not. Not done: a static shell-risk label for
    commands that bind (`http.server`, `nc -l`, `--host 0.0.0.0`) so the ask dialog
    could say so before the fact -- a new `FindingKind` and its preset wiring.

## Examples the suite executes, and a README that cannot drift (2026-09-09)

Three documents quoted three different counts of the same things. The README said 18
built-in tools against 20 in `ramp/tool/builtin/`, "30 packaged skills" nine lines above
"45 ship in the box", and ~2,100 tests against 3,052 collected; its command block was
missing `waive trust`, `waive audit`, `waive providers list` and most of `mcp`, `cron` and
`skills`; `docs/CURRENT.md`'s own scorecard disagreed with both. Nothing checked any of
it, which is how the drift accumulated unnoticed.

1. **`examples/`, eighteen topics, executed rather than illustrated.** Each directory is
   a README plus `home/` (what belongs under `~/.ramp`) and `workspace/` (what belongs in
   the project, `.ramp.yaml` under its real name, re-admitted by a `.gitignore`
   negation). Every fenced block declares a role in its info string and the suite acts on
   it: `run` blocks are executed through `CliRunner` -- the README's own line, so prose
   and behaviour cannot drift apart -- `doc reason=...` blocks are checked against the
   Typer command tree but not run, `file=` blocks must equal the shipped file byte for
   byte, `config`/`project`/`mcp` blocks validate against the pydantic schema with
   `extra="forbid"`, `output` blocks are asserted against what the command printed, and
   `tui` blocks must name real slash commands. A block with no role, two roles, or an
   unknown attribute fails naming `file:line`. That rule is the whole design: the only
   way to document something without testing it is to mark it `doc` with a reason, and
   a README may not hold more `doc` blocks than `run` blocks.

2. **99 test functions across 21 modules**, all hermetic. Scripted provider bytes stay
   below the SSE parser; the network seams that are not the provider are patched by name
   (`AutoDiscovery` for the scan, `_probe_provider` for `providers add`); the goal-metric
   example runs against a real git repository with scripted edits, because the loop,
   the revert and the guard are harness logic and only the edits are the model's. Four
   of the same README lines re-run against a real endpoint under `-m live`.

3. **`tests/test_readme.py` recomputes what the README claims.** Tool names from the
   registry, skills and their frontmatter from the packaged directory, every
   `ramp <group> <sub>` from the Typer tree, slash rows from the TUI registry, config
   keys from `explain.DESCRIPTIONS`, the test count from a real collection, the Python
   badge from `requires-python`, every relative link and heading anchor, and every
   bash-fence line through the same command checker the examples use. The credits table
   is checked row by row against each skill's frontmatter, so a skill added without a
   `source:` line has to be one of ramp's own eight or the suite fails. One deliberate
   exemption: inside the credits section a path is only resolved when it starts with one
   of this repository's own directories, because that section names other projects'
   files -- Hermes's `agent/file_safety.py` is not ours and never will be.

4. **Credits, stated exactly.** The framing is no longer "no code was copied": four
   things are carried over and each is labelled where it sits -- the 14 recorded provider
   responses under `tests/fixtures/native/` are byte-for-byte from opencode (MIT), the
   SigV4 vectors are AWS's own suite, `ramp/file/documents.py` is adapted from Sorted's
   document converter (by ramp's author, contributed under MIT), and 37 of the 45 packaged
   skills are other people's work. One prompt, the distillation review, borrows Hermes's
   wording nearly verbatim and says so. pi and deepseek-harness are cited by name with no
   URL because the repository records none; inventing one would be worse than the gap.

Built by a fleet: a foundation agent, five example units, a README agent and a credits
agent in isolated worktrees, each with an adversarial verifier and one fix round, then
integration here. Two things that cost real time and are worth recording. The verifiers
were told to pass only when every check was clean while also being told to assume the
work was wrong, so all eleven verdicts came back failing; the mechanical gates, not the
verdicts, are what established the work was sound, and the verdict text was useful as a
defect list rather than as a gate. And the first fan-out died entirely when the model
quota ran out mid-run, having written nothing to disk in seven worktrees, which is an
argument for telling agents to commit early rather than to polish.

## What writing the examples found (2026-09-09)

Every documented command was run for real while the examples library was written, most
of them for the first time. Seven defects came out of it, and they are not seven
unrelated bugs: two shapes account for six.

**Rich is a renderer, and it was being used as an encoder.** `waive usage --json` and
`waive audit --json` printed through `Console`, which soft-wraps at the console width
whenever stdout is not a terminal -- precisely when a `--json` flag is used -- so both
split records across lines and `jq` failed on output that read correctly on the author's
terminal. `waive memory distill` interpolated `[{fact.scope}]` into a markup-parsed
string, so Rich consumed `[project]` as a tag and every kept fact printed without the
scope it went to. `waive usage --json` additionally asked a `slots=True` dataclass for a
`__dict__` it does not have and exited 1. One `_emit_json` now serves both JSON
commands: it passes `soft_wrap=True` and takes a mapping, so neither half can recur.

**A renderer wrote where nobody was reading.** `waive cron run <name>` printed the job's
answer twice, once streamed by the headless renderer and once by the command printing
what the run returned. The tempting fix -- make `quiet` suppress the stream -- is wrong,
and the examples caught it within a minute: `waive run --quiet` exists to print the answer
and nothing else, and four example tests failed the moment `quiet` swallowed it. The
fault was the call site. A scheduled job renders to a throwaway console now.

The remaining two were narrower. Every `provider.request` span carried `session: null`,
which made the record holding the endpoint, the model and the duration the one record a
consumer could not attribute; the chain is built per request and was never told. The
session id rides on `ChatRequest`, which reaches the chain already and never reaches a
server, because `to_payload` builds the body field by field. And applying a reviewed
skill proposal always wrote a flat `<name>.md`, so a skill installed as
`<name>/SKILL.md` kept its old text, its bundled scripts were orphaned, and the loader
saw one name twice.

Worth recording about how they were found. Each was discovered by an agent writing an
example, and every one of them was reported rather than fixed, because that fleet was
forbidden to touch `ramp/`. Four of the examples went further and documented the broken
behaviour honestly -- the cron README said the answer really is printed twice, the
telemetry test pinned `session is None` so the sentence could not drift -- which is why
fixing the code broke those tests, exactly as it should. An example that asserts what
the code does today is a defect report that cannot be forgotten.

## Fewer tokens for the same work (2026-09-09)

Asked to find token efficiency without losing ability, to check it without assuming,
and to see what hermes does. All three happened before any code changed: hermes-agent
was read, ramp's context machinery was mapped, and the real store on this machine (441
sessions, 22,897 messages, 73 MB) was measured. The measurement contradicted the
obvious plan three times, which is the argument for doing it first.

**The gap.** A message had two states, whole or hidden. Nothing ever wrote
`messages.content` after insert and the loop re-reads `get_messages` verbatim every
iteration, so a tool result rode in every later request byte-identical until compaction
hid it wholesale. The cost compounds: a 20,000-character result arriving at turn 50 of
298 is charged on all 248 requests after it.

**What the measurement changed.** Stubbing above 32,000 characters would have saved
*exactly nothing* -- `max_result_chars` already caps every result below that, so the
threshold was inert and the savings live at 2,000. Tool results are 52.7% of the bytes
a long session re-sends, but assistant tool-call *arguments* are another 42.3% and
outweigh results on two of the ten largest sessions: 348 `write_file` calls carrying
2.1M characters of file bodies, uncapped, forever. And `cache_read_tokens` was zero on
all 356 recorded completions not because caching failed but because
`Usage.from_payload` never parsed `prompt_tokens_details`; every one of those requests
went through the OpenAI wire.

**The third state.** Past `agent.demote_threshold` an older tool result is sent as
`[read_file: read src/config.py -- 9,000 chars omitted. Recover the full text with
session_search.]`, oversized arguments are capped inside the parsed JSON keeping the
path, and a repeated result points at the newest copy *by name*. Replayed over the ten
largest real sessions: 5,133,898 characters down to 3,168,226, **38.3%**, about 614,000
tokens.

Stubs are a separate table joined at read, never a rewrite of `content`. `messages_fts`
is maintained by triggers on that column, so rewriting it would re-index the stub and
make the original unfindable -- breaking the `session_search` the stub points at. Hermes
rewrites in place; ramp cannot, and the constraint produced the better design: the
archive stays lossless, `to_archive()` is untouched, and a stub is undone by deleting a
row.

**The hysteresis is the mechanism, not a detail**, and it is the part hermes warns
about: every pass ends the provider's cached prefix, so their equivalent ships off by
default. A live run on the LAN box is what proved ours was wrong. The first version set
the re-arm mark to the size at the moment of the pass, which the next turn's own
messages clear immediately -- five passes of one message each, a cache break on nearly
every request to save a few thousand tokens. Requiring the transcript to regrow what
the pass freed turned that into two passes, the second batching three messages for
13,372 tokens, with prompt tokens dropping from a 49,086 peak to a flat 22,600 for the
rest of the run.

The same run found a second fault the tests could not. Duplicate collapse is lossless,
so it originally applied anywhere including the tail; the model had asked for four
files in one turn, watched three of its own results become pointers while it was still
working, and fell back to `grep` to answer. Cheap to send twice, expensive to make it
work around. Duplicates respect the protected tail now, and a pointer names the result
it points at rather than saying only "a later result".

**Two smaller things.** The budget's `/tokenize` call posted the whole transcript every
iteration; an anchor keeps the provider's own `prompt_tokens` for the prefix it counted
and costs only the tail, failing closed whenever a compaction, trim or stub changes the
fingerprint. And an unattached image marker used to read differently depending on which
side of the current turn boundary it fell, rewriting an *old* message on every later
request -- the one place a cached prefix cannot absorb a change.

Measured but deliberately not acted on: the tool array changed mid-session in 31 of 167
recorded sessions, which ends the cached prefix. At most two distinct sets per session,
not flapping, and the service gate already carries a 60-second grace window. Holding a
dead tool in the array to protect a cache would be the wrong trade, so the transition
is logged and left alone. Also unresolved by choice: the primary vLLM box sends
`prompt_tokens_details` as `null`, so there is still nothing to read there; the parser
is correct and the server is the limit.

## Delegation-first (2026-09-01)

The intended division of labour: main talks, plans and makes judgment edits;
subagents carry reading, research, document writing, and bulk mechanical edits.
Measured before the change: `delegate` was 36 of 11,181 tool calls (0.3%); 8 of 15
read-heavy sessions (≥40 read/search calls) never delegated once; 4 of the 36 calls
were subagents burning a round on the depth-1 refusal.

- **Steering**: `DELEGATION_SECTION` now states the contract (read yourself only
  what you are about to edit; surveys, documents and partitioned bulk edits go out;
  symbol renames go to `code_intel`), and a soft per-iteration advisory
  (`notes.SURVEY_LIMIT = 12`) fires after 12 undelegated read/search calls —
  advises, never vetoes (invariant 16); a landed edit or a delegation resets it.
- **`delegate` is hidden from subagents** via the `requires_handler` gate
  (`requires_handler = "delegator"`, per-tool `handler_missing` refusal text) —
  the wasted depth-refusal rounds are structurally gone.
- **`model.role_effort`** (`{subagent: low}` shipped) with `effort_for(role)`;
  `/effort subagent <level>` scopes the dial. This also fixed a real bug: subagent
  loops passed neither `reasoning=` nor `effort=` and ran dataclass defaults
  whatever the config said. **No `role_reasoning`** — frequency has no measured
  per-role need; add by the same pattern if measurement ever asks.
- **Bench-aware endpoint spread**: `scan --bench` now measures prefill separately
  (`prefill_tok_per_sec`, cache v3) because decode cannot predict it — measured,
  the AWQ box decodes within 10% of the NVFP4 boxes and prefills 3–4× slower, and
  prefill *serialises* per box (3 concurrent ~17k prompts: 3.3s → 10.4s each).
  Concurrent subagents round-robin across `assign.subagent_rotation`'s pool: hard
  `SUBAGENT_CONTEXT_FLOOR`, prefill ≥ `PREFILL_SPREAD_FRACTION` (0.5) of the
  fastest, chain head alone when nothing is measured. Rotation happens at loop
  construction only; `chain_for` keeps failover correct behind the rotated ref.
- **Eval**: `undirected_survey` — `delegate_survey` minus the directive sentence —
  measures delegation as *default* rather than compliance.

## Plan mode could not investigate (2026-09-11)

A planning session about a terminal-session TUI ended after 3m14s with no plan: nine
turns, five permission denials, and a user who left. It was not one bug, and the
measurement is the reason it got fixed properly rather than by adding four names to a
list.

**The store says the mode barely works.** 40 sessions have entered plan mode. The
`plans` table holds exactly one row -- the synthetic `greet.py` fixture from 2026-08-29.
Thirty-nine real planning sessions never reached `exit_plan`. Under the current
classifier the store holds 15 refusals: `python3 -c` ×3, `pip` ×2, `od` ×2, `curl` ×2,
then `xxd`, `uv`, `tmux`, `command` -- and five of the fifteen are that one session.

**The expensive fault was the blast radius, not the list.** `check_read_only` returned
the *first* reason and the refusal quoted the first 80 characters of the line. The model
opened with `ls -la muxter; cat *.md; which tmux; python3 --version; uv run python -c …`
-- four reads and one unknown -- and got back nothing plus the word `uv`. So it retried
by deletion, one segment per turn, five turns. `explain()` now returns a `Verdict` with
every refused segment *and* the ones that passed, and the refusal says
`Refused 1 of 6 parts: … These parts were fine and will run if you send them without the
rest: …`. One correction, not six. Fixing the parser in August fixed the false refusals
and left this half standing; the refusal *message* is the load-bearing part, because the
next command is only as good as what this one said.

**Programs are gated, not banned.** `pip`, `pip3`, `uv`, `npm`, `tmux`, `screen` and
`command` read under one verb and write under another, exactly like `git` -- refusing the
whole program refused `pip show` along with `pip install`. Added plain: `od`, `xxd` (peers
of `strings`, both refused live) and `who`, `w`, `tty`, `pgrep`, `ss`, `lsof`, `getent`,
which is what a plan *about processes and terminals* has to survey. `curl`/`wget` stay
off: they write with `-o` and fetching is `web_fetch`'s job.

**A refusal names the way through.** `python3 -c "import x; print(x.__version__)"` is the
most-repeated refusal in the store because "is this package installed" had no allowed
answer at all -- the interpreter ban is right and the dead end was not. `ALTERNATIVES`
points the interpreters at `pip show`/`npm ls`, `curl` at `web_fetch`, `sed` at
`read_file`'s `offset`/`limit`.

**A false allow, found on the way out.** `hg` and `svn` sat on the read-only list beside
`git` under a comment reading `# subcommand-gated below`, and nothing gated them: `hg
commit`, `hg push` and `svn commit` all passed the gate during the one mode whose promise
is that nothing changes. The comment was the design and the code was the bug. The
if-chain became a `_GATES` table, so being listed *is* being gated, and
`GATED_PROGRAMS` is what the prompt renders -- there is no second copy to drift.

**The prompt was the root cause.** It said "run read-only commands as much as you need"
and named nothing, so the model discovered an allowlist by trial. `plan_mode_section`
now renders the real list *from the gate* (~1,000 characters, plan mode only), names the
gated programs as gated, and says outright that the whole line is judged as one -- ask
one question per call rather than chaining six. Restating the list in prose is how the
prompt came to promise a shell it did not have.

**And the wall behind the wall.** Fixing the shell let a live run reach `exit_plan` for
the first time on this machine -- where it looped. `ExitPlanInput.title` was required, the
model wrote a finished 3,900-character plan headed `# MuxTer -- tmux session browser TUI`
and left `title` out, and `invalid arguments for exit_plan: title: Field required` told it
nothing it could act on: twelve identical calls, a good plan discarded each time, until
the iteration limit ended the run. The title is optional now and derived from the plan's
own first heading (`agent/plan.title_from_body`). Asking for the same fact twice only
creates a way to fail -- and the loop repeated an *identical failing call* twelve times
without hygiene intervening, because the doom-loop advisory watches repeated calls and
this was a repeated call that was already being answered with an error.

## The instruments could not see it (2026-09-11)

Fixing plan mode left a worse question: why did it take a user reading a transcript?
Six things came out of that, and four of them are the same shape -- a mechanism that
reads a number nobody writes.

1. **A tool's own refusal never reached the audit.** The plan gate, the plan-only gate,
   protected paths, the read-only shell and the workspace boundary all refuse by raising
   a `ToolError`, so none passed through `check_request` and none landed in
   `permission_events`. `waive audit --denied` showed nothing while plan mode was being
   refused into uselessness. `ToolRegistry.execute` now records them through
   `PermissionManager.note_refusal`, once -- a decision that went through the manager
   carries `permission` metadata and is skipped. The code is `preset_deny` rather than a
   new one: `permission_events.reason` has a CHECK constraint and this schema has no
   ALTER path, so a new code would insert on a fresh database and raise on every
   existing one.
2. **`tool.call` spans recorded `error_kind: null`, always.** The span read
   `metadata["error_kind"]`; nothing wrote it. Same shape as the `provider.request`
   span's `session: null` and `cache_read_tokens` reading zero -- three instruments in
   one repository reading a key nobody sets.
3. **Loop hygiene watched the wrong thing.** Every counter keys on a call signature, and
   neither run that ended a session had two signatures alike: five refusals of five
   different commands, and twelve `exit_plan` calls carrying a slightly different plan
   each time. Two counters were added -- the same error from *differing* calls, and a
   run of consecutive failures whatever the tool -- each suppressed when a single call is
   repeating, because the existing counters already say that and saying it twice doubles
   every reminder. Advisory, per invariant 16.
4. **A refusal that states a fact and stops invites a retry.** `no terminal is available
   in this context` does not say it will still be missing next turn.
   `tests/test_refusal_dead_ends.py` drives each one and requires both permanence and a
   direction. And `search_files` *refused* an over-large `context` rather than clamping
   -- 19 in the store, after the ceiling had already been raised once for that reason.
   Its own comment had the argument: the output is bounded anyway, so an over-ask costs
   nothing to honour and a refusal costs a round trip.
5. **`ramp friction`** (`ramp/session/friction.py`, `store.friction_report`). The
   complement to `waive usage`: that one counts what the provider cost, this one counts
   what ramp cost -- error rate, errors by kind, the most repeated failures with paths
   and filenames normalised so one rule does not rank as forty rows, sessions that ended
   on a failed tool call, the longest consecutive-failure run, and plan-mode conversion.
   Every number was already rows. On this store it opens with `invalid_arguments` as the
   largest error kind (277 of 776, ahead of `permission_denied`) and a 26-call failure
   run -- the session that ended at `strings /usr/bin/node`.
6. **A declined plan left no record**, so plan-mode conversion could not tell "never
   proposed" from "proposed and not taken". `add_plan` has defaulted to
   `status="proposed"` since it was written and nothing ever passed it.

**One thing the audit change had to fix on the way in.** The sink masked the event's
`resource` and not its `detail`, which was fine while `detail` held a policy sentence.
A tool-raised refusal carries the refusal *text*, which quotes the command it refused,
and a command can carry a key on its argv -- in a row that outlives the session. Both
fields go through `redact` now.

**Surveyed, and nothing to fix.** Three tools declare more than one required argument:
`write_file` (path, content), `skill_write` (name, description, body) and `code_intel`
(action, path, line, symbol -- `line` and `symbol` both, because a symbol is not unique
in a file and models cannot count columns). None is derivable from a sibling the way
`exit_plan`'s title was.

The through-line: `evals/` measures whether the model can do the task, and nothing
measured whether ramp let it. That asymmetry is why a fortnight passed.

## The 114 that were already fixed (2026-09-11)

`ramp friction` opened on `old_string was not found in the file`, 114 of them, the
largest single failure in the store -- and the right answer was to fix nothing. The
hint that addresses it landed in `d13d0d1` on **2026-08-29**; all 114 predate it, all 4
since carry it, and the rate had already fallen from **7.3%** (114 of 1,572 patch calls
in August) to **2.3%** (4 of 173 in September). A count with no date on it is how a
solved problem stays at the top of a table, and the report had just talked its author
into an afternoon's work on it.

**So the report changed.** Every ranked row carries first-seen and last-seen, rows older
than a week are dimmed, and the second table ranks *every* failure rather than refusals
only -- this one had been hiding inside the `invalid_arguments` bar with nothing naming
it. Found on the way: the grouping key split on the first `]` wherever it fell, so every
shell failure (`Exit code: 2\n[no output]`) keyed to the empty string and 20 unrelated
failures ranked as one blank row.

**And the hint was improved on the evidence, not the count.** Replaying all 118 misses
against the file each model had actually read -- reconstructed from the `read_file`
output in the store -- said where the remaining cost was:

| | before | after |
|---|---|---|
| Would match with better strategies | 3 of 107 | — |
| Hint shown at all | 97 | 98 |
| **Window covers the whole text being replaced** | **10** | **90** |
| Names the differing lines | 0 | 51 |

The matcher was never the lever: more fuzzy strategies buy 3%. The window was, and it
was both too small and centred by the wrong thing -- the old version scored one *line*
and put a fixed three-line window around it. Each needle line now votes on where the
region starts, the window is the needle's own length plus a margin, and it is quoted
untruncated, because a hint you cannot copy from is a slower re-read. Near-misses get a
bounded diff naming the lines that differ.

The vote is weighted by how many words agreed, not by the share that did, and that
distinction is the whole of it: a needle line whose only identifying word is `def`
matches at a share of 1.0, exactly like a line matching three words out of three, so the
two voted equally and ties went to the earliest line. A four-line needle for a function
landed on a block of dataclass fields near the top of the file. Caught end to end
through the tool, not by the corpus replay, which scored it unchanged either way.

Two smaller things a read-through caught, both of which the corpus replay also scored
unchanged: blank lines are dropped for *scoring*, because they identify nothing, but
they are part of what is being replaced, so the window is the original's full height --
sizing it by the non-blank count quotes a window shorter than the text it answers about,
which is the exact failure this rewrite exists to end. And the diff is taken against the
window that is actually quoted, not the region inside it: the region can start a line
late, and then a needle line plainly visible on the line above reads in the diff as
missing from the file, contradicting the text printed directly above it.

Two things that had to be right for it to be affordable. An inverted word index with
common-word pruning replaced the per-line scan: 1.53s to 0.09s on a 50,000-line file
with a 40-line needle, on the failure path of the most-called tool there is. And the
pruning silently broke the scoring first -- counting pruned words in the denominator
made a file of near-identical lines unmatchable, and the hint turned off entirely. The
denominator is the words that can identify a line.

Deliberately not done: auto-applying the closest match. Invariant 3 says an ambiguous
edit raises and every failure path leaves the file byte-identical; a 0.9-similarity
guess that writes is how a file gets corrupted where nobody is looking.

## What actually breaks the prompt cache (2026-09-11)

`ramp friction` said the average request carries 100,812 prompt tokens and 41% of them
exceed 120k, so what the provider re-reads is the dominant cost here. `request_facts`
said `thinking` flips mid-session in **161 of 173 sessions** against the tool array's 31
-- and the tool array was the one that got measured and deliberated over when the
token-efficiency work went in. So the thinking flip looked like the unpriced trade.

**It is not, and the isolated experiment that said otherwise was misleading.** Sending
the same prefix twice with `enable_thinking` flipped does cost the whole cache
(`cached=0` on the flip, ~4,026 of 4,030 otherwise, measured on the llama.cpp box). But
a real session flips thinking six times and keeps ~98% reuse on every request, because
the server holds more than one slot. A two-request synthetic test with one conversation
in flight is not the thing being modelled.

**What does break it is a background MCP connect landing after the first request.**
Three fresh sessions, three tool-array changes at the 1 -> 2 boundary, zero cache reuse
in all three; the one session whose array was constant reused 98% on all nine requests
while flipping thinking throughout. The log says it plainly:

```
03:08:04  runtime ready: ... tools=20
03:08:05  MCP webot (stdio, trusted): 2 tool(s)     <- one second late
```

Request 1 carries 20 tools, request 2 carries 22, and the array is part of the cached
prefix. Whether a session gets any prompt-cache reuse at all therefore turns on a race
between `npx -y mcp-remote` and the model's first reply. Fixed by waiting: the first request of a session
awaits the connect for up to `tool.mcp_startup_wait` (3s; 0 restores the race). The wait
is shielded, so a timeout leaves the connect running and its tools still arrive -- they
just miss request 1, which is the old behaviour and the bounded worst case. The connect
itself stays in the background, because it is not a startup dependency and one dead
server once held the TUI black for 30.2 of a 30.4-second launch. Re-measured on the same
task afterwards: one tool array across both requests, and request 2 read 11,594 of 11,860
tokens from cache in 1.7 seconds, against 0 and roughly 25 seconds before. `_SCHEMA_CACHE` in `session/budget.py` is unaffected -- it is keyed by payload, so
the new array simply gets its own exact count -- but the comment above it claimed the
tool set was fixed, and it is not.

**Two fixes the attempt produced on the way.** `RAMP_MODEL__REASONING=off` could not
start: the env layer mapped `off` to `False` the way YAML 1.1 does, and `off` is one of
that key's four legal values. Env scalars now reach pydantic as written, which already
accepts `true`/`yes`/`on`/`1` for a bool field, so only bracketed values still need
parsing. And `ramp friction` counted a command the model ran that exited non-zero as
harness friction: 187 of 776 "failures" were a failing test, a type error or a timeout,
which is the work, not the harness. The rate falls from 6.2% to 4.8%, those exits get
their own line, and they are kept out of the consecutive-failure run -- edit, re-run the
check, edit, re-run is the commonest correct workflow there is.

## A session says what it can reach (2026-09-11)

Reading the September log against the feature list found the same shape three times: a
mechanism that works, reporting to a file nobody opens. 64 "provider is down" warnings,
22 for a provider whose key was never exported, 15 MCP servers that failed to
initialise, 14 vision requests failing over because the box has no mmproj -- none of
which reached the TUI, the headless renderer or the JSON stream. Meanwhile the session
log line read `runtime ready: ... providers=lan,lan2,lan23,lan39,lan33,lan42,lan42-8080`
-- the *configured* names, three of which had been unreachable for a fortnight.

`SessionReady`'s own docstring already had the principle: "Skills and memory are
injected into the system prompt silently; without this the user has no way to know which
ones are shaping the answers." It had been applied to skills and memory and not to the
other two things that silently shape a session -- which endpoints answered, and which
model a role landed on.

**`provider/readiness.py` is that check, and it is pure**: a config's role chains plus
discovery results in, a `Readiness` out. `Runtime.session_preflight` is the one impure
part, and it now does both jobs that belong before the first request -- waiting for MCP,
and assessing what is reachable -- publishing one line:

```
4/7 providers · main lan42-8080/qwen3.8-flash · 2 MCP tool(s) · down: lan23, lan33, lan42
```

Said every session, including when everything is fine, because a user who only hears
from the harness when it breaks cannot tell a healthy session from a silent one. Warning
level when something is worth acting on: a role that fell back, a ref naming a model its
endpoint no longer serves, an endpoint that did not answer.

**A role with nothing reachable is re-pointed rather than failed into.** Ranking is
`assign.suggest`, the same function `waive scan --auto` writes a role tree with -- a
second opinion about which box should run what is the last thing this needs. The new
refs live in memory only: a session repairs itself and the config the user wrote stays
the config the user wrote. Proven live by pointing `main` at a dead box:
`re-pointed main -> lan/unsloth--Qwen3.8-27B-NVFP4: the configured chain had nothing
reachable`, and the turn then ran normally.

**A role pointed nowhere is not a failure.** `resolve` picks implicitly from the sole
configured provider, which is what makes a single-endpoint setup work with no model
configuration at all; the first version of this warned about it and made the supported
case look broken.

**Approving a plan did nothing, in one front end only.** `land()` is shared -- preset,
todos, PLAN.md, the durable row -- and "and then run it" was written once, in
`cli/main.py`. `exit_plan` ends its own turn on purpose, so the TUI landed the plan,
printed `plan approved → AUTO · 8 task(s) seeded` and stopped; the user who reported it
had to type "go". That is known debt #9 ("two front ends, ten concepts implemented
twice, with independent presentation above a shared core") costing a real session. The
prompt is `agent/plan.EXECUTION_PROMPT` now and the TUI arms the turn on approval,
starting it after the planning turn closes rather than inside it. Seen in the same
transcript and left alone: the model emitted three `exit_plan` calls at once, so the
moment of approval also showed two red `exit_plan is only available while planning`
refusals -- the gate working, at the worst possible moment to look broken.

**A third, found by using the thing.** A turn stopped by the iteration ceiling explains
itself into `TurnComplete.text` -- and a turn's text reaches the user as streamed deltas,
so a sentence composed by the loop has none. Headless never prints that field; its
summary line says `50 steps · 1209.3s · context 31%` and nothing more. A live run
repairing a test suite was cut off mid-fix on 2026-09-14 and there was no way to tell
from the output that it had been cut off at all. `[response was cut off by the token
limit]` had the same shape, appended to streamed text and therefore invisible. Both are
`StatusEvent`s now. The lesson generalises past these two: **text composed by the harness
and put where model text goes is text nobody sees**, because the surfaces render the
stream, not the field.

Worth recording alongside it: `agent.max_extensions` does nothing headless without
`agent.auto_extend`, since the loop resolves `not non_interactive or
config.agent.auto_extend` and the schema default is False. A config here read
`max_extensions: 10` under a comment saying "550 iterations before a turn hard-stops",
and the real ceiling was 50.

**Two smaller presentation gaps, one in each direction.** `HookFiredEvent` was published
and rendered by neither human surface -- only the JSON stream, because `to_wire` is
generic -- while the event's own docstring says "otherwise a hook rewriting files is
completely invisible". Both renderers have a case now. And in the other direction, a
two-step session printed `could not compact history: not enough history to be worth
compacting` twice, in yellow: nothing was wrong, there was simply nothing to compact.
`CompactionOutcome.benign` separates "nothing to do" from "compaction failed", and only
the second is said out loud -- the one it competes with marks a session whose context
silently stopped being trimmed for 810 messages.

## A limit nobody can audit (2026-09-14)

Asked why a harness doing real work has iteration limits at all, the answer needed a
number: of the turns the ceiling stopped, how many were still getting somewhere? The
spec was to extend while the last block changed something and stop when it did not,
with `max_extensions` demoted to a backstop.

**The measurement said no, and the first version of the measurement was worthless.**
Classifying a block as productive on "a successful mutation OR output that varied"
scored 19 of 19 ceiling hits as still working -- which reads as a slam dunk until the
same classifier scores 101 of 101 normally-ended turns the same way. It answered yes
98% of the time regardless of input. Only the strict half discriminates, and it says:

| group | mutated in the last 10 calls |
|---|---|
| stopped at the ceiling (19) | 47% |
| ended on their own (101) | 50% |
| every turn of 8+ iterations (173) | 47% |

A turn cut off at the ceiling is indistinguishable from one that finished. So the
extension logic is **not built** -- the count is an adequate proxy on this evidence, and
the machinery would have been justified by a metric that could not tell two groups apart.

**What the exercise actually found is that the question was nearly unanswerable.** A
ceiling hit was recorded nowhere. The loop composed its explanation, published it as the
turn's text -- which no renderer drew, since text arrives as deltas and this one has none
-- and the `turn` span carried `outcome="iteration_limit"` to a sink this machine does
not have. Nineteen candidates, fingerprinted from message shape, is not a basis for
tuning anything. A limit nobody can audit is a limit nobody can tune, so the hit now
stores a `notes.ceiling_notice` row the way a trim notice is stored, "paid once and
admitted to".

**And that row is `hidden`,** which is the only reason it is safe. `notes.py`'s own
docstring records the measured decision it would otherwise overturn: told it had ten
rounds left, the model stopped working and spent them tidying up. The row is for the
store and the transcript; `to_openai_messages` drops it, and a test pins both halves,
because the two requirements pull opposite ways and a later edit could satisfy either
alone.

## Why it took 327 rounds and not 30 (2026-09-17)

`ramp continue` was handed seven failing tests in a small Textual project and fixed six
of them -- in 327 rounds, 374 tool calls, 89 edits and 93 test runs. Asked why, the
transcript answers precisely, and the answer is two harness defects rather than a
weak model.

**It was not thrashing.** 10 errors in 254 calls, 12% repeated calls. Tracking the
whole-suite verdict over time shows it converging and then stopping dead:

```
13 18 6 5 5 4 3 1 1 1 1 1 1 1 1 1 1 1 1 1 1 1 1 1
                 \________ seventeen runs at the same verdict ________/
```

It reached one failure quickly and spent most of the turn not moving. Nothing said so.

**The outcome detector could not see it, structurally.** `outcome_signature` hashed the
raw result, and pytest prints its duration: 25 whole-suite runs, seventeen saying
`1 failed, 41 passed`, produced **22 distinct signatures**. The counter that exists to
notice "the same call keeps returning the same thing" was blind to the single most
repeated operation in this kind of work. Durations, clock times and object addresses are
normalised now; counts are not, because `1 failed` and `3 failed` differing is the
progress signal itself. The docstring had reserved this change for "if live runs show
near-misses" -- they did.

Normalising was necessary and not sufficient. The repeats were also non-adjacent and
spread over eleven command spellings, which defeats the action-keyed counter (it resets
whenever that command returns something different -- exactly what edit-test-edit does)
and the same-error counter (it needs adjacency). So a third view: a per-turn tally of
outcomes, fired once at 5. Restricted to `terminal` and `diagnostics`, because two
different files being empty is a coincidence while two different commands printing the
same thing means they asked the same question -- a distinction a count of distinct calls
cannot make, which the first version tried and a pinned test caught within a minute.

**And the batching advisory never fired, in a turn that was 86% single-call.** 189 of
220 rounds made exactly one tool call, each paying a full ~100k-token prompt. The
counter reset on any round that was not one batchable call, so the `patch` between
almost every pair of solo reads cleared it -- read-one, edit-one, read-one being both
the dominant pattern and the expensive one. That is the same blind spot fixed in the
doom detector earlier this month, applied to one counter and not its neighbour. A round
that batches resets the run; a round that edits leaves it alone. Replayed against the
same turn: first fires 40 calls in, having crossed the threshold fourteen times.

Both fixes were validated by replaying the recorded session, not by reasoning about
them -- which is also how the first version of each was caught being wrong.

## The audit for "wired but not working" (2026-09-21)

The three gate scripts answer three different questions -- does anything reference this
(`deadcode`), is this logic written twice (`duplication`), does anything *call* this
(`uncalled`) -- and all three were clean. So the sweep targeted the question none of
them asks: **does the mechanism, which does run, actually achieve what it was built
for?** The store is the instrument, because 458 recorded sessions and 24,586 messages
answer that empirically where reading the source does not.

Six mechanisms were checked against recorded history and cleared:

| mechanism | evidence it works |
|---|---|
| Event rendering | all 11 `SessionEvent` subclasses handled in both the TUI and headless renderers |
| Config schema | all 115 fields referenced from production code, none test-only |
| Survey advisory (`SURVEY_LIMIT = 12`) | fires on 8.2% of turns (46 of 563), long tail past 30 -- the threshold sits at the knee of the distribution |
| `prune_scratch` | cache holds 2.0 MB total; the age policy is keeping up |
| `presentation.py` | all 37 metadata keys it reads are set by a real tool |
| `usage_rollup`, `store.search` | both reached from `waive usage` and the `session_search` tool |

Two tables are empty for reasons that are not defects: `session_digests` because
`memory.distill_on_end` is off by default and costs a completion per session, and
`message_provider_state` because it holds signed thinking for native wires, and this
machine runs only OpenAI-compatible endpoints.

### What the sweep found

**A pruner scoped to one session on a table read across all of them.** The shape is the
one this repo has hit before -- a mechanism that is wired, runs, and cannot do its job --
except that the previous fix is what created it. `prune_inbox` was originally written,
documented as running, and called from nowhere; the repair called it, from inside
`if self.config.archive.enabled:`, passing the session being opened. Both halves are
wrong:

- **Archiving is off by default**, so on a default install the pruner still never ran.
  Retention is a property of the table, not of a feature that happens to mirror it to git.
- **A session cannot prune itself.** Its rows are written during its own lifetime, so none
  of them is seven days old while it is the current session, and sessions are opened once.
  Measured here: **0 of 393 sessions** had inbox rows spanning more than seven days.

So the table only grew: **13,309 of 13,795 rows (96.5%)** were settled and past the
policy. The cost lands on `command_timings`, which joins `durable_inbox` to `sessions`
by `workdir` -- across every session that ever ran there -- and whose docstring says in
as many words that `prune_inbox` "trims settled rows past seven days, which is exactly
the rolling window this wants anyway". That window did not exist; the query was reading
timings up to five weeks old out of a table that never shrank.

`prune_inbox`'s `session_id` is now optional and defaults to every session, and the call
moved out from under the archive gate. `pending` and `executing` are still never touched
at any age -- those are the rows `pending_entries` hands to recovery, and a crashed
session may be resumed long after the window closes.

The test pins the defect rather than the fix: it asserts that pruning *the session being
opened* deletes nothing while another session's settled row is past the window, which is
exactly the old behaviour, and that the stranded `pending` row survives the global sweep.

## Two dialects, and the dead one was on screen (2026-09-24)

Asked to audit how models are chosen and saved, the measurable answer was that the
harness reported a model it was not using. `ModelConfig.role_chain` has always ignored
the pre-`roles` keys for a role `roles:` covers, so a config carrying both dialects
routes on one and displays the other. On this machine the status bar rendered
`unsloth--Qwen3.8-27B-NVFP4` — gone from that box for weeks — while every turn ran
`Qwen3.8-27B`, and `/model` marked the same dead ref `← active`.

**The fix was an unfinished rollout, not a new mechanism.** `Runtime._role_model` was
already correct and already used at eight sites; four surfaces asked `model.default` for
themselves. Its body moved to `ModelConfig.primary` so `ramp/tui/` can ask without
importing `ramp/cli/`, and `_role_model` delegates. `start_session` had been *half*
fixed already — a chain fallback added as a last resort, curing the empty case and
leaving the wrong one, with a comment above it describing the repair while the code below
kept the bug.

**Naming inert config needed its own vocabulary.** `assign.stale_refs` asks whether a
live route still works, and `_all_refs` feeds it from `role_chain` alone — deliberately,
because reporting a superseded ref as a broken route was a false alarm and "a diagnostic
that reports non-problems teaches you to skim it". Right, and half-finished: a superseded
key is not a stale route, it is dead ink, and the remedy is deletion rather than repair.
`inert_legacy_keys` judges **per key, not per role** — `model.default` can be dead for
`main` while still routing `mechanical` — and is silent when `roles:` is absent, because
then the old keys *are* the routing.

**`remove_key` found a shipped bug in `set_scalar`.** Every writer located a key by
matching `^(\s+)key:` anywhere in the section body, and `model.roles` has children named
`subagent` and `mechanical` — the same names `model.subagent` and `model.mechanical` use.
So a write aimed at the section-level key landed on the nested one. Removing them deleted
two entire role chains out of the real config (caught, restored from a backup taken for
exactly this reason); `set_scalar` left `subagent: lan/x` standing above its own list
items, which is not valid YAML. Both now go through `_direct_child`, which matches only at
the section's own indent. The latent half had been there the whole time and no current
call site happened to collide.

`waive config migrate` writes the tree derived from `role_chain` — byte-for-byte the
routing already in force, because a migration that changed which model ran would be a
much worse thing — prints the exact lines it will remove, and asks. It judges what to
remove from **what the file names**, not what the model sets, so `compaction_model: null`
goes with its dialect rather than being left under a comment explaining its relationship
to a `default:` that is no longer there.

### Showing which model is answering (2026-09-24)

Four places could have said it and none did: the TUI session card listed tools, skills,
memories, hooks and the archive; the headless line gave the session id and the workdir;
`waive sessions` had a `model` column's worth of data in `Session.model` and no column.
So the only way to learn which model wrote a past session was to resume it and read the
status bar -- the same status bar that, until this week, named the wrong one.

Subagent sessions were worse: `create_session` was called without `model=` in
`subagent_runner`, so every subagent row was blank, and subagents are most of the rows.
The runtime already knew the answer -- `self._role_model("subagent")` is two lines above.

Verified by render rather than by assertion, per the house rule: the card's first row
comes back out of the saved SVG as `◈ lan/Qwen3.8-27B   ◆ 20 tools   ≡ 4 skills`.

### One answer to "what do I run first" (2026-09-25)

The onboarding flow existed and was well built — `waive scan --auto` ranks what it found,
makes that ranking the default at every wizard prompt, and writes both the provider list
and the role tree. Nobody could find it. `ramp init` sounds like setup and is not: it
writes a *project instruction file* by asking the model, so it needs a working model
already. And four surfaces answered the empty state three different ways, one of them
pointing at `model.default` — a key `role_chain` ignores the moment `roles:` exists, so
following that advice could leave nothing routed.

So `waive setup` is an alias and nothing more: the same coroutine with the same arguments,
including `save=False`, because that flag only gates the "neither flag given" branch and
passing it would make the alias quietly different from the command it aliases. The
`examples/first-run` test asserts `waive setup --yes` writes the **byte-identical** file
`waive scan --auto --yes` writes — which is what makes "it is an alias" a checkable claim
rather than a comment.

Adding the example's `run` block exposed a gap in the corpus itself: a `run` block that
no test executes is not caught by anything. The README describes `run` as "executed
through `CliRunner`", but the execution is written by hand in each topic's test module,
so an unreferenced id is simply dead documentation. Worth a corpus rule; noted rather
than built here.

### Keeping a choice, and one place that shapes a role tree (2026-09-27)

`/model` and `/models` were one letter apart with opposite persistence, and neither
summary said so: the singular switches for the session and is gone on restart, the plural
writes the file. Worse, the two *forms* of `/model` disagreed — `/model 192.0.2.42`
warned "this session only" while `/model lan/Qwen3.8-27B` reported success and said
nothing. So the good ad-hoc pick was the one most likely to be lost.

`/keep [role]` is the missing verb: promote what is already running, one role, leave the
other two exactly as they were. It also writes the *provider* when the model was borrowed
by `/model <address>`, because `ProviderRegistry.adopt` keeps that endpoint in memory
deliberately — a colleague's box must not quietly become the machine's default — and a
saved role ref naming a provider the file has never heard of resolves to nothing on the
next start. `RampApp.adopted` records what was borrowed so `/keep` knows. The model
manager later absorbed `/keep` as a key on that screen (2026-09-28, below).

Three places now needed "front-load one role's chain, pass the other two through": the
CLI's `providers add --role`, `/keep`, and `/models <role>`. That is
`ModelConfig.chains_with_primary`, and it drops a role whose chain comes out empty rather
than writing `[]`, because an empty list pins a role to nothing where an absent one falls
through `role_chain`'s derivation.

**The duplication gate earned its keep twice here.** Adding the helper needed the role
names in `config/schema.py`, which is a leaf, while `ROLES` lived in
`provider/assign.py` — and the names were *already* three literal tuples inside schema.py
beside that definition. Re-exporting `assign.ROLES` from the new home was flagged
immediately ("ROLES <-- and they disagree"), correctly: a second name for one thing is
what the gate is for. `ROLES` now has one definition in the leaf and six importers point
at it; `ROLE_DETAIL` stays in `assign.py`, where the ranking it describes lives.

### Removing things, and the cascade that found (2026-09-27)

`ramp/config/write.py` could only add. `merge_list` appends by design — an operator's
entries may carry an `api_key` or a `timeout` a scan knows nothing about, so rewriting
the list from what was discovered would silently drop them — and there was no removal
primitive at all. The consequence, measured: a config carrying three endpoints whose
hosts were gone, with `scan --save` able only to append, `providers add` refusing the
name, and hand-editing YAML the single remedy.

`remove_list_entry` handles both styles because both are in the wild: the flow mapping
`merge_list` itself writes, and the block form a hand-written config uses. Identity is
url-then-name, matching `_already_listed`, because removal and merge disagreeing would
make an endpoint un-removable and re-addable at once.

**Re-pointing was refused for the right reason at the wrong caller.** `merge_list` raises
"already names a different url", and must: a scan writing a name against one url while
roles resolve against another is how every ref once landed on the wrong port, and
`waive scan --save` goes straight through that guard. But `providers add lan --url <new>`
names both halves — someone saying "the box moved" — and refusing it left no way to
record that. Only the explicit path changed; `test_merge_list_still_refuses_to_repoint_a_name`
pins the other.

**Two bugs came out of running it rather than reading it.**

*Pruning offered to delete a hosted provider.* A LAN scan cannot reach openrouter.ai, so
every hosted endpoint is "silent" by construction — the first real run proposed removing
a configured OpenRouter key, which is not a dead endpoint but one this command has no
business having an opinion about. `assign.candidates` gates on `is_local_address` for the
same reason; so does this now.

*Emptying a section made the config unloadable.* `set_block` with an empty mapping writes
`roles:` with no body, and `remove_list_entry` taking the last provider left `providers:`
bare. YAML reads either as `None`, and pydantic rejects the file outright. The failure
cascaded: `providers:` emptied, then `model:` emptied behind it once its only child was
the role tree — so a prune meant to tidy three dead entries could leave nothing readable
at all. `_drop_empty_section` removes a section whose body is gone, and leaves comments
where they are: a comment is ignored by YAML at any indent, so an orphan is untidy rather
than broken, and deleting a note somebody wrote is the more expensive mistake.

Both were invisible in the source and obvious the moment the command ran against a real
file — the same lesson the TUI screenshots keep teaching.

### One command for models (2026-09-28)

Four commands answered one question. `/model` listed refs as text, `/models` walked all
three roles, `/keep` promoted the current pick, `/model <host>` borrowed from an address —
and the form most people try first, bare `/model`, was the only one that could not act on
what it had just shown you. It printed a list and made you retype a ref out of it while
`ModelPicker` sat unused two commands away.

`/model` now opens `ModelManager`. The precedent is `tui/modes.py`, which is "the one
dial" for the same reason: permission mode and plan mode are two switches internally, but
a user is asking one question, so the UI shows one badge.

**Merging them put the persistence distinction at risk, and that is the design problem.**
The difference between `/model` and `/models` — session-only versus written to disk — was
carried entirely by the command *name*, one letter apart, which is exactly why it was a
trap. On one screen it has to be the keys that say so: `enter use now (session)` against
`m/b/k save as main/sub/mech`, with a test asserting the legend still contains both
"session" and "save". A legend that hides that is the failure mode to watch for.

**The screen returns intent, not side effects.** `ManagerResult` says what was wanted and
the handler applies it, so every write is reachable without driving a terminal. That is
also why `ramp/provider/admin.py` exists: `providers remove` and `scan --prune` each
carried their own copy of "strip the dead refs and write the role tree", and the manager
would have been a third. `rows()` is pure and takes discovery results, so what the user
sees is asserted with no network and no TUI. Known debt 9 counts ten concepts implemented
twice across the two front ends; this is the one that stopped growing, and `waive model`
mirrors the manager rather than reimplementing it.

Two details the render caught rather than the source. The key legend was clipped mid-word
at 80 columns twice — losing `r rescan` and `esc close` entirely — so `LEGEND_WIDTH` is
now a budget with a test, like `cli/wizard.py`'s `TABLE_WIDTH`. And the marks column packs
both facts into one column because a row is already wide with a vLLM id in it: lower-case
is that role's primary, upper-case a chain it merely appears in, so `msK` reads as "main
and subagent run this, mechanical falls back to it".

Existing fakes for `discover_all` took no arguments, and the manager's rescan passes
`force=`. Three tests failed on that signature, which is the useful kind of failure: it
named every place a test had encoded the old call.

## Five skills out of the box (2026-09-28)

45 packaged skills held three debugging skills and two simplification skills. The index
is what the model routes on, so a duplicate is not merely waste: two entries for one job
make the choice between them arbitrary, and `writing-skills` -- the repo's own standard --
says it plainly: *"A library of thin skills is worse than a few thick ones: every skill
costs a line of index in the system prompt forever."*

**The cause is recorded above, and it is a process bug rather than a judgement call.**
Each imported batch was checked for overlap against *the skills ramp already shipped*,
never against the other batch landing in the same commit. So Addy Osmani's
`debugging-and-error-recovery` and Matt Pocock's `diagnosing-bugs` both passed, as did
`code-simplification` beside hermes' `simplify-code`. The next import should diff against
the whole set, not the original set.

Judged against `writing-skills`' rubric -- pitfalls earn a skill its place, steps can be
reconstructed from documentation, a description routes rather than summarises:

| removed | kept instead | why |
|---|---|---|
| `systematic-debugging` (406 lines) | `diagnosing-bugs` (141) | Same doctrine from three authors. The survivor names the one thing that is not obvious -- *"Phase 1: build a feedback loop. **This is the skill.** Everything else is mechanical"* -- and is the only one with secret-redaction guidance for pasted output. The others carry ceremony (`## The Iron Law`, a completion checklist) around advice a capable model already has. |
| `debugging-and-error-recovery` (303) | `diagnosing-bugs` | as above |
| `code-simplification` (334) | `simplify-code` (265) | The removed one is a principles list ("would a new team member understand this faster?"). The survivor is a procedure: four narrow reviewers in parallel, explicit triggers, a dry-run modifier, and a refusal to auto-run because it costs four subagents. |
| `loopy` (304) | — | Routes to an external "Loop Library" that this harness cannot reach, for something ramp already has three of (`waive goal`, `ramp watch`, `waive cron`). No when-to-use, no pitfalls. |
| `i-have-adhd` (138) | — | Well written, and not procedural memory: it is a session-wide output-style override that asserts a fact about the reader and says *"if you are unsure whether they still apply, they do."* A skill that can be loaded speculatively and then never stops applying is the wrong shape for a shipped default. It belongs in a user's own skills directory, which is what `skills.paths` and `~/.claude/skills` are for. |

Deliberately kept, having been suspected and read: `humanizer` (structural analysis of AI
writing tells, not fluff), `resolving-merge-conflicts` and `python-testing` (17 and 19
lines -- thin is not the same as slight, and the latter carries this project's own
`asyncio_mode` and `uv run` conventions), `requesting-code-review` beside
`github-code-review` (local pre-commit versus inline comments on a PR -- different
surfaces), and `deploy-a-worker` / `secrets-with-1password` (vendor-specific, but concrete
with real pitfalls).

Removed on the same grounds once asked: `mcp-from-the-shell` taught `mcporter`, a
third-party npx tool requiring Node, for something `waive mcp add/list/login` does
natively. A skill whose subject the harness already owns is worse than a missing one --
the index offers it as an option, and taking it installs a dependency to reach a worse
version of a built-in. Six out, 39 left.

## The index had two tiers, not three, and two skills the history asked for (2026-09-28)

`SkillManager.index` degraded in "three tiers: full descriptions, then short ones, then
bare names". It had two. `writing-skills` requires a description under 70 characters and
every shipped skill keeps to it — a test enforces that — so `summarise(desc, 160)` and
`summarise(desc, 70)` return the same string and the middle tier was a no-op. Measured on
the shipped set: **budget 3,100 gave 3,078 characters of descriptions, budget 3,000 gave
789 characters of bare names.** One character over the line cost every description in the
catalogue, which is the opposite of graceful.

`TERSE_DESCRIPTION = 40` is the real middle tier, chosen *below* the floor the shipped set
holds to so it is always an actual reduction. Same measurement now: budget 3,000 gives
2,347 characters — 24% lost instead of 74%. Two of the five new tests fail with the tier
removed, which is what makes them worth keeping; and the invariant they pin is that the
tiers stay strictly decreasing in width, because a tier no narrower than the one above it
never fires.

### Which skills the history actually asked for

The proposal was twenty new skills. Mining 487 sessions and 14,340 recorded tool calls
argued for two, and against most of the rest:

```
terminal 48.2%   read_file 19.7%   patch 13.7%   search_files 6.4%     = 88%
browser 1.7%     web_search 0.6%   web_fetch 0.3%    skill 0.24%
```

There is **no data, document, chart or SQL work anywhere in the history**, so the Data,
Documents and Integrations groups — thirteen of the twenty — targeted work with zero
footprint. That is not proof they are unwanted: this machine has only ever used ramp to
build ramp. It is proof they would be written from imagination, and `writing-skills` says
pitfalls earn a skill its place, which requires having hit them.

**The number that outranks the list: 23 of 487 sessions (4.7%) ever loaded a skill**, and
of the 39 packaged, eight were loaded at all. The most-loaded skills are the user's own
profile skills, not the shipped corpus. Adding twenty to a mechanism invoked in one turn
in four hundred is optimising the wrong variable; why the existing set does not load is
the prior question, and it is not answered here.

So `external-side-effects` and `checking-deliverables`, and only those. They are writable
without the scar because they guard *categories of harm* rather than encode a procedure:
what `waive undo` cannot reverse once it has left the machine, and how to verify a
deliverable when there is no test suite to run. Both are native (no `source:`), both scan
clean under `skill_guard`, and the index sits at 3,252 of 6,000 with room for ~34 more
lines.

Two alarms raised alongside the proposal were checked and are already closed:
`exit_plan`'s 62% failure rate is 19 identical `title: Field required` calls from
2026-09-11, fixed since (`title` defaults to `""`, and the comment there records that
incident); `patch`'s 11.4% lifetime rate hides two August spikes at 22% and 27% and now
runs at 2–3%.

**A cost worth recording:** the `prune_inbox` fix took `durable_inbox` from 13,795 rows to
1,048, deleting August's tool-call history. This analysis only worked because `messages` is
not pruned. Seven days is the right window for `command_timings` and too short to ask the
store what the agent spends its time on.

## Two thirds of CLAUDE.md never reached the model (2026-09-28)

Skills losing to project instructions (4.7% uptake, above) made the project file the most
important text in the prompt. So it was worth measuring what actually arrives.
`MAX_FILE_CHARS` was a flat 12,000 characters. This repo's CLAUDE.md is 35,646.

**66% was discarded, silently, and the discarded part was the half that matters.** What
survived was "What this is", "Commands", "Ground truth", "Architecture". What went was
*Discovery*, *Delegation*, **every numbered invariant**, *TUI*, *Browser*, *Archive*,
*Working here* and the extension ladder — `start_new_session=True`, the cancel token,
git-spawns-in-one-place, render-before-believing, the three gate scripts. Precisely the
hard-won, non-obvious knowledge that would otherwise justify a skill, cut mid-document
with `[... truncated ...]` appended and no log line, nothing on screen, nothing anywhere.

Three changes:

1. **The cap is a share of the window, floored at the old value.** `WINDOW_SHARE = 10`,
   chosen from arithmetic rather than feel: on the default 65,536-token cap it allows
   19,660 characters, taking the frozen prompt from 39,458 to 47,898 — about 15,900
   tokens, a quarter of the window — and still leaving near 33,000 tokens of conversation
   once `max_response_tokens` has its floor. A sixth would have fitted this CLAUDE.md
   almost whole and taken 30% of the window, which is too much for one document in a store
   that recorded 273 context overflows in 52 minutes. Capped at 60,000 so a 262k box
   cannot let one file crowd out memory, the skill index and the conversation.
   Measured against `context_window_cap` when set, because that is the window the session
   actually gets; otherwise the largest window any provider is *known* to serve, from
   cache only — this runs while the prompt is being built and must not probe.

2. **Truncation is reported.** `ProjectInstructions.truncated` carries it, the builder
   logs it, and `SessionReady.project_truncated` puts it on the TUI session card and the
   headless session line: `CLAUDE.md truncated: 19,660 of 35,646 chars`. The remedy —
   trim the file, or raise `model.context_window_cap` — is the user's to choose, so they
   have to know it happened. Headless prints it beside its own session line because it
   never consumes `SessionReady` at all.

3. **`*.local.md` companions are read.** `CLAUDE.md` → `CLAUDE.local.md`, straight after
   the file it refines. Claude Code's convention, and where machine-specific truth lives;
   ramp read the tracked file and ignored the companion, so the facts most specific to
   *this* machine — which box is which, the LAN addresses — were the ones it could not
   see. Markdown only: `.cursorrules` has no such convention.

Net on this repo: `Discovery`, `Delegation` and the whole invariants section now arrive;
`TUI`, `Browser`, `Archive`, `Working here` and the extension ladder still do not, and the
session now says so. `CLAUDE.local.md` is loaded for the first time.

**What is measured and what is not.** The mechanism is certain — the cap, what it cut, and
that nothing reported it. That the truncation *caused* worse behaviour is inferred, not
shown; proving it needs a paired run with and without, which this does not do.

## The prefix is the cheap part (2026-09-28)

The project budget was keyed to `context_window_cap`, which was wrong, and the reason it
was wrong is the reason the cap exists. The cap bounds **one request's KV footprint**,
because a client sharing a box cannot see the current headroom — a ~40k prompt plus 16k
`max_tokens` beside a ~20k decode faulted a single-GPU vLLM engine in the field. But the
frozen prompt is the **shared** part of that footprint: vLLM's prefix cache reuses its
blocks across requests instead of duplicating them. So the prefix is the cheapest thing
in a request to grow, and budgeting it against the cap discarded 45% of this repo's
CLAUDE.md to avoid a cost the prefix does not carry.

Measured on the primary before changing anything:

```
vllm:prefix_cache_queries_total   26,384,409
vllm:prefix_cache_hits_total      19,224,000     72.9%
identical 9,161-token prefix      3.11s cold -> 1.06s -> 1.06s
```

**And the store said the opposite, which is the part worth remembering.** 2,023 recorded
requests showed 19.5% cached overall and **0.0% on every vLLM model** — 503 requests, 422
requests, zero hits. That reads as "prompt caching does nothing here". It is an
instrumentation artifact: **vLLM omits `prompt_tokens_details` entirely** — absent, not
zero — while llama.cpp sends it, so one model in the store shows caching and four show
none. `stream.py`'s docstring already hedged with "where they report it at all"; the
figure was believed over the hedge. The measured fact is now in CLAUDE.md's ground-truth
table, where the `delta.reasoning` trap lives, because the same mistake is available to
anyone reading `waive usage`.

Three changes:

1. **`_project_window` reads the window a scan measured**, from cache, main's own endpoint
   first — the window the prompt will actually live in. On this machine that is 262,144, so
   the budget is the 60,000 ceiling and CLAUDE.md arrives whole: every section, including
   the four that were still being cut an hour ago. The frozen prompt costs 8.1% of the real
   window against 24.4% of the capped one.
2. **The cap is gated to `is_local_address`.** A hosted provider has no engine to fault and
   does its own admission control; capping Anthropic's 200k to 65,536 applied a vLLM
   rationale where it cannot hold and spent three quarters of a window somebody is paying
   for. Local stays capped, pinned by a test either way.
3. **`ResolvedModel.context_window` is untouched** — still 65,536 for local, verified live.
   Compaction, `trim_to_fit` and the derived `max_tokens` behave exactly as before. Only
   the static prefix's allowance moved, which is the only part prefix caching makes free.

What is measured and what is not: the hit rate is `lan23-8000`'s lifetime figure across
every client, not ramp's alone, and `.24` exposes no `/metrics` at all — its caching is
inferred from latency. The direction is certain; the rate is not ramp-specific.

### The thin subagent prompt was not thin (2026-09-28)

A read-only subagent gets a deliberately reduced prompt: `_answering_one_question` strips
memory and the skill index, and the builder's comment says why — *"a subagent is cheap,
and this was most of what made it not."* It did not strip project instructions, which were
larger than both combined: **20,393 of a 23,575-character prompt, 86% of a prompt designed
to be cheap.** Nothing in the code argued for the exception; it was an omission, and it got
worse the moment the project budget rose to 60,000.

`SUBAGENT_FILE_CHARS = 4_000`, and fixed rather than a share of the window, because the
limit here is **relevance, not room**. Measured against this repo's own CLAUDE.md, 4,000
characters reaches the end of "Ground truth about the environment" (1,648 → 3,291): what
the project is, how to run it, and the environment facts a stranger would otherwise get
wrong. "Architecture" is 10,000 characters by itself and starts after that; the archive's
append-only rules and the twenty-one invariants are not what a subagent asked one narrow
question needs.

```
                   prompt   project
main               64,209    36,729     whole file
subagent (write)   54,996    36,729     whole file -- real work in a real tree
subagent (read)     7,975     4,733     the orienting head
```

23,575 → 7,975 characters, a 66% cut, and it still carries *What this is*, *Commands*,
*Ground truth* and the head of *Architecture*, plus `CLAUDE.local.md`.

A writing subagent keeps all of it, unchanged: it is editing a real tree, so the
conventions apply to it exactly as they apply to main.

The truncation notice is **not** raised for the subagent trim. That cut is ramp's own
decision rather than a budget the user might want to raise, and one notice per subagent
would bury the one that means something.

**What this is not.** Earlier in this thread the saving was described as the thing that
would make headroom for main. It is not: subagent prompts are byte-identical within a
session, so the cost was paid once per session and cache-discounted on hosted providers.
This is worth doing because a prompt built to be thin should be thin, not because it buys
main anything.

## Subagents were blocked from reading (2026-09-28)

Asked how to make subagents better, the store answered. They do fire, they do overlap, and
they do real work — 140 subagent sessions across 487, median 17 messages and 60 seconds,
149 pairs whose spans genuinely overlap, up to six starting in the same minute. 73% of
their 2,062 tool calls are reads, which is what delegation is for.

But `terminal` failed **163 of 456 times inside a subagent — 35.7%, against 6.5% in
main** — and 146 of those were one thing:

```
$ wc -l src/core/*.ts src/data/*.ts     -> permission_denied
$ sed -n 290,340p src/config.ts         -> permission_denied
$ find src -type f | xargs wc -l        -> permission_denied
```

Every one a read, refused by the read-only shell allowlist, in a subagent whose whole
purpose is reading.

**The first diagnosis was wrong and worth recording.** It looked like plan mode leaking
into subagents, and the conclusion was "the gate is redundant, a reader cannot mutate
anyway". It can: `terminal` is a mutation vector — `rm`, `>` — so the allowlist is the
*only* thing stopping a read-only subagent from writing through the shell. Removing it
would have been a real hole. The gate was right; the list was too strict.

`sed` and `xargs` became **gates rather than bans**, the same move `pip`, `uv` and `npm`
made on 2026-09-11 — and `sed` was sitting on a banned list whose own comment gave the
reason to gate it: *"sed writes with -i"*. True, and narrow:

- `sed` is refused on `-i`/`--in-place` and on a `w`/`W` command, including the `s///w`
  flag. Everything else it does prints to stdout. The refusal used to offer `read_file`
  with offset/limit, which cannot be piped — so there was no allowed way to read a line
  range inside a pipeline at all.
- `xargs` is read-only exactly when the command it runs is, decided by asking
  `_words_reason` about the argv it will execute. `find … | xargs wc -l` passes,
  `xargs rm` does not, and it cannot become a hole in the list it is checked against.
  `_words_reason` was factored out of `_segment_reason` rather than copied, because two
  answers to "is this program allowed" is exactly the drift the duplication gate catches.

**Replayed against the 146 recorded refusals, 84 now pass (58%).** The remaining 62 are
genuinely write-capable: `python3 -c` (12), `$(...)` (9), `for` loops (7), `node -e` (6),
heredocs (5), and a handful of `dpkg`, `awk`, `curl` and file redirects. Correct refusals.

**And the refusal was lying.** `ToolContext.read_only` is set by plan mode *and* by a
read-only subagent, so all 146 were told *"plan mode is active… anything that writes waits
until the plan is approved"* — in sessions where nobody was planning and no plan was
coming. The first fix inferred the difference from `plan_handler` being wired, which works
in production and is the same mistake one level up: a field standing in for a fact it does
not state. `ToolContext.read_only_reason` states it, and a subagent's errand now gets its
own wording, including what *does* work.

Two things checked and found already fixed, rather than fixed twice: `at most 3 subagents
at once (got 9)` and `a subagent cannot delegate again` are all August, closed by
`MAX_TASKS = 12` with a queueing semaphore and by `requires_handler = "delegator"` hiding
the tool. Dating the failures before acting on them is the whole reason to look.

## Output that fits, and a way back to it (2026-10-12)

A usage audit of the sessions since 2026-10-05 found ramp's own tools failing and
flooding the context. These fixes come first because each distorts what is measured
after it: a crash in the shell judge is a tool error, and hybrid reasoning thinks after
every tool error; a spill that holds a cut, or a search that holds a minified bundle, is
read again.

### The shell judge crashed on 139 commands

Every recorded `terminal` command, 8,373 of them, replayed read-only through
`shell_risk.classify`. 139 raised, and a raise there fails the call before the shell
ever sees it:

```
122  IndexError   a wrapper with nothing after it: sudo -l, env, exec 2>/dev/null
 11  Errno 36     an inline script read as a path operand, past NAME_MAX: node -e "..."
  6  Errno 13     a path under a directory ramp may not search: ls /root/...
```

The first was `if words is None:` after `_peel`, which returns `[]` when a wrapper takes
everything, and the next line indexed `words[0]`. The other two were `Path.exists`, which
raises on ENAMETOOLONG and EACCES where `os.path.exists` answers False, inside
`resolve_lenient` under every protected-path check. `_redirect` had the same trap in
`is_file`, and `_inside_workspace` used `Path.resolve`, which raises `RuntimeError` on a
symlink loop on 3.11 and 3.12. Each now uses the `os.path` call that cannot raise.

**Judged by spelling, not opaque.** The first design answered "this path cannot be looked
up" with an `opaque_shell` finding, and review rejected it: opaque asks, and `sudo cat
/root/.env` names a secret, which refuses. Asking would have turned a refusal nothing may
lift (invariant 20) into a question the user can wave through. `resolve_lenient` now treats
a component the OS will not look up as missing and re-attaches the rest by its spelling,
so the path still matches `**/.env` and is denied. Every file tool resolves through
`resolve_in_workspace` and gets the same fix.

Replayed after the fix: no exceptions, and only those 139 change verdict -- 124 to no
finding, 7 to `env_injection`, 6 to `opaque_shell`, 1 to `publishes`, 1 to a
`protected_path` refusal. None of the other 8,234 moves, so no command that was judged
before is asked about now.

**A `..` below what cannot be looked up is folded.** Re-attaching the rest by its spelling
kept `..` as well, and review found two things behind it, both older than this fix and
one newly reachable through EACCES. A `..` that climbs out of a missing directory passed
`resolve_in_workspace` on its spelling -- `ws/missing/../../outside/x` has the workspace
among its lexical parents -- and `atomic_write_bytes` then created `missing`, after which
the kernel resolved the rest outside: `write_file` wrote beside the workspace, in auto and
in dev. And only a `**/` pattern can match a path with `..` left in it, so an absolute
secret behind one -- `locked/../../.aws/credentials` under a mode-000 `locked`, or `sudo
cat /root/../home/<user>/.aws/credentials` -- was asked about for the `sudo`, never
refused. Folding a `..` into the missing component before it is where the kernel lands once
the directory exists.

The first fold stopped there, and a second review found the hole in it. Nothing below a
missing component can be a symlink, but a `..` can climb back above it into the tree that
exists, where the next component can be one, and the fold kept that by spelling too.
`missing/../link/x` came out as `ws/link/x`, inside the workspace on paper while `link`
pointed out of it. So `write_file` wrote through the link in auto and in dev, where
`link/x` itself was refused, and under dev `read_file` read through it without the
`external_directory` policy. In the shell judge, with `h` a link to the home directory,
`mkdir -p d && cat d/../h/.aws/credentials` was clean. The hole is older than the fold:
kept as spelled, the `..` passed the check the same way. `resolve_lenient` now resolves one
component at a time, left to right, as the kernel does. An existing component is followed,
through a link if it is one. From the first that is not, the rest is spelling, and a `..`
takes a spelled component back off or, with none left, climbs on through the real tree.
A second resolve after the fold, which review proposed, still read `missing/../link/../x`
by spelling: `ws/x`, where the kernel lands beside the link's target. Over 100,000 random
paths through a fixture -- links in and out of the workspace, a link back up, a file used
as a directory, a mode-000 directory, an over-long name, a loop and a link to nothing --
it agrees with `realpath` on every one except those through the last two, which it keeps
by spelling, as it always has. Replayed: no recorded verdict moves.

**A wrapper that starts a shell is a shell.** Peeling `sudo -l` to nothing is right, and
the judge now stops there. `sudo -s`, `sudo -i`, `doas -s` and a bare `pkexec` start a
shell, though, and a shell reads what it is piped: `curl x | sudo -s` crashed before the
fix, and after it carried only `env_injection`, which `accept_findings` can lift. Those,
and `su` without `-c` (which had carried only `env_injection` all along), now peel to `sh`,
so the pipe from the fetch is judged as `| sudo bash` is. No recorded verdict moves. Every
spelling that crashed is now judged, but some never crashed, and those are still open and
older than this: an option cluster ending in one that takes a value (`sudo -iu root`,
`sudo -nu root`) is one flag to `_skip_options`, and so is a long option whose value is the
next word (`sudo --user root -s`, `pkexec --user root`). Either way the value is read as the
program. So the shell is missed, and `sudo --user root rm -rf x` is judged as a program
called `root` and carries only `env_injection`, where `sudo -u root rm -rf x` is also
`destructive`. Parsing those options as getopt does would add findings to commands no
finding in this phase covers, so it waits.

**Long paths cost one pass.** A path past PATH_MAX used to raise within milliseconds.
Judged now, it met three loops that were quadratic in its components, all run on the
event loop:

- `permission/rules.match_path` rebuilt a Path for every suffix under every `**/` pattern.
  The first fix sliced each suffix out of one string instead, which was still quadratic,
  only cheaper: 3.5 s to classify `cat` of a 64,000-component path. Each suffix is now
  matched where it starts, with `fnmatch`'s own regex, and a tail that starts with `*` is
  tried once against the whole path: `*` takes separators, so a suffix matches only if the
  whole does. That `cat` takes 0.9 s, linear in the path. Over 20,027 paths and 54 patterns
  the sliced loop gave the old loop's answers, all 1,081,458 of them; over 6.6 million
  random (path, pattern) pairs the new one gives the sliced loop's.
- `resolve_lenient` walked up from the leaf, building a Path per missing component. It now
  resolves from the root down, one component at a time (above), and below a missing
  component it makes no syscall at all.
- `Path.relative_to` and `root in path.parents`, for the protected-path candidates, the
  workspace check and the judge's `source` check (`_inside_workspace`), build every parent
  on Python 3.12. `util/fs.relative_inside` compares the resolved strings instead. Review
  found the `source` check left over: 6 s for a 32,000-component operand, 0.6 s now.

With only `match_path` fixed, `read_file` of a path 20,000 components deep still took
11.8 s to fail, where HEAD failed in 3 ms; it takes 0.24 s. Tests bound each loop at a depth
where the old one takes 2 to 72 s. Below, "before" is this phase as first written, with
long paths judged and all three loops quadratic:

```
                                       before     after
cat a/ x1,000 .env  (under PATH_MAX)    1.51 s     0.004 s
cat a/ x4,000 x     (8 KB)             82.13 s     0.05 s
node -e, 500 statements (12.7 KB)      13.00 s     0.02 s
read_file a/ x3,000 x                  46.97 s     0.04 s
```

Linear is in the components, not in every pattern. A tail with a `*` inside it, not
leading, is a regex that runs to the end of the path from every component its prefix
matches. No default pattern does that over an ordinary path. But `permission.protect` can
add one -- `**/a*b` takes 2 s over 64,000 components that all start with `a` -- and the
default `**/.git/modules/**/hooks/**` takes 0.19 s over a path that repeats `.git/modules/`
2,000 times. That is the regex engine's backtracking, older than this phase, and left as
known debt.

One thing this leaves open. `exec 3<>/dev/tcp/host/port` now gets a verdict where it
crashed, and the verdict is no finding: whether a raw socket counts as publishing is
undecided, and no test pins it either way.

### A newline forgot the pipe

Found while designing the fix above, not in the logs. The parser recorded only whether a
segment was piped, and every flush overwrote that, so an empty flush -- the newline after
`curl x |` -- reset it. `curl x |`, then `sh` on the next line, read as two unrelated
commands, carried no `fetches_and_executes`, and ran unasked in auto mode.

`Segment.joined_by` records the operator before each segment: `""`, `;`, a newline, `&&`,
`||`, `|`, `|&` or `&`. `piped_from_previous` stays, as a property, so the judge reads it
unchanged. The rule is bash's. After `&&`, `||`, `|` or `|&` a newline is only whitespace,
so an empty flush never replaces one of those with a separator; a binding operator does
replace a pending separator, which keeps `{ make; } && ls` joined by `&&`. A backslash
before a newline, outside single quotes, is a line continuation and is dropped -- in a
redirect target too, or `echo x > \` with `.env` on the next line wrote `.env` while the
judges saw a program called `.env`.

Replayed: no recorded command ends a shell line on a binding operator -- the six that seem
to are markdown tables in heredocs and JavaScript inside quotes -- so no recorded verdict
gains a finding. Two lose one: each has a `$(curl … | grep …)` whose `curl` line ends in
a continuation just before the `|`, and it was `opaque_shell` only because the kept
backslash ended the segment once `.strip()` took the newline, so shlex refused it. Both
still ask, for `publishes`. The read-only judge gives the same verdict and the same reasons
on all 8,373.

Two more things sit between such an operator and its command without ending anything, and
review found the scanner broke on both (older than this; no recorded command has either).
bash reads past a comment where a command should start, so `curl x |`, `# note`, `sh` is a
pipe; and after `curl x <<EOF |` the body is read on the next line, and then `sh` carries
the pipe on. The scanner took the comment line for the command the pipe fed, and appended
the body as a segment of its own, which took the `|`. A flush holding nothing but a body
now gives it to the segment whose `<<` opened it. That also puts the body of `bash <<EOF |`
where the judge reads it, as it always read the body of `bash <<EOF`; in the phantom
segment nothing did. The comment is the next part.

**A comment ends at its newline.** The first answer skipped from a `#` where the command
after `|`, `|&`, `&&` or `||` should start to the end of its line, and a second review
found two things wrong with it.

Everywhere else a `#` was no comment to the scanner, though bash reads one wherever a word
starts. A comment was scanned as code, and some of it carried on past the newline that
ends it in bash: a trailing backslash, read as a continuation; a quote, open until the next
one, lines down; a `$(`, a backtick or a `<(`, open until its closer; a `<<`, whose body
swallowed the lines below. In plan mode or a read-only subagent, `ls # list it \` with
`rm -f victim.txt` on the next line passed as read-only and the terminal ran the `rm`, and
so did `ls # it's` with `#'` after the `rm`. In auto mode an `rm -rf` below such a comment
carried no finding. All of this is older than the phase: HEAD judges each the same.

And the skip itself hid code. The scanner knows no `(( ))`: in `(( 1 | #x )) ; rm -rf ~`
the `|` is arithmetic, bash fails the expression and runs the `rm`, and the scanner saw a
pipe and a comment and skipped the rest of the line. HEAD, with no comments, judged it
`destructive`; the skip made it clean. `[[ x =~ a|#y ]] ; rm -rf ~` is the same.

So a comment is never skipped. `_comment` reads it as words, as the scanner always has --
`ls # > f` still writes `f` to both judges, and plan mode still refuses it -- but its newline
ends it whatever it opened. Until then that newline is the end of the scan, so a quote, a
substitution or a redirect target runs out there, a `<<` opened in it is no heredoc, and a
backslash ending it continues nothing. A quote left open there is no parse error: the
segment holding it fails shlex and is opaque, and the lines below are still judged. As an
error it hid them. One recorded command of fourteen lines pairs an apostrophe in its second
line, a comment, with one in its third, and with the error the `rm -rf "$SD"` on its last
went out of view behind `opaque_shell`. A `$(` or backtick cut off there is no error either, for the
same reason. At the end of the command both stay errors, as they were.

Between `|`, `|&`, `&&` or `||` and its command -- behind a `(` or `{` too, which the skip
missed, so `curl x | (# note` with `sh)` below fed the download to `sh` unjudged -- a
comment that held only words is dropped and the operator carries on. Words run nowhere even
where the `#` is no comment, and quoted text inside `(( ))` or `[[ ]]` never runs either
(checked in bash). A comment that ended a segment or recorded an event stays, scanned, and
the operator still joins the next line's command: `curl x |`, `# a; b`, `sh` asks, for
`opaque_shell`. The skip gave `fetches_and_executes` there; a comment allowed to cut the
pipe would give nothing.

Checked against bash itself. Random comment lines, built from quotes, backslashes, `$(`,
backticks, `<<`, operators, `#`, parentheses, `((` and `[[`, are followed by a flagged
command on a later line, and bash runs it with that command a function that prints a token
only if its flag took effect. Over 64,000 cases, 14,639 printed it. The read-only judge
passed none of those and the risk judge four, each one of the two gaps below. On one
8,000-case seed HEAD passed 204, and this phase before the change 150.

Replayed over the 8,373: one risk verdict moves, the command above, from `destructive` to
`destructive` and `opaque_shell`. No read-only verdict moves, and nine read-only reasons
do, all on commands still refused. An apostrophe in a comment had swallowed the rest of
the command, so the reason was `unbalanced quotes`; now it is the first real one -- a
redirect, a substitution, or `'#' is not on the read-only list`, since a comment on a line
of its own is a segment named `#` there, as it always was.

The same check found two gaps, both older than this phase and left alone, since closing
either moves verdicts no item names. The scanner reads `<<` inside `(( ))` as a heredoc,
where bash shifts, so `(( 1 << 2 ))` swallows the command on the next line into a body.
And it reads a redirect target or a heredoc delimiter up to the first operator, quotes or
not, so in `cat < a'<<EOF` it opens a heredoc that bash never sees, the target being quoted
across the newline. Either way the risk judge misses the swallowed line, and the read-only
judge refuses the whole command, for the heredoc.

**A redirect target is read as bash reads it.** Review also found the target of a redirect
judged as spelled, quotes and all, where a segment's words come out of shlex unquoted:
`echo x > ".env"`, `> '.env'` and `> \.env` wrote `.env` while the risk judge looked for a
file with quotes in its name, so a secrets file was written unasked in auto mode (older
than this phase). The risk judge now unquotes a target with shlex before pinning it; one
shlex cannot read as a single word stays as spelled, and one holding `$` stays unpinned.
The parser and the read-only judge are untouched, so no plan-mode verdict or reason moves.

The heredoc, the redirect targets and the newline rules replayed over the same 8,373
commands: no verdict moves, and the read-only judge still gives the same verdict and
reasons on every one. The comment rule moves the one verdict and nine reasons above.

Known and unfixed, and older than this: a heredoc body whose opener's line goes on to
another command is attached to the last segment on the line, not the opener. Seven
recorded commands have that shape (`cat <<'EOF' | wc -w`), none feeding a shell, the only
case in which the judge reads a body.

### Output bounded line by line

**ripgrep ignores `--max-columns` under `--json`** -- measured on 14.1.0: given
`--max-columns 100`, a 5,000-character match comes back whole in the JSON, where plain
output prints `[Omitted long matching line]`. `search_content` always passes `--json`, so
passing the flag would have bounded nothing, and nothing else bounded a line: one
633,007-character line of minified three.js was spilled six times, each time putting about
8,300 characters of it into context. `skeleton.clip_line` is now the one rule for a line of
a file reaching the model: `read_file` numbers through it, and `search_files` clips every
match and context line with it. Line numbers are untouched.

```
gliderbot src/, context 4                   633,699 -> 2,724 chars
gliderbot dist/ROBOGLIDE.html, context 3    637,557 -> 6,582 chars
```

**Default `*.min.js` excludes were not built.** Of the six recorded searches that hit that
line, an exclude would have caught four; the other two were in `ROBOGLIDE.html`, a
single-file build with the bundle inlined, which no extension rule names. The clip covers
all six. An exclude also hides real matches in vendored code, and saying so costs a note on
every search or a second ripgrep call.

**The literal retry kept no exclusions.** Found while correcting the module docstring
(`--max-count` bounds matches per file; the total is cut after parsing). A pattern that
does not parse as a regex is retried as a fixed string, and the retry did not pass
`extra_globs` on -- the protected-path exclusions. `id_rsa` is not a dot-file, so nothing
else hid it: a search for `x[y` returned its lines. The retry now keeps them.

**The terminal cut before it spilled.** `terminal` rendered to `max_result_chars` and the
registry then spilled the result, so the spill file held the cut, `[... characters omitted
...]` and all. It now renders uncut whenever an output store exists, and the store keeps
the whole capture, which `max_output_bytes` already bounds at 1 MiB a stream. With no store,
`CommandResult.render(n)` fits in `n`, marker and notes included: `render(2000)` returned
2,039 characters, and `ToolResult.truncated` then cut 39 more from the end, where a failing
run prints its summary. A store that cannot write -- a full disk -- fell back to the first
32,000 characters whatever the budget, and with the whole capture handed over that lost the
tail; it now makes the same head-and-tail cut to the budget. The cut is
`util/text.cut_middle`, moved out of the terminal so the two cannot drift apart.

**Spill previews are whole lines.** The inline sample was the first 6,000 and the last 2,000
characters, cut mid-line. It is now whole lines from each end of the clipped lines, and the
gap is named in lines, `[... lines A-B of the saved output omitted ...]`, counted the way
`read_file` numbers the spill file -- a lone `\r` breaks a line there too -- so the range is
one a read can take. "Of the saved output" because the lines shown may carry numbers of
their own: a spilled `read_file` window starting at line 5,001 showed line `5096` and then
`lines 97-1969`. The `Full output (N lines …)` figure is counted the same way. A line
`search_files` or `read_file` already clipped keeps its marker; clipped again, it named the
clipped length, 2,038 characters for a line of 50,007. The `saved to <path>` and `Read any
part of it` wording is unchanged, byte for byte, because callers parse it.

## Speed, accuracy and reach, measured first (2026-10-26)

Asked how to make ramp faster, more accurate and more capable, the answer came out of the
session store (571 sessions, 2026-09-25 to 2026-10-25) rather than a feature list, and
half of the plan it produced was dropped once measured. Branch `speed-accuracy-reach`.

**What the store said.** Per tool, calls and harness-error rate: `terminal` 1,762 at 11.1%
(64 of its 196 errors were read-only subagents refused `node -e`, `for`, `awk`, `$(...)`);
`delegate` 17 at 47% (`goals` sent as a JSON-encoded string, or as objects); `code_intel`
10 at 40% (every one on a `.js` file); `todo` 94 at 7.4% (object tasks, no `action`,
0-based indices); `patch` 256 at 7%. And the evals: 103 of 105 attempts passed. The corpus
could see none of it.

**The evals grade conduct** (`evals/run.py`). Every attempt records requests, model
seconds, tool calls and harness errors by kind across the parent and its subagents, read
back from the store by the eval's unique workdir -- also for a timed-out attempt. A pass
over the task's error budget is `pass (noisy)`; `requires_tools` makes a delegation task
actually delegate. Four tasks aim at the measured failures: `js_navigate`,
`readonly_introspect`, `indent_drift_edit`, `todo_plan`. Thirteen tasks.

**Shape is repaired before validation** (`tool/lenient.py`). A string given for a list
field is decoded or wrapped; `fold_object` is the one place an object becomes the string
it meant, shared by `delegate` and `todo`. `todo` infers a missing action, honours object
tasks' `status`, shifts a list holding 0 (it cannot be 1-based) and says so. Anything still
invalid fails as before (invariant 1).

**patch matches a block quoted at the wrong depth** -- `shifted-indent`,
added to the seven ARCH ones that exist -- and every non-exact match rewrites `new_string` in the matched block's base indent
and indent character, so drift is no longer spliced in. A trailing newline on both sides is
dropped before the fuzzy strategies run. Unseen text (an unread file or range) may be
edited by an exact, unique quote; anything looser is refused as before.

**A read-only subagent stops when it can answer.** The prompt said "the cost of your
reading stops with you"; the context cost does, the time does not. One subagent sent to
read a two-line file ran `xxd`, `git log`, browsed the skill list three times and wrote a
62-line ground-truth file. `delegate_survey`: 202s / 43 requests / 482 model-seconds /
4 errors before; 77s and 63s / 19 and 17 requests / 138 and 111 model-seconds / no errors
after.

**code_intel answers for JavaScript and TypeScript** (`file/code_intel_ts.py`,
`file/ts_service.mjs`): the TypeScript language service in one node child per process,
started on first use and closed in `Runtime.aclose`. It loads the project's `typescript`
when that still has the classic API, else a pinned 5.9.3 installed once into
`~/.ramp/cache/tools` -- TypeScript 7 is the Go port and ships no LanguageService.
References and rename take whole-word candidates and keep those whose definition chains
back to the target, because `findReferences` asked from a declaration never crosses a
CommonJS `module.exports = { name }`.

**Goal and `--until` checks spawn like every other command**: async, own process group,
the group terminated on timeout and on cancellation, `release()` in a `finally`. It was a
synchronous `subprocess.run` that blocked the loop and survived ctrl-c.

**`process wait until=<regex>`** returns when a new output line matches -- 21 terminal
calls had slept a guess and then curled. Compaction pass 2 waits (bounded) for an
in-flight pass 1 and folds only the tail, rather than discarding it.

**Measured and dropped.** ramp's own work in a turn is ~1.3s of 18s (traced event by
event); `/tokenize` is ~15ms against 8.8s of model time per iteration. So skipping
`/tokenize`, moving bookkeeping off the critical path, starting read-only calls mid-stream,
and sharing a writer's worktree seed were all left unbuilt: the model is the bottleneck, and
speed is fewer requests. Keeping a per-turn note in history for cache stability would cost
more context than the ~0.35s re-prefill it saves.

**Deferred: a sandbox for read-only shells.** bubblewrap would let a subagent run `node -e`
with the workspace read-only, but on this box it cannot create a user namespace at all:
Ubuntu 24.04 sets `apparmor_restrict_unprivileged_userns=1` and the linuxbrew `bwrap` has
no profile. Landlock (ABI 4 on kernel 6.8) cannot scope signals or unix sockets. The gate
stays the allowlist.

**Before and after, full corpus against the primary** (2026-10-25 baseline, 2026-10-26
after; one run each, so read the large moves, not the small ones):

| | baseline | after |
|---|---|---|
| passed | 12/13 (`wide_refactor` timed out at 300s) | 13/13 |
| harness tool errors | 26 of 158 calls | 6 of 97 |
| `delegate_survey` | 202s, 43 requests, 482 model-s, 4 errors | 89s, 25 requests, 189 model-s, 1 error |
| `readonly_introspect` | 143s, 37 requests, 21 refusals | 76s, 14 requests, 5 refusals |
| the other eleven | within a few seconds and a request either way | |

The remaining refusals are the read-only shell allowlist, which the deferred sandbox would
have lifted. `js_navigate` passed without calling `code_intel`: the model renamed by
search and patch, so the eval shows the tool works when asked, not that the model reaches
for it.

## The shell work of a session, where the user can reach it (2026-10-26)

"When ramp runs shell commands, we can never access them." Measured in the code: a
command was a 48-character headline folded into "Ran N commands"; a spilled output was
a path printed as plain text; background processes had `/processes`, a snapshot; a
foreground command could not be stopped short of stopping the turn; strays a command
left behind were reported only after ramp exited; and `!cmd` went to the model as text.

- **`ctrl+o` / `/shell`** (`tui/shell.py`): a Commands tab (every `terminal` call, the
  agent's, subagents' and the user's, whole command and whole output, filter and copy)
  and a Processes tab (running, background with live log and ports, strays), with
  `k`/`K` to kill and `r` to restart a background process.
- **The status bar** says what is running and on which ports; a background process that
  exits by itself is announced once.
- **`ctrl+k`** stops the command the turn is waiting on (`TerminalSession.running`,
  `util/proc.kill_group`); the result tells the model the user stopped it, so it does not
  re-run it. The lane offers the key once a command has run two seconds.
- **`!cmd`** runs in the session's shell -- `cd` sticks for the agent -- and its output is
  prepended to the next prompt. Refused while a turn runs.
- **`ctrl+b` / `/bg`** moves the command the turn is waiting on to the background
  (`TerminalSession.detach_running`). `run_command` waits on the command *and* a detach
  signal; when the signal wins, the reader is stopped, the live process is handed to
  `ProcessManager.adopt` with the output read so far, and a pump keeps draining its pipes
  into the log -- without one the child blocks on a full pipe. The model is told the
  process id and not to re-run it. A pty command cannot be handed over and is not offered.
  `/bg` exists because ctrl+b is tmux's prefix.
- **`process` action='watch'** is `wait` without the waiting: a task owned by the session's
  `BackgroundTasks` waits for an `until` line or the exit and posts what happened to the
  inbox, waking an idle session the way a background subagent's result does. Headless runs
  wait for a pending watch (`BackgroundTasks.settle`) rather than exit and kill the job.
  `/tasks` and the `tasks` tool list and cancel watches (`w1`, ...) beside subagents.
- **Remote jobs** (`terminal/remote.py`): `ssh host <command>` lives only as long as the
  connection, so a result says so -- at once for a background process (Waive stops those
  on exit), and for a foreground one that timed out, was moved to the background, or ran
  a minute -- unless the remote command detaches itself (tmux, screen, nohup, setsid,
  systemd-run, `docker run -d`, a batch scheduler). Advice, never a refusal.

Known limit: strays are found by session id, so a process that calls `setsid` itself is
not listed. Rendering was checked by screenshot at 80, 140 and 200 columns: the first
render showed long commands wrapping onto a second row and the title scrolled off the
top, neither visible in the code.

## A reply gets the room that is free (2026-11-06)

A field report: Qwen3.8-27B (thinking) on a vLLM box with a 262,144 `max_model_len`, asked
for a complete three.js game in AUTO mode. The turn ended after one reply, "cut off by the
token limit", with nothing written. Three limits stacked:

- **The window was 65,536.** `/metrics` did not yield `kv_cache_size_tokens`, so the flat
  `UNMEASURED_CAP` applied, and the notice could not say why. Now `_vllm_pool` falls back
  to `num_gpu_blocks` × `block_size` (labelled on the same line in every version
  recorded); a vLLM whose pool cannot be read still holds one `max_model_len` request,
  which vLLM checks at startup, so `_ceiling` divides the advertised window among Waive's
  own requests instead of capping it; and `PoolReading.note` names the cause when nothing
  can be read. A listing with no window is asked once with `max_tokens` of ten million
  (`Endpoint.probe_window`): servers that check limits refuse and state the window, and
  one that does not is cut off after its first chunk. TGI's `/info` `max_total_tokens` is
  read when `/v1/models` names nothing; SGLang's `/server_info` is read for
  `max_total_num_tokens`, which its documented response does not promise, so absence is
  ordinary. Ollama's documented `/api/ps` carries no context length and LM Studio's docs
  could not be reached, so neither has dedicated code: both go through the probe.
- **A reply got a quarter of the window, reasoning included** -- 16,384 here. One number
  was both what compaction keeps free and what each request asked for. Split:
  `Budget.reserve` is unchanged, and `budget.response_room` asks for the window minus the
  prompt minus a margin, never below the reserve, capped at 131,072 and by
  `model.max_response_tokens`. A refusal whose own numbers (`stated_window`,
  `stated_prompt`) show the prompt fits is retried at the reserve before compaction.
- **A reply cut off before any tool call ended the turn.** A cut-off tool call already
  came back as an error; a cut-off plan did not. `notes.cut_off_message` tells the model
  and the loop goes on, `CUT_OFF_CONTINUES` (2) times in a row at most. That, not a
  small `max_tokens`, is what bounds runaway reasoning now.

Known limit: the probe's refusal patterns are vLLM's (recorded), Mistral's and Together's
phrasings from `OVERFLOW_PATTERNS`; a server that refuses without stating a number keeps
the fallback.

## Delegation that does not stop the orchestrator (2026-11-18)

`delegate` was awaited inside the turn (`_execute_calls` → `Delegator.delegate_all`, an
`asyncio.gather`), so the main model sat parked until its slowest subagent finished, and
the TUI refused anything typed meanwhile. `agent/tasks.py` adds two things.

- **`BackgroundTasks`**, owned by the session rather than the turn. `delegate(background:
  true)` starts the subagents and returns their ids; `tasks` lists, waits for, reads and
  cancels them. Writers run with `land=False` and their patch is applied when the result
  is delivered (`apply_patch`, per file); a file that changed meanwhile is skipped and the
  whole patch saved to the scratch directory. Esc does not stop them; `/tasks cancel`, a new
  session and shutdown do.
- **`Inbox`**, drained at the top of each loop iteration. Tool results are stored only
  after the whole wave, so anything stored mid-wave could sit between an assistant's
  `tool_calls` and their results; the iteration boundary is the one safe point. Background
  results, messages the user types mid-turn, and the mid-turn mode note all go through it.
  A turn about to end with something in the inbox goes on instead. With nobody watching
  (`await_background`) a turn waits for its background subagents before it ends; in the
  TUI an idle session is woken with `WAKE_PROMPT`.

Routing: `assign.subagent_routing_note` names why subagents would run on the main model
(no `roles.subagent`, a role naming main's model, one endpoint, another model on main's
box) and the session line and `waive doctor` say it. `_rotation_pool` drops main's box when
anything else qualifies, and the subagent's `sessions.model` is rewritten to the model
that served it. `waive usage --by role` and `--delegations` make all of this countable.

Not done: a per-turn "2 delegations" count would need a new `TurnComplete` field on the
versioned wire, and `waive usage --delegations` answers the question without it.

## Ready before the first prompt (2026-12-15)

The first prompt of a session sat for seconds with nothing on screen. Everything the first
`run_turn` did before its first request -- `_preflight` (the MCP wait, `discover_all`,
role repair), `providers.resolve`, `context_builder.build` -- depends on nothing the user
types (`build` already ignored its argument), and the TUI only flipped to busy on the
first `TurnStart`, published after all of it.

- `AgentLoop.warm_up`, started by `Runtime.start_session`, runs it once at startup:
  `gather(preflight, ContextBuilder.prepare())` (the snapshot and repo map, split out of
  `build`), then resolve, then `build`, then `_prewarm`. `run_turn` awaits the task,
  shielded, so cancelling a turn does not restart it. Each stage is published as
  `SessionPreparing`; over `SLOW_WARM_SECONDS` the slowest stage is named once.
- `_prewarm` sends the frozen system prompt and tool schemas with `max_tokens: 1`,
  built like `_sample` (thinking kwargs included) so the prefix is byte-identical, for the
  server's prefix cache. `agent.prewarm: auto` limits it to local endpoints. Scripted test
  servers answer these requests separately (`ScriptedProvider.prewarms`).
- `AutoDiscovery.discover(stale_ok=True)` returns a stale but healthy cache entry at once
  and re-probes in the background (`on_refresh` → `ProviderRegistry._refreshed`); a
  stale "down" is still probed inline.
- `Runtime._keep_ready`: every `discovery.refresh_seconds` while the newest interactive
  session is idle, `discover_all(force=True)`, announce health changes once, and
  `AgentLoop.rewarm`.
- The TUI flips to working on submit (`_begin_turn`), not on `TurnStart`.

## Nothing at startup holds a prompt or the exit (2026-12-30)

Field report on 0.5.0: a fresh `waive tui` in a large folder (`~/sandbox`) never answered
its first prompt. Quitting then hung in `concurrent.futures`' `_python_exit` join until a
third ctrl+c. Three things lined up.

- **The first turn awaited the whole warm-up, with no limit**
  (`asyncio.shield(self._warm)`). That included the prewarm, a streamed one-token request
  that sits in a busy server's queue, or never ends on a stuck one.
- **The repo map's fallback outside git was `sorted(root.rglob("*"))`.** It visits every
  file under every pruned folder and only filters afterwards. A test tree of 120,000 files
  under `node_modules` and `.venv` took 4.05 s to yield one source file; a folder of cloned
  projects takes minutes.
- **The map ran on `asyncio.to_thread`.** A pool thread can't be cancelled, and both
  `asyncio.run` (up to five minutes on 3.12) and the interpreter's exit hook (no limit)
  join it.

Now:
- `_warm_up` starts the prewarm as `_prewarm_task` and returns.
- `run_turn` calls `_get_ready`, which waits for `_warm` with `asyncio.wait` up to
  `READY_DEADLINE` (20 s). Past that it calls `ContextBuilder.go_without_map` (keep the
  snapshot, drop the map), says which stages were still running (`_running`), and cancels a
  running prewarm. `rewarm` runs through the same task, so a prompt cancels it too.
- `repomap._walk` is an `os.walk(followlinks=False)` that prunes `PRUNE` and hidden
  directories in place, and stops at `MAX_VISITS` (20,000), `MAX_FILES` or `MAP_SECONDS`
  (5 s). The same 120,000-file tree now takes 0.004 s.
- The map runs through `util.detached.run_detached`, a daemon thread.
- `cli.main._run_loop` replaces `asyncio.run`, with the executor shutdown bounded to
  `EXIT_WAIT_SECONDS` (2 s). The loop's default executor is its own, so the bound holds
  on 3.11 too: there, `shutdown_default_executor` ends in an unconditional `thread.join()`
  that a timeout around it cannot cut short. The first CI run caught this, failing on
  3.11 and passing on 3.12.
- `entry` exits through `_leave`. If non-daemon threads are still alive, it flushes and
  `os._exit`s with the command's code instead of joining them.

*Evidence:* `tests/test_startup_hang.py`. All five tests failed before the change: the
prompt never completed, and the stuck-thread subprocess was still running after 60 s.


## The README's screenshot is drawn by the app (2026-12-15)

The README had carried a comment since the TUI existed: "Screenshot recipe, when one is
added". `scripts/screenshot.py` is that recipe. It builds a small project with a real bug
(`calc.mean` adds one), points two providers at an in-process scripted model whose
`/v1/models` and `/metrics` answer like a vLLM box, runs the real `RampApp` and real tools
(read, the failing `pytest`, `patch`, the passing `pytest`), and saves the frame with
`app.save_screenshot` to `docs/screenshot.svg`. The caption says the model is scripted.
`tests/test_screenshot.py` reads the SVG's text rows back and checks what the app owns --
the wordmark's tagline, the AUTO mode summary, one of the prompt's openings -- so a TUI
change that would make the image a lie fails the suite until it is re-rendered.
